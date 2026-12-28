"""Unit tests for `mypai.cli.llm_call`, `bin/llm-call`, and `mypai.cli.telemetry`."""

from __future__ import annotations

import base64
import http.server
import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

from mypai.cli import llm_call
from mypai.cli.telemetry import (
    PARENT_CALL_ID_ENV,
    TurnTelemetry,
    build_telemetry_child_env,
)
from mypai.gateway.ids import is_valid_entity_id

REPO_ROOT = Path(__file__).resolve().parents[2]
LLM_CALL_BIN = REPO_ROOT / "bin" / "llm-call"

PNG_1X1_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
    "z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg=="
)


def _mock_sync_client(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_llm_call_bin_help() -> None:
    res = subprocess.run(
        [sys.executable, str(LLM_CALL_BIN), "--help"], capture_output=True, text=True
    )
    assert res.returncode == 0
    assert "llm-call --local|--cloud" in res.stdout
    assert "--json-schema" in res.stdout
    assert "--parent-call-id" in res.stdout


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--local", "--cloud", "hi"],
        ["--local", "--role", "invalid", "hi"],
        ["--cloud", "--runner", "unknown", "hi"],
        ["--local", "--temperature", "abc", "hi"],
        ["--local", "--max-tokens", "0", "hi"],
        ["--local", "--timeout", "-1", "hi"],
    ],
)
def test_llm_call_invalid_args_exit_2(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    rc = llm_call.main(argv)
    assert rc == 2
    assert "ERROR:" in capsys.readouterr().err


def test_llm_call_local_headers_schema_images_and_json_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("LOCAL_ROUTER_BASE_URL", "http://mock-router:21080/v1")
    monkeypatch.delenv("MYPAI_GATEWAY_TOKEN", raising=False)

    img_file = tmp_path / "pixel.png"
    img_file.write_bytes(PNG_1X1_BYTES)
    sys_file = tmp_path / "sys.txt"
    sys_file.write_text("You are a classifier.", encoding="utf-8")
    schema_file = tmp_path / "schema.json"
    schema_obj = {
        "title": "Classification",
        "type": "object",
        "properties": {
            "label": {"type": "string", "enum": ["urgent", "normal"]},
            "score": {"type": "integer"},
        },
        "required": ["label", "score"],
        "additionalProperties": False,
    }
    schema_file.write_text(json.dumps(schema_obj), encoding="utf-8")

    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["client_id"] = request.headers.get("x-client-id")
        seen["call_id"] = request.headers.get("x-mypai-call-id")
        seen["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "model": "qwen3.8-flash-next",
                "choices": [
                    {"message": {"role": "assistant", "content": '{"label":"urgent","score":9}'}}
                ],
                "usage": {
                    "prompt_tokens": 120,
                    "prompt_tokens_details": {"cached_tokens": 40},
                    "completion_tokens": 14,
                },
            },
        )

    rc = llm_call.main(
        [
            "--local",
            "--model",
            "llama.cpp/qwen3.8-flash-next",
            "--system-file",
            str(sys_file),
            "--json-schema",
            str(schema_file),
            "--image",
            str(img_file),
            "--temperature",
            "0.1",
            "--max-tokens",
            "128",
            "--client-id",
            "dagu",
            "--source",
            "workflow:intake-local",
            "--json",
            "Classify this image",
        ],
        http_client=_mock_sync_client(handler),
    )
    assert rc == 0, capsys.readouterr().err
    out = json.loads(capsys.readouterr().out)

    assert seen["url"] == "http://mock-router:21080/v1/chat/completions"
    assert seen["client_id"] == "dagu"
    assert seen["call_id"] is not None and is_valid_entity_id(seen["call_id"], prefix="CL")
    assert seen["body"]["model"] == "qwen3.8-flash-next"
    assert seen["body"]["temperature"] == 0.1
    assert seen["body"]["max_tokens"] == 128
    assert seen["body"]["response_format"]["type"] == "json_schema"
    assert seen["body"]["response_format"]["json_schema"]["schema"] == schema_obj
    assert seen["body"]["messages"][0] == {"role": "system", "content": "You are a classifier."}
    user_blocks = seen["body"]["messages"][1]["content"]
    assert user_blocks[0] == {"type": "text", "text": "Classify this image"}
    assert user_blocks[1]["type"] == "image_url"
    assert user_blocks[1]["image_url"]["url"].startswith("data:image/png;base64,")

    assert out["call_id"] == seen["call_id"]
    assert out["model"] == "qwen3.8-flash-next"
    assert out["parsed"] == {"label": "urgent", "score": 9}
    assert out["usage"] == {
        "input_tokens": 120,
        "cached_input_tokens": 40,
        "output_tokens": 14,
    }
    assert isinstance(out["duration_ms"], int) and out["duration_ms"] >= 0


