"""Explicit opt-in GNOME global hotkey helper for ``mypai-attention``.

Idempotently registers both MyPAI GNOME custom shortcuts inside
``org.gnome.settings-daemon.plugins.media-keys`` ``custom-keybindings``
using ``gsettings``, without clobbering existing user shortcuts:

- ``Super+Shift+A`` (``<Super><Shift>a``) -> ``~/.local/bin/mypai-attention``
- ``Super+Shift+M`` (``<Super><Shift>m``) -> ``~/.local/bin/mypai-attention --mood``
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

DEFAULT_ENTRY_PATH = (
    "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/mypai-attention/"
)
DEFAULT_NAME = "MyPAI Quick Attention"
DEFAULT_BINDING = "<Super><Shift>a"

DEFAULT_MOOD_ENTRY_PATH = (
    "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/mypai-mood/"
)
DEFAULT_MOOD_NAME = "MyPAI Mood Check-In"
DEFAULT_MOOD_BINDING = "<Super><Shift>m"

ENV_ATTENTION_HOTKEY = "MYPAI_ATTENTION_HOTKEY"
ENV_MOOD_HOTKEY = "MYPAI_MOOD_HOTKEY"

EXIT_OK = 0
EXIT_NOT_CONFIGURED_OR_CONFLICT = 1
EXIT_ENV_ERROR = 2

__all__ = [
    "CUSTOM_KEYBINDINGS_KEY",
    "CUSTOM_KEYBINDING_SCHEMA",
    "DEFAULT_BINDING",
    "DEFAULT_ENTRY_PATH",
    "DEFAULT_MOOD_BINDING",
    "DEFAULT_MOOD_ENTRY_PATH",
    "DEFAULT_MOOD_NAME",
    "DEFAULT_NAME",
    "ENV_ATTENTION_HOTKEY",
    "ENV_MOOD_HOTKEY",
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
    "default_attention_command",
    "default_hotkey_specs",
    "default_mood_command",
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


def default_attention_command() -> str:
    """Return the canonical host path for ``mypai-attention``."""
    return str(Path.home() / ".local" / "bin" / "mypai-attention")


def default_mood_command(attention_command: str | None = None) -> str:
    """Return the canonical host command for 1-keystroke Mood Check-In."""
    base = (attention_command or default_attention_command()).strip()
    return f"{base} --mood"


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
    attention_binding: str | None = None,
    attention_command: str | None = None,
    attention_name: str = DEFAULT_NAME,
    attention_path: str = DEFAULT_ENTRY_PATH,
    mood_binding: str | None = None,
    mood_command: str | None = None,
    mood_name: str = DEFAULT_MOOD_NAME,
    mood_path: str = DEFAULT_MOOD_ENTRY_PATH,
) -> list[HotkeySpec]:
    """Build the canonical pair of MyPAI GNOME custom shortcut specs."""
    eff_att_binding = (
        attention_binding or os.environ.get(ENV_ATTENTION_HOTKEY, "").strip() or DEFAULT_BINDING
    ).strip()
    eff_mood_binding = (
        mood_binding or os.environ.get(ENV_MOOD_HOTKEY, "").strip() or DEFAULT_MOOD_BINDING
    ).strip()
    eff_att_cmd = (attention_command or default_attention_command()).strip()
    eff_mood_cmd = (mood_command or default_mood_command(eff_att_cmd)).strip()
    return [
        HotkeySpec(
            slot="attention",
            entry_path=attention_path,
            name=attention_name,
            binding=eff_att_binding,
            command=eff_att_cmd,
        ),
        HotkeySpec(
            slot="mood",
            entry_path=mood_path,
            name=mood_name,
            binding=eff_mood_binding,
            command=eff_mood_cmd,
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
    target_cmd = (command or default_attention_command()).strip()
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
    target_cmd = (command or default_attention_command()).strip()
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
    target_cmd = (command or default_attention_command()).strip()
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
    default_att_binding = os.environ.get(ENV_ATTENTION_HOTKEY, "").strip() or DEFAULT_BINDING
    default_mood_binding = os.environ.get(ENV_MOOD_HOTKEY, "").strip() or DEFAULT_MOOD_BINDING

    parser = argparse.ArgumentParser(
        description=(
            "Explicit opt-in GNOME custom shortcut helper for mypai-attention "
            "(Super+Shift+A) and mypai-attention --mood (Super+Shift+M); "
            "defaults to --install"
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
        choices=("all", "attention", "mood"),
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
        default=default_att_binding,
        help=(
            "GTK accelerator for Quick Attention "
            f"(default: ${ENV_ATTENTION_HOTKEY} or {DEFAULT_BINDING})"
        ),
    )
    parser.add_argument(
        "--command",
        default="",
        help="Command for Quick Attention (default: ~/.local/bin/mypai-attention)",
    )
    parser.add_argument(
        "--name",
        default=DEFAULT_NAME,
        help=f"GNOME display name for Quick Attention (default: {DEFAULT_NAME!r})",
    )
    parser.add_argument(
        "--path",
        default=DEFAULT_ENTRY_PATH,
        help=f"GNOME custom-keybinding dconf subpath for Quick Attention (default: {DEFAULT_ENTRY_PATH})",
    )
    parser.add_argument(
        "--mood-binding",
        default=default_mood_binding,
        help=(
            "GTK accelerator for 1-keystroke Mood Check-In "
            f"(default: ${ENV_MOOD_HOTKEY} or {DEFAULT_MOOD_BINDING})"
        ),
    )
    parser.add_argument(
        "--mood-command",
        default="",
        help="Command for Mood Check-In (default: <attention-command> --mood)",
    )
    parser.add_argument(
        "--mood-name",
        default=DEFAULT_MOOD_NAME,
        help=f"GNOME display name for Mood Check-In (default: {DEFAULT_MOOD_NAME!r})",
    )
    parser.add_argument(
        "--mood-path",
        default=DEFAULT_MOOD_ENTRY_PATH,
        help=(
            "GNOME custom-keybinding dconf subpath for Mood Check-In "
            f"(default: {DEFAULT_MOOD_ENTRY_PATH})"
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
        attention_binding=args.binding,
        attention_command=args.command.strip() or None,
        attention_name=args.name,
        attention_path=args.path,
        mood_binding=args.mood_binding,
        mood_command=args.mood_command.strip() or None,
        mood_name=args.mood_name,
        mood_path=args.mood_path,
    )
    if args.only == "attention":
        return [all_specs[0]]
    if args.only == "mood":
        return [all_specs[1]]
    # Preserve single-slot behavior when a caller targets an explicit custom --path
    # without passing --only all or --mood-path.
    if (
        args.only is None
        and args.path != DEFAULT_ENTRY_PATH
        and args.mood_path == DEFAULT_MOOD_ENTRY_PATH
    ):
        return [all_specs[0]]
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
    by_slot = {spec.slot: asdict(st) for spec, st in zip(specs, statuses, strict=True)}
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
        "mood": by_slot.get("mood"),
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
