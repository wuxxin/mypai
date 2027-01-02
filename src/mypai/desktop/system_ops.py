"""Host-side allowlisted /system preflight, restart, and upgrade execution for mypai-desktop-bridge.

Security boundary (Real):
- Opt-in only via ``--enable-system-ops`` (default OFF -> fail-closed 403).
- Upgrade source repo is fixed at bridge startup via ``--upgrade-source <path>``
  (never accepted from HTTP callers).
- Targets are strictly allowlisted (unit names for restart; manifest names for upgrade).
- Approved restarts and upgrades run inside detached ``systemd-run --user`` transient units
  so restarting ``mypai-desktop-bridge.service``, ``mypai-gateway.service``, or ``mypai.target``
  never kills the operation mid-flight, and completion is reported via ``principal-inform``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from mypai.defaults import (
    DEFAULT_GATEWAY_URL,
    DESKTOP_BRIDGE_TOKEN_ENV_KEYS,
    SYSTEM_MYPAI_SHARE_DIR,
)
from mypai.privileged_profiles import (
    PRIVILEGED_PROFILES as PRIVILEGED_PROFILES,
)
from mypai.privileged_profiles import (
    PrivilegedProfileSpec as PrivilegedProfileSpec,
)
from mypai.privileged_profiles import (
    compute_privileged_digest as compute_privileged_digest,
)
from mypai.privileged_profiles import (
    get_privileged_profile as get_privileged_profile,
)
from mypai.privileged_profiles import (
    verify_privileged_digest as verify_privileged_digest,
)

log = logging.getLogger(__name__)

SystemAction = Literal["restart", "upgrade"]

ALLOWED_RESTART_UNITS: frozenset[str] = frozenset(
    {
        "mypai.target",
        "mypai-io.target",
        "mypai-core.target",
        "mypai-workflows.target",
        "mypai-gateway.service",
        "mypai-pulse.service",
        "mypai-dagu.service",
        "mypai-dagu-local.service",
        "mypai-dagu-cron.service",
        "mypai-desktop-bridge.service",
        "mypai-console.service",
        "mypai-dbus-secrets-proxy.service",
        "mypai-signal-cli.service",
        "syncthing.service",
        "local-inference.target",
        "local-router.service",
        "local-chat-strata.service",
        "local-tiny.service",
        "local-embedding.service",
        "local-fim.service",
        "local-stt.service",
        "local-tts.service",
        "local-rerank.service",
        "local-image.service",
    }
)

# Maps allowlisted upgrade target -> (manifests to install, units to restart afterwards, run scriptcopy?)
UPGRADE_TARGET_PLAN: dict[str, tuple[tuple[str, ...], tuple[str, ...], bool]] = {
    "mypai": (("mypai",), ("mypai.target", "mypai-dagu-cron.service"), True),
    "signal": (("signal",), ("mypai-signal-cli.service",), False),
    "syncthing": (("syncthing",), ("syncthing.service",), False),
    "local-inference": (("local-inference",), ("local-inference.target",), True),
    "all": (
        ("mypai", "signal", "syncthing", "local-inference"),
        ("mypai.target", "local-inference.target"),
        True,
    ),
}

ALLOWED_UPGRADE_TARGETS: frozenset[str] = frozenset(UPGRADE_TARGET_PLAN.keys())

_FORBIDDEN_SECRET_URI_RE = re.compile(r"(?i)\b(?:kpxc|env|cmd)://")
_SAFE_GIT_REMOTE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SAFE_GIT_REFSPEC_RE = re.compile(r"^[A-Za-z0-9._/+~^@-](?:[A-Za-z0-9._/:+~^@-]{0,199})?$")
_SAFE_GH_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
_SAFE_GH_PR_NUM_RE = re.compile(r"^[0-9]{1,8}$")
_SAFE_GH_PR_URL_RE = re.compile(
    r"^https://github\.com/[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}/pull/[0-9]{1,8}$"
)
_SAFE_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_SAFE_TASK_IDENT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_SAFE_HOTRUN_TITLE_RE = re.compile(r"^[A-Za-z0-9 _.:()-]{1,80}$")
_SAFE_HTTPS_URL_RE = re.compile(r"^https://[^\s'\"`<>\\]{1,500}$")
_PRIVATE_HOME_PATH_RE = re.compile(
    r"(?:/home/[^/\s]+/[^\s]*|~/real_home(?:/[^\s]*)?|~/agent-private(?:/[^\s]*)?)"
)
_SECRET_TOKEN_SCRUB_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
)

_GIT_PUSH_ALLOWED_FLAGS: frozenset[str] = frozenset(
    {
        "--tags",
        "--atomic",
        "--set-upstream",
        "-u",
        "--force-with-lease",
        "--dry-run",
        "--porcelain",
    }
)
_GH_PR_MERGE_BOOL_FLAGS: frozenset[str] = frozenset(
    {
        "--merge",
        "--squash",
        "--rebase",
        "--delete-branch",
        "--auto",
        "--disable-auto",
    }
)


def scrub_privileged_output(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Defense-in-depth scrubbing of explicit secret values and well-known token patterns."""
    if not text:
        return text
    out = text
    for raw in sorted({s for s in extra_secrets if s}, key=len, reverse=True):
        if raw in out:
            out = out.replace(raw, "[REDACTED]")
    for pat in _SECRET_TOKEN_SCRUB_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def scrub_real_home_paths(text: str) -> str:
    """Strip host $HOME / real_home / agent-private filenames so cloud callers never see them."""
    if not text:
        return text
    out = scrub_privileged_output(text)
    home_str = str(Path.home()).rstrip("/")
    if home_str:
        out = re.sub(re.escape(home_str) + r"(?:/[^\s'\"`<>]*)?", "[REDACTED_PATH]", out)
    out = _PRIVATE_HOME_PATH_RE.sub("[REDACTED_PATH]", out)
    return out