def test_llm_call_local_rejects_cloud_model_and_invalid_schema_response(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("MYPAI_GATEWAY_TOKEN", raising=False)
    rc_cloud = llm_call.main(["--local", "--model", "openai/gpt-5.4", "hi"])
    assert rc_cloud == 1
    assert "forbidden with --local" in capsys.readouterr().err

    def bad_json_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "qwen3.8-flash-next",
                "choices": [{"message": {"content": '{"label":"invalid_enum"}'}}],
            },
        )

    schema = json.dumps(
        {
            "type": "object",
            "properties": {"label": {"type": "string", "enum": ["ok"]}},
            "required": ["label", "score"],
        }
    )
    rc_bad = llm_call.main(
        ["--local", "--json-schema", schema, "test"],
        http_client=_mock_sync_client(bad_json_handler),
    )
    assert rc_bad == 1
    assert "Schema validation failed" in capsys.readouterr().err


def test_llm_call_local_prompt_file_stdin_and_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("MYPAI_GATEWAY_TOKEN", raising=False)
    pf = tmp_path / "prompt.txt"
    pf.write_text("From prompt file", encoding="utf-8")

    def empty_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["messages"][0]["content"] in ("From prompt file", "From stdin")
        return httpx.Response(
            200,
            json={"model": "qwen3.8-flash-next", "choices": [{"message": {"content": ""}}]},
        )

    rc = llm_call.main(
        ["--local", "--prompt-file", str(pf), "--fallback", "FALLBACK_TEXT"],
        http_client=_mock_sync_client(empty_handler),
    )
    assert rc == 0
    assert capsys.readouterr().out.strip() == "FALLBACK_TEXT"

    rc2 = llm_call.main(
        ["--local", "--fallback", "STDIN_FB", "-"],
        http_client=_mock_sync_client(empty_handler),
        stdin_text="From stdin",
    )
    assert rc2 == 0
    assert capsys.readouterr().out.strip() == "STDIN_FB"


