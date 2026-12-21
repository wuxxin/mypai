"""Hermetic offline unit tests for tools/benchmarks/bench_working_spec.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_PATH = REPO_ROOT / "tools" / "benchmarks" / "bench_working_spec.py"


def _load_bench() -> Any:
    spec = importlib.util.spec_from_file_location("bench_working_spec", BENCH_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_loopback_validation_rejects_external_hosts() -> None:
    bench = _load_bench()
    assert bench.validate_loopback_url("http://127.0.0.1:21080/") == "http://127.0.0.1:21080"
    assert bench.validate_loopback_url("http://localhost:22085") == "http://localhost:22085"
    assert bench.validate_loopback_url("http://[::1]:21080") == "http://[::1]:21080"

    with pytest.raises(ValueError, match="loopback-only"):
        bench.validate_loopback_url("http://192.168.1.10:21080")
    with pytest.raises(ValueError, match="loopback-only"):
        bench.validate_loopback_url("https://api.openai.com/v1")
    with pytest.raises(ValueError, match="scheme"):
        bench.validate_loopback_url("file:///etc/passwd")


def test_synthetic_prompt_sizing_and_percentile_math() -> None:
    bench = _load_bench()
    assert bench.percentile([], 50.0) == 0.0
    assert bench.percentile([15.0], 95.0) == 15.0
    assert bench.percentile([10.0, 20.0, 30.0, 40.0], 50.0) == pytest.approx(25.0)
    assert bench.percentile([10.0, 20.0, 30.0, 40.0], 95.0) == pytest.approx(38.5)

    prompt_2k, tok_2k = bench.build_synthetic_prompt(2048, tier="2k", nonce="n1")
    prompt_16k, tok_16k = bench.build_synthetic_prompt(16384, tier="16k", nonce="n2")
    assert "tier=2k nonce=n1" in prompt_2k
    assert "tier=16k nonce=n2" in prompt_16k
    assert 1700 <= tok_2k <= 2300
    assert 14000 <= tok_16k <= 18500
    assert tok_16k > tok_2k


def test_sysfs_gpu_snapshot_reads_mock_drm_tree(tmp_path: Path) -> None:
    bench = _load_bench()
    drm = tmp_path / "drm"
    c1 = drm / "card1" / "device"
    c2 = drm / "card2" / "device"
    c1.mkdir(parents=True)
    c2.mkdir(parents=True)

    (c1 / "device").write_text("0x744c\n", encoding="utf-8")
    (c1 / "mem_info_vram_used").write_text(str(24000 * 1024 * 1024), encoding="utf-8")
    (c1 / "mem_info_vram_total").write_text(str(24560 * 1024 * 1024), encoding="utf-8")
    (c1 / "mem_info_gtt_used").write_text(str(64 * 1024 * 1024), encoding="utf-8")
    (c1 / "mem_info_gtt_total").write_text(str(60000 * 1024 * 1024), encoding="utf-8")

    (c2 / "device").write_text("0x1638\n", encoding="utf-8")
    (c2 / "mem_info_vram_used").write_text(str(4500 * 1024 * 1024), encoding="utf-8")
    (c2 / "mem_info_vram_total").write_text(str(8192 * 1024 * 1024), encoding="utf-8")
    (c2 / "mem_info_gtt_used").write_text(str(800 * 1024 * 1024), encoding="utf-8")
    (c2 / "mem_info_gtt_total").write_text(str(60000 * 1024 * 1024), encoding="utf-8")

    gpus = bench.read_sysfs_gpu_snapshot(drm_root=drm)
    assert len(gpus) == 2
    assert gpus[0]["role"] == "dgpu"
    assert gpus[0]["vram_used_mib"] == 24000.0
    assert gpus[1]["role"] == "igpu"
    assert gpus[1]["vram_total_mib"] == 8192.0


@pytest.mark.asyncio
async def test_offline_selftest_all_four_suites_and_markdown_rendering(tmp_path: Path) -> None:
    bench = _load_bench()
    r_tr, g_tr = bench.create_offline_selftest_transports()
    async with httpx.AsyncClient(transport=r_tr) as rc, httpx.AsyncClient(transport=g_tr) as gc:
        report = await bench.run_benchmark(
            mode="offline-selftest",
            tier_names=["2k", "12k", "32k", "64k"],
            hot_turns=4,
            workflow_runs=2,
            router_client=rc,
            gateway_client=gc,
            drm_root=tmp_path / "missing_drm",
        )

    assert report["mode"] == "offline-selftest"
    s1 = report["suites"]["context_scaling"]
    assert [r["tier"] for r in s1["tiers"]] == ["2k", "12k", "32k", "64k"]
    assert s1["recommended_context_ceiling"] == "64k"
    for row in s1["tiers"]:
        assert row["error_count"] == 0
        assert row["hot_turns"] == 4
        assert row["hot_turns_per_min"] > 0
        assert row["kv_cache_reuse_ratio"] > 0.5
        assert row["cold_ttft_ms"] >= row["hot_ttft_ms_p50"]

    s2 = report["suites"]["workflow_profiles"]
    assert [p["profile"] for p in s2["profiles"]] == [
        "workflow_json_chat",
        "tiny_judge_haiku",
        "fim_inline_edit",
    ]
    assert all(p["ok_count"] == 2 and p["error_count"] == 0 for p in s2["profiles"])

    s3 = report["suites"]["heterogeneous_contention"]
    assert len(s3["backends"]) == 5
    assert all(b["error_count"] == 0 for b in s3["backends"])
    assert s3["dgpu_vram_delta_mib"] == 0.0
    assert s3["igpu_within_uma_budget"] is True
    assert s3["gpu_after_burst"]["source"] == "gateway_overview"

    s4 = report["suites"]["queue_concurrency"]
    assert len(s4["arms"]) == 2
    assert s4["arms"][0]["concurrency"] == 1
    assert s4["arms"][1]["concurrency"] == 2
    assert s4["arms"][0]["ok_count"] == 4
    assert s4["arms"][1]["ok_count"] == 4

    md = report["markdown"]
    assert "### Working Specification & Performance Envelope" in md
    assert "#### 1. Context-Size Scaling & Cold vs. Hot-Turn Rate" in md
    assert "#### 2. Representative MyPAI Workflow Profiles" in md
    assert "#### 3. Heterogeneous Parallel Contention" in md
    assert "#### 4. Queue & Concurrency Envelope" in md


def test_cli_offline_selftest_writes_json_and_markdown_outputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bench = _load_bench()
    json_out = tmp_path / "working_spec.json"
    md_out = tmp_path / "working_spec.md"
    rc = bench.main(
        [
            "--mode",
            "offline-selftest",
            "--tiers",
            "2k,16k,64k",
            "--hot-turns",
            "2",
            "--workflow-runs",
            "2",
            "--json-out",
            str(json_out),
            "--markdown-out",
            str(md_out),
        ]
    )
    assert rc == 0
    stdout = capsys.readouterr().out
    assert "### Working Specification & Performance Envelope" in stdout
    assert json_out.is_file()
    assert md_out.is_file()
    parsed = json.loads(json_out.read_text(encoding="utf-8"))
    assert len(parsed["suites"]["context_scaling"]["tiers"]) == 3
    assert parsed["suites"]["context_scaling"]["tiers"][0]["hot_turns"] == 2

    rc_bad = bench.main(["--router-url", "https://example.com/v1"])
    assert rc_bad == 2
