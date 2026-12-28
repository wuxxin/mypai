"""Phase 19 Track T2 unit tests for promoted Super+Shift+Y (Bio)-Feedback shortcut."""

from __future__ import annotations

from pathlib import Path

import pytest

from mypai.desktop import hotkey_setup as hs_mod
from mypai.desktop import shortcuts as sc_mod
from mypai.desktop.bridge import DesktopBridgeService
from mypai.desktop.hotkey_setup import (
    DEFAULT_BIOFEEDBACK_BINDING,
    DEFAULT_BIOFEEDBACK_ENTRY_PATH,
    DEFAULT_BIOFEEDBACK_NAME,
    build_arg_parser,
    default_biofeedback_command,
    default_hotkey_specs,
)
from mypai.desktop.shortcuts import (
    LOCKED_SHORTCUTS,
    SHORTCUT_ID_ATTENTION,
    SHORTCUT_ID_BIOFEEDBACK,
    SHORTCUT_ID_BOARD,
    SHORTCUT_ID_CAPTURE,
    SHORTCUT_ID_CHAT,
    SHORTCUT_ID_DICTATION,
    SHORTCUT_ID_SESSIONS,
    build_bind_shortcuts_payload,
)


def test_biofeedback_shortcut_promoted_and_reserved_placeholder_removed() -> None:
    assert not hasattr(sc_mod, "RESERVED_PHASE19_TRIGGER")
    assert "RESERVED_PHASE19_TRIGGER" not in sc_mod.__all__
    assert SHORTCUT_ID_BIOFEEDBACK == "mypai-biofeedback"
    assert "SHORTCUT_ID_BIOFEEDBACK" in sc_mod.__all__

    by_id = {spec.shortcut_id: spec for spec in LOCKED_SHORTCUTS}
    assert set(by_id.keys()) == {
        SHORTCUT_ID_ATTENTION,
        SHORTCUT_ID_CAPTURE,
        SHORTCUT_ID_BOARD,
        SHORTCUT_ID_CHAT,
        SHORTCUT_ID_SESSIONS,
        SHORTCUT_ID_BIOFEEDBACK,
        SHORTCUT_ID_DICTATION,
    }
    bio = by_id[SHORTCUT_ID_BIOFEEDBACK]
    assert bio.preferred_trigger == "LOGO+SHIFT+y"
    assert bio.gsettings_binding == "<Super><Shift>y"
    assert bio.human_label == "Super+Shift+Y"

    # Q remains strictly unbound (zero accidental window-close risk)
    assert not any(spec.preferred_trigger.lower().endswith("+q") for spec in LOCKED_SHORTCUTS)
    assert not any(spec.gsettings_binding.lower().endswith("q") for spec in LOCKED_SHORTCUTS)

    payload = build_bind_shortcuts_payload()
    payload_by_id = {entry[0]: entry[1] for entry in payload}
    assert SHORTCUT_ID_BIOFEEDBACK in payload_by_id
    assert payload_by_id[SHORTCUT_ID_BIOFEEDBACK]["preferred_trigger"].value == "LOGO+SHIFT+y"


def test_hotkey_setup_includes_biofeedback_slot_and_cli_option(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    specs = default_hotkey_specs()
    by_slot = {s.slot: s for s in specs}
    assert "biofeedback" in by_slot
    bio = by_slot["biofeedback"]
    assert bio.entry_path == DEFAULT_BIOFEEDBACK_ENTRY_PATH
    assert bio.name == DEFAULT_BIOFEEDBACK_NAME
    assert bio.binding == DEFAULT_BIOFEEDBACK_BINDING == "<Super><Shift>y"
    assert bio.command == default_biofeedback_command()
    assert bio.command.endswith("mypai-attention --biofeedback")

    parser = build_arg_parser()
    args = parser.parse_args(["--only", "biofeedback", "--check"])
    assert args.only == "biofeedback"
    selected = hs_mod._select_specs(args)
    assert len(selected) == 1
    assert selected[0].slot == "biofeedback"


@pytest.mark.asyncio
async def test_bridge_biofeedback_shortcut_triggers_checkin_and_focuses_attention(
    tmp_path: Path,
) -> None:
    events: list[str] = []

    async def _fake_biofeedback() -> None:
        events.append("biofeedback_checkin")

    async def _fake_attention() -> None:
        events.append("open_attention")

    svc = DesktopBridgeService(
        gateway_url="http://gateway",
        desktop_bridge_token="cb-tok",
        biofeedback_launcher=_fake_biofeedback,
        attention_launcher=_fake_attention,
        attachments_dir=tmp_path / "att",
    )

    await svc.handle_shortcut_activated(SHORTCUT_ID_BIOFEEDBACK)
    assert events == ["biofeedback_checkin", "open_attention"]
    await svc.stop()
