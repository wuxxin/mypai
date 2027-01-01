"""Hermetic unit tests for Milestone 22 Wave 1 Track B (Call-Tree Telemetry, ROI, Anomalies & Zero-Polling)."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import pytest
from starlette.testclient import TestClient

from mypai.cli import agy_hook
from mypai.gateway.api import create_http_app
from mypai.gateway.config import GatewayConfig, NamedSessionConfig, TelemetryConfig
from mypai.gateway.overview import _dedupe_canonical_turns
from mypai.gateway.routes import telemetry as telemetry_routes_mod
from mypai.gateway.rpc_session_base import (
    BaseRpcSession,
    get_current_parent_call_id,
    parent_call_scope,
    sanitize_context_breakdown,
)
from mypai.gateway.telemetry import (
    ROOT_SESSION_CLASSES,
    compute_hook_guard_roi,
    detect_weekly_anomalies,
    infer_root_session_class,
)
from mypai.gateway.ui_auth import UiAuthManager
from mypai.rpc.process import OmpRpcProcess

REPO_ROOT = Path(__file__).resolve().parents[2]
SAMPLE_CID = "ba576d94-58e8-4dcf-83dd-808dcc700ddb"


class _StubChannel:
    name = "signal"
    sse_connected = True


class _StubApprovals:
    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return []


class _CallTreeStubDb:
    """In-memory stub supporting principal_turn_telemetry, recursive tree queries, weekly rollups, and UI sessions."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.weekly_telemetry_rows: list[dict[str, Any]] = []
        self.weekly_activity_rows: list[dict[str, Any]] = []
        self.ui_sessions: dict[str, dict[str, Any]] = {}
        self.tree_queries: list[tuple[str, int]] = []

    async def upsert_turn_telemetry(self, **kwargs: Any) -> dict[str, Any]:
        call_id = str(kwargs["call_id"])
        now = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
        existing = self.rows.get(call_id)
        if existing is None:
            row = {
                "call_id": call_id,
                "parent_call_id": kwargs.get("parent_call_id"),
                "root_session_class": kwargs.get("root_session_class"),
                "source": kwargs["source"],
                "caller_type": kwargs.get("caller_type"),
                "client_id": kwargs.get("client_id"),
                "lane": kwargs.get("lane"),
                "runner": kwargs.get("runner"),
                "model": kwargs.get("model"),
                "resolved_model": kwargs.get("resolved_model"),
                "session_id": kwargs.get("session_id"),
                "title": kwargs.get("title"),
                "harness_call": kwargs.get("harness_call"),
                "session_size_bytes": kwargs.get("session_size_bytes"),
                "status": kwargs.get("status", "running"),
                "input_tokens": kwargs.get("input_tokens"),
                "cached_input_tokens": kwargs.get("cached_input_tokens"),
                "output_tokens": kwargs.get("output_tokens"),
                "cost_usd": kwargs.get("cost_usd"),
                "duration_ms": kwargs.get("duration_ms"),
                "error_summary": kwargs.get("error_summary"),
                "metadata": dict(kwargs.get("metadata") or {}),
                "started_at": kwargs.get("started_at") or now,
                "finished_at": kwargs.get("finished_at"),
            }
            self.rows[call_id] = row
            return dict(row)
        merged = dict(existing)
        for key in (
            "parent_call_id",
            "root_session_class",
            "source",
            "caller_type",
            "client_id",
            "lane",
            "runner",
            "model",
            "resolved_model",
            "session_id",
            "title",
            "harness_call",
            "session_size_bytes",
            "status",
            "input_tokens",
            "cached_input_tokens",
            "output_tokens",
            "cost_usd",
            "duration_ms",
            "error_summary",
            "finished_at",
        ):
            val = kwargs.get(key)
            if val is not None:
                merged[key] = val
        merged["metadata"] = {**existing.get("metadata", {}), **(kwargs.get("metadata") or {})}
        self.rows[call_id] = merged
        return dict(merged)

    async def list_turn_telemetry(
        self,
        *,
        limit: int = 50,
        source: str | None = None,
        parent_call_id: str | None = None,
        root_session_class: str | None = None,
        since: datetime | None = None,
    ) -> list[dict[str, Any]]:
        items = list(self.rows.values())
        if source:
            items = [r for r in items if r["source"] == source]
        if parent_call_id:
            items = [r for r in items if r.get("parent_call_id") == parent_call_id]
        if root_session_class:
            items = [r for r in items if r.get("root_session_class") == root_session_class]
        if since is not None:
            items = [r for r in items if r["started_at"] >= since]
        items.sort(key=lambda r: r["started_at"], reverse=True)
        return [dict(r) for r in items[:limit]]

    async def get_turn_telemetry_tree(
        self,
        root_call_id: str,
        *,
        max_depth: int = 16,
    ) -> list[dict[str, Any]]:
        self.tree_queries.append((root_call_id, max_depth))
        root = self.rows.get(root_call_id)
        if root is None:
            return []
        out: list[dict[str, Any]] = []
        visited = {root_call_id}
        queue: list[tuple[dict[str, Any], int]] = [(root, 0)]
        while queue:
            cur, depth = queue.pop(0)
            out.append({**cur, "depth": depth})
            if depth >= max_depth:
                continue
            children = [r for r in self.rows.values() if r.get("parent_call_id") == cur["call_id"]]
            children.sort(key=lambda r: (r["started_at"], r["call_id"]))
            for child in children:
                cid = child["call_id"]
                if cid not in visited:
                    visited.add(cid)
                    queue.append((child, depth + 1))
        return out

    async def list_weekly_telemetry_rollups(self, *, weeks: int = 12) -> list[dict[str, Any]]:
        del weeks
        return list(self.weekly_telemetry_rows)

    async def list_weekly_activity_rollups(self, *, weeks: int = 12) -> list[dict[str, Any]]:
        del weeks
        return list(self.weekly_activity_rows)

    async def create_ui_session(
        self,
        *,
        session_hash: str,
        csrf_token: str,
        pw_fingerprint: str,
        auth_method: str,
        expires_at: Any,
    ) -> None:
        self.ui_sessions[session_hash] = {
            "session_hash": session_hash,
            "csrf_token": csrf_token,
            "pw_fingerprint": pw_fingerprint,
            "auth_method": auth_method,
            "expires_at": expires_at,
        }

    async def get_ui_session(self, session_hash: str) -> dict[str, Any] | None:
        return self.ui_sessions.get(session_hash)

    async def delete_ui_session(self, session_hash: str) -> None:
        self.ui_sessions.pop(session_hash, None)


