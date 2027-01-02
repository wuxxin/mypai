"""Unit tests for Phase 9 M1 updates to `omp-call`, `agy-call`, workflow scripts, and X-Client-Id attribution."""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import yaml

from mypai.cli import agy_call, omp_call
from mypai.gateway.channels.base import InboundAttachment, OutboundResult
from mypai.gateway.chat_memory import embed_text, summarize_transcript_via_router
from mypai.gateway.config import GatewayConfig, NamedSessionConfig
from mypai.gateway.media import MediaPipeline
from mypai.gateway.sessions import NamedSessionManager

REPO_ROOT = Path(__file__).resolve().parents[2]


class _ExecIntercepted(BaseException):
    pass


def _make_fake_bin(tmp_path: Path, name: str) -> Path:
    bin_path = tmp_path / "fake-bin" / name
    bin_path.parent.mkdir(parents=True, exist_ok=True)
    bin_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    bin_path.chmod(0o755)
    return bin_path


def _setup_fake_home_with_lifeos(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    agent_dir = home / ".omp" / "agent"
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "config.yml").write_text("memory:\n  backend: sqlite\n", encoding="utf-8")
    (agent_dir / "lifeos-config.yml").write_text("memory:\n  backend: off\n", encoding="utf-8")
    lifeos_dir = tmp_path / "lifeos-private"
    lifeos_dir.mkdir()
    (lifeos_dir / "marker").write_text("ok", encoding="utf-8")
    return home, lifeos_dir


