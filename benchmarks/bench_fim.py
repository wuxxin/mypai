#!/usr/bin/env python3
"""Live A/B FIM benchmark harness for fast iGPU autocomplete models.

Compares candidate Fill-in-the-Middle (FIM) models — ``Qwen2.5-Coder-1.5B-Q4_K_M``,
``sweep-next-edit-1.5B``, and ``Mellum-4b`` — against ``local-router`` (``:21080``)
or ``local-fim`` (``:20083``) across both ``/v1/completions`` and ``/infill``.

Measures:
- p50 / p95 / mean latency (ms) across Python, TypeScript, Svelte, and Bash FIM tasks
- Exact-match and substring edit accuracy
- Estimated / measured iGPU VRAM footprint vs ``~2.65 GiB`` free headroom
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

DEFAULT_ENDPOINT = "http://127.0.0.1:21080"
DEFAULT_HEADROOM_GIB = 2.65
DEFAULT_MAX_TOKENS = 64
DEFAULT_TIMEOUT_S = 15.0


@dataclass(frozen=True)
class CandidateModelSpec:
    """Metadata and FIM prompt formatting for a benchmarked FIM model."""

    name: str
    request_model: str
    fim_prefix: str
    fim_suffix: str
    fim_middle: str
    weights_gib: float
    estimated_vram_gib: float
    notes: str = ""

    def format_fim_prompt(self, prefix: str, suffix: str) -> str:
        """Format a FIM prompt string for ``/v1/completions``."""
        return f"{self.fim_prefix}{prefix}{self.fim_suffix}{suffix}{self.fim_middle}"


CANDIDATE_MODELS: dict[str, CandidateModelSpec] = {
    "qwen2.5-coder-1.5b-q4_k_m": CandidateModelSpec(
        name="Qwen2.5-Coder-1.5B-Q4_K_M",
        request_model="qwen2.5-coder-fim",
        fim_prefix="<|fim_prefix|>",
        fim_suffix="<|fim_suffix|>",
        fim_middle="<|fim_middle|>",
        weights_gib=1.04,
        estimated_vram_gib=1.45,
        notes="Default repo-installed Q4_K_M GGUF on Vulkan0 (8k q4_0 KV cache).",
    ),
    "sweep-next-edit-1.5b": CandidateModelSpec(
        name="sweep-next-edit-1.5B",
        request_model="sweep-next-edit-1.5b",
        fim_prefix="<|fim_prefix|>",
        fim_suffix="<|fim_suffix|>",
        fim_middle="<|fim_middle|>",
        weights_gib=1.05,
        estimated_vram_gib=1.46,
        notes="1.5B next-edit tuned model (fits inside 2.65 GiB iGPU headroom).",
    ),
    "mellum-4b": CandidateModelSpec(
        name="Mellum-4b",
        request_model="mellum-4b",
        fim_prefix="<fim_prefix>",
        fim_suffix="<fim_suffix>",
        fim_middle="<fim_middle>",
        weights_gib=2.50,
        estimated_vram_gib=2.95,
        notes="4B code completion model (~2.95 GiB total with KV cache; exceeds 2.65 GiB headroom).",
    ),
}

_MODEL_ALIASES: dict[str, str] = {
    "qwen2.5-coder-1.5b-q4_k_m": "qwen2.5-coder-1.5b-q4_k_m",
    "qwen2.5-coder-fim": "qwen2.5-coder-1.5b-q4_k_m",
    "qwen2.5-coder-1.5b": "qwen2.5-coder-1.5b-q4_k_m",
    "qwen": "qwen2.5-coder-1.5b-q4_k_m",
    "fim": "qwen2.5-coder-1.5b-q4_k_m",
    "sweep-next-edit-1.5b": "sweep-next-edit-1.5b",
    "sweep-next-edit": "sweep-next-edit-1.5b",
    "sweep": "sweep-next-edit-1.5b",
    "mellum-4b": "mellum-4b",
    "mellum": "mellum-4b",
}

DEFAULT_MODEL_NAMES: tuple[str, ...] = (
    "Qwen2.5-Coder-1.5B-Q4_K_M",
    "sweep-next-edit-1.5B",
    "Mellum-4b",
)


@dataclass(frozen=True)
class FimPromptCase:
    """Single deterministic Fill-in-the-Middle edit benchmark task."""

    id: str
    language: str
    description: str
    prefix: str
    suffix: str
    expected_exact: str
    expected_substrings: tuple[str, ...]
    stop: tuple[str, ...] = ("\n\n", "<|endoftext|>", "<|file_sep|>")


CORPUS: tuple[FimPromptCase, ...] = (
    FimPromptCase(
        id="py_01",
        language="python",
        description="Python percentile helper interpolation",
        prefix=(
            "def percentile(values: list[float], pct: float) -> float:\n"
            "    if not values:\n"
            "        return 0.0\n"
            "    ordered = sorted(values)\n"
            "    pos = (pct / 100.0) * (len(ordered) - 1)\n"
            "    lo = int(pos)\n"
            "    hi = min(lo + 1, len(ordered) - 1)\n"
            "    frac = pos - lo\n"
            "    return "
        ),
        suffix="\n",
        expected_exact="ordered[lo] + (ordered[hi] - ordered[lo]) * frac",
        expected_substrings=("ordered[lo]", "ordered[hi]", "frac"),
        stop=("\n", "<|endoftext|>"),
    ),
    FimPromptCase(
        id="py_02",
        language="python",
        description="Python Path.read_text JSON load guard",
        prefix=(
            "import json\n"
            "from pathlib import Path\n\n"
            "def load_json_dict(path: Path) -> dict[str, object]:\n"
            "    if not path.is_file():\n"
            "        return {}\n"
            "    data = "
        ),
        suffix="\n    return data if isinstance(data, dict) else {}\n",
        expected_exact='json.loads(path.read_text(encoding="utf-8"))',
        expected_substrings=("json.loads", "read_text"),
        stop=("\n", "<|endoftext|>"),
    ),
    FimPromptCase(
        id="ts_01",
        language="typescript",
        description="TypeScript clamp helper",
        prefix=(
            "export function clamp(value: number, min: number, max: number): number {\n  return "
        ),
        suffix="\n}\n",
        expected_exact="Math.min(Math.max(value, min), max);",
        expected_substrings=("Math.min", "Math.max", "value", "min", "max"),
        stop=("\n", "<|endoftext|>"),
    ),
    FimPromptCase(
        id="ts_02",
        language="typescript",
        description="TypeScript fetch JSON header check",
        prefix=(
            "export async function fetchJson<T>(url: string): Promise<T> {\n"
            "  const res = await fetch(url, { headers: { Accept: 'application/json' } });\n"
            "  if (!res.ok) {\n"
            "    throw new Error("
        ),
        suffix="\n  }\n  return (await res.json()) as T;\n}\n",
        expected_exact="`HTTP ${res.status} from ${url}`);",
        expected_substrings=("res.status",),
        stop=("\n", "<|endoftext|>"),
    ),
    FimPromptCase(
        id="svelte_01",
        language="svelte",
        description="Svelte 5 $derived filtered items",
        prefix=(
            '<script lang="ts">\n'
            "  let { items, query = '' }: { items: string[]; query?: string } = $props();\n"
            "  const filtered = $derived(\n"
            "    items.filter((item) => "
        ),
        suffix="\n  );\n</script>\n",
        expected_exact="item.toLowerCase().includes(query.trim().toLowerCase())",
        expected_substrings=("toLowerCase()", "includes("),
        stop=("\n", "<|endoftext|>"),
    ),
    FimPromptCase(
        id="svelte_02",
        language="svelte",
        description="Svelte 5 conditional empty state markup",
        prefix=('{#if filtered.length === 0}\n  <p class="text-sm text-zinc-400">'),
        suffix="</p>\n{/if}\n",
        expected_exact="No matching items.",
        expected_substrings=("No ",),
        stop=("\n", "</p>", "<|endoftext|>"),
    ),
    FimPromptCase(
        id="bash_01",
        language="bash",
        description="Bash strict mode and JSON check",
        prefix=(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n\n"
            'port="${1:-21080}"\n'
            'curl -fsS --max-time 3 "http://127.0.0.1:${port}/health" '
        ),
        suffix="\n",
        expected_exact="| jq -e '.status == \"ok\"' >/dev/null",
        expected_substrings=("jq",),
        stop=("\n", "<|endoftext|>"),
    ),
    FimPromptCase(
        id="bash_02",
        language="bash",
        description="Bash quoted directory guard",
        prefix=('target_dir="${1:?missing target dir}"\nif [ ! -d '),
        suffix=' ]; then\n  echo "Missing directory: $target_dir" >&2\n  exit 1\nfi\n',
        expected_exact='"$target_dir"',
        expected_substrings=('"$target_dir"',),
        stop=("\n", " ];", "<|endoftext|>"),
    ),
)


def resolve_candidate_spec(model_name: str) -> CandidateModelSpec:
    """Resolve a candidate name or alias to a ``CandidateModelSpec``."""
    raw = model_name.strip()
    key = _MODEL_ALIASES.get(raw.lower())
    if key and key in CANDIDATE_MODELS:
        return CANDIDATE_MODELS[key]
    return CandidateModelSpec(
        name=raw,
        request_model=raw,
        fim_prefix="<|fim_prefix|>",
        fim_suffix="<|fim_suffix|>",
        fim_middle="<|fim_middle|>",
        weights_gib=0.0,
        estimated_vram_gib=0.0,
        notes="Custom model candidate.",
    )


def percentile(values: list[float], pct: float) -> float:
    """Compute linear-interpolated percentile (0..100) for a list of floats."""
    if not values:
        return 0.0
    if pct <= 0.0:
        return float(min(values))
    if pct >= 100.0:
        return float(max(values))
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (pct / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


def score_completion(
    completion: str,
    expected_exact: str,
    expected_substrings: tuple[str, ...],
) -> dict[str, Any]:
    """Score a model completion against exact and substring edit expectations."""
    norm_completion = completion.strip()
    norm_expected = expected_exact.strip()
    exact_match = bool(norm_expected) and norm_completion == norm_expected
    if expected_substrings:
        hits = sum(1 for sub in expected_substrings if sub in completion)
        substring_ratio = hits / len(expected_substrings)
        substring_match = hits == len(expected_substrings)
    else:
        substring_match = bool(norm_expected) and (norm_expected in completion)
        substring_ratio = 1.0 if substring_match else 0.0
    return {
        "exact_match": exact_match,
        "substring_match": substring_match,
        "substring_ratio": round(substring_ratio, 4),
    }


def read_gpu_vram_used_gib() -> float | None:
    """Read DRM sysfs VRAM usage (GiB) across AMD/DRM cards without ROCm ioctls."""
    drm_root = Path("/sys/class/drm")
    if not drm_root.is_dir():
        return None
    total_bytes = 0
    found = False
    for used_path in sorted(drm_root.glob("card[0-9]*/device/mem_info_vram_used")):
        try:
            total_bytes += int(used_path.read_text(encoding="utf-8").strip())
            found = True
        except (OSError, ValueError):
            continue
    return round(total_bytes / (1024**3), 3) if found else None


def evaluate_vram_headroom(
    spec: CandidateModelSpec,
    *,
    headroom_gib: float = DEFAULT_HEADROOM_GIB,
    measured_delta_gib: float | None = None,
) -> dict[str, Any]:
    """Evaluate whether a candidate model fits within available iGPU VRAM headroom."""
    effective_gib: float | None
    source: str
    if measured_delta_gib is not None and measured_delta_gib > 0:
        effective_gib = round(measured_delta_gib, 3)
        source = "measured"
    elif spec.estimated_vram_gib > 0:
        effective_gib = round(spec.estimated_vram_gib, 3)
        source = "estimated"
    else:
        effective_gib = None
        source = "unknown"

    if effective_gib is None:
        fits: bool | None = None
        margin_gib: float | None = None
    else:
        fits = effective_gib <= headroom_gib
        margin_gib = round(headroom_gib - effective_gib, 3)

    return {
        "headroom_gib": round(headroom_gib, 3),
        "weights_gib": round(spec.weights_gib, 3) if spec.weights_gib > 0 else None,
        "estimated_vram_gib": (
            round(spec.estimated_vram_gib, 3) if spec.estimated_vram_gib > 0 else None
        ),
        "measured_delta_gib": (
            round(measured_delta_gib, 3) if measured_delta_gib is not None else None
        ),
        "effective_vram_gib": effective_gib,
        "footprint_source": source,
        "fits_headroom": fits,
        "margin_gib": margin_gib,
    }


def build_request_payload(
    spec: CandidateModelSpec,
    case: FimPromptCase,
    route: str,
    *,
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> tuple[str, dict[str, Any]]:
    """Build target path and JSON payload for ``/v1/completions`` or ``/infill``."""
    if route == "completions":
        return (
            "/v1/completions",
            {
                "model": spec.request_model,
                "prompt": spec.format_fim_prompt(case.prefix, case.suffix),
                "suffix": case.suffix,
                "max_tokens": max_tokens,
                "temperature": 0.0,
                "stop": list(case.stop),
            },
        )
    if route == "infill":
        return (
            "/infill",
            {
                "model": spec.request_model,
                "input_prefix": case.prefix,
                "input_suffix": case.suffix,
                "n_predict": max_tokens,
                "temperature": 0.0,
                "stop": list(case.stop),
            },
        )
    raise ValueError(f"Unsupported FIM route: {route!r}")


def extract_completion_text(payload: dict[str, Any], route: str) -> str:
    """Extract completion text from ``/v1/completions`` or ``/infill`` JSON responses."""
    if route == "infill":
        content = payload.get("content")
        if isinstance(content, str):
            return content
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            text = first.get("text")
            if isinstance(text, str):
                return text
            msg = first.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                return msg["content"]
    content = payload.get("content")
    if isinstance(content, str):
        return content
    return ""


def _dry_run_response(
    spec: CandidateModelSpec,
    case: FimPromptCase,
    route: str,
    run_idx: int,
) -> tuple[dict[str, Any], float]:
    """Generate deterministic offline dry-run responses for each candidate and route."""
    key = spec.request_model.lower()
    route_bonus_ms = -4.0 if route == "infill" else 0.0
    jitter = float((run_idx % 3) * 3)
    if "qwen2.5-coder" in key:
        latency_ms = 36.0 + route_bonus_ms + jitter
        text = case.expected_exact
    elif "sweep-next-edit" in key:
        latency_ms = 42.0 + route_bonus_ms + jitter
        text = (
            case.expected_exact
            if case.language in ("python", "typescript")
            else " ".join(case.expected_substrings)
        )
    else:
        latency_ms = 118.0 + route_bonus_ms + jitter
        text = (
            " ".join(case.expected_substrings) if case.expected_substrings else case.expected_exact
        )

    if route == "infill":
        return {"content": text, "tokens_predicted": max(1, len(text.split()))}, latency_ms
    return {
        "id": f"dry-{case.id}-{run_idx}",
        "object": "text_completion",
        "model": spec.request_model,
        "choices": [{"index": 0, "text": text, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 48, "completion_tokens": max(1, len(text.split()))},
    }, latency_ms


def run_benchmark(
    *,
    endpoint: str = DEFAULT_ENDPOINT,
    models: list[str] | tuple[str, ...] = DEFAULT_MODEL_NAMES,
    routes: list[str] | tuple[str, ...] = ("completions", "infill"),
    corpus: tuple[FimPromptCase, ...] = CORPUS,
    runs: int = 1,
    warmup: int = 0,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    headroom_gib: float = DEFAULT_HEADROOM_GIB,
    dry_run: bool = False,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Execute the FIM A/B benchmark across models and routes, returning structured JSON results."""
    base_url = endpoint.rstrip("/")
    specs = [resolve_candidate_spec(m) for m in models]
    normalized_routes = [r.strip().lower() for r in routes]
    for r in normalized_routes:
        if r not in ("completions", "infill"):
            raise ValueError(f"Unsupported route {r!r}; expected 'completions' or 'infill'")

    owns_client = client is None and not dry_run
    http_client = (
        client
        if client is not None
        else (
            httpx.Client(timeout=timeout_s, headers={"X-Client-Id": "mypai-bench"})
            if not dry_run
            else None
        )
    )
    vram_before = None if dry_run else read_gpu_vram_used_gib()

    results: list[dict[str, Any]] = []
    try:
        for spec in specs:
            for route in normalized_routes:
                if warmup > 0 and corpus and not dry_run and http_client is not None:
                    w_path, w_payload = build_request_payload(
                        spec, corpus[0], route, max_tokens=max_tokens
                    )
                    for _ in range(warmup):
                        try:
                            http_client.post(f"{base_url}{w_path}", json=w_payload)
                        except httpx.HTTPError:
                            pass

                latencies_ms: list[float] = []
                exact_hits = 0
                substring_hits = 0
                substring_ratios: list[float] = []
                errors: list[dict[str, Any]] = []
                cases_out: list[dict[str, Any]] = []

                for case in corpus:
                    path, payload = build_request_payload(spec, case, route, max_tokens=max_tokens)
                    for run_idx in range(max(1, runs)):
                        if dry_run:
                            resp_data, elapsed_ms = _dry_run_response(spec, case, route, run_idx)
                            status_code = 200
                            err_msg = None
                        else:
                            assert http_client is not None
                            t0 = time.perf_counter()
                            try:
                                resp = http_client.post(f"{base_url}{path}", json=payload)
                                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                                status_code = resp.status_code
                                if resp.status_code >= 400:
                                    resp_data = {}
                                    err_msg = f"HTTP {resp.status_code}: {resp.text[:200]}"
                                else:
                                    resp_data = resp.json()
                                    err_msg = None
                            except (httpx.HTTPError, ValueError) as exc:
                                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                                status_code = 0
                                resp_data = {}
                                err_msg = str(exc)

                        if err_msg is not None:
                            errors.append(
                                {
                                    "case_id": case.id,
                                    "run": run_idx,
                                    "status_code": status_code,
                                    "error": err_msg,
                                }
                            )
                            cases_out.append(
                                {
                                    "case_id": case.id,
                                    "language": case.language,
                                    "run": run_idx,
                                    "ok": False,
                                    "latency_ms": round(elapsed_ms, 2),
                                    "error": err_msg,
                                }
                            )
                            continue

                        completion = extract_completion_text(resp_data, route)
                        scored = score_completion(
                            completion, case.expected_exact, case.expected_substrings
                        )
                        latencies_ms.append(elapsed_ms)
                        if scored["exact_match"]:
                            exact_hits += 1
                        if scored["substring_match"]:
                            substring_hits += 1
                        substring_ratios.append(float(scored["substring_ratio"]))
                        cases_out.append(
                            {
                                "case_id": case.id,
                                "language": case.language,
                                "run": run_idx,
                                "ok": True,
                                "latency_ms": round(elapsed_ms, 2),
                                "completion": completion,
                                **scored,
                            }
                        )

                total_attempts = len(corpus) * max(1, runs)
                ok_count = len(latencies_ms)
                vram_after = None if dry_run else read_gpu_vram_used_gib()
                measured_delta = (
                    round(max(0.0, vram_after - vram_before), 3)
                    if (vram_before is not None and vram_after is not None)
                    else None
                )
                vram_info = evaluate_vram_headroom(
                    spec, headroom_gib=headroom_gib, measured_delta_gib=measured_delta
                )

                results.append(
                    {
                        "candidate": spec.name,
                        "request_model": spec.request_model,
                        "route": f"/{'v1/completions' if route == 'completions' else 'infill'}",
                        "route_key": route,
                        "total_attempts": total_attempts,
                        "ok_count": ok_count,
                        "error_count": len(errors),
                        "latency_ms": {
                            "p50": round(percentile(latencies_ms, 50.0), 2),
                            "p95": round(percentile(latencies_ms, 95.0), 2),
                            "mean": round(sum(latencies_ms) / ok_count, 2) if ok_count else 0.0,
                            "min": round(min(latencies_ms), 2) if ok_count else 0.0,
                            "max": round(max(latencies_ms), 2) if ok_count else 0.0,
                        },
                        "accuracy": {
                            "exact_rate": round(exact_hits / total_attempts, 4)
                            if total_attempts
                            else 0.0,
                            "substring_rate": round(substring_hits / total_attempts, 4)
                            if total_attempts
                            else 0.0,
                            "mean_substring_ratio": round(sum(substring_ratios) / total_attempts, 4)
                            if total_attempts
                            else 0.0,
                            "exact_hits": exact_hits,
                            "substring_hits": substring_hits,
                        },
                        "vram": vram_info,
                        "notes": spec.notes,
                        "errors": errors,
                        "cases": cases_out,
                    }
                )
    finally:
        if owns_client and http_client is not None:
            http_client.close()

    winner = select_recommended_winner(results)
    return {
        "endpoint": base_url,
        "dry_run": dry_run,
        "headroom_gib": round(headroom_gib, 3),
        "corpus_size": len(corpus),
        "runs_per_prompt": max(1, runs),
        "recommended": winner,
        "results": results,
    }


