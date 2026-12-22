"""Hermetic unit tests for stale-running turn telemetry reaping across DB, LifecycleEngine, and app lifespan."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, cast

import pytest

from mypai.gateway.app import build_app
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.events import UiEventBus
from mypai.gateway.lifecycle import LifecycleEngine
from mypai.gateway.telemetry import (
    DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS,
    STALE_RUNNING_TELEMETRY_ERROR_SUMMARY,
    TurnTelemetryService,
)


class _RecordingPool:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        return self._responses.pop(0) if self._responses else "UPDATE 0"


class _SimulatedTelemetryPool:
    """In-memory evaluator for ``GatewayDatabase.reap_stale_running_turn_telemetry`` SQL."""

    def __init__(self, rows: dict[str, dict[str, Any]], *, now: datetime) -> None:
        self.rows = rows
        self.now = now
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append((sql, args))
        assert "UPDATE principal_turn_telemetry" in sql
        assert len(args) == 1
        cutoff = self.now - timedelta(seconds=int(args[0]))
        reaped = 0
        for row in self.rows.values():
            if row["status"] == "running" and row["started_at"] <= cutoff:
                elapsed_ms = max(0, int((self.now - row["started_at"]).total_seconds() * 1000))
                row["status"] = "cancelled"
                row["finished_at"] = self.now
                row["duration_ms"] = elapsed_ms
                if row["error_summary"] is None:
                    row["error_summary"] = STALE_RUNNING_TELEMETRY_ERROR_SUMMARY
                reaped += 1
        return f"UPDATE {reaped}"


@pytest.mark.asyncio
async def test_db_reap_stale_running_turn_telemetry_sql_shape_and_params() -> None:
    pool = _RecordingPool(["UPDATE 3", "UPDATE 0", "UPDATE 1", "UNEXPECTED"])
    db = GatewayDatabase("postgresql://unused")
    db._pool = cast(Any, pool)

    assert DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS == 900

    reaped_default = await db.reap_stale_running_turn_telemetry()
    assert reaped_default == 3

    reaped_custom = await db.reap_stale_running_turn_telemetry(max_age_seconds=300)
    assert reaped_custom == 0

    reaped_clamped = await db.reap_stale_running_turn_telemetry(max_age_seconds=-42)
    assert reaped_clamped == 1

    reaped_bad_tag = await db.reap_stale_running_turn_telemetry()
    assert reaped_bad_tag == 0

    assert [args for _, args in pool.calls] == [(900,), (300,), (0,), (900,)]

    sql = re.sub(r"\s+", " ", pool.calls[0][0]).strip()
    assert "UPDATE principal_turn_telemetry" in sql
    assert "status = 'cancelled'" in sql
    assert "finished_at = now()" in sql
    assert (
        "duration_ms = GREATEST(0, (EXTRACT(EPOCH FROM (now() - started_at)) * 1000)::bigint)"
        in sql
    )
    assert (
        f"error_summary = COALESCE( error_summary, '{STALE_RUNNING_TELEMETRY_ERROR_SUMMARY}' )"
        in sql
    )
    assert "WHERE status = 'running'" in sql
    assert "AND started_at <= now() - ($1 * interval '1 second')" in sql


@pytest.mark.asyncio
async def test_reaper_transitions_stale_running_rows_and_preserves_fresh_and_terminal_rows() -> (
    None
):
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
    rows: dict[str, dict[str, Any]] = {
        "CL-fresh": {
            "call_id": "CL-fresh",
            "status": "running",
            "started_at": now - timedelta(minutes=14, seconds=59),
            "finished_at": None,
            "duration_ms": None,
            "error_summary": None,
        },
        "CL-boundary": {
            "call_id": "CL-boundary",
            "status": "running",
            "started_at": now - timedelta(minutes=15),
            "finished_at": None,
            "duration_ms": None,
            "error_summary": None,
        },
        "CL-stale-with-note": {
            "call_id": "CL-stale-with-note",
            "status": "running",
            "started_at": now - timedelta(minutes=30),
            "finished_at": None,
            "duration_ms": None,
            "error_summary": "partial upstream warning",
        },
        "CL-done-old": {
            "call_id": "CL-done-old",
            "status": "done",
            "started_at": now - timedelta(hours=2),
            "finished_at": now - timedelta(hours=1, minutes=59),
            "duration_ms": 60_000,
            "error_summary": None,
        },
        "CL-error-old": {
            "call_id": "CL-error-old",
            "status": "error",
            "started_at": now - timedelta(hours=3),
            "finished_at": now - timedelta(hours=2, minutes=58),
            "duration_ms": 120_000,
            "error_summary": "upstream 502",
        },
    }
    pool = _SimulatedTelemetryPool(rows, now=now)
    db = GatewayDatabase("postgresql://unused")
    db._pool = cast(Any, pool)

    reaped = await db.reap_stale_running_turn_telemetry(
        max_age_seconds=DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS,
    )
    assert reaped == 2

    # Fresh (< 15m) running turn is untouched
    assert rows["CL-fresh"]["status"] == "running"
    assert rows["CL-fresh"]["finished_at"] is None
    assert rows["CL-fresh"]["duration_ms"] is None
    assert rows["CL-fresh"]["error_summary"] is None

    # Boundary (== 15m) orphaned running turn transitions to cancelled with duration_ms and error_summary
    assert rows["CL-boundary"]["status"] == "cancelled"
    assert rows["CL-boundary"]["finished_at"] == now
    assert rows["CL-boundary"]["duration_ms"] == 900_000
    assert rows["CL-boundary"]["error_summary"] == STALE_RUNNING_TELEMETRY_ERROR_SUMMARY

    # Stale (> 15m) running turn transitions to cancelled and preserves existing error_summary
    assert rows["CL-stale-with-note"]["status"] == "cancelled"
    assert rows["CL-stale-with-note"]["finished_at"] == now
    assert rows["CL-stale-with-note"]["duration_ms"] == 1_800_000
    assert rows["CL-stale-with-note"]["error_summary"] == "partial upstream warning"

    # Terminal rows are untouched
    assert rows["CL-done-old"]["status"] == "done"
    assert rows["CL-done-old"]["duration_ms"] == 60_000
    assert rows["CL-done-old"]["error_summary"] is None
    assert rows["CL-error-old"]["status"] == "error"
    assert rows["CL-error-old"]["error_summary"] == "upstream 502"


@pytest.mark.asyncio
async def test_lifecycle_engine_tick_reaps_stale_telemetry_and_publishes_sse_only_when_reaped() -> (
    None
):
    class _StubReaperDb:
        def __init__(self, results: list[int | Exception]) -> None:
            self._results = list(results)
            self.calls: list[int] = []

        async def reap_stale_running_turn_telemetry(
            self,
            *,
            max_age_seconds: int = DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS,
        ) -> int:
            self.calls.append(max_age_seconds)
            outcome = self._results.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    db = _StubReaperDb([0, 2, RuntimeError("transient db error")])
    bus = UiEventBus()
    published: list[tuple[str, dict[str, Any]]] = []
    bus.add_listener(lambda ev: published.append((ev.topic, ev.data)))

    engine = LifecycleEngine(
        GatewayConfig(lifecycle_reaper_interval_seconds=10.0),
        cast(Any, db),
        event_bus=bus,
    )

    # Tick 1: 0 reaped -> no SSE event
    summary1 = await engine.tick()
    assert db.calls == [DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS]
    assert "telemetry_reaped" not in summary1
    assert published == []

    # Tick 2: 2 reaped -> publishes "telemetry" SSE event
    summary2 = await engine.tick()
    assert db.calls == [
        DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS,
        DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS,
    ]
    assert summary2["telemetry_reaped"] == 2
    assert published == [("telemetry", {"action": "stale_reap", "reaped": 2})]

    # Tick 3: DB exception is isolated cleanly and does not publish SSE
    summary3 = await engine.tick()
    assert "telemetry_reaped" not in summary3
    assert len(published) == 1

    # No event_bus configured -> still reaps cleanly
    db_no_bus = _StubReaperDb([1])
    engine_no_bus = LifecycleEngine(
        GatewayConfig(lifecycle_reaper_interval_seconds=10.0),
        cast(Any, db_no_bus),
        event_bus=None,
    )
    summary4 = await engine_no_bus.tick()
    assert summary4["telemetry_reaped"] == 1
    assert db_no_bus.calls == [DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS]


@pytest.mark.asyncio
async def test_turn_telemetry_service_reap_stale_running_helper() -> None:
    class _StubDb:
        def __init__(self, counts: list[int]) -> None:
            self._counts = list(counts)
            self.calls: list[int] = []

        async def reap_stale_running_turn_telemetry(
            self,
            *,
            max_age_seconds: int = DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS,
        ) -> int:
            self.calls.append(max_age_seconds)
            return self._counts.pop(0)

    bus = UiEventBus()
    published: list[tuple[str, dict[str, Any]]] = []
    bus.add_listener(lambda ev: published.append((ev.topic, ev.data)))

    db = _StubDb([0, 4])
    svc = TurnTelemetryService(cast(Any, db), event_bus=bus)

    assert await svc.reap_stale_running() == 0
    assert published == []

    assert await svc.reap_stale_running(max_age_seconds=600) == 4
    assert db.calls == [DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS, 600]
    assert published == [("telemetry", {"action": "stale_reap", "reaped": 4})]

    assert await TurnTelemetryService(None, event_bus=bus).reap_stale_running() == 0


@pytest.mark.asyncio
async def test_app_lifespan_startup_calls_stale_telemetry_reaper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, Any]] = []

    class _FakeDb:
        def __init__(self, _dsn: str) -> None:
            pass

        def set_on_gateway_event(self, _cb: Any) -> None:
            pass

        async def connect(self) -> None:
            events.append(("db.connect", None))

        async def close(self) -> None:
            events.append(("db.close", None))

        async def get_state(self, _key: str, default: Any = None) -> Any:
            return default

        async def set_state(self, _key: str, _value: Any) -> None:
            pass

        async def prune_expired_gateway_events(self) -> int:
            events.append(("db.prune_events", None))
            return 0

        async def prune_expired_ui_sessions(self) -> int:
            return 0

        async def reap_stale_running_turn_telemetry(
            self,
            *,
            max_age_seconds: int = DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS,
        ) -> int:
            events.append(("db.reap_stale_running_turn_telemetry", max_age_seconds))
            return 3

    class _NoopComponent:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

        async def close(self) -> None:
            pass

    class _FakeLifecycle(_NoopComponent):
        async def start(self) -> None:
            events.append(("lifecycle.start", None))

    class _FakeChannel(_NoopComponent):
        name = "signal"
        sse_connected = False

        def set_on_outbound_sent(self, _cb: Any) -> None:
            pass

    class _FakeDesktopBridge(_NoopComponent):
        async def get_presence(self) -> None:
            return None

        async def get_mobile_presence(self) -> None:
            return None

    class _FakeMood(_NoopComponent):
        def set_signal_adapter(self, _adapter: Any) -> None:
            pass

        async def expire_stale_reviews(self) -> int:
            events.append(("mood.expire_stale_reviews", None))
            return 0

    class _FakeAttachments(_NoopComponent):
        async def prune_expired(self) -> int:
            return 0

    class _FakeInforms(_NoopComponent):
        async def load_state(self) -> None:
            pass

    class _FakeSessions(_NoopComponent):
        names: list[str] = []
        primary_chat = None

    class _FakeBoard(_NoopComponent):
        def set_wake_dispatcher(self, _cb: Any) -> None:
            pass

    class _FakeBoardDispatcher(_NoopComponent):
        def wake(self) -> None:
            pass

    class _FakeStatusPad(_NoopComponent):
        def schedule_refresh(self, *, force: bool = False) -> None:
            del force

    class _FakeRouting(_NoopComponent):
        def __init__(self, *args: Any, desktop_bridge: Any = None, **kwargs: Any) -> None:
            del args, kwargs
            self.desktop_bridge = desktop_bridge

    monkeypatch.setattr("mypai.gateway.app.GatewayDatabase", _FakeDb)
    monkeypatch.setattr("mypai.gateway.app.InferenceEventBridge", _NoopComponent)
    monkeypatch.setattr("mypai.gateway.app.AttachmentStore", _FakeAttachments)
    monkeypatch.setattr("mypai.gateway.app.MediaPipeline", _NoopComponent)
    monkeypatch.setattr("mypai.gateway.app.DaguWorkflowTrigger", _NoopComponent)
    monkeypatch.setattr("mypai.gateway.app.DesktopBridgeClient", _FakeDesktopBridge)
    monkeypatch.setattr("mypai.gateway.app.SignalChannel", _FakeChannel)
    monkeypatch.setattr("mypai.gateway.app.MoodReviewEngine", _FakeMood)
    monkeypatch.setattr("mypai.gateway.app.MoodSignalWizard", _NoopComponent)
    monkeypatch.setattr("mypai.gateway.app.NamedSessionManager", _FakeSessions)
    monkeypatch.setattr("mypai.gateway.app.ApprovalService", _NoopComponent)
    monkeypatch.setattr("mypai.gateway.app.AskService", _NoopComponent)
    monkeypatch.setattr("mypai.gateway.app.InformService", _FakeInforms)
    monkeypatch.setattr("mypai.gateway.app.BoardService", _FakeBoard)
    monkeypatch.setattr("mypai.gateway.app.BoardDispatcher", _FakeBoardDispatcher)
    monkeypatch.setattr("mypai.gateway.app.PrincipalRoutingEngine", _FakeRouting)
    monkeypatch.setattr("mypai.gateway.app.LifecycleEngine", _FakeLifecycle)
    monkeypatch.setattr("mypai.gateway.app.SyncthingInboxWatcher", _NoopComponent)
    monkeypatch.setattr("mypai.gateway.app.StatusPadController", _FakeStatusPad)
    monkeypatch.setattr("mypai.gateway.app.InboundRouter", _NoopComponent)

    app = build_app(GatewayConfig(), sessions=[])
    async with app.router.lifespan_context(app):
        pass

    reap_events = [e for e in events if e[0] == "db.reap_stale_running_turn_telemetry"]
    assert reap_events == [
        ("db.reap_stale_running_turn_telemetry", DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS)
    ]
    reap_idx = events.index(reap_events[0])
    connect_idx = events.index(("db.connect", None))
    lifecycle_idx = events.index(("lifecycle.start", None))
    assert connect_idx < reap_idx < lifecycle_idx
