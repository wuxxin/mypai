"""Hermetic unit tests for shared DesktopAudioCaptureController (mypai.desktop.audio_capture)
and biofeedback multi-intent helper (mypai.gateway.biofeedback.build_biofeedback_request_from_intent).
"""

from __future__ import annotations

import asyncio
import inspect
import os
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest

from mypai.desktop import dictation as dictation_mod
from mypai.desktop import voice_note as voice_note_mod
from mypai.desktop.audio_capture import (
    AudioCaptureError,
    DesktopAudioCaptureController,
    DictationTranscriptionClient,
    MediaMuteController,
    PipeWireAudioRecorder,
    SandboxForbiddenError,
)
from mypai.desktop.dictation import DictationController
from mypai.desktop.voice_note import DesktopVoiceNoteController
from mypai.gateway.biofeedback import build_biofeedback_request_from_intent


class _FakeRecorderProc:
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


def test_dictation_and_voice_note_deduplicate_capture_state_machine() -> None:
    """Verify dictation.py and voice_note.py delegate capture/timer state to audio_capture.py."""
    dict_src = inspect.getsource(dictation_mod)
    vn_src = inspect.getsource(voice_note_mod)
    for src in (dict_src, vn_src):
        assert "_cap_timer_runner" not in src
        assert "_cancel_cap_timer" not in src
        assert "DesktopAudioCaptureController" in src

    assert isinstance(DictationController().capture, DesktopAudioCaptureController)
    assert isinstance(DesktopVoiceNoteController().capture, DesktopAudioCaptureController)


@pytest.mark.asyncio
async def test_pipewire_recorder_prefers_pw_record_falls_back_to_parec_and_fails_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SANDBOX", raising=False)
    monkeypatch.delenv("SANDBOX_NAME", raising=False)

    runtime_dir = tmp_path / "rt"
    spawned: list[list[str]] = []

    async def _spawn(*cmd: str, **_kw: Any) -> _FakeRecorderProc:
        cmd_list = list(cmd)
        spawned.append(cmd_list)
        return _FakeRecorderProc(Path(cmd_list[-1]))

    # 1. pw-record primary
    rec_pw = PipeWireAudioRecorder(
        runtime_dir=runtime_dir,
        which=lambda n: f"/usr/bin/{n}" if n in ("pw-record", "parec") else None,
        process_spawner=_spawn,
    )
    wav1 = await rec_pw.start()
    assert rec_pw.backend == "pw-record"
    assert spawned[-1][:7] == [
        "/usr/bin/pw-record",
        "--rate",
        "16000",
        "--channels",
        "1",
        "--format",
        "s16",
    ]
    assert stat.S_IMODE(os.stat(runtime_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(wav1).st_mode) == 0o600
    stopped1 = await rec_pw.stop()
    assert stopped1 == wav1
    wav1.unlink(missing_ok=True)

    # 2. parec fallback when pw-record is absent
    rec_pa = PipeWireAudioRecorder(
        runtime_dir=runtime_dir,
        which=lambda n: "/usr/bin/parec" if n == "parec" else None,
        process_spawner=_spawn,
    )
    wav2 = await rec_pa.start()
    assert rec_pa.backend == "parec"
    assert spawned[-1][:5] == [
        "/usr/bin/parec",
        "--rate=16000",
        "--channels=1",
        "--format=s16le",
        "--file-format=wav",
    ]
    assert spawned[-1][-1] == str(wav2)
    stopped2 = await rec_pa.stop()
    assert stopped2 == wav2
    wav2.unlink(missing_ok=True)

    # 3. Neither pw-record nor parec -> AudioCaptureError and zero leaked temp WAV files
    rec_none = PipeWireAudioRecorder(
        runtime_dir=runtime_dir,
        which=lambda _n: None,
        process_spawner=_spawn,
    )
    with pytest.raises(AudioCaptureError, match="pw-record"):
        await rec_none.start()
    assert list(runtime_dir.glob("*.wav")) == []


@pytest.mark.asyncio
async def test_shared_capture_controller_safety_cap_rollback_and_sandbox_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SANDBOX", "mypai")
    with pytest.raises(SandboxForbiddenError):
        await DesktopAudioCaptureController().start()
    monkeypatch.delenv("SANDBOX", raising=False)
    monkeypatch.delenv("SANDBOX_NAME", raising=False)

    runtime_dir = tmp_path / "rt-cap"
    cap_triggered = asyncio.Event()
    states: list[bool] = []
    mute_ops: list[str] = []

    class _TrackMute(MediaMuteController):
        async def mute_and_pause(self) -> Any:
            mute_ops.append("mute")
            return await super().mute_and_pause()

        async def restore(self) -> Any:
            mute_ops.append("restore")
            return await super().restore()

    async def _spawn(*cmd: str, **_kw: Any) -> _FakeRecorderProc:
        return _FakeRecorderProc(Path(cmd[-1]))

    router_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"text": "Auto stopped text.", "raw_text": "raw"})
        ),
        base_url="http://127.0.0.1:21080",
    )

    cap_results: list[str] = []

    async def _on_cap() -> None:
        was_active, tr, err = await ctrl.stop_and_transcribe()
        assert was_active is True and err is None and tr is not None
        cap_results.append(tr.text)
        cap_triggered.set()

    ctrl = DesktopAudioCaptureController(
        label="TestCapture",
        media_mute=_TrackMute(which=lambda _n: None),
        recorder=PipeWireAudioRecorder(
            runtime_dir=runtime_dir,
            which=lambda n: "/usr/bin/pw-record" if n == "pw-record" else None,
            process_spawner=_spawn,
        ),
        transcriber=DictationTranscriptionClient(
            router_base_url="http://127.0.0.1:21080/v1",
            http_client=router_client,
        ),
        max_duration_seconds=1.0,
        on_state_changed=states.append,
        on_cap_reached=_on_cap,
    )
    # Speed up cap timer strictly for hermetic test speed
    ctrl._max_duration_seconds = 0.05

    ok, err = await ctrl.start()
    assert ok is True and err is None
    assert ctrl.recording is True
    await asyncio.wait_for(cap_triggered.wait(), timeout=1.0)
    assert ctrl.recording is False
    assert cap_results == ["Auto stopped text."]
    assert states == [True, False]
    assert mute_ops == ["mute", "restore"]
    assert list(runtime_dir.glob("*.wav")) == []

    # Idle stop is a safe no-op
    was_active, tr_idle, err_idle = await ctrl.stop_and_transcribe()
    assert was_active is False and tr_idle is None and err_idle is None

    await router_client.aclose()


