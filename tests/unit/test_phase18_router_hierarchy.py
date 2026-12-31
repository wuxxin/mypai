"""Phase 18 Track T2 tests: local-router SQLite call_id linkage, audit, idle CPU, hierarchy UI & CLI propagation."""

from __future__ import annotations

import http.server
import io
import json
import shutil
import sqlite3
import subprocess
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mypai.cli import agy_call, agy_hook, llm_call, omp_call
from mypai.gateway.telemetry import TurnTelemetryUpsertRequest
from mypai.http_clients import (
    CALL_ID_HEADER,
    CLIENT_ID_HEADER,
    PARENT_CALL_ID_HEADER,
    RESOLVED_MODEL_HEADER,
    RouterClient,
    build_router_headers,
    sanitize_call_id,
)
from mypai.inference import router as router_mod

REPO_ROOT = Path(__file__).resolve().parents[2]
CANONICAL_ROUTER_YML = REPO_ROOT / "config" / "inference" / "router.yml"
SAMPLE_UUID = "ba576d94-58e8-4dcf-83dd-808dcc700ddb"


@pytest.fixture(autouse=True)
def _isolated_router_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Isolate router SQLite DB and in-memory state per test."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(CANONICAL_ROUTER_YML))
    if router_mod._db_conn is not None:
        try:
            router_mod._db_conn.close()
        except Exception:
            pass
        router_mod._db_conn = None
    monkeypatch.setattr(router_mod, "_db_dirty", False)
    monkeypatch.setattr(router_mod, "usage_data_memory", {})
    yield
    if router_mod._db_conn is not None:
        try:
            router_mod._db_conn.close()
        except Exception:
            pass
        router_mod._db_conn = None


def test_sqlite_migration_idempotent_on_legacy_request_events_db(tmp_path: Path) -> None:
    """Startup migration idempotently adds call_id/parent_call_id + partial index to legacy DBs."""
    db_path = Path(router_mod.get_usage_db_path())
    legacy = sqlite3.connect(str(db_path))
    legacy.execute(
        """
        CREATE TABLE request_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp REAL,
            date TEXT,
            agent TEXT,
            service TEXT,
            model TEXT,
            uncached_input INTEGER,
            cached_input INTEGER,
            cached_write INTEGER,
            output INTEGER,
            is_streaming INTEGER,
            status_code INTEGER,
            duration REAL
        );
        """
    )
    legacy.execute(
        """
        INSERT INTO request_events (
            timestamp, date, agent, service, model,
            uncached_input, cached_input, cached_write, output,
            is_streaming, status_code, duration
        ) VALUES (1700000000.0, '2026-12-20', 'omp', 'chat', 'qwen3.8-flash-next',
                  100, 50, 0, 40, 1, 200, 0.8);
        """
    )
    legacy.commit()
    legacy.close()

    # Open once to migrate, then run migration a second time to verify idempotence.
    conn = router_mod.get_db_connection()
    router_mod._migrate_request_events_schema(conn)

    cols = {row[1] for row in conn.execute("PRAGMA table_info(request_events)").fetchall()}
    assert {"call_id", "parent_call_id", "resolved_model", "endpoint", "error"}.issubset(cols)

    idx_sql = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_requests_call_id';"
    ).fetchone()
    assert idx_sql is not None
    assert "WHERE call_id IS NOT NULL" in idx_sql[0]

    # Legacy pre-migration row remains readable with clean defaults.
    res = router_mod.get_usage_requests(limit=10)
    assert res["call_id"] is None
    assert len(res["requests"]) == 1
    row = res["requests"][0]
    assert row["client_id"] == "omp"
    assert row["model"] == "qwen3.8-flash-next"
    assert row["resolved_model"] == "qwen3.8-flash-next"
    assert row["prompt_tokens"] == 150
    assert row["cached_tokens"] == 50
    assert row["completion_tokens"] == 40
    assert row["tok_per_sec"] == 50.0
    assert row["call_id"] is None
    assert row["parent_call_id"] is None
    assert row["error"] is None


def test_call_id_sanitization_and_sql_injection_defense(monkeypatch: pytest.MonkeyPatch) -> None:
    """Invalid X-MyPAI-Call-Id / X-MyPAI-Parent-Call-Id values are dropped; SQLi is safely rejected."""
    assert sanitize_call_id("CL-0196abc_1.2:3") == "CL-0196abc_1.2:3"
    assert sanitize_call_id("  CL-valid  ") == "CL-valid"
    assert sanitize_call_id("") is None
    assert sanitize_call_id("a" * 128) == "a" * 128
    assert sanitize_call_id("a" * 129) is None
    assert sanitize_call_id("CL-1'; DROP TABLE request_events; --") is None
    assert sanitize_call_id("CL-bad space") is None
    assert sanitize_call_id("CL-ümlaut") is None
    assert sanitize_call_id("CL-slash/path") is None

    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", True)
    with TestClient(router_mod.app) as client:
        # 1. Valid call_id + parent_call_id persisted on POST & streaming requests
        r1 = client.post(
            "/v1/chat/completions",
            headers={
                CLIENT_ID_HEADER: "omp-call",
                CALL_ID_HEADER: "CL-parent-001",
            },
            json={"model": "chat", "messages": [{"role": "user", "content": "hello"}]},
        )
        assert r1.status_code == 200

        r2 = client.post(
            "/v1/chat/completions",
            headers={
                CLIENT_ID_HEADER: "board-planner",
                CALL_ID_HEADER: "CL-child-002",
                PARENT_CALL_ID_HEADER: "CL-parent-001",
            },
            json={
                "model": "chat",
                "stream": True,
                "messages": [{"role": "user", "content": "stream"}],
            },
        )
        assert r2.status_code == 200

        # 2. Malicious / oversized headers are silently dropped (stored as NULL, request still succeeds)
        r3 = client.post(
            "/v1/chat/completions",
            headers={
                CLIENT_ID_HEADER: "mypai",
                CALL_ID_HEADER: "CL-1; DROP TABLE request_events;--",
                PARENT_CALL_ID_HEADER: "x" * 200,
            },
            json={"model": "chat", "messages": [{"role": "user", "content": "sqli"}]},
        )
        assert r3.status_code == 200

        # 3. Query by exact call_id
        q1 = client.get("/v1/usage/requests", params={"call_id": "CL-child-002", "limit": 10})
        assert q1.status_code == 200
        body1 = q1.json()
        assert body1["call_id"] == "CL-child-002"
        assert len(body1["requests"]) == 1
        req = body1["requests"][0]
        expected_fields = {
            "id",
            "ts",
            "client_id",
            "service",
            "model",
            "resolved_model",
            "endpoint",
            "stream",
            "status_code",
            "duration_ms",
            "prompt_tokens",
            "cached_tokens",
            "completion_tokens",
            "tok_per_sec",
            "call_id",
            "parent_call_id",
            "error",
        }
        assert expected_fields.issubset(req.keys())
        assert req["client_id"] == "board-planner"
        assert req["resolved_model"] == "qwen3.8-flash-next"
        assert req["endpoint"] == "/v1/chat/completions"
        assert req["stream"] is True
        assert req["status_code"] == 200
        assert req["prompt_tokens"] == 100
        assert req["cached_tokens"] == 20
        assert req["completion_tokens"] == 50
        assert req["call_id"] == "CL-child-002"
        assert req["parent_call_id"] == "CL-parent-001"
        assert req["error"] is None

        # 4. include_children=true returns parent + child rows
        q_tree = client.get(
            "/v1/usage/requests",
            params={"call_id": "CL-parent-001", "include_children": "true", "limit": 50},
        )
        assert q_tree.status_code == 200
        assert {item["call_id"] for item in q_tree.json()["requests"]} == {
            "CL-parent-001",
            "CL-child-002",
        }

        # 5. Malformed call_id query parameter returns 400 and leaves DB intact
        q_bad = client.get(
            "/v1/usage/requests",
            params={"call_id": "CL-1' OR '1'='1"},
        )
        assert q_bad.status_code == 400
        assert q_bad.json()["requests"] == []

        # Verify all 3 requests still exist (nothing dropped) and r3 has NULL call_id
        q_all = client.get("/v1/usage/requests", params={"limit": 500})
        assert q_all.status_code == 200
        all_reqs = q_all.json()["requests"]
        assert len(all_reqs) == 3
        mypai_rows = [r for r in all_reqs if r["client_id"] == "mypai"]
        assert len(mypai_rows) == 1
        assert mypai_rows[0]["call_id"] is None
        assert mypai_rows[0]["parent_call_id"] is None


def test_usage_audit_endpoint_and_idle_dirty_checkpoint_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /v1/usage/audit reports unknown clients and error breakdowns; idle checkpoint is a no-op."""
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", True)

    # Seed realistic events directly via add_usage_record
    router_mod.add_usage_record(
        agent="unknown",
        service="chat",
        model="qwen3.8-flash-next",
        uncached_input=100,
        cached_input=0,
        cached_write=0,
        output=20,
        is_streaming=False,
        status_code=200,
        duration=0.5,
        endpoint="/v1/chat/completions",
    )
    router_mod.add_usage_record(
        agent="mypai",
        service="tiny",
        model="nanbeige4.3-3b",
        uncached_input=50,
        cached_input=10,
        cached_write=0,
        output=0,
        is_streaming=False,
        status_code=500,
        duration=1.2,
        call_id="CL-err-500",
        endpoint="/v1/chat/completions",
        error="HTTP 500 (backend_error)",
    )
    router_mod.add_usage_record(
        agent="board-planner",
        service="chat",
        model="qwen3.8-flash-next",
        uncached_input=200,
        cached_input=50,
        cached_write=0,
        output=0,
        is_streaming=True,
        status_code=502,
        duration=0.4,
        call_id="CL-err-502",
        endpoint="/v1/chat/completions",
        error="HTTP 502 (backend_unreachable)",
    )

    with TestClient(router_mod.app) as client:
        audit_resp = client.get("/v1/usage/audit")
        assert audit_resp.status_code == 200
        audit = audit_resp.json()
        assert audit["unknown_client_calls"] == 1
        assert audit["total_calls"] == 3
        assert audit["total_errors"] == 2
        assert audit["errors_by_status"] == {"500": 1, "502": 1}
        assert audit["errors_by_model"] == {
            "nanbeige4.3-3b": 1,
            "qwen3.8-flash-next": 1,
        }
        assert audit["errors_by_agent"] == {"mypai": 1, "board-planner": 1}
        assert len(audit["recent_errors"]) == 2
        assert {e["status_code"] for e in audit["recent_errors"]} == {500, 502}

        # Voices endpoint extracts X-Client-Id instead of recording 'unknown'
        rv = client.get("/v1/audio/voices", headers={CLIENT_ID_HEADER: "mypai"})
        assert rv.status_code in (200, 400)

    # Idle checkpoint guard: once flushed, check_and_save_usage(force=False) skips DB checkpointing
    router_mod.check_and_save_usage(force=True)
    assert router_mod._db_dirty is False

    called = False
    orig_get_db = router_mod.get_db_connection

    def _fail_if_called() -> sqlite3.Connection:
        nonlocal called
        called = True
        return orig_get_db()

    monkeypatch.setattr(router_mod, "get_db_connection", _fail_if_called)
    router_mod.check_and_save_usage(force=False)
    assert called is False


def test_models_hierarchy_payload_and_ui_parent_then_child_sorting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /v1/usage returns models_hierarchy matching parent totals; UI sorts parent then child."""
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", True)

    # Chat model across 3 agents
    router_mod.add_usage_record(
        agent="omp-call",
        service="chat",
        model="qwen3.8-flash-next",
        uncached_input=270,
        cached_input=940,
        cached_write=0,
        output=100,
        is_streaming=True,
        status_code=200,
        duration=2.0,
    )
    router_mod.add_usage_record(
        agent="omp-call",
        service="chat",
        model="qwen3.8-flash-next",
        uncached_input=130,
        cached_input=60,
        cached_write=0,
        output=100,
        is_streaming=True,
        status_code=200,
        duration=2.0,
    )
    router_mod.add_usage_record(
        agent="principal-chat",
        service="chat",
        model="qwen3.8-flash-next",
        uncached_input=180,
        cached_input=540,
        cached_write=0,
        output=60,
        is_streaming=False,
        status_code=500,
        duration=1.0,
    )

    # Tiny model across 2 agents
    router_mod.add_usage_record(
        agent="decision-judge",
        service="tiny",
        model="nanbeige4.3-3b",
        uncached_input=130,
        cached_input=110,
        cached_write=0,
        output=200,
        is_streaming=False,
        status_code=200,
        duration=1.0,
    )
    router_mod.add_usage_record(
        agent="dictation-cleanup",
        service="tiny",
        model="nanbeige4.3-3b",
        uncached_input=56,
        cached_input=42,
        cached_write=0,
        output=50,
        is_streaming=False,
        status_code=200,
        duration=0.5,
    )

    with TestClient(router_mod.app) as client:
        resp = client.get("/v1/usage?range=all")
        assert resp.status_code == 200
        data = resp.json()

        # Existing /v1/usage keys preserved intact
        for key in ("models", "agents", "services", "totals", "daily", "health"):
            assert key in data

        hierarchy = data["models_hierarchy"]
        assert isinstance(hierarchy, list)
        assert len(hierarchy) == 2

        # Default order: parent model with most calls first (chat: 3 calls > tiny: 2 calls)
        chat_grp = hierarchy[0]
        assert chat_grp["model"] == "qwen3.8-flash-next"
        assert chat_grp["calls"] == 3
        assert chat_grp["stream_calls"] == 2
        assert chat_grp["input_tokens"] == (270 + 940 + 130 + 60 + 180 + 540)
        assert chat_grp["cached_tokens"] == (940 + 60 + 540)
        assert chat_grp["output_tokens"] == 260
        assert chat_grp["error_calls"] == 1
        assert chat_grp["avg_tok_per_sec"] == round(260 / 5.0, 2)
        assert chat_grp["avg_duration_ms"] == int(round((5.0 * 1000.0) / 3))

        # Child agents within chat sorted by calls descending
        assert [a["agent"] for a in chat_grp["agents"]] == ["omp-call", "principal-chat"]
        assert sum(a["calls"] for a in chat_grp["agents"]) == chat_grp["calls"]
        assert sum(a["input_tokens"] for a in chat_grp["agents"]) == chat_grp["input_tokens"]
        assert sum(a["cached_tokens"] for a in chat_grp["agents"]) == chat_grp["cached_tokens"]
        assert sum(a["output_tokens"] for a in chat_grp["agents"]) == chat_grp["output_tokens"]
        assert sum(a["error_calls"] for a in chat_grp["agents"]) == chat_grp["error_calls"]

        # Verify router_ui.html JS sortModelsHierarchy function directly if node/bun is available
        html = client.get("/ui").text
        assert "searchInput" not in html
        assert "filterTable" not in html
        assert "MODEL / |_ AGENT" in html

        js_runtime = shutil.which("bun") or shutil.which("node")
        if js_runtime:
            start_idx = html.index("function compareHierarchyEntries(")
            end_idx = html.index("function updateSortIndicators()")
            js_snippet = html[start_idx:end_idx]
            driver = (
                js_snippet
                + "\n"
                + f"const data = {json.dumps(hierarchy)};\n"
                + "const byTps = sortModelsHierarchy(data, 'avg_tok_per_sec', 'desc');\n"
                + "const byErr = sortModelsHierarchy(data, 'error_calls', 'desc');\n"
                + "const byName = sortModelsHierarchy(data, 'name', 'asc');\n"
                + "console.log(JSON.stringify({\n"
                + "  tps_models: byTps.map(g => g.model),\n"
                + "  tps_chat_agents: byTps.find(g => g.model === 'qwen3.8-flash-next').agents.map(a => a.agent),\n"
                + "  err_models: byErr.map(g => g.model),\n"
                + "  err_chat_agents: byErr[0].agents.map(a => a.agent),\n"
                + "  name_models: byName.map(g => g.model),\n"
                + "}));\n"
            )
            run_js = subprocess.run(
                [js_runtime, "-e", driver], capture_output=True, text=True, check=True
            )
            out = json.loads(run_js.stdout)
            # nanbeige4.3-3b has avg_tok_per_sec = 250/1.5 = 166.67 > qwen3.8-flash-next 52.0
            assert out["tps_models"] == ["nanbeige4.3-3b", "qwen3.8-flash-next"]
            # Within chat: principal-chat (60 tok/s) > omp-call (50 tok/s)
            assert out["tps_chat_agents"] == ["principal-chat", "omp-call"]
            # By error_calls desc: chat (1) > tiny (0), and principal-chat (1) > omp-call (0)
            assert out["err_models"] == ["qwen3.8-flash-next", "nanbeige4.3-3b"]
            assert out["err_chat_agents"] == ["principal-chat", "omp-call"]
            # By name asc: nanbeige4.3-3b < qwen3.8-flash-next
            assert out["name_models"] == ["nanbeige4.3-3b", "qwen3.8-flash-next"]


@pytest.mark.asyncio
async def test_http_clients_router_headers_propagate_client_call_and_parent_ids() -> None:
    """build_router_headers and RouterClient propagate X-Client-Id, X-MyPAI-Call-Id, and X-MyPAI-Parent-Call-Id."""
    hdrs = build_router_headers(
        env={
            "MYPAI_ROUTER_CLIENT_ID": "dagu",
            "MYPAI_CALL_ID": "CL-leaf-1",
            "MYPAI_PARENT_CALL_ID": "CL-root-0",
        }
    )
    assert hdrs[CLIENT_ID_HEADER] == "dagu"
    assert hdrs[CALL_ID_HEADER] == "CL-leaf-1"
    assert hdrs[PARENT_CALL_ID_HEADER] == "CL-root-0"

    # Invalid call_id / parent_call_id values are dropped cleanly
    hdrs_bad = build_router_headers(
        client_id="mypai",
        call_id="bad id;drop",
        parent_call_id="z" * 150,
        env={},
    )
    assert hdrs_bad[CLIENT_ID_HEADER] == "mypai"
    assert CALL_ID_HEADER not in hdrs_bad
    assert PARENT_CALL_ID_HEADER not in hdrs_bad

    captured: dict[str, str] = {}

    def _handler(req: httpx.Request) -> httpx.Response:
        captured["client"] = req.headers.get("x-client-id", "")
        captured["call"] = req.headers.get("x-mypai-call-id", "")
        captured["parent"] = req.headers.get("x-mypai-parent-call-id", "")
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "ok"}}]},
            headers={RESOLVED_MODEL_HEADER: "qwen3.8-flash-next"},
        )

    async with RouterClient(
        base_url="http://mock:21080/v1",
        client_id="mypai",
        call_id="CL-call-a",
        parent_call_id="CL-parent-b",
        transport=httpx.MockTransport(_handler),
        env={},
    ) as rc:
        payload, resolved = await rc.chat_completions({"model": "chat", "messages": []})
        assert payload["choices"][0]["message"]["content"] == "ok"
        assert resolved == "qwen3.8-flash-next"

    assert captured == {"client": "mypai", "call": "CL-call-a", "parent": "CL-parent-b"}


def test_cli_wrappers_propagate_headers_and_rich_telemetry_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """llm_call, omp_call, agy_call, and agy_hook propagate headers & Phase 18/19 telemetry columns."""
    posts: list[dict[str, Any]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            posts.append(json.loads(self.rfile.read(length).decode("utf-8")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, format: str, *args: Any) -> None:
            del format, args

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        monkeypatch.delenv("MYPAI_TELEMETRY_DISABLE", raising=False)
        monkeypatch.setenv("PRINCIPAL_GATEWAY_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("MYPAI_GATEWAY_TOKEN", "tok-p18")
        monkeypatch.setenv("MYPAI_SESSION_TITLE", "Phase 18 Verification")

        # 1. llm-call --local forwards X-MyPAI-Parent-Call-Id and captures X-MyPAI-Resolved-Model
        seen_router_hdrs: dict[str, str] = {}

        def _router_handler(req: httpx.Request) -> httpx.Response:
            seen_router_hdrs["client"] = req.headers.get("x-client-id", "")
            seen_router_hdrs["call"] = req.headers.get("x-mypai-call-id", "")
            seen_router_hdrs["parent"] = req.headers.get("x-mypai-parent-call-id", "")
            return httpx.Response(
                200,
                json={
                    "model": "chat",
                    "choices": [{"message": {"role": "assistant", "content": "hi back"}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2},
                },
                headers={RESOLVED_MODEL_HEADER: "qwen3.8-flash-next"},
            )

        rc_llm = llm_call.main(
            [
                "--local",
                "--client-id",
                "dagu",
                "--parent-call-id",
                "CL-parent-llm",
                "say hi",
            ],
            http_client=httpx.Client(transport=httpx.MockTransport(_router_handler)),
        )
        assert rc_llm == 0
        capsys.readouterr()
        assert seen_router_hdrs["client"] == "dagu"
        assert seen_router_hdrs["call"].startswith("CL-")
        assert seen_router_hdrs["parent"] == "CL-parent-llm"

        llm_done = [p for p in posts if p.get("runner") == "llm-call" and p.get("status") == "done"]
        assert len(llm_done) == 1
        v_llm = TurnTelemetryUpsertRequest.model_validate(llm_done[0])
        assert v_llm.resolved_model == "qwen3.8-flash-next"
        assert v_llm.harness_call == "llm-call --local --role chat"
        assert v_llm.title == "Phase 18 Verification"
        assert v_llm.session_size_bytes == len(b"hi back")

        # 2. omp-call --local --workflow exports MYPAI_CALL_ID + MYPAI_ROUTER_CLIENT_ID + rich telemetry
        home = tmp_path / "home"
        agent_dir = home / ".omp" / "agent"
        agent_dir.mkdir(parents=True, exist_ok=True)
        (agent_dir / "config.yml").write_text("memory:\n  backend: off\n", encoding="utf-8")
        fake_omp = tmp_path / "fake-omp"
        fake_omp.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_omp.chmod(0o755)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("SANDBOX_NAME", "mypai")
        monkeypatch.setenv("PI_OMP_PATH", str(fake_omp))
        monkeypatch.delenv("MYPAI_ROUTER_CLIENT_ID", raising=False)

        omp_env: dict[str, str] = {}

        def _fake_omp_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            omp_env.update(kwargs["env"])
            out = json.dumps(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "model": "qwen3.8-flash-next",
                        "content": [{"type": "text", "text": "omp ok"}],
                        "usage": {"input": 20, "cacheRead": 5, "output": 4},
                    },
                }
            )
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=out + "\n", stderr="")

        monkeypatch.setattr(subprocess, "run", _fake_omp_run)
        rc_omp = omp_call.main(["--local", "--workflow", "--name", "worker-alpha", "ping"])
        assert rc_omp == 0
        capsys.readouterr()
        assert omp_env["MYPAI_ROUTER_CLIENT_ID"] == "omp"
        assert omp_env["MYPAI_CALL_ID"].startswith("CL-")
        assert omp_env["MYPAI_PARENT_CALL_ID"] == omp_env["MYPAI_CALL_ID"]

        omp_done = [p for p in posts if p.get("runner") == "omp-call" and p.get("status") == "done"]
        assert len(omp_done) == 1
        v_omp = TurnTelemetryUpsertRequest.model_validate(omp_done[0])
        assert v_omp.title == "worker-alpha"
        assert v_omp.harness_call == "omp-call --local --workflow"
        assert v_omp.resolved_model == "qwen3.8-flash-next"
        assert v_omp.session_size_bytes is not None and v_omp.session_size_bytes > 0

        # 3. agy-call --workflow defaults MYPAI_ROUTER_CLIENT_ID=agy + rich telemetry
        fake_agy = tmp_path / "fake-agy"
        fake_agy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_agy.chmod(0o755)
        monkeypatch.setenv("PI_AGY_PATH", str(fake_agy))
        agy_env: dict[str, str] = {}

        def _fake_agy_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            agy_env.update(kwargs["env"])
            out = json.dumps(
                {
                    "event": "result",
                    "result": {
                        "response": "agy ok",
                        "model": "gemini-pro",
                        "usage": {
                            "input_tokens": 30,
                            "cached_input_tokens": 10,
                            "output_tokens": 8,
                        },
                    },
                }
            )
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=out + "\n", stderr="")

        monkeypatch.setattr(subprocess, "run", _fake_agy_run)
        rc_agy = agy_call.main(["--workflow", "plan"])
        assert rc_agy == 0
        capsys.readouterr()
        assert agy_env["MYPAI_ROUTER_CLIENT_ID"] == "agy"
        assert agy_env["MYPAI_CALL_ID"].startswith("CL-")

        agy_done = [p for p in posts if p.get("runner") == "agy-call" and p.get("status") == "done"]
        assert len(agy_done) == 1
        v_agy = TurnTelemetryUpsertRequest.model_validate(agy_done[0])
        assert v_agy.harness_call == "agy-call --workflow"
        assert v_agy.resolved_model == "gemini-pro"
        assert v_agy.session_size_bytes is not None and v_agy.session_size_bytes > 0

        # 4. agy_hook populates resolved_model, harness_call, session_size_bytes, cost_usd, title
        tx_path = (
            tmp_path
            / "agy-data"
            / "brain"
            / SAMPLE_UUID
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )
        tx_path.parent.mkdir(parents=True, exist_ok=True)
        tx_content = (
            json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 500,
                    "cache_read_tokens": 100,
                    "output_tokens": 80,
                    "cost_usd": 0.0125,
                    "created_at": "2026-12-24T12:00:00Z",
                    "content": "PRIVATE_TEXT_MUST_NEVER_LEAK",
                }
            )
            + "\n"
        )
        tx_path.write_text(tx_content, encoding="utf-8")

        captured_hook: list[dict[str, Any]] = []
        rc_hook = agy_hook.run_hook(
            environ={
                "MYPAI_GATEWAY_TOKEN": "tok-hook",
                "ANTIGRAVITY_CONVERSATION_ID": SAMPLE_UUID,
                "ANTIGRAVITY_APP_DATA_DIR": str(tmp_path / "agy-data"),
                "ANTIGRAVITY_CONVERSATION_TITLE": "Phase 18 T2",
            },
            stdin=io.StringIO(json.dumps({"hook_event_name": "Stop"})),
            post_fn=lambda _u, payload, _t, _to: captured_hook.append(dict(payload)) or True,
        )
        assert rc_hook == 0
        assert len(captured_hook) == 2
        hook_payload = captured_hook[0]
        child_payload = captured_hook[1]
        assert hook_payload["parent_call_id"] is None
        assert hook_payload["root_session_class"] == "interactive-terminal"
        assert child_payload["parent_call_id"] == hook_payload["call_id"]
        assert child_payload["call_id"] == f"{hook_payload['call_id']}-t1"
        assert "PRIVATE_TEXT_MUST_NEVER_LEAK" not in json.dumps(captured_hook)
        v_hook = TurnTelemetryUpsertRequest.model_validate(hook_payload)
        assert v_hook.resolved_model == "gemini-4-neon-high"
        assert v_hook.harness_call == "agy:interactive"
        assert v_hook.title == "Phase 18 T2"
        assert v_hook.session_size_bytes == len(tx_content.encode("utf-8"))
        assert v_hook.cost_usd == pytest.approx(0.0125)
    finally:
        server.shutdown()
        server.server_close()
