"""Tests for desktop hotkey setup (Super+Shift+Y -> mypai-dropdown --toggle)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from mypai.desktop.hotkey_setup import (
    DEFAULT_BINDING,
    DEFAULT_BOARD_ENTRY_PATH,
    DEFAULT_CAPTURE_ENTRY_PATH,
    DEFAULT_CHAT_BROWSER_ENTRY_PATH,
    DEFAULT_DICTATION_ENTRY_PATH,
    DEFAULT_ENTRY_PATH,
    DEFAULT_INBOX_DROPDOWN_ENTRY_PATH,
    DEFAULT_NAME,
    DEFAULT_SESSIONS_ENTRY_PATH,
    DEFAULT_VOICE_LIVE_ENTRY_PATH,
    DEFAULT_VOICE_NOTE_ENTRY_PATH,
    EXIT_NOT_CONFIGURED_OR_CONFLICT,
    EXIT_OK,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
HOTKEY_WRAPPER = REPO_ROOT / "bin" / "mypai-hotkey-setup"

_FAKE_GSETTINGS_SCRIPT = """#!/usr/bin/env python3
import ast
import json
import os
import sys
from pathlib import Path

state_path = Path(os.environ["FAKE_GSETTINGS_STATE"])
log_path = Path(os.environ["FAKE_GSETTINGS_LOG"])
state = json.loads(state_path.read_text(encoding="utf-8"))

args = sys.argv[1:]
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

op, schema, key = args[0], args[1], args[2]
MEDIA = "org.gnome.settings-daemon.plugins.media-keys"
ENTRY_PREFIX = "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:"

def fmt_str(v: str) -> str:
    esc = v.replace("\\\\", "\\\\\\\\").replace("'", "\\\\'")
    return f"'{esc}'"

def fmt_list(items: list[str]) -> str:
    if not items:
        return "@as []"
    return "[" + ", ".join(fmt_str(i) for i in items) + "]"

def parse_list(raw: str) -> list[str]:
    text = raw.strip()
    if text in ("", "@as []", "[]"):
        return []
    if text.startswith("@as "):
        text = text[4:].strip()
    return list(ast.literal_eval(text))

def parse_str(raw: str) -> str:
    text = raw.strip()
    if text.startswith("@s "):
        text = text[3:].strip()
    return ast.literal_eval(text) if text.startswith(("'", '"')) else text

if op == "get":
    if schema == MEDIA and key == "custom-keybindings":
        print(fmt_list(state.get("custom_keybindings", [])))
        raise SystemExit(0)
    if schema.startswith(ENTRY_PREFIX):
        p = schema[len(ENTRY_PREFIX):]
        print(fmt_str(state.get("entries", {}).get(p, {}).get(key, "")))
        raise SystemExit(0)
elif op == "set":
    val = args[3]
    if schema == MEDIA and key == "custom-keybindings":
        state["custom_keybindings"] = parse_list(val)
    elif schema.startswith(ENTRY_PREFIX):
        p = schema[len(ENTRY_PREFIX):]
        state.setdefault("entries", {}).setdefault(p, {})[key] = parse_str(val)
    else:
        raise SystemExit(1)
    state_path.write_text(json.dumps(state), encoding="utf-8")
    raise SystemExit(0)
elif op == "reset" and schema.startswith(ENTRY_PREFIX):
    p = schema[len(ENTRY_PREFIX):]
    state.get("entries", {}).get(p, {}).pop(key, None)
    state_path.write_text(json.dumps(state), encoding="utf-8")
    raise SystemExit(0)

