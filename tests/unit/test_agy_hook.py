"""Unit tests for unified fail-silent Antigravity lifecycle hook (`bin/agy-hook` & `agy_hook.py`)."""

from __future__ import annotations

import http.server
import io
import json
import os
import subprocess
import sys
import threading
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from mypai.cli import agy_hook
from mypai.gateway.schemas import InformCreateRequest
from mypai.gateway.telemetry import TurnTelemetryUpsertRequest
from mypai.ids import is_valid_entity_id

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SAMPLE_UUID = "ba576d94-58e8-4dcf-83dd-808dcc700ddb"


def _write_transcript(path: Path, lines: list[Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = [line if isinstance(line, str) else json.dumps(line) for line in lines]
    path.write_text("\n".join(rendered) + "\n", encoding="utf-8")
    return path


def _default_transcript_path(app_data_dir: Path, cid: str = SAMPLE_UUID) -> Path:
    return app_data_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"


def _base_env(app_data_dir: Path, cid: str = SAMPLE_UUID) -> dict[str, str]:
    return {
        "MYPAI_GATEWAY_TOKEN": "test-gw-token",
        "ANTIGRAVITY_CONVERSATION_ID": cid,
        "ANTIGRAVITY_APP_DATA_DIR": str(app_data_dir),
        "XDG_RUNTIME_DIR": str(app_data_dir / "runtime"),
    }


def test_hooks_json_and_legacy_deletions() -> None:
    assert not (REPO_ROOT / "bin" / "agy-telemetry-hook").exists()
    assert not (REPO_ROOT / "src" / "mypai" / "cli" / "agy_telemetry.py").exists()
    assert not (REPO_ROOT / "tests" / "test_agy_telemetry.py").exists()

    hooks_path = REPO_ROOT / "gemini" / "config" / "hooks.json"
    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    assert data == {
        "mypai-hook": {
            "SessionStart": [
                {
                    "type": "command",
                    "command": "agy-hook --event SessionStart",
                    "timeout": 5,
                }
            ],
            "PreInvocation": [
                {
                    "type": "command",
                    "command": "agy-hook --event PreInvocation",
                    "timeout": 5,
                }
            ],
            "Stop": [
                {
                    "type": "command",
                    "command": "agy-hook --event Stop",
                    "timeout": 5,
                }
            ],
        }
    }


def test_agy_hook_stdlib_only() -> None:
    source = (REPO_ROOT / "src" / "mypai" / "cli" / "agy_hook.py").read_text(encoding="utf-8")
    for forbidden in ("import httpx", "from httpx", "import pydantic", "from pydantic"):
        assert forbidden not in source


def test_skip_when_ephemeral_or_disabled_or_missing_token(tmp_path: Path) -> None:
    _write_transcript(
        _default_transcript_path(tmp_path),
        [
            {
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon-high",
                "input_tokens": 100,
                "cache_read_tokens": 50,
                "output_tokens": 25,
                "created_at": "2026-12-24T10:00:00Z",
            }
        ],
    )
    posted: list[tuple[str, dict[str, Any], str, float]] = []

    def _capture(url: str, payload: Any, token: str, timeout: float) -> bool:
        posted.append((url, dict(payload), token, timeout))
        return True

    for event in ("SessionStart", "PreInvocation", "Stop"):
        assert (
            agy_hook.run_hook(
                environ={**_base_env(tmp_path), "AGY_EPHEMERAL": "1"},
                stdin=io.StringIO("{}"),
                argv=["--event", event],
                post_fn=_capture,
            )
            == 0
        )
        assert (
            agy_hook.run_hook(
                environ={**_base_env(tmp_path), "MYPAI_AGY_HOOK": "0"},
                stdin=io.StringIO("{}"),
                argv=["--event", event],
                post_fn=_capture,
            )
            == 0
        )
        assert (
            agy_hook.run_hook(
                environ={**_base_env(tmp_path), "MYPAI_AGY_TELEMETRY": "0"},
                stdin=io.StringIO("{}"),
                argv=["--event", event],
                post_fn=_capture,
            )
            == 0
        )

    env_no_token = _base_env(tmp_path)
    env_no_token.pop("MYPAI_GATEWAY_TOKEN")
    assert (
        agy_hook.run_hook(
            environ=env_no_token,
            stdin=io.StringIO("{}"),
            argv=["--event", "SessionStart"],
            post_fn=_capture,
        )
        == 0
    )
    assert posted == []


@pytest.mark.parametrize(
    "bad_cid",
    [
        "",
        "not-a-uuid",
        "../etc/passwd",
        "ba576d94-58e8-4dcf-83dd-808dcc700dd",
        "ba576d94-58e8-4dcf-83dd-808dcc700ddbx",
        "CL-ba576d94-58e8-4dcf-83dd-808dcc700ddb",
    ],
)
def test_skip_invalid_uuid(tmp_path: Path, bad_cid: str) -> None:
    posted: list[Any] = []
    rc = agy_hook.run_hook(
        environ=_base_env(tmp_path, cid=bad_cid),
        stdin=io.StringIO(""),
        argv=["--event", "SessionStart"],
        post_fn=lambda *args: posted.append(args) or True,
    )
    assert rc == 0
    assert posted == []


def test_session_start_and_pre_invocation_upsert_running_with_zero_prompt_leakage(
    tmp_path: Path,
) -> None:
    secret_input = "TOP_SECRET_LAST_USER_INPUT_NEVER_SEND"
    posted: list[tuple[str, dict[str, Any]]] = []

    def _capture(url: str, payload: Any, _token: str, _timeout: float) -> bool:
        posted.append((url, dict(payload)))
        return True

    # 1. SessionStart
    start_stdin = json.dumps(
        {
            "conversationId": SAMPLE_UUID.upper(),
            "hookEventName": "SessionStart",
            "modelName": "gemini-4-neon-high",
            "lastUserInput": secret_input,
            "workspacePaths": [str(tmp_path / "secret-workspace")],
        }
    )
    rc_start = agy_hook.run_hook(
        environ={
            "MYPAI_GATEWAY_TOKEN": "tok-1",
            "ANTIGRAVITY_CONVERSATION_TITLE": "Phase 19 Track T5",
            "XDG_RUNTIME_DIR": str(tmp_path / "run"),
        },
        stdin=io.StringIO(start_stdin),
        post_fn=_capture,
        now_epoch=1798100000.0,
    )
    assert rc_start == 0
    assert len(posted) == 1
    url, payload = posted[0]
    assert url == "http://127.0.0.1:22085/v1/telemetry/turns"
    validated = TurnTelemetryUpsertRequest.model_validate(payload)
    assert validated.call_id == f"CL-{SAMPLE_UUID}"
    assert is_valid_entity_id(validated.call_id, prefix="CL")
    assert validated.status == "running"
    assert validated.harness_call == "agy:interactive"
    assert validated.resolved_model == "gemini-4-neon-high"
    assert validated.title == "Phase 19 Track T5"
    assert validated.metadata == {"hook": "SessionStart"}
    assert secret_input not in json.dumps(payload)
    assert "secret-workspace" not in json.dumps(payload)

    # 2. PreInvocation invocationNum=0 refreshes root CL-<cid> AND emits child span CL-<cid>-t1
    pre0_stdin = json.dumps(
        {
            "conversationId": SAMPLE_UUID,
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "modelName": "gemini-4-neon-high",
            "lastUserInput": secret_input,
        }
    )
    rc_pre0 = agy_hook.run_hook(
        environ={
            "MYPAI_GATEWAY_TOKEN": "tok-1",
            "XDG_RUNTIME_DIR": str(tmp_path / "run"),
        },
        stdin=io.StringIO(pre0_stdin),
        post_fn=_capture,
        now_epoch=1798100010.0,
    )
    assert rc_pre0 == 0
    assert len(posted) == 3
    v_pre0_root = TurnTelemetryUpsertRequest.model_validate(posted[1][1])
    assert v_pre0_root.call_id == f"CL-{SAMPLE_UUID}"
    assert v_pre0_root.parent_call_id is None
    assert v_pre0_root.root_session_class == "interactive-terminal"
    assert v_pre0_root.status == "running"
    assert v_pre0_root.harness_call == "agy:interactive"
    assert v_pre0_root.metadata == {"hook": "PreInvocation", "invocation_num": 0}
    assert secret_input not in json.dumps(posted[1][1])

    v_pre0_child = TurnTelemetryUpsertRequest.model_validate(posted[2][1])
    assert v_pre0_child.call_id == f"CL-{SAMPLE_UUID}-t1"
    assert v_pre0_child.parent_call_id == f"CL-{SAMPLE_UUID}"
    assert v_pre0_child.root_session_class == "interactive-terminal"
    assert v_pre0_child.status == "running"
    assert v_pre0_child.metadata == {"hook": "PreInvocation", "invocation_num": 0, "turn_index": 1}
    assert secret_input not in json.dumps(posted[2][1])

    # 3. PreInvocation invocationNum=2 skips redundant running POST inside same turn
    pre2_stdin = json.dumps(
        {
            "conversationId": SAMPLE_UUID,
            "hookEventName": "PreInvocation",
            "invocationNum": 2,
            "modelName": "gemini-4-neon-high",
        }
    )
    rc_pre2 = agy_hook.run_hook(
        environ={"MYPAI_GATEWAY_TOKEN": "tok-1"},
        stdin=io.StringIO(pre2_stdin),
        post_fn=_capture,
    )
    assert rc_pre2 == 0
    assert len(posted) == 3


def test_stop_multi_turn_aggregation_zero_leakage_and_transcript_path_override(
    tmp_path: Path,
) -> None:
    secret_prompt = "SUPER_SECRET_USER_PROMPT_DO_NOT_LEAK"
    secret_thinking = "SUPER_SECRET_THINKING_DO_NOT_LEAK"
    secret_tool_arg = "/home/user/private/secret_file.txt"

    custom_tx = tmp_path / "custom-dir" / "transcript.jsonl"
    _write_transcript(
        custom_tx,
        [
            {"type": "USER_INPUT", "content": secret_prompt},
            "malformed json line",
            {
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-low",
                "input_tokens": 1000,
                "cache_read_tokens": 200,
                "output_tokens": 150,
                "cost_usd": 0.005,
                "created_at": "2026-12-24T10:00:00Z",
                "content": secret_prompt,
                "thinking": secret_thinking,
                "tool_calls": [{"name": "read_file", "args": {"Path": secret_tool_arg}}],
            },
            {
                "type": "PLANNER_RESPONSE",
                "response": {
                    "model": "gemini-4-neon-high",
                    "created_at": "2026-12-24T10:00:12.500Z",
                    "usage": {
                        "input_tokens": 2500,
                        "cache_read_tokens": 800,
                        "output_tokens": 350,
                        "cost_usd": 0.015,
                    },
                },
                "content": secret_prompt,
                "thinking": secret_thinking,
            },
        ],
    )

    posted: list[tuple[str, dict[str, Any]]] = []

    def _capture(url: str, payload: Any, _token: str, _timeout: float) -> bool:
        posted.append((url, dict(payload)))
        return True

    stdin_json = json.dumps(
        {
            "conversationId": SAMPLE_UUID.upper(),
            "hookEventName": "Stop",
            "transcriptPath": str(custom_tx),
            "terminationReason": "NO_TOOL_CALL",
            "lastUserInput": secret_prompt,
        }
    )
    rc = agy_hook.run_hook(
        environ={
            "MYPAI_GATEWAY_TOKEN": "tok-123",
            "ANTIGRAVITY_CONVERSATION_TITLE": "Refactor peers",
        },
        stdin=io.StringIO(stdin_json),
        post_fn=_capture,
    )
    assert rc == 0
    assert len(posted) == 2

    url, payload = posted[0]
    assert url == "http://127.0.0.1:22085/v1/telemetry/turns"
    serialized = json.dumps(payload)
    assert secret_prompt not in serialized
    assert secret_thinking not in serialized
    assert secret_tool_arg not in serialized
    assert str(tmp_path) not in serialized

    validated = TurnTelemetryUpsertRequest.model_validate(payload)
    assert validated.call_id == f"CL-{SAMPLE_UUID}"
    assert validated.parent_call_id is None
    assert validated.root_session_class == "interactive-terminal"
    assert validated.status == "done"
    assert validated.harness_call == "agy:interactive"
    assert validated.resolved_model == "gemini-4-neon-high"
    assert validated.title == "Refactor peers"
    assert validated.input_tokens == 3500
    assert validated.cached_input_tokens == 1000
    assert validated.output_tokens == 500
    assert validated.cost_usd == pytest.approx(0.02)
    assert validated.duration_ms == 12500
    assert validated.session_size_bytes == custom_tx.stat().st_size
    assert validated.metadata == {
        "hook": "Stop",
        "planner_turns": 2,
        "termination_reason": "NO_TOOL_CALL",
    }

    child_url, child_payload = posted[1]
    assert child_url == "http://127.0.0.1:22085/v1/telemetry/turns"
    child_serialized = json.dumps(child_payload)
    assert secret_prompt not in child_serialized
    assert secret_thinking not in child_serialized
    assert secret_tool_arg not in child_serialized
    child_validated = TurnTelemetryUpsertRequest.model_validate(child_payload)
    assert child_validated.call_id == f"CL-{SAMPLE_UUID}-t1"
    assert child_validated.parent_call_id == f"CL-{SAMPLE_UUID}"
    assert child_validated.root_session_class == "interactive-terminal"
    assert child_validated.status == "done"
    assert child_validated.input_tokens == 3500
    assert child_validated.output_tokens == 500


def test_stop_error_and_cancelled_termination_reasons(tmp_path: Path) -> None:
    posted: list[dict[str, Any]] = []

    for reason, expected_status in (("ERROR", "error"), ("USER_CANCELED", "cancelled")):
        posted.clear()
        rc = agy_hook.run_hook(
            environ=_base_env(tmp_path),
            stdin=io.StringIO(
                json.dumps(
                    {
                        "conversationId": SAMPLE_UUID,
                        "hookEventName": "Stop",
                        "terminationReason": reason,
                        "modelName": "gemini-4-neon-high",
                    }
                )
            ),
            post_fn=lambda _u, p, _t, _to: posted.append(dict(p)) or True,
        )
        assert rc == 0
        assert len(posted) == 2
        validated_root = TurnTelemetryUpsertRequest.model_validate(posted[0])
        assert validated_root.status == expected_status
        assert validated_root.call_id == f"CL-{SAMPLE_UUID}"
        assert validated_root.root_session_class == "interactive-terminal"
        validated_child = TurnTelemetryUpsertRequest.model_validate(posted[1])
        assert validated_child.status == expected_status
        assert validated_child.parent_call_id == f"CL-{SAMPLE_UUID}"


def test_stop_afk_long_turn_inform_gates_on_threshold_and_presence(tmp_path: Path) -> None:
    tx_path = _default_transcript_path(tmp_path)
    _write_transcript(
        tx_path,
        [
            {
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon-high",
                "input_tokens": 400,
                "cache_read_tokens": 100,
                "output_tokens": 90,
                "created_at": "2026-12-24T10:00:00Z",
            }
        ],
    )
    env = {
        **_base_env(tmp_path),
        "ANTIGRAVITY_CONVERSATION_TITLE": "Long research turn",
        "MYPAI_AGY_LONG_TURN_SECONDS": "60",
    }

    # PreInvocation starts the turn clock at t=1000.0
    posted: list[tuple[str, dict[str, Any]]] = []
    assert (
        agy_hook.run_hook(
            environ=env,
            stdin=io.StringIO(json.dumps({"conversationId": SAMPLE_UUID, "invocationNum": 0})),
            argv=["--event", "PreInvocation"],
            post_fn=lambda u, p, _t, _to: posted.append((u, dict(p))) or True,
            now_epoch=1000.0,
        )
        == 0
    )

    # Stop at t=1075.0 (75s >= 60s) while desktop is AFK -> emits low-urgency inform
    posted.clear()
    presence_queries: list[str] = []

    def _get_afk(url: str, _token: str, _timeout: float) -> dict[str, Any]:
        presence_queries.append(url)
        return {
            "routing_mode": "auto",
            "preferred_channel": "messenger",
            "desktop_available": False,
            "desktop_locked": True,
        }

    assert (
        agy_hook.run_hook(
            environ=env,
            stdin=io.StringIO(json.dumps({"conversationId": SAMPLE_UUID})),
            argv=["--event", "Stop"],
            post_fn=lambda u, p, _t, _to: posted.append((u, dict(p))) or True,
            get_fn=_get_afk,
            now_epoch=1075.0,
        )
        == 0
    )
    assert presence_queries == ["http://127.0.0.1:22085/v1/presence"]
    assert len(posted) == 3
    assert posted[0][0] == "http://127.0.0.1:22085/v1/telemetry/turns"
    assert posted[1][0] == "http://127.0.0.1:22085/v1/telemetry/turns"
    assert posted[2][0] == "http://127.0.0.1:22085/v1/informs"
    inform = InformCreateRequest.model_validate(posted[2][1])
    assert inform.urgency == "low"
    assert inform.tier == "info"
    assert inform.source == "agy:interactive"
    assert "75s" in inform.body
    assert "Long research turn" in inform.body

    # Stop >= 60s while Principal is active at desktop -> NO inform
    posted.clear()
    assert (
        agy_hook.run_hook(
            environ=env,
            stdin=io.StringIO(json.dumps({"conversationId": SAMPLE_UUID, "durationMs": 90_000})),
            argv=["--event", "Stop"],
            post_fn=lambda u, p, _t, _to: posted.append((u, dict(p))) or True,
            get_fn=lambda _u, _t, _to: {
                "routing_mode": "auto",
                "preferred_channel": "desktop",
                "desktop_available": True,
                "desktop_locked": False,
                "inform_target": "desktop",
            },
            now_epoch=1200.0,
        )
        == 0
    )
    assert len(posted) == 2
    assert all(url.endswith("/v1/telemetry/turns") for url, _ in posted)

    # Stop < 60s -> does not even query presence
    posted.clear()
    presence_called = False

    def _fail_get(_u: str, _t: str, _to: float) -> dict[str, Any]:
        nonlocal presence_called
        presence_called = True
        return {}

    assert (
        agy_hook.run_hook(
            environ=env,
            stdin=io.StringIO(json.dumps({"conversationId": SAMPLE_UUID, "durationMs": 15_000})),
            argv=["--event", "Stop"],
            post_fn=lambda u, p, _t, _to: posted.append((u, dict(p))) or True,
            get_fn=_fail_get,
            now_epoch=1250.0,
        )
        == 0
    )
    assert presence_called is False
    assert len(posted) == 2


def test_stop_turn_complete_inform_is_silent_by_default(tmp_path: Path) -> None:
    """Turn completion emits telemetry only by default; informs require explicit opt-in."""
    assert agy_hook.DEFAULT_LONG_TURN_SECONDS == 0.0
    tx_path = _default_transcript_path(tmp_path)
    _write_transcript(
        tx_path,
        [
            {
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon-high",
                "input_tokens": 400,
                "cache_read_tokens": 100,
                "output_tokens": 90,
                "created_at": "2026-12-24T10:00:00Z",
            }
        ],
    )
    env = {
        **_base_env(tmp_path),
        "ANTIGRAVITY_CONVERSATION_TITLE": "Long research turn",
    }
    posted: list[tuple[str, dict[str, Any]]] = []
    presence_called = False

    def _fail_get(_u: str, _t: str, _to: float) -> dict[str, Any]:
        nonlocal presence_called
        presence_called = True
        return {
            "routing_mode": "mobile",
            "preferred_channel": "messenger",
            "desktop_available": False,
            "desktop_locked": True,
        }

    rc = agy_hook.run_hook(
        environ=env,
        stdin=io.StringIO(json.dumps({"conversationId": SAMPLE_UUID, "durationMs": 180_000})),
        argv=["--event", "Stop"],
        post_fn=lambda u, p, _t, _to: posted.append((u, dict(p))) or True,
        get_fn=_fail_get,
        now_epoch=1250.0,
    )
    assert rc == 0
    assert presence_called is False
    assert len(posted) == 2
    assert all(url.endswith("/v1/telemetry/turns") for url, _ in posted)


@pytest.mark.parametrize(
    ("raw_url", "expected_base"),
    [
        ("", "http://127.0.0.1:22085"),
        ("http://127.0.0.1:22999", "http://127.0.0.1:22999"),
        ("http://localhost:22085/", "http://localhost:22085"),
        ("http://[::1]:22085", "http://[::1]:22085"),
        ("https://127.0.0.1:8443/prefix/", "https://127.0.0.1:8443/prefix"),
        ("https://evil.example.com:22085", "http://127.0.0.1:22085"),
        ("http://192.168.1.50:22085", "http://127.0.0.1:22085"),
        ("http://user:pass@127.0.0.1:22085", "http://127.0.0.1:22085"),
        ("http://127.0.0.1@evil.example.com:22085", "http://127.0.0.1:22085"),
        ("ftp://127.0.0.1:22085", "http://127.0.0.1:22085"),
        ("http://127.0.0.1:22085?q=1", "http://127.0.0.1:22085"),
    ],
)
def test_loopback_url_enforcement(raw_url: str, expected_base: str) -> None:
    assert agy_hook.resolve_gateway_url({"PRINCIPAL_GATEWAY_URL": raw_url}) == expected_base


def test_network_error_fail_silent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(
        agy_hook.urllib.request, "build_opener", lambda *a, **kw: type("O", (), {"open": _boom})()
    )

    rc = agy_hook.run_hook(
        environ=_base_env(tmp_path),
        stdin=io.StringIO("{invalid"),
        argv=["--event", "SessionStart"],
    )
    assert rc == 0


def test_bin_wrapper_end_to_end_and_bare_python(tmp_path: Path) -> None:
    wrapper = REPO_ROOT / "bin" / "agy-hook"
    assert os.access(wrapper, os.X_OK)

    tx_path = _default_transcript_path(tmp_path)
    _write_transcript(
        tx_path,
        [
            {
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon-high",
                "input_tokens": 120,
                "cache_read_tokens": 30,
                "output_tokens": 45,
                "created_at": "2026-12-24T10:00:00Z",
            },
            {
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon-high",
                "input_tokens": 200,
                "cache_read_tokens": 70,
                "output_tokens": 55,
                "created_at": "2026-12-24T10:00:02Z",
            },
        ],
    )

    received: list[dict[str, Any]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            received.append(
                {
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "body": json.loads(raw.decode("utf-8")),
                }
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, format: str, *args: Any) -> None:
            del format, args

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(tmp_path),
            "XDG_RUNTIME_DIR": str(tmp_path / "run"),
            "MYPAI_GATEWAY_TOKEN": "e2e-tok",
            "PRINCIPAL_GATEWAY_URL": f"http://127.0.0.1:{port}",
        }
        for ev, payload_in in (
            (
                "SessionStart",
                {"conversationId": SAMPLE_UUID, "modelName": "gemini-4-neon-high"},
            ),
            (
                "PreInvocation",
                {
                    "conversationId": SAMPLE_UUID,
                    "invocationNum": 0,
                    "modelName": "gemini-4-neon-high",
                },
            ),
            (
                "Stop",
                {"conversationId": SAMPLE_UUID, "appDataDir": str(tmp_path)},
            ),
        ):
            proc = subprocess.run(
                [str(wrapper), "--event", ev],
                input=json.dumps(payload_in),
                text=True,
                env=env,
                capture_output=True,
                check=False,
            )
            assert proc.returncode == 0
            assert proc.stdout == ""
            assert proc.stderr == ""

        # Verify bare python3 -S works with zero third-party deps
        bare_proc = subprocess.run(
            [sys.executable, "-S", "-m", "mypai.cli.agy_hook", "--event", "Stop"],
            cwd=str(REPO_ROOT),
            env={**env, "PYTHONPATH": str(REPO_ROOT / "src"), "AGY_EPHEMERAL": "1"},
            input="",
            text=True,
            capture_output=True,
            check=False,
        )
        assert bare_proc.returncode == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

    assert len(received) == 5
    assert [r["body"]["status"] for r in received] == [
        "running",
        "running",
        "running",
        "done",
        "done",
    ]
    assert [r["body"]["call_id"] for r in received] == [
        f"CL-{SAMPLE_UUID}",
        f"CL-{SAMPLE_UUID}",
        f"CL-{SAMPLE_UUID}-t1",
        f"CL-{SAMPLE_UUID}",
        f"CL-{SAMPLE_UUID}-t1",
    ]
    assert [r["body"]["metadata"]["hook"] for r in received] == [
        "SessionStart",
        "PreInvocation",
        "PreInvocation",
        "Stop",
        "Stop",
    ]
    final_root = TurnTelemetryUpsertRequest.model_validate(received[3]["body"])
    assert final_root.call_id == f"CL-{SAMPLE_UUID}"
    assert final_root.root_session_class == "interactive-terminal"
    assert final_root.harness_call == "agy:interactive"
    assert final_root.input_tokens == 320
    assert final_root.cached_input_tokens == 100
    assert final_root.output_tokens == 100
    assert final_root.duration_ms == 2000

    final_child = TurnTelemetryUpsertRequest.model_validate(received[4]["body"])
    assert final_child.call_id == f"CL-{SAMPLE_UUID}-t1"
    assert final_child.parent_call_id == f"CL-{SAMPLE_UUID}"
    assert final_child.root_session_class == "interactive-terminal"
    assert final_child.status == "done"


def test_agy_hook_resolves_antigravity_cli_transcript_when_app_data_dir_omitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When appDataDir/transcriptPath are omitted, agy_hook falls back to ~/.gemini/antigravity-cli/brain."""
    monkeypatch.setenv("HOME", str(tmp_path))
    cli_tx = (
        tmp_path
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / SAMPLE_UUID
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    cli_tx.parent.mkdir(parents=True, exist_ok=True)
    cli_tx.write_text(
        '{"type":"PLANNER_RESPONSE","input_tokens":123,"output_tokens":45}\n',
        encoding="utf-8",
    )

    ctx = agy_hook.resolve_hook_context(
        environ={"ANTIGRAVITY_CONVERSATION_ID": SAMPLE_UUID},
        stdin=None,
        argv=["--event", "Stop"],
    )
    assert ctx is not None
    assert ctx["transcript_path"] == cli_tx