class _DummyRpcSession(BaseRpcSession):
    def _handle_rpc_frame(self, frame: dict[str, Any]) -> None:
        self._observe_frame_durable_telemetry(frame)

    def _on_unexpected_exit(self, rc: int | None, prev_state: str) -> None:
        return None

    async def close_session(self, reason: str = "manual") -> dict[str, Any]:
        await self._abort_active_turn_before_close(reason=reason, current_text="")
        return {"closed": True}


def test_mandatory_legacy_deletions_recent_turns_and_overview_fuzz() -> None:
    """Verify OmpRpcProcess.recent_turns and overview.py ±5s merge fuzz are completely deleted."""
    import mypai.gateway.overview as overview_mod

    spec = NamedSessionConfig(name="principal-chat", kind="chat", cwd=Path("/tmp"))
    rpc = OmpRpcProcess(spec)
    assert not hasattr(rpc, "recent_turns")
    rpc.begin_turn_telemetry(req_id="req-1", call_id="CL-test-1")
    assert len(rpc.telemetry_snapshot()) == 1
    rpc._finish_turn_telemetry("completed")
    assert rpc.telemetry_snapshot() == []

    assert not hasattr(overview_mod, "_merge_unified_turns")
    assert not hasattr(overview_mod, "_normalize_unpersisted_rpc_turn")
    deduped = _dedupe_canonical_turns(
        [
            {"call_id": "CL-a", "started_at": "2026-12-31T10:00:00Z"},
            {"call_id": "CL-a", "started_at": "2026-12-31T10:00:00Z"},
            {"call_id": "CL-b", "started_at": "2026-12-31T10:00:01Z"},
        ]
    )
    assert [d["call_id"] for d in deduped] == ["CL-b", "CL-a"]