def test_build_biofeedback_request_from_intent_ssot_validation() -> None:
    """Verify biofeedback.py SSOT helper handles symptom inference, zero-mind rejection & fail-closed."""
    # Headache with omitted numeric pain -> infers front_head + intensity 3 ("pounding")
    req_headache = build_biofeedback_request_from_intent(
        {"mind": None, "body": None, "regions": [], "note": "pounding headache on forehead"},
        source="voice:desktop_voice_note",
    )
    assert req_headache is not None
    assert req_headache.body == 3
    assert "front_head" in req_headache.regions
    assert req_headache.source == "voice:desktop_voice_note"

    # Mild neck stiffness -> intensity 1 + back_neck
    req_neck = build_biofeedback_request_from_intent(
        {"note": "mild neck tension after desk work"},
        source="voice:signal_voice_note",
    )
    assert req_neck is not None
    assert req_neck.body == 1
    assert "back_neck" in req_neck.regions

    # Invalid zero mind is safely dropped; valid body is kept
    req_zero_mind = build_biofeedback_request_from_intent(
        {"mind": 0, "body": 2, "regions": ["lower_back"], "note": "sore back"},
    )
    assert req_zero_mind is not None
    assert req_zero_mind.mind is None
    assert req_zero_mind.body == 2
    assert req_zero_mind.regions == ["lower_back"]

    # Non-biofeedback empty payload -> fail-closed None (never fabricates bogus record)
    assert build_biofeedback_request_from_intent({"note": "buy milk tomorrow"}) is None
    assert build_biofeedback_request_from_intent(None, fallback_note="hello world") is None