def test_llm_call_cloud_delegates_to_agy_and_omp_with_parent_call_id(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("MYPAI_GATEWAY_TOKEN", raising=False)
    calls: list[dict[str, Any]] = []

    def fake_run(
        cmd: list[str],
        *,
        input: str | None = None,
        env: dict[str, str],
        capture_output: bool = False,
        text: bool = False,
        timeout: float | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        calls.append({"cmd": list(cmd), "input": input, "env": dict(env)})
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout='{"ok":true}\n', stderr=""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(llm_call, "_resolve_delegate_cmd", lambda name, mod: [f"/fake/{name}"])

    schema = '{"type":"object","properties":{"ok":{"type":"boolean"}},"required":["ok"]}'
    rc_agy = llm_call.main(
        [
            "--cloud",
            "--model",
            "gemini-pro",
            "--system",
            "Be brief",
            "--json-schema",
            schema,
            "--source",
            "workflow:plan-cloud",
            "--json",
            "Plan task",
        ]
    )
    assert rc_agy == 0, capsys.readouterr().err
    env_agy = json.loads(capsys.readouterr().out)
    assert env_agy["parsed"] == {"ok": True}
    agy_cmd = calls[-1]["cmd"]
    assert agy_cmd[0] == "/fake/agy-call"
    assert "--workflow" in agy_cmd
    assert "--json-schema" in agy_cmd
    assert "--parent-call-id" in agy_cmd
    p_idx = agy_cmd.index("--parent-call-id")
    assert agy_cmd[p_idx + 1] == env_agy["call_id"]
    assert calls[-1]["env"][PARENT_CALL_ID_ENV] == env_agy["call_id"]
    assert "Be brief" in calls[-1]["input"]

    rc_omp = llm_call.main(
        [
            "--cloud",
            "--runner",
            "omp",
            "--system",
            "Sys hint",
            "--json-schema",
            schema,
            "Build task",
        ]
    )
    assert rc_omp == 0
    omp_cmd = calls[-1]["cmd"]
    assert omp_cmd[0] == "/fake/omp-call"
    assert "--cloud" in omp_cmd and "--workflow" in omp_cmd
    assert "--output-schema" in omp_cmd
    assert "--append-prompt-text" in omp_cmd
    assert "--parent-call-id" in omp_cmd


def test_turn_telemetry_http_roundtrip_and_fail_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MYPAI_TELEMETRY_DISABLE", raising=False)
    received: list[tuple[str, str | None, dict[str, Any]]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            received.append((self.path, self.headers.get("Authorization"), json.loads(raw)))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        tel = TurnTelemetry(
            runner="llm-call",
            lane="local",
            source="workflow:test",
            parent_call_id="CL-parent-123",
            caller_type="workflow",
            client_id="dagu",
            model="qwen3.8-flash-next",
            gateway_url=f"http://127.0.0.1:{port}",
            gateway_token="tok-123",
        )
        assert is_valid_entity_id(tel.call_id, prefix="CL")
        child = build_telemetry_child_env(tel.call_id, {"PATH": "/usr/bin"})
        assert child[PARENT_CALL_ID_ENV] == tel.call_id

        tel.start()
        tel.finish(
            status="done",
            input_tokens=10,
            cached_input_tokens=4,
            output_tokens=6,
            duration_ms=42,
            metadata={"extra": True},
        )
        tel.flush(timeout=1.0)

        assert len(received) == 2
        expected_keys = {
            "call_id",
            "parent_call_id",
            "source",
            "caller_type",
            "client_id",
            "lane",
            "runner",
            "model",
            "session_id",
            "status",
            "input_tokens",
            "cached_input_tokens",
            "output_tokens",
            "duration_ms",
            "error_summary",
            "metadata",
            "started_at",
            "finished_at",
        }
        statuses = {payload["status"] for _, _, payload in received}
        assert statuses == {"running", "done"}
        for path, auth, payload in received:
            assert path == "/v1/telemetry/turns"
            assert auth == "Bearer tok-123"
            assert set(payload.keys()) == expected_keys
            assert payload["call_id"] == tel.call_id
            assert payload["parent_call_id"] == "CL-parent-123"
    finally:
        server.shutdown()
        server.server_close()

    # No token -> silently skips without error
    no_tok_calls: list[Any] = []
    silent_tel = TurnTelemetry(
        runner="llm-call",
        lane="local",
        gateway_token="",
        post_fn=lambda *a: no_tok_calls.append(a),
    )
    silent_tel.start()
    silent_tel.finish(status="done")
    assert no_tok_calls == []

    # Failing post_fn -> swallowed (fail-open)
    def _boom(*_args: Any) -> None:
        raise RuntimeError("gateway unreachable")

    fail_open = TurnTelemetry(
        runner="llm-call",
        lane="local",
        gateway_token="tok",
        post_fn=_boom,
    )
    fail_open.start()
    fail_open.finish(status="error", error_summary="boom")
    fail_open.flush(timeout=0.5)


def test_llm_call_logical_model_alias_defaults_and_code_fence_parsing() -> None:
    assert llm_call.resolve_local_model(None, "chat", environ={}) == "chat"
    assert llm_call.resolve_local_model(None, "tiny", environ={}) == "tiny"
    assert llm_call.resolve_local_model(None, "fast", environ={}) == "tiny"
    assert llm_call.resolve_local_model("llama.cpp/chat", "chat", environ={}) == "chat"
    assert (
        llm_call.resolve_local_model(None, "tiny", environ={"MYPAI_LLM_MODEL_TINY": "tiny"})
        == "tiny"
    )
    # Fence stripping comes from shared mypai.http_clients.strip_code_fence
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    assert llm_call.parse_and_validate_json_response('```json\n{"ok": true}\n```', schema) == {
        "ok": True
    }


def test_llm_call_prevents_gui_caller_type_leak_and_forwards_parent_call_id_and_hook_source(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("LOCAL_ROUTER_BASE_URL", "http://mock-router:21080/v1")
    monkeypatch.setenv("MYPAI_CALLER_TYPE", "interactive-gui")
    monkeypatch.setenv("LIFEOS_HOOK_NAME", "MicroIntegrity.hook.ts")
    monkeypatch.setenv("LIFEOS_HOOK_MODEL", "tiny")
    monkeypatch.setenv("MYPAI_PARENT_CALL_ID", "CL-parent-llm-7")
    monkeypatch.delenv("MYPAI_TELEMETRY_DISABLE", raising=False)

    posted: list[dict[str, Any]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            posted.append(json.loads(self.rfile.read(length).decode("utf-8")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: Any) -> None:
            return

    gw = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=gw.serve_forever, daemon=True).start()
    monkeypatch.setenv("PRINCIPAL_GATEWAY_URL", f"http://127.0.0.1:{gw.server_address[1]}")
    monkeypatch.setenv("MYPAI_GATEWAY_TOKEN", "tok-llm-hook")

    seen_headers: dict[str, str | None] = {}
    seen_model: list[str] = []

    def router_handler(request: httpx.Request) -> httpx.Response:
        seen_headers["call_id"] = request.headers.get("x-mypai-call-id")
        seen_headers["parent_call_id"] = request.headers.get("x-mypai-parent-call-id")
        body = json.loads(request.content.decode("utf-8"))
        seen_model.append(str(body.get("model")))
        return httpx.Response(
            200,
            json={
                "model": "tiny",
                "choices": [{"message": {"role": "assistant", "content": "clean"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            },
        )

    try:
        rc = llm_call.main(
            ["--local", "check integrity"], http_client=_mock_sync_client(router_handler)
        )
        assert rc == 0, capsys.readouterr().err
        assert capsys.readouterr().out.strip() == "clean"
        assert seen_model == ["tiny"]
        assert seen_headers["call_id"] and seen_headers["call_id"].startswith("CL-")
        assert seen_headers["parent_call_id"] == "CL-parent-llm-7"

        done = [p for p in posted if p.get("status") == "done"]
        assert len(done) == 1
        assert done[0]["caller_type"] == "hook"
        assert done[0]["source"] == "hook:MicroIntegrity"
        assert done[0]["parent_call_id"] == "CL-parent-llm-7"
    finally:
        gw.shutdown()
        gw.server_close()


def test_llm_call_local_enforces_explicit_default_max_tokens_by_role(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Bug #4 regression: llm-call --local ALWAYS sets explicit max_tokens even when flag omitted."""
    monkeypatch.setenv("LOCAL_ROUTER_BASE_URL", "http://mock-router:21080/v1")
    monkeypatch.delenv("MYPAI_GATEWAY_TOKEN", raising=False)

    seen_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        seen_bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "model": "chat",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            },
        )

    client = _mock_sync_client(handler)
    assert llm_call.main(["--local", "default chat prompt"], http_client=client) == 0
    assert llm_call.main(["--local", "--role", "tiny", "tiny prompt"], http_client=client) == 0
    assert (
        llm_call.main(["--local", "--max-tokens", "512", "explicit cap"], http_client=client) == 0
    )
    capsys.readouterr()

    assert seen_bodies[0]["max_tokens"] == llm_call.DEFAULT_LOCAL_MAX_TOKENS_BY_ROLE["chat"]
    assert seen_bodies[1]["max_tokens"] == llm_call.DEFAULT_LOCAL_MAX_TOKENS_BY_ROLE["tiny"]
    assert seen_bodies[2]["max_tokens"] == 512