def test_four_canonical_root_session_classes_inference() -> None:
    assert ROOT_SESSION_CLASSES == (
        "interactive-terminal",
        "workflow",
        "chat",
        "realtime-audio",
        "gateway",
    )
    assert infer_root_session_class(source="agy:interactive", caller_type="interactive-gui") == (
        "interactive-terminal"
    )
    assert infer_root_session_class(source="workflow:plan-cloud", caller_type="workflow") == (
        "workflow"
    )
    assert infer_root_session_class(source="session:principal-chat", caller_type="session") == (
        "chat"
    )
    assert infer_root_session_class(source="session:lifeos.talk", caller_type="session") == (
        "realtime-audio"
    )
    assert (
        infer_root_session_class(root_session_class="realtime-audio", source="anything")
        == "realtime-audio"
    )


@pytest.mark.asyncio
async def test_base_rpc_session_propagates_parent_call_id_root_class_and_context_breakdown(
    tmp_path: Path,
) -> None:
    db = _CallTreeStubDb()
    cfg = GatewayConfig()
    spec = NamedSessionConfig(
        name="lifeos-ops",
        kind="agent",
        enabled=True,
        start="on_demand",
        unload_on_idle=None,
        cwd=tmp_path,
    )
    session = _DummyRpcSession(cfg, spec, db=cast(Any, db))

    with parent_call_scope("CL-root-chat-1"):
        assert get_current_parent_call_id() == "CL-root-chat-1"
        child_cid = await session._begin_durable_turn_telemetry(turn_id="TN-ops-1")
        assert session.active_call_id == child_cid

        # Simulate omp v19.9.1 get_context_breakdown response frame
        session._observe_frame_durable_telemetry(
            {
                "type": "response",
                "id": "ctx-bd-1",
                "command": "get_context_breakdown",
                "success": True,
                "data": {
                    "contextWindow": 131072,
                    "usedTokens": 18400,
                    "autoCompactBufferTokens": 16384,
                    "freeTokens": 96288,
                    "categories": [
                        {"id": "system", "label": "System Prompt", "tokens": 6200},
                        {"id": "tools", "label": "Tool Schemas", "tokens": 4100},
                        {"id": "messages", "label": "Messages", "tokens": 8100},
                    ],
                },
            }
        )
        assert session.context_breakdown is not None
        assert session.context_breakdown["usedTokens"] == 18400
        assert session.status()["root_session_class"] == "chat"
        assert session.status()["active_call_id"] == child_cid

        await session._finish_durable_turn_telemetry(status="completed")

    assert get_current_parent_call_id() is None
    stored = db.rows[child_cid]
    assert stored["parent_call_id"] == "CL-root-chat-1"
    assert stored["root_session_class"] == "chat"
    assert stored["metadata"]["context_breakdown"]["usedTokens"] == 18400
    assert sanitize_context_breakdown({"invalid": True}) is None


def test_sessions_send_route_propagates_parent_call_id_into_scope() -> None:
    observed_parents: list[str | None] = []

    class _RecordingSessions:
        async def send_session(
            self,
            name: str,
            *,
            message: str,
            mode: str = "prompt",
            wait_reply: bool = True,
            timeout_s: float = 120.0,
            sender: str | None = None,
            principal_verified: bool = False,
        ) -> dict[str, Any]:
            del message, mode, wait_reply, timeout_s, sender, principal_verified
            observed_parents.append(get_current_parent_call_id())
            return {"turn_id": "TN-1", "session": name, "status": "completed", "text": "ok"}

    cfg = GatewayConfig(token_admin="tok-sess")
    app = create_http_app(
        config=cfg,
        db=cast(Any, _CallTreeStubDb()),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        sessions=cast(Any, _RecordingSessions()),
        probe_external_overview=False,
    )
    client = TestClient(app)
    hdrs = {"Authorization": "Bearer tok-sess"}

    # Header propagation
    r1 = client.post(
        "/v1/sessions/lifeos-ops/send",
        headers={**hdrs, "X-MyPAI-Parent-Call-Id": "CL-parent-hdr-1"},
        json={"message": "check"},
    )
    assert r1.status_code == 200
    assert observed_parents[-1] == "CL-parent-hdr-1"

    # Body propagation
    r2 = client.post(
        "/v1/sessions/lifeos-ops/send",
        headers=hdrs,
        json={"message": "check", "parent_call_id": "CL-parent-body-2"},
    )
    assert r2.status_code == 200
    assert observed_parents[-1] == "CL-parent-body-2"

    # Malformed parent_call_id rejected with 422
    r_bad = client.post(
        "/v1/sessions/lifeos-ops/send",
        headers=hdrs,
        json={"message": "check", "parent_call_id": "bad$id!"},
    )
    assert r_bad.status_code == 422


