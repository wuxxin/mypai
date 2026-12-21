"""Explicit opt-in GNOME global hotkey helper for ``mypai-attention``.

Idempotently registers ``Super+Shift+A`` (``<Super><Shift>a``) ->
``~/.local/bin/mypai-attention`` inside GNOME's
``org.gnome.settings-daemon.plugins.media-keys`` ``custom-keybindings``
using ``gsettings``, without clobbering existing user shortcuts.
"""

from __future__ import annotations

import argparse
import ast
import json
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

DEFAULT_ENTRY_PATH = (
    "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/mypai-attention/"
)
DEFAULT_NAME = "MyPAI Quick Attention"
DEFAULT_BINDING = "<Super><Shift>a"

EXIT_OK = 0
EXIT_NOT_CONFIGURED_OR_CONFLICT = 1
EXIT_ENV_ERROR = 2

__all__ = [
    "CUSTOM_KEYBINDINGS_KEY",
    "CUSTOM_KEYBINDING_SCHEMA",
    "DEFAULT_BINDING",
    "DEFAULT_ENTRY_PATH",
    "DEFAULT_NAME",
    "EXIT_ENV_ERROR",
    "EXIT_NOT_CONFIGURED_OR_CONFLICT",
    "EXIT_OK",
    "HotkeySetupError",
    "HotkeyStatus",
    "MEDIA_KEYS_SCHEMA",
    "build_arg_parser",
    "check_hotkey",
    "default_attention_command",
    "format_gvariant_str",
    "format_gvariant_str_list",
    "install_hotkey",
    "main",
    "normalize_binding",
    "parse_gvariant_str",
    "parse_gvariant_str_list",
    "remove_hotkey",
]


class HotkeySetupError(RuntimeError):
    """Raised when ``gsettings`` is unavailable or returns an error."""


@dataclass(frozen=True)
class HotkeyStatus:
    """Structured result for ``--install``, ``--check``, and ``--remove``."""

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


def default_attention_command() -> str:
    """Return the canonical host path for ``mypai-attention``."""
    return str(Path.home() / ".local" / "bin" / "mypai-attention")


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
    target_cmd = (command or default_attention_command()).strip()
    cmd_exists = Path(target_cmd).expanduser().is_file()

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
    runner: Callable[..., Any] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> HotkeyStatus:
    """Idempotently register the GNOME custom shortcut without clobbering user shortcuts."""
    norm_path = _normalize_entry_path(entry_path)
    target_cmd = (command or default_attention_command()).strip()
    cmd_exists = Path(target_cmd).expanduser().is_file()

    client = _GSettingsClient(runner=runner, which=which)
    paths = client.get_list(MEDIA_KEYS_SCHEMA, CUSTOM_KEYBINDINGS_KEY)

    # Refuse to steal a binding already claimed by another user custom shortcut.
    target_norm_binding = normalize_binding(binding)
    for existing_path in paths:
        if existing_path == norm_path:
            continue
        _ex_name, _ex_cmd, ex_binding = _read_entry(client, existing_path)
        if ex_binding and normalize_binding(ex_binding) == target_norm_binding:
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
                conflict_path=existing_path,
                message=(
                    f"Binding {binding!r} is already used by existing custom shortcut "
                    f"{existing_path}; refusing to clobber user configuration"
                ),
            )

    schema = _entry_schema(norm_path)
    cur_name, cur_cmd, cur_binding = _read_entry(client, norm_path)
    changed = False

    if cur_name != name:
        client.set_str(schema, "name", name)
        changed = True
    if cur_cmd != target_cmd:
        client.set_str(schema, "command", target_cmd)
        changed = True
    if cur_binding != binding:
        client.set_str(schema, "binding", binding)
        changed = True

    updated_paths = list(paths)
    if norm_path not in updated_paths:
        updated_paths.append(norm_path)
        client.set_list(MEDIA_KEYS_SCHEMA, CUSTOM_KEYBINDINGS_KEY, updated_paths)
        changed = True

    msg = (
        f"Registered GNOME hotkey {binding} -> {target_cmd}"
        if changed
        else f"GNOME hotkey {binding} -> {target_cmd} already configured (no changes)"
    )
    return HotkeyStatus(
        ok=True,
        action="install",
        installed=True,
        changed=changed,
        entry_path=norm_path,
        name=name,
        binding=binding,
        command=target_cmd,
        command_exists=cmd_exists,
        custom_keybindings=updated_paths,
        message=msg,
    )


