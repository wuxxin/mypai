#!/usr/bin/env python3
"""Repeatable Working-Spec Stress Benchmark for MyPAI local inference & control plane.

Measures four complementary dimensions against loopback ``local-router`` (``:21080``)
and ``mypai-principal-gateway`` (``:22085``) or Linux DRM sysfs, using strictly
synthetic prompts (zero private files or secrets):

1. Context-Size Scaling & Cold vs. Hot-Turn Rate (``:21080`` -> Strata ``:20080``)
2. Representative MyPAI Workflow Profiles (``chat``, ``local-tiny``, ``local-fim``)
3. Heterogeneous Parallel Contention (dGPU Strata + iGPU tiny/embedding/fim + CPU TTS)
4. Queue & Concurrency Envelope (``concurrency=1`` vs. ``2`` on single-slot Strata)

Supports ``--mode offline-selftest`` (hermetic ``httpx.MockTransport`` simulation) and
``--mode live`` (real loopback services), emitting JSON and MkDocs-ready Markdown tables.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

try:
    import tiktoken
except Exception:  # pragma: no cover - optional fallback when tiktoken is unavailable
    tiktoken = None  # type: ignore[assignment]

DEFAULT_ROUTER_URL = "http://127.0.0.1:21080"
DEFAULT_GATEWAY_URL = "http://127.0.0.1:22085"
DEFAULT_IGPU_UMA_BUDGET_MIB = 8192.0
DEFAULT_CHAT_MODEL = "qwen3.8-flash-next"
DEFAULT_TINY_MODEL = "nanbeige4.3-3b"
DEFAULT_EMBEDDING_MODEL = "qwen3-embedding"
DEFAULT_FIM_MODEL = "qwen2.5-coder-fim"
DEFAULT_TTS_MODEL = "kokoro"
QWEN_FIM_STOPS: tuple[str, ...] = ("<|endoftext|>", "<|fim_pad|>", "<|file_sep|>")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True)
class ContextTierSpec:
    """Synthetic prompt context tier aligned to MyPAI session profiles."""

    tier: str
    profile: str
    target_tokens: int


CONTEXT_TIERS: tuple[ContextTierSpec, ...] = (
    ContextTierSpec("2k", "Light / Workflow", 2048),
    ContextTierSpec("8k", "Light / Workflow", 8192),
    ContextTierSpec("12k", "Typical Chat", 12288),
    ContextTierSpec("16k", "Typical Chat", 16384),
    ContextTierSpec("32k", "Interactive Coding", 32768),
    ContextTierSpec("48k", "Interactive Coding", 49152),
    ContextTierSpec("64k", "High-Fill / Pre-Compaction", 65536),
)

_TIER_MAP: dict[str, ContextTierSpec] = {spec.tier: spec for spec in CONTEXT_TIERS}

_SYNTHETIC_UNIT = (
    "def compute_moving_window(values: list[float], width: int) -> list[float]:\n"
    '    """Compute deterministic moving averages for synthetic benchmark sizing."""\n'
    "    if width <= 0 or not values:\n"
    "        return []\n"
    "    prefix_sum = 0.0\n"
    "    averages: list[float] = []\n"
    "    for idx, val in enumerate(values):\n"
    "        prefix_sum += val\n"
    "        if idx >= width:\n"
    "            prefix_sum -= values[idx - width]\n"
    "        denom = min(idx + 1, width)\n"
    "        averages.append(round(prefix_sum / denom, 4))\n"
    "    return averages\n\n"
)


def validate_loopback_url(url: str, *, label: str = "endpoint") -> str:
    """Ensure *url* targets HTTP(S) on loopback only (zero external egress)."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"{label} must use http or https scheme, got {url!r}")
    host = (parsed.hostname or "").strip().lower()
    if host in LOOPBACK_HOSTS:
        return url.rstrip("/")
    try:
        if ipaddress.ip_address(host).is_loopback:
            return url.rstrip("/")
    except ValueError:
        pass
    raise ValueError(f"{label} must be loopback-only (127.0.0.1/localhost/::1), got {url!r}")