def test_agy_hook_multi_turn_per_turn_child_spans_with_delta_tokens(tmp_path: Path) -> None:
    tx_path = tmp_path / "brain" / SAMPLE_CID / ".system_generated" / "logs" / "transcript.jsonl"
    tx_path.parent.mkdir(parents=True, exist_ok=True)
    env = {
        "MYPAI_GATEWAY_TOKEN": "tok-agy",
        "ANTIGRAVITY_CONVERSATION_ID": SAMPLE_CID,
        "ANTIGRAVITY_APP_DATA_DIR": str(tmp_path),
        "XDG_RUNTIME_DIR": str(tmp_path / "run"),
    }
    posted: list[dict[str, Any]] = []

    def _cap(_u: str, p: Any, _t: str, _to: float) -> bool:
        posted.append(dict(p))
        return True

    # Turn 1 PreInvocation -> Stop
    assert (
        agy_hook.run_hook(
            environ=env,
            stdin=io.StringIO(json.dumps({"conversationId": SAMPLE_CID, "invocationNum": 0})),
            argv=["--event", "PreInvocation"],
            post_fn=_cap,
            now_epoch=1000.0,
        )
        == 0
    )
    tx_path.write_text(
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon-high",
                "input_tokens": 1000,
                "cache_read_tokens": 400,
                "output_tokens": 100,
                "cost_usd": 0.01,
                "created_at": "2026-12-31T10:00:05Z",
                "content": "SECRET_TURN_1_PROMPT",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    posted.clear()
    assert (
        agy_hook.run_hook(
            environ=env,
            stdin=io.StringIO(json.dumps({"conversationId": SAMPLE_CID})),
            argv=["--event", "Stop"],
            post_fn=_cap,
            now_epoch=1005.0,
        )
        == 0
    )
    assert [p["call_id"] for p in posted] == [f"CL-{SAMPLE_CID}", f"CL-{SAMPLE_CID}-t1"]
    assert posted[1]["parent_call_id"] == f"CL-{SAMPLE_CID}"
    assert posted[1]["input_tokens"] == 1000
    assert posted[1]["duration_ms"] == 5000
    assert "SECRET_TURN_1_PROMPT" not in json.dumps(posted)

    # Turn 2 PreInvocation -> Stop produces -t2 with delta tokens ONLY
    assert (
        agy_hook.run_hook(
            environ=env,
            stdin=io.StringIO(json.dumps({"conversationId": SAMPLE_CID, "invocationNum": 0})),
            argv=["--event", "PreInvocation"],
            post_fn=_cap,
            now_epoch=1020.0,
        )
        == 0
    )
    with tx_path.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 2500,
                    "cache_read_tokens": 1600,
                    "output_tokens": 300,
                    "cost_usd": 0.025,
                    "created_at": "2026-12-31T10:00:24Z",
                }
            )
            + "\n"
        )
    posted.clear()
    assert (
        agy_hook.run_hook(
            environ=env,
            stdin=io.StringIO(json.dumps({"conversationId": SAMPLE_CID})),
            argv=["--event", "Stop"],
            post_fn=_cap,
            now_epoch=1024.0,
        )
        == 0
    )
    assert [p["call_id"] for p in posted] == [f"CL-{SAMPLE_CID}", f"CL-{SAMPLE_CID}-t2"]
    assert posted[0]["input_tokens"] == 3500  # cumulative on root
    assert posted[1]["parent_call_id"] == f"CL-{SAMPLE_CID}"
    assert posted[1]["input_tokens"] == 2500  # delta on turn 2 child span
    assert posted[1]["cached_input_tokens"] == 1600
    assert posted[1]["output_tokens"] == 300
    assert posted[1]["duration_ms"] == 4000
    assert posted[1]["root_session_class"] == "interactive-terminal"


