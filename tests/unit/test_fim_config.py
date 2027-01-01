"""Hermetic offline unit tests for Fast iGPU FIM config, Zed settings, and bench_fim.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCH_FIM_PATH = REPO_ROOT / "benchmarks" / "bench_fim.py"
ZED_FIM_PATH = REPO_ROOT / "config" / "zed" / "settings.example.json"
LOCAL_INFERENCE_YML = REPO_ROOT / "local-inference.yml"
ROUTER_YML = REPO_ROOT / "config" / "inference" / "router.yml"


def _load_bench_fim() -> Any:
    spec = importlib.util.spec_from_file_location("bench_fim", BENCH_FIM_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_zed_fim_settings_valid_and_matches_router() -> None:
    assert ZED_FIM_PATH.is_file()
    data = json.loads(ZED_FIM_PATH.read_text(encoding="utf-8"))
    # Local Chat & Agent settings
    oai_chat = data["language_models"]["openai_compatible"]["local-inference"]
    assert oai_chat["api_url"] == "http://127.0.0.1:21080/v1"
    assert oai_chat["extra_headers"]["X-Client-Id"] == "zed"
    assert data["agent"]["default_model"] == {"provider": "local-inference", "model": "chat"}
    # Optional manual-trigger FIM snippet
    ep = data["edit_predictions"]
    assert ep["mode"] == "manual"
    assert ep["provider"] == "open_ai_compatible_api"
    oai = ep["open_ai_compatible_api"]
    assert oai["api_url"] == "http://127.0.0.1:21080/v1/completions"
    assert oai["model"] == "fim"
    assert oai["prompt_format"] in ("qwen", "infer")
    assert isinstance(oai["max_output_tokens"], int) and oai["max_output_tokens"] > 0

    router_cfg = yaml.safe_load(ROUTER_YML.read_text(encoding="utf-8"))
    assert oai["model"] == router_cfg["backends"]["fim"]["alias"]


def test_local_fim_confinement_and_router_backend() -> None:
    manifest = yaml.safe_load(LOCAL_INFERENCE_YML.read_text(encoding="utf-8"))
    fim_svc = manifest["services"]["local-fim"]
    assert fim_svc["enabled"] is False
    assert fim_svc["cmd"] == "/usr/bin/llama-server"
    args = fim_svc["args"]
    assert "--host" in args and "127.0.0.1" in args
    assert "--port" in args and "20083" in args
    assert "--device" in args and "Vulkan0" in args
    assert "--kv-unified" in args
    assert "--flash-attn" in args and "on" in args
    assert "--cache-type-k" in args and "f16" in args
    assert "--cache-type-v" in args and "f16" in args
    assert "qwen2.5-coder-fim" in args

    caps = fim_svc["capabilities"]
    assert caps["hardware"] is True
    assert caps["ipc_share"] is False

    env = fim_svc["env"]
    assert env["ROCR_VISIBLE_DEVICES"] == ""
    assert env["HIP_VISIBLE_DEVICES"] == ""
    assert env["GGML_VK_VISIBLE_DEVICES"] == "0"

    systemd = fim_svc["systemd"]
    assert systemd["protect_proc"] == "invisible"
    assert systemd["restrict_namespaces"] is True
    assert systemd["restrict_suidsgid"] is True

    extra_mounts = fim_svc["mounts"]["extra"]
    assert any(
        m["src"] == "/data/public/machine-learning" and m["ro"] is True for m in extra_mounts
    )

    router_cfg = yaml.safe_load(ROUTER_YML.read_text(encoding="utf-8"))
    fim_backend = router_cfg["backends"]["fim"]
    assert fim_backend["enabled"] is False
    assert fim_backend["host"] == "127.0.0.1"
    assert fim_backend["port"] == 20083
    assert fim_backend["alias"] == "fim"
    assert fim_backend["physical_model"] == "qwen2.5-coder-fim"
    assert fim_backend["engine"] == "llama.cpp"
    assert fim_backend["aliases"] == []


def test_bench_fim_percentile_and_scoring_math() -> None:
    bench_fim = _load_bench_fim()
    assert bench_fim.percentile([], 50.0) == 0.0
    assert bench_fim.percentile([42.0], 95.0) == 42.0
    assert bench_fim.percentile([10.0, 20.0, 30.0, 40.0], 50.0) == pytest.approx(25.0)
    assert bench_fim.percentile([10.0, 20.0, 30.0, 40.0], 95.0) == pytest.approx(38.5)

    exact = bench_fim.score_completion(
        "  ordered[lo] + (ordered[hi] - ordered[lo]) * frac\n",
        "ordered[lo] + (ordered[hi] - ordered[lo]) * frac",
        ("ordered[lo]", "ordered[hi]", "frac"),
    )
    assert exact["exact_match"] is True
    assert exact["substring_match"] is True
    assert exact["substring_ratio"] == 1.0

    partial = bench_fim.score_completion(
        "ordered[lo] + frac",
        "ordered[lo] + (ordered[hi] - ordered[lo]) * frac",
        ("ordered[lo]", "ordered[hi]", "frac"),
    )
    assert partial["exact_match"] is False
    assert partial["substring_match"] is False
    assert partial["substring_ratio"] == pytest.approx(0.6667, abs=1e-4)


def test_bench_fim_vram_headroom_and_payloads() -> None:
    bench_fim = _load_bench_fim()
    qwen = bench_fim.resolve_candidate_spec("Qwen2.5-Coder-1.5B-Q4_K_M")
    sweep = bench_fim.resolve_candidate_spec("sweep-next-edit-1.5B")
    mellum = bench_fim.resolve_candidate_spec("Mellum-4b")

    q_vram = bench_fim.evaluate_vram_headroom(qwen, headroom_gib=2.65)
    s_vram = bench_fim.evaluate_vram_headroom(sweep, headroom_gib=2.65)
    m_vram = bench_fim.evaluate_vram_headroom(mellum, headroom_gib=2.65)

    assert q_vram["fits_headroom"] is True
    assert q_vram["margin_gib"] > 0
    assert s_vram["fits_headroom"] is True
    assert m_vram["fits_headroom"] is False
    assert m_vram["margin_gib"] < 0

    measured = bench_fim.evaluate_vram_headroom(qwen, headroom_gib=2.65, measured_delta_gib=1.32)
    assert measured["footprint_source"] == "measured"
    assert measured["effective_vram_gib"] == 1.32
    assert measured["fits_headroom"] is True

    case = bench_fim.CORPUS[0]
    c_path, c_body = bench_fim.build_request_payload(qwen, case, "completions")
    assert c_path == "/v1/completions"
    assert c_body["model"] == "qwen2.5-coder-fim"
    assert "<|fim_prefix|>" in c_body["prompt"]
    assert "<|fim_suffix|>" in c_body["prompt"]

    i_path, i_body = bench_fim.build_request_payload(qwen, case, "infill")
    assert i_path == "/infill"
    assert i_body["input_prefix"] == case.prefix
    assert i_body["input_suffix"] == case.suffix


def test_bench_fim_mocked_http_transport_and_winner_selection() -> None:
    bench_fim = _load_bench_fim()
    expected_by_prefix = {c.prefix: c.expected_exact for c in bench_fim.CORPUS}
    seen_routes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_routes.append(request.url.path)
        body = json.loads(request.content.decode("utf-8"))
        model = body.get("model", "")
        if model == "mellum-4b":
            # Even if Mellum returns exact answers, it exceeds 2.65 GiB headroom so shouldn't win.
            if request.url.path == "/infill":
                return httpx.Response(
                    200, json={"content": expected_by_prefix.get(body["input_prefix"], "")}
                )
            return httpx.Response(200, json={"choices": [{"text": "ordered[lo]"}]})
        if model == "sweep-next-edit-1.5b":
            if request.url.path == "/v1/completions":
                return httpx.Response(503, json={"error": {"message": "backend warming"}})
            return httpx.Response(200, json={"content": "partial"})
        if request.url.path == "/infill":
            answer = expected_by_prefix.get(body["input_prefix"], "")
            return httpx.Response(200, json={"content": answer})
        # /v1/completions: look up matching prefix
        answer = ""
        for pfx, exp in expected_by_prefix.items():
            if pfx in body.get("prompt", ""):
                answer = exp
                break
        return httpx.Response(200, json={"choices": [{"text": answer}]})

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        report = bench_fim.run_benchmark(
            endpoint="http://127.0.0.1:21080",
            models=["Qwen2.5-Coder-1.5B-Q4_K_M", "sweep-next-edit-1.5B", "Mellum-4b"],
            routes=("completions", "infill"),
            runs=1,
            headroom_gib=2.65,
            dry_run=False,
            client=client,
        )

    assert "/v1/completions" in seen_routes
    assert "/infill" in seen_routes
    assert report["corpus_size"] == len(bench_fim.CORPUS)
    assert len(report["results"]) == 6

    sweep_comp = next(
        r
        for r in report["results"]
        if r["request_model"] == "sweep-next-edit-1.5b" and r["route"] == "/v1/completions"
    )
    assert sweep_comp["error_count"] == len(bench_fim.CORPUS)
    assert sweep_comp["ok_count"] == 0

    rec = report["recommended"]
    assert rec is not None
    assert rec["request_model"] == "qwen2.5-coder-fim"
    assert rec["exact_rate"] == 1.0


def test_bench_fim_cli_dry_run_and_outputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bench_fim = _load_bench_fim()
    out_json = tmp_path / "fim.json"
    out_md = tmp_path / "fim.md"
    rc = bench_fim.main(
        [
            "--dry-run",
            "--json",
            "--routes",
            "both",
            "--out-json",
            str(out_json),
            "--out-md",
            str(out_md),
        ]
    )
    assert rc == 0
    captured = json.loads(capsys.readouterr().out)
    assert captured["dry_run"] is True
    assert captured["recommended"]["request_model"] == "qwen2.5-coder-fim"
    assert out_json.is_file()
    assert out_md.is_file()
    assert "Qwen2.5-Coder-1.5B-Q4_K_M" in out_md.read_text(encoding="utf-8")
