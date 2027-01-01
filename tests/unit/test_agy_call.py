"""Unit tests for Phase 20 ``agy-call --workflow`` model & token extraction + transcript fallback."""

from __future__ import annotations

import http.server
import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from mypai.cli import agy_call
from mypai.cli.common import (
    extract_agy_stream_json_meta,
    read_agy_transcript_meta,
    resolve_agy_transcript_path,
)


def _make_fake_agy(tmp_path: Path) -> Path:
    p = tmp_path / "fake-bin" / "agy"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    p.chmod(0o755)
    return p


def test_extract_agy_stream_json_meta_handles_stats_models_aliases_and_ignores_unknown() -> None:
    ndjson = "\n".join(
        [
            json.dumps(
                {
                    "event": "init",
                    "conversationId": "ba576d94-58e8-4dcf-83dd-808dcc700ddb",
                    "model": "unknown",
                }
            ),
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "response": "planned",
                        "stats": {
                            "models": {
                                "gemini-4-neon-high": {
                                    "tokens": {
                                        "input": 4200,
                                        "cached": 1800,
                                        "candidates": 640,
                                    }
                                }
                            }
                        },
                    },
                }
            ),
        ]
    )
    meta = extract_agy_stream_json_meta(ndjson)
    assert meta["conversation_id"] == "ba576d94-58e8-4dcf-83dd-808dcc700ddb"
    assert meta["model"] == "gemini-4-neon-high"
    assert meta["input_tokens"] == 4200
    assert meta["cached_input_tokens"] == 1800
    assert meta["output_tokens"] == 640


