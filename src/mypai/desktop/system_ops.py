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
import hashlib
import logging
import os
import secrets
import shlex
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from mypai.defaults import DEFAULT_GATEWAY_URL, SYSTEM_MYPAI_SHARE_DIR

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
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "", f"Command timed out after {timeout}s"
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
        inform_bin = shutil.which("principal-inform") or str(
            Path.home() / ".local" / "bin" / "principal-inform"
        )
        q_unit = shlex.quote(unit)
        q_inform = shlex.quote(inform_bin)
        q_gw = shlex.quote(self.gateway_url)
        q_ap = shlex.quote(approval_id or "manual")
        return (
            "set -euo pipefail\n"
            f"UNIT={q_unit}\n"
            f"INFORM={q_inform}\n"
            f"GW={q_gw}\n"
            f"AP={q_ap}\n"
            "inform() {\n"
            '  local icon="$1" tier="$2" status="$3" desc="$4"\n'
            "  for _ in 1 2 3 4 5; do\n"
            '    if "$INFORM" --gateway-url "$GW" --source "system-ops" '
            '--title "$icon System Restart" --tier "$tier" --body "$desc" '
            '--field "Unit=$UNIT" --field "Status=$status" --field "Approval=$AP" >/dev/null 2>&1; then\n'
            "      return 0\n"
            "    fi\n"
            "    sleep 2\n"
            "  done\n"
            "}\n"
            'trap \'inform "❌" "alert" "failed" "systemctl --user restart $UNIT failed"\' ERR\n'
            'systemctl --user restart "$UNIT"\n'
            "sleep 1\n"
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
        inform_bin = shutil.which("principal-inform") or str(
            Path("/usr/bin/principal-inform")
            if system_mode
            else (Path.home() / ".local" / "bin" / "principal-inform")
        )
        q_src = shlex.quote(str(source_dir))
        q_install_from = shlex.quote(str(install_from))
        q_sctl = shlex.quote(sctl_bin)
        q_inform = shlex.quote(inform_bin)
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
            f"INFORM={q_inform}\n"
            f"GW={q_gw}\n"
            f"AP={q_ap}\n"
            "inform() {\n"
            '  local icon="$1" tier="$2" status="$3" desc="$4"\n'
            "  for _ in 1 2 3 4 5 6 7 8 9 10; do\n"
            '    if "$INFORM" --gateway-url "$GW" --source "system-ops" '
            '--title "$icon System Upgrade" --tier "$tier" --body "$desc" '
            '--field "Target=$TARGET" --field "Status=$status" --field "Approval=$AP" >/dev/null 2>&1; then\n'
            "      return 0\n"
            "    fi\n"
            "    sleep 2\n"
            "  done\n"
            "}\n"
            'trap \'rc=$?; inform "❌" "alert" "failed" "Upgrade of $TARGET failed (rc=$rc at: $BASH_COMMAND)"\' ERR\n'
            f"{steps_block}\n"
            "sleep 2\n"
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
        # Pass gateway token via key-only --setenv so it is copied from env over D-Bus (never in argv)
        if os.environ.get("PRINCIPAL_GATEWAY_TOKEN", "").strip():
            cmd.append("--setenv=PRINCIPAL_GATEWAY_TOKEN")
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