def percentile(values: list[float], pct: float) -> float:
    """Linear-interpolated percentile over *values* (0.0 when empty)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (max(0.0, min(100.0, pct)) / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * frac)


def _count_tokens(text: str) -> int:
    if not text:
        return 0
    if tiktoken is not None:
        try:
            enc = tiktoken.get_encoding("cl100k_base")
            return len(enc.encode(text))
        except Exception:
            pass
    return max(1, int(round(len(text) / 3.8)))


def build_synthetic_prompt(target_tokens: int, *, tier: str, nonce: str) -> tuple[str, int]:
    """Build a deterministic, cold-prefill-isolated synthetic coding context."""
    header = (
        f"[SYNTHETIC_BENCH_CONTEXT tier={tier} nonce={nonce}]\n"
        "Summarize the invariant of the helper functions below in one concise sentence.\n\n"
    )
    footer = f"\n[END_SYNTHETIC_CONTEXT tier={tier} nonce={nonce}]"
    overhead = _count_tokens(header) + _count_tokens(footer)
    target_body = max(16, target_tokens - overhead)

    unit_tokens = max(1, _count_tokens(_SYNTHETIC_UNIT))
    repeats = max(1, (target_body // unit_tokens) + 2)
    body = _SYNTHETIC_UNIT * repeats

    # Converge body length to match target_body within +/-16 tokens
    for _ in range(4):
        cur = _count_tokens(body)
        if abs(cur - target_body) <= 16:
            break
        if cur > target_body:
            keep = max(64, int(len(body) * (target_body / max(1, cur))))
            body = body[:keep]
        else:
            pad_unit = "value_delta = round(sum(window) / max(1, len(window)), 4)\n"
            pad_tok = max(1, _count_tokens(pad_unit))
            body += pad_unit * max(1, (target_body - cur) // pad_tok)

    prompt = header + body + footer
    return prompt, _count_tokens(prompt)


def _read_sysfs_int(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _read_sysfs_text(path: Path) -> str | None:
    try:
        val = path.read_text(encoding="utf-8").strip()
        return val if val else None
    except OSError:
        return None


def read_sysfs_gpu_snapshot(*, drm_root: Path = Path("/sys/class/drm")) -> list[dict[str, Any]]:
    """Read dGPU/iGPU VRAM & GTT directly from Linux sysfs without external packages."""
    if not drm_root.is_dir():
        return []
    card_re = re.compile(r"^card(\d+)$")
    cards: list[tuple[int, Path]] = []
    try:
        for entry in drm_root.iterdir():
            m = card_re.match(entry.name)
            if m:
                cards.append((int(m.group(1)), entry))
    except OSError:
        return []
    cards.sort(key=lambda item: item[0])

    gpus: list[dict[str, Any]] = []
    for _idx, card_path in cards:
        device_dir = card_path / "device"
        if not device_dir.is_dir():
            continue
        vram_used = _read_sysfs_int(device_dir / "mem_info_vram_used")
        vram_total = _read_sysfs_int(device_dir / "mem_info_vram_total")
        gtt_used = _read_sysfs_int(device_dir / "mem_info_gtt_used")
        gtt_total = _read_sysfs_int(device_dir / "mem_info_gtt_total")
        gpu_busy = _read_sysfs_int(device_dir / "gpu_busy_percent")
        device_id = (_read_sysfs_text(device_dir / "device") or "").lower()
        if vram_total is None and not device_id:
            continue

        total_mib = round(vram_total / (1024 * 1024), 1) if vram_total is not None else 0.0
        role = "dgpu" if total_mib >= 12000.0 or device_id == "0x744c" else "igpu"
        gpus.append(
            {
                "card": card_path.name,
                "role": role,
                "device_id": device_id or None,
                "vram_used_mib": round(vram_used / (1024 * 1024), 1)
                if vram_used is not None
                else None,
                "vram_total_mib": total_mib if vram_total is not None else None,
                "gtt_used_mib": round(gtt_used / (1024 * 1024), 1)
                if gtt_used is not None
                else None,
                "gtt_total_mib": round(gtt_total / (1024 * 1024), 1)
                if gtt_total is not None
                else None,
                "gpu_busy_percent": gpu_busy,
            }
        )
    return gpus


async def sample_gpu_telemetry(
    gateway_client: httpx.AsyncClient | None,
    *,
    gateway_url: str,
    gateway_token: str | None = None,
    drm_root: Path = Path("/sys/class/drm"),
) -> dict[str, Any]:
    """Sample GPU telemetry from Gateway ``/v1/overview?include_host=1`` or sysfs fallback."""
    headers: dict[str, str] = {}
    if gateway_token:
        headers["Authorization"] = f"Bearer {gateway_token}"

    gpus: list[dict[str, Any]] = []
    source = "sysfs"

    if gateway_client is not None:
        try:
            resp = await gateway_client.get(
                f"{gateway_url}/v1/overview",
                params={"include_host": "1"},
                headers=headers,
                timeout=5.0,
            )
            if resp.status_code == 200:
                payload = resp.json()
                host_info = payload.get("inference_host") or payload.get("host") or {}
                raw_gpus = host_info.get("gpus") if isinstance(host_info, dict) else None
                if isinstance(raw_gpus, list) and raw_gpus:
                    gpus = raw_gpus
                    source = "gateway_overview"
        except Exception:
            pass

    if not gpus:
        gpus = read_sysfs_gpu_snapshot(drm_root=drm_root)

    dgpu = next((g for g in gpus if str(g.get("role", "")).lower() == "dgpu"), None)
    igpu = next((g for g in gpus if str(g.get("role", "")).lower() == "igpu"), None)
    igpu_vram = igpu.get("vram_used_mib") if isinstance(igpu, dict) else None
    igpu_total = igpu.get("vram_total_mib") if isinstance(igpu, dict) else None
    budget_mib = (
        float(igpu_total) if isinstance(igpu_total, (int, float)) else DEFAULT_IGPU_UMA_BUDGET_MIB
    )

    return {
        "source": source,
        "gpus": gpus,
        "dgpu_vram_used_mib": dgpu.get("vram_used_mib") if isinstance(dgpu, dict) else None,
        "dgpu_vram_total_mib": dgpu.get("vram_total_mib") if isinstance(dgpu, dict) else None,
        "igpu_vram_used_mib": igpu_vram,
        "igpu_vram_total_mib": igpu_total,
        "igpu_gtt_used_mib": igpu.get("gtt_used_mib") if isinstance(igpu, dict) else None,
        "igpu_within_uma_budget": (
            float(igpu_vram) <= budget_mib if isinstance(igpu_vram, (int, float)) else None
        ),
    }


async def run_streaming_chat_turn(
    client: httpx.AsyncClient,
    *,
    router_url: str,
    model: str,
    messages: list[dict[str, str]],
    max_tokens: int,
    temperature: float = 0.0,
    reasoning_effort: str | None = None,
    timeout: float = 600.0,
) -> dict[str, Any]:
    """Execute one SSE ``/v1/chat/completions`` turn and measure TTFT, E2E, and tok/s."""
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if reasoning_effort is not None:
        payload["reasoning_effort"] = reasoning_effort

    t0 = time.perf_counter()
    first_token_t: float | None = None
    chunks_text: list[str] = []
    prompt_tokens = 0
    completion_tokens = 0
    cached_tokens = 0

    try:
        async with client.stream(
            "POST",
            f"{router_url}/v1/chat/completions",
            json=payload,
            headers={"X-Client-Id": "bench-working-spec"},
            timeout=timeout,
        ) as resp:
            status_code = resp.status_code
            if status_code != 200:
                raw_err = await resp.aread()
                return {
                    "ok": False,
                    "status_code": status_code,
                    "error": raw_err.decode("utf-8", errors="replace")[:240],
                    "ttft_ms": 0.0,
                    "e2e_s": round(time.perf_counter() - t0, 4),
                    "prompt_tokens": 0,
                    "cached_tokens": 0,
                    "completion_tokens": 0,
                    "tg_tok_s": 0.0,
                    "assistant_text": "",
                }

            async for line in resp.aiter_lines():
                stripped = line.strip()
                if not stripped.startswith("data:"):
                    continue
                data_str = stripped[5:].strip()
                if not data_str or data_str == "[DONE]":
                    continue
                try:
                    event = json.loads(data_str)
                except json.JSONDecodeError:
                    continue

                usage = event.get("usage")
                if isinstance(usage, dict):
                    prompt_tokens = int(usage.get("prompt_tokens") or prompt_tokens)
                    completion_tokens = int(usage.get("completion_tokens") or completion_tokens)
                    details = usage.get("prompt_tokens_details")
                    if isinstance(details, dict):
                        cached_tokens = int(
                            details.get("cached_tokens")
                            or details.get("cache_read_input_tokens")
                            or cached_tokens
                        )

                choices = event.get("choices")
                if isinstance(choices, list) and choices:
                    delta = choices[0].get("delta") if isinstance(choices[0], dict) else None
                    if isinstance(delta, dict):
                        piece = delta.get("content") or delta.get("reasoning_content") or ""
                        if isinstance(piece, str) and piece:
                            if first_token_t is None:
                                first_token_t = time.perf_counter()
                            if isinstance(delta.get("content"), str):
                                chunks_text.append(delta["content"])
    except Exception as exc:
        return {
            "ok": False,
            "status_code": 0,
            "error": str(exc),
            "ttft_ms": 0.0,
            "e2e_s": round(time.perf_counter() - t0, 4),
            "prompt_tokens": 0,
            "cached_tokens": 0,
            "completion_tokens": 0,
            "tg_tok_s": 0.0,
            "assistant_text": "",
        }

    t1 = time.perf_counter()
    e2e_s = max(1e-6, t1 - t0)
    ttft_s = (first_token_t - t0) if first_token_t is not None else e2e_s
    ttft_ms = ttft_s * 1000.0
    assistant_text = "".join(chunks_text)
    if completion_tokens <= 0 and assistant_text:
        completion_tokens = _count_tokens(assistant_text)
    if prompt_tokens <= 0:
        prompt_tokens = sum(_count_tokens(m.get("content", "")) for m in messages)

    decode_s = max(e2e_s - ttft_s, 1e-4)
    tg_tok_s = (completion_tokens / decode_s) if completion_tokens > 0 else 0.0

    return {
        "ok": True,
        "status_code": 200,
        "ttft_ms": round(ttft_ms, 2),
        "e2e_s": round(e2e_s, 4),
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "completion_tokens": completion_tokens,
        "tg_tok_s": round(tg_tok_s, 2),
        "assistant_text": assistant_text,
    }


def _evaluate_tier_budget(row: dict[str, Any]) -> bool:
    if row["error_count"] > 0:
        return False
    return (
        row["cold_ttft_ms"] <= 15000.0
        and row["hot_ttft_ms_p95"] <= 3000.0
        and row["tg_tok_s_mean"] >= 10.0
    )


async def run_context_scaling_suite(
    client: httpx.AsyncClient,
    *,
    router_url: str,
    tiers: list[ContextTierSpec],
    hot_turns: int,
    max_tokens: int,
    timeout: float,
    nonce: str,
) -> dict[str, Any]:
    """Suite 1: Context-size scaling & cold vs. hot-turn rate across Strata tiers."""
    results: list[dict[str, Any]] = []
    for spec in tiers:
        base_prompt, est_tokens = build_synthetic_prompt(
            spec.target_tokens, tier=spec.tier, nonce=nonce
        )
        messages: list[dict[str, str]] = [{"role": "user", "content": base_prompt}]

        # Turn 1: cold prefill
        cold = await run_streaming_chat_turn(
            client,
            router_url=router_url,
            model=DEFAULT_CHAT_MODEL,
            messages=messages,
            max_tokens=max_tokens,
            timeout=timeout,
        )
        cold_prompt_tokens = cold["prompt_tokens"] or est_tokens
        cold_ttft_s = max(cold["ttft_ms"] / 1000.0, 1e-6)
        pp_tok_s = round(cold_prompt_tokens / cold_ttft_s, 1) if cold["ok"] else 0.0

        messages.append(
            {
                "role": "assistant",
                "content": cold["assistant_text"] or "Computes a bounded sliding-window mean.",
            }
        )

        # Turns 2..N+1: hot KV-cache prefix reuse
        hot_records: list[dict[str, Any]] = []
        for idx in range(hot_turns):
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Follow-up {idx + 1}: confirm the complexity in one brief sentence "
                        f"(tier={spec.tier})."
                    ),
                }
            )
            hot = await run_streaming_chat_turn(
                client,
                router_url=router_url,
                model=DEFAULT_CHAT_MODEL,
                messages=messages,
                max_tokens=max_tokens,
                timeout=timeout,
            )
            hot_records.append(hot)
            messages.append(
                {
                    "role": "assistant",
                    "content": hot["assistant_text"] or "O(n) time and O(1) extra space.",
                }
            )

        ok_hot = [r for r in hot_records if r["ok"]]
        hot_ttfts = [r["ttft_ms"] for r in ok_hot]
        hot_e2es = [r["e2e_s"] for r in ok_hot]
        hot_tgs = [r["tg_tok_s"] for r in ok_hot]
        reuse_ratios = [
            (r["cached_tokens"] / r["prompt_tokens"])
            for r in ok_hot
            if r["prompt_tokens"] > 0 and r["cached_tokens"] > 0
        ]

        hot_e2e_mean = (sum(hot_e2es) / len(hot_e2es)) if hot_e2es else 0.0
        hot_ttft_mean = (sum(hot_ttfts) / len(hot_ttfts)) if hot_ttfts else 0.0
        tg_mean = (sum(hot_tgs) / len(hot_tgs)) if hot_tgs else 0.0
        errors = (0 if cold["ok"] else 1) + sum(1 for r in hot_records if not r["ok"])

        row: dict[str, Any] = {
            "tier": spec.tier,
            "profile": spec.profile,
            "target_tokens": spec.target_tokens,
            "cold_prompt_tokens": cold_prompt_tokens,
            "cold_ttft_ms": round(cold["ttft_ms"], 2),
            "cold_e2e_s": round(cold["e2e_s"], 4),
            "pp_tok_s": pp_tok_s,
            "hot_turns": len(hot_records),
            "hot_ttft_ms_p50": round(percentile(hot_ttfts, 50.0), 2),
            "hot_ttft_ms_p95": round(percentile(hot_ttfts, 95.0), 2),
            "hot_ttft_ms_mean": round(hot_ttft_mean, 2),
            "hot_e2e_s_p50": round(percentile(hot_e2es, 50.0), 4),
            "hot_e2e_s_p95": round(percentile(hot_e2es, 95.0), 4),
            "hot_e2e_s_mean": round(hot_e2e_mean, 4),
            "tg_tok_s_p50": round(percentile(hot_tgs, 50.0), 2),
            "tg_tok_s_mean": round(tg_mean, 2),
            "hot_turns_per_min": round(60.0 / hot_e2e_mean, 2) if hot_e2e_mean > 0 else 0.0,
            "kv_cache_reuse_ratio": (
                round(sum(reuse_ratios) / len(reuse_ratios), 3) if reuse_ratios else 0.0
            ),
            "error_count": errors,
        }
        row["within_interactive_budget"] = _evaluate_tier_budget(row)
        results.append(row)

    passing_tiers = [r for r in results if r["within_interactive_budget"]]
    recommended = passing_tiers[-1]["tier"] if passing_tiers else None
    return {
        "tiers": results,
        "recommended_context_ceiling": recommended,
        "budget_criteria": "cold_ttft_ms <= 15000, hot_ttft_ms_p95 <= 3000, tg_tok_s >= 10",
    }


async def _timed_post(
    client: httpx.AsyncClient,
    *,
    url: str,
    json_body: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
) -> tuple[bool, float, int]:
    t0 = time.perf_counter()
    try:
        resp = await client.post(url, json=json_body, headers=headers, timeout=timeout)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return resp.status_code == 200, elapsed_ms, resp.status_code
    except Exception:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return False, elapsed_ms, 0


def _summarize_latencies(
    name: str,
    *,
    backend: str,
    endpoint: str,
    samples: list[tuple[bool, float, int]],
) -> dict[str, Any]:
    ok_latencies = [lat for ok, lat, _ in samples if ok]
    all_latencies = [lat for _, lat, _ in samples]
    mean_ms = (sum(ok_latencies) / len(ok_latencies)) if ok_latencies else 0.0
    return {
        "profile": name,
        "backend": backend,
        "endpoint": endpoint,
        "runs": len(samples),
        "ok_count": len(ok_latencies),
        "error_count": len(samples) - len(ok_latencies),
        "p50_ms": round(percentile(ok_latencies or all_latencies, 50.0), 2),
        "p95_ms": round(percentile(ok_latencies or all_latencies, 95.0), 2),
        "mean_ms": round(mean_ms, 2),
        "runs_per_min": round(60000.0 / mean_ms, 2) if mean_ms > 0 else 0.0,
    }


async def run_workflow_profiles_suite(
    client: httpx.AsyncClient,
    *,
    router_url: str,
    runs: int,
    timeout: float,
) -> dict[str, Any]:
    """Suite 2: Representative MyPAI workflow profiles (chat JSON, tiny judge, Zed FIM)."""
    chat_samples: list[tuple[bool, float, int]] = []
    tiny_samples: list[tuple[bool, float, int]] = []
    fim_samples: list[tuple[bool, float, int]] = []

    for idx in range(runs):
        chat_samples.append(
            await _timed_post(
                client,
                url=f"{router_url}/v1/chat/completions",
                json_body={
                    "model": DEFAULT_CHAT_MODEL,
                    "messages": [
                        {
                            "role": "system",
                            "content": "Return compact JSON with keys: category, priority.",
                        },
                        {
                            "role": "user",
                            "content": (
                                f"Synthetic harvest card #{idx}: verify FIM latency metrics "
                                "and emit JSON only."
                            ),
                        },
                    ],
                    "max_tokens": 96,
                    "temperature": 0.0,
                    "stream": False,
                },
                headers={"X-Client-Id": "bench-working-spec"},
                timeout=timeout,
            )
        )

        tiny_samples.append(
            await _timed_post(
                client,
                url=f"{router_url}/v1/chat/completions",
                json_body={
                    "model": DEFAULT_TINY_MODEL,
                    "reasoning_effort": "none",
                    "messages": [
                        {
                            "role": "user",
                            "content": (
                                f"Classify item #{idx} as non_private or private_required: "
                                "'Update local-fim Zed settings.json'."
                            ),
                        }
                    ],
                    "max_tokens": 48,
                    "temperature": 0.0,
                    "stream": False,
                },
                headers={"X-Client-Id": "bench-working-spec"},
                timeout=timeout,
            )
        )

        fim_samples.append(
            await _timed_post(
                client,
                url=f"{router_url}/v1/completions",
                json_body={
                    "model": DEFAULT_FIM_MODEL,
                    "prompt": (
                        "<|fim_prefix|>def add(a: int, b: int) -> int:\n"
                        "    return <|fim_suffix|>\n<|fim_middle|>"
                    ),
                    "max_tokens": 48,
                    "temperature": 0.0,
                    "stop": list(QWEN_FIM_STOPS),
                    "stream": False,
                },
                headers={
                    "Authorization": "Bearer local-router",
                    "User-Agent": "Zed/0.232.0 (linux; x86_64)",
                },
                timeout=timeout,
            )
        )

    profiles = [
        _summarize_latencies(
            "workflow_json_chat",
            backend=f"chat ({DEFAULT_CHAT_MODEL}, dGPU :20080)",
            endpoint="/v1/chat/completions",
            samples=chat_samples,
        ),
        _summarize_latencies(
            "tiny_judge_haiku",
            backend=f"tiny ({DEFAULT_TINY_MODEL}, iGPU :20081)",
            endpoint="/v1/chat/completions",
            samples=tiny_samples,
        ),
        _summarize_latencies(
            "fim_inline_edit",
            backend=f"fim ({DEFAULT_FIM_MODEL}, iGPU :20083)",
            endpoint="/v1/completions",
            samples=fim_samples,
        ),
    ]
    return {"profiles": profiles}


async def run_heterogeneous_contention_suite(
    client: httpx.AsyncClient,
    *,
    router_url: str,
    gateway_client: httpx.AsyncClient | None,
    gateway_url: str,
    gateway_token: str | None,
    drm_root: Path,
    timeout: float,
) -> dict[str, Any]:
    """Suite 3: Concurrent dGPU Strata + iGPU (tiny, embedding, fim) + CPU (tts) burst."""
    baseline_gpu = await sample_gpu_telemetry(
        gateway_client,
        gateway_url=gateway_url,
        gateway_token=gateway_token,
        drm_root=drm_root,
    )

    async def _run_repeated(coro_factory: Any, count: int) -> list[tuple[bool, float, int]]:
        out: list[tuple[bool, float, int]] = []
        for idx in range(count):
            out.append(await coro_factory(idx))
        return out

    strata_task = _run_repeated(
        lambda idx: _timed_post(
            client,
            url=f"{router_url}/v1/chat/completions",
            json_body={
                "model": DEFAULT_CHAT_MODEL,
                "messages": [
                    {
                        "role": "user",
                        "content": f"Synthetic contention check #{idx}: reply with OK.",
                    }
                ],
                "max_tokens": 32,
                "temperature": 0.0,
                "stream": False,
            },
            headers={"X-Client-Id": "bench-working-spec"},
            timeout=timeout,
        ),
        2,
    )
    tiny_task = _run_repeated(
        lambda idx: _timed_post(
            client,
            url=f"{router_url}/v1/chat/completions",
            json_body={
                "model": DEFAULT_TINY_MODEL,
                "reasoning_effort": "none",
                "messages": [{"role": "user", "content": f"Judge #{idx}: reply PASS."}],
                "max_tokens": 16,
                "temperature": 0.0,
                "stream": False,
            },
            headers={"X-Client-Id": "bench-working-spec"},
            timeout=timeout,
        ),
        4,
    )
    emb_task = _run_repeated(
        lambda idx: _timed_post(
            client,
            url=f"{router_url}/v1/embeddings",
            json_body={
                "model": DEFAULT_EMBEDDING_MODEL,
                "input": f"Synthetic embedding benchmark vector #{idx}.",
            },
            headers={"X-Client-Id": "bench-working-spec"},
            timeout=timeout,
        ),
        4,
    )
    fim_task = _run_repeated(
        lambda _idx: _timed_post(
            client,
            url=f"{router_url}/v1/completions",
            json_body={
                "model": DEFAULT_FIM_MODEL,
                "prompt": "<|fim_prefix|>x = 1 + <|fim_suffix|>\n<|fim_middle|>",
                "max_tokens": 16,
                "temperature": 0.0,
                "stop": list(QWEN_FIM_STOPS),
                "stream": False,
            },
            headers={"User-Agent": "Zed/0.232.0"},
            timeout=timeout,
        ),
        4,
    )
    tts_task = _run_repeated(
        lambda idx: _timed_post(
            client,
            url=f"{router_url}/v1/audio/speech",
            json_body={
                "model": DEFAULT_TTS_MODEL,
                "input": f"Synthetic benchmark audio check {idx}.",
                "response_format": "wav",
            },
            headers={"X-Client-Id": "bench-working-spec"},
            timeout=timeout,
        ),
        2,
    )

    t0 = time.perf_counter()
    strata_res, tiny_res, emb_res, fim_res, tts_res = await asyncio.gather(
        strata_task, tiny_task, emb_task, fim_task, tts_task
    )
    wall_s = round(time.perf_counter() - t0, 4)

    peak_gpu = await sample_gpu_telemetry(
        gateway_client,
        gateway_url=gateway_url,
        gateway_token=gateway_token,
        drm_root=drm_root,
    )

    backends = [
        _summarize_latencies(
            "dgpu_strata",
            backend="hip0 (:20080)",
            endpoint="/v1/chat/completions",
            samples=strata_res,
        ),
        _summarize_latencies(
            "igpu_tiny",
            backend="Vulkan0 (:20081)",
            endpoint="/v1/chat/completions",
            samples=tiny_res,
        ),
        _summarize_latencies(
            "igpu_embedding", backend="Vulkan0 (:20082)", endpoint="/v1/embeddings", samples=emb_res
        ),
        _summarize_latencies(
            "igpu_fim", backend="Vulkan0 (:20083)", endpoint="/v1/completions", samples=fim_res
        ),
        _summarize_latencies(
            "cpu_tts", backend="CPU (:20095)", endpoint="/v1/audio/speech", samples=tts_res
        ),
    ]

    dgpu_delta_mib: float | None = None
    if isinstance(baseline_gpu.get("dgpu_vram_used_mib"), (int, float)) and isinstance(
        peak_gpu.get("dgpu_vram_used_mib"), (int, float)
    ):
        dgpu_delta_mib = round(
            float(peak_gpu["dgpu_vram_used_mib"]) - float(baseline_gpu["dgpu_vram_used_mib"]),
            1,
        )

    return {
        "wall_s": wall_s,
        "backends": backends,
        "gpu_baseline": baseline_gpu,
        "gpu_after_burst": peak_gpu,
        "dgpu_vram_delta_mib": dgpu_delta_mib,
        "igpu_within_uma_budget": peak_gpu.get("igpu_within_uma_budget"),
    }


async def run_queue_concurrency_suite(
    client: httpx.AsyncClient,
    *,
    router_url: str,
    batch_size: int = 4,
    timeout: float = 600.0,
) -> dict[str, Any]:
    """Suite 4: Measure Strata queueing at concurrency=1 vs concurrency=2."""
    arms: list[dict[str, Any]] = []
    for conc in (1, 2):
        sem = asyncio.Semaphore(conc)

        async def _call(idx: int) -> tuple[bool, float, int]:
            async with sem:
                return await _timed_post(
                    client,
                    url=f"{router_url}/v1/chat/completions",
                    json_body={
                        "model": DEFAULT_CHAT_MODEL,
                        "messages": [
                            {
                                "role": "user",
                                "content": f"Queue test c={conc} #{idx}: respond with one word.",
                            }
                        ],
                        "max_tokens": 32,
                        "temperature": 0.0,
                        "stream": False,
                    },
                    headers={"X-Client-Id": "bench-working-spec"},
                    timeout=timeout,
                )

        t0 = time.perf_counter()
        samples = await asyncio.gather(*(_call(i) for i in range(batch_size)))
        wall_s = max(1e-6, time.perf_counter() - t0)
        ok_lat = [lat for ok, lat, _ in samples if ok]
        all_lat = [lat for _, lat, _ in samples]
        lat_ref = ok_lat or all_lat
        arms.append(
            {
                "concurrency": conc,
                "batch_size": batch_size,
                "ok_count": len(ok_lat),
                "error_count": len(samples) - len(ok_lat),
                "p50_ms": round(percentile(lat_ref, 50.0), 2),
                "p95_ms": round(percentile(lat_ref, 95.0), 2),
                "max_ms": round(max(lat_ref) if lat_ref else 0.0, 2),
                "wall_s": round(wall_s, 4),
                "throughput_rpm": round((len(ok_lat) / wall_s) * 60.0, 2),
            }
        )

    c1, c2 = arms[0], arms[1]
    p95_ratio = round(c2["p95_ms"] / c1["p95_ms"], 2) if c1["p95_ms"] > 0 else 0.0
    wait_overhead_ms = round(c2["p95_ms"] - c1["p95_ms"], 2)
    return {
        "arms": arms,
        "queue_p95_inflation_ratio": p95_ratio,
        "queue_wait_overhead_ms": wait_overhead_ms,
    }


def render_working_spec_markdown(report: dict[str, Any]) -> str:
    """Render MkDocs-ready Markdown Working Specification & Performance Envelope tables."""
    s1 = report["suites"]["context_scaling"]
    s2 = report["suites"]["workflow_profiles"]
    s3 = report["suites"]["heterogeneous_contention"]
    s4 = report["suites"]["queue_concurrency"]

    lines: list[str] = [
        "### Working Specification & Performance Envelope",
        "",
        f"> Mode: `{report['mode']}` · Router: `{report['router_url']}` · Generated: `{report['generated_at']}`",
        "",
        "#### 1. Context-Size Scaling & Cold vs. Hot-Turn Rate (`local-chat-strata` `:20080`)",
        "",
        "| Tier | Profile | Cold Tokens | Cold TTFT (ms) | `pp` (tok/s) | Hot TTFT p50/p95 (ms) | Hot E2E (s) | `tg` (tok/s) | Hot Rate (turns/min) | Budget |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |",
    ]
    for row in s1["tiers"]:
        status = "PASS" if row["within_interactive_budget"] else "OVER"
        lines.append(
            f"| `{row['tier']}` | {row['profile']} | {row['cold_prompt_tokens']} | "
            f"{row['cold_ttft_ms']:.1f} | {row['pp_tok_s']:.1f} | "
            f"{row['hot_ttft_ms_p50']:.1f} / {row['hot_ttft_ms_p95']:.1f} | "
            f"{row['hot_e2e_s_mean']:.2f} | {row['tg_tok_s_mean']:.1f} | "
            f"{row['hot_turns_per_min']:.1f} | {status} |"
        )

    lines.extend(
        [
            "",
            f"- **Empirical recommended context ceiling:** `{s1.get('recommended_context_ceiling') or 'none'}` ({s1.get('budget_criteria', '')})",
            "",
            "#### 2. Representative MyPAI Workflow Profiles",
            "",
            "| Workflow Profile | Backend / Device | Runs | p50 (ms) | p95 (ms) | Sustained (runs/min) |",
            "| :--- | :--- | ---: | ---: | ---: | ---: |",
        ]
    )
    for prof in s2["profiles"]:
        lines.append(
            f"| `{prof['profile']}` | {prof['backend']} | {prof['ok_count']}/{prof['runs']} | "
            f"{prof['p50_ms']:.1f} | {prof['p95_ms']:.1f} | {prof['runs_per_min']:.1f} |"
        )

    gpu_after = s3.get("gpu_after_burst") or {}
    lines.extend(
        [
            "",
            "#### 3. Heterogeneous Parallel Contention (`dGPU` + `iGPU` + `CPU`)",
            "",
            "| Stream | Device / Port | Runs | p50 (ms) | p95 (ms) |",
            "| :--- | :--- | ---: | ---: | ---: |",
        ]
    )
    for b in s3["backends"]:
        lines.append(
            f"| `{b['profile']}` | {b['backend']} | {b['ok_count']}/{b['runs']} | "
            f"{b['p50_ms']:.1f} | {b['p95_ms']:.1f} |"
        )

    lines.extend(
        [
            "",
            f"- **dGPU VRAM (`hip0`):** `{gpu_after.get('dgpu_vram_used_mib')}` / `{gpu_after.get('dgpu_vram_total_mib')}` MiB (delta `{s3.get('dgpu_vram_delta_mib')}` MiB)",
            f"- **iGPU UMA (`Vulkan0`):** `{gpu_after.get('igpu_vram_used_mib')}` / `{gpu_after.get('igpu_vram_total_mib')}` MiB (GTT `{gpu_after.get('igpu_gtt_used_mib')}` MiB, within budget: `{s3.get('igpu_within_uma_budget')}`, source: `{gpu_after.get('source')}`)",
            "",
            "#### 4. Queue & Concurrency Envelope (`local-chat-strata`)",
            "",
            "| Concurrency | Batch | p50 (ms) | p95 (ms) | Max (ms) | Wall (s) | Throughput (runs/min) |",
            "| ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for arm in s4["arms"]:
        lines.append(
            f"| `{arm['concurrency']}` | {arm['ok_count']}/{arm['batch_size']} | "
            f"{arm['p50_ms']:.1f} | {arm['p95_ms']:.1f} | {arm['max_ms']:.1f} | "
            f"{arm['wall_s']:.2f} | {arm['throughput_rpm']:.1f} |"
        )
    lines.extend(
        [
            "",
            f"- **Queue overhead (`concurrency=2` vs `1`):** p95 inflation `{s4['queue_p95_inflation_ratio']}x` (`+{s4['queue_wait_overhead_ms']:.1f} ms` queue wait), confirming `EVAL_CONCURRENCY=1`, Dagu `local` `maxConcurrency=1`, and `task.maxConcurrency=2`.",
        ]
    )
    return "\n".join(lines) + "\n"


def create_offline_selftest_transports() -> tuple[httpx.MockTransport, httpx.MockTransport]:
    """Build deterministic hermetic MockTransports for offline-selftest execution."""
    strata_lock = asyncio.Lock()

    async def _router_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/embeddings":
            await asyncio.sleep(0.002)
            return httpx.Response(
                200,
                json={
                    "data": [{"embedding": [0.1] * 128, "index": 0}],
                    "usage": {"prompt_tokens": 12},
                },
            )
        if path == "/v1/audio/speech":
            await asyncio.sleep(0.004)
            return httpx.Response(
                200,
                content=b"RIFF\x24\x00\x00\x00WAVEfmt ",
                headers={"Content-Type": "audio/wav"},
            )
        if path == "/v1/completions":
            await asyncio.sleep(0.003)
            return httpx.Response(
                200,
                json={
                    "id": "cmpl-selftest",
                    "object": "text_completion",
                    "model": DEFAULT_FIM_MODEL,
                    "choices": [{"text": "a + b", "index": 0, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 3, "total_tokens": 23},
                },
            )
        if path == "/v1/chat/completions":
            body = json.loads(request.content.decode("utf-8"))
            model = str(body.get("model") or DEFAULT_CHAT_MODEL)
            is_stream = bool(body.get("stream", False))
            messages = body.get("messages") or []
            is_hot = len(messages) > 1

            if "nanbeige" in model or model == "tiny":
                await asyncio.sleep(0.003)
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": '{"verdict":"non_private"}',
                                }
                            }
                        ],
                        "usage": {"prompt_tokens": 32, "completion_tokens": 10},
                    },
                )

            async with strata_lock:
                # Scale simulated latency realistically with prompt tokens and cold vs hot
                est_tokens = max(
                    32, sum(_count_tokens(str(m.get("content", ""))) for m in messages)
                )
                if not is_stream:
                    await asyncio.sleep(0.015)
                    return httpx.Response(
                        200,
                        json={
                            "choices": [
                                {
                                    "message": {
                                        "role": "assistant",
                                        "content": '{"category":"ops","priority":2}',
                                    }
                                }
                            ],
                            "usage": {"prompt_tokens": est_tokens, "completion_tokens": 16},
                        },
                    )

                # Simulated cold prefill (~0.25 ms per 1k tokens) vs hot KV reuse (~2 ms fixed)
                prefill_s = 0.002 if is_hot else min(0.05, 0.002 + (est_tokens / 1000.0) * 0.0004)
                cached = int(est_tokens * 0.9) if is_hot else 0
                await asyncio.sleep(prefill_s)
                chunk1 = json.dumps({"choices": [{"delta": {"content": "Synthetic "}, "index": 0}]})
                chunk2 = json.dumps(
                    {"choices": [{"delta": {"content": "summary OK."}, "index": 0}]}
                )
                usage_chunk = json.dumps(
                    {
                        "choices": [],
                        "usage": {
                            "prompt_tokens": est_tokens,
                            "completion_tokens": 24,
                            "prompt_tokens_details": {"cached_tokens": cached},
                        },
                    }
                )
                await asyncio.sleep(0.004)
                sse = (
                    f"data: {chunk1}\n\ndata: {chunk2}\n\ndata: {usage_chunk}\n\ndata: [DONE]\n\n"
                ).encode("utf-8")
                return httpx.Response(
                    200,
                    content=sse,
                    headers={"Content-Type": "text/event-stream"},
                )
        return httpx.Response(404, json={"error": "not found"})

    async def _gateway_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/overview":
            return httpx.Response(
                200,
                json={
                    "inference_host": {
                        "gpus": [
                            {
                                "card": "card1",
                                "role": "dgpu",
                                "vram_used_mib": 24116.0,
                                "vram_total_mib": 24560.0,
                                "gtt_used_mib": 65.0,
                            },
                            {
                                "card": "card2",
                                "role": "igpu",
                                "vram_used_mib": 4605.0,
                                "vram_total_mib": 8192.0,
                                "gtt_used_mib": 820.0,
                            },
                        ]
                    }
                },
            )
        return httpx.Response(404)

    return httpx.MockTransport(_router_handler), httpx.MockTransport(_gateway_handler)


async def run_benchmark(
    *,
    mode: str = "offline-selftest",
    router_url: str = DEFAULT_ROUTER_URL,
    gateway_url: str = DEFAULT_GATEWAY_URL,
    tier_names: list[str] | None = None,
    hot_turns: int = 4,
    workflow_runs: int = 3,
    max_tokens: int = 64,
    timeout: float = 600.0,
    router_client: httpx.AsyncClient | None = None,
    gateway_client: httpx.AsyncClient | None = None,
    drm_root: Path = Path("/sys/class/drm"),
) -> dict[str, Any]:
    """Execute all 4 working-spec benchmark suites and return structured JSON report."""
    safe_router_url = validate_loopback_url(router_url, label="router_url")
    safe_gateway_url = validate_loopback_url(gateway_url, label="gateway_url")

    selected_tiers: list[ContextTierSpec] = []
    if tier_names:
        for name in tier_names:
            key = name.strip().lower()
            if key not in _TIER_MAP:
                raise ValueError(
                    f"Unknown context tier {name!r}; expected one of {list(_TIER_MAP)}"
                )
            selected_tiers.append(_TIER_MAP[key])
    else:
        selected_tiers = list(CONTEXT_TIERS)

    nonce = f"{int(time.time())}"
    gw_token = os.environ.get("PRINCIPAL_GATEWAY_TOKEN") or None

    owns_router = router_client is None
    owns_gateway = gateway_client is None

    if mode == "offline-selftest" and router_client is None and gateway_client is None:
        r_tr, g_tr = create_offline_selftest_transports()
        router_client = httpx.AsyncClient(transport=r_tr)
        gateway_client = httpx.AsyncClient(transport=g_tr)
    else:
        if router_client is None:
            router_client = httpx.AsyncClient()
        if gateway_client is None:
            gateway_client = httpx.AsyncClient()

    try:
        s1 = await run_context_scaling_suite(
            router_client,
            router_url=safe_router_url,
            tiers=selected_tiers,
            hot_turns=max(1, hot_turns),
            max_tokens=max_tokens,
            timeout=timeout,
            nonce=nonce,
        )
        s2 = await run_workflow_profiles_suite(
            router_client,
            router_url=safe_router_url,
            runs=max(1, workflow_runs),
            timeout=timeout,
        )
        s3 = await run_heterogeneous_contention_suite(
            router_client,
            router_url=safe_router_url,
            gateway_client=gateway_client,
            gateway_url=safe_gateway_url,
            gateway_token=gw_token,
            drm_root=drm_root,
            timeout=timeout,
        )
        s4 = await run_queue_concurrency_suite(
            router_client,
            router_url=safe_router_url,
            batch_size=4,
            timeout=timeout,
        )
    finally:
        if owns_router and router_client is not None:
            await router_client.aclose()
        if owns_gateway and gateway_client is not None:
            await gateway_client.aclose()

    report: dict[str, Any] = {
        "schema_version": 1,
        "mode": mode,
        "router_url": safe_router_url,
        "gateway_url": safe_gateway_url,
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "suites": {
            "context_scaling": s1,
            "workflow_profiles": s2,
            "heterogeneous_contention": s3,
            "queue_concurrency": s4,
        },
    }
    report["markdown"] = render_working_spec_markdown(report)
    return report


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the MyPAI Phase 15 Working-Spec Stress Benchmark."
    )
    parser.add_argument(
        "--mode",
        choices=("offline-selftest", "live"),
        default="offline-selftest",
        help="Execution mode: hermetic offline simulation or live loopback services.",
    )
    parser.add_argument(
        "--router-url",
        default=DEFAULT_ROUTER_URL,
        help=f"Loopback local-router URL (default: {DEFAULT_ROUTER_URL})",
    )
    parser.add_argument(
        "--gateway-url",
        default=DEFAULT_GATEWAY_URL,
        help=f"Loopback principal gateway URL (default: {DEFAULT_GATEWAY_URL})",
    )
    parser.add_argument(
        "--tiers",
        default="",
        help="Comma-separated context tiers (e.g. 2k,8k,12k,16k,32k,48k,64k).",
    )
    parser.add_argument(
        "--hot-turns",
        type=int,
        default=4,
        help="Hot KV-reuse follow-up turns per tier (default: 4, i.e. Turns 2-5).",
    )
    parser.add_argument(
        "--workflow-runs",
        type=int,
        default=3,
        help="Iterations per representative workflow profile (default: 3).",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=64,
        help="Max output tokens for Strata scaling turns (default: 64).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=600.0,
        help="Per-request HTTP timeout in seconds (default: 600.0).",
    )
    parser.add_argument(
        "--json-out",
        default="",
        help="Optional path to write full JSON benchmark report.",
    )
    parser.add_argument(
        "--markdown-out",
        default="",
        help="Optional path to write rendered Markdown Working Specification snippet.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    tiers = [t.strip() for t in args.tiers.split(",") if t.strip()] if args.tiers else None
    try:
        report = asyncio.run(
            run_benchmark(
                mode=args.mode,
                router_url=args.router_url,
                gateway_url=args.gateway_url,
                tier_names=tiers,
                hot_turns=args.hot_turns,
                workflow_runs=args.workflow_runs,
                max_tokens=args.max_tokens,
                timeout=args.timeout,
            )
        )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if args.json_out:
        out_json = Path(args.json_out)
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if args.markdown_out:
        out_md = Path(args.markdown_out)
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(report["markdown"], encoding="utf-8")

    print(report["markdown"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
