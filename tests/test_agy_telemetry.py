"""Unit tests for Phase 16 Track T5 interactive Antigravity Stop-hook telemetry."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from mypai.cli import agy_telemetry
from mypai.gateway.ids import is_valid_entity_id
from mypai.gateway.telemetry import TurnTelemetryUpsertRequest

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_UUID = "ba576d94-58e8-4dcf-83dd-808dcc700ddb"


def _write_transcript(app_data_dir: Path, cid: str, lines: list[Any]) -> Path:
    path = app_data_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = [line if isinstance(line, str) else json.dumps(line) for line in lines]
    path.write_text("\n".join(rendered) + "\n", encoding="utf-8")
    return path


def _base_env(app_data_dir: Path, cid: str = SAMPLE_UUID) -> dict[str, str]:
    return {
        "PRINCIPAL_GATEWAY_TOKEN": "test-gw-token",
        "ANTIGRAVITY_CONVERSATION_ID": cid,
        "ANTIGRAVITY_APP_DATA_DIR": str(app_data_dir),
    }


def test_hooks_json_validity() -> None:
    hooks_path = REPO_ROOT / "gemini" / "config" / "hooks.json"
    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    assert data == {
        "mypai-telemetry": {
            "Stop": [
                {
                    "type": "command",
                    "command": "agy-telemetry-hook",
                    "timeout": 5,
                }
            ]
        }
    }


def test_agy_telemetry_stdlib_only() -> None:
    source = (REPO_ROOT / "src" / "mypai" / "cli" / "agy_telemetry.py").read_text(encoding="utf-8")
    for forbidden in ("import httpx", "from httpx", "import pydantic", "from pydantic"):
        assert forbidden not in source


def test_skip_when_ephemeral_or_disabled_or_missing_token(tmp_path: Path) -> None:
    _write_transcript(
        tmp_path,
        SAMPLE_UUID,
        [
            {
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "input_tokens": 100,
                "cache_read_tokens": 50,
                "output_tokens": 25,
                "created_at": "2026-12-22T00:37:34Z",
            }
        ],
    )
    posted: list[tuple[str, dict[str, Any], str, float]] = []

    def _capture(url: str, payload: Any, token: str, timeout: float) -> bool:
        posted.append((url, dict(payload), token, timeout))
        return True

    env_ephemeral = {**_base_env(tmp_path), "AGY_EPHEMERAL": "1"}
    assert (
        agy_telemetry.run_hook(environ=env_ephemeral, stdin=io.StringIO(""), post_fn=_capture) == 0
    )

    env_disabled = {**_base_env(tmp_path), "MYPAI_AGY_TELEMETRY": "0"}
    assert (
        agy_telemetry.run_hook(environ=env_disabled, stdin=io.StringIO(""), post_fn=_capture) == 0
    )

    env_no_token = _base_env(tmp_path)
    env_no_token.pop("PRINCIPAL_GATEWAY_TOKEN")
    assert (
        agy_telemetry.run_hook(environ=env_no_token, stdin=io.StringIO(""), post_fn=_capture) == 0
    )

    env_blank_token = {**_base_env(tmp_path), "PRINCIPAL_GATEWAY_TOKEN": "   "}
    assert (
        agy_telemetry.run_hook(environ=env_blank_token, stdin=io.StringIO(""), post_fn=_capture)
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
    env = _base_env(tmp_path, cid=bad_cid)
    rc = agy_telemetry.run_hook(
        environ=env,
        stdin=io.StringIO(""),
        post_fn=lambda *args: posted.append(args) or True,
    )
    assert rc == 0
    assert posted == []


def test_missing_or_malformed_transcript_resilience(tmp_path: Path) -> None:
    posted: list[Any] = []

    def _capture(*args: Any) -> bool:
        posted.append(args)
        return True

    # Missing transcript
    assert (
        agy_telemetry.run_hook(environ=_base_env(tmp_path), stdin=io.StringIO(""), post_fn=_capture)
        == 0
    )
    assert posted == []

    # Empty / non-planner transcript
    _write_transcript(
        tmp_path,
        SAMPLE_UUID,
        [
            "{not-json",
            "",
            {"type": "USER_INPUT", "content": "secret prompt"},
            "[]",
        ],
    )
    assert (
        agy_telemetry.run_hook(environ=_base_env(tmp_path), stdin=io.StringIO(""), post_fn=_capture)
        == 0
    )
    assert posted == []


def test_multi_turn_aggregation_zero_leakage_and_gateway_schema(tmp_path: Path) -> None:
    secret_prompt = "SUPER_SECRET_USER_PROMPT_DO_NOT_LEAK"
    secret_thinking = "SUPER_SECRET_THINKING_DO_NOT_LEAK"
    secret_tool_arg = "/home/user/private/secret_file.txt"

    _write_transcript(
        tmp_path,
        SAMPLE_UUID,
        [
            {"type": "USER_INPUT", "content": secret_prompt},
            "malformed json line",
            {
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-low",
                "input_tokens": 1000,
                "cache_read_tokens": 200,
                "output_tokens": 150,
                "created_at": "2026-12-22T00:37:34Z",
                "content": secret_prompt,
                "thinking": secret_thinking,
                "tool_calls": [{"name": "read_file", "args": {"Path": secret_tool_arg}}],
            },
            {
                "type": "TOOL_RESULT",
                "content": secret_tool_arg,
            },
            {
                "type": "PLANNER_RESPONSE",
                "response": {
                    "model": "gemini-4-hydrogen-high",
                    "created_at": "2026-12-22T00:37:39.500Z",
                    "usage": {
                        "input_tokens": 2500,
                        "cache_read_tokens": 800,
                        "output_tokens": 350,
                    },
                },
                "content": secret_prompt,
                "thinking": secret_thinking,
                "tool_calls": [{"name": "edit_file", "args": {"Path": secret_tool_arg}}],
            },
            {
                "type": "PLANNER_RESPONSE",
                "model": "   ",
                "input_tokens": -5,
                "cache_read_tokens": None,
                "output_tokens": 50,
                "created_at": 1797899861.0,
            },
        ],
    )

    posted: list[tuple[str, dict[str, Any], str, float]] = []

    def _capture(url: str, payload: Any, token: str, timeout: float) -> bool:
        posted.append((url, dict(payload), token, timeout))
        return True

    upper_cid = SAMPLE_UUID.upper()
    stdin_json = json.dumps({"conversation_id": upper_cid, "app_data_dir": str(tmp_path)})
    env = {"PRINCIPAL_GATEWAY_TOKEN": "tok-123"}

    rc = agy_telemetry.run_hook(
        environ=env,
        stdin=io.StringIO(stdin_json),
        post_fn=_capture,
    )
    assert rc == 0
    assert len(posted) == 1

    url, payload, token, timeout = posted[0]
    assert url == "http://127.0.0.1:22085/v1/telemetry/turns"
    assert token == "tok-123"
    assert timeout == pytest.approx(2.0)

    expected_call_id = f"CL-{SAMPLE_UUID}"
    assert is_valid_entity_id(expected_call_id, prefix="CL")
    assert payload["call_id"] == expected_call_id
    assert payload["source"] == "agy:interactive"
    assert payload["caller_type"] == "interactive-gui"
    assert payload["client_id"] == "agy"
    assert payload["lane"] == "cloud"
    assert payload["runner"] == "agy"
    assert payload["session_id"] == upper_cid
    assert payload["status"] == "done"
    assert payload["model"] == "gemini-4-hydrogen-high"
    assert payload["input_tokens"] == 3500
    assert payload["cached_input_tokens"] == 1000
    assert payload["output_tokens"] == 550
    assert payload["started_at"] == "2026-12-22T00:37:34Z"
    assert payload["finished_at"] == "2026-12-22T00:37:41Z"
    assert payload["duration_ms"] == 7000
    assert payload["metadata"] == {"hook": "Stop", "planner_turns": 3}

    serialized = json.dumps(payload)
    assert secret_prompt not in serialized
    assert secret_thinking not in serialized
    assert secret_tool_arg not in serialized
    assert str(tmp_path) not in serialized

    validated = TurnTelemetryUpsertRequest.model_validate(payload)
    assert validated.call_id == expected_call_id
    assert validated.input_tokens == 3500
    assert validated.cached_input_tokens == 1000
    assert validated.output_tokens == 550
    assert validated.duration_ms == 7000
    assert validated.metadata == {"hook": "Stop", "planner_turns": 3}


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
    assert agy_telemetry.resolve_gateway_url({"PRINCIPAL_GATEWAY_URL": raw_url}) == expected_base


def test_network_error_fail_silent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_transcript(
        tmp_path,
        SAMPLE_UUID,
        [
            {
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "input_tokens": 10,
                "cache_read_tokens": 0,
                "output_tokens": 5,
                "created_at": "2026-12-22T00:37:34Z",
            }
        ],
    )

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(agy_telemetry.urllib.request, "urlopen", _boom)

    rc = agy_telemetry.run_hook(environ=_base_env(tmp_path), stdin=io.StringIO("{invalid"))
    assert rc == 0


def test_bin_wrapper_always_exits_zero(tmp_path: Path) -> None:
    wrapper = REPO_ROOT / "bin" / "agy-telemetry-hook"
    assert os.access(wrapper, os.X_OK)

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "AGY_EPHEMERAL": "0",
        "PRINCIPAL_GATEWAY_TOKEN": "tok",
        "ANTIGRAVITY_CONVERSATION_ID": SAMPLE_UUID,
        "ANTIGRAVITY_APP_DATA_DIR": str(tmp_path),
    }
    proc = subprocess.run(
        [str(wrapper)],
        input="{}",
        text=True,
        env=env,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout == ""
    assert proc.stderr == ""

    # Also verify bare python3 works with zero third-party deps
    bare_proc = subprocess.run(
        [sys.executable, "-S", "-m", "mypai.cli.agy_telemetry"],
        cwd=str(REPO_ROOT),
        env={**env, "PYTHONPATH": str(REPO_ROOT / "src"), "AGY_EPHEMERAL": "1"},
        input="",
        text=True,
        capture_output=True,
        check=False,
    )
    assert bare_proc.returncode == 0


def test_bin_wrapper_posts_to_loopback_gateway_end_to_end(tmp_path: Path) -> None:
    import http.server
    import threading

    _write_transcript(
        tmp_path,
        SAMPLE_UUID,
        [
            {
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "input_tokens": 120,
                "cache_read_tokens": 30,
                "output_tokens": 45,
                "created_at": "2026-12-22T00:37:34Z",
            },
            {
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "input_tokens": 200,
                "cache_read_tokens": 70,
                "output_tokens": 55,
                "created_at": "2026-12-22T00:37:36Z",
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
        wrapper = REPO_ROOT / "bin" / "agy-telemetry-hook"
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(tmp_path),
            "PRINCIPAL_GATEWAY_TOKEN": "e2e-tok",
            "PRINCIPAL_GATEWAY_URL": f"http://127.0.0.1:{port}",
        }
        proc = subprocess.run(
            [str(wrapper)],
            input=json.dumps({"conversation_id": SAMPLE_UUID, "app_data_dir": str(tmp_path)}),
            text=True,
            env=env,
            capture_output=True,
            check=False,
        )
        assert proc.returncode == 0
        assert proc.stdout == ""
        assert proc.stderr == ""
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

    assert len(received) == 1
    assert received[0]["path"] == "/v1/telemetry/turns"
    assert received[0]["auth"] == "Bearer e2e-tok"
    body = received[0]["body"]
    validated = TurnTelemetryUpsertRequest.model_validate(body)
    assert validated.call_id == f"CL-{SAMPLE_UUID}"
    assert validated.caller_type == "interactive-gui"
    assert validated.input_tokens == 320
    assert validated.cached_input_tokens == 100
    assert validated.output_tokens == 100
    assert validated.duration_ms == 2000
    assert validated.metadata == {"hook": "Stop", "planner_turns": 2}