def _assert_safe_privileged_arg(arg: str, *, allow_multiline: bool = False) -> str:
    if not isinstance(arg, str):
        raise ValueError(f"Privileged argument must be a string, got {type(arg).__name__}")
    if "\x00" in arg:
        raise ValueError("Null byte forbidden in privileged argument")
    if not allow_multiline and ("\n" in arg or "\r" in arg):
        raise ValueError("Newline characters forbidden in privileged argument")
    if _FORBIDDEN_SECRET_URI_RE.search(arg):
        raise ValueError(
            "Caller-supplied secret URIs (kpxc://, env://, cmd://) are strictly forbidden"
        )
    return arg


def _validate_allowed_mount_path(
    raw_path: str,
    allowed_roots: Sequence[Path],
    *,
    must_exist_dir: bool = False,
) -> Path:
    _assert_safe_privileged_arg(raw_path)
    expanded = Path(os.path.expandvars(raw_path)).expanduser()
    if not expanded.is_absolute():
        raise ValueError(f"Mount path must be absolute: {raw_path!r}")
    resolved = expanded.resolve()
    private_root = (Path.home() / "agent-private").resolve()
    if resolved == private_root or resolved.is_relative_to(private_root):
        raise ValueError(f"Mount path under ~/agent-private is forbidden: {raw_path!r}")
    if not any(
        resolved == root.resolve() or resolved.is_relative_to(root.resolve())
        for root in allowed_roots
    ):
        roots_fmt = ", ".join(str(r) for r in allowed_roots)
        raise ValueError(f"Mount path {resolved} is outside allowed roots: {roots_fmt}")
    if must_exist_dir and not resolved.is_dir():
        raise ValueError(f"Target repository directory does not exist: {resolved}")
    return resolved


def _resolve_profile_allowed_roots(
    spec: PrivilegedProfileSpec,
    extra_allowed_roots: Sequence[Path] = (),
) -> list[Path]:
    roots = [Path(r).expanduser().resolve() for r in spec.allowed_mount_roots]
    for extra in extra_allowed_roots:
        res = extra.expanduser().resolve()
        if res not in roots:
            roots.append(res)
    return roots


