"""Explicit opt-in GNOME global hotkey helper for MyPAI left-hand QWERTZ shortcuts.

Idempotently registers MyPAI GNOME custom shortcuts inside
``org.gnome.settings-daemon.plugins.media-keys`` ``custom-keybindings``
using ``gsettings`` as a scripted fallback when XDG ``GlobalShortcuts`` portal
binding is unavailable or declined, without clobbering existing user shortcuts:

- ``Super+Shift+Y`` (``<Super><Shift>y``) -> ``~/.local/bin/mypai-dropdown --toggle``
- ``Super+Shift+A`` (``<Super><Shift>a``) -> ``~/.local/bin/mypai-dropdown --show inbox``
- ``Super+Shift+D`` (``<Super><Shift>d``) -> ``~/.local/bin/mypai-ui-open /ui#/chat``
- ``Super+Shift+W`` (``<Super><Shift>w``) -> ``~/.local/bin/mypai-ui-open /ui#/board``
- ``Super+Shift+S`` (``<Super><Shift>s``) -> ``~/.local/bin/mypai-capture``
- ``Super+Shift+X`` (``<Super><Shift>x``) -> ``~/.local/bin/mypai-ui-open /ui#/sessions``
- ``Ctrl+Alt+Space`` (``<Control><Alt>space``) -> ``busctl --user call org.mypai.DesktopBridge /org/mypai/DesktopBridge org.mypai.DesktopBridge ToggleDictation``
- ``Super+Shift+E`` (``<Super><Shift>e``) -> ``busctl --user call org.mypai.DesktopBridge /org/mypai/DesktopBridge org.mypai.DesktopBridge ToggleVoiceNote``
- ``Super+Shift+C`` (``<Super><Shift>c``) -> ``~/.local/bin/mypai-dropdown --voice-live``

``Q`` is never bound (zero close risk).
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

MEDIA_KEYS_SCHEMA = "org.gnome.settings-daemon.plugins.media-keys"
CUSTOM_KEYBINDING_SCHEMA = "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding"
CUSTOM_KEYBINDINGS_KEY = "custom-keybindings"

DEFAULT_CHAT_DROPDOWN_ENTRY_PATH = (
    "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/mypai-chat-dropdown/"
)
DEFAULT_CHAT_DROPDOWN_NAME = "MyPAI Toggle Quake Unified Chat"
DEFAULT_CHAT_DROPDOWN_BINDING = "<Super><Shift>y"

DEFAULT_ENTRY_PATH = DEFAULT_CHAT_DROPDOWN_ENTRY_PATH
DEFAULT_NAME = DEFAULT_CHAT_DROPDOWN_NAME
DEFAULT_BINDING = DEFAULT_CHAT_DROPDOWN_BINDING

DEFAULT_INBOX_DROPDOWN_ENTRY_PATH = (
    "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/mypai-inbox-dropdown/"
)
DEFAULT_INBOX_DROPDOWN_NAME = "MyPAI Approvals & Actionable Inbox"
DEFAULT_INBOX_DROPDOWN_BINDING = "<Super><Shift>a"

DEFAULT_CHAT_BROWSER_ENTRY_PATH = (
    "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/mypai-chat-browser/"
)
DEFAULT_CHAT_BROWSER_NAME = "MyPAI Unified Chat (Browser)"
DEFAULT_CHAT_BROWSER_BINDING = "<Super><Shift>d"

DEFAULT_BOARD_ENTRY_PATH = (
    "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/mypai-board/"
)
DEFAULT_BOARD_NAME = "MyPAI Work Board"
DEFAULT_BOARD_BINDING = "<Super><Shift>w"

DEFAULT_CAPTURE_ENTRY_PATH = (
    "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/mypai-capture/"
)
DEFAULT_CAPTURE_NAME = "MyPAI Screen Capture"
DEFAULT_CAPTURE_BINDING = "<Super><Shift>s"

DEFAULT_SESSIONS_ENTRY_PATH = (
    "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/mypai-sessions/"
)
DEFAULT_SESSIONS_NAME = "MyPAI Sessions & Telemetry"
DEFAULT_SESSIONS_BINDING = "<Super><Shift>x"

DEFAULT_DICTATION_ENTRY_PATH = (
    "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/mypai-dictation/"
)
DEFAULT_DICTATION_NAME = "MyPAI Dictate, Clean & Paste"
DEFAULT_DICTATION_BINDING = "<Control><Alt>space"

DEFAULT_VOICE_NOTE_ENTRY_PATH = (
    "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/mypai-voice-note/"
)
DEFAULT_VOICE_NOTE_NAME = "MyPAI Inbound Voice Note"
DEFAULT_VOICE_NOTE_BINDING = "<Super><Shift>e"

DEFAULT_VOICE_LIVE_ENTRY_PATH = (
    "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/mypai-voice-live/"
)
DEFAULT_VOICE_LIVE_NAME = "MyPAI Live Voice Chat & Coaching"
DEFAULT_VOICE_LIVE_BINDING = "<Super><Shift>c"

ENV_CHAT_DROPDOWN_HOTKEY = "MYPAI_CHAT_DROPDOWN_HOTKEY"
ENV_INBOX_DROPDOWN_HOTKEY = "MYPAI_INBOX_DROPDOWN_HOTKEY"
ENV_CHAT_BROWSER_HOTKEY = "MYPAI_CHAT_BROWSER_HOTKEY"
ENV_BOARD_HOTKEY = "MYPAI_BOARD_HOTKEY"
ENV_CAPTURE_HOTKEY = "MYPAI_CAPTURE_HOTKEY"
ENV_SESSIONS_HOTKEY = "MYPAI_SESSIONS_HOTKEY"
ENV_DICTATION_HOTKEY = "MYPAI_DICTATION_HOTKEY"
ENV_VOICE_NOTE_HOTKEY = "MYPAI_VOICE_NOTE_HOTKEY"
ENV_VOICE_LIVE_HOTKEY = "MYPAI_VOICE_LIVE_HOTKEY"

EXIT_OK = 0
EXIT_NOT_CONFIGURED_OR_CONFLICT = 1
EXIT_ENV_ERROR = 2

__all__ = [
    "CUSTOM_KEYBINDINGS_KEY",
    "CUSTOM_KEYBINDING_SCHEMA",
    "DEFAULT_BINDING",
    "DEFAULT_BOARD_BINDING",
    "DEFAULT_BOARD_ENTRY_PATH",
    "DEFAULT_BOARD_NAME",
    "DEFAULT_CAPTURE_BINDING",
    "DEFAULT_CAPTURE_ENTRY_PATH",
    "DEFAULT_CAPTURE_NAME",
    "DEFAULT_CHAT_BROWSER_BINDING",
    "DEFAULT_CHAT_BROWSER_ENTRY_PATH",
    "DEFAULT_CHAT_BROWSER_NAME",
    "DEFAULT_CHAT_DROPDOWN_BINDING",
    "DEFAULT_CHAT_DROPDOWN_ENTRY_PATH",
    "DEFAULT_CHAT_DROPDOWN_NAME",
    "DEFAULT_DICTATION_BINDING",
    "DEFAULT_DICTATION_ENTRY_PATH",
    "DEFAULT_DICTATION_NAME",
    "DEFAULT_ENTRY_PATH",
    "DEFAULT_INBOX_DROPDOWN_BINDING",
    "DEFAULT_INBOX_DROPDOWN_ENTRY_PATH",
    "DEFAULT_INBOX_DROPDOWN_NAME",
    "DEFAULT_NAME",
    "DEFAULT_SESSIONS_BINDING",
    "DEFAULT_SESSIONS_ENTRY_PATH",
    "DEFAULT_SESSIONS_NAME",
    "DEFAULT_VOICE_LIVE_BINDING",
    "DEFAULT_VOICE_LIVE_ENTRY_PATH",
    "DEFAULT_VOICE_LIVE_NAME",
    "DEFAULT_VOICE_NOTE_BINDING",
    "DEFAULT_VOICE_NOTE_ENTRY_PATH",
    "DEFAULT_VOICE_NOTE_NAME",
    "ENV_BOARD_HOTKEY",
    "ENV_CAPTURE_HOTKEY",
    "ENV_CHAT_BROWSER_HOTKEY",
    "ENV_CHAT_DROPDOWN_HOTKEY",
    "ENV_DICTATION_HOTKEY",
    "ENV_INBOX_DROPDOWN_HOTKEY",
    "ENV_SESSIONS_HOTKEY",
    "ENV_VOICE_LIVE_HOTKEY",
    "ENV_VOICE_NOTE_HOTKEY",
    "EXIT_ENV_ERROR",
    "EXIT_NOT_CONFIGURED_OR_CONFLICT",
    "EXIT_OK",
    "HotkeySetupError",
    "HotkeySpec",
    "HotkeyStatus",
    "MEDIA_KEYS_SCHEMA",
    "build_arg_parser",
    "check_hotkey",
    "check_hotkeys",
    "default_bridge_dbus_command",
    "default_capture_command",
    "default_dropdown_command",
    "default_hotkey_specs",
    "default_ui_open_command",
    "format_gvariant_str",
    "format_gvariant_str_list",
    "install_hotkey",
    "install_hotkeys",
    "main",
    "normalize_binding",
    "parse_gvariant_str",
    "parse_gvariant_str_list",
    "remove_hotkey",
    "remove_hotkeys",
]


class HotkeySetupError(RuntimeError):
    """Raised when ``gsettings`` is unavailable or returns an error."""


@dataclass(frozen=True)
class HotkeySpec:
    """Declarative specification for one GNOME custom shortcut slot."""

    slot: str
    entry_path: str
    name: str
    binding: str
    command: str


@dataclass(frozen=True)
class HotkeyStatus:
    """Structured result for ``--install``, ``--check``/``--status``, and ``--remove``."""

    ok: bool
    action: str
    installed: bool
    changed: bool
    entry_path: str
    name: str
    binding: str
    command: str
    command_exists: bool
    custom_keybindings: list[str]
    message: str
    conflict_path: str | None = None
    dry_run: bool = False


def default_dropdown_command(action_args: str = "--toggle") -> str:
    """Return the canonical host command for ``mypai-dropdown``."""
    base = str(Path.home() / ".local" / "bin" / "mypai-dropdown")
    clean = action_args.strip()
    return f"{base} {clean}" if clean else base


def default_capture_command() -> str:
    """Return the canonical host path for ``mypai-capture``."""
    return str(Path.home() / ".local" / "bin" / "mypai-capture")


def default_ui_open_command(hash_route: str = "") -> str:
    """Return the canonical host command for ``mypai-ui-open`` targeting a WebUI hash route."""
    base = str(Path.home() / ".local" / "bin" / "mypai-ui-open")
    clean = hash_route.strip()
    if not clean:
        return base
    if clean.startswith("#"):
        clean = f"/ui{clean}"
    return f"{base} {clean}"


def default_bridge_dbus_command(method: str) -> str:
    """Return a host session D-Bus ``busctl`` invocation for ``org.mypai.DesktopBridge``."""
    return (
        "busctl --user call org.mypai.DesktopBridge "
        f"/org/mypai/DesktopBridge org.mypai.DesktopBridge {method.strip()}"
    )


def _command_executable_exists(command: str) -> bool:
    """Check whether the executable referenced by a shortcut command exists."""
    cleaned = command.strip()
    if not cleaned:
        return False
    try:
        tokens = shlex.split(cleaned)
    except ValueError:
        tokens = cleaned.split()
    if not tokens:
        return False
    exe = tokens[0]
    if "/" in exe or exe.startswith("~"):
        return Path(exe).expanduser().is_file()
    return shutil.which(exe) is not None


def default_hotkey_specs(
    *,
    chat_dropdown_binding: str | None = None,
    chat_dropdown_command: str | None = None,
    chat_dropdown_name: str = DEFAULT_CHAT_DROPDOWN_NAME,
    chat_dropdown_path: str = DEFAULT_CHAT_DROPDOWN_ENTRY_PATH,
    inbox_dropdown_binding: str | None = None,
    inbox_dropdown_command: str | None = None,
    chat_browser_binding: str | None = None,
    chat_browser_command: str | None = None,
    board_binding: str | None = None,
    board_command: str | None = None,
    capture_binding: str | None = None,
    capture_command: str | None = None,
    sessions_binding: str | None = None,
    sessions_command: str | None = None,
    dictation_binding: str | None = None,
    dictation_command: str | None = None,
    voice_note_binding: str | None = None,
    voice_note_command: str | None = None,
    voice_live_binding: str | None = None,
    voice_live_command: str | None = None,
) -> list[HotkeySpec]:
    """Build all 9 canonical locked left-hand German QWERTZ MyPAI GNOME custom shortcut specs."""
    eff_chat_dd = (
        chat_dropdown_binding
        or os.environ.get(ENV_CHAT_DROPDOWN_HOTKEY, "").strip()
        or DEFAULT_CHAT_DROPDOWN_BINDING
    ).strip()
    eff_inbox_dd = (
        inbox_dropdown_binding
        or os.environ.get(ENV_INBOX_DROPDOWN_HOTKEY, "").strip()
        or DEFAULT_INBOX_DROPDOWN_BINDING
    ).strip()
    eff_chat_br = (
        chat_browser_binding
        or os.environ.get(ENV_CHAT_BROWSER_HOTKEY, "").strip()
        or DEFAULT_CHAT_BROWSER_BINDING
    ).strip()
    eff_board = (
        board_binding or os.environ.get(ENV_BOARD_HOTKEY, "").strip() or DEFAULT_BOARD_BINDING
    ).strip()
    eff_capture = (
        capture_binding or os.environ.get(ENV_CAPTURE_HOTKEY, "").strip() or DEFAULT_CAPTURE_BINDING
    ).strip()
    eff_sessions = (
        sessions_binding
        or os.environ.get(ENV_SESSIONS_HOTKEY, "").strip()
        or DEFAULT_SESSIONS_BINDING
    ).strip()
    eff_dictation = (
        dictation_binding
        or os.environ.get(ENV_DICTATION_HOTKEY, "").strip()
        or DEFAULT_DICTATION_BINDING
    ).strip()
    eff_voice_note = (
        voice_note_binding
        or os.environ.get(ENV_VOICE_NOTE_HOTKEY, "").strip()
        or DEFAULT_VOICE_NOTE_BINDING
    ).strip()
    eff_voice_live = (
        voice_live_binding
        or os.environ.get(ENV_VOICE_LIVE_HOTKEY, "").strip()
        or DEFAULT_VOICE_LIVE_BINDING
    ).strip()

    return [
        HotkeySpec(
            slot="chat-dropdown",
            entry_path=chat_dropdown_path,
            name=chat_dropdown_name,
            binding=eff_chat_dd,
            command=(chat_dropdown_command or default_dropdown_command("--toggle")).strip(),
        ),
        HotkeySpec(
            slot="inbox-dropdown",
            entry_path=DEFAULT_INBOX_DROPDOWN_ENTRY_PATH,
            name=DEFAULT_INBOX_DROPDOWN_NAME,
            binding=eff_inbox_dd,
            command=(inbox_dropdown_command or default_dropdown_command("--show inbox")).strip(),
        ),
        HotkeySpec(
            slot="chat-browser",
            entry_path=DEFAULT_CHAT_BROWSER_ENTRY_PATH,
            name=DEFAULT_CHAT_BROWSER_NAME,
            binding=eff_chat_br,
            command=(chat_browser_command or default_ui_open_command("/ui#/chat")).strip(),
        ),
        HotkeySpec(
            slot="board",
            entry_path=DEFAULT_BOARD_ENTRY_PATH,
            name=DEFAULT_BOARD_NAME,
            binding=eff_board,
            command=(board_command or default_ui_open_command("/ui#/board")).strip(),
        ),
        HotkeySpec(
            slot="capture",
            entry_path=DEFAULT_CAPTURE_ENTRY_PATH,
            name=DEFAULT_CAPTURE_NAME,
            binding=eff_capture,
            command=(capture_command or default_capture_command()).strip(),
        ),
        HotkeySpec(
            slot="sessions",
            entry_path=DEFAULT_SESSIONS_ENTRY_PATH,
            name=DEFAULT_SESSIONS_NAME,
            binding=eff_sessions,
            command=(sessions_command or default_ui_open_command("/ui#/sessions")).strip(),
        ),
        HotkeySpec(
            slot="dictation",
            entry_path=DEFAULT_DICTATION_ENTRY_PATH,
            name=DEFAULT_DICTATION_NAME,
            binding=eff_dictation,
            command=(dictation_command or default_bridge_dbus_command("ToggleDictation")).strip(),
        ),
        HotkeySpec(
            slot="voice-note",
            entry_path=DEFAULT_VOICE_NOTE_ENTRY_PATH,
            name=DEFAULT_VOICE_NOTE_NAME,
            binding=eff_voice_note,
            command=(voice_note_command or default_bridge_dbus_command("ToggleVoiceNote")).strip(),
        ),
        HotkeySpec(
            slot="voice-live",
            entry_path=DEFAULT_VOICE_LIVE_ENTRY_PATH,
            name=DEFAULT_VOICE_LIVE_NAME,
            binding=eff_voice_live,
            command=(voice_live_command or default_dropdown_command("--voice-live")).strip(),
        ),
    ]


def normalize_binding(binding: str) -> str:
    """Normalize a GTK accelerator string for conflict comparison."""
    return binding.strip().lower()


def parse_gvariant_str_list(raw: str) -> list[str]:
    """Parse a ``gsettings get ... custom-keybindings`` GVariant string array."""
    text = raw.strip()
    if not text or text in ("@as []", "[]"):
        return []
    if text.startswith("@as "):
        text = text[4:].strip()
    try:
        parsed = ast.literal_eval(text)
    except Exception as exc:
        raise HotkeySetupError(f"Unable to parse gsettings string list {raw!r}: {exc}") from exc
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        raise HotkeySetupError(f"Expected string list from gsettings, got {raw!r}")
    return list(parsed)


def format_gvariant_str(value: str) -> str:
    """Format a Python string as a single-quoted GVariant text literal."""
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def format_gvariant_str_list(items: list[str]) -> str:
    """Format a Python list of strings as a GVariant ``as`` literal."""
    if not items:
        return "@as []"
    return "[" + ", ".join(format_gvariant_str(item) for item in items) + "]"


def parse_gvariant_str(raw: str) -> str:
    """Parse a single string literal returned by ``gsettings get``."""
    text = raw.strip()
    if text.startswith("@s "):
        text = text[3:].strip()
    if not text:
        return ""
    if (text.startswith("'") and text.endswith("'")) or (
        text.startswith('"') and text.endswith('"')
    ):
        try:
            parsed = ast.literal_eval(text)
        except Exception as exc:
            raise HotkeySetupError(f"Unable to parse gsettings string {raw!r}: {exc}") from exc
        if isinstance(parsed, str):
            return parsed
    return text


class _GSettingsClient:
    """Thin wrapper around the ``gsettings`` CLI for testability."""

    def __init__(
        self,
        *,
        runner: Callable[..., Any] | None = None,
        which: Callable[[str], str | None] | None = None,
    ) -> None:
        self._runner = runner or subprocess.run
        self._which = which or shutil.which
        self._bin: str | None = None

    def _resolve_bin(self) -> str:
        if self._bin is None:
            found = self._which("gsettings")
            if not found:
                raise HotkeySetupError("'gsettings' executable not found on PATH")
            self._bin = found
        return self._bin

    def _run(self, args: list[str]) -> str:
        cmd = [self._resolve_bin(), *args]
        try:
            proc = self._runner(
                cmd,
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise HotkeySetupError(f"gsettings timed out: {' '.join(args)}") from exc
        except OSError as exc:
            raise HotkeySetupError(f"Failed to execute gsettings: {exc}") from exc

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise HotkeySetupError(detail or f"gsettings exited with code {proc.returncode}")
        return proc.stdout.strip()

    def get_list(self, schema: str, key: str) -> list[str]:
        return parse_gvariant_str_list(self._run(["get", schema, key]))

    def set_list(self, schema: str, key: str, values: list[str]) -> None:
        self._run(["set", schema, key, format_gvariant_str_list(values)])

    def get_str(self, schema: str, key: str) -> str:
        return parse_gvariant_str(self._run(["get", schema, key]))

    def set_str(self, schema: str, key: str, value: str) -> None:
        self._run(["set", schema, key, format_gvariant_str(value)])

    def reset_key(self, schema: str, key: str) -> None:
        self._run(["reset", schema, key])


def _normalize_entry_path(entry_path: str) -> str:
    cleaned = entry_path.strip()
    if not cleaned.startswith("/") or not cleaned.endswith("/"):
        raise ValueError(f"Custom keybinding path must start and end with '/': {entry_path!r}")
    return cleaned


def _entry_schema(entry_path: str) -> str:
    return f"{CUSTOM_KEYBINDING_SCHEMA}:{entry_path}"


def _read_entry(client: _GSettingsClient, entry_path: str) -> tuple[str, str, str]:
    schema = _entry_schema(entry_path)
    return (
        client.get_str(schema, "name"),
        client.get_str(schema, "command"),
        client.get_str(schema, "binding"),
    )


def _find_binding_conflict(
    client: _GSettingsClient,
    paths: list[str],
    *,
    norm_path: str,
    binding: str,
    ignore_paths: set[str] | None = None,
) -> str | None:
    target_norm_binding = normalize_binding(binding)
    ignored = ignore_paths or set()
    for existing_path in paths:
        if existing_path == norm_path or existing_path in ignored:
            continue
        _ex_name, _ex_cmd, ex_binding = _read_entry(client, existing_path)
        if ex_binding and normalize_binding(ex_binding) == target_norm_binding:
            return existing_path
    return None


def check_hotkey(
    *,
    entry_path: str = DEFAULT_ENTRY_PATH,
    name: str = DEFAULT_NAME,
    binding: str = DEFAULT_BINDING,
    command: str | None = None,
    runner: Callable[..., Any] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> HotkeyStatus:
    """Check whether the GNOME custom shortcut is registered and matches expectations."""
    norm_path = _normalize_entry_path(entry_path)
    target_cmd = (command or default_dropdown_command("--toggle")).strip()
    cmd_exists = _command_executable_exists(target_cmd)

    client = _GSettingsClient(runner=runner, which=which)
    paths = client.get_list(MEDIA_KEYS_SCHEMA, CUSTOM_KEYBINDINGS_KEY)
    cur_name, cur_cmd, cur_binding = _read_entry(client, norm_path)

    in_list = norm_path in paths
    matches = (
        in_list
        and cur_name == name
        and cur_cmd == target_cmd
        and normalize_binding(cur_binding) == normalize_binding(binding)
    )
    if matches:
        msg = f"GNOME hotkey {binding} -> {target_cmd} is registered at {norm_path}"
    elif not in_list:
        msg = f"GNOME hotkey {binding} is not registered in {CUSTOM_KEYBINDINGS_KEY}"
    else:
        msg = (
            f"GNOME hotkey entry {norm_path} exists but differs "
            f"(name={cur_name!r}, binding={cur_binding!r}, command={cur_cmd!r})"
        )

    return HotkeyStatus(
        ok=matches,
        action="check",
        installed=matches,
        changed=False,
        entry_path=norm_path,
        name=cur_name or name,
        binding=cur_binding or binding,
        command=cur_cmd or target_cmd,
        command_exists=cmd_exists,
        custom_keybindings=paths,
        message=msg,
    )


def install_hotkey(
    *,
    entry_path: str = DEFAULT_ENTRY_PATH,
    name: str = DEFAULT_NAME,
    binding: str = DEFAULT_BINDING,
    command: str | None = None,
    dry_run: bool = False,
    runner: Callable[..., Any] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> HotkeyStatus:
    """Idempotently register a GNOME custom shortcut without clobbering user shortcuts."""
    norm_path = _normalize_entry_path(entry_path)
    target_cmd = (command or default_dropdown_command("--toggle")).strip()
    cmd_exists = _command_executable_exists(target_cmd)

    client = _GSettingsClient(runner=runner, which=which)
    paths = client.get_list(MEDIA_KEYS_SCHEMA, CUSTOM_KEYBINDINGS_KEY)

    # Refuse to steal a binding already claimed by another user custom shortcut.
    conflict = _find_binding_conflict(client, paths, norm_path=norm_path, binding=binding)
    if conflict is not None:
        return HotkeyStatus(
            ok=False,
            action="install",
            installed=False,
            changed=False,
            entry_path=norm_path,
            name=name,
            binding=binding,
            command=target_cmd,
            command_exists=cmd_exists,
            custom_keybindings=paths,
            conflict_path=conflict,
            dry_run=dry_run,
            message=(
                f"Binding {binding!r} is already used by existing custom shortcut "
                f"{conflict}; refusing to clobber user configuration"
            ),
        )

    schema = _entry_schema(norm_path)
    cur_name, cur_cmd, cur_binding = _read_entry(client, norm_path)
    changed = False

    if cur_name != name:
        if not dry_run:
            client.set_str(schema, "name", name)
        changed = True
    if cur_cmd != target_cmd:
        if not dry_run:
            client.set_str(schema, "command", target_cmd)
        changed = True
    if cur_binding != binding:
        if not dry_run:
            client.set_str(schema, "binding", binding)
        changed = True

    updated_paths = list(paths)
    if norm_path not in updated_paths:
        updated_paths.append(norm_path)
        if not dry_run:
            client.set_list(MEDIA_KEYS_SCHEMA, CUSTOM_KEYBINDINGS_KEY, updated_paths)
        changed = True

    if dry_run:
        msg = (
            f"[dry-run] Would register GNOME hotkey {binding} -> {target_cmd}"
            if changed
            else f"[dry-run] GNOME hotkey {binding} -> {target_cmd} already configured (no changes)"
        )
    else:
        msg = (
            f"Registered GNOME hotkey {binding} -> {target_cmd}"
            if changed
            else f"GNOME hotkey {binding} -> {target_cmd} already configured (no changes)"
        )
    return HotkeyStatus(
        ok=True,
        action="install",
        installed=not dry_run or not changed,
        changed=changed,
        entry_path=norm_path,
        name=name,
        binding=binding,
        command=target_cmd,
        command_exists=cmd_exists,
        custom_keybindings=updated_paths if not dry_run else paths,
        dry_run=dry_run,
        message=msg,
    )


def remove_hotkey(
    *,
    entry_path: str = DEFAULT_ENTRY_PATH,
    name: str = DEFAULT_NAME,
    binding: str = DEFAULT_BINDING,
    command: str | None = None,
    dry_run: bool = False,
    runner: Callable[..., Any] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> HotkeyStatus:
    """Idempotently remove only the target MyPAI custom shortcut, preserving all others."""
    norm_path = _normalize_entry_path(entry_path)
    target_cmd = (command or default_dropdown_command("--toggle")).strip()
    cmd_exists = _command_executable_exists(target_cmd)

    client = _GSettingsClient(runner=runner, which=which)
    paths = client.get_list(MEDIA_KEYS_SCHEMA, CUSTOM_KEYBINDINGS_KEY)
    filtered = [p for p in paths if p != norm_path]
    changed = len(filtered) != len(paths)

    if changed and not dry_run:
        client.set_list(MEDIA_KEYS_SCHEMA, CUSTOM_KEYBINDINGS_KEY, filtered)

    schema = _entry_schema(norm_path)
    cur_name, cur_cmd, cur_binding = _read_entry(client, norm_path)
    if cur_name or cur_cmd or cur_binding:
        if not dry_run:
            for key in ("name", "command", "binding"):
                client.reset_key(schema, key)
        changed = True

    if dry_run:
        msg = (
            f"[dry-run] Would remove GNOME hotkey {norm_path}"
            if changed
            else f"[dry-run] GNOME hotkey {norm_path} already absent (no changes)"
        )
    else:
        msg = (
            f"Removed GNOME hotkey {norm_path}"
            if changed
            else f"GNOME hotkey {norm_path} already absent (no changes)"
        )
    return HotkeyStatus(
        ok=True,
        action="remove",
        installed=dry_run and norm_path in paths,
        changed=changed,
        entry_path=norm_path,
        name=name,
        binding=binding,
        command=target_cmd,
        command_exists=cmd_exists,
        custom_keybindings=filtered if not dry_run else paths,
        dry_run=dry_run,
        message=msg,
    )


def check_hotkeys(
    specs: list[HotkeySpec] | None = None,
    *,
    runner: Callable[..., Any] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> list[HotkeyStatus]:
    """Check all specified MyPAI GNOME custom shortcuts."""
    target_specs = specs if specs is not None else default_hotkey_specs()
    return [
        check_hotkey(
            entry_path=spec.entry_path,
            name=spec.name,
            binding=spec.binding,
            command=spec.command,
            runner=runner,
            which=which,
        )
        for spec in target_specs
    ]


def install_hotkeys(
    specs: list[HotkeySpec] | None = None,
    *,
    dry_run: bool = False,
    runner: Callable[..., Any] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> list[HotkeyStatus]:
    """Atomically validate conflicts and idempotently register all specified shortcuts."""
    target_specs = specs if specs is not None else default_hotkey_specs()
    norm_specs = [
        HotkeySpec(
            slot=spec.slot,
            entry_path=_normalize_entry_path(spec.entry_path),
            name=spec.name,
            binding=spec.binding.strip(),
            command=spec.command.strip(),
        )
        for spec in target_specs
    ]

    client = _GSettingsClient(runner=runner, which=which)
    paths = client.get_list(MEDIA_KEYS_SCHEMA, CUSTOM_KEYBINDINGS_KEY)

    # Pre-validate intra-batch binding collisions and conflicts with existing user shortcuts
    # before writing anything to dconf/gsettings.
    seen_bindings: dict[str, str] = {}
    managed_paths = {spec.entry_path for spec in norm_specs}
    conflicts: dict[str, tuple[str, str]] = {}
    for spec in norm_specs:
        norm_b = normalize_binding(spec.binding)
        if norm_b in seen_bindings:
            other_path = seen_bindings[norm_b]
            conflicts[spec.entry_path] = (
                other_path,
                (
                    f"Binding {spec.binding!r} for {spec.entry_path} collides with "
                    f"{other_path}; configure distinct shortcuts"
                ),
            )
            continue
        seen_bindings[norm_b] = spec.entry_path
        existing_conflict = _find_binding_conflict(
            client,
            paths,
            norm_path=spec.entry_path,
            binding=spec.binding,
            ignore_paths=managed_paths,
        )
        if existing_conflict is not None:
            conflicts[spec.entry_path] = (
                existing_conflict,
                (
                    f"Binding {spec.binding!r} is already used by existing custom shortcut "
                    f"{existing_conflict}; refusing to clobber user configuration"
                ),
            )

    if conflicts:
        results: list[HotkeyStatus] = []
        for spec in norm_specs:
            conflict_entry = conflicts.get(spec.entry_path)
            cmd_exists = _command_executable_exists(spec.command)
            if conflict_entry is not None:
                c_path, c_msg = conflict_entry
                results.append(
                    HotkeyStatus(
                        ok=False,
                        action="install",
                        installed=False,
                        changed=False,
                        entry_path=spec.entry_path,
                        name=spec.name,
                        binding=spec.binding,
                        command=spec.command,
                        command_exists=cmd_exists,
                        custom_keybindings=paths,
                        conflict_path=c_path,
                        dry_run=dry_run,
                        message=c_msg,
                    )
                )
            else:
                results.append(
                    HotkeyStatus(
                        ok=False,
                        action="install",
                        installed=False,
                        changed=False,
                        entry_path=spec.entry_path,
                        name=spec.name,
                        binding=spec.binding,
                        command=spec.command,
                        command_exists=cmd_exists,
                        custom_keybindings=paths,
                        dry_run=dry_run,
                        message=(
                            f"Skipped GNOME hotkey {spec.binding} -> {spec.command} "
                            "due to binding conflict in another MyPAI shortcut"
                        ),
                    )
                )
        return results

    return [
        install_hotkey(
            entry_path=spec.entry_path,
            name=spec.name,
            binding=spec.binding,
            command=spec.command,
            dry_run=dry_run,
            runner=runner,
            which=which,
        )
        for spec in norm_specs
    ]


def remove_hotkeys(
    specs: list[HotkeySpec] | None = None,
    *,
    dry_run: bool = False,
    runner: Callable[..., Any] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> list[HotkeyStatus]:
    """Idempotently remove all specified MyPAI shortcuts while preserving unrelated entries."""
    target_specs = specs if specs is not None else default_hotkey_specs()
    return [
        remove_hotkey(
            entry_path=spec.entry_path,
            name=spec.name,
            binding=spec.binding,
            command=spec.command,
            dry_run=dry_run,
            runner=runner,
            which=which,
        )
        for spec in target_specs
    ]


def build_arg_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for ``mypai-hotkey-setup``."""
    default_dd_binding = (
        os.environ.get(ENV_CHAT_DROPDOWN_HOTKEY, "").strip() or DEFAULT_CHAT_DROPDOWN_BINDING
    )

    parser = argparse.ArgumentParser(
        description=(
            "Explicit opt-in GNOME custom shortcut helper for all 9 MyPAI left-hand QWERTZ "
            "shortcuts (Super+Shift+Y/A/D/W/S/X/E/C and Ctrl+Alt+Space); defaults to --install"
        )
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--install",
        action="store_true",
        help="Idempotently register the MyPAI GNOME shortcuts (default action)",
    )
    mode.add_argument(
        "--check",
        "--status",
        action="store_true",
        dest="check",
        help="Check if the MyPAI GNOME shortcuts are registered and exit 0/1",
    )
    mode.add_argument(
        "--remove",
        action="store_true",
        help="Idempotently unregister MyPAI GNOME shortcuts without touching unrelated entries",
    )
    parser.add_argument(
        "--only",
        choices=(
            "all",
            "chat-dropdown",
            "inbox-dropdown",
            "chat-browser",
            "board",
            "capture",
            "sessions",
            "dictation",
            "voice-note",
            "voice-live",
        ),
        default=None,
        help="Limit operation to a single hotkey slot (default: all)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview install/remove changes without writing to gsettings",
    )
    parser.add_argument(
        "--binding",
        default=default_dd_binding,
        help=(
            "GTK accelerator for Toggle Quake Unified Chat "
            f"(default: ${ENV_CHAT_DROPDOWN_HOTKEY} or {DEFAULT_CHAT_DROPDOWN_BINDING})"
        ),
    )
    parser.add_argument(
        "--command",
        default="",
        help="Command for Toggle Quake Unified Chat (default: ~/.local/bin/mypai-dropdown --toggle)",
    )
    parser.add_argument(
        "--name",
        default=DEFAULT_CHAT_DROPDOWN_NAME,
        help=f"GNOME display name for Toggle Quake Unified Chat (default: {DEFAULT_CHAT_DROPDOWN_NAME!r})",
    )
    parser.add_argument(
        "--path",
        default=DEFAULT_CHAT_DROPDOWN_ENTRY_PATH,
        help=(
            "GNOME custom-keybinding dconf subpath for Toggle Quake Unified Chat "
            f"(default: {DEFAULT_CHAT_DROPDOWN_ENTRY_PATH})"
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Output machine-readable JSON status",
    )
    return parser


def _select_specs(args: argparse.Namespace) -> list[HotkeySpec]:
    all_specs = default_hotkey_specs(
        chat_dropdown_binding=args.binding,
        chat_dropdown_command=args.command.strip() or None,
        chat_dropdown_name=args.name,
        chat_dropdown_path=args.path,
    )
    if args.only and args.only != "all":
        return [spec for spec in all_specs if spec.slot == args.only]
    return all_specs


def _aggregate_json_payload(
    action: str,
    specs: list[HotkeySpec],
    statuses: list[HotkeyStatus],
    *,
    dry_run: bool,
) -> dict[str, Any]:
    if len(statuses) == 1:
        payload = asdict(statuses[0])
        payload["slot"] = specs[0].slot
        return payload

    primary = statuses[0]
    conflict_path = next((s.conflict_path for s in statuses if s.conflict_path), None)
    return {
        "ok": all(s.ok for s in statuses),
        "action": action,
        "installed": all(s.installed for s in statuses),
        "changed": any(s.changed for s in statuses),
        "dry_run": dry_run,
        "entry_path": primary.entry_path,
        "name": primary.name,
        "binding": primary.binding,
        "command": primary.command,
        "command_exists": all(s.command_exists for s in statuses),
        "custom_keybindings": statuses[-1].custom_keybindings,
        "message": "; ".join(s.message for s in statuses),
        "conflict_path": conflict_path,
        "hotkeys": [
            {"slot": spec.slot, **asdict(st)} for spec, st in zip(specs, statuses, strict=True)
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    action = "check" if args.check else ("remove" if args.remove else "install")
    specs = _select_specs(args)

    try:
        if action == "check":
            statuses = check_hotkeys(specs)
        elif action == "remove":
            statuses = remove_hotkeys(specs, dry_run=args.dry_run)
        else:
            statuses = install_hotkeys(specs, dry_run=args.dry_run)
    except (HotkeySetupError, ValueError) as exc:
        if args.as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "action": action,
                        "installed": False,
                        "changed": False,
                        "dry_run": bool(args.dry_run),
                        "error": str(exc),
                    },
                    indent=2,
                )
            )
        else:
            print(f"error: {exc}", file=sys.stderr)
        return EXIT_ENV_ERROR

    all_ok = all(s.ok for s in statuses)
    if args.as_json:
        print(
            json.dumps(
                _aggregate_json_payload(action, specs, statuses, dry_run=bool(args.dry_run)),
                indent=2,
            )
        )
    else:
        for status in statuses:
            stream = sys.stdout if status.ok else sys.stderr
            print(status.message, file=stream)
            if status.ok and action in ("install", "check") and not status.command_exists:
                print(
                    f"note: target command does not exist yet at {status.command}",
                    file=sys.stderr,
                )

    return EXIT_OK if all_ok else EXIT_NOT_CONFIGURED_OR_CONFLICT


if __name__ == "__main__":
    raise SystemExit(main())
