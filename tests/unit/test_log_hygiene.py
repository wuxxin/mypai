"""Unit tests for quiet-by-default INFO log hygiene and bench_tts_de dry-run."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.requests import Request

from mypai.desktop.dbus_backend import DesktopDbusBackend
from mypai.gateway.channels.signal import SignalChannel
from mypai.gateway.config import GatewayConfig, SyncthingConfig
from mypai.inference import router as router_mod
from mypai.inference.voice_realtime import VoiceActivityDetector
from mypai.ingest.watcher import InstantDropWatcher, WatchedRoot

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_bench_tts_de() -> Any:
    script = REPO_ROOT / "benchmarks" / "bench_tts_de.py"
    spec = importlib.util.spec_from_file_location("bench_tts_de", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    import sys

    sys.modules["bench_tts_de"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_router_log_level_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["local-router"])
    for key in ("MYPAI_DEBUG", "LROUT_DEBUG", "LROUT_LOG_LEVEL", "LOG_LEVEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(router_mod, "load_router_config", lambda: {})

    assert router_mod.resolve_router_log_level() == "info"
    assert router_mod.get_log_config() == (False, False)

    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    assert router_mod.resolve_router_log_level() == "warning"

    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    assert router_mod.resolve_router_log_level() == "debug"
    assert router_mod.get_log_config() == (True, True)

    monkeypatch.delenv("LOG_LEVEL")
    monkeypatch.setenv("MYPAI_DEBUG", "1")
    assert router_mod.resolve_router_log_level() == "debug"
    assert router_mod.get_log_config() == (True, True)


def test_router_unmapped_client_quiet_at_info(caplog: pytest.LogCaptureFixture) -> None:
    fake_req = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/health",
            "headers": [(b"user-agent", b"curl/8.0")],
            "client": ("127.0.0.1", 54321),
        }
    )
    with caplog.at_level(logging.INFO, logger=router_mod.log.name):
        agent = router_mod.extract_request_agent(fake_req)
    assert agent == "unknown"
    assert [r for r in caplog.records if r.levelno >= logging.INFO] == []

    with caplog.at_level(logging.DEBUG, logger=router_mod.log.name):
        caplog.clear()
        router_mod.extract_request_agent(fake_req)
    assert any(
        r.levelno == logging.DEBUG and "Unmapped client" in r.message for r in caplog.records
    )


def test_router_discovery_polling_quiet_at_info(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", False)
    monkeypatch.setattr(
        router_mod,
        "get_enabled_services",
        lambda: {"chat": True, "tiny": False, "embedding": False, "fim": False, "tts": False},
    )
    monkeypatch.setattr(router_mod, "resolve_config", lambda: {"chat": "http://127.0.0.1:20080"})
    monkeypatch.setattr(router_mod, "available_services", {"chat"})

    watcher_called = 0

    async def _fake_watch(expected: list[str]) -> None:
        nonlocal watcher_called
        watcher_called += 1
        router_mod.log.debug("Subscribed to systemd D-Bus unit signals for %s", expected)

    async def _fake_check(_name: str, _url: str) -> list[dict[str, Any]]:
        return [{"id": "chat"}]

    monkeypatch.setattr(router_mod, "check_service", _fake_check)
    monkeypatch.setattr(router_mod, "_watch_systemd_backend_units", _fake_watch)

    with caplog.at_level(logging.INFO, logger=router_mod.log.name):
        asyncio.run(router_mod.discover_services_background())

    info_msgs = [r.message for r in caplog.records if r.levelno == logging.INFO]
    # Only the single startup-ready transition banner should log at INFO.
    assert len(info_msgs) == 1
    assert "online and ready" in info_msgs[0]
    assert watcher_called == 1

    with caplog.at_level(logging.DEBUG, logger=router_mod.log.name):
        caplog.clear()
        asyncio.run(router_mod.discover_services_background())
    assert any(
        r.levelno == logging.DEBUG and "Subscribed to systemd D-Bus unit signals" in r.message
        for r in caplog.records
    )


def test_voice_realtime_silero_unavailable_logs_debug_only(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    dummy_model = tmp_path / "silero_vad.onnx"
    dummy_model.write_bytes(b"not-a-valid-onnx")

    with (
        patch.dict("sys.modules", {"onnxruntime": None}),
        caplog.at_level(logging.INFO, logger="mypai.inference.voice_realtime"),
    ):
        vad = VoiceActivityDetector(model_path=str(dummy_model))
    assert vad.backend == "energy"
    assert [r for r in caplog.records if r.levelno >= logging.INFO] == []

    with (
        patch.dict("sys.modules", {"onnxruntime": None}),
        caplog.at_level(logging.DEBUG, logger="mypai.inference.voice_realtime"),
    ):
        caplog.clear()
        VoiceActivityDetector(model_path=str(dummy_model))
    assert any(
        r.levelno == logging.DEBUG and "Silero VAD ONNX unavailable" in r.message
        for r in caplog.records
    )


def test_dbus_backend_idle_presence_and_signals_emit_zero_info(
    caplog: pytest.LogCaptureFixture,
) -> None:
    backend = DesktopDbusBackend(dnd_reader=lambda: False)
    backend._connected = True
    backend._bus = SimpleNamespace(connected=True)
    backend._idle_watch_id = 1

    async def _run() -> None:
        await backend.refresh_presence()
        _ = backend.presence_snapshot()
        await backend._process_dnd_changed()
        await backend._process_lock_changed(True)
        await backend._process_watch_fired(1)

    with caplog.at_level(logging.INFO, logger="mypai.desktop.dbus_backend"):
        asyncio.run(_run())
    assert [r for r in caplog.records if r.levelno >= logging.INFO] == []


def test_syncthing_repeated_storm_suppressed_logs_debug_only(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    for i in range(4):
        (inbox / f"f{i}.txt").write_text("hi", encoding="utf-8")

    cfg = GatewayConfig(
        syncthing=SyncthingConfig(
            enabled=True,
            inbox_dir=inbox,
            debounce_seconds=0.5,
            storm_threshold_files=2,
        )
    )
    watcher = InstantDropWatcher(
        cfg,
        db=None,
        on_event=AsyncMock(),
        watch_roots=[WatchedRoot(path=inbox, root_kind="device_inbox")],
        settle_seconds=0.0,
    )

    async def _run() -> None:
        watcher.enqueue_paths(list(inbox.iterdir()))
        await watcher.flush_pending(force_settled=True)
        # Write a second storm batch within cooldown
        for i in range(4, 8):
            (inbox / f"f{i}.txt").write_text("hi", encoding="utf-8")
        watcher.enqueue_paths(list(inbox.iterdir()))
        await watcher.flush_pending(force_settled=True)

    with caplog.at_level(logging.INFO, logger="mypai.ingest.watcher"):
        asyncio.run(_run())

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(warnings) == 1
    assert "storm detected" in warnings[0].message.lower()
    assert infos == []

    # Now verify the suppressed notice still appears at DEBUG
    for i in range(8, 12):
        (inbox / f"f{i}.txt").write_text("hi", encoding="utf-8")

    async def _run_debug() -> None:
        watcher.enqueue_paths(list(inbox.iterdir()))
        await watcher.flush_pending(force_settled=True)

    with caplog.at_level(logging.DEBUG, logger="mypai.ingest.watcher"):
        caplog.clear()
        asyncio.run(_run_debug())
    assert any(
        r.levelno == logging.DEBUG and "Suppressed repeated Syncthing storm notice" in r.message
        for r in caplog.records
    )


def test_signal_sse_benign_reconnect_logs_info_only_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = GatewayConfig(
        signal_sse_url="http://127.0.0.1:20888/api/v1/events",
        sse_reconnect_min_seconds=0.001,
        sse_reconnect_max_seconds=0.002,
    )
    channel = SignalChannel(cfg, db=None, on_event=AsyncMock(), http_client=MagicMock())
    connects = 0

    class _FakeEventSource:
        async def aiter_sse(self):
            if False:
                yield None

    class _FakeCtx:
        async def __aenter__(self) -> _FakeEventSource:
            nonlocal connects
            connects += 1
            if connects >= 3:
                channel._stop_event.set()
            return _FakeEventSource()

        async def __aexit__(self, *args: object) -> bool:
            return False

    with (
        patch("mypai.gateway.channels.signal.aconnect_sse", side_effect=lambda *a, **k: _FakeCtx()),
        caplog.at_level(logging.DEBUG, logger="mypai.gateway.channels.signal"),
    ):
        asyncio.run(channel._sse_loop())

    connect_records = [r for r in caplog.records if "Connected to signal-cli SSE" in r.message]
    assert len(connect_records) == 3
    assert connect_records[0].levelno == logging.INFO
    assert all(r.levelno == logging.DEBUG for r in connect_records[1:])


def test_bench_tts_de_dry_run_and_tokens_helper(tmp_path: Path) -> None:
    mod = _load_bench_tts_de()
    out_dir = tmp_path / "bench"
    rc = mod.main(
        [
            "--dry-run",
            "--with-stt",
            "--kokoro-voices",
            "df_victoria,dm_martin",
            "--out-dir",
            str(out_dir),
        ]
    )
    assert rc == 0
    summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["dry_run"] is True
    assert summary["corpus_count"] == len(mod.DE_CORPUS)
    assert len(summary["engines"]) == 3
    for eng in summary["engines"]:
        assert eng["summary"]["mean_wer"] == 0.0
        assert len(eng["items"]) == len(mod.DE_CORPUS)
        for item in eng["items"]:
            assert Path(item["sample_wav"]).is_file()
    assert (out_dir / "report.md").is_file()

    # Test Piper phoneme_id_map -> sherpa-onnx tokens.txt conversion
    cfg_path = tmp_path / "voice.onnx.json"
    cfg_path.write_text(
        json.dumps({"phoneme_id_map": {"_": [0], "^": [1], "a": [14]}}),
        encoding="utf-8",
    )
    tokens_path = tmp_path / "tokens.txt"
    count = mod.generate_sherpa_tokens_from_piper_config(cfg_path, tokens_path)
    assert count == 3
    assert tokens_path.read_text(encoding="utf-8").splitlines() == ["_ 0", "^ 1", "a 14"]


def test_gateway_logging_quiets_httpx_at_info_and_restores_at_debug() -> None:
    from mypai.gateway.app import configure_gateway_logging

    configure_gateway_logging("info")
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING

    configure_gateway_logging("debug")
    assert logging.getLogger("httpx").level == logging.DEBUG
    assert logging.getLogger("httpcore").level == logging.DEBUG

    configure_gateway_logging("info")
