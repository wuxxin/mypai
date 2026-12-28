"""Phase 19 Track T2 unit tests for SNI tray Wish-Queue & host-only Voice-Note actions."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from dbus_fast._private.marshaller import Marshaller

from mypai.desktop import tray as tray_mod
from mypai.desktop.bridge import DesktopBridgeService, create_bridge_app
from mypai.desktop.dictation import (
    DictationTranscriptionClient,
    MediaMuteController,
    PipeWireAudioRecorder,
    SandboxForbiddenError,
)
from mypai.desktop.tray import (
    MENU_ID_CAPTURE_WISH,
    MENU_ID_DROPDOWN,
    MENU_ID_INBOX,
    MENU_ID_ROOT,
    MENU_ID_VOICE_LIVE,
    MENU_ID_VOICE_NOTE,
    StatusNotifierTray,
    TrayCallbacks,
    TrayState,
    build_menu_items,
    format_tooltip_subtitle,
    resolve_visual_state,
)
from mypai.desktop.voice_note import (
    DesktopVoiceNoteController,
    format_voice_note_receipt,
)


@pytest.mark.asyncio
async def test_tray_wish_and_voice_note_menu_items_and_visual_state() -> None:
    idle_items = dict(build_menu_items(TrayState()))
    assert idle_items[MENU_ID_DROPDOWN]["label"] == "Unified Chat (Super+Shift+Y)"
    assert idle_items[MENU_ID_INBOX]["label"] == "Approvals & Inbox"
    assert idle_items[MENU_ID_CAPTURE_WISH]["label"] == "Capture UI Wish"
    assert idle_items[MENU_ID_CAPTURE_WISH]["icon-name"].endswith("-symbolic")
    assert idle_items[MENU_ID_VOICE_NOTE]["label"] == "Record Voice Note (Super+Shift+E)"
    assert idle_items[MENU_ID_VOICE_NOTE]["icon-name"].endswith("-symbolic")
    assert idle_items[MENU_ID_VOICE_LIVE]["label"] == "Live Voice Chat (Super+Shift+C)"
    assert "mypai-attention" not in (Path(tray_mod.__file__).read_text(encoding="utf-8"))

    rec_state = TrayState(attention_count=2, voice_note_recording=True)
    assert resolve_visual_state(rec_state) == "recording"
    assert "Voice note recording" in format_tooltip_subtitle(rec_state)
    rec_items = dict(build_menu_items(rec_state))
    assert rec_items[MENU_ID_VOICE_NOTE]["label"] == "Stop Voice Note (Super+Shift+E)"
    assert rec_items[MENU_ID_VOICE_NOTE]["icon-name"] == "media-record-symbolic"

    called: list[str] = []

    async def _on_dd() -> None:
        called.append("dropdown")

    async def _on_inbox() -> None:
        called.append("inbox")

    async def _on_wish() -> None:
        called.append("wish")

    async def _on_vn() -> None:
        called.append("voice_note")

    async def _on_vl() -> None:
        called.append("voice_live")

    tray = StatusNotifierTray(
        callbacks=TrayCallbacks(
            on_toggle_dropdown=_on_dd,
            on_open_inbox_dropdown=_on_inbox,
            on_capture_wish=_on_wish,
            on_toggle_voice_note=_on_vn,
            on_open_voice_live=_on_vl,
        ),
        bus_name="org.kde.StatusNotifierItem-test-p19",
    )
    tray.update_state(voice_note_recording=True)
    assert tray.state.voice_note_recording is True
    layout = tray.get_menu_layout(parent_id=MENU_ID_ROOT, recursion_depth=-1, property_names=[])
    assert len(Marshaller("u(ia{sv}av)", layout).marshall()) > 0

    assert await tray.handle_menu_click(MENU_ID_DROPDOWN) is True
    assert await tray.handle_menu_click(MENU_ID_INBOX) is True
    assert await tray.handle_menu_click(MENU_ID_CAPTURE_WISH) is True
    assert await tray.handle_menu_click(MENU_ID_VOICE_NOTE) is True
    assert await tray.handle_menu_click(MENU_ID_VOICE_LIVE) is True
    assert called == ["dropdown", "inbox", "wish", "voice_note", "voice_live"]


@pytest.mark.asyncio
async def test_desktop_voice_note_controller_host_only_cleanup_and_routing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SANDBOX", raising=False)
    monkeypatch.delenv("SANDBOX_NAME", raising=False)

    # 1. Refuses to record inside any sandbox
    monkeypatch.setenv("SANDBOX", "antigravity")
    ctrl_sb = DesktopVoiceNoteController()
    with pytest.raises(SandboxForbiddenError):
        await ctrl_sb.start()
    monkeypatch.delenv("SANDBOX", raising=False)

    # 2. Full cycle: 0700 dir, 0600 WAV, mute/restore, /v1/audio/dictations, WAV unlinked in finally,
    #    POST /v1/voice-notes with source="desktop"
    runtime_dir = tmp_path / "dictation-rt"
    mute_events: list[str] = []
    submitted: list[dict[str, Any]] = []
    notices: list[tuple[str, str]] = []
    states: list[bool] = []

    class _FakeProc:
        def __init__(self, wav_path: Path) -> None:
            self.returncode: int | None = None
            self._wav_path = wav_path

        def send_signal(self, _sig: int) -> None:
            self._wav_path.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
            self.returncode = 0

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = -9

        async def wait(self) -> int:
            return self.returncode or 0

    async def _spawn(*cmd: str, **_kw: Any) -> _FakeProc:
        return _FakeProc(Path(cmd[-1]))

    class _TrackMute(MediaMuteController):
        async def mute_and_pause(self) -> Any:
            mute_events.append("mute")
            return await super().mute_and_pause()

        async def restore(self) -> Any:
            mute_events.append("restore")
            return await super().restore()

    router_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json={
                    "text": "Add header spacing polish to wish queue.",
                    "raw_text": "uh add header",
                },
            )
        ),
        base_url="http://127.0.0.1:21080",
    )

    async def _submit(payload: dict[str, Any]) -> dict[str, Any]:
        submitted.append(payload)
        return {
            "ok": True,
            "route": "wish",
            "confidence": "high",
            "auto_filed": True,
            "target_entity_id": "FB-0199vn1",
        }

    async def _notify(title: str, body: str) -> None:
        notices.append((title, body))

    rec = PipeWireAudioRecorder(
        runtime_dir=runtime_dir,
        which=lambda n: "/usr/bin/pw-record" if n == "pw-record" else None,
        process_spawner=_spawn,
    )
    ctrl = DesktopVoiceNoteController(
        media_mute=_TrackMute(which=lambda _n: None),
        recorder=rec,
        transcriber=DictationTranscriptionClient(
            router_base_url="http://127.0.0.1:21080/v1",
            http_client=router_client,
        ),
        on_submit=_submit,
        on_state_changed=states.append,
        on_notify=_notify,
    )

    r1 = await ctrl.toggle()
    assert r1.ok is True
    assert r1.recording is True
    assert stat.S_IMODE(os.stat(runtime_dir).st_mode) == 0o700
    wav_path = rec.wav_path
    assert wav_path is not None and wav_path.exists()
    assert stat.S_IMODE(os.stat(wav_path).st_mode) == 0o600

    r2 = await ctrl.toggle()
    assert r2.ok is True
    assert r2.recording is False
    assert r2.route == "wish"
    assert r2.target_entity_id == "FB-0199vn1"
    assert not wav_path.exists(), "Temp WAV must be unlinked in finally:"
    assert mute_events == ["mute", "restore"]
    assert states == [True, False]
    assert len(submitted) == 1
    assert submitted[0]["source"] == "desktop"
    assert submitted[0]["transcript"] == "Add header spacing polish to wish queue."
    assert "UI Wish Queue (FB-0199vn1)" in format_voice_note_receipt(r2)
    assert notices[-1][0] == "Voice note"

    # 3. Error during transcription still unlinks WAV and restores media
    err_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(503, text="stt down")),
        base_url="http://127.0.0.1:21080",
    )
    rec_err = PipeWireAudioRecorder(
        runtime_dir=runtime_dir,
        which=lambda n: "/usr/bin/pw-record" if n == "pw-record" else None,
        process_spawner=_spawn,
    )
    ctrl_err = DesktopVoiceNoteController(
        media_mute=_TrackMute(which=lambda _n: None),
        recorder=rec_err,
        transcriber=DictationTranscriptionClient(
            router_base_url="http://127.0.0.1:21080/v1",
            http_client=err_client,
        ),
        on_submit=_submit,
    )
    await ctrl_err.start()
    err_wav = rec_err.wav_path
    assert err_wav is not None and err_wav.exists()
    res_err = await ctrl_err.stop()
    assert res_err.ok is False
    assert not err_wav.exists()

    await router_client.aclose()
    await err_client.aclose()


@pytest.mark.asyncio
async def test_bridge_tray_wish_capture_and_voice_note_no_socket_routes(tmp_path: Path) -> None:
    launched_dialogs: list[tuple[Path | None, str]] = []
    vn_toggles = 0
    vn_shutdown = False

    class _StubVoiceNote:
        recording = False

        async def toggle(self) -> Any:
            nonlocal vn_toggles
            vn_toggles += 1
            return SimpleNamespace(ok=True, recording=False)

        async def shutdown(self) -> None:
            nonlocal vn_shutdown
            vn_shutdown = True

    shot_path = tmp_path / "shot.png"
    shot_path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)

    async def _fake_wish_capture() -> tuple[int, dict[str, Any]]:
        return 200, {"ok": True, "path": str(shot_path)}

    svc = DesktopBridgeService(
        gateway_url="http://gateway",
        desktop_bridge_token="cb-tok",
        wish_capture_runner=_fake_wish_capture,
        wish_dialog_launcher=lambda p, src: launched_dialogs.append((p, src)),
        voice_note=cast(Any, _StubVoiceNote()),
        attachments_dir=tmp_path / "att",
    )

    # Zero voice/mic/record routes exposed on desktop-bridge.sock
    app = create_bridge_app(svc)
    route_paths = [str(getattr(r, "path", "")).lower() for r in app.routes]
    for bad in ("voice", "mic", "record", "dictat", "wish"):
        assert not any(bad in p for p in route_paths), (
            f"Unexpected socket route {bad}: {route_paths}"
        )

    # SNI tray actions dispatch strictly locally
    assert await svc.tray.handle_menu_click(MENU_ID_CAPTURE_WISH) is True
    assert launched_dialogs == [(shot_path, "tray")]

    assert await svc.tray.handle_menu_click(MENU_ID_VOICE_NOTE) is True
    assert vn_toggles == 1

    await svc.stop()
    assert vn_shutdown is True
