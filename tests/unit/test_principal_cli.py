"""Unit tests for consolidated Principal CLIs (--from-dagu, principal-mood, binary rename, hygiene)."""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from mypai.cli import common, shim_common

REPO_ROOT = Path(__file__).resolve().parents[2]
BIN_DIR = REPO_ROOT / "bin"


def _hermetic_env(tmp_path: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["XDG_DATA_HOME"] = str(tmp_path / "xdg-empty")
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    for key in (
        "DAG_NAME",
        "DAG_RUN_ID",
        "DAG_RUN_STEP_NAME",
        "MYPAI_CALLER_SOURCE",
        "MYPAI_CALLER_TYPE",
        "MYPAI_SESSION_ID",
        "MYPAI_SESSION_TITLE",
        "MYPAI_SESSION_NAME",
    ):
        env.pop(key, None)
    if extra:
        env.update(extra)
    return env


def test_binary_consolidation_and_deletions() -> None:
    assert (BIN_DIR / "mypai-gateway").is_file()
    assert os.access(BIN_DIR / "mypai-gateway", os.X_OK)

    # Retired binaries and modules must be deleted
    for retired in (
        BIN_DIR / "mypai-principal-gateway",
        BIN_DIR / "workflow-inform",
        BIN_DIR / "workflow-approval",
        BIN_DIR / "llm-judge",
        BIN_DIR / "principal-mood",
        REPO_ROOT / "src" / "mypai" / "cli" / "llm_judge.py",
        REPO_ROOT / "tests" / "unit" / "test_llm_judge.py",
    ):
        assert not retired.exists(), f"Retired artifact still exists: {retired}"

    # Shared NDJSON & binary resolution live in mypai.cli.common, never duplicated in shim_common
    assert not hasattr(shim_common, "find_omp_binary")
    assert not hasattr(shim_common, "parse_omp_events")
    assert callable(common.find_real_binary)
    assert callable(common.parse_omp_events)
    assert callable(common.extract_omp_json_text)


def test_principal_inform_approval_ask_from_dagu_end_to_end(tmp_path: Path) -> None:
    received: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            received.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"id":"ENT-1","status":"pending"}')

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    gw_url = f"http://127.0.0.1:{port}"

    try:
        env = _hermetic_env(
            tmp_path,
            {
                "PRINCIPAL_GATEWAY_TOKEN": "tok-cli",
                "DAG_NAME": "daily-digest",
                "DAG_RUN_ID": "run-77",
                "DAG_RUN_STEP_NAME": "seed_step",
            },
        )

        # 1. principal-inform --from-dagu uses DAG_RUN_STEP_NAME when --step omitted
        r_inf = subprocess.run(
            [
                sys.executable,
                str(BIN_DIR / "principal-inform"),
                "--from-dagu",
                "--gateway-url",
                gw_url,
                "--tier",
                "info",
                "--urgency",
                "normal",
                "--title",
                "Daily Digest",
                "Digest body text",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        assert r_inf.returncode == 0, r_inf.stderr
        path, headers, body = received[-1]
        assert path == "/v1/informs"
        assert headers["authorization"] == "Bearer tok-cli"
        assert headers["idempotency-key"] == "workflow:daily-digest:run-77:seed_step"
        assert headers["x-mypai-session-id"] == "workflow:daily-digest:run-77"
        assert headers["x-mypai-session-title"] == "daily-digest (seed_step)"
        assert body["caller_type"] == "workflow"
        assert body["source"] == "workflow:daily-digest"
        assert body["urgency"] == "normal"
        assert body["fields"] == [["Run", "run-77"]]

        # 2. principal-approval --from-dagu defaults to async, ttl=3600, dagu:// callback
        r_ap = subprocess.run(
            [
                sys.executable,
                str(BIN_DIR / "principal-approval"),
                "--from-dagu",
                "--gateway-url",
                gw_url,
                "--step",
                "approve_ship",
                "--title",
                "Ship release",
                "--summary",
                "Ready to ship",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        assert r_ap.returncode == 0, r_ap.stderr
        path, headers, body = received[-1]
        assert path == "/v1/approvals"
        assert headers["idempotency-key"] == "workflow:daily-digest:run-77:approve_ship"
        assert body["caller_type"] == "workflow"
        assert body["source"] == "workflow:daily-digest"
        assert body["mode"] == "async"
        assert body["ttl_seconds"] == 3600
        assert body["callback_url"] == "dagu://daily-digest/run-77/approve_ship"

        # 3. principal-ask --from-dagu attaches workflow provenance & idempotency
        r_ask = subprocess.run(
            [
                sys.executable,
                str(BIN_DIR / "principal-ask"),
                "--from-dagu",
                "--gateway-url",
                gw_url,
                "--step",
                "clarify",
                "--mode",
                "async",
                "-q",
                "Which branch?",
                "-o",
                "main",
                "-o",
                "dev",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        assert r_ask.returncode == 0, r_ask.stderr
        path, headers, body = received[-1]
        assert path == "/v1/asks"
        assert headers["idempotency-key"] == "workflow:daily-digest:run-77:clarify"
        assert body["caller_type"] == "workflow"
        assert body["source"] == "workflow:daily-digest"
        assert body["options"] == ["main", "dev"]
        assert body["session_id"] == "workflow:daily-digest:run-77"
    finally:
        server.shutdown()
        server.server_close()


def test_t2_cli_hygiene_zero_obsolete_env_or_informal_port_literals() -> None:
    """Verify zero obsolete env lookups or informal port literals remain in T2 CLI modules."""
    cli_files = [
        BIN_DIR / "mypai-gateway",
        BIN_DIR / "principal-inform",
        BIN_DIR / "principal-approval",
        BIN_DIR / "principal-ask",
        *(REPO_ROOT / "src" / "mypai" / "cli").glob("*.py"),
    ]
    forbidden_tokens = (
        "LOCAL_ROUTER_URL",
        "LLAMA_CPP_BASE_URL",
        "mypai-principal-gateway",
        ":22085",
        ":21080",
        ":22080",
    )
    violations: list[str] = []
    for path in sorted(cli_files):
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            for needle in forbidden_tokens:
                if needle in line:
                    violations.append(f"{path.relative_to(REPO_ROOT)}:{lineno}: {needle!r}")
    assert violations == [], "CLI hygiene violations found:\n" + "\n".join(violations)
