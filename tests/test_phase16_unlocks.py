"""Tests for desktop hotkey setup (Super+Shift+< -> mypai-dropdown --toggle)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mypai.desktop import hotkey_setup as hs_mod
from mypai.desktop.hotkey_setup import (
    CUSTOM_KEYBINDING_SCHEMA,
    CUSTOM_KEYBINDINGS_KEY,
    DEFAULT_BINDING,
    DEFAULT_CAPTURE_ENTRY_PATH,
    DEFAULT_CONSOLE_MODE_ENTRY_PATH,
    DEFAULT_DICTATION_ENTRY_PATH,
    DEFAULT_ENTRY_PATH,
    DEFAULT_INBOX_DROPDOWN_ENTRY_PATH,
    DEFAULT_NAME,
    DEFAULT_VOICE_LIVE_ENTRY_PATH,
    DEFAULT_VOICE_NOTE_ENTRY_PATH,
    EXIT_NOT_CONFIGURED_OR_CONFLICT,
    EXIT_OK,
    format_gvariant_str,
    format_gvariant_str_list,
    parse_gvariant_str,
    parse_gvariant_str_list,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
HOTKEY_WRAPPER = REPO_ROOT / "bin" / "mypai-hotkey-setup"


class _InMemoryGSettings:
    """Fast deterministic in-memory gsettings CLI double preserving full call logs."""

    def __init__(
        self,
        *,
        initial_paths: list[str] | None = None,
        initial_entries: dict[str, dict[str, str]] | None = None,
    ) -> None:
        self.custom_keybindings: list[str] = list(initial_paths or [])
        self.entries: dict[str, dict[str, str]] = {
            k: dict(v) for k, v in (initial_entries or {}).items()
        }
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        args = list(cmd[1:])
        self.calls.append(args)
        op, schema, key = args[0], args[1], args[2]
        entry_prefix = f"{CUSTOM_KEYBINDING_SCHEMA}:"

        if op == "get":
            if schema == hs_mod.MEDIA_KEYS_SCHEMA and key == CUSTOM_KEYBINDINGS_KEY:
                return SimpleNamespace(
                    returncode=0,
                    stdout=format_gvariant_str_list(self.custom_keybindings) + "\n",
                    stderr="",
                )
            if schema.startswith(entry_prefix):
                path = schema[len(entry_prefix) :]
                val = self.entries.get(path, {}).get(key, "")
                return SimpleNamespace(
                    returncode=0,
                    stdout=format_gvariant_str(val) + "\n",
                    stderr="",
                )
        elif op == "set":
            raw_val = args[3]
            if schema == hs_mod.MEDIA_KEYS_SCHEMA and key == CUSTOM_KEYBINDINGS_KEY:
                self.custom_keybindings = parse_gvariant_str_list(raw_val)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if schema.startswith(entry_prefix):
                path = schema[len(entry_prefix) :]
                self.entries.setdefault(path, {})[key] = parse_gvariant_str(raw_val)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
        elif op == "reset" and schema.startswith(entry_prefix):
            path = schema[len(entry_prefix) :]
            self.entries.get(path, {}).pop(key, None)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        return SimpleNamespace(returncode=1, stdout="", stderr=f"unsupported: {args}")


def _setup_mock_gsettings_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    initial_paths: list[str] | None = None,
    initial_entries: dict[str, dict[str, str]] | None = None,
) -> tuple[_InMemoryGSettings, Path]:
    fake_home = tmp_path / "home"
    local_bin = fake_home / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    dd_bin = local_bin / "mypai-dropdown"
    for name in ("mypai-dropdown", "mypai-capture", "mypai-ui-open"):
        stub = local_bin / name
        stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        stub.chmod(0o755)

    store = _InMemoryGSettings(
        initial_paths=initial_paths,
        initial_entries=initial_entries,
    )
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("XDG_DATA_HOME", str(fake_home / ".local" / "share"))
    monkeypatch.setattr(
        hs_mod.shutil,
        "which",
        lambda n: f"/usr/bin/{n}" if n in ("gsettings", "busctl") else None,
    )
    monkeypatch.setattr(hs_mod.subprocess, "run", store)
    return store, dd_bin


def test_hotkey_setup_help_mentions_dropdown_and_status(tmp_path: Path) -> None:
    assert HOTKEY_WRAPPER.is_file()
    assert os.access(HOTKEY_WRAPPER, os.X_OK)
    env = {**os.environ, "XDG_DATA_HOME": str(tmp_path / "empty-xdg")}
    env.pop("PYTHONPATH", None)
    proc = subprocess.run(
        [str(HOTKEY_WRAPPER), "--help"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--mood-binding" not in proc.stdout
    assert "--check" in proc.stdout
    assert "--remove" in proc.stdout
    assert "--status" in proc.stdout
    assert "--dry-run" in proc.stdout
    assert "--only" in proc.stdout
    assert "Super+Shift+</A/Y/S/E/C" in proc.stdout


def test_hotkey_setup_install_dry_run_status_idempotent_remove(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    unrelated_path = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/"
    unrelated_entry = {
        "name": "Terminal",
        "command": "gnome-terminal",
        "binding": "<Control><Alt>t",
    }
    store, attn_bin = _setup_mock_gsettings_env(
        tmp_path,
        monkeypatch,
        initial_paths=[unrelated_path],
        initial_entries={unrelated_path: unrelated_entry},
    )

    def run_cli(*args: str) -> tuple[int, dict[str, Any]]:
        rc = hs_mod.main(list(args))
        return rc, json.loads(capsys.readouterr().out)

    # 1. --status before install -> exit 1 (not configured)
    rc, status_pre = run_cli("--status", "--json")
    assert rc == EXIT_NOT_CONFIGURED_OR_CONFLICT
    assert status_pre["ok"] is False
    assert status_pre["installed"] is False

    # 2. --dry-run preview -> reports changed=True without mutating gsettings
    store.calls.clear()
    rc, dry_res = run_cli("--install", "--dry-run", "--json")
    assert rc == EXIT_OK
    assert dry_res["ok"] is True
    assert dry_res["dry_run"] is True
    assert dry_res["changed"] is True
    assert all(call[0] == "get" for call in store.calls)
    assert store.custom_keybindings == [unrelated_path]

    # 3. Real --install -> installs all 7 M22 slots, preserving custom0
    rc, inst1 = run_cli("--install", "--json")
    assert rc == EXIT_OK
    assert inst1["ok"] is True
    assert inst1["installed"] is True
    assert inst1["changed"] is True
    assert inst1["command_exists"] is True
    assert inst1["binding"] == DEFAULT_BINDING

    expected_mypai_paths = [
        DEFAULT_ENTRY_PATH,
        DEFAULT_INBOX_DROPDOWN_ENTRY_PATH,
        DEFAULT_CONSOLE_MODE_ENTRY_PATH,
        DEFAULT_CAPTURE_ENTRY_PATH,
        DEFAULT_DICTATION_ENTRY_PATH,
        DEFAULT_VOICE_NOTE_ENTRY_PATH,
        DEFAULT_VOICE_LIVE_ENTRY_PATH,
    ]
    assert store.custom_keybindings == [unrelated_path, *expected_mypai_paths]
    assert store.entries[unrelated_path] == unrelated_entry
    assert store.entries[DEFAULT_ENTRY_PATH] == {
        "name": DEFAULT_NAME,
        "command": f"{attn_bin} --toggle",
        "binding": DEFAULT_BINDING,
    }

    # 4. --status after install -> exit 0
    rc, status_post = run_cli("--status", "--json")
    assert rc == EXIT_OK
    assert status_post["ok"] is True
    assert status_post["installed"] is True

    # 5. Second --install -> strictly idempotent (zero set/reset calls)
    store.calls.clear()
    rc, inst2 = run_cli("--install", "--json")
    assert rc == EXIT_OK
    assert inst2["ok"] is True
    assert inst2["changed"] is False
    assert all(call[0] == "get" for call in store.calls)

    # 6. --remove -> removes ONLY the MyPAI slots, preserving custom0
    rc, rem1 = run_cli("--remove", "--json")
    assert rc == EXIT_OK
    assert rem1["ok"] is True
    assert rem1["installed"] is False
    assert rem1["changed"] is True

    assert store.custom_keybindings == [unrelated_path]
    assert store.entries[unrelated_path] == unrelated_entry
    for p in expected_mypai_paths:
        assert store.entries[p] == {}

    # 7. Second --remove -> idempotent (changed=False)
    rc, rem2 = run_cli("--remove", "--json")
    assert rc == EXIT_OK
    assert rem2["changed"] is False


def test_hotkey_setup_refuses_binding_conflict_atomically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    user_slot = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/"
    store, _attn_bin = _setup_mock_gsettings_env(
        tmp_path,
        monkeypatch,
        initial_paths=[user_slot],
        initial_entries={
            user_slot: {
                "name": "Existing User App",
                "command": "/usr/bin/true",
                "binding": "<Super><Shift>A",  # case-insensitive conflict with attention binding
            }
        },
    )

    rc = hs_mod.main(["--install", "--json"])
    assert rc == EXIT_NOT_CONFIGURED_OR_CONFLICT
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["conflict_path"] == user_slot
    assert store.custom_keybindings == [user_slot]
    assert not any(call[0] == "set" for call in store.calls)