def test_agy_call_workflow_backfills_model_and_tokens_from_transcript_planner_response(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_agy = _make_fake_agy(tmp_path)
    app_data_dir = tmp_path / "antigravity"
    conv_id = "11112222-3333-4444-5555-666677778888"
    tx_path = app_data_dir / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    tx_path.parent.mkdir(parents=True, exist_ok=True)
    tx_path.write_text(
        "\n".join(
            [
                json.dumps({"type": "USER_INPUT", "text": "secret prompt never read"}),
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 12000,
                        "cache_read_tokens": 8000,
                        "output_tokens": 500,
                    }
                ),
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 3000,
                        "cache_read_tokens": 2500,
                        "output_tokens": 350,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert (
        resolve_agy_transcript_path(
            conversation_id=conv_id, env={"ANTIGRAVITY_APP_DATA_DIR": str(app_data_dir)}
        )
        == tx_path
    )
    tx_meta = read_agy_transcript_meta(tx_path)
    assert tx_meta is not None
    assert tx_meta["model"] == "gemini-4-neon-high"
    assert tx_meta["input_tokens"] == 15000
    assert tx_meta["cached_input_tokens"] == 10500
    assert tx_meta["output_tokens"] == 850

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

    # Simulate real `agy --output-format stream-json` omitting model and usage
    def _fake_run(
        cmd: list[str],
        *,
        env: dict[str, str],
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del env, capture_output, text, check
        stdout = "\n".join(
            [
                json.dumps({"event": "init", "conversation_id": conv_id}),
                json.dumps({"event": "result", "result": {"response": "build ok"}}),
            ]
        )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=stdout + "\n", stderr="")

    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_AGY_PATH", str(fake_agy))
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(app_data_dir))
    monkeypatch.setenv("PRINCIPAL_GATEWAY_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("MYPAI_GATEWAY_TOKEN", "tok-agy-tx")
    monkeypatch.delenv("MYPAI_TELEMETRY_DISABLE", raising=False)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    try:
        rc = agy_call.main(["--workflow", "--source", "workflow:build-cloud", "Implement feature"])
        assert rc == 0, capsys.readouterr().err
        assert capsys.readouterr().out.strip() == "build ok"

        done = [p for p in posts if p.get("status") == "done"]
        assert len(done) == 1
        assert done[0]["source"] == "workflow:build-cloud"
        assert done[0]["model"] == "gemini-4-neon-high"
        assert done[0]["resolved_model"] == "gemini-4-neon-high"
        assert done[0]["session_id"] == conv_id
        assert done[0]["input_tokens"] == 15000
        assert done[0]["cached_input_tokens"] == 10500
        assert done[0]["output_tokens"] == 850
    finally:
        server.shutdown()
        server.server_close()


def test_agy_call_workflow_detects_single_newly_created_brain_transcript(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_agy = _make_fake_agy(tmp_path)
    app_data_dir = tmp_path / "antigravity"
    new_conv_id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"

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

    def _fake_run(
        cmd: list[str],
        *,
        env: dict[str, str],
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del env, capture_output, text, check
        tx = (
            app_data_dir / "brain" / new_conv_id / ".system_generated" / "logs" / "transcript.jsonl"
        )
        tx.parent.mkdir(parents=True, exist_ok=True)
        time.sleep(0.01)
        tx.write_text(
            json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-helium-high",
                    "input_tokens": 5500,
                    "cache_read_tokens": 2000,
                    "output_tokens": 410,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        # No conversation_id, no model, no usage in stream-json output at all!
        stdout = json.dumps({"event": "result", "result": {"response": "verified"}})
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=stdout + "\n", stderr="")

    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_AGY_PATH", str(fake_agy))
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(app_data_dir))
    monkeypatch.setenv("PRINCIPAL_GATEWAY_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("MYPAI_GATEWAY_TOKEN", "tok-agy-scan")
    monkeypatch.delenv("MYPAI_TELEMETRY_DISABLE", raising=False)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    try:
        rc = agy_call.main(["--workflow", "--source", "workflow:verify-cloud", "Verify diff"])
        assert rc == 0, capsys.readouterr().err
        assert capsys.readouterr().out.strip() == "verified"

        done = [p for p in posts if p.get("status") == "done"]
        assert len(done) == 1
        assert done[0]["model"] == "gemini-helium-high"
        assert done[0]["resolved_model"] == "gemini-helium-high"
        assert done[0]["session_id"] == new_conv_id
        assert done[0]["input_tokens"] == 5500
        assert done[0]["cached_input_tokens"] == 2000
        assert done[0]["output_tokens"] == 410
    finally:
        server.shutdown()
        server.server_close()


def test_resolve_agy_transcript_path_enforces_uuid_and_brain_confinement(tmp_path: Path) -> None:
    """P3-2: resolve_agy_transcript_path validates UUID conversation_id and confines paths under brain/."""
    app_data_dir = tmp_path / "antigravity"
    brain_dir = app_data_dir / "brain"
    conv_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    valid_tx = brain_dir / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    valid_tx.parent.mkdir(parents=True, exist_ok=True)
    valid_tx.write_text('{"type": "PLANNER_RESPONSE"}\n', encoding="utf-8")

    outside_file = tmp_path / "outside.jsonl"
    outside_file.write_text('{"type": "PLANNER_RESPONSE"}\n', encoding="utf-8")

    env = {"ANTIGRAVITY_APP_DATA_DIR": str(app_data_dir)}

    # Valid UUID and valid in-brain explicit path succeed
    assert resolve_agy_transcript_path(conversation_id=conv_id, env=env) == valid_tx.resolve()
    assert resolve_agy_transcript_path(transcript_path=valid_tx, env=env) == valid_tx.resolve()

    # Path traversal or non-UUID conversation_id rejected
    assert resolve_agy_transcript_path(conversation_id="../outside", env=env) is None
    assert resolve_agy_transcript_path(conversation_id="not-a-valid-uuid", env=env) is None
    assert resolve_agy_transcript_path(conversation_id=f"{conv_id}/../../outside", env=env) is None

    # Explicit transcript_path outside <app_data_dir>/brain rejected
    assert resolve_agy_transcript_path(transcript_path=outside_file, env=env) is None

    # Symlink inside brain/ escaping to outside file rejected
    escape_link = brain_dir / "escape.jsonl"
    escape_link.symlink_to(outside_file)
    assert resolve_agy_transcript_path(transcript_path=escape_link, env=env) is None


def test_agy_call_parity_flags_quiet_vs_silent_schema_max_tokens_and_ephemeral_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import os

    from mypai.cli.telemetry import TurnTelemetry

    fake_agy = _make_fake_agy(tmp_path)
    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_AGY_PATH", str(fake_agy))
    monkeypatch.delenv("MYPAI_PRINCIPAL_ROUTING", raising=False)
    monkeypatch.delenv("OMP_VOICE", raising=False)
    monkeypatch.delenv("MYPAI_CALL_ID", raising=False)
    monkeypatch.delenv("MYPAI_PARENT_CALL_ID", raising=False)

    # Invalid inline JSON schema and invalid --max-tokens fail fast with exit 2
    assert agy_call.main(["--json-schema", "{not-json"]) == 2
    capsys.readouterr()
    assert agy_call.main(["--max-tokens", "-5"]) == 2
    capsys.readouterr()

    # --quiet disables voice without disabling principal routing; non-ephemeral exec propagates CL- IDs
    class _ExecStop(BaseException):
        pass

    exec_cmd: list[str] = []
    exec_env: dict[str, str] = {}

    def _fake_execvpe(file: str, args: list[str], env: dict[str, str]) -> None:
        del file
        exec_cmd.clear()
        exec_cmd.extend(args)
        exec_env.clear()
        exec_env.update(env)
        raise _ExecStop

    monkeypatch.setattr(os, "execvpe", _fake_execvpe)
    schema = '{"type":"object","properties":{"status":{"type":"string"}}}'
    with pytest.raises(_ExecStop):
        agy_call.main(
            [
                "--quiet",
                "--model",
                "gemini-4-neon-high",
                "--json-schema",
                schema,
                "--max-tokens",
                "2048",
                "-p",
                "hello",
            ]
        )
    assert exec_env["OMP_VOICE"] == "0"
    assert "MYPAI_PRINCIPAL_ROUTING" not in exec_env
    assert exec_env["MYPAI_MAX_OUTPUT_TOKENS"] == "2048"
    assert exec_env["MYPAI_CALL_ID"].startswith("CL-")
    assert exec_env["MYPAI_PARENT_CALL_ID"] == exec_env["MYPAI_CALL_ID"]
    assert exec_cmd[exec_cmd.index("--model") + 1] == "gemini-4-neon-high"
    assert exec_cmd[exec_cmd.index("--json-schema") + 1] == schema

    # --ephemeral (non-workflow) runs subprocess with TurnTelemetry and try/finally cancelled guard
    finish_calls: list[dict[str, Any]] = []
    orig_finish = TurnTelemetry.finish

    def _spy_finish(self: TurnTelemetry, **kwargs: Any) -> dict[str, Any]:
        finish_calls.append(dict(kwargs))
        return orig_finish(self, **kwargs)

    def _interrupt_run(*_args: Any, **_kwargs: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(TurnTelemetry, "finish", _spy_finish)
    monkeypatch.setattr(subprocess, "run", _interrupt_run)

    with pytest.raises(KeyboardInterrupt):
        agy_call.main(["--ephemeral", "-p", "interrupted"])
    assert len(finish_calls) == 1
    assert finish_calls[0]["status"] == "cancelled"

    finish_calls.clear()
    with pytest.raises(KeyboardInterrupt):
        agy_call.main(["--workflow", "interrupted workflow"])
    assert len(finish_calls) == 1
    assert finish_calls[0]["status"] == "cancelled"


def test_agy_cli_brain_dir_discovery_and_ephemeral_backfill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both ~/.gemini/antigravity/brain and ~/.gemini/antigravity-cli/brain are discovered and backfilled."""
    from mypai.cli.common import (
        find_single_updated_agy_transcript,
        resolve_agy_app_data_dirs,
        snapshot_agy_brain_transcripts,
    )
    from mypai.cli.telemetry import TurnTelemetry

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ANTIGRAVITY_APP_DATA_DIR", raising=False)

    dirs = resolve_agy_app_data_dirs(env={})
    assert dirs == (tmp_path / ".gemini" / "antigravity", tmp_path / ".gemini" / "antigravity-cli")

    cli_cid = "453dbe2c-896f-481b-8051-c01191fc79a7"
    cli_tx = (
        tmp_path
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / cli_cid
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    before = snapshot_agy_brain_transcripts(env={})
    assert before == {}

    cli_tx.parent.mkdir(parents=True, exist_ok=True)
    cli_tx.write_text(
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon-high",
                "input_tokens": 21252,
                "cache_read_tokens": 12000,
                "output_tokens": 767,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    assert resolve_agy_transcript_path(conversation_id=cli_cid, env={}) == cli_tx.resolve()
    assert resolve_agy_transcript_path(transcript_path=cli_tx, env={}) == cli_tx.resolve()
    detected = find_single_updated_agy_transcript(before, env={})
    assert detected is not None
    assert detected[0] == cli_cid
    assert detected[1].resolve() == cli_tx.resolve()

    # --ephemeral also backfills numeric counters from newly written antigravity-cli transcript
    fake_agy = _make_fake_agy(tmp_path)
    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_AGY_PATH", str(fake_agy))
    ephem_cid = "99999999-8888-4777-8666-555555555555"
    ephem_tx = (
        tmp_path
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / ephem_cid
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    finish_calls: list[dict[str, Any]] = []
    orig_finish = TurnTelemetry.finish

    def _spy_finish(self: TurnTelemetry, **kwargs: Any) -> dict[str, Any]:
        finish_calls.append(dict(kwargs))
        return orig_finish(self, **kwargs)

    def _fake_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        ephem_tx.parent.mkdir(parents=True, exist_ok=True)
        ephem_tx.write_text(
            json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 4200,
                    "cache_read_tokens": 1800,
                    "output_tokens": 310,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

    monkeypatch.setattr(TurnTelemetry, "finish", _spy_finish)
    monkeypatch.setattr(subprocess, "run", _fake_run)
    assert agy_call.main(["--ephemeral", "-p", "ping"]) == 0
    assert len(finish_calls) == 1
    assert finish_calls[0]["status"] == "done"
    assert finish_calls[0]["model"] == "gemini-4-neon-high"
    assert finish_calls[0]["session_id"] == ephem_cid
    assert finish_calls[0]["input_tokens"] == 4200
    assert finish_calls[0]["cached_input_tokens"] == 1800
    assert finish_calls[0]["output_tokens"] == 310