def test_omp_call_source_parent_call_id_lifeos_client_id_and_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home, lifeos_dir = _setup_fake_home_with_lifeos(tmp_path)
    fake_omp = _make_fake_bin(tmp_path, "omp")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_OMP_PATH", str(fake_omp))
    monkeypatch.setenv("LIFEOS_CONFIG_DIR", str(lifeos_dir))
    monkeypatch.setenv("LIFEOS_CWD", str(lifeos_dir))
    monkeypatch.setenv("MYPAI_ROUTER_CLIENT_ID", "omp")

    posts: list[dict[str, Any]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            posts.append(json.loads(self.rfile.read(length).decode("utf-8")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    captured_env: dict[str, str] = {}

    def _fake_run(
        cmd: list[str],
        *,
        input: str | None = None,
        env: dict[str, str],
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        captured_env.update(env)
        payload = json.dumps(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "provider": "llama.cpp",
                    "model": "qwen3.8-flash-next",
                    "content": [{"type": "text", "text": "omp done"}],
                    "usage": {"input": 40, "cacheRead": 10, "cacheWrite": 0, "output": 5},
                    "stopReason": "stop",
                },
            }
        )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=payload + "\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.delenv("MYPAI_TELEMETRY_DISABLE", raising=False)
    monkeypatch.setenv("PRINCIPAL_GATEWAY_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("MYPAI_GATEWAY_TOKEN", "tok-omp")

    try:
        rc = omp_call.main(
            [
                "--local",
                "--lifeos",
                "--no-lifeos-prompt",
                "--workflow",
                "--source",
                "workflow:weekly-review",
                "--parent-call-id",
                "CL-parent-omp",
                "Review week",
            ]
        )
        assert rc == 0, capsys.readouterr().err
        assert capsys.readouterr().out.strip() == "omp done"
        assert captured_env["MYPAI_ROUTER_CLIENT_ID"] == "lifeos"
        assert captured_env["MYPAI_CALLER_SOURCE"] == "workflow:weekly-review"
        assert captured_env["MYPAI_PARENT_CALL_ID"].startswith("CL-")

        done = [p for p in posts if p.get("status") == "done"]
        assert len(done) == 1
        assert done[0]["runner"] == "omp-call"
        assert done[0]["lane"] == "local"
        assert done[0]["client_id"] == "lifeos"
        assert done[0]["source"] == "workflow:weekly-review"
        assert done[0]["parent_call_id"] == "CL-parent-omp"
        assert done[0]["call_id"] == captured_env["MYPAI_PARENT_CALL_ID"]
        assert done[0]["input_tokens"] == 40
        assert done[0]["cached_input_tokens"] == 10
        assert done[0]["output_tokens"] == 5

        # Gateway-set MYPAI_ROUTER_CLIENT_ID=mypai must be preserved even under --local --lifeos
        monkeypatch.setenv("MYPAI_ROUTER_CLIENT_ID", "mypai")
        exec_env: dict[str, str] = {}

        def _fake_execvpe(file: str, args: list[str], env: dict[str, str]) -> None:
            exec_env.update(env)
            raise _ExecIntercepted

        monkeypatch.setattr(os, "execvpe", _fake_execvpe)
        with pytest.raises(_ExecIntercepted):
            omp_call.main(["--local", "--lifeos", "--no-lifeos-prompt", "--rpc"])
        assert exec_env["MYPAI_ROUTER_CLIENT_ID"] == "mypai"
    finally:
        server.shutdown()
        server.server_close()


def test_agy_call_source_parent_call_id_and_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_agy = _make_fake_bin(tmp_path, "agy")
    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_AGY_PATH", str(fake_agy))

    posts: list[dict[str, Any]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            posts.append(json.loads(self.rfile.read(length).decode("utf-8")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    captured_env: dict[str, str] = {}

    def _fake_run(
        cmd: list[str],
        *,
        env: dict[str, str],
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        captured_env.update(env)
        payload = json.dumps(
            {
                "event": "result",
                "result": {
                    "response": "agy done",
                    "model": "gemini-pro",
                    "usage": {"input_tokens": 55, "cached_input_tokens": 15, "output_tokens": 20},
                },
            }
        )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=payload + "\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.delenv("MYPAI_TELEMETRY_DISABLE", raising=False)
    monkeypatch.setenv("PRINCIPAL_GATEWAY_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("MYPAI_GATEWAY_TOKEN", "tok-agy")

    try:
        rc = agy_call.main(
            [
                "--workflow",
                "--source",
                "workflow:plan-cloud",
                "--parent-call-id",
                "CL-parent-agy",
                "--model",
                "gemini-pro",
                "Plan feature",
            ]
        )
        assert rc == 0, capsys.readouterr().err
        assert capsys.readouterr().out.strip() == "agy done"
        assert captured_env["MYPAI_CALLER_SOURCE"] == "workflow:plan-cloud"
        assert captured_env["MYPAI_PARENT_CALL_ID"].startswith("CL-")

        done = [p for p in posts if p.get("status") == "done"]
        assert len(done) == 1
        assert done[0]["runner"] == "agy-call"
        assert done[0]["lane"] == "cloud"
        assert done[0]["source"] == "workflow:plan-cloud"
        assert done[0]["parent_call_id"] == "CL-parent-agy"
        assert done[0]["call_id"] == captured_env["MYPAI_PARENT_CALL_ID"]
        assert done[0]["model"] == "gemini-pro"
        assert done[0]["input_tokens"] == 55
        assert done[0]["cached_input_tokens"] == 15
        assert done[0]["output_tokens"] == 20
    finally:
        server.shutdown()
        server.server_close()


def test_agy_call_probe_healthy_failure_timeout_and_host_reexec(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Host-side --probe dispatches into headless-agy sandbox
    reexec_calls: list[dict[str, Any]] = []

    def _fake_reexec(**kwargs: Any) -> None:
        reexec_calls.append(kwargs)
        raise _ExecIntercepted

    monkeypatch.setattr(agy_call, "is_inside_sandbox", lambda: False)
    monkeypatch.setattr(agy_call, "reexec_in_sandbox", _fake_reexec)
    with pytest.raises(_ExecIntercepted):
        agy_call.main(["--probe"])
    assert reexec_calls == [
        {
            "sandbox_name": "mypai",
            "profile": "headless-agy",
            "command": "agy-call",
            "argv": ["--probe"],
        }
    ]

    # 2. Inside sandbox: healthy `agy models` returns exit 0 with concise JSON
    fake_agy = _make_fake_bin(tmp_path, "agy")
    monkeypatch.setattr(agy_call, "is_inside_sandbox", lambda: True)
    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_AGY_PATH", str(fake_agy))

    seen_calls: list[tuple[list[str], float | None, dict[str, str]]] = []

    def _healthy_run(
        cmd: list[str],
        *,
        env: dict[str, str],
        capture_output: bool = False,
        text: bool = False,
        timeout: float | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        seen_calls.append((list(cmd), timeout, dict(env)))
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=(
                "Fetching available models...\n"
                "gemini-4-neon-high\tGemini Neon (High)\n"
                "gemini-helium-high\tGemini Helium (High)\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", _healthy_run)
    rc_ok = agy_call.main(["--probe", "--probe-timeout", "12"])
    assert rc_ok == 0
    ok_payload = json.loads(capsys.readouterr().out)
    assert ok_payload["ok"] is True
    assert ok_payload["models_count"] == 2
    assert ok_payload["sandbox"] == "mypai"
    assert seen_calls[-1][0] == [str(fake_agy), "models"]
    assert seen_calls[-1][1] == 12.0
    assert seen_calls[-1][2]["AGY_EPHEMERAL"] == "1"

    # 3. Auth/backend error -> non-zero exit with clear JSON detail
    def _fail_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=cmd, returncode=3, stdout="", stderr="DEADLINE_EXCEEDED: auth proxy down"
        )

    monkeypatch.setattr(subprocess, "run", _fail_run)
    rc_fail = agy_call.main(["--probe"])
    assert rc_fail == 3
    captured_fail = capsys.readouterr()
    fail_payload = json.loads(captured_fail.out)
    assert fail_payload["ok"] is False
    assert "DEADLINE_EXCEEDED" in fail_payload["error"]

    # 4. Timeout -> exit 124 with timeout detail
    def _timeout_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=10.0)

    monkeypatch.setattr(subprocess, "run", _timeout_run)
    rc_to = agy_call.main(["--probe", "--probe-timeout=10"])
    assert rc_to == 124
    to_payload = json.loads(capsys.readouterr().out)
    assert to_payload["ok"] is False
    assert "timed out" in to_payload["error"]


def test_principal_from_dagu_provenance_replaces_retired_workflow_wrappers(
    tmp_path: Path,
) -> None:
    assert not (REPO_ROOT / "bin" / "workflow-inform").exists()
    assert not (REPO_ROOT / "bin" / "workflow-approval").exists()

    received: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            received.append((self.path, dict(self.headers.items()), body))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"id":"OK-1","status":"pending"}')

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        base_env = os.environ.copy()
        base_env["DAG_NAME"] = "weekly-review"
        base_env["DAG_RUN_ID"] = "run-99"
        base_env["MYPAI_GATEWAY_TOKEN"] = "tok-dagu"
        base_env["XDG_DATA_HOME"] = str(tmp_path / "xdg-empty")
        base_env["PYTHONPATH"] = str(REPO_ROOT / "src")
        base_env.pop("MYPAI_SESSION_ID", None)
        base_env.pop("MYPAI_SESSION_TITLE", None)

        r_inf = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "bin" / "mypai"),
                "inform",
                "--from-dagu",
                "--gateway-url",
                f"http://127.0.0.1:{port}",
                "--step",
                "notify",
                "--title",
                "Done",
                "--body",
                "All good",
            ],
            env=base_env,
            capture_output=True,
            text=True,
        )
        assert r_inf.returncode == 0, r_inf.stderr
        inf_path, _, inf_body = received[-1]
        assert inf_path == "/v1/informs"
        assert inf_body["caller_type"] == "workflow"
        assert inf_body["source"] == "workflow:weekly-review"
        assert inf_body["idempotency_key"] == "workflow:weekly-review:run-99:notify"
        assert inf_body["session_id"] == "workflow:weekly-review:run-99"
        assert inf_body["fields"] == [["Run", "run-99"]]

        r_ap = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "bin" / "mypai"),
                "approval",
                "--from-dagu",
                "--gateway-url",
                f"http://127.0.0.1:{port}",
                "--step",
                "gate1",
                "--title",
                "Ship",
                "--summary",
                "Approve ship",
            ],
            env=base_env,
            capture_output=True,
            text=True,
        )
        assert r_ap.returncode == 0, r_ap.stderr
        ap_path, _, ap_body = received[-1]
        assert ap_path == "/v1/approvals"
        assert ap_body["caller_type"] == "workflow"
        assert ap_body["mode"] == "async"
        assert ap_body["ttl_seconds"] == 3600
        assert ap_body["source"] == "workflow:weekly-review"
        assert ap_body["idempotency_key"] == "workflow:weekly-review:run-99:gate1"
        assert ap_body["callback_url"] == "dagu://weekly-review/run-99/gate1"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_gateway_x_client_id_and_child_env_attribution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str | None]] = []

    def router_handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers.get("x-client-id")))
        if request.url.path.endswith(("/audio/dictations", "/audio/transcriptions")):
            return httpx.Response(200, json={"text": "voice note", "duration": 1.0})
        if request.url.path.endswith("/audio/speech"):
            return httpx.Response(200, content=b"ID3FAKE")
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2]}]})
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200, json={"choices": [{"message": {"content": '{"summary":"s","topics":[]}'}}]}
            )
        return httpx.Response(404)

    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    (prompts_dir / "session-summary.md").write_text("Summarize.", encoding="utf-8")
    monkeypatch.setenv("MYPAI_PROMPTS_DIR", str(prompts_dir))

    cfg = GatewayConfig(inbox_dir=tmp_path / "inbox", router_base_url="http://mock:21080/v1")
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(router_handler))

    class _FakeChan:
        name = "signal"

        async def download_attachment(self, attachment: InboundAttachment) -> bytes:
            return b"RIFF....WAVE"

        async def send_message(self, text: str, **kwargs: Any) -> OutboundResult:
            return OutboundResult(sent_ts=1, channel="signal")

    pipeline = MediaPipeline(cfg, None, http_client=http_client)
    res_stt = await pipeline.transcribe_voice_note(
        cast(Any, _FakeChan()),
        InboundAttachment(attachment_id="1", content_type="audio/wav", filename="a.wav"),
        envelope_ts=123,
    )
    assert res_stt.ok is True
    tts_path = await pipeline.synthesize_tts("Hello principal")
    assert tts_path.is_file()
    tts_path.unlink(missing_ok=True)

    vec = await embed_text(cfg, http_client, "hello")
    assert vec == [0.1, 0.2]
    summary = await summarize_transcript_via_router(cfg, http_client, "principal: hi")
    assert summary is not None

    assert len(seen) == 4
    assert all(cid == "mypai" for _, cid in seen), seen
    await http_client.aclose()

    # NamedSessionManager exports MYPAI_ROUTER_CLIENT_ID=mypai to child RPC sessions
    rpc_echo = tmp_path / "rpc_env.py"
    rpc_echo.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "print(json.dumps({'type': 'ready'}), flush=True)\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    if req.get('type') == 'prompt':\n"
        "        cid = os.environ.get('MYPAI_ROUTER_CLIENT_ID', '')\n"
        "        print(json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': cid}]}}), flush=True)\n"
        "        print(json.dumps({'type': 'prompt_result', 'id': req.get('id'), 'status': 'completed'}), flush=True)\n",
        encoding="utf-8",
    )
    rpc_echo.chmod(0o755)
    spec = NamedSessionConfig(
        name="test-agent",
        kind="agent",
        enabled=True,
        start="on_demand",
        unload_on_idle=None,
        cwd=tmp_path,
    )
    mgr = NamedSessionManager(
        cfg,
        None,
        cast(Any, _FakeChan()),
        [spec],
        cmd_overrides={"test-agent": [sys.executable, "-u", str(rpc_echo)]},
    )
    try:
        reply = await asyncio.wait_for(
            mgr.send_session("test-agent", message="whoami"), timeout=5.0
        )
        assert reply["text"] == "mypai"
    finally:
        await mgr.stop()


