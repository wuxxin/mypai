"""Strictly read-only local PIM CLI (``local-pim``) confined to ``$LIFEOS_CWD/PIM/``.

Wraps the host-installed PIM toolchain with explicit read-only guardrails and
zero implicit fallbacks to host ``~/.config`` defaults:

- ``himalaya`` (v2.2.1): on-demand mail listing/search/reading (``--json``;
  never passes ``--seen`` so IMAP ``\\Seen``/unread flags are never mutated;
  blocks all write/send/delete/move/flag/compose verbs).
- ``pimsync`` (v0.5.7): CalDAV/CardDAV/WebCal pull sync into local vdirs,
  refusing to execute unless every remote storage in ``pimsync.conf`` declares
  ``read_only`` (or is inherently read-only ``webcal``).
- ``khal`` (v0.14.1): local calendar reading against ``$LIFEOS_CWD/PIM/config/khal.conf``.
- ``khard`` (v0.22.0): optional local contacts search against ``$LIFEOS_CWD/PIM/config/khard.conf``.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from mypai.defaults import default_lifeos_cwd, resolve_gateway_token, resolve_gateway_url

PIM_SYNC_TIMEOUT_SECONDS = 120.0
PIM_READ_TIMEOUT_SECONDS = 45.0
DEFAULT_MAIL_LIMIT = 20
MAX_MAIL_LIMIT = 200
DEFAULT_CAL_LIST_DAYS = 7
MAX_CAL_LIST_DAYS = 365

KHAL_JSON_FIELDS: tuple[str, ...] = (
    "title",
    "start-long",
    "end-long",
    "calendar",
    "location",
    "all-day",
    "description",
)

LOCAL_PIMSYNC_TYPES: frozenset[str] = frozenset({"vdir/icalendar", "vdir/vcard"})
INHERENTLY_READ_ONLY_PIMSYNC_TYPES: frozenset[str] = frozenset({"webcal"})

ALLOWED_HIMALAYA_SUBCOMMANDS: frozenset[tuple[str, str]] = frozenset(
    {
        ("envelope", "list"),
        ("envelope", "search"),
        ("message", "read"),
    }
)

FORBIDDEN_HIMALAYA_FLAGS: frozenset[str] = frozenset({"--seen", "--preview"})

FORBIDDEN_WRITE_VERBS: frozenset[str] = frozenset(
    {
        "add",
        "compose",
        "configure",
        "copy",
        "cp",
        "create",
        "del",
        "delete",
        "edit",
        "flag",
        "flags",
        "forward",
        "fwd",
        "import",
        "mark",
        "merge",
        "modify",
        "move",
        "mv",
        "new",
        "purge",
        "remove",
        "repair",
        "reply",
        "resolve-conflicts",
        "rm",
        "save",
        "seen",
        "send",
        "set",
        "update",
        "wizard",
        "write",
    }
)

SubprocessRunner = Callable[..., subprocess.CompletedProcess[str]]
WhichFn = Callable[[str], str | None]
DoctorHttpGetFn = Callable[[str, Mapping[str, str], float], tuple[int, dict[str, Any] | None]]

PIM_SECRET_ENV_VARS: tuple[str, ...] = (
    "PIM_IMAP_PASSWORD",
    "PIM_CALDAV_PASSWORD",
    "PIM_CARDDAV_PASSWORD",
)
PIM_DOCTOR_HTTP_TIMEOUT_SECONDS = 3.0


class PimError(RuntimeError):
    """Operational error raised by local-pim."""


class PimPolicyError(PimError):
    """Security or read-only policy violation raised by local-pim."""


@dataclass(frozen=True)
class PimPaths:
    """Canonical ``$LIFEOS_CWD/PIM/`` directory and config paths."""

    root: Path
    config_dir: Path
    status_dir: Path
    state_dir: Path
    latest_snapshot: Path
    calendars_dir: Path
    contacts_dir: Path
    himalaya_conf: Path
    pimsync_conf: Path
    khal_conf: Path
    khard_conf: Path


def resolve_pim_paths(env: Mapping[str, str] | None = None) -> PimPaths:
    """Resolve ``$LIFEOS_CWD/PIM/`` layout strictly without touching ``~/.config``."""
    if env is not None and env.get("LIFEOS_CWD", "").strip():
        lifeos_cwd = Path(env["LIFEOS_CWD"].strip()).expanduser()
    elif env is not None and env.get("HOME", "").strip():
        lifeos_cwd = Path(env["HOME"].strip()).expanduser() / "agent-private" / "lifeos"
    else:
        lifeos_cwd = default_lifeos_cwd()

    root = lifeos_cwd / "PIM"
    config_dir = root / "config"
    state_dir = root / "state"
    return PimPaths(
        root=root,
        config_dir=config_dir,
        status_dir=root / "status",
        state_dir=state_dir,
        latest_snapshot=state_dir / "latest.json",
        calendars_dir=root / "calendars",
        contacts_dir=root / "contacts",
        himalaya_conf=config_dir / "himalaya.toml",
        pimsync_conf=config_dir / "pimsync.conf",
        khal_conf=config_dir / "khal.conf",
        khard_conf=config_dir / "khard.conf",
    )


def _config_file_configured(path: Path) -> bool:
    """Return True iff *path* exists as a regular file with non-comment content."""
    if not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return True
    return False


def _referenced_secret_vars(config_path: Path) -> list[str]:
    """Return ``PIM_*`` secret env var names referenced in active (non-comment) lines."""
    if not config_path.is_file():
        return []
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError:
        return []
    active_text = "\n".join(_strip_hash_comment(line) for line in text.splitlines())
    return [
        var_name
        for var_name in PIM_SECRET_ENV_VARS
        if re.search(rf"\b{re.escape(var_name)}\b", active_text)
    ]


def _missing_secret_vars(config_path: Path, env: Mapping[str, str]) -> list[str]:
    """Return referenced ``PIM_*`` secret env vars that are unset or empty in *env*."""
    return [
        var_name
        for var_name in _referenced_secret_vars(config_path)
        if not (env.get(var_name) or "").strip()
    ]


def _command_configured(paths: PimPaths, command: str) -> bool:
    """Return actual ``$LIFEOS_CWD/PIM/config/*`` configured state for *command*."""
    if command == "sync":
        return _config_file_configured(paths.pimsync_conf)
    if command == "mail":
        return _config_file_configured(paths.himalaya_conf)
    if command == "cal":
        return _config_file_configured(paths.khal_conf)
    if command == "contacts":
        return _config_file_configured(paths.khard_conf)
    return any(
        _config_file_configured(p)
        for p in (paths.himalaya_conf, paths.pimsync_conf, paths.khal_conf, paths.khard_conf)
    )


def _strip_hash_comment(line: str) -> str:
    """Strip unquoted ``#`` comments from a single ``pimsync.conf`` line."""
    in_quotes = False
    escaped = False
    out: list[str] = []
    for ch in line:
        if escaped:
            out.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_quotes:
            out.append(ch)
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            out.append(ch)
            continue
        if ch == "#" and not in_quotes:
            break
        out.append(ch)
    return "".join(out)


def _extract_pimsync_storages(text: str) -> list[tuple[str, list[str]]]:
    """Parse ``storage <name> { ... }`` blocks into ``(name, top_level_lines)`` pairs."""
    cleaned = "\n".join(_strip_hash_comment(line) for line in text.splitlines())
    storages: list[tuple[str, list[str]]] = []
    header_re = re.compile(r"\bstorage\s+([^\s{}]+)\s*\{")

    pos = 0
    length = len(cleaned)
    while pos < length:
        match = header_re.search(cleaned, pos)
        if not match:
            break
        name = match.group(1).strip().strip('"')
        idx = match.end()
        depth = 1
        in_quotes = False
        escaped = False
        top_chars: list[str] = []
        while idx < length and depth > 0:
            ch = cleaned[idx]
            if escaped:
                if depth == 1:
                    top_chars.append(ch)
                escaped = False
                idx += 1
                continue
            if ch == "\\" and in_quotes:
                if depth == 1:
                    top_chars.append(ch)
                escaped = True
                idx += 1
                continue
            if ch == '"':
                in_quotes = not in_quotes
                if depth == 1:
                    top_chars.append(ch)
                idx += 1
                continue
            if not in_quotes:
                if ch == "{":
                    depth += 1
                    idx += 1
                    continue
                if ch == "}":
                    depth -= 1
                    if depth == 1:
                        top_chars.append("\n")
                    idx += 1
                    continue
            if depth == 1:
                top_chars.append(ch)
            idx += 1

        if depth != 0:
            raise PimPolicyError(f"Malformed pimsync.conf: unclosed storage block '{name}'.")

        body_lines = [
            stmt.strip()
            for raw_line in "".join(top_chars).splitlines()
            for stmt in raw_line.split(";")
            if stmt.strip()
        ]
        storages.append((name, body_lines))
        pos = idx

    return storages


def validate_pimsync_config_read_only(config_path: Path) -> tuple[bool, list[str]]:
    """Verify every remote storage in ``pimsync.conf`` enforces ``read_only``.

    Local vdir mirrors (``vdir/icalendar``, ``vdir/vcard``) receive pulled items
    and do not require ``read_only``; ``webcal`` is inherently read-only. Every
    other storage type (``caldav``, ``carddav``, ``jmap/*``, or any unknown
    remote type) MUST explicitly declare the ``read_only`` directive (fail-closed).
    """
    if not config_path.is_file():
        return False, [f"pimsync.conf not found at {config_path}"]
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        return False, [f"Unable to read {config_path}: {exc}"]

    try:
        storages = _extract_pimsync_storages(text)
    except PimPolicyError as exc:
        return False, [str(exc)]

    if not storages:
        return False, ["pimsync.conf defines no storage blocks."]

    errors: list[str] = []
    for name, directives in storages:
        storage_type: str | None = None
        has_read_only = False
        for line in directives:
            tokens = line.split()
            if not tokens:
                continue
            key = tokens[0].lower()
            if key == "type" and len(tokens) >= 2:
                storage_type = tokens[1].strip().strip('"').lower()
            elif key == "read_only":
                if len(tokens) == 1 or tokens[1].strip().strip('"').lower() in {
                    "true",
                    "yes",
                    "1",
                }:
                    has_read_only = True

        if not storage_type:
            errors.append(f"storage '{name}' is missing required 'type' directive.")
            continue

        if (
            storage_type in LOCAL_PIMSYNC_TYPES
            or storage_type in INHERENTLY_READ_ONLY_PIMSYNC_TYPES
        ):
            continue

        if not has_read_only:
            errors.append(
                f"remote storage '{name}' (type '{storage_type}') must declare 'read_only'."
            )

    return len(errors) == 0, errors


def validate_himalaya_command(cmd: Sequence[str]) -> None:
    """Defense-in-depth validator ensuring ``himalaya`` is invoked strictly read-only."""
    if not cmd or Path(cmd[0]).name != "himalaya":
        raise PimPolicyError("Internal error: expected himalaya binary invocation.")

    positionals: list[str] = []
    opts_with_value = {
        "-c",
        "--config",
        "-a",
        "--account",
        "-b",
        "--backend",
        "-m",
        "--mailbox",
        "-s",
        "--page-size",
        "-p",
        "--page",
        "--log-level",
        "--log-file",
    }
    idx = 1
    while idx < len(cmd):
        tok = cmd[idx]
        if tok == "--":
            break
        if tok in FORBIDDEN_HIMALAYA_FLAGS or any(
            tok.startswith(f"{flag}=") for flag in FORBIDDEN_HIMALAYA_FLAGS
        ):
            raise PimPolicyError(
                f"Forbidden himalaya flag '{tok}': local-pim never mutates IMAP \\Seen flags."
            )
        if tok in opts_with_value:
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        if len(positionals) < 2:
            positionals.append(tok)
        idx += 1

    if len(positionals) < 2:
        raise PimPolicyError("Incomplete himalaya subcommand.")
    pair = (positionals[0], positionals[1])
    if pair not in ALLOWED_HIMALAYA_SUBCOMMANDS:
        raise PimPolicyError(
            f"Forbidden himalaya subcommand '{pair[0]} {pair[1]}': read-only allowlist enforced."
        )


def _validate_no_forbidden_cli_tokens(argv: Sequence[str]) -> None:
    """Reject mutating/write verbs and flag-mutating options before argument parsing."""
    positionals: list[str] = []
    for tok in argv:
        if tok == "--":
            break
        if tok == "--seen" or tok.startswith("--seen="):
            raise PimPolicyError(
                "Flag '--seen' is forbidden: local-pim is strictly read-only and never mutates unread flags."
            )
        if tok.startswith("-"):
            continue
        positionals.append(tok)
        if len(positionals) <= 2 and tok.lower() in FORBIDDEN_WRITE_VERBS:
            raise PimPolicyError(
                f"Write/mutating operation '{tok}' is strictly forbidden by local-pim (read-only)."
            )


def _parse_json_stdout(raw: str, *, context: str) -> Any:
    text = raw.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise PimError(f"Invalid JSON output from {context}: {exc}") from exc


def parse_khal_json_output(raw: str) -> list[dict[str, Any]]:
    """Parse ``khal --json`` multi-array output into a flat list of event dicts.

    ``khal list --json`` emits one JSON array per day (and ``khal search --json``
    may wrap long lines inside a single JSON array), so ``JSONDecoder.raw_decode``
    is used iteratively across the entire stdout stream.
    """
    decoder = json.JSONDecoder()
    events: list[dict[str, Any]] = []
    idx = 0
    length = len(raw)
    while idx < length:
        while idx < length and raw[idx].isspace():
            idx += 1
        if idx >= length:
            break
        try:
            obj, next_idx = decoder.raw_decode(raw, idx)
        except json.JSONDecodeError as exc:
            raise PimError(f"Invalid JSON output from khal: {exc}") from exc
        if isinstance(obj, list):
            for item in obj:
                if isinstance(item, dict):
                    events.append(item)
        elif isinstance(obj, dict):
            events.append(obj)
        idx = next_idx
    return events


def _parse_khard_multivalue(raw_field: str) -> list[str]:
    """Convert khard's parsable dict/list field representation into a flat string list."""
    val = raw_field.strip()
    if not val or val in {"{}", "[]", "None"}:
        return []
    try:
        parsed = ast.literal_eval(val)
    except (ValueError, SyntaxError):
        return [val]
    results: list[str] = []
    if isinstance(parsed, dict):
        for entries in parsed.values():
            if isinstance(entries, (list, tuple)):
                for item in entries:
                    s = str(item).strip()
                    if s and s not in results:
                        results.append(s)
            elif entries is not None:
                s = str(entries).strip()
                if s and s not in results:
                    results.append(s)
    elif isinstance(parsed, (list, tuple)):
        for item in parsed:
            s = str(item).strip()
            if s and s not in results:
                results.append(s)
    elif parsed is not None:
        s = str(parsed).strip()
        if s:
            results.append(s)
    return results


def parse_khard_parsable_output(raw: str) -> list[dict[str, Any]]:
    """Parse ``khard list --parsable -F uid,name,emails,phone_numbers,address_book`` output."""
    contacts: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        uid = parts[0].strip()
        name = parts[1].strip()
        emails = _parse_khard_multivalue(parts[2]) if len(parts) > 2 else []
        phones = _parse_khard_multivalue(parts[3]) if len(parts) > 3 else []
        address_book = parts[4].strip() if len(parts) > 4 else ""
        contacts.append(
            {
                "uid": uid,
                "name": name,
                "emails": emails,
                "phone_numbers": phones,
                "address_book": address_book,
            }
        )
    return contacts


def _run_subprocess(
    cmd: list[str],
    *,
    env: Mapping[str, str],
    timeout_s: float,
    runner: SubprocessRunner,
) -> subprocess.CompletedProcess[str]:
    try:
        return runner(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            env=dict(env),
        )
    except subprocess.TimeoutExpired as exc:
        raise PimError(f"Command '{cmd[0]}' timed out after {int(timeout_s)}s.") from exc
    except OSError as exc:
        raise PimError(f"Failed to execute '{cmd[0]}': {exc}") from exc


def _extract_himalaya_error(proc: subprocess.CompletedProcess[str]) -> str:
    raw_out = (proc.stdout or "").strip()
    if raw_out.startswith("{"):
        try:
            payload = json.loads(raw_out)
            if isinstance(payload, dict) and payload.get("error"):
                return str(payload["error"])
        except json.JSONDecodeError:
            pass
    return (proc.stderr or raw_out or f"himalaya exited with status {proc.returncode}").strip()


def cmd_status(
    *,
    paths: PimPaths,
    which: WhichFn = shutil.which,
) -> dict[str, Any]:
    """Inspect ``$LIFEOS_CWD/PIM/`` configuration and installed binaries without side effects."""
    himalaya_bin = which("himalaya")
    pimsync_bin = which("pimsync")
    khal_bin = which("khal")
    khard_bin = which("khard")

    mail_cfg = _config_file_configured(paths.himalaya_conf)
    sync_cfg = _config_file_configured(paths.pimsync_conf)
    cal_cfg = _config_file_configured(paths.khal_conf)
    contacts_cfg = _config_file_configured(paths.khard_conf)

    ro_valid: bool | None = None
    ro_errors: list[str] = []
    if sync_cfg:
        ro_valid, ro_errors = validate_pimsync_config_read_only(paths.pimsync_conf)

    any_configured = any((mail_cfg, sync_cfg, cal_cfg, contacts_cfg))
    return {
        "configured": any_configured,
        "read_only": True,
        "pim_root": str(paths.root),
        "config_dir": str(paths.config_dir),
        "domains": {
            "mail": {
                "configured": mail_cfg,
                "config_path": str(paths.himalaya_conf),
                "binary": himalaya_bin,
                "available": bool(himalaya_bin),
            },
            "sync": {
                "configured": sync_cfg,
                "config_path": str(paths.pimsync_conf),
                "binary": pimsync_bin,
                "available": bool(pimsync_bin),
                "read_only_valid": ro_valid,
                "read_only_errors": ro_errors,
            },
            "calendar": {
                "configured": cal_cfg,
                "config_path": str(paths.khal_conf),
                "binary": khal_bin,
                "available": bool(khal_bin),
            },
            "contacts": {
                "configured": contacts_cfg,
                "config_path": str(paths.khard_conf),
                "binary": khard_bin,
                "available": bool(khard_bin),
            },
        },
        "binaries": {
            "himalaya": himalaya_bin,
            "pimsync": pimsync_bin,
            "khal": khal_bin,
            "khard": khard_bin,
        },
    }


def cmd_sync(
    *,
    paths: PimPaths,
    dry_run: bool = False,
    skip_missing_secrets: bool = False,
    env: Mapping[str, str],
    runner: SubprocessRunner = subprocess.run,
    which: WhichFn = shutil.which,
) -> dict[str, Any]:
    """Run ``pimsync sync`` against ``$LIFEOS_CWD/PIM/config/pimsync.conf`` with read-only check."""
    if not _config_file_configured(paths.pimsync_conf):
        return {
            "configured": False,
            "synced": False,
            "skipped": True,
            "dry_run": dry_run,
            "config_path": str(paths.pimsync_conf),
            "reason": "pimsync.conf not configured",
        }

    ro_ok, ro_errors = validate_pimsync_config_read_only(paths.pimsync_conf)
    if not ro_ok:
        raise PimPolicyError(
            "Refusing to run pimsync sync without remote read_only safeguard: "
            + "; ".join(ro_errors)
        )

    if skip_missing_secrets:
        missing = _missing_secret_vars(paths.pimsync_conf, env)
        if missing:
            return {
                "configured": True,
                "synced": False,
                "skipped": True,
                "degraded": True,
                "missing_secrets": missing,
                "dry_run": dry_run,
                "config_path": str(paths.pimsync_conf),
                "reason": f"Missing credential(s): {', '.join(missing)}",
            }

    pimsync_bin = which("pimsync")
    if not pimsync_bin:
        raise PimError("pimsync binary not found in PATH.")

    cmd = [pimsync_bin, "-c", str(paths.pimsync_conf), "sync"]
    if dry_run:
        cmd.append("-n")

    proc = _run_subprocess(cmd, env=env, timeout_s=PIM_SYNC_TIMEOUT_SECONDS, runner=runner)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit status {proc.returncode}").strip()
        raise PimError(f"pimsync sync failed: {detail}")

    return {
        "configured": True,
        "synced": not dry_run,
        "skipped": False,
        "dry_run": dry_run,
        "config_path": str(paths.pimsync_conf),
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def _himalaya_base_cmd(
    himalaya_bin: str,
    config_path: Path,
    *,
    account: str | None = None,
) -> list[str]:
    cmd = [himalaya_bin, "-c", str(config_path)]
    if account:
        if account.startswith("-"):
            raise PimPolicyError(f"Invalid account name '{account}'.")
        cmd.extend(["-a", account])
    cmd.append("--json")
    return cmd


def _himalaya_env(env: Mapping[str, str], config_path: Path) -> dict[str, str]:
    sub_env = dict(env)
    sub_env["HIMALAYA_CONFIG"] = str(config_path)
    return sub_env


def _validate_limit(limit: int) -> int:
    if limit < 1 or limit > MAX_MAIL_LIMIT:
        raise PimError(f"--limit must be between 1 and {MAX_MAIL_LIMIT} (got {limit}).")
    return limit


def _extract_envelopes(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict) and isinstance(payload.get("envelopes"), list):
        return [e for e in payload["envelopes"] if isinstance(e, dict)]
    if isinstance(payload, list):
        return [e for e in payload if isinstance(e, dict)]
    return []


def cmd_mail_list(
    *,
    paths: PimPaths,
    account: str | None = None,
    folder: str | None = None,
    limit: int = DEFAULT_MAIL_LIMIT,
    env: Mapping[str, str],
    runner: SubprocessRunner = subprocess.run,
    which: WhichFn = shutil.which,
) -> dict[str, Any]:
    """List mail envelopes strictly read-only via ``himalaya envelope list``."""
    _validate_limit(limit)
    if not _config_file_configured(paths.himalaya_conf):
        return {
            "configured": False,
            "account": account,
            "folder": folder or "INBOX",
            "envelopes": [],
            "reason": "himalaya.toml not configured",
        }

    himalaya_bin = which("himalaya")
    if not himalaya_bin:
        raise PimError("himalaya binary not found in PATH.")

    if folder and folder.startswith("-"):
        raise PimPolicyError(f"Invalid folder name '{folder}'.")

    cmd = _himalaya_base_cmd(himalaya_bin, paths.himalaya_conf, account=account)
    cmd.extend(["envelope", "list"])
    if folder:
        cmd.extend(["-m", folder])
    cmd.extend(["-s", str(limit)])
    validate_himalaya_command(cmd)

    proc = _run_subprocess(
        cmd,
        env=_himalaya_env(env, paths.himalaya_conf),
        timeout_s=PIM_READ_TIMEOUT_SECONDS,
        runner=runner,
    )
    if proc.returncode != 0:
        raise PimError(f"himalaya envelope list failed: {_extract_himalaya_error(proc)}")

    parsed = _parse_json_stdout(proc.stdout, context="himalaya envelope list")
    return {
        "configured": True,
        "account": account,
        "folder": folder or "INBOX",
        "envelopes": _extract_envelopes(parsed),
    }


def cmd_mail_search(
    *,
    paths: PimPaths,
    query: Sequence[str],
    account: str | None = None,
    folder: str | None = None,
    limit: int = DEFAULT_MAIL_LIMIT,
    env: Mapping[str, str],
    runner: SubprocessRunner = subprocess.run,
    which: WhichFn = shutil.which,
) -> dict[str, Any]:
    """Search mail envelopes strictly read-only via ``himalaya envelope search``."""
    _validate_limit(limit)
    tokens: list[str] = []
    if len(query) == 1 and any(ch.isspace() for ch in query[0]):
        try:
            tokens = shlex.split(query[0])
        except ValueError:
            tokens = query[0].split()
    else:
        tokens = [t for t in query if t.strip()]
    if not tokens:
        raise PimError("Mail search query must not be empty.")

    if not _config_file_configured(paths.himalaya_conf):
        return {
            "configured": False,
            "account": account,
            "folder": folder or "INBOX",
            "query": " ".join(tokens),
            "envelopes": [],
            "reason": "himalaya.toml not configured",
        }

    himalaya_bin = which("himalaya")
    if not himalaya_bin:
        raise PimError("himalaya binary not found in PATH.")

    if folder and folder.startswith("-"):
        raise PimPolicyError(f"Invalid folder name '{folder}'.")

    cmd = _himalaya_base_cmd(himalaya_bin, paths.himalaya_conf, account=account)
    cmd.extend(["envelope", "search"])
    if folder:
        cmd.extend(["-m", folder])
    cmd.extend(["-s", str(limit), "--", *tokens])
    validate_himalaya_command(cmd)

    proc = _run_subprocess(
        cmd,
        env=_himalaya_env(env, paths.himalaya_conf),
        timeout_s=PIM_READ_TIMEOUT_SECONDS,
        runner=runner,
    )
    if proc.returncode != 0:
        raise PimError(f"himalaya envelope search failed: {_extract_himalaya_error(proc)}")

    parsed = _parse_json_stdout(proc.stdout, context="himalaya envelope search")
    return {
        "configured": True,
        "account": account,
        "folder": folder or "INBOX",
        "query": " ".join(tokens),
        "envelopes": _extract_envelopes(parsed),
    }


def cmd_mail_read(
    *,
    paths: PimPaths,
    message_id: str,
    account: str | None = None,
    folder: str | None = None,
    env: Mapping[str, str],
    runner: SubprocessRunner = subprocess.run,
    which: WhichFn = shutil.which,
) -> dict[str, Any]:
    """Read a single mail message without mutating ``\\Seen``/unread flags.

    On ``himalaya v2.2.1``, ``message read`` leaves flags untouched by default
    and only marks ``\\Seen`` when ``--seen`` is passed. This function never
    passes ``--seen`` and explicitly validates the command against the read-only
    allowlist before execution.
    """
    clean_id = message_id.strip()
    if not clean_id or clean_id.startswith("-"):
        raise PimPolicyError(f"Invalid message ID '{message_id}'.")

    if not _config_file_configured(paths.himalaya_conf):
        raise PimError(f"himalaya.toml not configured at {paths.himalaya_conf}.")

    himalaya_bin = which("himalaya")
    if not himalaya_bin:
        raise PimError("himalaya binary not found in PATH.")

    if folder and folder.startswith("-"):
        raise PimPolicyError(f"Invalid folder name '{folder}'.")

    cmd = _himalaya_base_cmd(himalaya_bin, paths.himalaya_conf, account=account)
    cmd.extend(["message", "read"])
    if folder:
        cmd.extend(["-m", folder])
    cmd.extend(["--", clean_id])
    validate_himalaya_command(cmd)

    proc = _run_subprocess(
        cmd,
        env=_himalaya_env(env, paths.himalaya_conf),
        timeout_s=PIM_READ_TIMEOUT_SECONDS,
        runner=runner,
    )
    if proc.returncode != 0:
        raise PimError(f"himalaya message read failed: {_extract_himalaya_error(proc)}")

    parsed = _parse_json_stdout(proc.stdout, context="himalaya message read")
    return {
        "configured": True,
        "account": account,
        "folder": folder or "INBOX",
        "id": clean_id,
        "flags_preserved": True,
        "message": parsed,
    }


def _khal_json_args() -> list[str]:
    args: list[str] = []
    for fld in KHAL_JSON_FIELDS:
        args.extend(["--json", fld])
    return args


def cmd_cal(
    *,
    paths: PimPaths,
    action: str,
    query: str | None = None,
    days: int = DEFAULT_CAL_LIST_DAYS,
    env: Mapping[str, str],
    runner: SubprocessRunner = subprocess.run,
    which: WhichFn = shutil.which,
) -> dict[str, Any]:
    """Read local calendar events strictly via ``khal -c $LIFEOS_CWD/PIM/config/khal.conf``."""
    if action not in {"today", "week", "list", "search"}:
        raise PimPolicyError(f"Forbidden calendar subcommand '{action}'.")
    if action == "list" and (days < 1 or days > MAX_CAL_LIST_DAYS):
        raise PimError(f"--days must be between 1 and {MAX_CAL_LIST_DAYS} (got {days}).")
    if action == "search" and not (query and query.strip()):
        raise PimError("Calendar search query must not be empty.")

    if not _config_file_configured(paths.khal_conf):
        return {
            "configured": False,
            "action": action,
            "events": [],
            "reason": "khal.conf not configured",
        }

    khal_bin = which("khal")
    if not khal_bin:
        raise PimError("khal binary not found in PATH.")

    cmd = [khal_bin, "-c", str(paths.khal_conf), "--no-color"]
    if action == "today":
        cmd.extend(["list", *_khal_json_args(), "today", "1d"])
    elif action == "week":
        cmd.extend(["list", *_khal_json_args(), "today", "7d"])
    elif action == "list":
        cmd.extend(["list", *_khal_json_args(), "today", f"{days}d"])
    else:
        assert query is not None
        cmd.extend(["search", *_khal_json_args(), "--", query.strip()])

    proc = _run_subprocess(cmd, env=env, timeout_s=PIM_READ_TIMEOUT_SECONDS, runner=runner)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit status {proc.returncode}").strip()
        raise PimError(f"khal {action} failed: {detail}")

    events = parse_khal_json_output(proc.stdout)
    res: dict[str, Any] = {
        "configured": True,
        "action": action,
        "events": events,
    }
    if action == "list":
        res["days"] = days
    if action == "search" and query is not None:
        res["query"] = query.strip()
    return res


def cmd_contacts_search(
    *,
    paths: PimPaths,
    query: str,
    env: Mapping[str, str],
    runner: SubprocessRunner = subprocess.run,
    which: WhichFn = shutil.which,
) -> dict[str, Any]:
    """Search local contacts strictly read-only via ``khard -c $LIFEOS_CWD/PIM/config/khard.conf``."""
    clean_query = query.strip()
    if not clean_query:
        raise PimError("Contacts search query must not be empty.")

    khard_bin = which("khard")
    if not khard_bin:
        raise PimError("khard binary not found in PATH (optional contacts tool unavailable).")
    if not _config_file_configured(paths.khard_conf):
        raise PimError(f"khard.conf not configured at {paths.khard_conf}.")

    cmd = [
        khard_bin,
        "-c",
        str(paths.khard_conf),
        "list",
        "--parsable",
        "-F",
        "uid,name,emails,phone_numbers,address_book",
        "--",
        clean_query,
    ]
    proc = _run_subprocess(cmd, env=env, timeout_s=PIM_READ_TIMEOUT_SECONDS, runner=runner)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit status {proc.returncode}").strip()
        raise PimError(f"khard search failed: {detail}")

    return {
        "configured": True,
        "query": clean_query,
        "contacts": parse_khard_parsable_output(proc.stdout),
    }


def _atomic_write_json_0600(target: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write *payload* as JSON to *target* with strict ``0600`` permissions."""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent, 0o700)
    except OSError:
        pass
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.tmp"
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        os.chmod(target, 0o600)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _count_contacts_read_only(
    *,
    paths: PimPaths,
    env: Mapping[str, str],
    runner: SubprocessRunner,
    which: WhichFn,
) -> tuple[int, str | None]:
    """Return ``(contacts_count, optional_error)`` strictly via read-only ``khard list``."""
    khard_bin = which("khard")
    if not khard_bin:
        return 0, None
    if not _config_file_configured(paths.khard_conf):
        return 0, None
    cmd = [khard_bin, "-c", str(paths.khard_conf), "list", "--parsable", "-F", "uid,name"]
    proc = _run_subprocess(cmd, env=env, timeout_s=PIM_READ_TIMEOUT_SECONDS, runner=runner)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit status {proc.returncode}").strip()
        return 0, f"khard list failed: {detail}"
    count = sum(1 for line in proc.stdout.splitlines() if line.strip())
    return count, None


def cmd_snapshot(
    *,
    paths: PimPaths,
    out_path: Path | None = None,
    days: int = DEFAULT_CAL_LIST_DAYS,
    mail_limit: int = DEFAULT_MAIL_LIMIT,
    sync_error: str | None = None,
    env: Mapping[str, str],
    runner: SubprocessRunner = subprocess.run,
    which: WhichFn = shutil.which,
) -> dict[str, Any]:
    """Deterministically ingest current PIM state to ``$LIFEOS_CWD/PIM/state/latest.json`` (0 LLM).

    Captures status, today + upcoming calendar events, recent mail envelope headers
    (with unread count), and contacts count. Atomically writes ``0600`` JSON to
    *out_path* (default: ``$LIFEOS_CWD/PIM/state/latest.json``). When no PIM domain
    is configured and *out_path* is omitted, returns a clean no-op without creating
    spurious files on disk.
    """
    if days < 1 or days > MAX_CAL_LIST_DAYS:
        raise PimError(f"--days must be between 1 and {MAX_CAL_LIST_DAYS} (got {days}).")
    _validate_limit(mail_limit)

    target_path = out_path.expanduser() if out_path is not None else paths.latest_snapshot
    if out_path is not None:
        pim_root_real = Path(os.path.realpath(paths.root))
        target_real = Path(os.path.realpath(target_path))
        if not target_real.is_relative_to(pim_root_real):
            raise PimError(
                f"Snapshot output path {target_path} must stay confined inside {paths.root}."
            )
    status = cmd_status(paths=paths, which=which)
    generated_at = datetime.now(timezone.utc).isoformat()

    if not status["configured"] and out_path is None:
        return {
            "schema_version": 1,
            "generated_at": generated_at,
            "configured": False,
            "written": False,
            "skipped": True,
            "snapshot_path": str(target_path),
            "status": status,
            "calendar": {"configured": False, "days": days, "today": [], "upcoming": []},
            "mail": {"configured": False, "limit": mail_limit, "envelopes": [], "unread_count": 0},
            "contacts": {
                "configured": False,
                "available": status["domains"]["contacts"]["available"],
                "count": 0,
            },
            "errors": {},
        }

    errors: dict[str, str] = {}
    if sync_error and sync_error.strip():
        errors["sync"] = sync_error.strip()

    # 1. Calendar (today + upcoming N days)
    cal_configured = bool(status["domains"]["calendar"]["configured"])
    cal_today: list[dict[str, Any]] = []
    cal_upcoming: list[dict[str, Any]] = []
    if cal_configured:
        try:
            cal_today = cmd_cal(paths=paths, action="today", env=env, runner=runner, which=which)[
                "events"
            ]
            cal_upcoming = cmd_cal(
                paths=paths, action="list", days=days, env=env, runner=runner, which=which
            )["events"]
        except PimError as exc:
            errors["calendar"] = str(exc)

    # 2. Mail (recent envelope headers only — never mutating \Seen flags)
    mail_configured = bool(status["domains"]["mail"]["configured"])
    mail_envelopes: list[dict[str, Any]] = []
    if mail_configured:
        try:
            mail_envelopes = cmd_mail_list(
                paths=paths, limit=mail_limit, env=env, runner=runner, which=which
            )["envelopes"]
        except PimError as exc:
            errors["mail"] = str(exc)
    unread_count = sum(1 for item in mail_envelopes if "Seen" not in (item.get("flags") or []))

    # 3. Contacts (count only — never dumping full directory into snapshot)
    contacts_configured = bool(status["domains"]["contacts"]["configured"])
    contacts_count = 0
    if contacts_configured:
        contacts_count, contacts_err = _count_contacts_read_only(
            paths=paths, env=env, runner=runner, which=which
        )
        if contacts_err:
            errors["contacts"] = contacts_err

    snapshot: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": generated_at,
        "configured": bool(status["configured"]),
        "written": True,
        "skipped": False,
        "snapshot_path": str(target_path),
        "status": status,
        "calendar": {
            "configured": cal_configured,
            "days": days,
            "today": cal_today,
            "upcoming": cal_upcoming,
        },
        "mail": {
            "configured": mail_configured,
            "limit": mail_limit,
            "envelopes": mail_envelopes,
            "unread_count": unread_count,
        },
        "contacts": {
            "configured": contacts_configured,
            "available": bool(status["domains"]["contacts"]["available"]),
            "count": contacts_count,
        },
        "errors": errors,
    }
    _atomic_write_json_0600(target_path, snapshot)
    return snapshot


def format_pim_recap(
    snapshot: Mapping[str, Any] | None,
    *,
    style: str = "compact",
    calendar_limit: int | None = None,
    mail_limit: int | None = None,
) -> dict[str, Any]:
    """Render a deterministic Markdown/text PIM recap from a snapshot dict (0 LLM)."""
    if not isinstance(snapshot, Mapping):
        return {
            "configured": False,
            "degraded": False,
            "error_sources": [],
            "style": style,
            "markdown": "",
            "calendar_count": 0,
            "mail_count": 0,
            "unread_count": 0,
        }

    raw_errors = snapshot.get("errors")
    errors: dict[str, str] = (
        {
            str(k).strip().lower(): str(v).strip()
            for k, v in raw_errors.items()
            if str(k).strip() and str(v).strip()
        }
        if isinstance(raw_errors, Mapping)
        else {}
    )
    error_sources = sorted(errors.keys())
    degraded = bool(error_sources)

    if not snapshot.get("configured") and not degraded:
        return {
            "configured": False,
            "degraded": False,
            "error_sources": [],
            "style": style,
            "markdown": "",
            "calendar_count": 0,
            "mail_count": 0,
            "unread_count": 0,
        }

    detailed = style == "detailed"
    cal_cap = calendar_limit if calendar_limit is not None else (10 if detailed else 5)
    mail_cap = mail_limit if mail_limit is not None else (10 if detailed else 5)

    sections: list[str] = []
    cal = snapshot.get("calendar") or {}
    today_events = cal.get("today") if isinstance(cal, Mapping) else []
    if not isinstance(today_events, list):
        today_events = []
    upcoming_events = cal.get("upcoming") if isinstance(cal, Mapping) else []
    if not isinstance(upcoming_events, list):
        upcoming_events = []

    shown_events = [ev for ev in today_events[: max(0, cal_cap)] if isinstance(ev, Mapping)]
    today_keys = {
        (str(ev.get("start-long") or ev.get("start") or ""), str(ev.get("title") or ""))
        for ev in today_events
        if isinstance(ev, Mapping)
    }
    extra_upcoming = [
        ev
        for ev in upcoming_events
        if isinstance(ev, Mapping)
        and (str(ev.get("start-long") or ev.get("start") or ""), str(ev.get("title") or ""))
        not in today_keys
    ][: max(0, cal_cap)]

    if shown_events:
        if detailed:
            lines = ["Today calendar events:"]
            for ev in shown_events:
                start = str(ev.get("start-long") or ev.get("start") or "")
                end = str(ev.get("end-long") or ev.get("end") or "")
                title = str(ev.get("title") or "(untitled)")
                location = str(ev.get("location") or "")
                loc = f" @ {location}" if location else ""
                lines.append(f"- {start} - {end}: {title}{loc}")
        else:
            lines = ["**Today calendar recap:**"]
            for ev in shown_events:
                start = str(ev.get("start-long") or ev.get("start") or "")
                title = str(ev.get("title") or "(untitled)")
                lines.append(f"- {start}: {title}")
        sections.append("\n".join(lines))

    if extra_upcoming:
        if detailed:
            lines = ["Upcoming calendar events:"]
            for ev in extra_upcoming:
                start = str(ev.get("start-long") or ev.get("start") or "")
                end = str(ev.get("end-long") or ev.get("end") or "")
                title = str(ev.get("title") or "(untitled)")
                location = str(ev.get("location") or "")
                loc = f" @ {location}" if location else ""
                lines.append(f"- {start} - {end}: {title}{loc}")
        else:
            lines = ["**Upcoming calendar:**"]
            for ev in extra_upcoming:
                start = str(ev.get("start-long") or ev.get("start") or "")
                title = str(ev.get("title") or "(untitled)")
                lines.append(f"- {start}: {title}")
        sections.append("\n".join(lines))

    mail = snapshot.get("mail") or {}
    envelopes = mail.get("envelopes") if isinstance(mail, Mapping) else []
    if not isinstance(envelopes, list):
        envelopes = []
    unread = int(mail.get("unread_count", 0)) if isinstance(mail, Mapping) else 0

    shown_mail = [item for item in envelopes[: max(0, mail_cap)] if isinstance(item, Mapping)]
    if shown_mail:
        if detailed:
            lines = [f"Recent inbox envelopes ({len(envelopes)} listed, {unread} unread):"]
            for item in shown_mail:
                subj = str(item.get("subject") or "(no subject)")
                frm = item.get("from")
                sender = ""
                if isinstance(frm, list) and frm and isinstance(frm[0], Mapping):
                    sender = str(frm[0].get("name") or frm[0].get("email") or "")
                elif isinstance(frm, Mapping):
                    sender = str(frm.get("name") or frm.get("email") or "")
                elif frm:
                    sender = str(frm)
                lines.append(f"- {sender}: {subj}")
        else:
            lines = [f"**Recent mail:** {len(envelopes)} listed ({unread} unread)"]
            for item in shown_mail:
                subj = str(item.get("subject") or "(no subject)")
                lines.append(f"- {subj}")
        sections.append("\n".join(lines))

    if degraded:
        sources_csv = ", ".join(error_sources)
        if detailed:
            err_lines = [f"PIM degraded (affected sources: {sources_csv}):"]
            for src in error_sources:
                err_lines.append(f"- {src}: {errors[src]}")
            sections.append("\n".join(err_lines))
        else:
            sections.append(
                f"**PIM status:** degraded ({sources_csv}) — run `local-pim doctor` for details"
            )

    return {
        "configured": bool(snapshot.get("configured")),
        "degraded": degraded,
        "error_sources": error_sources,
        "style": style,
        "markdown": "\n\n".join(sections),
        "calendar_count": len(shown_events),
        "mail_count": len(shown_mail),
        "unread_count": unread,
    }


def _load_cached_snapshot(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def cmd_recap(
    *,
    paths: PimPaths,
    style: str = "compact",
    calendar_limit: int | None = None,
    mail_limit: int | None = None,
    refresh: bool = True,
    env: Mapping[str, str],
    runner: SubprocessRunner = subprocess.run,
    which: WhichFn = shutil.which,
) -> dict[str, Any]:
    """Refresh or read the local PIM snapshot and return a concise recap (0 LLM)."""
    if style not in {"compact", "detailed"}:
        raise PimError(f"Unsupported recap --style '{style}' (expected compact or detailed).")
    if calendar_limit is not None and calendar_limit < 0:
        raise PimError(f"--calendar-limit must be >= 0 (got {calendar_limit}).")
    if mail_limit is not None and (mail_limit < 0 or mail_limit > MAX_MAIL_LIMIT):
        raise PimError(f"--mail-limit must be between 0 and {MAX_MAIL_LIMIT} (got {mail_limit}).")

    snapshot: dict[str, Any] | None = None
    if refresh:
        fetch_mail_limit = max(10, mail_limit or 10)
        try:
            snapshot = cmd_snapshot(
                paths=paths,
                mail_limit=fetch_mail_limit,
                env=env,
                runner=runner,
                which=which,
            )
        except PimError:
            snapshot = None

    if snapshot is None or not snapshot.get("configured"):
        if paths.latest_snapshot.is_file():
            cached = _load_cached_snapshot(paths.latest_snapshot)
            if cached is None:
                snapshot = {
                    "configured": True,
                    "errors": {
                        "snapshot": "PIM snapshot latest.json is unreadable or invalid JSON.",
                    },
                }
            elif cached.get("configured") or (
                isinstance(cached.get("errors"), Mapping) and bool(cached.get("errors"))
            ):
                snapshot = cached

    return format_pim_recap(
        snapshot,
        style=style,
        calendar_limit=calendar_limit,
        mail_limit=mail_limit,
    )


def _render_starter_templates(paths: PimPaths) -> dict[Path, str]:
    """Build strictly read-only, commented starter templates for ``$LIFEOS_CWD/PIM/config/*``.

    Templates are commented out by default so ``local-pim status`` and ``pim-sync-local``
    stay cleanly unconfigured until the Principal fills in provider details.
    """
    himalaya_tpl = (
        "# MyPAI read-only Himalaya v2.2.1 configuration ($LIFEOS_CWD/PIM/config/himalaya.toml)\n"
        "# Fill in your IMAP server/email and uncomment the lines below.\n"
        "# Secrets stay in KeePassXC (kpxc://mypai/mypai@pim-imap.localhost -> PIM_IMAP_PASSWORD).\n"
        "# Strictly read-only: IMAP only (no SMTP/send backend); local-pim never passes --seen or write verbs.\n"
        "#\n"
        "# [accounts.primary]\n"
        "# default = true\n"
        '# email = "you@example.com"\n'
        '# display-name = "Your Name"\n'
        "#\n"
        "# [accounts.primary.imap]\n"
        '# server = "imap.example.com:993"\n'
        "#\n"
        "# [accounts.primary.imap.sasl.plain]\n"
        '# username = "you@example.com"\n'
        '# password = { cmd = "printenv PIM_IMAP_PASSWORD" }\n'
    )
    pimsync_tpl = (
        "# MyPAI strictly read-only pimsync v0.5 configuration ($LIFEOS_CWD/PIM/config/pimsync.conf)\n"
        "# Every remote storage (caldav / carddav) MUST keep the `read_only` directive.\n"
        "# Secrets stay in KeePassXC (PIM_CALDAV_PASSWORD / PIM_CARDDAV_PASSWORD).\n"
        "#\n"
        f"# status_path {paths.status_dir}\n"
        "#\n"
        "# storage local_cal {\n"
        "#     type vdir/icalendar\n"
        f"#     path {paths.calendars_dir}\n"
        "#     fileext ics\n"
        "# }\n"
        "#\n"
        "# storage remote_cal {\n"
        "#     type caldav\n"
        "#     read_only\n"
        "#     url https://caldav.example.com/\n"
        "#     username you@example.com\n"
        "#     password {\n"
        "#         cmd printenv PIM_CALDAV_PASSWORD\n"
        "#     }\n"
        "# }\n"
        "#\n"
        "# pair calendars {\n"
        "#     storage_a local_cal\n"
        "#     storage_b remote_cal\n"
        "#     collections all\n"
        "# }\n"
        "#\n"
        "# Optional read-only CardDAV contacts mirror:\n"
        "# storage local_contacts {\n"
        "#     type vdir/vcard\n"
        f"#     path {paths.contacts_dir}\n"
        "#     fileext vcf\n"
        "# }\n"
        "#\n"
        "# storage remote_contacts {\n"
        "#     type carddav\n"
        "#     read_only\n"
        "#     url https://carddav.example.com/\n"
        "#     username you@example.com\n"
        "#     password {\n"
        "#         cmd printenv PIM_CARDDAV_PASSWORD\n"
        "#     }\n"
        "# }\n"
        "#\n"
        "# pair contacts {\n"
        "#     storage_a local_contacts\n"
        "#     storage_b remote_contacts\n"
        "#     collections all\n"
        "# }\n"
    )
    khal_tpl = (
        "# MyPAI read-only khal configuration ($LIFEOS_CWD/PIM/config/khal.conf)\n"
        "# Uncomment once pimsync populates $LIFEOS_CWD/PIM/calendars/.\n"
        "#\n"
        "# [calendars]\n"
        "# [[synced]]\n"
        f"# path = {paths.calendars_dir}/*\n"
        "# type = discover\n"
        "# readonly = True\n"
        "#\n"
        "# [locale]\n"
        "# timeformat = %H:%M\n"
        "# dateformat = %Y-%m-%d\n"
        "# longdateformat = %Y-%m-%d\n"
        "# datetimeformat = %Y-%m-%d %H:%M\n"
        "# longdatetimeformat = %Y-%m-%d %H:%M\n"
        "# firstweekday = 0\n"
    )
    khard_tpl = (
        "# MyPAI optional read-only khard configuration ($LIFEOS_CWD/PIM/config/khard.conf)\n"
        "# Uncomment once pimsync populates $LIFEOS_CWD/PIM/contacts/.\n"
        "#\n"
        "# [addressbooks]\n"
        "# [[synced]]\n"
        f"# path = {paths.contacts_dir}/default\n"
        "#\n"
        "# [general]\n"
        "# default_action = list\n"
        "# show_nicknames = yes\n"
    )
    return {
        paths.himalaya_conf: himalaya_tpl,
        paths.pimsync_conf: pimsync_tpl,
        paths.khal_conf: khal_tpl,
        paths.khard_conf: khard_tpl,
    }


def _chmod_strict(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def cmd_init_templates(
    *,
    paths: PimPaths,
    force: bool = False,
) -> dict[str, Any]:
    """Create ``$LIFEOS_CWD/PIM/`` dirs (0700) and commented read-only config templates (0600)."""
    for directory in (
        paths.root,
        paths.config_dir,
        paths.status_dir,
        paths.state_dir,
        paths.calendars_dir,
        paths.contacts_dir,
    ):
        directory.mkdir(parents=True, exist_ok=True)
        _chmod_strict(directory, 0o700)

    written: list[str] = []
    skipped: list[str] = []
    for target, content in _render_starter_templates(paths).items():
        if target.exists() and not force:
            skipped.append(str(target))
            continue
        target.write_text(content, encoding="utf-8")
        _chmod_strict(target, 0o600)
        written.append(str(target))

    return {
        "ok": True,
        "pim_root": str(paths.root),
        "config_dir": str(paths.config_dir),
        "forced": force,
        "written": written,
        "skipped": skipped,
    }


def _default_doctor_http_get(
    url: str,
    headers: Mapping[str, str],
    timeout_s: float,
) -> tuple[int, dict[str, Any] | None]:
    with httpx.Client(timeout=timeout_s) as client:
        resp = client.get(url, headers=dict(headers))
    payload: dict[str, Any] | None = None
    try:
        parsed = resp.json()
        if isinstance(parsed, dict):
            payload = parsed
    except Exception:
        payload = None
    return int(resp.status_code), payload


def _parse_iso_ts(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def cmd_doctor(
    *,
    paths: PimPaths,
    env: Mapping[str, str],
    which: WhichFn = shutil.which,
    http_get: DoctorHttpGetFn = _default_doctor_http_get,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Deterministic zero-secret PIM health check (binaries, configs, secrets, snapshot, gateway)."""
    ref_now = now or datetime.now(timezone.utc)
    status = cmd_status(paths=paths, which=which)
    checks: list[dict[str, Any]] = []

    # 1. Host binaries
    for binary in ("himalaya", "pimsync", "khal", "khard"):
        bin_path = status["binaries"].get(binary)
        is_optional = binary == "khard"
        if bin_path:
            checks.append({"name": f"bin:{binary}", "status": "ok", "detail": bin_path})
        else:
            checks.append(
                {
                    "name": f"bin:{binary}",
                    "status": "warn" if is_optional else "fail",
                    "detail": "not found in PATH",
                }
            )

    # 2. Config files, permissions, and pimsync read-only policy
    config_details: dict[str, dict[str, Any]] = {}
    for domain, cfg_path in (
        ("mail", paths.himalaya_conf),
        ("sync", paths.pimsync_conf),
        ("calendar", paths.khal_conf),
        ("contacts", paths.khard_conf),
    ):
        exists = cfg_path.is_file()
        configured = _config_file_configured(cfg_path)
        perm_ok = True
        mode_octal: str | None = None
        if exists:
            try:
                mode = cfg_path.stat().st_mode & 0o777
                mode_octal = oct(mode)
                perm_ok = (mode & 0o077) == 0
            except OSError:
                perm_ok = False
        ro_valid: bool | None = None
        ro_errors: list[str] = []
        if domain == "sync" and configured:
            ro_valid, ro_errors = validate_pimsync_config_read_only(cfg_path)

        config_details[domain] = {
            "path": str(cfg_path),
            "exists": exists,
            "configured": configured,
            "mode": mode_octal,
            "permissions_ok": perm_ok,
            **(
                {"read_only_valid": ro_valid, "read_only_errors": ro_errors}
                if domain == "sync"
                else {}
            ),
        }

        if domain == "sync" and configured and not ro_valid:
            checks.append(
                {
                    "name": f"config:{domain}",
                    "status": "fail",
                    "detail": "; ".join(ro_errors) or "pimsync.conf read_only policy failed",
                }
            )
        elif configured and not perm_ok:
            checks.append(
                {
                    "name": f"config:{domain}",
                    "status": "warn",
                    "detail": f"configured but overly permissive mode {mode_octal} (expected 0600)",
                }
            )
        elif configured:
            checks.append(
                {
                    "name": f"config:{domain}",
                    "status": "ok",
                    "detail": f"configured ({cfg_path.name})",
                }
            )
        else:
            checks.append(
                {
                    "name": f"config:{domain}",
                    "status": "warn",
                    "detail": "template only"
                    if exists
                    else "missing (run `local-pim init-templates`)",
                }
            )

    # 3. KeePassXC secret env vars (strictly boolean presence — NEVER values or lengths)
    secrets_presence: dict[str, bool] = {}
    for var_name in PIM_SECRET_ENV_VARS:
        present = bool((env.get(var_name) or "").strip())
        secrets_presence[var_name] = present
        checks.append(
            {
                "name": f"secret:{var_name}",
                "status": "ok" if present else "warn",
                "detail": "present in env" if present else "not set in current env",
            }
        )

    # 4. Latest snapshot ($LIFEOS_CWD/PIM/state/latest.json)
    snap_info: dict[str, Any] = {
        "path": str(paths.latest_snapshot),
        "exists": paths.latest_snapshot.is_file(),
        "valid": False,
        "age_seconds": None,
        "counts": {},
    }
    if not paths.latest_snapshot.is_file():
        checks.append(
            {
                "name": "snapshot:latest",
                "status": "warn",
                "detail": "not generated yet (run `local-pim snapshot`)",
            }
        )
    else:
        snap = _load_cached_snapshot(paths.latest_snapshot)
        if snap is None:
            checks.append(
                {
                    "name": "snapshot:latest",
                    "status": "fail",
                    "detail": f"unreadable or invalid JSON at {paths.latest_snapshot}",
                }
            )
        else:
            snap_info["valid"] = True
            gen_dt = _parse_iso_ts(snap.get("generated_at"))
            age_s = max(0, int((ref_now - gen_dt).total_seconds())) if gen_dt else None
            cal_raw = snap.get("calendar")
            cal: dict[str, Any] = cal_raw if isinstance(cal_raw, dict) else {}
            mail_raw = snap.get("mail")
            mail: dict[str, Any] = mail_raw if isinstance(mail_raw, dict) else {}
            contacts_raw = snap.get("contacts")
            contacts: dict[str, Any] = contacts_raw if isinstance(contacts_raw, dict) else {}
            counts = {
                "today_events": len(cal.get("today") or [])
                if isinstance(cal.get("today"), list)
                else 0,
                "upcoming_events": len(cal.get("upcoming") or [])
                if isinstance(cal.get("upcoming"), list)
                else 0,
                "mail_envelopes": len(mail.get("envelopes") or [])
                if isinstance(mail.get("envelopes"), list)
                else 0,
                "unread_mail": int(mail.get("unread_count") or 0),
                "contacts": int(contacts.get("count") or 0),
            }
            snap_errors_raw = snap.get("errors")
            snap_error_sources = (
                sorted(
                    str(k).strip().lower()
                    for k, v in snap_errors_raw.items()
                    if str(k).strip() and str(v).strip()
                )
                if isinstance(snap_errors_raw, dict)
                else []
            )
            snap_info["age_seconds"] = age_s
            snap_info["counts"] = counts
            snap_info["degraded"] = bool(snap_error_sources)
            snap_info["error_sources"] = snap_error_sources
            snap_detail = (
                f"age={age_s}s events={counts['today_events']}/{counts['upcoming_events']} "
                f"mail={counts['mail_envelopes']} (unread={counts['unread_mail']})"
            )
            if snap_error_sources:
                snap_detail += f" degraded=[{','.join(snap_error_sources)}]"
            checks.append(
                {
                    "name": "snapshot:latest",
                    "status": "warn" if snap_error_sources else "ok",
                    "detail": snap_detail,
                }
            )

    # 5. Gateway /v1/pim/summary reachability
    gw_url = f"{resolve_gateway_url(env=env)}/v1/pim/summary"
    gw_headers: dict[str, str] = {}
    gw_token = resolve_gateway_token(env=env)
    if gw_token:
        gw_headers["Authorization"] = f"Bearer {gw_token}"
    gateway_info: dict[str, Any] = {
        "url": gw_url,
        "reachable": False,
        "status_code": None,
        "configured": None,
        "error": None,
    }
    try:
        code, payload = http_get(gw_url, gw_headers, PIM_DOCTOR_HTTP_TIMEOUT_SECONDS)
        gateway_info["status_code"] = code
        if code == 200 and isinstance(payload, dict):
            gateway_info["reachable"] = True
            gateway_info["configured"] = bool(payload.get("configured", False))
            gw_degraded = bool(payload.get("degraded", False))
            gw_err_sources = [
                str(s) for s in (payload.get("error_sources") or []) if str(s).strip()
            ]
            gateway_info["degraded"] = gw_degraded
            gateway_info["error_sources"] = gw_err_sources
            gw_detail = f"HTTP 200 (configured={gateway_info['configured']})"
            if gw_degraded:
                gw_detail += f" degraded=[{','.join(gw_err_sources)}]"
            checks.append(
                {
                    "name": "gateway:pim_summary",
                    "status": "warn" if gw_degraded else "ok",
                    "detail": gw_detail,
                }
            )
        elif code in (401, 403):
            gateway_info["reachable"] = True
            gateway_info["error"] = f"HTTP {code} (missing/invalid Bearer token)"
            checks.append(
                {
                    "name": "gateway:pim_summary",
                    "status": "warn",
                    "detail": gateway_info["error"],
                }
            )
        else:
            gateway_info["error"] = f"HTTP {code}"
            checks.append(
                {
                    "name": "gateway:pim_summary",
                    "status": "warn",
                    "detail": f"unexpected HTTP {code}",
                }
            )
    except Exception as exc:
        gateway_info["error"] = str(exc)[:180]
        checks.append(
            {
                "name": "gateway:pim_summary",
                "status": "warn",
                "detail": f"unreachable ({gateway_info['error']})",
            }
        )

    fail_count = sum(1 for c in checks if c["status"] == "fail")
    warn_count = sum(1 for c in checks if c["status"] == "warn")
    return {
        "ok": fail_count == 0,
        "read_only": True,
        "pim_root": str(paths.root),
        "configured": status["configured"],
        "fail_count": fail_count,
        "warn_count": warn_count,
        "binaries": status["binaries"],
        "configs": config_details,
        "secrets": secrets_presence,
        "snapshot": snap_info,
        "gateway": gateway_info,
        "checks": checks,
    }


def _format_human_init_templates(data: dict[str, Any]) -> str:
    lines = [f"PIM config directory: {data['config_dir']} (0700)"]
    for p in data.get("written") or []:
        lines.append(f"  + wrote {p} (0600)")
    for p in data.get("skipped") or []:
        lines.append(f"  = skipped existing {p} (use --force to overwrite)")
    lines.append(
        "Next: uncomment and populate provider settings, add KeePassXC entries "
        "(PIM_IMAP_PASSWORD / PIM_CALDAV_PASSWORD / PIM_CARDDAV_PASSWORD), "
        "then run `local-pim doctor`."
    )
    return "\n".join(lines)


def _format_human_doctor(data: dict[str, Any]) -> str:
    badge = "PASS" if data["ok"] else "FAIL"
    lines = [
        f"local-pim doctor [{badge}] root={data['pim_root']} "
        f"(configured={'yes' if data['configured'] else 'no'}, "
        f"fails={data['fail_count']}, warns={data['warn_count']})"
    ]
    for chk in data.get("checks") or []:
        tag = str(chk["status"]).upper().ljust(4)
        lines.append(f"  [{tag}] {chk['name']}: {chk['detail']}")
    return "\n".join(lines)


def _format_human_status(data: dict[str, Any]) -> str:
    lines = [
        f"Local PIM configured: {'yes' if data['configured'] else 'no'} (root: {data['pim_root']})"
    ]
    for domain, info in data["domains"].items():
        cfg_state = "configured" if info["configured"] else "unconfigured"
        bin_state = info["binary"] or "missing"
        extra = ""
        if domain == "sync" and info["configured"]:
            extra = (
                " [read_only OK]"
                if info.get("read_only_valid")
                else f" [read_only INVALID: {'; '.join(info.get('read_only_errors') or [])}]"
            )
        lines.append(f"- {domain}: {cfg_state} (bin={bin_state}){extra}")
    return "\n".join(lines)


def _format_human_envelopes(data: dict[str, Any]) -> str:
    if not data.get("configured"):
        return f"Mail unconfigured ({data.get('reason', 'missing himalaya.toml')})."
    envs = data.get("envelopes") or []
    if not envs:
        return "No messages."
    lines: list[str] = []
    for env_item in envs:
        mid = env_item.get("id", "?")
        subj = env_item.get("subject") or "(no subject)"
        date = env_item.get("date") or ""
        raw_from = env_item.get("from")
        sender = ""
        if isinstance(raw_from, list) and raw_from:
            first = raw_from[0]
            if isinstance(first, dict):
                sender = str(first.get("name") or first.get("email") or "")
        elif isinstance(raw_from, dict):
            sender = str(raw_from.get("name") or raw_from.get("email") or "")
        elif raw_from:
            sender = str(raw_from)
        lines.append(f"[{mid}] {date} | {sender} | {subj}")
    return "\n".join(lines)


def _format_human_events(data: dict[str, Any]) -> str:
    if not data.get("configured"):
        return f"Calendar unconfigured ({data.get('reason', 'missing khal.conf')})."
    events = data.get("events") or []
    if not events:
        return "No events."
    lines: list[str] = []
    for ev in events:
        start = ev.get("start-long") or ""
        end = ev.get("end-long") or ""
        title = ev.get("title") or "(untitled)"
        cal = ev.get("calendar") or ""
        loc = ev.get("location") or ""
        loc_suffix = f" @ {loc}" if loc else ""
        cal_prefix = f"[{cal}] " if cal else ""
        lines.append(f"{cal_prefix}{start} - {end}: {title}{loc_suffix}")
    return "\n".join(lines)


def _format_human_contacts(data: dict[str, Any]) -> str:
    contacts = data.get("contacts") or []
    if not contacts:
        return "No contacts."
    lines: list[str] = []
    for item in contacts:
        name = item.get("name") or "(unnamed)"
        emails = ", ".join(item.get("emails") or [])
        phones = ", ".join(item.get("phone_numbers") or [])
        parts = [name]
        if emails:
            parts.append(emails)
        if phones:
            parts.append(phones)
        lines.append(" | ".join(parts))
    return "\n".join(lines)


def _format_human_message(data: dict[str, Any]) -> str:
    msg = data.get("message")
    if isinstance(msg, dict):
        parts = msg.get("parts")
        if isinstance(parts, list) and parts:
            out_lines: list[str] = []
            for part in parts:
                if not isinstance(part, dict):
                    continue
                body = part.get("body")
                if isinstance(body, dict) and isinstance(body.get("Text"), str):
                    out_lines.append(body["Text"].rstrip())
            if out_lines:
                return "\n\n".join(out_lines)
    return json.dumps(msg, ensure_ascii=False, indent=2)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local-pim",
        description=(
            "Strictly read-only local PIM reader (himalaya, pimsync, khal, khard) "
            "confined to $LIFEOS_CWD/PIM/."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Inspect PIM config and binary availability")
    p_status.add_argument("--json", action="store_true", help="Emit JSON output")

    p_init = sub.add_parser(
        "init-templates",
        help="Write commented read-only starter templates to $LIFEOS_CWD/PIM/config/",
    )
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config files")
    p_init.add_argument("--json", action="store_true", help="Emit JSON output")

    p_doctor = sub.add_parser(
        "doctor",
        help="Run zero-secret PIM health check (binaries, configs, secrets, snapshot, gateway)",
    )
    p_doctor.add_argument("--json", action="store_true", help="Emit JSON output")

    p_sync = sub.add_parser("sync", help="Run read-only pimsync pull sync")
    p_sync.add_argument("--dry-run", action="store_true", help="Pass -n to pimsync sync")
    p_sync.add_argument(
        "--skip-missing-secrets",
        action="store_true",
        help="Return clean degraded skip (exit 0) when credentials referenced by pimsync.conf are unset",
    )
    p_sync.add_argument("--json", action="store_true", help="Emit JSON output")

    p_snap = sub.add_parser(
        "snapshot",
        help="Deterministically capture PIM state to $LIFEOS_CWD/PIM/state/latest.json (0 LLM)",
    )
    p_snap.add_argument(
        "--out",
        default=None,
        help="Output JSON file path (default: $LIFEOS_CWD/PIM/state/latest.json)",
    )
    p_snap.add_argument(
        "--days",
        type=int,
        default=DEFAULT_CAL_LIST_DAYS,
        help="Upcoming calendar days to include (default: 7)",
    )
    p_snap.add_argument(
        "--mail-limit",
        type=int,
        default=DEFAULT_MAIL_LIMIT,
        help="Recent mail envelope header limit (default: 20)",
    )
    p_snap.add_argument(
        "--sync-error",
        default=None,
        help="Record an upstream sync error/degraded reason in snapshot errors['sync']",
    )
    p_snap.add_argument("--json", action="store_true", help="Emit JSON output")

    p_recap = sub.add_parser(
        "recap",
        help="Render a concise Markdown/text PIM recap from live or cached snapshot (0 LLM)",
    )
    p_recap.add_argument(
        "--style",
        choices=["compact", "detailed"],
        default="compact",
        help="Output style: compact (evening review) or detailed (daily digest)",
    )
    p_recap.add_argument(
        "--calendar-limit",
        type=int,
        default=None,
        help="Max today calendar events to include (default: 5 compact / 10 detailed)",
    )
    p_recap.add_argument(
        "--mail-limit",
        type=int,
        default=None,
        help="Max recent mail envelopes to include (default: 5 compact / 10 detailed)",
    )
    p_recap.add_argument(
        "--no-refresh",
        action="store_true",
        help="Read cached $LIFEOS_CWD/PIM/state/latest.json without running snapshot refresh",
    )
    p_recap.add_argument("--json", action="store_true", help="Emit JSON output")

    p_mail = sub.add_parser("mail", help="Read-only mail queries via himalaya")
    mail_sub = p_mail.add_subparsers(dest="mail_command", required=True)

    p_mlist = mail_sub.add_parser("list", help="List recent mail envelopes")
    p_mlist.add_argument("--account", default=None, help="Override configured himalaya account")
    p_mlist.add_argument("--folder", default=None, help="Mailbox/folder name (default: inbox)")
    p_mlist.add_argument("--limit", type=int, default=DEFAULT_MAIL_LIMIT, help="Max envelopes")
    p_mlist.add_argument("--json", action="store_true", help="Emit JSON output")

    p_msearch = mail_sub.add_parser("search", help="Search mail envelopes")
    p_msearch.add_argument("query", nargs="+", help="Search query")
    p_msearch.add_argument("--account", default=None, help="Override configured himalaya account")
    p_msearch.add_argument("--folder", default=None, help="Mailbox/folder name (default: inbox)")
    p_msearch.add_argument("--limit", type=int, default=DEFAULT_MAIL_LIMIT, help="Max envelopes")
    p_msearch.add_argument("--json", action="store_true", help="Emit JSON output")

    p_mread = mail_sub.add_parser("read", help="Read a message without mutating unread flags")
    p_mread.add_argument("id", help="Message ID")
    p_mread.add_argument("--account", default=None, help="Override configured himalaya account")
    p_mread.add_argument("--folder", default=None, help="Mailbox/folder name (default: inbox)")
    p_mread.add_argument("--json", action="store_true", help="Emit JSON output")

    p_cal = sub.add_parser("cal", help="Read-only calendar queries via khal")
    cal_sub = p_cal.add_subparsers(dest="cal_command", required=True)

    p_ctoday = cal_sub.add_parser("today", help="List today's calendar events")
    p_ctoday.add_argument("--json", action="store_true", help="Emit JSON output")

    p_cweek = cal_sub.add_parser("week", help="List next 7 days of calendar events")
    p_cweek.add_argument("--json", action="store_true", help="Emit JSON output")

    p_clist = cal_sub.add_parser("list", help="List upcoming calendar events")
    p_clist.add_argument(
        "--days", type=int, default=DEFAULT_CAL_LIST_DAYS, help="Number of days ahead (1-365)"
    )
    p_clist.add_argument("--json", action="store_true", help="Emit JSON output")

    p_csearch = cal_sub.add_parser("search", help="Search calendar events")
    p_csearch.add_argument("query", help="Search string")
    p_csearch.add_argument("--json", action="store_true", help="Emit JSON output")

    p_contacts = sub.add_parser("contacts", help="Read-only contact queries via khard")
    contacts_sub = p_contacts.add_subparsers(dest="contacts_command", required=True)

    p_ksearch = contacts_sub.add_parser("search", help="Search local contacts")
    p_ksearch.add_argument("query", help="Search query")
    p_ksearch.add_argument("--json", action="store_true", help="Emit JSON output")

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    runner: SubprocessRunner = subprocess.run,
    which: WhichFn = shutil.which,
    http_get: DoctorHttpGetFn = _default_doctor_http_get,
) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    effective_env = os.environ if env is None else env
    want_json = "--json" in raw_argv

    try:
        _validate_no_forbidden_cli_tokens(raw_argv)
    except PimPolicyError as exc:
        if want_json:
            print(json.dumps({"error": str(exc), "policy_violation": True}, ensure_ascii=False))
        else:
            print(f"local-pim policy error: {exc}", file=sys.stderr)
        return 2

    parser = build_parser()
    try:
        args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    paths = resolve_pim_paths(effective_env)
    use_json = bool(getattr(args, "json", False))

    try:
        if args.command == "status":
            res = cmd_status(paths=paths, which=which)
            print(json.dumps(res, ensure_ascii=False) if use_json else _format_human_status(res))
            return 0

        if args.command == "init-templates":
            res = cmd_init_templates(paths=paths, force=bool(args.force))
            print(
                json.dumps(res, ensure_ascii=False)
                if use_json
                else _format_human_init_templates(res)
            )
            return 0

        if args.command == "doctor":
            res = cmd_doctor(paths=paths, env=effective_env, which=which, http_get=http_get)
            print(json.dumps(res, ensure_ascii=False) if use_json else _format_human_doctor(res))
            return 0 if res["ok"] else 1

        if args.command == "sync":
            res = cmd_sync(
                paths=paths,
                dry_run=bool(args.dry_run),
                skip_missing_secrets=bool(args.skip_missing_secrets),
                env=effective_env,
                runner=runner,
                which=which,
            )
            if use_json:
                print(json.dumps(res, ensure_ascii=False))
            elif res.get("skipped"):
                print(f"PIM sync skipped: {res['reason']}")
            else:
                mode = "dry-run" if res.get("dry_run") else "complete"
                print(res.get("stdout") or f"PIM sync {mode}.")
            return 0

        if args.command == "snapshot":
            out_path = Path(args.out) if args.out else None
            res = cmd_snapshot(
                paths=paths,
                out_path=out_path,
                days=args.days,
                mail_limit=args.mail_limit,
                sync_error=args.sync_error,
                env=effective_env,
                runner=runner,
                which=which,
            )
            if use_json:
                print(json.dumps(res, ensure_ascii=False))
            elif res.get("skipped"):
                print(f"PIM snapshot skipped (unconfigured): {res['snapshot_path']}")
            else:
                cal_n = len(res["calendar"]["upcoming"])
                mail_n = len(res["mail"]["envelopes"])
                contacts_n = res["contacts"]["count"]
                print(
                    f"PIM snapshot written to {res['snapshot_path']} "
                    f"(events={cal_n}, mail={mail_n}, contacts={contacts_n})"
                )
            return 0

        if args.command == "recap":
            res = cmd_recap(
                paths=paths,
                style=args.style,
                calendar_limit=args.calendar_limit,
                mail_limit=args.mail_limit,
                refresh=not bool(args.no_refresh),
                env=effective_env,
                runner=runner,
                which=which,
            )
            if use_json:
                print(json.dumps(res, ensure_ascii=False))
            elif res.get("markdown"):
                print(res["markdown"])
            return 0

        if args.command == "mail":
            if args.mail_command == "list":
                res = cmd_mail_list(
                    paths=paths,
                    account=args.account,
                    folder=args.folder,
                    limit=args.limit,
                    env=effective_env,
                    runner=runner,
                    which=which,
                )
                print(
                    json.dumps(res, ensure_ascii=False)
                    if use_json
                    else _format_human_envelopes(res)
                )
                return 0
            if args.mail_command == "search":
                res = cmd_mail_search(
                    paths=paths,
                    query=args.query,
                    account=args.account,
                    folder=args.folder,
                    limit=args.limit,
                    env=effective_env,
                    runner=runner,
                    which=which,
                )
                print(
                    json.dumps(res, ensure_ascii=False)
                    if use_json
                    else _format_human_envelopes(res)
                )
                return 0
            if args.mail_command == "read":
                res = cmd_mail_read(
                    paths=paths,
                    message_id=args.id,
                    account=args.account,
                    folder=args.folder,
                    env=effective_env,
                    runner=runner,
                    which=which,
                )
                print(
                    json.dumps(res, ensure_ascii=False) if use_json else _format_human_message(res)
                )
                return 0

        if args.command == "cal":
            res = cmd_cal(
                paths=paths,
                action=args.cal_command,
                query=getattr(args, "query", None),
                days=getattr(args, "days", DEFAULT_CAL_LIST_DAYS),
                env=effective_env,
                runner=runner,
                which=which,
            )
            print(json.dumps(res, ensure_ascii=False) if use_json else _format_human_events(res))
            return 0

        if args.command == "contacts" and args.contacts_command == "search":
            res = cmd_contacts_search(
                paths=paths,
                query=args.query,
                env=effective_env,
                runner=runner,
                which=which,
            )
            print(json.dumps(res, ensure_ascii=False) if use_json else _format_human_contacts(res))
            return 0

        raise PimPolicyError(f"Unsupported command '{args.command}'.")
    except PimPolicyError as exc:
        if use_json:
            print(json.dumps({"error": str(exc), "policy_violation": True}, ensure_ascii=False))
        else:
            print(f"local-pim policy error: {exc}", file=sys.stderr)
        return 2
    except PimError as exc:
        if use_json:
            print(
                json.dumps(
                    {
                        "error": str(exc),
                        "configured": _command_configured(paths, str(args.command)),
                    },
                    ensure_ascii=False,
                )
            )
        else:
            print(f"local-pim error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