def test_recursive_call_tree_routes_cookie_only_and_fail_soft_router_join(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = GatewayConfig(token_admin="tree-secret", ui_password="ui-password-123")
    cfg.telemetry = TelemetryConfig(retention_days=30)
    db = _CallTreeStubDb()
    now = datetime.now(timezone.utc)

    # Seed 3-level Call-Tree: chat root -> lifeos-ops subcall -> hook:SecurityValidator (caught!)
    asyncio.run(
        db.upsert_turn_telemetry(
            call_id="CL-root-1",
            root_session_class="chat",
            source="session:principal-chat",
            caller_type="session",
            lane="local",
            runner="omp-rpc",
            model="llama.cpp/chat",
            status="done",
            input_tokens=4000,
            cached_input_tokens=3000,
            output_tokens=200,
            duration_ms=1200,
            metadata={
                "context_breakdown": {
                    "contextWindow": 65536,
                    "usedTokens": 12000,
                    "autoCompactBufferTokens": 8192,
                    "freeTokens": 45344,
                    "categories": [{"id": "system", "label": "System", "tokens": 5000}],
                }
            },
            started_at=now - timedelta(seconds=10),
        )
    )
    asyncio.run(
        db.upsert_turn_telemetry(
            call_id="CL-ops-1",
            parent_call_id="CL-root-1",
            root_session_class="chat",
            source="session:lifeos-ops",
            caller_type="session",
            lane="local",
            runner="omp-rpc",
            model="llama.cpp/chat",
            status="done",
            input_tokens=1500,
            cached_input_tokens=1000,
            output_tokens=120,
            duration_ms=450,
            started_at=now - timedelta(seconds=8),
        )
    )
    asyncio.run(
        db.upsert_turn_telemetry(
            call_id="CL-hook-1",
            parent_call_id="CL-ops-1",
            root_session_class="chat",
            source="hook:SecurityValidator",
            caller_type="hook",
            lane="local",
            runner="omp-hook",
            model="tiny",
            status="done",
            input_tokens=400,
            cached_input_tokens=100,
            output_tokens=30,
            duration_ms=90,
            metadata={"decision": "deny", "hook_name": "SecurityValidator"},
            started_at=now - timedelta(seconds=7),
        )
    )

    ui_auth = UiAuthManager(db=cast(Any, db), ui_password=cfg.ui_password)
    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        ui_auth=ui_auth,
        probe_external_overview=False,
    )
    client = TestClient(app)

    # 1. Mock local-router online join
    async def _fake_router_online(
        _base: str, call_ids: list[str], *, limit: int = 50
    ) -> tuple[dict[str, list[dict[str, Any]]], bool, str | None]:
        del limit
        return (
            {
                cid: [{"request_id": f"req-{cid}", "model": "chat", "latency_ms": 111}]
                for cid in call_ids
            },
            True,
            None,
        )

    monkeypatch.setattr(
        telemetry_routes_mod, "_fetch_router_requests_for_call_ids", _fake_router_online
    )

    # Cookie-only boundary: /ui/telemetry/tree/* and /ui/telemetry/roi MUST reject Bearer with 401
    assert (
        client.get(
            "/ui/telemetry/tree/CL-root-1",
            headers={"Authorization": "Bearer tree-secret"},
        ).status_code
        == 401
    )
    assert (
        client.get(
            "/ui/telemetry/roi",
            headers={"Authorization": "Bearer tree-secret"},
        ).status_code
        == 401
    )

    # Bearer /v1/telemetry/tree/{call_id} parity works
    r_v1 = client.get(
        "/v1/telemetry/tree/CL-root-1",
        headers={"Authorization": "Bearer tree-secret"},
    )
    assert r_v1.status_code == 200
    tree = r_v1.json()
    assert tree["root_call_id"] == "CL-root-1"
    assert tree["root_session_class"] == "chat"
    assert tree["node_count"] == 3
    assert tree["max_depth"] == 2
    assert tree["router"]["available"] is True
    assert tree["router"]["requests_total"] == 3
    assert tree["totals"]["hook_nodes"] == 1
    assert tree["totals"]["hook_catches"] == 1
    assert tree["totals"]["subcall_nodes"] == 1
    assert tree["root"]["children"][0]["call_id"] == "CL-ops-1"
    assert tree["root"]["children"][0]["children"][0]["call_id"] == "CL-hook-1"

    # Cookie-only /ui/telemetry/tree/{call_id} with fail-soft router outage
    async def _fake_router_down(
        _base: str, _call_ids: list[str], *, limit: int = 50
    ) -> tuple[dict[str, list[dict[str, Any]]], bool, str | None]:
        del limit
        return {}, False, "local-router unreachable: connection refused"

    monkeypatch.setattr(
        telemetry_routes_mod, "_fetch_router_requests_for_call_ids", _fake_router_down
    )
    cookie_val, _ = asyncio.run(ui_auth.create_session(auth_method="password"))
    client.cookies.set(cfg.ui.cookie_name, cookie_val)
    same_origin = {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}

    r_ui_tree = client.get("/ui/telemetry/tree/CL-root-1", headers=same_origin)
    assert r_ui_tree.status_code == 200
    ui_tree = r_ui_tree.json()
    assert ui_tree["router"]["available"] is False
    assert "unreachable" in ui_tree["router"]["error"]
    assert ui_tree["node_count"] == 3

    # Unknown call_id -> 404; invalid call_id -> 422
    assert client.get("/ui/telemetry/tree/CL-missing", headers=same_origin).status_code == 404
    assert client.get("/ui/telemetry/tree/bad$id!", headers=same_origin).status_code == 422

    # /ui/telemetry/roi & /v1/telemetry/roi surface Hook & Guard ROI + context_breakdown
    r_ui_roi = client.get("/ui/telemetry/roi?range=7d", headers=same_origin)
    assert r_ui_roi.status_code == 200
    roi = r_ui_roi.json()
    assert roi["total_turns"] == 3
    assert roi["hook_turns"] == 1
    assert roi["total_catches"] == 1
    assert roi["hooks"][0]["key"] == "hook:SecurityValidator"
    assert roi["hooks"][0]["catches"] == 1
    assert roi["hooks"][0]["roi_grade"] == "high"
    assert roi["context_breakdown"]["samples"] == 1
    assert roi["context_breakdown"]["avg_used_tokens"] == 12000.0

    # /v1/telemetry/turns?root_session_class=chat filters cleanly and rejects invalid values
    r_cls = client.get(
        "/v1/telemetry/turns?root_session_class=chat",
        headers={"Authorization": "Bearer tree-secret"},
    )
    assert r_cls.status_code == 200
    assert r_cls.json()["count"] == 3
    assert (
        client.get(
            "/v1/telemetry/turns?root_session_class=bogus",
            headers={"Authorization": "Bearer tree-secret"},
        ).status_code
        == 422
    )


