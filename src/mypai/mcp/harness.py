"""harness-mcp: cross-harness visibility & delegation stdio MCP server (omp <-> agy).

Replaces Paseo with a slim (~20 MiB) native bridge over Arch system Python packages:
- Real-time visibility across ALL running harnesses regardless of launcher:
  * Live omp / lifeos processes + omp daemon (`omp ps --json`, agent mesh leases)
  * Live Antigravity GUI / agy processes + local ConversationService HTTP API
  * LifeOS Pulse (:31337) health
- Cross-harness delegation:
  * `run_omp`: invoke local `omp -p --mode=json` (with `--session-id` support)
  * `run_agy`: invoke ToS-clean `/usr/bin/agy -p --output-format stream-json`
  * `antigravity_conversations`: list or create Antigravity GUI conversations

Switchable privacy boundary:
- `--scope=local` (for local `omp` / `lifeos`): full visibility and delegation.
- `--scope=sanitized` (default, fail-closed, for cloud `agy`):
  * Shows metadata for all harnesses (including live `lifeos` status/PID/uptime),
    never private file contents.
  * By default (`allow_lifeos_delegate=False`), blocks `run_omp` against
    `~/agent-private` (e.g. `~/agent-private/lifeos`), allowing only shared
    workspaces under `~/agent-shared` (or configured allowlist).
  * Flip on via `--allow-lifeos-delegate`, `HARNESS_ALLOW_LIFEOS_DELEGATE=1`, or
    `~/.config/mypai/harness-mcp.yml` (`allow_lifeos_delegate: true`).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx
import yaml
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

Scope = Literal["local", "sanitized"]

DEFAULT_PULSE_BASE_URL = "http://127.0.0.1:31337"
DEFAULT_HARNESS_CONFIG_PATH = "~/.config/mypai/harness-mcp.yml"
TRUTHY_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _load_yaml_config(config_path: Path) -> dict[str, Any]:
    if not config_path.is_file():
        return {}
    try:
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


@dataclass(frozen=True)
class HarnessPolicy:
    """Switchable delegation policy for harness-mcp."""

    scope: Scope
    allow_lifeos_delegate: bool
    allowed_cwds: tuple[Path, ...]
    private_root: Path
    home_dir: Path

    @classmethod
    def load(
        cls,
        *,
        scope: Scope,
        cli_allow_lifeos: bool = False,
        config_path: Path | None = None,
        home_dir: Path | None = None,
        environ: dict[str, str] | os._Environ[str] | None = None,
    ) -> HarnessPolicy:
        env = os.environ if environ is None else environ
        home = (home_dir or Path.home()).resolve()
        private_root = (home / "agent-private").resolve()

        cfg_path = (
            config_path
            or Path(env.get("HARNESS_MCP_CONFIG", DEFAULT_HARNESS_CONFIG_PATH)).expanduser()
        )
        cfg = _load_yaml_config(cfg_path)

        env_allow = env.get("HARNESS_ALLOW_LIFEOS_DELEGATE", "").strip().lower() in TRUTHY_VALUES
        cfg_allow = bool(cfg.get("allow_lifeos_delegate", False))
        allow_lifeos = scope == "local" or cli_allow_lifeos or env_allow or cfg_allow

        raw_allowed = cfg.get("allowed_cwds")
        if isinstance(raw_allowed, list) and raw_allowed:
            allowed_cwds = tuple(Path(str(p)).expanduser().resolve() for p in raw_allowed)
        else:
            allowed_cwds = ((home / "agent-shared").resolve(),)

        return cls(
            scope=scope,
            allow_lifeos_delegate=allow_lifeos,
            allowed_cwds=allowed_cwds,
            private_root=private_root,
            home_dir=home,
        )

    def check_omp_cwd(self, raw_cwd: str) -> Path:
        """Validate target cwd for `run_omp` against scope and switchable LifeOS gate."""
        if not raw_cwd or not raw_cwd.strip():
            raise ToolError("cwd is required for run_omp")
        resolved = Path(raw_cwd).expanduser().resolve()
        if not resolved.is_dir():
            raise ToolError(f"Target cwd does not exist or is not a directory: {resolved}")

        if self.scope == "local":
            return resolved

        in_private = _is_relative_to(resolved, self.private_root)
        if in_private:
            if self.allow_lifeos_delegate:
                return resolved
            raise ToolError(
                f"Access denied in sanitized scope: {resolved} is under {self.private_root}. "
                "Enable allow_lifeos_delegate (--allow-lifeos-delegate, "
                "HARNESS_ALLOW_LIFEOS_DELEGATE=1, or ~/.config/mypai/harness-mcp.yml) to permit."
            )

        if any(_is_relative_to(resolved, root) for root in self.allowed_cwds):
            return resolved

        allowed_str = ", ".join(str(r) for r in self.allowed_cwds)
        raise ToolError(
            f"Access denied in sanitized scope: {resolved} is outside allowed_cwds ({allowed_str})."
        )


def _scan_processes() -> list[dict[str, Any]]:
    """Scan live harness processes (omp, lifeos, antigravity, agy, pulse.ts)."""
    try:
        proc = subprocess.run(
            ["ps", "-eo", "pid=,rss=,etime=,comm=,args="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError:
        return []
    if proc.returncode != 0:
        return []

    found: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) < 5:
            continue
        pid_s, rss_s, etime, comm, args = parts
        if "systemd-run" in args or "harness-mcp" in args:
            continue
        kind: str | None = None
        if "__omp_worker_daemon" in args:
            kind = "omp-daemon"
        elif "/usr/lib/oh-my-pi/omp" in args or comm == "omp":
            if "agent-private/lifeos" in args or "LIFEOS_SYSTEM_PROMPT" in args:
                kind = "lifeos-omp"
            elif "--mode rpc" in args or "--mode=rpc" in args:
                kind = "omp-rpc"
            else:
                kind = "omp-session"
        elif "pulse.ts" in args and comm != "bash":
            kind = "lifeos-pulse"
        elif "/opt/Antigravity/antigravity" in args and "--type=" not in args:
            kind = "antigravity-gui"
        elif "/usr/bin/agy" in args or comm == "agy":
            kind = "agy-cli"

        if not kind:
            continue

        try:
            pid = int(pid_s)
            rss_mib = round(int(rss_s) / 1024.0, 1)
        except ValueError:
            continue

        cwd = _extract_cwd_from_args(args) or _read_proc_cwd(pid)
        found.append(
            {
                "pid": pid,
                "kind": kind,
                "rss_mib": rss_mib,
                "uptime": etime,
                "cwd": cwd,
            }
        )
    return found


def _extract_cwd_from_args(args: str) -> str | None:
    tokens = args.split()
    for i, tok in enumerate(tokens):
        if tok == "--cwd" and i + 1 < len(tokens):
            return tokens[i + 1]
        if tok.startswith("--cwd="):
            return tok.split("=", 1)[1]
    return None


def _read_proc_cwd(pid: int) -> str | None:
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return None


def _query_omp_daemon() -> dict[str, Any]:
    """Query `omp ps --json` for daemon health and global mesh units."""
    omp_bin = shutil.which("omp")
    if not omp_bin:
        return {"available": False, "error": "omp not on PATH"}
    try:
        proc = subprocess.run(
            [omp_bin, "ps", "--json"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return {"available": False, "error": proc.stderr.strip() or f"exit {proc.returncode}"}
        data = json.loads(proc.stdout)
        global_units: list[dict[str, Any]] = []
        for report in data.get("reports", []):
            scope = report.get("scope", {})
            if scope.get("kind") == "global":
                for u in report.get("units", []):
                    global_units.append(
                        {
                            "kind": u.get("kind"),
                            "label": u.get("label"),
                            "state": u.get("state"),
                            "leases": u.get("leases"),
                            "restarts": u.get("restartCount"),
                        }
                    )
        return {
            "available": True,
            "daemon": data.get("daemon"),
            "global_units": global_units,
        }
    except Exception as exc:
        return {"available": False, "error": str(exc)}


def _query_pulse_health(pulse_url: str) -> dict[str, Any]:
    try:
        with httpx.Client(timeout=2.0) as client:
            resp = client.get(f"{pulse_url.rstrip('/')}/healthz")
            if resp.status_code == 200:
                try:
                    payload = resp.json()
                    if isinstance(payload, dict):
                        return {
                            "reachable": True,
                            "status": payload.get("status", "ok"),
                            "uptime_s": payload.get("uptime"),
                        }
                except ValueError:
                    pass
                return {"reachable": True, "status": "ok"}
            return {"reachable": False, "status_code": resp.status_code}
    except Exception as exc:
        return {"reachable": False, "error": str(exc)}


def _call_antigravity_ls(
    method: str,
    body: dict[str, Any],
    environ: dict[str, str] | os._Environ[str] | None = None,
) -> dict[str, Any]:
    env = os.environ if environ is None else environ
    addr = env.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = env.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not token:
        return {
            "available": False,
            "error": "ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN not set in this process environment",
        }
    url = f"http://{addr}/product.v1.ConversationService/{method}"
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": token,
    }
    try:
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(url, headers=headers, json=body)
            resp.raise_for_status()
            return {"available": True, "data": resp.json()}
    except Exception as exc:
        return {"available": False, "error": str(exc)}


def _parse_omp_json_stdout(raw_stdout: str) -> dict[str, Any]:
    """Extract final assistant text, model, stop_reason, and usage from `omp --mode=json`."""
    assistant_text = ""
    model_name = ""
    stop_reason = ""
    error_message = ""
    usage_totals = {"input": 0, "output": 0, "cache_read": 0}

    for line in raw_stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        ev_type = ev.get("type")
        if ev_type == "error":
            error_message = str(ev.get("error") or ev.get("message") or "Unknown error")
        elif ev_type == "message_end":
            msg = ev.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                parts = msg.get("content", [])
                if isinstance(parts, list):
                    texts = [
                        str(p.get("text", ""))
                        for p in parts
                        if isinstance(p, dict) and p.get("type") == "text"
                    ]
                    if texts:
                        assistant_text = "".join(texts)
                elif isinstance(parts, str):
                    assistant_text = parts
                prov = msg.get("provider", "")
                mod = msg.get("model", "")
                if prov and mod and "/" not in mod:
                    model_name = f"{prov}/{mod}"
                elif mod:
                    model_name = str(mod)
                if msg.get("stopReason"):
                    stop_reason = str(msg["stopReason"])
                usage = msg.get("usage")
                if isinstance(usage, dict):
                    usage_totals["input"] += int(usage.get("input", 0) or 0)
                    usage_totals["output"] += int(usage.get("output", 0) or 0)
                    usage_totals["cache_read"] += int(usage.get("cacheRead", 0) or 0)

    return {
        "text": assistant_text,
        "model": model_name,
        "stop_reason": stop_reason,
        "error": error_message,
        "usage": usage_totals,
    }


def create_server(
    *,
    policy: HarnessPolicy,
    pulse_url: str = DEFAULT_PULSE_BASE_URL,
) -> MCPServer:
    server = MCPServer(
        name="harness-mcp",
        instructions=(
            "Cross-harness visibility and delegation bridge connecting omp, LifeOS, "
            "Antigravity (agy), and Pulse without Paseo."
        ),
    )

    @server.tool(
        name="harness_policy",
        description="Inspect active harness-mcp scope, switchable LifeOS delegation flag, and available binaries.",
    )
    def harness_policy() -> dict[str, Any]:
        return {
            "scope": policy.scope,
            "allow_lifeos_delegate": policy.allow_lifeos_delegate,
            "allowed_cwds": [str(p) for p in policy.allowed_cwds],
            "private_root": str(policy.private_root),
            "binaries": {
                "omp": shutil.which("omp"),
                "agy": shutil.which("agy"),
            },
            "antigravity_ls_available": bool(
                os.environ.get("ANTIGRAVITY_LS_ADDRESS")
                and os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
            ),
        }

    @server.tool(
        name="list_active_harnesses",
        description=(
            "List all currently running omp/lifeos sessions, omp daemon mesh state, "
            "Antigravity GUI/agy processes (and conversations if LS env is present), and Pulse health."
        ),
    )
    def list_active_harnesses() -> dict[str, Any]:
        procs = _scan_processes()
        omp_daemon = _query_omp_daemon()
        pulse = _query_pulse_health(pulse_url)
        ag_conv = _call_antigravity_ls(
            "ListConversations",
            {"pageSize": 10, "includeArchived": False},
        )
        return {
            "scope": policy.scope,
            "allow_lifeos_delegate": policy.allow_lifeos_delegate,
            "processes": procs,
            "omp_daemon": omp_daemon,
            "pulse": pulse,
            "antigravity_conversations": ag_conv,
        }

    @server.tool(
        name="run_omp",
        description=(
            "Run a local omp task (`omp -p --mode=json`) in target cwd. "
            "In sanitized scope, ~/agent-private is blocked unless allow_lifeos_delegate is enabled."
        ),
    )
    def run_omp(
        prompt: str,
        cwd: str,
        model: str = "",
        thinking: str = "",
        session_id: str = "",
        timeout_s: int = 300,
    ) -> dict[str, Any]:
        if not prompt.strip():
            raise ToolError("prompt must not be empty")
        target_cwd = policy.check_omp_cwd(cwd)
        omp_bin = shutil.which("omp")
        if not omp_bin:
            raise ToolError("omp executable not found on PATH")

        sid = session_id.strip() or str(uuid.uuid4())
        # Never expose harness-mcp to delegated omp children (prevents recursive delegation).
        child_mcp = (
            "local-media-mcp,lifeos-mcp"
            if (policy.scope == "local" or policy.allow_lifeos_delegate)
            else "local-media-mcp"
        )
        cmd = [
            omp_bin,
            "-p",
            "--no-session",
            "--no-title",
            "--mode=json",
            f"--only-mcp={child_mcp}",
            f"--session-id={sid}",
            "--cwd",
            str(target_cwd),
        ]
        if model.strip():
            cmd.append(f"--model={model.strip()}")
        if thinking.strip():
            cmd.append(f"--thinking={thinking.strip()}")

        try:
            proc = subprocess.run(
                cmd,
                input=prompt,
                capture_output=True,
                text=True,
                timeout=max(10, min(timeout_s, 1800)),
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ToolError(f"omp timed out after {timeout_s}s") from exc

        parsed = _parse_omp_json_stdout(proc.stdout)
        if proc.returncode != 0 and not parsed["text"]:
            raise ToolError(
                parsed["error"] or proc.stderr.strip() or f"omp failed with exit {proc.returncode}"
            )
        return {
            "session_id": sid,
            "cwd": str(target_cwd),
            "returncode": proc.returncode,
            **parsed,
        }

    @server.tool(
        name="run_agy",
        description=(
            "Run a ToS-clean Antigravity CLI task (`/usr/bin/agy -p --output-format stream-json`). "
            "Ideal for delegating from local omp to cloud agy on non-private coding tasks."
        ),
    )
    def run_agy(
        prompt: str,
        cwd: str = "",
        model: str = "",
        timeout_s: int = 300,
    ) -> dict[str, Any]:
        if not prompt.strip():
            raise ToolError("prompt must not be empty")
        agy_bin = shutil.which("agy") or os.environ.get("PI_AGY_PATH", "/usr/bin/agy")
        if not agy_bin or not Path(agy_bin).exists():
            raise ToolError(f"agy executable not found: {agy_bin}")

        run_cwd: Path | None = None
        if cwd.strip():
            run_cwd = Path(cwd).expanduser().resolve()
            if not run_cwd.is_dir():
                raise ToolError(f"cwd does not exist: {run_cwd}")

        cmd = [agy_bin, "-p", prompt, "--output-format", "stream-json"]
        if model.strip():
            cmd += ["--model", model.strip()]

        try:
            proc = subprocess.run(
                cmd,
                cwd=str(run_cwd) if run_cwd else None,
                capture_output=True,
                text=True,
                timeout=max(10, min(timeout_s, 1800)),
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ToolError(f"agy timed out after {timeout_s}s") from exc

        return {
            "returncode": proc.returncode,
            "cwd": str(run_cwd) if run_cwd else os.getcwd(),
            "stdout": proc.stdout[-16000:],
            "stderr": proc.stderr[-4000:],
        }

    @server.tool(
        name="antigravity_conversations",
        description=(
            "List or create local Antigravity GUI conversations via ConversationService HTTP API "
            "(requires ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN in environment)."
        ),
    )
    def antigravity_conversations(
        action: Literal["list", "create"] = "list",
        title: str = "",
        prompt: str = "",
        model: str = "flash",
        page_size: int = 20,
    ) -> dict[str, Any]:
        if action == "list":
            return _call_antigravity_ls(
                "ListConversations",
                {"pageSize": max(1, min(page_size, 100)), "includeArchived": False},
            )
        body: dict[str, Any] = {"model": model or "flash"}
        if title.strip():
            body["title"] = title.strip()
        if prompt.strip():
            body["prompt"] = [{"text": prompt}]
        return _call_antigravity_ls("CreateConversation", body)

    return server


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="harness-mcp cross-harness stdio MCP server")
    parser.add_argument(
        "--scope",
        choices=("local", "sanitized"),
        default="sanitized",
        help="Execution scope: sanitized (default, fail-closed for agy) or local (for omp).",
    )
    parser.add_argument(
        "--allow-lifeos-delegate",
        action="store_true",
        default=False,
        help="Allow sanitized scope to delegate run_omp into ~/agent-private (switchable).",
    )
    parser.add_argument(
        "--pulse-url",
        default=os.environ.get("LIFEOS_PULSE_URL", DEFAULT_PULSE_BASE_URL),
        help="LifeOS Pulse base URL (default: http://127.0.0.1:31337).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    policy = HarnessPolicy.load(
        scope=args.scope,
        cli_allow_lifeos=args.allow_lifeos_delegate,
    )
    server = create_server(policy=policy, pulse_url=args.pulse_url)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