def remove_hotkey(
    *,
    entry_path: str = DEFAULT_ENTRY_PATH,
    name: str = DEFAULT_NAME,
    binding: str = DEFAULT_BINDING,
    command: str | None = None,
    runner: Callable[..., Any] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> HotkeyStatus:
    """Idempotently remove only the MyPAI custom shortcut, preserving all others."""
    norm_path = _normalize_entry_path(entry_path)
    target_cmd = (command or default_attention_command()).strip()
    cmd_exists = Path(target_cmd).expanduser().is_file()

    client = _GSettingsClient(runner=runner, which=which)
    paths = client.get_list(MEDIA_KEYS_SCHEMA, CUSTOM_KEYBINDINGS_KEY)
    filtered = [p for p in paths if p != norm_path]
    changed = len(filtered) != len(paths)

    if changed:
        client.set_list(MEDIA_KEYS_SCHEMA, CUSTOM_KEYBINDINGS_KEY, filtered)

    schema = _entry_schema(norm_path)
    cur_name, cur_cmd, cur_binding = _read_entry(client, norm_path)
    if cur_name or cur_cmd or cur_binding:
        for key in ("name", "command", "binding"):
            client.reset_key(schema, key)
        changed = True

    msg = (
        f"Removed GNOME hotkey {norm_path}"
        if changed
        else f"GNOME hotkey {norm_path} already absent (no changes)"
    )
    return HotkeyStatus(
        ok=True,
        action="remove",
        installed=False,
        changed=changed,
        entry_path=norm_path,
        name=name,
        binding=binding,
        command=target_cmd,
        command_exists=cmd_exists,
        custom_keybindings=filtered,
        message=msg,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for ``mypai-hotkey-setup``."""
    parser = argparse.ArgumentParser(
        description=(
            "Explicit opt-in GNOME custom shortcut helper for mypai-attention "
            "(defaults to --install)"
        )
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--install",
        action="store_true",
        help="Idempotently register the GNOME shortcut (default action)",
    )
    mode.add_argument(
        "--check",
        action="store_true",
        help="Check if the GNOME shortcut is registered and exit 0/1",
    )
    mode.add_argument(
        "--remove",
        action="store_true",
        help="Idempotently unregister the MyPAI GNOME shortcut without touching others",
    )
    parser.add_argument(
        "--binding",
        default=DEFAULT_BINDING,
        help=f"GTK accelerator string (default: {DEFAULT_BINDING})",
    )
    parser.add_argument(
        "--command",
        default="",
        help="Command to invoke (default: ~/.local/bin/mypai-attention)",
    )
    parser.add_argument(
        "--name",
        default=DEFAULT_NAME,
        help=f"GNOME shortcut display name (default: {DEFAULT_NAME!r})",
    )
    parser.add_argument(
        "--path",
        default=DEFAULT_ENTRY_PATH,
        help=f"GNOME custom-keybinding dconf subpath (default: {DEFAULT_ENTRY_PATH})",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Output machine-readable JSON status",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    action = "check" if args.check else ("remove" if args.remove else "install")
    cmd = args.command.strip() or default_attention_command()

    try:
        if action == "check":
            status = check_hotkey(
                entry_path=args.path,
                name=args.name,
                binding=args.binding,
                command=cmd,
            )
        elif action == "remove":
            status = remove_hotkey(
                entry_path=args.path,
                name=args.name,
                binding=args.binding,
                command=cmd,
            )
        else:
            status = install_hotkey(
                entry_path=args.path,
                name=args.name,
                binding=args.binding,
                command=cmd,
            )
    except (HotkeySetupError, ValueError) as exc:
        if args.as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "action": action,
                        "installed": False,
                        "changed": False,
                        "error": str(exc),
                    },
                    indent=2,
                )
            )
        else:
            print(f"error: {exc}", file=sys.stderr)
        return EXIT_ENV_ERROR

    if args.as_json:
        print(json.dumps(asdict(status), indent=2))
    else:
        stream = sys.stdout if status.ok else sys.stderr
        print(status.message, file=stream)
        if status.ok and action in ("install", "check") and not status.command_exists:
            print(
                f"note: target command does not exist yet at {status.command}",
                file=sys.stderr,
            )

    return EXIT_OK if status.ok else EXIT_NOT_CONFIGURED_OR_CONFLICT


if __name__ == "__main__":
    raise SystemExit(main())