print(f"unsupported: {args}", file=sys.stderr)
raise SystemExit(1)
"""


def _setup_mock_gsettings_env(
    tmp_path: Path,
    *,
    initial_paths: list[str] | None = None,
    initial_entries: dict[str, dict[str, str]] | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[dict[str, str], Path, Path, Path]:
    fake_home = tmp_path / "home"
    local_bin = fake_home / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    dd_bin = local_bin / "mypai-dropdown"
    for name in ("mypai-dropdown", "mypai-capture", "mypai-ui-open"):
        stub = local_bin / name
        stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        stub.chmod(0o755)

    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    gsettings = fake_bin / "gsettings"
    gsettings.write_text(_FAKE_GSETTINGS_SCRIPT, encoding="utf-8")
    gsettings.chmod(0o755)

    state_file = tmp_path / "gsettings_state.json"
    state_file.write_text(
        json.dumps(
            {
                "custom_keybindings": list(initial_paths or []),
                "entries": dict(initial_entries or {}),
            }
        ),
        encoding="utf-8",
    )
    log_file = tmp_path / "gsettings_calls.jsonl"
    log_file.write_text("", encoding="utf-8")

    env = {
        "HOME": str(fake_home),
        "XDG_DATA_HOME": str(fake_home / ".local" / "share"),
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "FAKE_GSETTINGS_STATE": str(state_file),
        "FAKE_GSETTINGS_LOG": str(log_file),
    }
    if extra_env:
        env.update(extra_env)
    return env, state_file, log_file, dd_bin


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
    assert "--status" in proc.stdout
    assert "--dry-run" in proc.stdout
    assert "--only" in proc.stdout
    assert "Super+Shift+Y" in proc.stdout


def test_hotkey_setup_install_dry_run_status_idempotent_remove(tmp_path: Path) -> None:
    unrelated_path = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/"
    unrelated_entry = {
        "name": "Terminal",
        "command": "gnome-terminal",
        "binding": "<Control><Alt>t",
    }
    env, state_file, log_file, attn_bin = _setup_mock_gsettings_env(
        tmp_path,
        initial_paths=[unrelated_path],
        initial_entries={unrelated_path: unrelated_entry},
    )

    def run_cli(
        *args: str, override_env: dict[str, str] | None = None
    ) -> tuple[int, dict[str, Any]]:
        run_env = {**env, **(override_env or {})}
        proc = subprocess.run(
            [str(HOTKEY_WRAPPER), *args],
            env=run_env,
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode, json.loads(proc.stdout)

    # 1. --status before install -> exit 1 (not configured)
    rc, status_pre = run_cli("--status", "--json")
    assert rc == EXIT_NOT_CONFIGURED_OR_CONFLICT
    assert status_pre["ok"] is False
    assert status_pre["installed"] is False

    # 2. --dry-run preview -> reports changed=True without mutating gsettings
    log_file.write_text("", encoding="utf-8")
    rc, dry_res = run_cli("--install", "--dry-run", "--json")
    assert rc == EXIT_OK
    assert dry_res["ok"] is True
    assert dry_res["dry_run"] is True
    assert dry_res["changed"] is True
    assert all(
        json.loads(line)[0] == "get"
        for line in log_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )
    assert json.loads(state_file.read_text(encoding="utf-8"))["custom_keybindings"] == [
        unrelated_path
    ]

    # 3. Real --install -> installs Super+Shift+A, preserving custom0
    rc, inst1 = run_cli("--install", "--json")
    assert rc == EXIT_OK
    assert inst1["ok"] is True
    assert inst1["installed"] is True
    assert inst1["changed"] is True
    assert inst1["command_exists"] is True
    assert inst1["binding"] == DEFAULT_BINDING

    state = json.loads(state_file.read_text(encoding="utf-8"))
    expected_mypai_paths = [
        DEFAULT_ENTRY_PATH,
        DEFAULT_INBOX_DROPDOWN_ENTRY_PATH,
        DEFAULT_CHAT_BROWSER_ENTRY_PATH,
        DEFAULT_BOARD_ENTRY_PATH,
        DEFAULT_CAPTURE_ENTRY_PATH,
        DEFAULT_SESSIONS_ENTRY_PATH,
        DEFAULT_DICTATION_ENTRY_PATH,
        DEFAULT_VOICE_NOTE_ENTRY_PATH,
        DEFAULT_VOICE_LIVE_ENTRY_PATH,
    ]
    assert state["custom_keybindings"] == [unrelated_path, *expected_mypai_paths]
    assert state["entries"][unrelated_path] == unrelated_entry
    assert state["entries"][DEFAULT_ENTRY_PATH] == {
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
    log_file.write_text("", encoding="utf-8")
    rc, inst2 = run_cli("--install", "--json")
    assert rc == EXIT_OK
    assert inst2["ok"] is True
    assert inst2["changed"] is False
    assert all(
        json.loads(line)[0] == "get"
        for line in log_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )

    # 6. --remove -> removes ONLY the MyPAI slot, preserving custom0
    rc, rem1 = run_cli("--remove", "--json")
    assert rc == EXIT_OK
    assert rem1["ok"] is True
    assert rem1["installed"] is False
    assert rem1["changed"] is True

    state_after = json.loads(state_file.read_text(encoding="utf-8"))
    assert state_after["custom_keybindings"] == [unrelated_path]
    assert state_after["entries"][unrelated_path] == unrelated_entry
    for p in expected_mypai_paths:
        assert state_after["entries"][p] == {}

    # 7. Second --remove -> idempotent (changed=False)
    rc, rem2 = run_cli("--remove", "--json")
    assert rc == EXIT_OK
    assert rem2["changed"] is False


def test_hotkey_setup_refuses_binding_conflict_atomically(tmp_path: Path) -> None:
    user_slot = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/"
    env, state_file, log_file, _attn_bin = _setup_mock_gsettings_env(
        tmp_path,
        initial_paths=[user_slot],
        initial_entries={
            user_slot: {
                "name": "Existing User App",
                "command": "/usr/bin/true",
                "binding": "<Super><Shift>A",  # case-insensitive conflict with attention binding
            }
        },
    )

    proc = subprocess.run(
        [str(HOTKEY_WRAPPER), "--install", "--json"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == EXIT_NOT_CONFIGURED_OR_CONFLICT
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["conflict_path"] == user_slot
    assert json.loads(state_file.read_text(encoding="utf-8"))["custom_keybindings"] == [user_slot]
    assert not any(
        json.loads(line)[0] == "set"
        for line in log_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )
