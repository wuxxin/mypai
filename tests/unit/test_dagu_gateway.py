"""Unit tests for Phase 3 DaguWorkflowTrigger, /workflow UX, and bidirectional approval callbacks."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from mypai.gateway.config import GatewayConfig
from mypai.gateway.media import StagedAttachment
from mypai.gateway.workflow import DaguWorkflowTrigger, parse_dagu_callback_url
from mypai.mcp.workflow import DaguMcpProxy


def test_parse_dagu_callback_url() -> None:
    assert parse_dagu_callback_url("dagu://daily-digest/run-123/request_approval") == (
        "daily-digest",
        "run-123",
        "request_approval",
    )
    assert parse_dagu_callback_url("dagu://my%20dag/run%2F1/step%202") == (
        "my dag",
        "run/1",
        "step 2",
    )
    assert parse_dagu_callback_url("http://127.0.0.1:9999/cb") is None
    assert parse_dagu_callback_url("dagu://missing-step/run-123") is None
    assert parse_dagu_callback_url("dagu:///run-123/step") is None


@pytest.mark.asyncio
async def test_dagu_list_trigger_status_and_resolve_step() -> None:
    seen: list[tuple[str, str, str | None, dict[str, Any] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        seen.append((request.method, request.url.path, request.headers.get("authorization"), body))

        if request.method == "GET" and request.url.path == "/api/v1/dags":
            return httpx.Response(
                200,
                json={
                    "dags": [
                        {
                            "fileName": "weekly-review",
                            "dag": {
                                "name": "weekly-review",
                                "description": "Weekly LifeOS review",
                            },
                            "latestDAGRun": {"statusLabel": "succeeded"},
                            "suspended": False,
                        },
                        {
                            "fileName": "daily-digest",
                            "dag": {"name": "daily-digest", "description": "Daily LifeOS digest"},
                            "suspended": True,
                        },
                    ]
                },
            )

        if (
            request.method == "POST"
            and request.url.path == "/api/v1/dags/multimodal-ingest/enqueue"
        ):
            return httpx.Response(200, json={"dagRunId": "019dagu-run-42"})

        if request.method == "POST" and request.url.path == "/api/v1/dags/missing/enqueue":
            return httpx.Response(404, json={"message": "not found"})

        if request.method == "GET" and request.url.path == "/api/v1/dag-runs":
            return httpx.Response(
                200,
                json={
                    "dagRuns": [
                        {
                            "name": "weekly-review",
                            "dagRunId": "run-wait-1",
                            "statusLabel": "waiting",
                        },
                        {
                            "name": "multimodal-ingest",
                            "dagRunId": "run-go-2",
                            "statusLabel": "running",
                        },
                        {
                            "name": "daily-digest",
                            "dagRunId": "run-done-3",
                            "statusLabel": "succeeded",
                        },
                    ]
                },
            )

        if request.method == "POST" and request.url.path.endswith("/steps/gate/approve"):
            return httpx.Response(200, json={"resumed": True})

        if request.method == "POST" and request.url.path.endswith("/steps/gate/reject"):
            return httpx.Response(200, json={"rejected": True})

        if request.method == "POST" and request.url.path.endswith("/steps/already_done/approve"):
            return httpx.Response(400, json={"message": "step is not in Waiting status"})

        return httpx.Response(
            500, json={"message": f"unhandled {request.method} {request.url.path}"}
        )

    cfg = GatewayConfig(
        dagu_base_url="http://127.0.0.1:22080",
        dagu_auth_user="mypai",
        dagu_auth_password="secret-dagu-password",
    )
    expected_auth = "Basic " + base64.b64encode(b"mypai:secret-dagu-password").decode("ascii")
    client = httpx.AsyncClient(
        base_url=cfg.dagu_base_url,
        auth=httpx.BasicAuth(cfg.dagu_auth_user, cfg.dagu_auth_password),
        transport=httpx.MockTransport(handler),
    )
    dagu = DaguWorkflowTrigger(cfg, client=client)

    try:
        listed = await dagu.list_workflows()
        assert "⚡ **Workflows** · 2" in listed
        assert "`weekly-review` [succeeded]" in listed
        assert "`daily-digest` (suspended)" in listed

        att = StagedAttachment(
            id="AT-01945a2b-1111-7aaa-8bbb-00000011affe",
            channel="messenger",
            envelope_ts=123456,
            file_path=Path("/home/wuxxin/agent-shared/inbox/signal/123_voice.ogg"),
            mime_type="audio/ogg",
            size_bytes=2048,
        )
        triggered = await dagu.trigger("multimodal-ingest", "MODE=summary", attachments=[att])
        assert "019dagu-run-42" in triggered
        assert "INPUT_FILE=/home/wuxxin/agent-shared/inbox/signal/123_voice.ogg" in triggered
        assert "MODE=summary" in triggered

        not_found = await dagu.trigger("missing")
        assert "Not found" in not_found

        active = await dagu.active_runs()
        assert len(active) == 2
        assert active[0] == {"name": "weekly-review", "dagRunId": "run-wait-1", "status": "waiting"}
        assert active[1] == {
            "name": "multimodal-ingest",
            "dagRunId": "run-go-2",
            "status": "running",
        }

        assert await dagu.resolve_step(
            "weekly-review", "run-wait-1", "gate", decision="approved", note="ship it"
        )
        assert await dagu.resolve_step(
            "weekly-review", "run-wait-1", "gate", decision="denied", note="needs tests"
        )
        assert await dagu.resolve_step(
            "weekly-review", "run-wait-1", "already_done", decision="approved"
        )

        # Verify HTTP Basic Auth header was sent on every call and request bodies match Dagu v2 OpenAPI
        assert all(auth == expected_auth for _, _, auth, _ in seen)
        approve_call = next(b for _, p, _, b in seen if p.endswith("/steps/gate/approve"))
        assert approve_call == {"inputs": {"note": "ship it"}}
        reject_call = next(b for _, p, _, b in seen if p.endswith("/steps/gate/reject"))
        assert reject_call == {"reason": "needs tests"}
    finally:
        await client.aclose()


def test_dagu_mcp_proxy_json_sse_session_and_auth() -> None:
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        payload = json.loads(request.content.decode("utf-8"))
        method = payload.get("method")
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json", "Mcp-Session-Id": "sess-42"},
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"protocolVersion": "2026-07-28"},
                },
            )
        if method == "tools/list":
            sse = (
                'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"tools":['
                '{"name":"dagu_read"},{"name":"dagu_watch"}]}}\n\n'
            )
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                text=sse,
            )
        return httpx.Response(202)

    client = httpx.Client(
        auth=httpx.BasicAuth("mypai", "pw123"),
        transport=httpx.MockTransport(handler),
    )
    proxy = DaguMcpProxy(
        "http://127.0.0.1:22080/mcp", username="mypai", password="pw123", client=client
    )
    try:
        out1 = proxy.forward_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}))
        assert len(out1) == 1
        assert json.loads(out1[0])["result"]["protocolVersion"] == "2026-07-28"

        out2 = proxy.forward_line(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
        assert len(out2) == 1
        tools = json.loads(out2[0])["result"]["tools"]
        assert [t["name"] for t in tools] == ["dagu_read", "dagu_watch"]
        assert "Example:" in tools[0]["description"]
        assert "waitTimeoutSeconds" in tools[1]["description"]
        assert seen_headers[1].get("mcp-session-id") == "sess-42"

        # Default proxy timeout accommodates max dagu_watch waitTimeoutSeconds (300 s)
        default_proxy = DaguMcpProxy("http://127.0.0.1:22080/mcp")
        try:
            assert (default_proxy._client.timeout.read or 0.0) >= 300.0
        finally:
            default_proxy.close()

        out3 = proxy.forward_line(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
        )
        assert out3 == []
    finally:
        client.close()


def test_dagu_mcp_proxy_recovers_from_404_stale_session() -> None:
    calls: list[tuple[str, str | None]] = []
    session_counter = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        method = str(payload.get("method") or "")
        sid = request.headers.get("mcp-session-id")
        calls.append((method, sid))
        if method == "initialize":
            session_counter["n"] += 1
            return httpx.Response(
                200,
                headers={
                    "Content-Type": "application/json",
                    "Mcp-Session-Id": f"sess-{session_counter['n']}",
                },
                json={"jsonrpc": "2.0", "id": payload["id"], "result": {"ok": True}},
            )
        if method == "tools/list":
            if sid == "sess-1":
                return httpx.Response(404, text="session not found")
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={"jsonrpc": "2.0", "id": payload["id"], "result": {"tools": []}},
            )
        return httpx.Response(202)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    proxy = DaguMcpProxy("http://127.0.0.1:22080/mcp", client=client)
    try:
        proxy.forward_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}))
        out = proxy.forward_line(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
        assert len(out) == 1
        assert json.loads(out[0])["result"] == {"tools": []}
        assert ("tools/list", "sess-1") in calls
        assert ("tools/list", "sess-2") in calls
    finally:
        client.close()


def test_dagu_shell_helpers(tmp_path: Any) -> None:
    import os
    import subprocess
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[2]
    bin_dir = repo_root / "bin"
    tmp = Path(tmp_path)

    # 1. Mock real omp -> verify omp-call --local --workflow extracts final assistant text + writes trace
    fake_omp = tmp / "fake-omp"
    fake_omp.write_text(
        "#!/usr/bin/env bash\n"
        'printf \'%s\\n\' \'{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"Spec ready!"}]}}\'\n',
        encoding="utf-8",
    )
    fake_omp.chmod(0o755)
    omp_agent_dir = tmp / ".omp" / "agent"
    omp_agent_dir.mkdir(parents=True, exist_ok=True)
    (omp_agent_dir / "config.yml").write_text("memory:\n  backend: local\n", encoding="utf-8")
    trace = tmp / "trace.jsonl"
    env = {**os.environ, "HOME": str(tmp), "SANDBOX_NAME": "mypai", "PI_OMP_PATH": str(fake_omp)}
    res_omp = subprocess.run(
        [
            str(bin_dir / "omp-call"),
            "--local",
            "--workflow",
            "--cwd",
            str(tmp),
            "--trace",
            str(trace),
            "--fallback",
            "fb",
            "hello",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    assert res_omp.stdout.strip() == "Spec ready!"
    assert "Spec ready!" in trace.read_text(encoding="utf-8")

    # 2. Mock real agy -> verify agy-call --workflow extracts .result.response cleanly
    fake_agy = tmp / "fake-agy"
    fake_agy.write_text(
        "#!/usr/bin/env bash\n"
        'printf \'%s\\n\' \'{"event":"init"}\' \'{"event":"result","result":{"status":"SUCCESS","response":"Cloud OK"}}\'\n',
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    res_agy = subprocess.run(
        [str(bin_dir / "agy-call"), "--workflow", "--timeout", "2m", "--fallback", "fb", "go"],
        capture_output=True,
        text=True,
        env={**os.environ, "SANDBOX_NAME": "mypai", "PI_AGY_PATH": str(fake_agy)},
        check=True,
    )
    assert res_agy.stdout.strip() == "Cloud OK"

    # 3. Retired workflow-{approval,inform} deleted; principal-{approval,inform} --from-dagu replace them
    assert not (bin_dir / "workflow-approval").exists()
    assert not (bin_dir / "workflow-inform").exists()
    assert (bin_dir / "principal-approval").is_file()
    assert (bin_dir / "principal-inform").is_file()


def test_dagu_dags_use_unified_informs_and_wrappers(tmp_path: Path) -> None:
    """All 23 Dagu DAGs use unified wrappers with zero raw HTTP/port literals and pass dagu validate."""
    import shutil
    import subprocess

    import yaml

    repo_root = Path(__file__).resolve().parents[2]
    dagu_dir = repo_root / "workflows" / "dagu"
    dags_dir = dagu_dir / "dags"
    assert not (dags_dir / "hybrid-coding.yaml").exists()
    assert not (dags_dir / "work-board-pipeline.yaml").exists()
    dag_files = sorted(dags_dir.glob("*.yaml"))
    assert len(dag_files) == 23

    retired = (
        "/v1/notifications",
        "/v1/conversations/start",
        "workflow-notify",
        "principal-notify",
        "workflow-inform",
        "workflow-approval",
        "llm-judge",
        "curl ",
        "http ",
        "jq ",
        ":21080",
        ":22085",
    )
    for dag in dag_files:
        text = dag.read_text(encoding="utf-8")
        for needle in retired:
            assert needle not in text, f"Retired '{needle}' found in {dag.name}"
        # Keep bin/omp-call & bin/llm-call as sole canonical runners (no competing harness.run)
        assert "harness.run" not in text, f"Competing harness.run found in {dag.name}"
        # Clean for upcoming Dagu v2.32.0 projects -> namespaces rename
        assert "/api/v2/projects" not in text, f"Legacy projects API found in {dag.name}"

    assay_doc = yaml.safe_load((dags_dir / "assay-evals.yaml").read_text(encoding="utf-8"))
    assert "handler_on" not in assay_doc  # inherits base.yaml failure handler
    assay_steps = {s["name"]: s for s in assay_doc.get("steps") or []}
    assert '"no_latest":true' in (
        (assay_steps["assay_evals"].get("fail_on") or {}).get("output") or []
    )

    for seed_dag in (
        "weekly-review.yaml",
        "monthly-review.yaml",
    ):
        text = (dags_dir / seed_dag).read_text(encoding="utf-8")
        assert "principal-inform --from-dagu" in text
        assert "--conversation-seed" in text

    # Phase 19 replaces retired static daily-digest with conversational morning-brief & evening-review
    assert not (dags_dir / "daily-digest.yaml").exists()
    assert not (dags_dir / "morning-review.yaml").exists()
    mb_text = (dags_dir / "morning-brief.yaml").read_text(encoding="utf-8")
    assert "board-stage list-ideas" in mb_text
    assert "local-pim recap" in mb_text
    assert (dags_dir / "evening-review.yaml").is_file()

    # lifeos-memory-consolidation harvests 24h gateway signals BEFORE synthesize_learning_patterns
    mc_doc = yaml.safe_load(
        (dags_dir / "lifeos-memory-consolidation.yaml").read_text(encoding="utf-8")
    )
    mc_steps = {s["name"]: s for s in mc_doc.get("steps") or []}
    assert "harvest_gateway_signals" in mc_steps
    assert "lifeos-signal-harvest" in (mc_steps["harvest_gateway_signals"].get("run") or "")
    assert "harvest_gateway_signals" in (
        mc_steps["synthesize_learning_patterns"].get("depends") or []
    )

    # All 8 Work Board stage DAGs enforce preconditions, guard_ready, quiet board-stage complete (no alert spam)
    stage_dags = {
        "intake-local.yaml": ("intake-local", True),
        "plan-local.yaml": ("exec-local", True),
        "build-local.yaml": ("exec-local", True),
        "verify-local.yaml": ("exec-local", True),
        "plan-cloud.yaml": ("plan-cloud", False),
        "build-cloud.yaml": ("build-cloud", False),
        "verify-cloud.yaml": ("verify-cloud", False),
        "ship-serial.yaml": ("ship-serial", True),
    }
    for fname, (expected_queue, expects_worker_selector) in stage_dags.items():
        doc = yaml.safe_load((dags_dir / fname).read_text(encoding="utf-8"))
        assert doc.get("queue") == expected_queue, f"{fname} queue mismatch"
        assert doc.get("preconditions"), f"{fname} must define preconditions"
        if expects_worker_selector:
            assert doc.get("worker_selector"), f"{fname} must set worker_selector"
        else:
            assert not doc.get("worker_selector"), (
                f"{fname} must run on coordinator without worker_selector"
            )
        steps = doc.get("steps") or []
        assert steps[0]["name"] == "guard_ready"
        assert "board-stage authorize" in (steps[0].get("run") or "")
        assert "board-stage complete" in (steps[-1].get("run") or "")
        assert "--outcome ok" in (steps[-1].get("run") or "")
        failure_run = ((doc.get("handler_on") or {}).get("failure") or {}).get("run") or ""
        assert "board-stage complete" in failure_run and "--outcome fail" in failure_run
        assert "--tier alert" not in failure_run
        assert "principal-inform" not in failure_run
        assert "DAG_FAILED_STEPS" in failure_run

    mm_text = (dags_dir / "multimodal-ingest.yaml").read_text(encoding="utf-8")
    assert "principal-inform --from-dagu" in mm_text
    assert "local-media transcribe" in mm_text
    assert "local-media extract" in mm_text
    assert "llm-call --local" in mm_text
    assert "local-media briefing" in mm_text

    cfg = yaml.safe_load((dagu_dir / "config.yaml").read_text(encoding="utf-8"))
    assert cfg.get("experimental_connections") is False
    queues = {
        q["name"]: q["max_concurrency"] for q in (cfg.get("queues") or {}).get("config") or []
    }
    assert queues == {
        "cron-local": 2,
        "intake-local": 1,
        "exec-local": 1,
        "plan-cloud": 3,
        "build-cloud": 3,
        "verify-cloud": 3,
        "ship-serial": 1,
    }
    base = yaml.safe_load((dagu_dir / "base.yaml").read_text(encoding="utf-8"))
    assert "defaults" in base
    assert {"MYPAI_ROUTER_CLIENT_ID": "dagu"} in (base.get("env") or [])
    base_fail_run = ((base.get("handler_on") or {}).get("failure") or {}).get("run") or ""
    assert "principal-inform --from-dagu" in base_fail_run
    assert "DAG_FAILED_STEPS" in base_fail_run

    dagu_bin = shutil.which("dagu")
    if dagu_bin:
        raw_cfg = (dagu_dir / "config.yaml").read_text(encoding="utf-8")
        tmp_cfg = tmp_path / "dagu-validate.yaml"
        tmp_cfg.write_text(
            raw_cfg.replace("~/.config/dagu/base.yaml", str(dagu_dir / "base.yaml")).replace(
                "~/.config/dagu/dags", str(dags_dir)
            ),
            encoding="utf-8",
        )
        res = subprocess.run(
            [dagu_bin, "validate", "-c", str(tmp_cfg), str(dags_dir)],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, f"dagu validate failed:\n{res.stdout}\n{res.stderr}"


def test_dagu_reverse_proxy_rejects_bearer_and_sanitizes_headers() -> None:
    """DaguReverseProxy (/dagu/*) is strictly UI-cookie Principal backhatch and strips forwarding headers."""
    import asyncio

    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient

    from mypai.gateway.dagu_proxy import DaguReverseProxy
    from mypai.gateway.ui_auth import UiAuthManager

    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True, "path": request.url.path})

    cfg = GatewayConfig(
        ui_password="ui-secret-password",
        dagu_base_url="http://127.0.0.1:22080/dagu",
        dagu_auth_user="mypai",
        dagu_auth_password="dagu-server-secret",
    )
    ui_auth = UiAuthManager(db=object(), ui_password=cfg.ui_password)
    proxy = DaguReverseProxy(cfg, ui_auth, transport=httpx.MockTransport(handler))
    app = Starlette(
        routes=[
            Route("/dagu", proxy.handle, methods=["GET", "POST"]),
            Route("/dagu/{path:path}", proxy.handle, methods=["GET", "POST"]),
        ]
    )
    client = TestClient(app)

    # Bearer token rejected with 401 (no redirect)
    assert (
        client.get(
            "/dagu/api/v1/dags",
            headers={"Authorization": "Bearer any-role-token", "Accept": "text/html"},
            follow_redirects=False,
        ).status_code
        == 401
    )
    assert len(captured) == 0

    raw_cookie, _ = asyncio.run(ui_auth.create_session(auth_method="password"))
    client.cookies.set(ui_auth.cookie_name, raw_cookie)

    # Even with a valid cookie, Bearer header is strictly rejected with 401
    assert (
        client.get(
            "/dagu/api/v1/dags",
            headers={"Authorization": "Bearer any-role-token"},
        ).status_code
        == 401
    )
    assert len(captured) == 0

    # Valid UI cookie succeeds, strips X-Forwarded-For/Cookie, forces Host & Basic Auth
    resp = client.get(
        "/dagu/api/v1/dags",
        headers={"X-Forwarded-For": "198.51.100.1", "X-Real-IP": "198.51.100.1"},
    )
    assert resp.status_code == 200
    assert len(captured) == 1
    req = captured[0]
    expected_basic = "Basic " + base64.b64encode(b"mypai:dagu-server-secret").decode("ascii")
    assert req.headers["authorization"] == expected_basic
    assert req.headers["host"] == "127.0.0.1:22080"
    assert "x-forwarded-for" not in req.headers
    assert "x-real-ip" not in req.headers
    assert "cookie" not in req.headers
