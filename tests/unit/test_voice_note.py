"""Offline unit tests for extracted DesktopVoiceNoteController (mypai.desktop.voice_note)."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from mypai.desktop.dictation import (
    DictationTranscriptionClient,
    MediaMuteController,
    PipeWireAudioRecorder,
    SandboxForbiddenError,
)
from mypai.desktop.voice_note import (
    VOICE_NOTE_SURFACE,
    DesktopVoiceNoteController,
    VoiceNoteCaptureResult,
    format_voice_note_receipt,
)


def _make_fake_spawner() -> Any:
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

    return _spawn


def test_voice_note_module_has_zero_gtk_or_attention_gui_dependencies() -> None:
    assert "mypai.desktop.attention_gui" not in sys.modules
    assert "gi.repository.Gtk" not in sys.modules
    assert VOICE_NOTE_SURFACE == "gnome-webview"
    assert "Unified Chat" in format_voice_note_receipt(
        VoiceNoteCaptureResult(ok=True, transcript="hello", route="chat")
    )


@pytest.mark.asyncio
async def test_voice_note_chat_route_auto_pops_quake_dropdown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Target Architecture §8 zone 4: voice note routed to chat auto-pops Quake console."""
    monkeypatch.delenv("SANDBOX", raising=False)
    monkeypatch.delenv("SANDBOX_NAME", raising=False)

    runtime_dir = tmp_path / "rt"
    submitted: list[dict[str, Any]] = []
    dropdown_opens: list[str] = []
    notices: list[tuple[str, str]] = []

    router_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json={"text": "Summarize today's meetings.", "raw_text": "uh summarize meetings"},
            )
        ),
        base_url="http://127.0.0.1:21080",
    )

    async def _submit(payload: dict[str, Any]) -> dict[str, Any]:
        submitted.append(payload)
        return {"ok": True, "route": "chat", "target_entity_id": "CT-101"}

    async def _open_dropdown(target: str) -> dict[str, Any]:
        dropdown_opens.append(target)
        return {"ok": True, "visible": True}

    async def _notify(title: str, body: str) -> None:
        notices.append((title, body))

    rec = PipeWireAudioRecorder(
        runtime_dir=runtime_dir,
        which=lambda n: "/usr/bin/pw-record" if n == "pw-record" else None,
        process_spawner=_make_fake_spawner(),
    )
    ctrl = DesktopVoiceNoteController(
        media_mute=MediaMuteController(which=lambda _n: None),
        recorder=rec,
        transcriber=DictationTranscriptionClient(
            router_base_url="http://127.0.0.1:21080/v1",
            http_client=router_client,
        ),
        on_submit=_submit,
        on_open_dropdown=_open_dropdown,
        on_notify=_notify,
    )

    r1 = await ctrl.toggle()
    assert r1.ok is True and r1.recording is True
    assert stat.S_IMODE(os.stat(runtime_dir).st_mode) == 0o700
    wav_path = rec.wav_path
    assert wav_path is not None and wav_path.exists()
    assert stat.S_IMODE(os.stat(wav_path).st_mode) == 0o600

    r2 = await ctrl.toggle()
    assert r2.ok is True
    assert r2.route == "chat"
    assert r2.dropdown_opened is True
    assert not wav_path.exists()
    assert dropdown_opens == ["chat"]
    assert submitted[0]["source"] == "desktop"
    assert submitted[0]["surface"] == "gnome-webview"
    assert submitted[0]["metadata"]["surface"] == "gnome-webview"
    assert "Unified Chat (CT-101)" in notices[-1][1]

    await router_client.aclose()


@pytest.mark.asyncio
async def test_voice_note_non_chat_routes_do_not_auto_pop_dropdown_and_sandbox_blocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SANDBOX", "mypai")
    with pytest.raises(SandboxForbiddenError):
        await DesktopVoiceNoteController().start()
    monkeypatch.delenv("SANDBOX", raising=False)
    monkeypatch.delenv("SANDBOX_NAME", raising=False)

    dropdown_opens: list[str] = []
    router_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200, json={"text": "Add task to board.", "raw_text": "add task"}
            )
        ),
        base_url="http://127.0.0.1:21080",
    )

    async def _submit(_payload: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "route": "board", "target_entity_id": "WK-001", "auto_filed": True}

    async def _open_dropdown(target: str) -> dict[str, Any]:
        dropdown_opens.append(target)
        return {"ok": True}

    ctrl = DesktopVoiceNoteController(
        media_mute=MediaMuteController(which=lambda _n: None),
        recorder=PipeWireAudioRecorder(
            runtime_dir=tmp_path / "rt",
            which=lambda n: "/usr/bin/pw-record" if n == "pw-record" else None,
            process_spawner=_make_fake_spawner(),
        ),
        transcriber=DictationTranscriptionClient(
            router_base_url="http://127.0.0.1:21080/v1",
            http_client=router_client,
        ),
        on_submit=_submit,
        on_open_dropdown=_open_dropdown,
    )

    await ctrl.start()
    res = await ctrl.stop()
    assert res.ok is True
    assert res.route == "board"
    assert res.dropdown_opened is False
    assert dropdown_opens == []

    # Shutdown while recording still restores mute and unlinks WAV
    await ctrl.start()
    await ctrl.shutdown()
    assert ctrl.recording is False
    assert list((tmp_path / "rt").glob("*.wav")) == []

    await router_client.aclose()
