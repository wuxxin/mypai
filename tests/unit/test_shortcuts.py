"""Unit tests for Phase 21 locked left-hand German QWERTZ global shortcuts (§4.1)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from mypai.desktop import hotkey_setup as hs_mod
from mypai.desktop import shortcuts as sc_mod
from mypai.desktop.bridge import DesktopBridgeService
from mypai.desktop.hotkey_setup import (
    DEFAULT_CHAT_DROPDOWN_BINDING,
    DEFAULT_CHAT_DROPDOWN_ENTRY_PATH,
    DEFAULT_CHAT_DROPDOWN_NAME,
    build_arg_parser,
    default_dropdown_command,
    default_hotkey_specs,
)
from mypai.desktop.shortcuts import (
    LOCKED_SHORTCUTS,
    SHORTCUT_ID_BOARD,
    SHORTCUT_ID_CAPTURE,
    SHORTCUT_ID_CHAT_BROWSER,
    SHORTCUT_ID_CHAT_DROPDOWN,
    SHORTCUT_ID_DICTATION,
    SHORTCUT_ID_INBOX_DROPDOWN,
    SHORTCUT_ID_SESSIONS,
    SHORTCUT_ID_VOICE_LIVE,
    SHORTCUT_ID_VOICE_NOTE,
    build_bind_shortcuts_payload,
)


def test_locked_qwertz_shortcuts_match_phase21_spec_4_1() -> None:
    assert not hasattr(sc_mod, "SHORTCUT_ID_ATTENTION")
    assert not hasattr(sc_mod, "SHORTCUT_ID_BIOFEEDBACK")

    by_id = {spec.shortcut_id: spec for spec in LOCKED_SHORTCUTS}
    assert set(by_id.keys()) == {
        SHORTCUT_ID_CHAT_DROPDOWN,
        SHORTCUT_ID_INBOX_DROPDOWN,
        SHORTCUT_ID_CHAT_BROWSER,
        SHORTCUT_ID_BOARD,
        SHORTCUT_ID_CAPTURE,
        SHORTCUT_ID_SESSIONS,
        SHORTCUT_ID_DICTATION,
        SHORTCUT_ID_VOICE_NOTE,
        SHORTCUT_ID_VOICE_LIVE,
    }

    expected_triggers = {
        "mypai-chat-dropdown": ("LOGO+SHIFT+y", "<Super><Shift>y", "Super+Shift+Y"),
        "mypai-inbox-dropdown": ("LOGO+SHIFT+a", "<Super><Shift>a", "Super+Shift+A"),
        "mypai-chat-browser": ("LOGO+SHIFT+d", "<Super><Shift>d", "Super+Shift+D"),
        "mypai-board": ("LOGO+SHIFT+w", "<Super><Shift>w", "Super+Shift+W"),
        "mypai-capture": ("LOGO+SHIFT+s", "<Super><Shift>s", "Super+Shift+S"),
        "mypai-sessions": ("LOGO+SHIFT+x", "<Super><Shift>x", "Super+Shift+X"),
        "mypai-dictation": ("CTRL+ALT+space", "<Control><Alt>space", "Ctrl+Alt+Space"),
        "mypai-voice-note": ("LOGO+SHIFT+e", "<Super><Shift>e", "Super+Shift+E"),
        "mypai-voice-live": ("LOGO+SHIFT+c", "<Super><Shift>c", "Super+Shift+C"),
    }
    for sid, (trigger, gs_bind, human) in expected_triggers.items():
        spec = by_id[sid]
        assert spec.preferred_trigger == trigger
        assert spec.gsettings_binding == gs_bind
        assert spec.human_label == human

    # Q and right-hand 0 remain strictly unbound
    assert not any(spec.preferred_trigger.lower().endswith("+q") for spec in LOCKED_SHORTCUTS)
    assert not any(spec.gsettings_binding.lower().endswith("q") for spec in LOCKED_SHORTCUTS)
    assert not any(spec.preferred_trigger.lower().endswith("+0") for spec in LOCKED_SHORTCUTS)

    payload = build_bind_shortcuts_payload()
    payload_by_id = {entry[0]: entry[1] for entry in payload}
    assert set(payload_by_id.keys()) == set(expected_triggers.keys())
    assert payload_by_id[SHORTCUT_ID_CHAT_DROPDOWN]["preferred_trigger"].value == "LOGO+SHIFT+y"
    assert payload_by_id[SHORTCUT_ID_VOICE_NOTE]["preferred_trigger"].value == "LOGO+SHIFT+e"
    assert payload_by_id[SHORTCUT_ID_VOICE_LIVE]["preferred_trigger"].value == "LOGO+SHIFT+c"


def test_hotkey_setup_includes_all_phase21_slots_and_zero_attention_refs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    specs = default_hotkey_specs()
    by_slot = {s.slot: s for s in specs}
    assert set(by_slot.keys()) == {
        "chat-dropdown",
        "inbox-dropdown",
        "chat-browser",
        "board",
        "capture",
        "sessions",
        "dictation",
        "voice-note",
        "voice-live",
    }
    dd = by_slot["chat-dropdown"]
    assert dd.entry_path == DEFAULT_CHAT_DROPDOWN_ENTRY_PATH
    assert dd.name == DEFAULT_CHAT_DROPDOWN_NAME
    assert dd.binding == DEFAULT_CHAT_DROPDOWN_BINDING == "<Super><Shift>y"
    assert dd.command == default_dropdown_command("--toggle")
    assert by_slot["inbox-dropdown"].command == default_dropdown_command("--show inbox")
    assert by_slot["dictation"].binding == "<Control><Alt>space"
    assert "ToggleDictation" in by_slot["dictation"].command
    assert by_slot["voice-note"].binding == "<Super><Shift>e"
    assert "ToggleVoiceNote" in by_slot["voice-note"].command
    assert by_slot["voice-live"].command == default_dropdown_command("--voice-live")

    for spec in specs:
        assert "mypai-attention" not in spec.command
        assert "mypai-attention" not in spec.entry_path

    parser = build_arg_parser()
    args = parser.parse_args(["--only", "voice-live", "--check"])
    assert args.only == "voice-live"
    selected = hs_mod._select_specs(args)
    assert len(selected) == 1
    assert selected[0].slot == "voice-live"


@pytest.mark.asyncio
async def test_bridge_dispatches_all_9_phase21_shortcuts(tmp_path: Path) -> None:
    events: list[tuple[str, Any]] = []

    async def _fake_dropdown(method: str, focus_target: str) -> dict[str, Any]:
        events.append(("dropdown", (method, focus_target)))
        return {"ok": True}

    async def _fake_capture() -> tuple[int, dict[str, Any]]:
        events.append(("capture", None))
        return 200, {"ok": True}

    class _StubVoice:
        recording = False

        def __init__(self, tag: str) -> None:
            self._tag = tag

        async def toggle(self) -> Any:
            events.append((self._tag, None))
            return {"ok": True}

        async def shutdown(self) -> None:
            return None

    svc = DesktopBridgeService(
        gateway_url="http://gateway",
        desktop_bridge_token="cb-tok",
        dropdown_caller=_fake_dropdown,
        capture_runner=_fake_capture,
        dictation=cast(Any, _StubVoice("dictation")),
        voice_note=cast(Any, _StubVoice("voice_note")),
        attachments_dir=tmp_path / "att",
    )
    opened_ui: list[str] = []

    async def _fake_ui(next_path: str = "/ui") -> dict[str, Any]:
        opened_ui.append(next_path)
        events.append(("ui", next_path))
        return {"ok": True}

    svc.open_control_plane_ui = _fake_ui  # type: ignore[method-assign]

    for sid in (
        SHORTCUT_ID_CHAT_DROPDOWN,
        SHORTCUT_ID_INBOX_DROPDOWN,
        SHORTCUT_ID_CHAT_BROWSER,
        SHORTCUT_ID_BOARD,
        SHORTCUT_ID_CAPTURE,
        SHORTCUT_ID_SESSIONS,
        SHORTCUT_ID_DICTATION,
        SHORTCUT_ID_VOICE_NOTE,
        SHORTCUT_ID_VOICE_LIVE,
    ):
        await svc.handle_shortcut_activated(sid)

    assert events == [
        ("dropdown", ("Toggle", "")),
        ("dropdown", ("Show", "inbox")),
        ("ui", "/ui#/chat"),
        ("ui", "/ui#/board"),
        ("capture", None),
        ("ui", "/ui#/sessions"),
        ("dictation", None),
        ("voice_note", None),
        ("dropdown", ("ShowVoiceLive", "voice_live")),
    ]
    await svc.stop()