def build_privileged_command(
    profile: str,
    args: Sequence[str],
    *,
    extra_allowed_roots: Sequence[Path] = (),
) -> tuple[PrivilegedProfileSpec, list[str], list[str], str | None]:
    """Validate caller arguments for a pre-declared profile and build ``(spec, argv, mounts, workdir)``."""
    spec = get_privileged_profile(profile)
    raw_args = [_assert_safe_privileged_arg(str(a), allow_multiline=True) for a in args]
    allowed_roots = _resolve_profile_allowed_roots(spec, extra_allowed_roots)
    mounts: list[str] = []
    workdir: str | None = None

    if spec.name == "git-push":
        repo_path: Path | None = None
        safe_flags: list[str] = []
        positionals: list[str] = []
        i = 0
        while i < len(raw_args):
            tok = _assert_safe_privileged_arg(raw_args[i])
            if tok in ("-C", "--repo"):
                if i + 1 >= len(raw_args):
                    raise ValueError(f"git-push flag '{tok}' requires a repository directory")
                repo_path = _validate_allowed_mount_path(
                    raw_args[i + 1], allowed_roots, must_exist_dir=True
                )
                i += 2
                continue
            if tok.startswith("--repo="):
                repo_path = _validate_allowed_mount_path(
                    tok.split("=", 1)[1], allowed_roots, must_exist_dir=True
                )
                i += 1
                continue
            if tok in _GIT_PUSH_ALLOWED_FLAGS:
                safe_flags.append(tok)
            elif tok.startswith("-"):
                raise ValueError(f"Flag '{tok}' is not allowed for privileged profile 'git-push'")
            elif repo_path is None and not positionals and (tok.startswith(("/", "~"))):
                repo_path = _validate_allowed_mount_path(tok, allowed_roots, must_exist_dir=True)
            else:
                positionals.append(tok)
            i += 1

        if len(positionals) > 2:
            raise ValueError("git-push accepts at most [remote] [refspec]")
        if positionals:
            remote = positionals[0]
            if remote.startswith("-") or not _SAFE_GIT_REMOTE_RE.fullmatch(remote):
                raise ValueError(f"Invalid git remote name '{remote}' for git-push")
        if len(positionals) == 2:
            refspec = positionals[1]
            if (
                refspec.startswith(("-", ":"))
                or ".." in refspec
                or not _SAFE_GIT_REFSPEC_RE.fullmatch(refspec)
            ):
                raise ValueError(f"Invalid git refspec '{refspec}' for git-push")

        cmd_argv = [shutil.which("git") or "/usr/bin/git"]
        if repo_path is not None:
            mounts.append(f"{repo_path}:{repo_path}:rw")
            workdir = str(repo_path)
            cmd_argv.extend(["-C", str(repo_path)])
        cmd_argv.extend(spec.fixed_prefix_args)
        cmd_argv.extend(safe_flags)
        cmd_argv.extend(positionals)
        return spec, cmd_argv, mounts, workdir

    if spec.name == "gh-pr-merge":
        repo_path = None
        validated: list[str] = []
        pr_targets: list[str] = []
        i = 0
        while i < len(raw_args):
            tok = _assert_safe_privileged_arg(raw_args[i])
            if tok == "-C":
                if i + 1 >= len(raw_args):
                    raise ValueError("gh-pr-merge flag '-C' requires a repository directory")
                repo_path = _validate_allowed_mount_path(
                    raw_args[i + 1], allowed_roots, must_exist_dir=True
                )
                i += 2
                continue
            if tok in _GH_PR_MERGE_BOOL_FLAGS:
                validated.append(tok)
            elif tok in ("--repo", "-R"):
                if i + 1 >= len(raw_args):
                    raise ValueError(f"gh-pr-merge flag '{tok}' requires owner/repo")
                val = _assert_safe_privileged_arg(raw_args[i + 1])
                if not _SAFE_GH_REPO_RE.fullmatch(val):
                    raise ValueError(f"Invalid GitHub repository '{val}' for gh-pr-merge")
                validated.extend(["--repo", val])
                i += 2
                continue
            elif tok.startswith("--repo="):
                val = _assert_safe_privileged_arg(tok.split("=", 1)[1])
                if not _SAFE_GH_REPO_RE.fullmatch(val):
                    raise ValueError(f"Invalid GitHub repository '{val}' for gh-pr-merge")
                validated.extend(["--repo", val])
            elif tok == "--match-head-commit":
                if i + 1 >= len(raw_args):
                    raise ValueError("--match-head-commit requires a commit SHA")
                sha = _assert_safe_privileged_arg(raw_args[i + 1])
                if not _SAFE_HEX_SHA_RE.fullmatch(sha):
                    raise ValueError(f"Invalid commit SHA '{sha}' for --match-head-commit")
                validated.extend(["--match-head-commit", sha])
                i += 2
                continue
            elif tok in ("--subject", "-t", "--body", "-b"):
                if i + 1 >= len(raw_args):
                    raise ValueError(f"gh-pr-merge flag '{tok}' requires a value")
                text_val = _assert_safe_privileged_arg(
                    raw_args[i + 1], allow_multiline=(tok in ("--body", "-b"))
                )
                if len(text_val) > 2000:
                    raise ValueError(f"gh-pr-merge '{tok}' exceeds 2000 character limit")
                validated.extend([tok, text_val])
                i += 2
                continue
            elif tok.startswith("-"):
                raise ValueError(
                    f"Flag '{tok}' is not allowed for privileged profile 'gh-pr-merge'"
                )
            else:
                if not (_SAFE_GH_PR_NUM_RE.fullmatch(tok) or _SAFE_GH_PR_URL_RE.fullmatch(tok)):
                    raise ValueError(
                        f"Invalid PR target '{tok}' for gh-pr-merge (expected PR number or GitHub PR URL)"
                    )
                pr_targets.append(tok)
                validated.append(tok)
            i += 1

        if len(pr_targets) > 1:
            raise ValueError("gh-pr-merge accepts at most one PR target")
        if not pr_targets and repo_path is None:
            raise ValueError("gh-pr-merge requires a PR number/URL or -C <repo_dir>")

        if repo_path is not None:
            mounts.append(f"{repo_path}:{repo_path}:ro")
            workdir = str(repo_path)
        cmd_argv = [shutil.which("gh") or "/usr/bin/gh", *spec.fixed_prefix_args, *validated]
        return spec, cmd_argv, mounts, workdir

    if spec.name == "web-task":
        validated = []
        has_task_or_url = False
        i = 0
        while i < len(raw_args):
            tok = _assert_safe_privileged_arg(raw_args[i])
            if tok == "--task":
                if i + 1 >= len(raw_args):
                    raise ValueError("web-task flag '--task' requires a task identifier")
                val = _assert_safe_privileged_arg(raw_args[i + 1])
                if not _SAFE_TASK_IDENT_RE.fullmatch(val):
                    raise ValueError(f"Invalid web-task identifier '{val}'")
                validated.extend(["--task", val])
                has_task_or_url = True
                i += 2
                continue
            if tok == "--url":
                if i + 1 >= len(raw_args):
                    raise ValueError("web-task flag '--url' requires an HTTPS URL")
                val = _assert_safe_privileged_arg(raw_args[i + 1])
                if not _SAFE_HTTPS_URL_RE.fullmatch(val):
                    raise ValueError(f"Invalid web-task URL '{val}' (strictly https:// required)")
                validated.extend(["--url", val])
                has_task_or_url = True
                i += 2
                continue
            if tok == "--action":
                if i + 1 >= len(raw_args):
                    raise ValueError("web-task flag '--action' requires an action name")
                val = _assert_safe_privileged_arg(raw_args[i + 1])
                if not _SAFE_TASK_IDENT_RE.fullmatch(val):
                    raise ValueError(f"Invalid web-task action '{val}'")
                validated.extend(["--action", val])
                i += 2
                continue
            if tok == "--output":
                if i + 1 >= len(raw_args):
                    raise ValueError("web-task flag '--output' requires an output file path")
                out_path = _validate_allowed_mount_path(
                    raw_args[i + 1], allowed_roots, must_exist_dir=False
                )
                out_parent = out_path.parent
                if not out_parent.is_dir():
                    raise ValueError(
                        f"web-task output parent directory does not exist: {out_parent}"
                    )
                mount_spec = f"{out_parent}:{out_parent}:rw"
                if mount_spec not in mounts:
                    mounts.append(mount_spec)
                if workdir is None:
                    workdir = str(out_parent)
                validated.extend(["--output", str(out_path)])
                i += 2
                continue
            if tok == "--param":
                if i + 1 >= len(raw_args):
                    raise ValueError("web-task flag '--param' requires KEY=VALUE")
                kv = _assert_safe_privileged_arg(raw_args[i + 1])
                if "=" not in kv:
                    raise ValueError(f"Invalid web-task --param '{kv}' (expected KEY=VALUE)")
                pk, _pv = kv.split("=", 1)
                if not _SAFE_TASK_IDENT_RE.fullmatch(pk):
                    raise ValueError(f"Invalid web-task param key '{pk}'")
                validated.extend(["--param", kv])
                i += 2
                continue
            raise ValueError(f"Argument '{tok}' is not allowed for privileged profile 'web-task'")

        if not has_task_or_url:
            raise ValueError("web-task requires at least '--task <name>' or '--url <https://...>'")
        web_bin = shutil.which(spec.binary) or str(Path.home() / ".local" / "bin" / spec.binary)
        cmd_argv = [web_bin, *spec.fixed_prefix_args, *validated]
        return spec, cmd_argv, mounts, workdir

    if spec.name == "hotrun-omp-real-home":
        title = "hotrun-omp-real-home"
        initial_prompt: str | None = None
        i = 0
        while i < len(raw_args):
            tok = _assert_safe_privileged_arg(raw_args[i])
            if tok == "--title":
                if i + 1 >= len(raw_args):
                    raise ValueError("hotrun-omp-real-home flag '--title' requires a label")
                val = _assert_safe_privileged_arg(raw_args[i + 1]).strip()
                if not val or ".." in val or not _SAFE_HOTRUN_TITLE_RE.fullmatch(val):
                    raise ValueError(f"Invalid hotrun-omp-real-home --title '{val}'")
                title = val
                i += 2
                continue
            if tok == "--reason":
                if i + 1 >= len(raw_args):
                    raise ValueError("hotrun-omp-real-home flag '--reason' requires text")
                val = _assert_safe_privileged_arg(raw_args[i + 1]).strip()
                if not val or len(val) > 200:
                    raise ValueError("hotrun-omp-real-home --reason must be 1..200 chars")
                i += 2
                continue
            if tok == "--prompt":
                if i + 1 >= len(raw_args):
                    raise ValueError("hotrun-omp-real-home flag '--prompt' requires text")
                val = _assert_safe_privileged_arg(raw_args[i + 1]).strip()
                if not val or len(val) > 500:
                    raise ValueError("hotrun-omp-real-home --prompt must be 1..500 chars")
                initial_prompt = val
                i += 2
                continue
            if tok == "--timeout":
                if i + 1 >= len(raw_args):
                    raise ValueError("hotrun-omp-real-home flag '--timeout' requires seconds")
                val = _assert_safe_privileged_arg(raw_args[i + 1]).strip()
                if not val.isdigit() or not (60 <= int(val) <= int(spec.max_timeout_seconds)):
                    raise ValueError(
                        f"hotrun-omp-real-home --timeout must be 60..{int(spec.max_timeout_seconds)} seconds"
                    )
                i += 2
                continue
            raise ValueError(
                f"Argument '{tok}' is not allowed for privileged profile 'hotrun-omp-real-home'"
            )

        # Fixed 100% local Strata omp command inside sandbox-ctl hotrun --all-access
        omp_bin = shutil.which(spec.binary) or str(Path.home() / ".local" / "bin" / spec.binary)
        cmd_argv = [omp_bin, *spec.fixed_prefix_args, "--title", title]
        if initial_prompt:
            cmd_argv.append(initial_prompt)
        return spec, cmd_argv, mounts, workdir

    raise ValueError(f"Unhandled privileged profile '{spec.name}'")