def test_models_yml_and_voice_ts_x_client_id_contracts() -> None:
    models_cfg = yaml.safe_load(
        (REPO_ROOT / "omp" / "agent" / "models.yml").read_text(encoding="utf-8")
    )
    headers = models_cfg["providers"]["llama.cpp"]["headers"]
    assert headers["x-client-id"] == "MYPAI_ROUTER_CLIENT_ID"

    voice_dir = REPO_ROOT / "src" / "omp-lifeos-overlay" / "LIFEOS" / "PULSE" / "VoiceServer"
    voice_ts = (voice_dir / "voice.ts").read_text(encoding="utf-8")
    local_speech_ts = (voice_dir / "local-speech.ts").read_text(encoding="utf-8")
    assert "generateLocalSpeech" in voice_ts
    assert '"X-Client-Id": "pulse"' in local_speech_ts


def test_omp_call_cloud_injects_default_model_and_respects_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home, _ = _setup_fake_home_with_lifeos(tmp_path)
    fake_omp = _make_fake_bin(tmp_path, "omp")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_OMP_PATH", str(fake_omp))
    monkeypatch.delenv("MYPAI_GATEWAY_TOKEN", raising=False)
    monkeypatch.delenv("MYPAI_OMP_CLOUD_MODEL", raising=False)

    seen_cmds: list[list[str]] = []

    def _fake_run(
        cmd: list[str],
        *,
        input: str | None = None,
        env: dict[str, str],
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(list(cmd))
        payload = json.dumps(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "provider": "deepseek",
                    "model": "deepseek-flash",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input": 5, "cacheRead": 0, "cacheWrite": 0, "output": 2},
                    "stopReason": "stop",
                },
            }
        )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=payload + "\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    # 1. --cloud without --model injects DEFAULT_OMP_CLOUD_MODEL (deepseek/deepseek-flash)
    rc1 = omp_call.main(["--cloud", "--workflow", "Hello cloud"])
    assert rc1 == 0, capsys.readouterr().err
    capsys.readouterr()
    assert "--model" in seen_cmds[-1]
    assert seen_cmds[-1][seen_cmds[-1].index("--model") + 1] == "deepseek/deepseek-flash"

    # 2. MYPAI_OMP_CLOUD_MODEL env override takes effect when caller omits --model
    monkeypatch.setenv("MYPAI_OMP_CLOUD_MODEL", "deepseek/deepseek-v4-pro")
    rc2 = omp_call.main(["--cloud", "--workflow", "Hello override"])
    assert rc2 == 0, capsys.readouterr().err
    capsys.readouterr()
    assert seen_cmds[-1][seen_cmds[-1].index("--model") + 1] == "deepseek/deepseek-v4-pro"

    # 3. Explicit --model or -m is preserved without injecting a duplicate --model
    rc3 = omp_call.main(["--cloud", "--workflow", "--model", "deepseek/deepseek-v4-flash", "Hi"])
    assert rc3 == 0, capsys.readouterr().err
    capsys.readouterr()
    assert seen_cmds[-1].count("--model") == 1
    assert seen_cmds[-1][seen_cmds[-1].index("--model") + 1] == "deepseek/deepseek-v4-flash"

    # 4. --local never injects the cloud default model
    rc4 = omp_call.main(["--local", "--workflow", "Hello local"])
    assert rc4 == 0, capsys.readouterr().err
    capsys.readouterr()
    assert "--model" not in seen_cmds[-1]

    # 5. Interactive/RPC exec path also injects cloud default model
    exec_args: list[str] = []

    def _fake_execvpe(file: str, args: list[str], env: dict[str, str]) -> None:
        exec_args.extend(args)
        raise _ExecIntercepted

    monkeypatch.delenv("MYPAI_OMP_CLOUD_MODEL", raising=False)
    monkeypatch.setattr(os, "execvpe", _fake_execvpe)
    with pytest.raises(_ExecIntercepted):
        omp_call.main(["--cloud", "--rpc"])
    assert "--model" in exec_args
    assert exec_args[exec_args.index("--model") + 1] == "deepseek/deepseek-flash"


