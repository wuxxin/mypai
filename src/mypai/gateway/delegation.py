"""Stateless peer-controller delegation & strict JSON verdict parsing."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from mypai.gateway.config import GatewayConfig, StatelessControllerConfig

if TYPE_CHECKING:
    from mypai.gateway.sessions import NamedSessionManager

log = logging.getLogger(__name__)

VerdictDecision = Literal[
    "approve",
    "deny_adjust",
    "deny_violation",
    "escalate_principal",
    "escalate_high_risk",
]
VALID_VERDICT_DECISIONS: frozenset[str] = frozenset(
    {"approve", "deny_adjust", "deny_violation", "escalate_principal", "escalate_high_risk"}
)


@dataclass(slots=True)
class ControllerVerdict:
    """Strict parsed JSON verdict from a delegated controller session (e.g. peer-controller)."""

    decision: VerdictDecision
    reason: str
    cited_rule: str | None = None
    answer: str | None = None
    raw: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_public_dict(self) -> dict[str, Any]:
        """Serialized verdict safe for HTTP responses (omits raw LLM output)."""
        d = asdict(self)
        d.pop("raw", None)
        return d


def parse_controller_verdict(raw: str, *, is_ask: bool = False) -> ControllerVerdict:
    """Parse strict JSON verdict from controller; fails safe to escalate_principal on any violation."""
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if len(lines) >= 2:
            cleaned = "\n".join(
                lines[1:-1] if lines[-1].strip().startswith("```") else lines[1:]
            ).strip()

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        return ControllerVerdict(
            decision="escalate_principal",
            reason="Controller returned non-JSON output (fail-safe escalation).",
            raw=raw[:400],
        )

    if not isinstance(parsed, dict):
        return ControllerVerdict(
            decision="escalate_principal",
            reason="Controller returned non-object JSON (fail-safe escalation).",
            raw=raw[:400],
        )

    decision = str(parsed.get("decision") or "").strip().lower()
    reason = str(parsed.get("reason") or "").strip()
    cited_raw = parsed.get("cited_rule")
    cited_rule = (
        str(cited_raw).strip() if cited_raw is not None and str(cited_raw).strip() else None
    )
    ans_raw = parsed.get("answer")
    answer = str(ans_raw).strip() if ans_raw is not None and str(ans_raw).strip() else None

    if decision not in VALID_VERDICT_DECISIONS or not reason:
        return ControllerVerdict(
            decision="escalate_principal",
            reason="Controller verdict missing valid decision or reason (fail-safe escalation).",
            raw=raw[:400],
        )

    # Stricter rule/TELOS-cited bar for `ask` requests
    if is_ask and decision == "approve":
        if not cited_rule or not answer:
            return ControllerVerdict(
                decision="escalate_principal",
                reason=(
                    "Controller approved ask without an explicit cited_rule and concrete answer "
                    "(fail-safe escalation)."
                ),
                cited_rule=cited_rule,
                answer=answer,
                raw=raw[:400],
            )

    return ControllerVerdict(
        decision=cast(VerdictDecision, decision),
        reason=reason,
        cited_rule=cited_rule,
        answer=answer,
        raw=raw[:400],
    )


def get_stateless_controller(
    config: GatewayConfig,
    approver_name: str,
) -> StatelessControllerConfig | None:
    ctrl = config.routing.controller
    if ctrl is not None and ctrl.enabled and ctrl.name == approver_name:
        return ctrl
    return None


def resolve_session_approver(
    *,
    config: GatewayConfig,
    sessions: NamedSessionManager | None,
    source: str,
    metadata: dict[str, Any] | None = None,
) -> str | None:
    """Resolve the configured approver strictly from server-side session config (never caller metadata)."""
    meta = metadata or {}
    origin_name = str(meta.get("session") or source or "").strip()
    approver_name: str | None = None

    if origin_name and sessions is not None:
        origin_sess = sessions.get(origin_name)
        if origin_sess is not None:
            approver_name = origin_sess.session_config.approver

    if not approver_name or approver_name == origin_name:
        return None

    if get_stateless_controller(config, approver_name) is not None:
        return approver_name

    if sessions is None:
        return None
    target_sess = sessions.get(approver_name)
    if target_sess is None or not target_sess.session_config.enabled:
        return None
    # Hard safety invariant: controller session itself MUST have approver: null
    if target_sess.session_config.approver is not None:
        log.warning(
            "Ignoring invalid approver chain %s -> %s",
            approver_name,
            target_sess.session_config.approver,
        )
        return None
    return approver_name


async def run_stateless_controller(
    ctrl: StatelessControllerConfig,
    *,
    prompt: str,
    sla: float,
    controller_runner: Any = None,
) -> str:
    """Invoke stateless one-shot omp-call controller under strict SLA timeout (0 MiB retained RAM)."""
    cmd: list[str] = list(ctrl.command)
    if ctrl.preamble_file is not None:
        if not ctrl.preamble_file.is_file():
            raise FileNotFoundError(
                f"Stateless controller {ctrl.name}: preamble_file not found: {ctrl.preamble_file}"
            )
        cmd.extend(["--append-prompt-file", str(ctrl.preamble_file)])
    if ctrl.cwd:
        cmd.extend(["--cwd", str(ctrl.cwd)])
    if ctrl.output_schema is not None:
        if isinstance(ctrl.output_schema, dict):
            cmd.extend(["--output-schema", json.dumps(ctrl.output_schema, separators=(",", ":"))])
        elif isinstance(ctrl.output_schema, str) and ctrl.output_schema.strip():
            raw_schema = ctrl.output_schema.strip()
            if raw_schema.startswith("{"):
                cmd.extend(["--output-schema", raw_schema])
            else:
                cmd.extend(["--output-schema", str(Path(raw_schema).expanduser())])
    cmd.extend(ctrl.extra_args)
    cmd.extend(["-p", prompt])

    if controller_runner is not None:
        return str(await asyncio.wait_for(controller_runner(cmd, sla), timeout=sla + 1.0))

    child_env = dict(os.environ)
    child_env["MYPAI_ROUTER_CLIENT_ID"] = "mypai"
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(ctrl.cwd) if ctrl.cwd.is_dir() else None,
        env=child_env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=sla)
    except TimeoutError:
        proc.kill()
        try:
            await proc.wait()
        except Exception:
            pass
        raise
    if proc.returncode != 0:
        err_tail = stderr.decode("utf-8", errors="replace").strip()[-300:]
        raise RuntimeError(f"controller exited with code {proc.returncode}: {err_tail}")
    return stdout.decode("utf-8", errors="replace")


async def delegate_to_controller(
    *,
    config: GatewayConfig,
    sessions: NamedSessionManager | None,
    controller_runner: Any,
    approver_name: str,
    kind: Literal["approval", "ask"],
    source: str,
    title: str,
    summary: str,
    options: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
) -> ControllerVerdict:
    """Run delegated policy review against stateless routing.controller or a named session under strict SLA."""
    stateless_ctrl = get_stateless_controller(config, approver_name)
    sla = float(
        stateless_ctrl.timeout_seconds
        if (stateless_ctrl is not None and stateless_ctrl.timeout_seconds is not None)
        else config.routing.controller_sla_seconds
    )
    payload = {
        "kind": kind,
        "source": source,
        "title": title,
        "summary": summary,
        "options": options or [],
        "metadata": metadata or {},
    }
    prompt = (
        f"Review this non-high-risk {kind} request and return ONLY the strict JSON verdict:\n"
        f"{json.dumps(payload, ensure_ascii=False)}"
    )

    if stateless_ctrl is not None:
        try:
            raw_text = await run_stateless_controller(
                stateless_ctrl,
                prompt=prompt,
                sla=sla,
                controller_runner=controller_runner,
            )
        except (TimeoutError, Exception) as exc:
            log.warning(
                "Stateless controller %s failed/timed out after %.1fs: %s (fail-safe escalate)",
                approver_name,
                sla,
                exc,
            )
            return ControllerVerdict(
                decision="escalate_principal",
                reason=f"Controller {approver_name} timed out or failed ({type(exc).__name__}).",
            )
        return parse_controller_verdict(raw_text, is_ask=(kind == "ask"))

    if sessions is None:
        return ControllerVerdict(
            decision="escalate_principal",
            reason="Session manager unavailable for controller delegation.",
        )
    try:
        res = await asyncio.wait_for(
            sessions.send_session(
                approver_name,
                message=prompt,
                mode="prompt",
                wait_reply=True,
                timeout_s=sla,
            ),
            timeout=sla + 1.0,
        )
    except (TimeoutError, Exception) as exc:
        log.warning(
            "Delegated controller %s failed/timed out after %.1fs: %s (fail-safe escalate)",
            approver_name,
            sla,
            exc,
        )
        return ControllerVerdict(
            decision="escalate_principal",
            reason=f"Controller {approver_name} timed out or failed ({type(exc).__name__}).",
        )

    raw_text = str(res.get("text") or "")
    return parse_controller_verdict(raw_text, is_ask=(kind == "ask"))