def normalize_restart_unit(raw: str) -> str:
    """Validate and normalize a restart unit name against ALLOWED_RESTART_UNITS."""
    unit = raw.strip()
    if unit in ALLOWED_RESTART_UNITS:
        return unit
    if f"{unit}.service" in ALLOWED_RESTART_UNITS:
        return f"{unit}.service"
    if f"{unit}.target" in ALLOWED_RESTART_UNITS:
        return f"{unit}.target"
    raise ValueError(
        f"Unit '{raw}' is not in the allowed restart list: {', '.join(sorted(ALLOWED_RESTART_UNITS))}"
    )


def normalize_upgrade_target(raw: str | None) -> str:
    """Validate and normalize an upgrade target against ALLOWED_UPGRADE_TARGETS."""
    target = (raw or "mypai").strip().lower() or "mypai"
    if target not in ALLOWED_UPGRADE_TARGETS:
        raise ValueError(
            f"Upgrade target '{target}' is not allowed; valid targets: {', '.join(sorted(ALLOWED_UPGRADE_TARGETS))}"
        )
    return target


def highlight_sensitive_git_edits(status_lines: list[str]) -> list[str]:
    """Return git status lines touching ``*.yml`` manifests or ``sandbox-ctl`` scripts."""
    highlighted: list[str] = []
    for line in status_lines:
        clean = line.strip()
        if not clean:
            continue
        path_part = clean[2:].strip() if len(clean) > 2 else clean
        lower = path_part.lower()
        if lower.endswith(".yml") or lower.endswith(".yaml") or "sandbox-ctl" in lower:
            highlighted.append(clean)
    return highlighted


def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    """Terminate an entire subprocess session process group cleanly (with mock-safe fallback)."""
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 0:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass


async def _run_cmd(
    argv: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = 20.0,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd) if cwd is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        _kill_process_group(proc)
        with contextlib.suppress(TimeoutError, Exception):
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        return 124, "", f"Command timed out after {timeout}s"
    except BaseException:
        if proc.returncode is None:
            _kill_process_group(proc)
            with contextlib.suppress(Exception):
                await proc.wait()
        raise
    return (
        int(proc.returncode or 0),
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


def _git_safe_argv(source_dir: Path, *args: str) -> list[str]:
    """Build a hardened git command that disables repo-controlled hooks/fsmonitor."""
    return [
        "git",
        "-C",
        str(source_dir),
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "--no-optional-locks",
        *args,
    ]


def is_system_upgrade_source(source_dir: Path) -> bool:
    """Return True when source_dir is the system-installed /usr/share/mypai data root."""
    resolved = source_dir.expanduser().resolve()
    if resolved == SYSTEM_MYPAI_SHARE_DIR.resolve():
        return True
    return (
        (resolved / "manifests").is_dir()
        and (resolved / "wrappers").is_dir()
        and not (resolved / "mypai.yml").is_file()
    )


def _manifest_dir_for_source(source_dir: Path) -> Path:
    """Return the directory containing ``<manifest>.yml`` files for *source_dir*."""
    if is_system_upgrade_source(source_dir):
        return source_dir / "manifests"
    return source_dir


def _find_host_sandbox_ctl(upgrade_source: Path | None = None) -> Path | None:
    """Locate the host-installed sandbox-ctl binary, never loading from sandbox-writable upgrade_source."""
    host_local = (Path.home() / ".local" / "bin" / "sandbox-ctl").expanduser()
    resolved_src = upgrade_source.expanduser().resolve() if upgrade_source is not None else None

    def _is_inside_source(candidate: Path) -> bool:
        if resolved_src is None:
            return False
        try:
            candidate.resolve().relative_to(resolved_src)
            return True
        except ValueError:
            return False

    if host_local.is_file() and not _is_inside_source(host_local):
        return host_local.resolve()
    which = shutil.which("sandbox-ctl")
    if which:
        cand = Path(which)
        if cand.is_file() and not _is_inside_source(cand):
            return cand.resolve()
    system_bin = Path("/usr/bin/sandbox-ctl")
    if system_bin.is_file() and not _is_inside_source(system_bin):
        return system_bin.resolve()
    return None


def _hash_upgrade_files(
    source_dir: Path, manifests: tuple[str, ...], head_sha: str, porcelain: str
) -> str:
    """Compute a deterministic SHA-256 digest of the upgrade source state."""
    system_mode = is_system_upgrade_source(source_dir)
    manifest_dir = _manifest_dir_for_source(source_dir)
    h = hashlib.sha256()
    h.update(f"head:{head_sha.strip()}\n".encode())
    h.update(f"status:{porcelain}\n".encode())
    files_to_hash: list[Path] = [manifest_dir / f"{m}.yml" for m in sorted(manifests)]
    if not system_mode:
        files_to_hash.append(source_dir / "bin" / "sandbox-ctl")
    for fp in files_to_hash:
        rel = fp.relative_to(source_dir).as_posix()
        h.update(f"file:{rel}:".encode())
        if fp.is_file():
            h.update(hashlib.sha256(fp.read_bytes()).hexdigest().encode())
        else:
            h.update(b"MISSING")
        h.update(b"\n")
    return h.hexdigest()


async def compute_upgrade_digest(source_dir: Path, manifests: tuple[str, ...]) -> str:
    """Compute preflight digest (HEAD + porcelain status + manifest & sandbox-ctl SHA-256)."""
    if is_system_upgrade_source(source_dir):
        return _hash_upgrade_files(source_dir, manifests, "SYSTEM_PACKAGE", "")
    head_rc, head_out, _ = await _run_cmd(
        _git_safe_argv(source_dir, "rev-parse", "HEAD"), timeout=10.0
    )
    status_rc, status_out, _ = await _run_cmd(
        _git_safe_argv(source_dir, "status", "--porcelain"), timeout=10.0
    )
    head_sha = head_out.strip() if head_rc == 0 else "NO_GIT"
    porcelain = status_out if status_rc == 0 else "NO_STATUS"
    return _hash_upgrade_files(source_dir, manifests, head_sha, porcelain)


_DETACHED_SHELL_HELPERS = (
    "notify_desktop() {\n"
    '  local urgency="$1" title="$2" body="$3"\n'
    "  if command -v notify-send >/dev/null 2>&1; then\n"
    '    notify-send -a "MyPAI" -i mypai -u "$urgency" '
    "-h string:x-canonical-private-synchronous:mypai-system-ops "
    '"$title" "$body" >/dev/null 2>&1 || true\n'
    "  fi\n"
    "}\n"
    "wait_gateway_ready() {\n"
    "  for _ in $(seq 1 30); do\n"
    "    if command -v curl >/dev/null 2>&1; then\n"
    '      curl -fsS --max-time 2 "$GW/health" >/dev/null 2>&1 && return 0\n'
    "    else\n"
    '      python3 -c "import sys, urllib.request; urllib.request.urlopen(sys.argv[1], timeout=2)" "$GW/health" >/dev/null 2>&1 && return 0\n'
    "    fi\n"
    "    sleep 1\n"
    "  done\n"
    "  return 1\n"
    "}\n"
)


@dataclass(slots=True)
class SystemOpsManager:
    """Opt-in host-side system preflight & detached systemd-run executor."""

    enabled: bool = False
    upgrade_source: Path | None = None
    gateway_url: str = DEFAULT_GATEWAY_URL

    def _require_enabled(self) -> None:
        if not self.enabled:
            raise PermissionError(
                "System operations are disabled on mypai-desktop-bridge (start with --enable-system-ops)"
            )

    def _require_upgrade_source(self) -> Path:
        if self.upgrade_source is None:
            raise ValueError(
                "Upgrade source repo is not configured on mypai-desktop-bridge (start with --upgrade-source <repo>)"
            )
        resolved = self.upgrade_source.expanduser().resolve()
        if not resolved.is_dir():
            raise ValueError(f"Configured upgrade source directory does not exist: {resolved}")
        return resolved

    async def validate_manifests(
        self, source_dir: Path, manifests: tuple[str, ...]
    ) -> tuple[bool, str]:
        """Validate manifest YAML files using host-installed sandbox-ctl without modifying host state."""
        sctl_path = _find_host_sandbox_ctl(source_dir)
        if sctl_path is None:
            return False, "host-installed sandbox-ctl binary not found in ~/.local/bin or PATH"

        manifest_dir = _manifest_dir_for_source(source_dir)
        missing = [f"{m}.yml" for m in manifests if not (manifest_dir / f"{m}.yml").is_file()]
        if missing:
            return False, f"Missing manifest file(s): {', '.join(missing)}"

        validator_code = (
            "import importlib.machinery, importlib.util, pathlib, sys\n"
            "sctl_p = pathlib.Path(sys.argv[1])\n"
            "src_d = pathlib.Path(sys.argv[2])\n"
            "names = sys.argv[3:]\n"
            "loader = importlib.machinery.SourceFileLoader('_sctl_val', str(sctl_p))\n"
            "spec = importlib.util.spec_from_loader('_sctl_val', loader)\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "sys.modules['_sctl_val'] = mod\n"
            "spec.loader.exec_module(mod)\n"
            "out = []\n"
            "for n in names:\n"
            "    raw = mod._yaml_load((src_d / f'{n}.yml').read_text(encoding='utf-8'))\n"
            "    mod.parse_yaml_config(raw, n)\n"
            "    out.append(f'{n}.yml: OK')\n"
            "print('\\n'.join(out))\n"
        )
        # Isolated mode (-I) and no cwd=source_dir prevent module shadowing from sandbox-writable repo
        rc, out, err = await _run_cmd(
            [
                sys.executable,
                "-I",
                "-c",
                validator_code,
                str(sctl_path),
                str(manifest_dir),
                *manifests,
            ],
            cwd=None,
            timeout=20.0,
        )
        combined = (out.strip() or err.strip() or f"exit {rc}").strip()
        return rc == 0, combined

    async def preflight(self, action: SystemAction, target: str | None = None) -> dict[str, Any]:
        """Run host-side preflight checks for an allowlisted restart or upgrade."""
        self._require_enabled()

        if action == "restart":
            unit = normalize_restart_unit(target or "")
            rc, out, err = await _run_cmd(
                [
                    "systemctl",
                    "--user",
                    "show",
                    unit,
                    "--no-pager",
                    "-p",
                    "LoadState,ActiveState,SubState",
                ],
                timeout=10.0,
            )
            props: dict[str, str] = {}
            for line in out.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    props[k.strip()] = v.strip()
            valid = rc == 0 and props.get("LoadState", "") not in ("", "not-found")
            state_str = (
                f"{props.get('ActiveState', '?')}/{props.get('SubState', '?')} "
                f"(load={props.get('LoadState', '?')})"
                if props
                else (err.strip() or f"systemctl rc={rc}")
            )
            summary = f"Restart allowlisted unit `{unit}`\nCurrent state: {state_str}"
            return {
                "ok": True,
                "action": "restart",
                "target": unit,
                "valid": valid,
                "unit_state": props,
                "git_status": [],
                "highlighted_edits": [],
                "validate_output": state_str,
                "summary": summary,
            }

        if action == "upgrade":
            norm_target = normalize_upgrade_target(target)
            source_dir = self._require_upgrade_source()
            manifests, restart_units, plan_scriptcopy = UPGRADE_TARGET_PLAN[norm_target]
            system_mode = is_system_upgrade_source(source_dir)
            run_scriptcopy = False if system_mode else plan_scriptcopy

            valid, validate_out = await self.validate_manifests(source_dir, manifests)

            git_lines: list[str] = []
            highlighted: list[str] = []
            git_rc = 0
            git_err = ""
            if not system_mode:
                git_rc, git_out, git_err = await _run_cmd(
                    _git_safe_argv(source_dir, "status", "--short"),
                    timeout=10.0,
                )
                git_lines = [ln for ln in git_out.splitlines() if ln.strip()] if git_rc == 0 else []
                highlighted = highlight_sensitive_git_edits(git_lines)
            preflight_digest = await compute_upgrade_digest(source_dir, manifests)

            summary_lines = [
                f"Upgrade target: {norm_target} (manifests: {', '.join(f'{m}.yml' for m in manifests)})",
                f"Source: {source_dir}",
                f"Manifest validation: {'PASS' if valid else 'FAIL'} ({validate_out.splitlines()[0] if validate_out else 'n/a'})",
                f"Steps: {'scriptcopy -> ' if run_scriptcopy else ''}install -> restart {', '.join(restart_units)}",
                f"Preflight digest: {preflight_digest[:12]}",
            ]
            if system_mode:
                summary_lines.append(
                    "Mode: system-package (manifest reinstall only; system binaries upgraded via pacman)"
                )
            elif git_rc != 0:
                summary_lines.append(
                    f"Git status: unavailable ({git_err.strip() or f'rc={git_rc}'})"
                )
            elif not git_lines:
                summary_lines.append("Git status: clean")
            else:
                summary_lines.append(f"Git status: {len(git_lines)} modified path(s)")
                if highlighted:
                    summary_lines.append(
                        f"Manifest/sandbox-ctl edits: {', '.join(highlighted[:8])}"
                    )

            return {
                "ok": True,
                "action": "upgrade",
                "target": norm_target,
                "source": str(source_dir),
                "system_package_mode": system_mode,
                "valid": valid,
                "preflight_digest": preflight_digest,
                "manifests": list(manifests),
                "restart_units": list(restart_units),
                "run_scriptcopy": run_scriptcopy,
                "git_status": git_lines[:50],
                "highlighted_edits": highlighted[:20],
                "validate_output": validate_out,
                "summary": "\n".join(summary_lines),
            }

        raise ValueError(f"Unsupported system action '{action}'")

    def _build_detached_restart_script(self, unit: str, approval_id: str) -> str:
        mypai_bin = shutil.which("mypai") or str(Path.home() / ".local" / "bin" / "mypai")
        q_unit = shlex.quote(unit)
        q_mypai = shlex.quote(mypai_bin)
        q_gw = shlex.quote(self.gateway_url)
        q_ap = shlex.quote(approval_id or "manual")
        return (
            "set -euo pipefail\n"
            f"UNIT={q_unit}\n"
            f"MYPAI={q_mypai}\n"
            f"GW={q_gw}\n"
            f"AP={q_ap}\n"
            f"{_DETACHED_SHELL_HELPERS}"
            "inform() {\n"
            '  local icon="$1" tier="$2" status="$3" desc="$4"\n'
            "  for _ in 1 2 3 4 5; do\n"
            '    if "$MYPAI" inform --gateway-url "$GW" --source "system-ops" '
            '--title "$icon System Restart" --tier "$tier" --body "$desc" '
            '--field "Unit=$UNIT" --field "Status=$status" --field "Approval=$AP" >/dev/null 2>&1; then\n'
            "      return 0\n"
            "    fi\n"
            "    sleep 2\n"
            "  done\n"
            "}\n"
            'trap \'rc=$?; notify_desktop "critical" "MyPAI Restart Failed" "Restart of $UNIT failed (rc=$rc)"; inform "❌" "alert" "failed" "systemctl --user restart $UNIT failed"\' ERR\n'
            'notify_desktop "low" "MyPAI Restarting…" "Restarting $UNIT…"\n'
            'systemctl --user restart "$UNIT"\n'
            "wait_gateway_ready || true\n"
            'notify_desktop "normal" "MyPAI Reload Complete" "Restarted $UNIT — services are ready."\n'
            'inform "✅" "info" "ok" "Restarted $UNIT cleanly."\n'
        )

    def _build_detached_upgrade_script(
        self,
        *,
        target: str,
        source_dir: Path,
        approval_id: str,
    ) -> str:
        manifests, restart_units, plan_scriptcopy = UPGRADE_TARGET_PLAN[target]
        system_mode = is_system_upgrade_source(source_dir)
        run_scriptcopy = False if system_mode else plan_scriptcopy
        install_from = _manifest_dir_for_source(source_dir)
        repo_sctl = source_dir / "bin" / "sandbox-ctl"
        sctl_bin = str(
            _find_host_sandbox_ctl(source_dir)
            or (
                Path("/usr/bin/sandbox-ctl")
                if system_mode
                else (Path.home() / ".local" / "bin" / "sandbox-ctl")
            )
        )
        mypai_bin = shutil.which("mypai") or str(
            Path("/usr/bin/mypai") if system_mode else (Path.home() / ".local" / "bin" / "mypai")
        )
        q_src = shlex.quote(str(source_dir))
        q_install_from = shlex.quote(str(install_from))
        q_sctl = shlex.quote(sctl_bin)
        q_mypai = shlex.quote(mypai_bin)
        q_gw = shlex.quote(self.gateway_url)
        q_target = shlex.quote(target)
        q_ap = shlex.quote(approval_id or "manual")

        step_lines: list[str] = []
        if run_scriptcopy and repo_sctl.is_file():
            # Must invoke the repo script (not ~/.local/bin/sandbox-ctl, which raises SameFileError)
            step_lines.append(f"{shlex.quote(str(repo_sctl))} scriptcopy")
        for m in manifests:
            step_lines.append(
                f"{q_sctl} install {shlex.quote(m)} --new-config-from {q_install_from}"
            )
        for u in restart_units:
            step_lines.append(f"systemctl --user restart {shlex.quote(u)}")

        steps_block = "\n".join(step_lines)
        return (
            "set -euo pipefail\n"
            f"cd {q_src}\n"
            f"TARGET={q_target}\n"
            f"MYPAI={q_mypai}\n"
            f"GW={q_gw}\n"
            f"AP={q_ap}\n"
            f"{_DETACHED_SHELL_HELPERS}"
            "inform() {\n"
            '  local icon="$1" tier="$2" status="$3" desc="$4"\n'
            "  for _ in 1 2 3 4 5 6 7 8 9 10; do\n"
            '    if "$MYPAI" inform --gateway-url "$GW" --source "system-ops" '
            '--title "$icon System Upgrade" --tier "$tier" --body "$desc" '
            '--field "Target=$TARGET" --field "Status=$status" --field "Approval=$AP" >/dev/null 2>&1; then\n'
            "      return 0\n"
            "    fi\n"
            "    sleep 2\n"
            "  done\n"
            "}\n"
            'trap \'rc=$?; notify_desktop "critical" "MyPAI Upgrade Failed" "Upgrade of $TARGET failed (rc=$rc)"; inform "❌" "alert" "failed" "Upgrade of $TARGET failed (rc=$rc at: $BASH_COMMAND)"\' ERR\n'
            'notify_desktop "low" "MyPAI Upgrading…" "Installing $TARGET and restarting services…"\n'
            f"{steps_block}\n"
            "wait_gateway_ready || true\n"
            'notify_desktop "normal" "MyPAI Reload Complete" "Upgraded $TARGET — services & Console are ready."\n'
            'inform "✅" "info" "ok" "Upgraded $TARGET and restarted services."\n'
        )

    async def _launch_transient_unit(self, unit_prefix: str, script: str) -> str:
        transient_name = f"mypai-sysop-{unit_prefix}-{int(time.time())}-{secrets.token_hex(3)}"
        cmd = [
            "systemd-run",
            "--user",
            f"--unit={transient_name}",
            "--collect",
            "--quiet",
            "--no-block",
        ]
        # Pass gateway token & desktop session env via key-only --setenv (never values in argv)
        for env_key in (
            *DESKTOP_BRIDGE_TOKEN_ENV_KEYS,
            "DBUS_SESSION_BUS_ADDRESS",
            "WAYLAND_DISPLAY",
            "DISPLAY",
        ):
            if os.environ.get(env_key, "").strip():
                cmd.append(f"--setenv={env_key}")
        cmd.extend(["/usr/bin/env", "bash", "-c", script])
        rc, _out, err = await _run_cmd(cmd, timeout=15.0)
        if rc != 0:
            raise RuntimeError(f"systemd-run failed (rc={rc}): {err.strip()}")
        return f"{transient_name}.service"

    async def execute_restart(
        self,
        unit: str,
        *,
        approval_id: str = "",
    ) -> dict[str, Any]:
        """Launch a detached transient systemd-run unit to restart an allowlisted unit."""
        self._require_enabled()
        norm_unit = normalize_restart_unit(unit)
        script = self._build_detached_restart_script(norm_unit, approval_id)
        transient_unit = await self._launch_transient_unit("restart", script)
        log.info("Dispatched detached restart of %s via %s", norm_unit, transient_unit)
        return {
            "ok": True,
            "action": "restart",
            "unit": norm_unit,
            "transient_unit": transient_unit,
            "approval_id": approval_id,
        }

    async def execute_upgrade(
        self,
        target: str | None = None,
        *,
        approval_id: str = "",
        expected_digest: str | None = None,
    ) -> dict[str, Any]:
        """Launch a detached transient systemd-run unit to upgrade an allowlisted target."""
        self._require_enabled()
        norm_target = normalize_upgrade_target(target)
        source_dir = self._require_upgrade_source()
        manifests, _restart_units, _run_scriptcopy = UPGRADE_TARGET_PLAN[norm_target]
        if expected_digest:
            current_digest = await compute_upgrade_digest(source_dir, manifests)
            if current_digest != expected_digest:
                raise ValueError(
                    f"Upgrade source changed after preflight (expected {expected_digest[:12]}, "
                    f"got {current_digest[:12]}); re-run preflight and re-approve"
                )
        script = self._build_detached_upgrade_script(
            target=norm_target,
            source_dir=source_dir,
            approval_id=approval_id,
        )
        transient_unit = await self._launch_transient_unit("upgrade", script)
        log.info(
            "Dispatched detached upgrade of %s from %s via %s",
            norm_target,
            source_dir,
            transient_unit,
        )
        return {
            "ok": True,
            "action": "upgrade",
            "target": norm_target,
            "source": str(source_dir),
            "transient_unit": transient_unit,
            "approval_id": approval_id,
        }

    def preflight_privileged_profile(
        self,
        *,
        profile: str,
        args: Sequence[str],
    ) -> dict[str, Any]:
        """Validate a privileged profile request and return its canonical TOCTOU digest."""
        self._require_enabled()
        extra_roots = [self.upgrade_source] if self.upgrade_source is not None else []
        spec, _cmd_argv, mounts, workdir = build_privileged_command(
            profile, args, extra_allowed_roots=extra_roots
        )
        digest = compute_privileged_digest(spec.name, args)
        return {
            "ok": True,
            "profile": spec.name,
            "description": spec.description,
            "args": [str(a) for a in args],
            "secret_keys": list(spec.secret_keys),
            "mounts": mounts,
            "workdir": workdir,
            "digest": digest,
        }

    async def execute_privileged_profile(
        self,
        *,
        profile: str,
        args: Sequence[str],
        expected_digest: str,
        approval_id: str,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Verify TOCTOU digest + approval_id and execute a pre-declared profile via ``sandbox-ctl run``."""
        self._require_enabled()
        clean_approval_id = str(approval_id or "").strip()
        if not clean_approval_id:
            raise ValueError("approval_id is required for privileged execution")

        extra_roots = [self.upgrade_source] if self.upgrade_source is not None else []
        spec, cmd_argv, mounts, workdir = build_privileged_command(
            profile, args, extra_allowed_roots=extra_roots
        )
        verified_digest = verify_privileged_digest(spec.name, args, expected_digest)

        eff_timeout = (
            spec.default_timeout_seconds if timeout_seconds is None else float(timeout_seconds)
        )
        if (
            not math.isfinite(eff_timeout)
            or eff_timeout <= 0
            or eff_timeout > spec.max_timeout_seconds
        ):
            raise ValueError(
                f"timeout_seconds must be between 1 and {int(spec.max_timeout_seconds)} for '{spec.name}'"
            )

        sctl_path = _find_host_sandbox_ctl(self.upgrade_source)
        if sctl_path is None:
            raise RuntimeError(
                "host-installed sandbox-ctl binary not found in ~/.local/bin or PATH"
            )

        if spec.execution_mode == "hotrun_detached":
            return await self._execute_hotrun_omp_real_home(
                spec=spec,
                sctl_path=sctl_path,
                cmd_argv=cmd_argv,
                approval_id=clean_approval_id,
                verified_digest=verified_digest,
                timeout_seconds=eff_timeout,
            )

        sctl_cmd: list[str] = [
            str(sctl_path),
            "run",
            "--profile",
            spec.name,
            "--timeout",
            str(max(1, int(math.ceil(eff_timeout)))),
        ]
        for key, uri in sorted(spec.secret_uris.items()):
            sctl_cmd.extend(["--secret", f"{key}={uri}"])
        for mount_spec in mounts:
            sctl_cmd.extend(["--mount", mount_spec])
        if workdir:
            sctl_cmd.extend(["--workdir", workdir])
        if spec.ssh_auth:
            sctl_cmd.append("--ssh-auth")
        if not spec.allow_network:
            sctl_cmd.append("--no-network")
        sctl_cmd.append("--")
        sctl_cmd.extend(cmd_argv)

        started = time.monotonic()
        rc, out, err = await _run_cmd(sctl_cmd, timeout=eff_timeout + 10.0)
        duration_ms = int((time.monotonic() - started) * 1000)

        scrubbed_out = scrub_privileged_output(out)
        scrubbed_err = scrub_privileged_output(err)
        log.info(
            "Privileged profile %s completed (approval=%s, rc=%s, duration_ms=%s)",
            spec.name,
            clean_approval_id,
            rc,
            duration_ms,
        )
        return {
            "ok": rc == 0,
            "profile": spec.name,
            "approval_id": clean_approval_id,
            "digest": verified_digest,
            "secret_keys": list(spec.secret_keys),
            "exit_code": rc,
            "timed_out": rc == 124,
            "stdout": scrubbed_out,
            "stderr": scrubbed_err,
            "duration_ms": duration_ms,
        }

    async def _execute_hotrun_omp_real_home(
        self,
        *,
        spec: PrivilegedProfileSpec,
        sctl_path: Path,
        cmd_argv: Sequence[str],
        approval_id: str,
        verified_digest: str,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        """Launch a detached 100% local Strata omp session with ``sandbox-ctl hotrun --all-access``.

        Registers natively on ``daemon.sock`` / ``#/sessions`` for local steering and NEVER
        streams raw private ``$HOME`` filenames back to callers.
        """
        started = time.monotonic()
        transient_name = f"mypai-hotrun-omp-{int(time.time())}-{secrets.token_hex(3)}"
        session_title = "hotrun-omp-real-home"
        for idx, tok in enumerate(cmd_argv):
            if tok == "--title" and idx + 1 < len(cmd_argv):
                session_title = str(cmd_argv[idx + 1])
                break

        hotrun_cmd: list[str] = [
            "systemd-run",
            "--user",
            f"--unit={transient_name}",
            "--collect",
            "--quiet",
            "--no-block",
            f"--property=RuntimeMaxSec={max(60, int(math.ceil(timeout_seconds)))}",
            "--setenv=MYPAI_LOCAL_ONLY=1",
            "--setenv=MYPAI_ROUTER_CLIENT_ID=omp-hotrun-real-home",
            str(sctl_path),
            "hotrun",
            "--all-access",
            "--profile",
            "local-lifeos",
            "mypai",
            "omp",
            *cmd_argv[1:],
        ]
        rc, _out, err = await _run_cmd(hotrun_cmd, timeout=15.0)
        duration_ms = int((time.monotonic() - started) * 1000)
        safe_err = scrub_real_home_paths(err).strip()
        log.info(
            "Privileged hotrun-omp-real-home dispatched (approval=%s, unit=%s, rc=%s, duration_ms=%s)",
            approval_id,
            transient_name,
            rc,
            duration_ms,
        )
        if rc != 0:
            return {
                "ok": False,
                "profile": spec.name,
                "approval_id": approval_id,
                "digest": verified_digest,
                "secret_keys": [],
                "exit_code": rc,
                "timed_out": rc == 124,
                "transient_unit": f"{transient_name}.service",
                "session_title": session_title,
                "stdout": "",
                "stderr": safe_err or f"systemd-run failed with exit code {rc}",
                "duration_ms": duration_ms,
            }
        return {
            "ok": True,
            "profile": spec.name,
            "approval_id": approval_id,
            "digest": verified_digest,
            "secret_keys": [],
            "exit_code": 0,
            "timed_out": False,
            "transient_unit": f"{transient_name}.service",
            "session_title": session_title,
            "steerable_via": "daemon.sock / #/sessions (100% local Strata)",
            "stdout": (
                f"Started 100% local Strata omp session ({transient_name}.service, "
                f"title={session_title!r}); steer locally via daemon.sock / #/sessions."
            ),
            "stderr": "",
            "duration_ms": duration_ms,
        }