def test_omp_call_and_agy_call_help_and_call_tree_parity(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Both wrappers expose the aligned parity flags and unified telemetry call-ID helpers."""
    assert omp_call.main(["--help"]) == 0
    omp_help = capsys.readouterr().out
    assert agy_call.main(["--help"]) == 0
    agy_help = capsys.readouterr().out

    for flag in (
        "--ephemeral",
        "--workflow",
        "--probe",
        "--model",
        "--json-schema",
        "--quiet",
        "--max-tokens",
        "--parent-call-id",
    ):
        assert flag in omp_help, f"omp-call --help missing {flag}"
        assert flag in agy_help, f"agy-call --help missing {flag}"

    # Verify unified TurnTelemetry chains parent -> child call IDs cleanly
    from mypai.cli.telemetry import TurnTelemetry

    parent = TurnTelemetry(runner="omp-call", lane="local", source="bench:parent")
    child_env = parent.child_env({}, export_call_id=True)
    assert child_env["MYPAI_CALL_ID"] == parent.call_id
    assert child_env["MYPAI_PARENT_CALL_ID"] == parent.call_id

    child = TurnTelemetry(
        runner="agy-call",
        lane="cloud",
        source="bench:child",
        harness_call="agy-call --workflow",
        resolved_model="gemini-4-neon-high",
        environ=child_env,
    )
    assert child.call_id.startswith("CL-")
    assert child.call_id != parent.call_id
    assert child.parent_call_id == parent.call_id
    payload = child.finish(
        status="done", input_tokens=100, cached_input_tokens=40, output_tokens=20
    )
    assert payload["parent_call_id"] == parent.call_id
    assert payload["harness_call"] == "agy-call --workflow"
    assert payload["resolved_model"] == "gemini-4-neon-high"