def select_recommended_winner(results: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick best candidate/route that succeeded and fits within iGPU VRAM headroom."""
    eligible = [
        r
        for r in results
        if r.get("ok_count", 0) > 0 and r.get("vram", {}).get("fits_headroom") is not False
    ]
    if not eligible:
        return None
    best = max(
        eligible,
        key=lambda r: (
            float(r["accuracy"]["exact_rate"]),
            float(r["accuracy"]["substring_rate"]),
            -float(r["latency_ms"]["p50"]),
        ),
    )
    return {
        "candidate": best["candidate"],
        "request_model": best["request_model"],
        "route": best["route"],
        "p50_ms": best["latency_ms"]["p50"],
        "p95_ms": best["latency_ms"]["p95"],
        "exact_rate": best["accuracy"]["exact_rate"],
        "substring_rate": best["accuracy"]["substring_rate"],
        "effective_vram_gib": best["vram"]["effective_vram_gib"],
    }


def format_markdown_report(report: dict[str, Any]) -> str:
    """Render benchmark report into a concise Markdown table."""
    lines = [
        "# Fast iGPU FIM A/B Benchmark",
        "",
        f"- Endpoint: `{report['endpoint']}` (`dry_run={report['dry_run']}`)",
        (
            f"- iGPU Headroom Target: `{report['headroom_gib']} GiB`"
            f" · Corpus: `{report['corpus_size']}` prompts × `{report['runs_per_prompt']}` run(s)"
        ),
        "",
        "| Model | Route | OK | p50 (ms) | p95 (ms) | Exact | Substr | VRAM (GiB) | Fits |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | :---: |",
    ]
    for row in report.get("results", []):
        vram = row["vram"]
        vram_str = (
            f"{vram['effective_vram_gib']:.2f}" if vram["effective_vram_gib"] is not None else "n/a"
        )
        fits_val = vram["fits_headroom"]
        fits_str = "yes" if fits_val is True else ("NO" if fits_val is False else "?")
        lines.append(
            f"| {row['candidate']} | `{row['route']}` | "
            f"{row['ok_count']}/{row['total_attempts']} | "
            f"{row['latency_ms']['p50']:.1f} | {row['latency_ms']['p95']:.1f} | "
            f"{row['accuracy']['exact_rate'] * 100:.0f}% | "
            f"{row['accuracy']['substring_rate'] * 100:.0f}% | "
            f"{vram_str} | {fits_str} |"
        )
    rec = report.get("recommended")
    if rec:
        lines.extend(
            [
                "",
                f"**Recommended:** `{rec['candidate']}` (`{rec['request_model']}`) via `{rec['route']}` "
                f"(p50 `{rec['p50_ms']:.1f} ms`, exact `{rec['exact_rate'] * 100:.0f}%`, "
                f"VRAM `{rec['effective_vram_gib']} GiB`).",
            ]
        )
    return "\n".join(lines)


def _parse_models_arg(raw_models: list[str] | None) -> list[str]:
    if not raw_models:
        return list(DEFAULT_MODEL_NAMES)
    out: list[str] = []
    for item in raw_models:
        for part in item.split(","):
            cleaned = part.strip()
            if cleaned:
                out.append(cleaned)
    return out or list(DEFAULT_MODEL_NAMES)


def _parse_routes_arg(raw_routes: str) -> tuple[str, ...]:
    val = raw_routes.strip().lower()
    if val == "both":
        return ("completions", "infill")
    parts = [p.strip().lstrip("/") for p in val.split(",") if p.strip()]
    normalized: list[str] = []
    for p in parts:
        if p in ("v1/completions", "completions", "completion"):
            normalized.append("completions")
        elif p == "infill":
            normalized.append("infill")
        else:
            raise argparse.ArgumentTypeError(
                f"Invalid route {p!r}; choose from 'completions', 'infill', or 'both'"
            )
    if not normalized:
        raise argparse.ArgumentTypeError("At least one route is required")
    return tuple(dict.fromkeys(normalized))


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for ``bench_fim.py``."""
    parser = argparse.ArgumentParser(
        description="A/B benchmark for fast iGPU FIM candidates over /v1/completions and /infill."
    )
    parser.add_argument(
        "--endpoint",
        default=DEFAULT_ENDPOINT,
        help=f"Base router or llama-server URL (default: {DEFAULT_ENDPOINT}).",
    )
    parser.add_argument(
        "--models",
        action="append",
        help=(
            "Comma-separated or repeated candidate model names/IDs "
            f"(default: {', '.join(DEFAULT_MODEL_NAMES)})."
        ),
    )
    parser.add_argument(
        "--routes",
        default="both",
        help="Routes to benchmark: 'completions', 'infill', or 'both' (default: both).",
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=1,
        help="Timed runs per prompt (default: 1).",
    )
    parser.add_argument(
        "--warmup",
        type=int,
        default=0,
        help="Warmup requests per model/route before timing (default: 0).",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=DEFAULT_MAX_TOKENS,
        help=f"Maximum completion tokens per prompt (default: {DEFAULT_MAX_TOKENS}).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"HTTP timeout in seconds (default: {DEFAULT_TIMEOUT_S}).",
    )
    parser.add_argument(
        "--headroom-gib",
        type=float,
        default=DEFAULT_HEADROOM_GIB,
        help=f"Available iGPU VRAM headroom in GiB (default: {DEFAULT_HEADROOM_GIB}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run deterministic offline simulation without making HTTP calls.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print structured JSON report to stdout instead of Markdown.",
    )
    parser.add_argument(
        "--out-json",
        type=Path,
        default=None,
        help="Optional path to write the JSON report.",
    )
    parser.add_argument(
        "--out-md",
        type=Path,
        default=None,
        help="Optional path to write the Markdown report.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for ``bench_fim.py``."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        routes = _parse_routes_arg(args.routes)
    except argparse.ArgumentTypeError as exc:
        parser.error(str(exc))
        return 2

    models = _parse_models_arg(args.models)
    report = run_benchmark(
        endpoint=args.endpoint,
        models=models,
        routes=routes,
        runs=args.runs,
        warmup=args.warmup,
        max_tokens=args.max_tokens,
        timeout_s=args.timeout,
        headroom_gib=args.headroom_gib,
        dry_run=args.dry_run,
    )
    md = format_markdown_report(report)

    if args.out_json is not None:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if args.out_md is not None:
        args.out_md.parent.mkdir(parents=True, exist_ok=True)
        args.out_md.write_text(md + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
