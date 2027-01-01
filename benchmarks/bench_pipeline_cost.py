#!/usr/bin/env python3
"""Empirical full-pipeline cost & latency profiler for MyPAI harnesses, sessions, and Dagu stages.

Measures wall-clock latency (p50 / p95 / mean), input/cached/output tokens,
cache-hit %, API-equivalent USD cost (via ``src/mypai/pricing.py``), and
hook/subcall overhead across:

- ``omp``            (`omp-call --local --workflow`)
- ``lifeos``         (`omp-call --local --lifeos --workflow`)
- ``agy-call``       (`agy-call --workflow`)
- ``principal-chat`` (Gateway named session ``session:principal-chat``)
- ``lifeos-ops``     (Gateway named session ``session:lifeos-ops``)
- ``agy-ops``        (Gateway named session ``session:agy-ops``)
- ``dagu-stage``     (Dagu workflow stage probe via ``omp-call --local --workflow --source workflow:bench-dagu-stage``)

Supports ``--dry-run`` and ``--mock-fixture PATH`` for hermetic offline CI verification,
as well as live profiling with ``--targets``, ``--json-out``, and ``--markdown-out``.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC_DIR = REPO_ROOT / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from mypai.cli.common import (  # noqa: E402
    EXIT_ERROR,
    EXIT_OK,
    EXIT_USAGE,
    extract_agy_stream_json_meta,
    find_single_updated_agy_transcript,
    parse_omp_events,
    read_agy_transcript_meta,
    resolve_agy_transcript_path,
    snapshot_agy_brain_transcripts,
)
from mypai.cli.telemetry import CALL_ID_ENV, mint_call_id  # noqa: E402
from mypai.defaults import resolve_gateway_token, resolve_gateway_url  # noqa: E402
from mypai.pricing import PricingConfig, load_pricing, price_tokens  # noqa: E402

TargetKind = Literal["cli", "session", "dagu"]
LaneKind = Literal["local", "cloud"]


@dataclass(frozen=True)
class TargetSpec:
    """Static definition of a benchmarkable MyPAI execution pipeline."""

    name: str
    kind: TargetKind
    lane: LaneKind
    default_model: str
    service_hint: str | None = None
    session_name: str | None = None
    description: str = ""


TARGET_SPECS: dict[str, TargetSpec] = {
    "omp": TargetSpec(
        name="omp",
        kind="cli",
        lane="local",
        default_model="llama.cpp/chat",
        service_hint="chat",
        description="Cold local omp-call --local --workflow invocation",
    ),
    "lifeos": TargetSpec(
        name="lifeos",
        kind="cli",
        lane="local",
        default_model="llama.cpp/chat",
        service_hint="chat",
        description="Cold local omp-call --local --lifeos --workflow with OmpHooksBridge",
    ),
    "agy-call": TargetSpec(
        name="agy-call",
        kind="cli",
        lane="cloud",
        default_model="gemini-4-neon-high",
        service_hint=None,
        description="Cold cloud agy-call --workflow invocation",
    ),
    "principal-chat": TargetSpec(
        name="principal-chat",
        kind="session",
        lane="local",
        default_model="llama.cpp/chat",
        service_hint="chat",
        session_name="principal-chat",
        description="Warm Gateway named session session:principal-chat",
    ),
    "lifeos-ops": TargetSpec(
        name="lifeos-ops",
        kind="session",
        lane="local",
        default_model="llama.cpp/chat",
        service_hint="chat",
        session_name="lifeos-ops",
        description="Warm Gateway named session session:lifeos-ops",
    ),
    "agy-ops": TargetSpec(
        name="agy-ops",
        kind="session",
        lane="cloud",
        default_model="gemini-4-neon-high",
        service_hint=None,
        session_name="agy-ops",
        description="Warm Gateway named session session:agy-ops",
    ),
    "dagu-stage": TargetSpec(
        name="dagu-stage",
        kind="dagu",
        lane="local",
        default_model="llama.cpp/chat",
        service_hint="chat",
        description="Dagu workflow stage invocation (workflow:bench-dagu-stage)",
    ),
}

ALL_TARGET_NAMES: tuple[str, ...] = tuple(TARGET_SPECS.keys())
DEFAULT_PROMPT = "Reply with exactly OK."

# Deterministic baseline samples for --dry-run (hermetic offline CI mode).
_DRY_RUN_BASELINE: dict[str, list[dict[str, Any]]] = {
    "omp": [
        {
            "model": "llama.cpp/chat",
            "wall_ms": 1420.0,
            "input_tokens": 2200,
            "cached_input_tokens": 1400,
            "output_tokens": 48,
            "hook_overhead_ms": 0.0,
            "subcall_count": 0,
            "subcall_overhead_ms": 0.0,
        },
        {
            "model": "llama.cpp/chat",
            "wall_ms": 1180.0,
            "input_tokens": 2200,
            "cached_input_tokens": 1850,
            "output_tokens": 42,
            "hook_overhead_ms": 0.0,
            "subcall_count": 0,
            "subcall_overhead_ms": 0.0,
        },
        {
            "model": "llama.cpp/chat",
            "wall_ms": 1240.0,
            "input_tokens": 2200,
            "cached_input_tokens": 1900,
            "output_tokens": 44,
            "hook_overhead_ms": 0.0,
            "subcall_count": 0,
            "subcall_overhead_ms": 0.0,
        },
    ],
    "lifeos": [
        {
            "model": "llama.cpp/chat",
            "wall_ms": 2380.0,
            "input_tokens": 6400,
            "cached_input_tokens": 4100,
            "output_tokens": 64,
            "hook_overhead_ms": 340.0,
            "subcall_count": 1,
            "subcall_overhead_ms": 190.0,
        },
        {
            "model": "llama.cpp/chat",
            "wall_ms": 1960.0,
            "input_tokens": 6400,
            "cached_input_tokens": 5200,
            "output_tokens": 58,
            "hook_overhead_ms": 265.0,
            "subcall_count": 1,
            "subcall_overhead_ms": 150.0,
        },
        {
            "model": "llama.cpp/chat",
            "wall_ms": 2050.0,
            "input_tokens": 6400,
            "cached_input_tokens": 5300,
            "output_tokens": 60,
            "hook_overhead_ms": 280.0,
            "subcall_count": 1,
            "subcall_overhead_ms": 160.0,
        },
    ],
    "agy-call": [
        {
            "model": "gemini-4-neon-high",
            "wall_ms": 3450.0,
            "input_tokens": 8500,
            "cached_input_tokens": 3200,
            "output_tokens": 120,
            "hook_overhead_ms": 45.0,
            "subcall_count": 0,
            "subcall_overhead_ms": 0.0,
        },
        {
            "model": "gemini-4-neon-high",
            "wall_ms": 3120.0,
            "input_tokens": 8500,
            "cached_input_tokens": 5800,
            "output_tokens": 110,
            "hook_overhead_ms": 40.0,
            "subcall_count": 0,
            "subcall_overhead_ms": 0.0,
        },
        {
            "model": "gemini-4-neon-high",
            "wall_ms": 3290.0,
            "input_tokens": 8500,
            "cached_input_tokens": 6100,
            "output_tokens": 115,
            "hook_overhead_ms": 42.0,
            "subcall_count": 0,
            "subcall_overhead_ms": 0.0,
        },
    ],
    "principal-chat": [
        {
            "model": "llama.cpp/chat",
            "wall_ms": 820.0,
            "input_tokens": 4800,
            "cached_input_tokens": 4300,
            "output_tokens": 52,
            "hook_overhead_ms": 95.0,
            "subcall_count": 0,
            "subcall_overhead_ms": 0.0,
        },
        {
            "model": "llama.cpp/chat",
            "wall_ms": 740.0,
            "input_tokens": 4950,
            "cached_input_tokens": 4600,
            "output_tokens": 48,
            "hook_overhead_ms": 88.0,
            "subcall_count": 0,
            "subcall_overhead_ms": 0.0,
        },
        {
            "model": "llama.cpp/chat",
            "wall_ms": 790.0,
            "input_tokens": 5100,
            "cached_input_tokens": 4750,
            "output_tokens": 50,
            "hook_overhead_ms": 92.0,
            "subcall_count": 0,
            "subcall_overhead_ms": 0.0,
        },
    ],
    "lifeos-ops": [
        {
            "model": "llama.cpp/chat",
            "wall_ms": 940.0,
            "input_tokens": 5200,
            "cached_input_tokens": 4500,
            "output_tokens": 68,
            "hook_overhead_ms": 110.0,
            "subcall_count": 1,
            "subcall_overhead_ms": 85.0,
        },
        {
            "model": "llama.cpp/chat",
            "wall_ms": 860.0,
            "input_tokens": 5300,
            "cached_input_tokens": 4800,
            "output_tokens": 64,
            "hook_overhead_ms": 100.0,
            "subcall_count": 1,
            "subcall_overhead_ms": 75.0,
        },
        {
            "model": "llama.cpp/chat",
            "wall_ms": 895.0,
            "input_tokens": 5400,
            "cached_input_tokens": 4900,
            "output_tokens": 66,
            "hook_overhead_ms": 105.0,
            "subcall_count": 1,
            "subcall_overhead_ms": 80.0,
        },
    ],
    "agy-ops": [
        {
            "model": "gemini-4-neon-high",
            "wall_ms": 1650.0,
            "input_tokens": 7200,
            "cached_input_tokens": 5600,
            "output_tokens": 96,
            "hook_overhead_ms": 25.0,
            "subcall_count": 0,
            "subcall_overhead_ms": 0.0,
        },
        {
            "model": "gemini-4-neon-high",
            "wall_ms": 1480.0,
            "input_tokens": 7300,
            "cached_input_tokens": 6200,
            "output_tokens": 90,
            "hook_overhead_ms": 22.0,
            "subcall_count": 0,
            "subcall_overhead_ms": 0.0,
        },
        {
            "model": "gemini-4-neon-high",
            "wall_ms": 1540.0,
            "input_tokens": 7400,
            "cached_input_tokens": 6400,
            "output_tokens": 92,
            "hook_overhead_ms": 24.0,
            "subcall_count": 0,
            "subcall_overhead_ms": 0.0,
        },
    ],
    "dagu-stage": [
        {
            "model": "llama.cpp/chat",
            "wall_ms": 1820.0,
            "input_tokens": 3600,
            "cached_input_tokens": 2200,
            "output_tokens": 84,
            "hook_overhead_ms": 50.0,
            "subcall_count": 2,
            "subcall_overhead_ms": 260.0,
        },
        {
            "model": "llama.cpp/chat",
            "wall_ms": 1690.0,
            "input_tokens": 3600,
            "cached_input_tokens": 2800,
            "output_tokens": 78,
            "hook_overhead_ms": 45.0,
            "subcall_count": 2,
            "subcall_overhead_ms": 230.0,
        },
        {
            "model": "llama.cpp/chat",
            "wall_ms": 1740.0,
            "input_tokens": 3600,
            "cached_input_tokens": 2900,
            "output_tokens": 80,
            "hook_overhead_ms": 48.0,
            "subcall_count": 2,
            "subcall_overhead_ms": 245.0,
        },
    ],
}


@dataclass
class SampleResult:
    """Single measured invocation across any target."""

    target: str
    iteration: int
    ok: bool
    lane: LaneKind
    kind: TargetKind
    model: str
    wall_ms: float
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    cache_hit_pct: float
    estimated_cost_usd: float
    pricing_rule: str | None
    pricing_unmapped: bool
    hook_overhead_ms: float
    subcall_count: int
    subcall_overhead_ms: float
    hook_catches: int = 0
    context_breakdown: dict[str, Any] | None = None
    call_id: str | None = None
    error: str | None = None


@dataclass
class TargetSummary:
    """Aggregated statistics for one target across all iterations."""

    target: str
    lane: LaneKind
    kind: TargetKind
    model: str
    runs: int
    ok_runs: int
    error_runs: int
    latency_p50_ms: float
    latency_p95_ms: float
    latency_mean_ms: float
    total_input_tokens: int
    total_cached_input_tokens: int
    total_output_tokens: int
    mean_input_tokens: float
    mean_output_tokens: float
    cache_hit_pct: float
    total_cost_usd: float
    mean_cost_usd: float
    mean_hook_overhead_ms: float
    total_hook_catches: int
    ms_per_hook_catch: float | None
    total_subcalls: int
    mean_subcall_overhead_ms: float
    overhead_pct: float


def compute_percentile(values: Sequence[float], pct: float) -> float:
    """Compute linear-interpolated percentile ``pct`` in ``[0, 100]`` over *values*."""
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    rank = (max(0.0, min(100.0, pct)) / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(ordered[lo], 2)
    frac = rank - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 2)


def compute_cache_hit_pct(input_tokens: int, cached_input_tokens: int) -> float:
    """Return clamped cache-hit percentage ``[0.0, 100.0]``."""
    if input_tokens <= 0:
        return 0.0
    raw = (max(0, cached_input_tokens) / max(1, input_tokens)) * 100.0
    return round(min(100.0, max(0.0, raw)), 2)


def parse_bridge_hook_metrics(log_path: Path) -> tuple[float, int, int, dict[str, dict[str, Any]]]:
    """Extract hook execution latency (ms), count, catches, and per-hook ROI from ``OMP_BRIDGE_LOG``."""
    if not log_path.is_file():
        return 0.0, 0, 0, {}
    total_ms = 0.0
    hook_count = 0
    catches = 0
    per_hook: dict[str, dict[str, Any]] = {}
    try:
        for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped or not stripped.startswith("{"):
                continue
            try:
                row = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            hook = row.get("hook")
            if not isinstance(hook, str) or not hook.strip():
                continue
            ms_val = row.get("ms")
            dur = (
                float(ms_val)
                if isinstance(ms_val, (int, float)) and not isinstance(ms_val, bool) and ms_val >= 0
                else 0.0
            )
            decision = str(row.get("decision") or "").strip().lower()
            event_name = str(row.get("event") or "").strip().lower()
            caught = decision in ("deny", "block", "veto") or event_name in (
                "session_stop_block",
                "tool_call_final_veto",
            )
            total_ms += dur
            hook_count += 1
            if caught:
                catches += 1
            acc = per_hook.setdefault(
                hook,
                {"hook": hook, "invocations": 0, "catches": 0, "total_ms": 0.0},
            )
            acc["invocations"] += 1
            acc["catches"] += 1 if caught else 0
            acc["total_ms"] = round(float(acc["total_ms"]) + dur, 2)
    except OSError:
        return 0.0, 0, 0, {}
    return round(total_ms, 2), hook_count, catches, per_hook


def parse_bridge_hook_overhead_ms(log_path: Path) -> tuple[float, int]:
    """Sum hook execution durations (ms) and count from an ``OMP_BRIDGE_LOG`` JSONL file."""
    total_ms, hook_count, _catches, _per_hook = parse_bridge_hook_metrics(log_path)
    return total_ms, hook_count


def _build_priced_sample(
    *,
    spec: TargetSpec,
    iteration: int,
    ok: bool,
    model: str | None,
    wall_ms: float,
    input_tokens: int,
    cached_input_tokens: int,
    output_tokens: int,
    hook_overhead_ms: float,
    subcall_count: int,
    subcall_overhead_ms: float,
    pricing_cfg: PricingConfig,
    hook_catches: int = 0,
    context_breakdown: dict[str, Any] | None = None,
    call_id: str | None = None,
    error: str | None = None,
) -> SampleResult:
    resolved_model = (model or "").strip() or spec.default_model
    in_tok = max(0, int(input_tokens))
    cached_tok = min(in_tok, max(0, int(cached_input_tokens)))
    out_tok = max(0, int(output_tokens))
    valuation = price_tokens(
        lane=spec.lane,
        model=resolved_model,
        service=spec.service_hint,
        input_tokens=in_tok,
        cached_input_tokens=cached_tok,
        output_tokens=out_tok,
        config=pricing_cfg,
    )
    return SampleResult(
        target=spec.name,
        iteration=iteration,
        ok=ok,
        lane=spec.lane,
        kind=spec.kind,
        model=resolved_model,
        wall_ms=round(max(0.0, float(wall_ms)), 2),
        input_tokens=in_tok,
        cached_input_tokens=cached_tok,
        output_tokens=out_tok,
        cache_hit_pct=compute_cache_hit_pct(in_tok, cached_tok),
        estimated_cost_usd=valuation.api_equiv_usd,
        pricing_rule=valuation.matched_rule,
        pricing_unmapped=valuation.unmapped,
        hook_overhead_ms=round(max(0.0, float(hook_overhead_ms)), 2),
        subcall_count=max(0, int(subcall_count)),
        subcall_overhead_ms=round(max(0.0, float(subcall_overhead_ms)), 2),
        hook_catches=max(0, int(hook_catches)),
        context_breakdown=dict(context_breakdown) if isinstance(context_breakdown, dict) else None,
        call_id=call_id,
        error=error,
    )


def aggregate_samples(
    samples: Sequence[SampleResult],
    target_order: Sequence[str] | None = None,
) -> list[TargetSummary]:
    """Aggregate per-iteration samples into per-target p50/p95/token/cost/overhead summaries."""
    grouped: dict[str, list[SampleResult]] = {}
    for s in samples:
        grouped.setdefault(s.target, []).append(s)

    order = list(target_order) if target_order is not None else list(grouped.keys())
    summaries: list[TargetSummary] = []
    for target in order:
        rows = grouped.get(target)
        if not rows:
            continue
        ok_rows = [r for r in rows if r.ok]
        metric_rows = ok_rows or rows
        walls = [r.wall_ms for r in metric_rows]
        total_in = sum(r.input_tokens for r in metric_rows)
        total_cached = sum(r.cached_input_tokens for r in metric_rows)
        total_out = sum(r.output_tokens for r in metric_rows)
        total_cost = round(sum(r.estimated_cost_usd for r in metric_rows), 6)
        mean_wall = round(sum(walls) / len(walls), 2)
        mean_hook = round(sum(r.hook_overhead_ms for r in metric_rows) / len(metric_rows), 2)
        total_hook_ms = round(sum(r.hook_overhead_ms for r in metric_rows), 2)
        total_hook_catches = sum(r.hook_catches for r in metric_rows)
        ms_per_catch = (
            round(total_hook_ms / float(total_hook_catches), 2) if total_hook_catches > 0 else None
        )
        mean_subcall = round(sum(r.subcall_overhead_ms for r in metric_rows) / len(metric_rows), 2)
        overhead_pct = (
            round(min(100.0, ((mean_hook + mean_subcall) / mean_wall) * 100.0), 2)
            if mean_wall > 0
            else 0.0
        )
        summaries.append(
            TargetSummary(
                target=target,
                lane=rows[0].lane,
                kind=rows[0].kind,
                model=metric_rows[-1].model,
                runs=len(rows),
                ok_runs=len(ok_rows),
                error_runs=len(rows) - len(ok_rows),
                latency_p50_ms=compute_percentile(walls, 50.0),
                latency_p95_ms=compute_percentile(walls, 95.0),
                latency_mean_ms=mean_wall,
                total_input_tokens=total_in,
                total_cached_input_tokens=total_cached,
                total_output_tokens=total_out,
                mean_input_tokens=round(total_in / len(metric_rows), 1),
                mean_output_tokens=round(total_out / len(metric_rows), 1),
                cache_hit_pct=compute_cache_hit_pct(total_in, total_cached),
                total_cost_usd=total_cost,
                mean_cost_usd=round(total_cost / len(metric_rows), 6),
                mean_hook_overhead_ms=mean_hook,
                total_hook_catches=total_hook_catches,
                ms_per_hook_catch=ms_per_catch,
                total_subcalls=sum(r.subcall_count for r in metric_rows),
                mean_subcall_overhead_ms=mean_subcall,
                overhead_pct=overhead_pct,
            )
        )
    return summaries


def compute_benchmark_hook_roi(samples: Sequence[SampleResult]) -> dict[str, Any]:
    """Summarize Hook & Guard Cost-vs-Catch ROI across all measured benchmark samples."""
    total_wall = sum(s.wall_ms for s in samples)
    total_hook_ms = sum(s.hook_overhead_ms for s in samples)
    total_subcall_ms = sum(s.subcall_overhead_ms for s in samples)
    total_catches = sum(s.hook_catches for s in samples)
    by_target: list[dict[str, Any]] = []
    grouped: dict[str, list[SampleResult]] = {}
    for s in samples:
        grouped.setdefault(s.target, []).append(s)
    for target, rows in grouped.items():
        t_wall = sum(r.wall_ms for r in rows)
        t_hook = sum(r.hook_overhead_ms for r in rows)
        t_sub = sum(r.subcall_overhead_ms for r in rows)
        t_catches = sum(r.hook_catches for r in rows)
        by_target.append(
            {
                "target": target,
                "runs": len(rows),
                "hook_overhead_ms": round(t_hook, 2),
                "subcall_overhead_ms": round(t_sub, 2),
                "hook_overhead_pct": round(min(100.0, (t_hook / t_wall) * 100.0), 2)
                if t_wall > 0
                else 0.0,
                "hook_catches": t_catches,
                "ms_per_catch": round(t_hook / float(t_catches), 2) if t_catches > 0 else None,
            }
        )
    return {
        "total_hook_overhead_ms": round(total_hook_ms, 2),
        "total_subcall_overhead_ms": round(total_subcall_ms, 2),
        "total_hook_catches": total_catches,
        "hook_overhead_pct": round(min(100.0, (total_hook_ms / total_wall) * 100.0), 2)
        if total_wall > 0
        else 0.0,
        "ms_per_catch": round(total_hook_ms / float(total_catches), 2)
        if total_catches > 0
        else None,
        "by_target": by_target,
    }


def load_mock_fixture_samples(
    fixture_path: Path,
    *,
    targets: Sequence[str],
    iterations: int,
    pricing_cfg: PricingConfig,
) -> list[SampleResult]:
    """Load deterministic samples from a JSON fixture file (``samples`` list or ``targets`` map)."""
    if not fixture_path.is_file():
        raise FileNotFoundError(f"Mock fixture file not found: {fixture_path}")
    raw = json.loads(fixture_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Mock fixture must be a JSON object: {fixture_path}")

    target_set = set(targets)
    results: list[SampleResult] = []

    if isinstance(raw.get("samples"), list):
        per_target_counts: dict[str, int] = {}
        for idx, item in enumerate(raw["samples"]):
            if not isinstance(item, dict):
                raise ValueError(f"samples[{idx}] must be a JSON object")
            tname = str(item.get("target") or "").strip()
            if tname not in TARGET_SPECS:
                raise ValueError(f"Unknown target in mock fixture: {tname!r}")
            if tname not in target_set:
                continue
            count = per_target_counts.get(tname, 0) + 1
            per_target_counts[tname] = count
            spec = TARGET_SPECS[tname]
            results.append(
                _build_priced_sample(
                    spec=spec,
                    iteration=int(item.get("iteration", count)),
                    ok=bool(item.get("ok", True)),
                    model=item.get("model"),
                    wall_ms=float(item.get("wall_ms", 0.0)),
                    input_tokens=int(item.get("input_tokens", 0)),
                    cached_input_tokens=int(item.get("cached_input_tokens", 0)),
                    output_tokens=int(item.get("output_tokens", 0)),
                    hook_overhead_ms=float(item.get("hook_overhead_ms", 0.0)),
                    subcall_count=int(item.get("subcall_count", 0)),
                    subcall_overhead_ms=float(item.get("subcall_overhead_ms", 0.0)),
                    hook_catches=int(item.get("hook_catches", 0)),
                    context_breakdown=item.get("context_breakdown")
                    if isinstance(item.get("context_breakdown"), dict)
                    else None,
                    pricing_cfg=pricing_cfg,
                    call_id=item.get("call_id"),
                    error=item.get("error"),
                )
            )
        return results

    raw_targets = raw.get("targets")
    if isinstance(raw_targets, dict):
        for tname in targets:
            spec = TARGET_SPECS[tname]
            entries = raw_targets.get(tname)
            if not isinstance(entries, list) or not entries:
                continue
            for it in range(1, iterations + 1):
                entry = entries[(it - 1) % len(entries)]
                if not isinstance(entry, dict):
                    raise ValueError(f"targets.{tname}[{it - 1}] must be a JSON object")
                results.append(
                    _build_priced_sample(
                        spec=spec,
                        iteration=it,
                        ok=bool(entry.get("ok", True)),
                        model=entry.get("model"),
                        wall_ms=float(entry.get("wall_ms", 0.0)),
                        input_tokens=int(entry.get("input_tokens", 0)),
                        cached_input_tokens=int(entry.get("cached_input_tokens", 0)),
                        output_tokens=int(entry.get("output_tokens", 0)),
                        hook_overhead_ms=float(entry.get("hook_overhead_ms", 0.0)),
                        subcall_count=int(entry.get("subcall_count", 0)),
                        subcall_overhead_ms=float(entry.get("subcall_overhead_ms", 0.0)),
                        hook_catches=int(entry.get("hook_catches", 0)),
                        context_breakdown=entry.get("context_breakdown")
                        if isinstance(entry.get("context_breakdown"), dict)
                        else None,
                        pricing_cfg=pricing_cfg,
                        call_id=entry.get("call_id") or f"CL-mock-{tname}-{it}",
                        error=entry.get("error"),
                    )
                )
        return results

    raise ValueError(f"Mock fixture must contain a 'samples' list or 'targets' map: {fixture_path}")


def generate_dry_run_samples(
    *,
    targets: Sequence[str],
    iterations: int,
    pricing_cfg: PricingConfig,
) -> list[SampleResult]:
    """Generate deterministic baseline samples without spawning subprocesses or network I/O."""
    results: list[SampleResult] = []
    for tname in targets:
        spec = TARGET_SPECS[tname]
        rows = _DRY_RUN_BASELINE[tname]
        for it in range(1, iterations + 1):
            row = rows[(it - 1) % len(rows)]
            results.append(
                _build_priced_sample(
                    spec=spec,
                    iteration=it,
                    ok=True,
                    model=str(row["model"]),
                    wall_ms=float(row["wall_ms"]),
                    input_tokens=int(row["input_tokens"]),
                    cached_input_tokens=int(row["cached_input_tokens"]),
                    output_tokens=int(row["output_tokens"]),
                    hook_overhead_ms=float(row["hook_overhead_ms"]),
                    subcall_count=int(row["subcall_count"]),
                    subcall_overhead_ms=float(row["subcall_overhead_ms"]),
                    pricing_cfg=pricing_cfg,
                    call_id=f"CL-dryrun-{tname}-{it}",
                )
            )
    return results


def _resolve_cli_cmd(name: str, module_name: str) -> list[str]:
    repo_bin = REPO_ROOT / "bin" / name
    if repo_bin.is_file() and os.access(repo_bin, os.X_OK):
        return [str(repo_bin)]
    found = shutil.which(name)
    if found:
        return [found]
    return [sys.executable, "-m", module_name]


def _query_gateway_call_tree_overhead(
    *,
    gateway_url: str,
    gateway_token: str,
    parent_call_id: str,
    timeout_seconds: float = 3.0,
) -> tuple[int, float, float, int, dict[str, Any] | None]:
    """Best-effort recursive Call-Tree query via ``/v1/telemetry/tree/{id}`` (falls back to flat)."""
    if not gateway_token or not parent_call_id:
        return 0, 0.0, 0.0, 0, None

    tree_url = f"{gateway_url.rstrip('/')}/v1/telemetry/tree/{urllib.parse.quote(parent_call_id)}"
    req_tree = urllib.request.Request(
        tree_url,
        method="GET",
        headers={"Authorization": f"Bearer {gateway_token}"},
    )
    try:
        with urllib.request.urlopen(req_tree, timeout=timeout_seconds) as resp:
            tree = json.loads(resp.read().decode("utf-8", errors="replace"))
        if isinstance(tree, dict) and isinstance(tree.get("totals"), dict):
            totals = tree["totals"]
            root_obj = tree.get("root") if isinstance(tree.get("root"), dict) else {}
            ctx_bd = (
                root_obj.get("context_breakdown")
                if isinstance(root_obj.get("context_breakdown"), dict)
                else None
            )
            return (
                int(totals.get("subcall_nodes") or 0),
                round(float(totals.get("subcall_duration_ms") or 0.0), 2),
                round(float(totals.get("hook_duration_ms") or 0.0), 2),
                int(totals.get("hook_catches") or 0),
                ctx_bd,
            )
    except (OSError, urllib.error.URLError, ValueError):
        pass

    subcall_count, subcall_ms, hook_ms = _query_gateway_subcalls(
        gateway_url=gateway_url,
        gateway_token=gateway_token,
        parent_call_id=parent_call_id,
        timeout_seconds=timeout_seconds,
    )
    return subcall_count, subcall_ms, hook_ms, 0, None


def _query_gateway_subcalls(
    *,
    gateway_url: str,
    gateway_token: str,
    parent_call_id: str,
    timeout_seconds: float = 3.0,
) -> tuple[int, float, float]:
    """Best-effort query of child turns linked by ``parent_call_id`` on ``mypai-gateway``."""
    if not gateway_token or not parent_call_id:
        return 0, 0.0, 0.0
    qs = urllib.parse.urlencode({"parent_call_id": parent_call_id, "limit": "50"})
    url = f"{gateway_url.rstrip('/')}/v1/telemetry/turns?{qs}"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"Authorization": f"Bearer {gateway_token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (OSError, urllib.error.URLError, ValueError):
        return 0, 0.0, 0.0
    items = data.get("turns") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return 0, 0.0, 0.0
    subcall_count = 0
    subcall_ms = 0.0
    hook_ms = 0.0
    for item in items:
        if not isinstance(item, dict):
            continue
        dur = item.get("duration_ms")
        dur_ms = float(dur) if isinstance(dur, (int, float)) and dur >= 0 else 0.0
        source = str(item.get("source") or "")
        ctype = str(item.get("caller_type") or "")
        if ctype == "hook" or source.startswith("hook:"):
            hook_ms += dur_ms
        else:
            subcall_count += 1
            subcall_ms += dur_ms
    return subcall_count, round(subcall_ms, 2), round(hook_ms, 2)


def _run_live_cli_sample(
    *,
    spec: TargetSpec,
    iteration: int,
    prompt: str,
    timeout_seconds: float,
    gateway_url: str,
    gateway_token: str,
    pricing_cfg: PricingConfig,
    env: Mapping[str, str],
) -> SampleResult:
    run_env = dict(env)
    call_id = mint_call_id()
    run_env[CALL_ID_ENV] = call_id
    with tempfile.TemporaryDirectory(prefix=f"mypai-bench-{spec.name}-") as td:
        tmp = Path(td)
        trace_path = tmp / "trace.jsonl"
        bridge_log = tmp / "bridge.jsonl"
        if spec.name == "lifeos":
            run_env["OMP_BRIDGE_LOG"] = str(bridge_log)

        if spec.name in ("omp", "lifeos", "dagu-stage"):
            cmd = [*_resolve_cli_cmd("omp-call", "mypai.cli.omp_call"), "--local"]
            if spec.name == "lifeos":
                cmd.append("--lifeos")
            cmd.extend(["--workflow", "--trace", str(trace_path), "--parent-call-id", call_id])
            if spec.name == "dagu-stage":
                cmd.extend(["--source", "workflow:bench-dagu-stage"])
            else:
                cmd.extend(["--source", f"bench:{spec.name}"])
            cmd.append(prompt)
            before_tx: dict[Path, float] = {}
        else:
            cmd = [
                *_resolve_cli_cmd("agy-call", "mypai.cli.agy_call"),
                "--workflow",
                "--trace",
                str(trace_path),
                "--parent-call-id",
                call_id,
                "--source",
                "bench:agy-call",
                "--print-timeout",
                f"{max(1, int(round(timeout_seconds)))}s",
                prompt,
            ]
            before_tx = snapshot_agy_brain_transcripts(env=run_env)

        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                env=run_env,
                capture_output=True,
                text=True,
                timeout=timeout_seconds + 15.0,
                check=False,
            )
            wall_ms = (time.monotonic() - t0) * 1000.0
        except subprocess.TimeoutExpired:
            wall_ms = (time.monotonic() - t0) * 1000.0
            return _build_priced_sample(
                spec=spec,
                iteration=iteration,
                ok=False,
                model=spec.default_model,
                wall_ms=wall_ms,
                input_tokens=0,
                cached_input_tokens=0,
                output_tokens=0,
                hook_overhead_ms=0.0,
                subcall_count=0,
                subcall_overhead_ms=0.0,
                pricing_cfg=pricing_cfg,
                call_id=call_id,
                error=f"timed out after {timeout_seconds:g}s",
            )
        except OSError as exc:
            wall_ms = (time.monotonic() - t0) * 1000.0
            return _build_priced_sample(
                spec=spec,
                iteration=iteration,
                ok=False,
                model=spec.default_model,
                wall_ms=wall_ms,
                input_tokens=0,
                cached_input_tokens=0,
                output_tokens=0,
                hook_overhead_ms=0.0,
                subcall_count=0,
                subcall_overhead_ms=0.0,
                pricing_cfg=pricing_cfg,
                call_id=call_id,
                error=str(exc),
            )

        raw_trace = (
            trace_path.read_text(encoding="utf-8", errors="replace") if trace_path.is_file() else ""
        )
        hook_ms, _, bridge_catches, _ = parse_bridge_hook_metrics(bridge_log)
        subcalls, subcall_ms, gw_hook_ms, gw_catches, ctx_bd = _query_gateway_call_tree_overhead(
            gateway_url=gateway_url,
            gateway_token=gateway_token,
            parent_call_id=call_id,
        )
        effective_hook_ms = max(hook_ms, gw_hook_ms)
        effective_catches = max(bridge_catches, gw_catches)

        if spec.name == "agy-call":
            meta = extract_agy_stream_json_meta(raw_trace)
            model = meta.get("model") or spec.default_model
            in_tok = int(meta.get("input_tokens") or 0)
            cached_tok = int(meta.get("cached_input_tokens") or 0)
            out_tok = int(meta.get("output_tokens") or 0)
            if in_tok == 0 and out_tok == 0:
                tx_path = resolve_agy_transcript_path(
                    conversation_id=meta.get("conversation_id"),
                    transcript_path=meta.get("transcript_path"),
                    env=run_env,
                )
                if tx_path is None:
                    detected = find_single_updated_agy_transcript(before_tx, env=run_env)
                    if detected is not None:
                        _, tx_path = detected
                if tx_path is not None:
                    tx_meta = read_agy_transcript_meta(tx_path)
                    if tx_meta is not None:
                        model = tx_meta.get("model") or model
                        in_tok = int(tx_meta.get("input_tokens") or 0)
                        cached_tok = int(tx_meta.get("cached_input_tokens") or 0)
                        out_tok = int(tx_meta.get("output_tokens") or 0)
        else:
            parsed = parse_omp_events(raw_trace, spec.default_model)
            model = parsed.model_name or spec.default_model
            in_tok = parsed.usage.input_tokens
            cached_tok = parsed.usage.cache_read_input_tokens
            out_tok = parsed.usage.output_tokens

        err = (
            None
            if proc.returncode == 0
            else (proc.stderr.strip() or f"exit {proc.returncode}")[:300]
        )
        return _build_priced_sample(
            spec=spec,
            iteration=iteration,
            ok=proc.returncode == 0,
            model=model,
            wall_ms=wall_ms,
            input_tokens=in_tok,
            cached_input_tokens=cached_tok,
            output_tokens=out_tok,
            hook_overhead_ms=effective_hook_ms,
            subcall_count=subcalls,
            subcall_overhead_ms=subcall_ms,
            hook_catches=effective_catches,
            context_breakdown=ctx_bd,
            pricing_cfg=pricing_cfg,
            call_id=call_id,
            error=err,
        )


def _run_live_session_sample(
    *,
    spec: TargetSpec,
    iteration: int,
    prompt: str,
    timeout_seconds: float,
    gateway_url: str,
    gateway_token: str,
    pricing_cfg: PricingConfig,
) -> SampleResult:
    session_name = spec.session_name or spec.name
    call_id = mint_call_id()
    if not gateway_token:
        return _build_priced_sample(
            spec=spec,
            iteration=iteration,
            ok=False,
            model=spec.default_model,
            wall_ms=0.0,
            input_tokens=0,
            cached_input_tokens=0,
            output_tokens=0,
            hook_overhead_ms=0.0,
            subcall_count=0,
            subcall_overhead_ms=0.0,
            pricing_cfg=pricing_cfg,
            call_id=call_id,
            error="MYPAI_GATEWAY_TOKEN is not set (required for live named-session profiling)",
        )

    url = f"{gateway_url.rstrip('/')}/v1/sessions/{urllib.parse.quote(session_name)}/send"
    body = json.dumps(
        {
            "message": prompt,
            "source": f"bench:{session_name}",
            "parent_call_id": call_id,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {gateway_token}",
        },
    )
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        wall_ms = (time.monotonic() - t0) * 1000.0
    except (OSError, urllib.error.URLError, ValueError) as exc:
        wall_ms = (time.monotonic() - t0) * 1000.0
        return _build_priced_sample(
            spec=spec,
            iteration=iteration,
            ok=False,
            model=spec.default_model,
            wall_ms=wall_ms,
            input_tokens=0,
            cached_input_tokens=0,
            output_tokens=0,
            hook_overhead_ms=0.0,
            subcall_count=0,
            subcall_overhead_ms=0.0,
            pricing_cfg=pricing_cfg,
            call_id=call_id,
            error=str(exc)[:300],
        )

    usage = (
        data.get("usage") if isinstance(data, dict) and isinstance(data.get("usage"), dict) else {}
    )
    in_tok = int(usage.get("input_tokens") or usage.get("input") or 0)
    cached_tok = int(usage.get("cached_input_tokens") or usage.get("cacheRead") or 0)
    out_tok = int(usage.get("output_tokens") or usage.get("output") or 0)
    model = (data.get("model") if isinstance(data, dict) else None) or spec.default_model
    resp_call_id = (data.get("call_id") if isinstance(data, dict) else None) or call_id
    subcalls, subcall_ms, hook_ms, hook_catches, ctx_bd = _query_gateway_call_tree_overhead(
        gateway_url=gateway_url,
        gateway_token=gateway_token,
        parent_call_id=str(resp_call_id),
    )
    return _build_priced_sample(
        spec=spec,
        iteration=iteration,
        ok=True,
        model=str(model),
        wall_ms=wall_ms,
        input_tokens=in_tok,
        cached_input_tokens=cached_tok,
        output_tokens=out_tok,
        hook_overhead_ms=hook_ms,
        subcall_count=subcalls,
        subcall_overhead_ms=subcall_ms,
        hook_catches=hook_catches,
        context_breakdown=ctx_bd,
        pricing_cfg=pricing_cfg,
        call_id=str(resp_call_id),
    )


def run_benchmark(
    *,
    targets: Sequence[str],
    iterations: int,
    prompt: str,
    dry_run: bool,
    mock_fixture: Path | None,
    pricing_config_path: Path | None,
    gateway_url: str | None = None,
    gateway_token: str | None = None,
    timeout_seconds: float = 120.0,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Execute benchmark across *targets* and return the full JSON-serializable report."""
    source_env = os.environ if env is None else env
    resolved_pricing = pricing_config_path
    if resolved_pricing is None:
        repo_pricing = REPO_ROOT / "config" / "pricing.yml"
        if repo_pricing.is_file():
            resolved_pricing = repo_pricing
    pricing_cfg = load_pricing(resolved_pricing, env=source_env)

    mode = "mock-fixture" if mock_fixture is not None else ("dry-run" if dry_run else "live")
    if mock_fixture is not None:
        samples = load_mock_fixture_samples(
            mock_fixture,
            targets=targets,
            iterations=iterations,
            pricing_cfg=pricing_cfg,
        )
    elif dry_run:
        samples = generate_dry_run_samples(
            targets=targets,
            iterations=iterations,
            pricing_cfg=pricing_cfg,
        )
    else:
        gw_url = resolve_gateway_url(gateway_url, env=source_env)
        gw_tok = (
            gateway_token.strip()
            if gateway_token is not None
            else resolve_gateway_token(env=source_env)
        )
        samples = []
        for tname in targets:
            spec = TARGET_SPECS[tname]
            for it in range(1, iterations + 1):
                if spec.kind == "session":
                    samples.append(
                        _run_live_session_sample(
                            spec=spec,
                            iteration=it,
                            prompt=prompt,
                            timeout_seconds=timeout_seconds,
                            gateway_url=gw_url,
                            gateway_token=gw_tok,
                            pricing_cfg=pricing_cfg,
                        )
                    )
                else:
                    samples.append(
                        _run_live_cli_sample(
                            spec=spec,
                            iteration=it,
                            prompt=prompt,
                            timeout_seconds=timeout_seconds,
                            gateway_url=gw_url,
                            gateway_token=gw_tok,
                            pricing_cfg=pricing_cfg,
                            env=source_env,
                        )
                    )

    summaries = aggregate_samples(samples, target_order=targets)
    hook_roi = compute_benchmark_hook_roi(samples)
    all_ok = bool(samples) and all(s.ok for s in samples)
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "mode": mode,
        "iterations": iterations,
        "prompt": prompt,
        "pricing_source": pricing_cfg.source_path,
        "pricing_load_error": pricing_cfg.load_error,
        "ok": all_ok,
        "targets": list(targets),
        "hook_roi": hook_roi,
        "summary": [asdict(s) for s in summaries],
        "samples": [asdict(s) for s in samples],
    }