def test_weekly_anomaly_detection_and_ui_weekly_surfacing() -> None:
    def _week(
        iso_week: str,
        *,
        tokens: int = 10_000,
        usd: float = 0.20,
        turns: int = 20,
        errors: int = 0,
        avg_dur: float = 1000.0,
        cache_pct: float = 75.0,
    ) -> dict[str, Any]:
        return {
            "iso_week": iso_week,
            "week_start": "2026-11-02",
            "week_end": "2026-11-08",
            "totals": {
                "turns": turns,
                "done_turns": turns - errors,
                "error_turns": errors,
                "timeout_turns": 0,
                "input_tokens": tokens,
                "cached_input_tokens": int(tokens * (cache_pct / 100.0)),
                "output_tokens": 0,
                "total_tokens": tokens,
                "cache_hit_pct": cache_pct,
                "api_equiv_usd": usd,
                "avg_duration_ms": avg_dur,
            },
        }

    # Insufficient baseline -> no alerts
    assert detect_weekly_anomalies([_week("2026-W48"), _week("2026-W49", tokens=999_999)]) == []

    # Normal baseline + anomalous latest week across all 5 metrics
    series = [
        _week("2026-W47", tokens=10_000, usd=0.20, errors=0, avg_dur=1000.0, cache_pct=78.0),
        _week("2026-W48", tokens=11_000, usd=0.22, errors=1, avg_dur=1050.0, cache_pct=76.0),
        _week("2026-W49", tokens=9_500, usd=0.19, errors=0, avg_dur=980.0, cache_pct=77.0),
        _week("2026-W50", tokens=45_000, usd=0.95, errors=8, avg_dur=3600.0, cache_pct=35.0),
    ]
    alerts = detect_weekly_anomalies(series)
    metrics = {a["metric"]: a["severity"] for a in alerts}
    assert metrics["total_tokens"] == "alert"
    assert metrics["api_equiv_usd"] == "alert"
    assert metrics["error_rate_pct"] == "alert"
    assert metrics["avg_duration_ms"] == "alert"
    assert metrics["cache_hit_pct"] == "alert"


