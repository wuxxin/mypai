"""Hermetic unit tests for ``tools/benchmarks/bench_pipeline_cost.py``."""

from __future__ import annotations

import http.server
import importlib.util
import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCH_SCRIPT = REPO_ROOT / "tools" / "benchmarks" / "bench_pipeline_cost.py"


def _load_bench_module() -> Any:
    spec = importlib.util.spec_from_file_location("bench_pipeline_cost", BENCH_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["bench_pipeline_cost"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_dry_run_all_targets_emits_valid_json_markdown_pricing_and_overhead(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bench = _load_bench_module()
    json_out = tmp_path / "report.json"
    md_out = tmp_path / "report.md"

    rc = bench.main(
        [
            "--dry-run",
            "--targets",
            "all",
            "--iterations",
            "3",
            "--json-out",
            str(json_out),
            "--markdown-out",
            str(md_out),
        ]
    )
    assert rc == 0
    stdout_md = capsys.readouterr().out
    assert json_out.is_file()
    assert md_out.is_file()
    assert md_out.read_text(encoding="utf-8") == stdout_md

    report = json.loads(json_out.read_text(encoding="utf-8"))
    assert report["ok"] is True
    assert report["mode"] == "dry-run"
    assert report["pricing_load_error"] is None
    assert report["targets"] == [
        "omp",
        "lifeos",
        "agy-call",
        "principal-chat",
        "lifeos-ops",
        "agy-ops",
        "dagu-stage",
    ]
    assert len(report["summary"]) == 7
    assert len(report["samples"]) == 21

    by_target = {row["target"]: row for row in report["summary"]}
    # Local pricing is non-zero API-equivalent via config/pricing.yml, cloud is higher
    assert by_target["omp"]["total_cost_usd"] > 0.0
    assert by_target["agy-call"]["total_cost_usd"] > by_target["omp"]["total_cost_usd"]
    assert by_target["lifeos"]["mean_hook_overhead_ms"] > 0.0
    assert by_target["lifeos"]["total_subcalls"] == 3
    assert by_target["dagu-stage"]["total_subcalls"] == 6
    assert 0.0 < by_target["principal-chat"]["cache_hit_pct"] <= 100.0
    assert by_target["omp"]["latency_p50_ms"] <= by_target["omp"]["latency_p95_ms"]

    # Markdown table contains all targets and expected headers
    for name in report["targets"]:
        assert f"| `{name}` |" in stdout_md
    assert "p50 (ms)" in stdout_md
    assert "Est. Cost (USD)" in stdout_md


def test_mock_fixture_supports_samples_and_targets_formats_and_error_exit_codes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bench = _load_bench_module()

    # 1. Explicit samples list fixture
    samples_fixture = tmp_path / "samples.json"
    samples_fixture.write_text(
        json.dumps(
            {
                "samples": [
                    {
                        "target": "omp",
                        "iteration": 1,
                        "ok": True,
                        "model": "llama.cpp/chat",
                        "wall_ms": 1000.0,
                        "input_tokens": 1000,
                        "cached_input_tokens": 500,
                        "output_tokens": 100,
                        "hook_overhead_ms": 0.0,
                        "subcall_count": 0,
                        "subcall_overhead_ms": 0.0,
                    },
                    {
                        "target": "omp",
                        "iteration": 2,
                        "ok": True,
                        "model": "llama.cpp/chat",
                        "wall_ms": 2000.0,
                        "input_tokens": 1000,
                        "cached_input_tokens": 900,
                        "output_tokens": 100,
                        "hook_overhead_ms": 0.0,
                        "subcall_count": 0,
                        "subcall_overhead_ms": 0.0,
                    },
                    {
                        "target": "agy-call",
                        "iteration": 1,
                        "ok": True,
                        "model": "gemini-4-neon-high",
                        "wall_ms": 3000.0,
                        "input_tokens": 2000,
                        "cached_input_tokens": 1000,
                        "output_tokens": 200,
                        "hook_overhead_ms": 30.0,
                        "subcall_count": 1,
                        "subcall_overhead_ms": 270.0,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    out_json = tmp_path / "mock-out.json"
    rc = bench.main(
        [
            "--mock-fixture",
            str(samples_fixture),
            "--targets",
            "omp,agy-call",
            "--json-out",
            str(out_json),
            "--quiet",
        ]
    )
    assert rc == 0
    assert capsys.readouterr().out == ""
    data = json.loads(out_json.read_text(encoding="utf-8"))
    by_target = {r["target"]: r for r in data["summary"]}
    assert by_target["omp"]["latency_p50_ms"] == 1500.0
    assert by_target["omp"]["latency_p95_ms"] == 1950.0
    assert by_target["omp"]["cache_hit_pct"] == 70.0
    assert by_target["agy-call"]["overhead_pct"] == 10.0

    # 2. Failed sample returns exit 1
    failing_fixture = tmp_path / "fail.json"
    failing_fixture.write_text(
        json.dumps(
            {
                "targets": {
                    "lifeos-ops": [
                        {
                            "ok": False,
                            "wall_ms": 500.0,
                            "error": "gateway timeout",
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    rc_fail = bench.main(
        ["--mock-fixture", str(failing_fixture), "--targets", "lifeos-ops", "--iterations", "1"]
    )
    assert rc_fail == 1
    capsys.readouterr()

    # 3. Invalid CLI combinations return exit 2
    assert bench.main(["--dry-run", "--mock-fixture", str(samples_fixture)]) == 2
    assert bench.main(["--dry-run", "--targets", "nonexistent-target"]) == 2
    assert bench.main(["--dry-run", "--iterations", "0"]) == 2
    assert bench.main(["--mock-fixture", str(tmp_path / "missing.json")]) == 2
    capsys.readouterr()


def test_math_helpers_and_bridge_log_parser(tmp_path: Path) -> None:
    bench = _load_bench_module()
    assert bench.compute_percentile([], 50.0) == 0.0
    assert bench.compute_percentile([42.0], 95.0) == 42.0
    assert bench.compute_percentile([100.0, 200.0, 300.0, 400.0], 50.0) == 250.0
    assert bench.compute_percentile([100.0, 200.0, 300.0, 400.0], 95.0) == 385.0

    assert bench.compute_cache_hit_pct(0, 0) == 0.0
    assert bench.compute_cache_hit_pct(1000, 750) == 75.0
    assert bench.compute_cache_hit_pct(100, 150) == 100.0

    bridge_log = tmp_path / "bridge.jsonl"
    bridge_log.write_text(
        "\n".join(
            [
                json.dumps({"event": "session_start", "session_id": "s1"}),
                json.dumps(
                    {"hook": "PromptProcessing.hook.ts", "cc": "UserPromptSubmit", "ms": 120.5}
                ),
                json.dumps({"hook": "EventLogger.hook.ts", "cc": "Stop", "ms": 24.5}),
                "not-json-line",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    total_ms, count = bench.parse_bridge_hook_overhead_ms(bridge_log)
    assert total_ms == 145.0
    assert count == 2


def test_live_cli_and_named_session_profiling_with_mocked_subprocess_and_gateway(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bench = _load_bench_module()

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            assert self.path == "/v1/sessions/principal-chat/send"
            self.send_response(200)
            self.end_headers()
            resp = {
                "text": "OK",
                "model": "llama.cpp/chat",
                "call_id": body["parent_call_id"],
                "usage": {
                    "input_tokens": 3000,
                    "cached_input_tokens": 2400,
                    "output_tokens": 25,
                },
            }
            self.wfile.write(json.dumps(resp).encode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.end_headers()
            turns = {
                "turns": [
                    {"caller_type": "hook", "source": "hook:PromptProcessing", "duration_ms": 80},
                    {"caller_type": "headless-harness", "source": "omp:sub", "duration_ms": 140},
                ]
            }
            self.wfile.write(json.dumps(turns).encode("utf-8"))

        def log_message(self, format: str, *args: Any) -> None:
            del format, args

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def _fake_run(
        cmd: list[str],
        *,
        env: dict[str, str],
        capture_output: bool = False,
        text: bool = False,
        timeout: float | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del capture_output, text, timeout, check
        trace_idx = cmd.index("--trace")
        trace_path = Path(cmd[trace_idx + 1])
        trace_path.write_text(
            json.dumps(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "provider": "llama.cpp",
                        "model": "chat",
                        "content": [{"type": "text", "text": "OK"}],
                        "usage": {"input": 1800, "cacheRead": 900, "output": 16},
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        if "OMP_BRIDGE_LOG" in env:
            Path(env["OMP_BRIDGE_LOG"]).write_text(
                json.dumps({"hook": "PromptProcessing.hook.ts", "ms": 95}) + "\n",
                encoding="utf-8",
            )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="OK\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    try:
        report = bench.run_benchmark(
            targets=["lifeos", "principal-chat"],
            iterations=1,
            prompt="Reply OK",
            dry_run=False,
            mock_fixture=None,
            pricing_config_path=REPO_ROOT / "config" / "pricing.yml",
            gateway_url=f"http://127.0.0.1:{port}",
            gateway_token="tok-bench",
            timeout_seconds=10.0,
            env={},
        )
        assert report["ok"] is True
        by_target = {r["target"]: r for r in report["summary"]}
        assert by_target["lifeos"]["total_input_tokens"] == 1800
        assert by_target["lifeos"]["cache_hit_pct"] == 50.0
        assert by_target["lifeos"]["mean_hook_overhead_ms"] == 95.0
        assert by_target["lifeos"]["total_subcalls"] == 1
        assert by_target["lifeos"]["mean_subcall_overhead_ms"] == 140.0
        assert by_target["principal-chat"]["total_input_tokens"] == 3000
        assert by_target["principal-chat"]["cache_hit_pct"] == 80.0
        assert by_target["principal-chat"]["mean_hook_overhead_ms"] == 80.0
    finally:
        server.shutdown()
        server.server_close()