def render_markdown_report(report: Mapping[str, Any]) -> str:
    """Render a concise GitHub-Flavored Markdown comparison table for *report*."""
    lines: list[str] = [
        "# MyPAI Full-Pipeline Cost & Latency Profile",
        "",
        f"- **Mode:** `{report.get('mode', 'unknown')}`",
        f"- **Generated:** `{report.get('generated_at', '')}`",
        f"- **Iterations:** `{report.get('iterations', 0)}`",
        f"- **Pricing SSOT:** `{report.get('pricing_source') or 'unconfigured'}`",
        "",
        "| Target | Lane | Model | OK | p50 (ms) | p95 (ms) | In Tok | Cached | Cache % | Out Tok | Hook (ms) | Catches | Subcalls | Subcall (ms) | Overhead % | Est. Cost (USD) |",
        "| :--- | :--- | :--- | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in report.get("summary", []):
        if not isinstance(row, Mapping):
            continue
        lines.append(
            f"| `{row['target']}` | {row['lane']} | `{row['model']}` "
            f"| {row['ok_runs']}/{row['runs']} "
            f"| {row['latency_p50_ms']:.1f} | {row['latency_p95_ms']:.1f} "
            f"| {row['total_input_tokens']} | {row['total_cached_input_tokens']} "
            f"| {row['cache_hit_pct']:.1f}% | {row['total_output_tokens']} "
            f"| {row['mean_hook_overhead_ms']:.1f} | {row.get('total_hook_catches', 0)} "
            f"| {row['total_subcalls']} "
            f"| {row['mean_subcall_overhead_ms']:.1f} | {row['overhead_pct']:.1f}% "
            f"| ${row['total_cost_usd']:.6f} |"
        )
    hook_roi = report.get("hook_roi")
    if isinstance(hook_roi, Mapping):
        ms_per_catch = hook_roi.get("ms_per_catch")
        ms_per_catch_str = (
            f"{float(ms_per_catch):.1f} ms" if isinstance(ms_per_catch, (int, float)) else "n/a"
        )
        lines.extend(
            [
                "",
                "## Hook & Guard Cost-vs-Catch ROI",
                "",
                f"- **Total Hook Overhead:** `{float(hook_roi.get('total_hook_overhead_ms', 0.0)):.1f} ms` ({float(hook_roi.get('hook_overhead_pct', 0.0)):.1f}% of wall time)",
                f"- **Total Subcall Overhead:** `{float(hook_roi.get('total_subcall_overhead_ms', 0.0)):.1f} ms`",
                f"- **Total Hook Catches:** `{int(hook_roi.get('total_hook_catches', 0))}` (`ms/catch`: `{ms_per_catch_str}`)",
            ]
        )
    return "\n".join(lines) + "\n"


def parse_target_list(raw_targets: Sequence[str] | None) -> list[str]:
    """Parse ``--targets`` values (comma-separated or repeated; ``all`` expands all 7 targets)."""
    if not raw_targets:
        return list(ALL_TARGET_NAMES)
    selected: list[str] = []
    seen: set[str] = set()
    for chunk in raw_targets:
        for item in chunk.split(","):
            name = item.strip().lower()
            if not name:
                continue
            if name == "all":
                for t in ALL_TARGET_NAMES:
                    if t not in seen:
                        seen.add(t)
                        selected.append(t)
                continue
            if name not in TARGET_SPECS:
                allowed = ", ".join(ALL_TARGET_NAMES)
                raise ValueError(
                    f"Unknown benchmark target {name!r} (expected one of: {allowed}, all)"
                )
            if name not in seen:
                seen.add(name)
                selected.append(name)
    if not selected:
        raise ValueError("No benchmark targets selected")
    return selected


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bench_pipeline_cost.py",
        description="Repeatable full-pipeline latency, token, cache-hit, cost, and hook/subcall profiler.",
    )
    parser.add_argument(
        "--targets",
        action="append",
        help=f"Comma-separated or repeatable target names (default: all). Choices: {', '.join(ALL_TARGET_NAMES)}, all",
    )
    parser.add_argument(
        "-n",
        "--iterations",
        type=int,
        default=None,
        help="Iterations per target (default: 3 in --dry-run/--mock-fixture, 1 in live mode)",
    )
    parser.add_argument(
        "--prompt",
        default=DEFAULT_PROMPT,
        help="Prompt string for live invocations",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run hermetically offline with deterministic built-in baseline samples (no subprocess/network I/O)",
    )
    parser.add_argument(
        "--mock-fixture",
        type=Path,
        default=None,
        help="Path to a JSON mock fixture file for hermetic offline CI verification",
    )
    parser.add_argument(
        "--pricing-config",
        type=Path,
        default=None,
        help="Explicit path to pricing.yml (defaults to repo config/pricing.yml or SSOT path)",
    )
    parser.add_argument(
        "--gateway-url",
        default=None,
        help="mypai-gateway base URL for live named-session and call-tree queries",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="Per-invocation timeout in seconds for live runs (default: 120)",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Write machine-readable JSON report to PATH",
    )
    parser.add_argument(
        "--markdown-out",
        type=Path,
        default=None,
        help="Write Markdown comparison report to PATH",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress stdout Markdown summary table",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EXIT_USAGE
        return code

    if args.dry_run and args.mock_fixture is not None:
        print("ERROR: --dry-run and --mock-fixture are mutually exclusive", file=sys.stderr)
        return EXIT_USAGE

    try:
        targets = parse_target_list(args.targets)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_USAGE

    iterations = (
        args.iterations
        if args.iterations is not None
        else (3 if (args.dry_run or args.mock_fixture is not None) else 1)
    )
    if iterations <= 0:
        print("ERROR: --iterations must be > 0", file=sys.stderr)
        return EXIT_USAGE
    if args.timeout <= 0:
        print("ERROR: --timeout must be > 0", file=sys.stderr)
        return EXIT_USAGE

    try:
        report = run_benchmark(
            targets=targets,
            iterations=iterations,
            prompt=args.prompt,
            dry_run=args.dry_run,
            mock_fixture=args.mock_fixture,
            pricing_config_path=args.pricing_config,
            gateway_url=args.gateway_url,
            timeout_seconds=args.timeout,
        )
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_USAGE

    md_text = render_markdown_report(report)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    if args.markdown_out is not None:
        args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_out.write_text(md_text, encoding="utf-8")
    if not args.quiet:
        print(md_text, end="")

    return EXIT_OK if report.get("ok") else EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