def test_hook_guard_roi_grades_and_bench_pipeline_cost_roi(tmp_path: Path) -> None:
    bench_path = REPO_ROOT / "benchmarks" / "bench_pipeline_cost.py"
    spec = importlib.util.spec_from_file_location("bench_pipeline_cost_m22", bench_path)
    assert spec is not None and spec.loader is not None
    bench = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = bench
    spec.loader.exec_module(bench)

    roi = compute_hook_guard_roi(
        [
            {
                "call_id": "CL-h1",
                "parent_call_id": "CL-r1",
                "source": "hook:ExpensiveNoop",
                "caller_type": "hook",
                "lane": "local",
                "model": "tiny",
                "input_tokens": 6000,
                "output_tokens": 500,
                "duration_ms": 6200,
                "metadata": {},
            },
            {
                "call_id": "CL-h2",
                "parent_call_id": "CL-r1",
                "source": "hook:SecurityGuard",
                "caller_type": "hook",
                "lane": "local",
                "model": "tiny",
                "input_tokens": 300,
                "output_tokens": 20,
                "duration_ms": 40,
                "metadata": {"decision": "deny"},
            },
        ]
    )
    by_key = {h.key: h for h in roi.hooks}
    assert by_key["hook:ExpensiveNoop"].roi_grade == "zero_catch_costly"
    assert by_key["hook:SecurityGuard"].roi_grade == "high"
    assert by_key["hook:SecurityGuard"].ms_per_catch == 40.0

    # Verify bench_pipeline_cost bridge log parser & report hook_roi section
    log_path = tmp_path / "bridge.jsonl"
    log_path.write_text(
        "\n".join(
            [
                json.dumps({"hook": "SecurityValidator.hook.ts", "ms": 35, "decision": "deny"}),
                json.dumps({"hook": "PromptProcessing.hook.ts", "ms": 120, "decision": None}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    total_ms, count, catches, per_hook = bench.parse_bridge_hook_metrics(log_path)
    assert total_ms == 155.0
    assert count == 2
    assert catches == 1
    assert per_hook["SecurityValidator.hook.ts"]["catches"] == 1

    report = bench.run_benchmark(
        targets=["lifeos", "omp"],
        iterations=2,
        prompt="OK",
        dry_run=True,
        mock_fixture=None,
        pricing_config_path=REPO_ROOT / "config" / "pricing.yml",
    )
    assert "hook_roi" in report
    md = bench.render_markdown_report(report)
    assert "## Hook & Guard Cost-vs-Catch ROI" in md


def test_lifeos_overlay_zero_polling_and_unified_transcript_source_invariants() -> None:
    """Source-level guard verifying Seam 1 & Seam 2 legacy polling & scanner deletions."""
    pulse_src = (
        REPO_ROOT / "src" / "omp-lifeos-overlay" / "LIFEOS" / "PULSE" / "pulse.ts"
    ).read_text(encoding="utf-8")
    assert "const heartbeat = setInterval" not in pulse_src
    assert "clearInterval(heartbeat)" not in pulse_src

    obs_src = (
        REPO_ROOT
        / "src"
        / "omp-lifeos-overlay"
        / "LIFEOS"
        / "PULSE"
        / "Observability"
        / "observability.ts"
    ).read_text(encoding="utf-8")
    assert "stopAlgorithmStreamFallbackPoller" in obs_src
    assert "startAlgorithmStreamFallbackPoller" in obs_src

    voice_src = (
        REPO_ROOT / "src" / "omp-lifeos-overlay" / "LIFEOS" / "PULSE" / "VoiceServer" / "voice.ts"
    ).read_text(encoding="utf-8")
    assert "TALK_MIC_POLL_MS" not in voice_src
    assert "subscribePipeWireMicEvents" in voice_src
    assert "queryDesktopBridgeMicRecording" in voice_src

    reviewer_src = (
        REPO_ROOT / "src" / "omp-lifeos-overlay" / "LIFEOS" / "TOOLS" / "MemoryReviewer.ts"
    ).read_text(encoding="utf-8")
    assert "HARNESS_PROJECTS_DIR" not in reviewer_src
    assert "./lib/TranscriptSource" in reviewer_src

    bridge_src = (REPO_ROOT / "src" / "omp-extensions" / "OmpHooksBridge.ts").read_text(
        encoding="utf-8"
    )
    assert "SWEEP_MS" not in bridge_src
    assert "setInterval(" not in bridge_src
    assert "ctx.setInterval" not in bridge_src
    assert "unlinkTranscriptMirror" in bridge_src
    assert '"tool_call_final"' in bridge_src
