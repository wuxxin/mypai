"""Track 2 unified principal routing engine: delegation, CC high-risk, PARKED queue, deferred digest."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import httpx

from mypai.defaults import DEFAULT_DEFERRED_DIGEST_MAX_ITEMS
from mypai.gateway.approvals import ApprovalService
from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.config import GatewayConfig, StatelessControllerConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.formatting import format_for_gnome, resolve_gnome_icon
from mypai.gateway.mesh_client import OmpMeshPusher, parse_caller_pid
from mypai.gateway.polls import PollService
from mypai.gateway.presence import PrincipalPresenceState
from mypai.rpc.process import iso_utc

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


class DesktopBridgeClient:
    """Async Unix-socket HTTP client for M4 mypai-desktop-bridge (fails gracefully when offline)."""

    def __init__(self, socket_path: Path) -> None:
        self._socket_path = socket_path

    @property
    def socket_path(self) -> Path:
        return self._socket_path

    def is_socket_present(self) -> bool:
        try:
            return self._socket_path.exists()
        except OSError:
            return False

    async def _get(self, path: str, *, timeout: float = 3.0) -> dict[str, Any] | None:
        if not self.is_socket_present():
            return None
        transport = httpx.AsyncHTTPTransport(uds=str(self._socket_path))
        try:
            async with httpx.AsyncClient(
                transport=transport, base_url="http://desktop-bridge", timeout=timeout
            ) as client:
                resp = await client.get(path)
                if resp.status_code >= 400:
                    log.warning(
                        "Desktop bridge GET %s returned HTTP %s: %s",
                        path,
                        resp.status_code,
                        resp.text[:200],
                    )
                    return None
                return resp.json() if resp.content else None
        except Exception as exc:
            log.debug("Desktop bridge GET %s unavailable: %s", path, exc)
            return None

    async def get_mypai_units(self) -> dict[str, Any] | None:
        """Query `GET /v1/mypai` on mypai-desktop-bridge for `mypai.target` units & timers."""
        return await self._get("/v1/mypai")

    async def get_mypai_procs(self) -> dict[str, Any] | None:
        """Query `GET /v1/proc` on mypai-desktop-bridge for the `mypai.slice` process tree."""
        return await self._get("/v1/proc")

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        if not self.is_socket_present():
            log.warning("Desktop bridge socket %s missing; skipping %s", self._socket_path, path)
            return None
        transport = httpx.AsyncHTTPTransport(uds=str(self._socket_path))
        try:
            async with httpx.AsyncClient(
                transport=transport, base_url="http://desktop-bridge", timeout=5.0
            ) as client:
                resp = await client.post(path, json=payload)
                if resp.status_code >= 400:
                    log.warning(
                        "Desktop bridge %s returned HTTP %s: %s",
                        path,
                        resp.status_code,
                        resp.text[:200],
                    )
                    return None
                return resp.json() if resp.content else {"ok": True}
        except Exception as exc:
            log.warning("Desktop bridge %s unavailable: %s", path, exc)
            return None

    async def send_notification(
        self,
        *,
        title: str,
        body: str,
        critical: bool = False,
        app_icon: str = "dialog-information",
        actions: list[tuple[str, str]] | None = None,
        request_id: str | None = None,
        kind: str = "notify",
        options: list[str] | None = None,
        dialog: dict[str, Any] | None = None,
    ) -> int | None:
        payload: dict[str, Any] = {
            "title": title,
            "body": body,
            "urgency": "critical" if critical else "normal",
            "app_icon": app_icon,
            "actions": [{"id": aid, "label": label} for aid, label in (actions or [])],
            "kind": kind,
        }
        if request_id:
            payload["request_id"] = request_id
        if options:
            payload["options"] = list(options)
        if dialog:
            payload["dialog"] = dialog
        res = await self._post("/v1/notifications", payload)
        if isinstance(res, dict) and isinstance(res.get("notification_id"), int):
            return int(res["notification_id"])
        return None

    async def close_notification(self, notification_id: int) -> bool:
        res = await self._post(f"/v1/notifications/{notification_id}/close", {})
        return res is not None

    async def close_request(self, request_id: str) -> bool:
        res = await self._post(f"/v1/requests/{request_id}/close", {})
        return res is not None

    async def _post_with_status(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        timeout: float = 25.0,
    ) -> tuple[int, dict[str, Any]]:
        if not self.is_socket_present():
            return 503, {"ok": False, "error": f"Desktop bridge socket {self._socket_path} missing"}
        transport = httpx.AsyncHTTPTransport(uds=str(self._socket_path))
        try:
            async with httpx.AsyncClient(
                transport=transport, base_url="http://desktop-bridge", timeout=timeout
            ) as client:
                resp = await client.post(path, json=payload)
                data = resp.json() if resp.content else {}
                if not isinstance(data, dict):
                    data = {"raw": data}
                return resp.status_code, data
        except Exception as exc:
            log.warning("Desktop bridge %s unavailable: %s", path, exc)
            return 503, {"ok": False, "error": f"Desktop bridge unavailable: {exc}"}

    async def system_preflight(
        self,
        action: Literal["restart", "upgrade"],
        target: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        return await self._post_with_status(
            "/v1/system/preflight",
            {"action": action, "target": target or ""},
            timeout=25.0,
        )

    async def system_restart(
        self,
        unit: str,
        *,
        approval_id: str = "",
    ) -> tuple[int, dict[str, Any]]:
        return await self._post_with_status(
            "/v1/system/restart",
            {"unit": unit, "approval_id": approval_id},
            timeout=20.0,
        )

    async def system_upgrade(
        self,
        target: str | None = None,
        *,
        approval_id: str = "",
        expected_digest: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        payload: dict[str, Any] = {"target": target or "mypai", "approval_id": approval_id}
        if expected_digest:
            payload["expected_digest"] = expected_digest
        return await self._post_with_status(
            "/v1/system/upgrade",
            payload,
            timeout=20.0,
        )


def _row_to_dict(row: Any) -> dict[str, Any]:
    out = dict(row)
    for key in ("created_at", "expires_at", "resolved_at", "parked_at", "delivered_at"):
        val = out.get(key)
        if isinstance(val, datetime):
            out[key] = iso_utc(val)
    return out


class PrincipalRoutingEngine:
    """Unified Track 2 router coordinating presence, controller delegation, PARKED, and deferred digest."""

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase | None,
        channel: ChannelAdapter,
        approvals: ApprovalService,
        polls: PollService | None,
        presence: PrincipalPresenceState,
        *,
        sessions: NamedSessionManager | None = None,
        desktop_bridge: DesktopBridgeClient | None = None,
        controller_runner: Any = None,
        mesh_pusher: OmpMeshPusher | None = None,
    ) -> None:
        self._cfg = config
        self._db = db
        self._channel = channel
        self._approvals = approvals
        self._polls = polls
        self._presence = presence
        self._sessions = sessions
        self._controller_runner = controller_runner
        self._desktop = desktop_bridge or DesktopBridgeClient(config.presence.desktop_bridge_socket)
        self._mesh_pusher = mesh_pusher or OmpMeshPusher(config.omp_daemon_dir)
        self._dispatched_system_ops: set[str] = set()
        self._presence.set_return_callback(self._handle_presence_return)
        if hasattr(self._approvals, "set_on_resolved"):
            self._approvals.set_on_resolved(self._on_item_resolved)
        if self._polls is not None and hasattr(self._polls, "set_on_resolved"):
            self._polls.set_on_resolved(self._on_item_resolved)

    async def _on_item_resolved(self, item: dict[str, Any]) -> None:
        req_id = str(item.get("id") or "").strip()
        if req_id:
            await self._desktop.close_request(req_id)
        elif isinstance(item.get("desktop_notification_id"), int):
            await self._desktop.close_notification(int(item["desktop_notification_id"]))

        # Unified atomic system_op dispatch for every approval resolution path (Signal, /approve, desktop, API)
        if str(item.get("status") or "") == "approved":
            await self._dispatch_system_op_if_present(item)

        # Deliver unparked ask answers or approval decisions asynchronously to their originating caller
        raw_meta = item.get("metadata")
        meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        status = str(item.get("status") or "")
        if meta.get("was_parked") is True and status in ("answered", "approved", "denied"):
            if status == "answered":
                ans = item.get("answer")
                sel = item.get("selected_options") or []
                desktop_ans = meta.get("desktop_answers")
                if isinstance(desktop_ans, dict) and desktop_ans:
                    ans_text = json.dumps(desktop_ans, ensure_ascii=False)
                elif ans:
                    ans_text = str(ans)
                else:
                    ans_text = ", ".join(str(x) for x in sel)
                msg = (
                    f'[Unparked ask answer for {req_id}: "{item.get("question", "")}"] '
                    f"Principal answered: {ans_text}"
                )
            else:
                note_raw = str(item.get("note") or "").strip()
                note_suffix = f" (note: {note_raw})" if note_raw else ""
                msg = (
                    f'[Unparked approval decision for {req_id}: "{item.get("title", "")}"] '
                    f"Principal {status}{note_suffix}"
                )

            target_session = str(meta.get("session") or "").strip()
            if (
                self._sessions is not None
                and target_session
                and self._sessions.get(target_session) is not None
            ):
                try:
                    await self._sessions.send_session(
                        target_session,
                        message=msg,
                        mode="follow_up",
                        wait_reply=False,
                    )
                except Exception:
                    log.debug(
                        "Could not deliver unparked resolution follow_up to %s",
                        target_session,
                        exc_info=True,
                    )
            elif meta.get("caller_watch") is not True and self._mesh_pusher is not None:
                caller_pid = parse_caller_pid(item.get("source"), meta)
                if caller_pid is not None:
                    try:
                        await self._mesh_pusher.send_to_pid(caller_pid, body=msg)
                    except Exception:
                        log.debug(
                            "Could not push unparked resolution to pid:%s",
                            caller_pid,
                            exc_info=True,
                        )

    async def handle_desktop_dismissed(
        self, *, request_id: str, kind: str = "approval"
    ) -> dict[str, Any]:
        """Fall back to Signal immediately when the user dismisses a desktop banner without answering."""
        if kind == "approval":
            approval = await self._approvals.get_approval(request_id)
            if (
                approval is not None
                and approval.get("status") == "pending"
                and approval.get("sent_ts") is None
            ):
                await self._approvals.deliver_to_channel(approval)
                await self._log_event(
                    "desktop_dismissed_fallback",
                    source=str(approval.get("source") or "desktop"),
                    channel=self._channel.name,
                    summary=f"[approval:{request_id}] dismissed on desktop -> fell back to Signal",
                    payload={"request_id": request_id, "kind": kind},
                )
                return {"ok": True, "fallback": "signal", "request_id": request_id}
            return {"ok": True, "fallback": "noop", "request_id": request_id}

        if self._polls is not None:
            poll = await self._polls.get_poll(request_id)
            if poll is not None and poll.get("status") == "pending" and poll.get("sent_ts") is None:
                opts = list(poll.get("options") or [])
                if len(opts) >= 2:
                    send_res = await self._channel.send_poll(
                        str(poll.get("question") or ""),
                        opts,
                        allow_multiple=bool(poll.get("allow_multiple", False)),
                    )
                else:
                    send_res = await self._channel.send_message(
                        f"❓ **{request_id}** ({poll.get('source', 'ask')})\n\n{poll.get('question', '')}",
                        text_mode="styled",
                    )
                if send_res.sent_ts is not None and self._db is not None:
                    await self._db.pool.execute(
                        "UPDATE principal_asks SET sent_ts = $2, routing_target = 'signal' WHERE id = $1",
                        request_id,
                        send_res.sent_ts,
                    )
                await self._log_event(
                    "desktop_dismissed_fallback",
                    source=str(poll.get("source") or "desktop"),
                    channel=self._channel.name,
                    summary=f"[{kind}:{request_id}] dismissed on desktop -> fell back to Signal",
                    payload={"request_id": request_id, "kind": kind},
                )
                return {"ok": True, "fallback": "signal", "request_id": request_id}
        return {"ok": True, "fallback": "noop", "request_id": request_id}

    @property
    def presence(self) -> PrincipalPresenceState:
        return self._presence

    @property
    def desktop_bridge(self) -> DesktopBridgeClient:
        return self._desktop

    def _get_stateless_controller(self, approver_name: str) -> StatelessControllerConfig | None:
        ctrl = self._cfg.routing.controller
        if ctrl is not None and ctrl.enabled and ctrl.name == approver_name:
            return ctrl
        return None

    def resolve_session_approver(
        self,
        *,
        source: str,
        metadata: dict[str, Any] | None = None,
    ) -> str | None:
        """Resolve the configured approver strictly from server-side session config (never caller metadata)."""
        meta = metadata or {}
        origin_name = str(meta.get("session") or source or "").strip()
        approver_name: str | None = None

        if origin_name and self._sessions is not None:
            origin_sess = self._sessions.get(origin_name)
            if origin_sess is not None:
                approver_name = origin_sess.session_config.approver

        if not approver_name or approver_name == origin_name:
            return None

        if self._get_stateless_controller(approver_name) is not None:
            return approver_name

        if self._sessions is None:
            return None
        target_sess = self._sessions.get(approver_name)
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

    async def _run_stateless_controller(
        self,
        ctrl: StatelessControllerConfig,
        *,
        prompt: str,
        sla: float,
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
                cmd.extend(
                    ["--output-schema", json.dumps(ctrl.output_schema, separators=(",", ":"))]
                )
            elif isinstance(ctrl.output_schema, str) and ctrl.output_schema.strip():
                raw_schema = ctrl.output_schema.strip()
                if raw_schema.startswith("{"):
                    cmd.extend(["--output-schema", raw_schema])
                else:
                    cmd.extend(["--output-schema", str(Path(raw_schema).expanduser())])
        cmd.extend(ctrl.extra_args)
        cmd.extend(["-p", prompt])

        if self._controller_runner is not None:
            return str(await asyncio.wait_for(self._controller_runner(cmd, sla), timeout=sla + 1.0))

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(ctrl.cwd) if ctrl.cwd.is_dir() else None,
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
        self,
        approver_name: str,
        *,
        kind: Literal["approval", "ask"],
        source: str,
        title: str,
        summary: str,
        options: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ControllerVerdict:
        """Run delegated policy review against stateless routing.controller or a named session under strict SLA."""
        stateless_ctrl = self._get_stateless_controller(approver_name)
        sla = float(
            stateless_ctrl.timeout_seconds
            if (stateless_ctrl is not None and stateless_ctrl.timeout_seconds is not None)
            else self._cfg.routing.controller_sla_seconds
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
                raw_text = await self._run_stateless_controller(
                    stateless_ctrl,
                    prompt=prompt,
                    sla=sla,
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

        if self._sessions is None:
            return ControllerVerdict(
                decision="escalate_principal",
                reason="Session manager unavailable for controller delegation.",
            )
        try:
            res = await asyncio.wait_for(
                self._sessions.send_session(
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

    async def _log_event(
        self,
        event_kind: str,
        *,
        source: str,
        summary: str,
        channel: str = "gateway",
        payload: dict[str, Any] | None = None,
        caller_type: str | None = None,
        llm: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
    ) -> None:
        if self._db is None or not hasattr(self._db, "insert_gateway_event"):
            return
        try:
            await self._db.insert_gateway_event(
                event_kind=event_kind,
                source=source,
                channel=channel,
                summary=summary[:600],
                payload=payload or {},
                caller_type=caller_type,
                llm=llm,
                session_id=session_id,
                session_title=session_title,
                ttl_seconds=self._cfg.gateway_event_ttl_seconds,
            )
        except Exception:
            log.debug("Could not persist routing gateway event", exc_info=True)

    async def route_notification(
        self,
        *,
        rendered_text: str,
        title: str | None = None,
        source: str = "api",
        mode: str = "text",
        text_mode: str = "normal",
        attachments: list[str] | None = None,
        idempotency_key: str | None = None,
        priority: Literal["normal", "high"] = "normal",
        force_signal: bool = False,
        ui_surface: dict[str, Any] | None = None,
        caller_type: str | None = None,
        llm: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
        icon: str = "",
        description: str = "",
        fields: dict[str, str] | None = None,
        footer: str = "",
    ) -> dict[str, Any]:
        """Route an outbound notification through Track 2 presence & silent-hours rules."""
        high_risk = priority == "high"
        target = (
            "signal"
            if force_signal
            else self._presence.resolve_notification_target(high_risk=high_risk)
        )
        surface_meta: dict[str, Any] = {"ui_surface": ui_surface} if ui_surface is not None else {}

        if target == "deferred":
            deferred_id = await self.enqueue_deferred_notification(
                source=source,
                title=title,
                body=rendered_text,
                priority=priority,
                payload={"mode": mode, "attachments": attachments or [], **surface_meta},
                session_id=session_id,
                session_title=session_title,
            )
            await self._log_event(
                "notify_deferred",
                source=source,
                channel="deferred",
                summary=f"[deferred:{source}] {(title or rendered_text)[:240]}",
                payload={"deferred_id": deferred_id, "priority": priority, **surface_meta},
                caller_type=caller_type,
                llm=llm,
                session_id=session_id,
                session_title=session_title,
            )
            return {
                "ok": True,
                "mode": mode,
                "channel": "deferred",
                "routing_target": "deferred",
                "deferred": True,
                "deferred_id": deferred_id,
                "sent_ts": None,
                "chunks": 0,
                "deduplicated": False,
                **surface_meta,
            }

        desktop_notif_id: int | None = None
        if target in ("desktop", "cc_both"):
            g_title, g_body = format_for_gnome(
                title=title or f"MyPAI ({source})",
                body=description if (mode == "structured" and description) else rendered_text,
                icon=icon,
                fields=fields if mode == "structured" else None,
                footer=footer if mode == "structured" else "",
                source=source,
                kind="notify",
                high_risk=high_risk,
            )
            desktop_notif_id = await self._desktop.send_notification(
                title=g_title,
                body=g_body,
                critical=high_risk,
                app_icon=resolve_gnome_icon(
                    icon=icon, title=title or "", kind="notify", high_risk=high_risk
                ),
            )
            if target == "desktop" and desktop_notif_id is not None:
                await self._log_event(
                    "notify",
                    source=source,
                    channel="desktop",
                    summary=f"[notify:desktop:{source}] {(title or rendered_text)[:240]}",
                    payload={
                        "desktop_notification_id": desktop_notif_id,
                        "mode": mode,
                        **surface_meta,
                    },
                    caller_type=caller_type,
                    llm=llm,
                    session_id=session_id,
                    session_title=session_title,
                )
                return {
                    "ok": True,
                    "mode": mode,
                    "channel": "desktop",
                    "routing_target": "desktop",
                    "desktop_notification_id": desktop_notif_id,
                    "deferred": False,
                    "sent_ts": None,
                    "chunks": 1,
                    "deduplicated": False,
                    **surface_meta,
                }
            # If desktop delivery failed on target=='desktop', fall back to Signal unless silent
            if target == "desktop" and desktop_notif_id is None:
                if self._presence.is_mobile_silent() and not high_risk:
                    deferred_id = await self.enqueue_deferred_notification(
                        source=source,
                        title=title,
                        body=rendered_text,
                        priority=priority,
                        payload={
                            "mode": mode,
                            "fallback_from": "desktop_offline",
                            **surface_meta,
                        },
                        session_id=session_id,
                        session_title=session_title,
                    )
                    return {
                        "ok": True,
                        "mode": mode,
                        "channel": "deferred",
                        "routing_target": "deferred",
                        "deferred": True,
                        "deferred_id": deferred_id,
                        "sent_ts": None,
                        "chunks": 0,
                        "deduplicated": False,
                        **surface_meta,
                    }
                target = "signal"

        res = await self._channel.send_message(
            rendered_text,
            attachments=attachments or [],
            idempotency_key=idempotency_key,
            text_mode=text_mode,
        )
        return {
            "ok": True,
            "mode": mode,
            "channel": res.channel,
            "routing_target": target,
            "desktop_notification_id": desktop_notif_id,
            "deferred": False,
            "sent_ts": res.sent_ts,
            "chunks": res.chunks,
            "deduplicated": res.deduplicated,
            **surface_meta,
        }

    async def route_approval(
        self,
        *,
        source: str,
        title: str,
        summary: str,
        risk: Literal["normal", "high"] = "normal",
        mode: Literal["wait", "async"] = "wait",
        ttl_seconds: int | None = None,
        callback_url: str | None = None,
        action_hash: str | None = None,
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
        caller_type: str | None = None,
        llm: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
    ) -> dict[str, Any]:
        """Route an approval request through HIGH-RISK guard, optional controller delegation, and presence."""
        effective_risk: Literal["normal", "high"] = risk
        meta = dict(metadata or {})
        verdict: ControllerVerdict | None = None
        delegated_to: str | None = None

        # Step 1: Non-high-risk optional controller delegation
        if effective_risk != "high":
            approver_name = self.resolve_session_approver(source=source, metadata=meta)
            if approver_name is not None:
                delegated_to = approver_name
                verdict = await self.delegate_to_controller(
                    approver_name,
                    kind="approval",
                    source=source,
                    title=title,
                    summary=summary,
                    metadata=meta,
                )
                meta["delegation_verdict"] = verdict.to_dict()
                if verdict.decision == "approve":
                    approval = await self._approvals.create_approval(
                        source=source,
                        title=title,
                        summary=summary,
                        risk=effective_risk,
                        mode=mode,
                        ttl_seconds=ttl_seconds,
                        callback_url=callback_url,
                        action_hash=action_hash,
                        idempotency_key=idempotency_key,
                        metadata=meta,
                        deliver=False,
                        routing_target=f"controller:{approver_name}",
                        delegated_to=approver_name,
                        delegation_verdict=verdict.to_dict(),
                        session_id=session_id,
                        session_title=session_title,
                    )
                    resolved = await self._approvals.resolve_approval(
                        approval["id"],
                        decision="approved",
                        resolved_by=f"controller:{approver_name}",
                        note=verdict.reason,
                    )
                    final = resolved or approval
                    await self._log_event(
                        "approval_delegated",
                        source=source,
                        channel=f"controller:{approver_name}",
                        summary=(
                            f"[approval:{final['id']} auto-approved by {approver_name}] "
                            f"{title}: {verdict.reason[:200]}"
                        ),
                        payload={"approval_id": final["id"], "verdict": verdict.to_dict()},
                        caller_type=caller_type,
                        llm=llm,
                        session_id=session_id,
                        session_title=session_title,
                    )
                    return final

                if verdict.decision in ("deny_adjust", "deny_violation"):
                    approval = await self._approvals.create_approval(
                        source=source,
                        title=title,
                        summary=summary,
                        risk=effective_risk,
                        mode=mode,
                        ttl_seconds=ttl_seconds,
                        callback_url=callback_url,
                        action_hash=action_hash,
                        idempotency_key=idempotency_key,
                        metadata=meta,
                        deliver=False,
                        routing_target=f"controller:{approver_name}",
                        delegated_to=approver_name,
                        delegation_verdict=verdict.to_dict(),
                        session_id=session_id,
                        session_title=session_title,
                    )
                    resolved = await self._approvals.resolve_approval(
                        approval["id"],
                        decision="denied",
                        resolved_by=f"controller:{approver_name}",
                        note=f"[{verdict.decision}] {verdict.reason}",
                    )
                    final = resolved or approval
                    await self.route_notification(
                        title=f"Controller denied {final['id']}: {title}",
                        rendered_text=(
                            f"⛔ **{final['id']}** denied by `{approver_name}` ({verdict.decision})\n"
                            f"{verdict.reason}"
                        ),
                        source=f"controller:{approver_name}",
                        mode="markdown",
                        text_mode="styled",
                        session_id=session_id,
                        session_title=session_title,
                    )
                    await self._log_event(
                        "approval_delegated",
                        source=source,
                        channel=f"controller:{approver_name}",
                        summary=(
                            f"[approval:{final['id']} {verdict.decision} by {approver_name}] "
                            f"{title}: {verdict.reason[:200]}"
                        ),
                        payload={"approval_id": final["id"], "verdict": verdict.to_dict()},
                        caller_type=caller_type,
                        llm=llm,
                        session_id=session_id,
                        session_title=session_title,
                    )
                    return final

                if verdict.decision == "escalate_high_risk":
                    effective_risk = "high"

        # Step 2: Interactive Presence & Silent-Hours Resolver
        target = self._presence.resolve_interactive_target(high_risk=(effective_risk == "high"))
        if target == "parked":
            meta["was_parked"] = True
            approval = await self._approvals.create_approval(
                source=source,
                title=title,
                summary=summary,
                risk=effective_risk,
                mode=mode,
                ttl_seconds=ttl_seconds,
                callback_url=callback_url,
                action_hash=action_hash,
                idempotency_key=idempotency_key,
                metadata=meta,
                deliver=False,
                parked=True,
                routing_target="parked",
                delegated_to=delegated_to,
                delegation_verdict=verdict.to_dict() if verdict else None,
                session_id=session_id,
                session_title=session_title,
            )
            await self._log_event(
                "approval_parked",
                source=source,
                channel="parked",
                summary=f"[approval:{approval['id']} PARKED] {title} (TTL paused)",
                payload={"approval_id": approval["id"], "risk": effective_risk},
                caller_type=caller_type,
                llm=llm,
                session_id=session_id,
                session_title=session_title,
            )
            return approval

        desktop_notif_id: int | None = None
        deliver_signal = target in ("signal", "cc_both")
        approval = await self._approvals.create_approval(
            source=source,
            title=title,
            summary=summary,
            risk=effective_risk,
            mode=mode,
            ttl_seconds=ttl_seconds,
            callback_url=callback_url,
            action_hash=action_hash,
            idempotency_key=idempotency_key,
            metadata=meta,
            deliver=deliver_signal,
            routing_target=target,
            delegated_to=delegated_to,
            delegation_verdict=verdict.to_dict() if verdict else None,
            session_id=session_id,
            session_title=session_title,
        )

        if target in ("desktop", "cc_both"):
            g_title, g_body = format_for_gnome(
                title=f"{approval['id']} — {title}",
                body=summary,
                source=source,
                kind="approval",
                high_risk=effective_risk == "high",
            )
            desktop_notif_id = await self._desktop.send_notification(
                title=g_title,
                body=g_body,
                critical=True,
                app_icon=resolve_gnome_icon(
                    title=title, kind="approval", high_risk=effective_risk == "high"
                ),
                actions=[
                    (f"approve:{approval['id']}", "Approve"),
                    (f"deny:{approval['id']}", "Deny"),
                    (f"details:{approval['id']}", "Details…"),
                ],
                request_id=str(approval["id"]),
                kind="approval",
                dialog={
                    "kind": "approval",
                    "request_id": str(approval["id"]),
                    "title": title,
                    "summary": summary,
                    "source": source,
                    "risk": effective_risk,
                },
            )
            if desktop_notif_id is not None and self._db is not None:
                await self._approvals.set_desktop_notification_id(approval["id"], desktop_notif_id)
                approval["desktop_notification_id"] = desktop_notif_id
            elif target == "desktop" and not deliver_signal:
                # Desktop bridge failed mid-flight: fall back to Signal cleanly
                await self._approvals.deliver_to_channel(approval)
                approval["routing_target"] = "signal"
                if self._db is not None:
                    await self._db.pool.execute(
                        "UPDATE principal_approvals SET routing_target = 'signal' WHERE id = $1",
                        approval["id"],
                    )

        return approval

    async def route_ask(
        self,
        *,
        source: str,
        question: str,
        options: list[str] | None = None,
        allow_multiple: bool = False,
        free_text: bool = False,
        default_option: str | None = None,
        mode: Literal["wait", "async"] = "wait",
        ttl_seconds: int | None = None,
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
        ui_surface: dict[str, Any] | None = None,
        caller_type: str | None = None,
        llm: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
        icon: str = "",
        description: str = "",
        fields: dict[str, str] | None = None,
        footer: str = "",
    ) -> dict[str, Any]:
        """Route a structured `ask` request through optional controller delegation, PARKED, or poll/Signal."""
        if idempotency_key and self._db is not None:
            existing_ask = await self._db.pool.fetchrow(
                "SELECT * FROM principal_asks WHERE idempotency_key = $1",
                idempotency_key,
            )
            if existing_ask is not None:
                out_existing = _row_to_dict(existing_ask)
                out_existing.setdefault("async_follow_up", out_existing.get("status") == "parked")
                return out_existing

        clean_options = [o.strip() for o in (options or []) if o.strip()]
        meta = dict(metadata or {})
        if ui_surface is not None:
            meta["ui_surface"] = ui_surface
        ttl = ttl_seconds if ttl_seconds is not None else self._cfg.approval_default_ttl_seconds
        delegated_to: str | None = None
        verdict: ControllerVerdict | None = None

        approver_name = self.resolve_session_approver(source=source, metadata=meta)
        if approver_name is not None:
            delegated_to = approver_name
            verdict = await self.delegate_to_controller(
                approver_name,
                kind="ask",
                source=source,
                title=question[:120],
                summary=question,
                options=clean_options,
                metadata=meta,
            )
            meta["delegation_verdict"] = verdict.to_public_dict()
            if verdict.decision == "approve" and verdict.cited_rule and verdict.answer:
                ask_id = f"AK-{secrets.token_hex(4).upper()}"
                if self._db is not None:
                    await self._db.pool.execute(
                        """
                        INSERT INTO principal_asks (
                            id, kind, source, question, options, allow_multiple, default_option,
                            status, selected_options, answer, resolved_by, channel,
                            idempotency_key, metadata, ui_surface, delegated_to, delegation_verdict,
                            routing_target, session_id, session_title, expires_at, resolved_at
                        )
                        VALUES (
                            $1, 'ask', $2, $3, $4::jsonb, $5, $6,
                            'answered', $7::jsonb, $8, $9, $10,
                            $11, $12::jsonb, $13::jsonb, $14, $15::jsonb,
                            $16, $17, $18, now(), now()
                        )
                        ON CONFLICT (idempotency_key) DO NOTHING
                        """,
                        ask_id,
                        source,
                        question,
                        clean_options,
                        allow_multiple,
                        default_option,
                        [verdict.answer],
                        verdict.answer,
                        f"controller:{approver_name}",
                        f"controller:{approver_name}",
                        idempotency_key,
                        meta,
                        ui_surface,
                        approver_name,
                        verdict.to_public_dict(),
                        f"controller:{approver_name}",
                        session_id,
                        session_title,
                    )
                await self._log_event(
                    "ask_delegated",
                    source=source,
                    channel=f"controller:{approver_name}",
                    summary=(
                        f"[ask:{ask_id} answered by {approver_name} ({verdict.cited_rule})] "
                        f"{question[:160]} -> {verdict.answer[:160]}"
                    ),
                    payload={"ask_id": ask_id, "verdict": verdict.to_dict()},
                    caller_type=caller_type,
                    llm=llm,
                    session_id=session_id,
                    session_title=session_title,
                )
                return {
                    "id": ask_id,
                    "kind": "ask",
                    "status": "answered",
                    "question": question,
                    "options": clean_options,
                    "selected_options": [verdict.answer],
                    "answer": verdict.answer,
                    "cited_rule": verdict.cited_rule,
                    "resolved_by": f"controller:{approver_name}",
                    "routing_target": f"controller:{approver_name}",
                    "async_follow_up": False,
                }

        target = self._presence.resolve_interactive_target(high_risk=False)
        if target == "parked":
            ask_id = f"AK-{secrets.token_hex(4).upper()}"
            meta["was_parked"] = True
            if self._db is not None:
                row = await self._db.pool.fetchrow(
                    """
                    INSERT INTO principal_asks (
                        id, kind, source, question, options, allow_multiple, default_option,
                        status, channel, idempotency_key, metadata, ui_surface,
                        ttl_remaining_seconds, parked_at, delegated_to, delegation_verdict,
                        routing_target, session_id, session_title, expires_at
                    )
                    VALUES (
                        $1, 'ask', $2, $3, $4::jsonb, $5, $6,
                        'parked', 'parked', $7, $8::jsonb, $9::jsonb,
                        $10, now(), $11, $12::jsonb,
                        'parked', $13, $14, NULL
                    )
                    RETURNING *
                    """,
                    ask_id,
                    source,
                    question,
                    clean_options,
                    allow_multiple,
                    default_option,
                    idempotency_key,
                    meta,
                    ui_surface,
                    float(ttl),
                    delegated_to,
                    verdict.to_dict() if verdict else None,
                    session_id,
                    session_title,
                )
                item = _row_to_dict(row)
            else:
                item = {
                    "id": ask_id,
                    "kind": "ask",
                    "source": source,
                    "question": question,
                    "options": clean_options,
                    "status": "parked",
                    "ttl_remaining_seconds": float(ttl),
                    "routing_target": "parked",
                    "session_id": session_id,
                    "session_title": session_title,
                }
            item["async_follow_up"] = True
            await self._log_event(
                "ask_parked",
                source=source,
                channel="parked",
                summary=f"[ask:{ask_id} PARKED] {question[:200]} (async follow_up)",
                payload={"ask_id": ask_id, "options": clean_options},
                caller_type=caller_type,
                llm=llm,
                session_id=session_id,
                session_title=session_title,
            )
            return item

        # Interactive delivery: desktop-first when desktop active (with Signal fallback on offline/dismiss)
        if target in ("desktop", "cc_both") and self._db is not None:
            ask_id = f"AK-{secrets.token_hex(4).upper()}"
            actions: list[tuple[str, str]] = []
            # GNOME Shell 51.1 caps action buttons at MAX_NOTIFICATION_BUTTONS = 3
            if 2 <= len(clean_options) <= 2 and not allow_multiple and not free_text:
                for idx, opt in enumerate(clean_options):
                    actions.append((f"pick:{ask_id}:{idx}", opt[:32]))
            actions.append((f"answer:{ask_id}", "Answer on Desktop"))
            dialog_spec: dict[str, Any] = {
                "kind": "ask",
                "request_id": ask_id,
                "title": question[:120],
                "question": question,
                "source": source,
                "options": clean_options,
                "allow_multiple": allow_multiple,
                "free_text": free_text,
                "default_option": default_option,
            }
            if isinstance(meta.get("questions"), list):
                dialog_spec["questions"] = meta["questions"]
            g_title, g_body = format_for_gnome(
                title=f"{ask_id} — {source}",
                body=question,
                source=source,
                kind="ask",
            )
            desktop_nid = await self._desktop.send_notification(
                title=g_title,
                body=g_body,
                critical=True,
                app_icon=resolve_gnome_icon(title=question, kind="ask"),
                actions=actions,
                request_id=ask_id,
                kind="ask",
                options=clean_options,
                dialog=dialog_spec,
            )
            if desktop_nid is not None:
                sent_ts_val: int | None = None
                if target == "cc_both":
                    if len(clean_options) >= 2 and not free_text:
                        sr = await self._channel.send_poll(
                            question, clean_options, allow_multiple=allow_multiple
                        )
                    else:
                        sr = await self._channel.send_message(
                            f"❓ **{ask_id}** ({source})\n\n{question}", text_mode="styled"
                        )
                    sent_ts_val = sr.sent_ts
                row = await self._db.pool.fetchrow(
                    """
                    INSERT INTO principal_asks (
                        id, kind, source, question, options, allow_multiple, default_option,
                        status, sent_ts, channel, idempotency_key, metadata, ui_surface,
                        routing_target, desktop_notification_id, session_id, session_title,
                        expires_at
                    )
                    VALUES (
                        $1, 'ask', $2, $3, $4::jsonb, $5, $6,
                        'pending', $7, 'desktop', $8, $9::jsonb, $10::jsonb,
                        $11, $12, $13, $14, now() + make_interval(secs => $15)
                    )
                    RETURNING *
                    """,
                    ask_id,
                    source,
                    question,
                    clean_options,
                    allow_multiple,
                    default_option,
                    sent_ts_val,
                    idempotency_key,
                    meta,
                    ui_surface,
                    target,
                    desktop_nid,
                    session_id,
                    session_title,
                    float(ttl),
                )
                out = _row_to_dict(row)
                out["kind"] = "ask"
                out["routing_target"] = target
                out["async_follow_up"] = mode == "async"
                if mode == "wait" and self._polls is not None:
                    final = await self._polls.wait_for_resolution(
                        ask_id, timeout_seconds=float(ttl) + 2.0
                    )
                    final["kind"] = "ask"
                    final["async_follow_up"] = final.get("status") == "parked"
                    return final
                return out

        # Interactive delivery: >=2 options -> native Signal poll via PollService
        if self._polls is not None and len(clean_options) >= 2 and not free_text:
            poll = await self._polls.create_poll(
                source=source,
                question=question,
                options=clean_options,
                allow_multiple=allow_multiple,
                default_option=default_option,
                ttl_seconds=ttl,
                idempotency_key=idempotency_key,
                metadata={**meta, "kind": "ask", "routing_target": target},
                ui_surface=ui_surface,
                session_id=session_id,
                session_title=session_title,
            )
            poll["kind"] = "ask"
            poll["routing_target"] = target
            poll["async_follow_up"] = mode == "async"
            if mode == "wait":
                final = await self._polls.wait_for_resolution(
                    poll["id"], timeout_seconds=float(ttl) + 2.0
                )
                final["kind"] = "ask"
                final["async_follow_up"] = final.get("status") == "parked"
                return final
            return poll

        # Free-text ask: send prompt via Signal / desktop bridge and record as async ask
        ask_id = f"AK-{secrets.token_hex(4).upper()}"
        prompt_text = f"❓ **{ask_id}** ({source})\n\n{question}"
        send_res = await self._channel.send_message(prompt_text, text_mode="styled")
        if self._db is not None:
            row = await self._db.pool.fetchrow(
                """
                INSERT INTO principal_asks (
                    id, kind, source, question, options, allow_multiple, default_option,
                    status, sent_ts, channel, idempotency_key, metadata, ui_surface,
                    routing_target, session_id, session_title, expires_at
                )
                VALUES (
                    $1, 'ask', $2, $3, $4::jsonb, $5, $6,
                    'pending', $7, $8, $9, $10::jsonb, $11::jsonb,
                    $12, $13, $14, now() + make_interval(secs => $15)
                )
                RETURNING *
                """,
                ask_id,
                source,
                question,
                clean_options,
                allow_multiple,
                default_option,
                send_res.sent_ts,
                send_res.channel,
                idempotency_key,
                meta,
                ui_surface,
                target,
                session_id,
                session_title,
                float(ttl),
            )
            out = _row_to_dict(row)
        else:
            out = {
                "id": ask_id,
                "kind": "ask",
                "source": source,
                "question": question,
                "status": "pending",
                "sent_ts": send_res.sent_ts,
                "routing_target": target,
                "session_id": session_id,
                "session_title": session_title,
            }
        out["async_follow_up"] = True
        return out

    async def enqueue_deferred_notification(
        self,
        *,
        source: str,
        title: str | None,
        body: str,
        priority: str = "normal",
        payload: dict[str, Any] | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
    ) -> int | None:
        if self._db is None:
            return None
        row_id = await self._db.pool.fetchval(
            """
            INSERT INTO principal_deferred_notifications
                (source, title, body, priority, payload, session_id, session_title)
            VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7)
            RETURNING id
            """,
            source,
            title,
            body,
            priority,
            payload or {},
            session_id,
            session_title,
        )
        return int(row_id)

    async def list_deferred_notifications(
        self, *, include_delivered: bool = False, limit: int = DEFAULT_DEFERRED_DIGEST_MAX_ITEMS
    ) -> list[dict[str, Any]]:
        if self._db is None:
            return []
        if include_delivered:
            rows = await self._db.pool.fetch(
                "SELECT * FROM principal_deferred_notifications ORDER BY id DESC LIMIT $1",
                limit,
            )
        else:
            rows = await self._db.pool.fetch(
                """
                SELECT * FROM principal_deferred_notifications
                WHERE delivered_at IS NULL
                ORDER BY id ASC
                LIMIT $1
                """,
                limit,
            )
        return [_row_to_dict(r) for r in rows]

    async def consume_deferred_digest(self, *, limit: int | None = None) -> list[dict[str, Any]]:
        if self._db is None:
            return []
        cap = limit or self._cfg.routing.deferred_digest_max_items
        rows = await self._db.pool.fetch(
            """
            UPDATE principal_deferred_notifications
            SET delivered_at = now()
            WHERE id IN (
                SELECT id FROM principal_deferred_notifications
                WHERE delivered_at IS NULL
                ORDER BY id ASC
                LIMIT $1
            )
            RETURNING *
            """,
            cap,
        )
        return [_row_to_dict(r) for r in rows]

    async def park_pending(
        self,
        *,
        reason: str = "manual",
        request_id: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Pause active pending approvals & polls/asks (or a single request_id) into PARKED state."""
        parked_approvals = await self._approvals.park_pending(
            reason=reason, request_id=request_id, note=note
        )
        parked_polls: list[dict[str, Any]] = []
        if self._polls is not None and hasattr(self._polls, "park_pending"):
            parked_polls = await self._polls.park_pending(request_id=request_id)
        for item in (*parked_approvals, *parked_polls):
            item_id = str(item.get("id") or "")
            if item_id:
                await self._desktop.close_request(item_id)
        scope = f"request={request_id}, reason={reason}" if request_id else f"reason={reason}"
        await self._log_event(
            "park",
            source="router",
            channel="parked",
            summary=(
                f"Parked {len(parked_approvals)} approval(s) and {len(parked_polls)} ask/poll(s) "
                f"({scope})"
            ),
        )
        return {
            "ok": True,
            "request_id": request_id,
            "parked_approvals": len(parked_approvals),
            "parked_polls": len(parked_polls),
            "approvals": parked_approvals,
            "polls": parked_polls,
        }

    async def unpark_all(self, *, trigger: str = "manual") -> dict[str, Any]:
        """Resume PARKED approvals & asks with paused TTLs and surface consolidated return banner."""
        target = self._presence.resolve_interactive_target(high_risk=False)
        resumed_approvals = await self._approvals.unpark_all(routing_target=target)
        resumed_polls: list[dict[str, Any]] = []
        if self._polls is not None and hasattr(self._polls, "unpark_all"):
            resumed_polls = await self._polls.unpark_all(routing_target=target)
        deferred = await self.list_deferred_notifications(include_delivered=False)

        total_parked = len(resumed_approvals) + len(resumed_polls)
        total_deferred = len(deferred)

        if self._cfg.routing.parked_return_banner and (total_parked > 0 or total_deferred > 0):
            banner = (
                f"🔔 **Welcome back** ({trigger}) · "
                f"{total_deferred} deferred notification(s) · {total_parked} unparked request(s)"
            )
            if target in ("desktop", "cc_both"):
                g_title, g_body = format_for_gnome(
                    title="MyPAI — Items Waiting",
                    body=f"{total_deferred} notifications · {total_parked} parked requests",
                    kind="notify",
                    high_risk=False,
                )
                await self._desktop.send_notification(
                    title=g_title,
                    body=g_body,
                    critical=total_parked > 0,
                    actions=[("unpark:start", "Start Now"), ("unpark:later", "Later")],
                )
            if target in ("signal", "cc_both") or trigger == "signal:/unpark":
                await self._channel.send_message(banner, text_mode="styled")

        for ap in resumed_approvals:
            ap_risk = str(ap.get("risk") or "normal")
            ap_title = str(ap.get("title") or ap["id"])
            ap_summary = str(ap.get("summary") or "")
            ap_source = str(ap.get("source") or "approval")
            if target in ("signal", "cc_both") or trigger == "signal:/unpark":
                await self._approvals.deliver_to_channel(ap)
            if target in ("desktop", "cc_both"):
                g_title, g_body = format_for_gnome(
                    title=f"{ap['id']} — {ap_title}",
                    body=ap_summary,
                    source=ap_source,
                    kind="approval",
                    high_risk=ap_risk == "high",
                )
                nid = await self._desktop.send_notification(
                    title=g_title,
                    body=g_body,
                    critical=True,
                    app_icon=resolve_gnome_icon(
                        title=ap_title, kind="approval", high_risk=ap_risk == "high"
                    ),
                    actions=[
                        (f"approve:{ap['id']}", "Approve"),
                        (f"deny:{ap['id']}", "Deny"),
                        (f"details:{ap['id']}", "Details…"),
                    ],
                    request_id=str(ap["id"]),
                    kind="approval",
                    dialog={
                        "kind": "approval",
                        "request_id": str(ap["id"]),
                        "title": ap_title,
                        "summary": ap_summary,
                        "source": ap_source,
                        "risk": ap_risk,
                    },
                )
                if nid is not None:
                    await self._approvals.set_desktop_notification_id(ap["id"], nid)

        for pl in resumed_polls:
            opts = list(pl.get("options") or [])
            raw_pl_meta = pl.get("metadata")
            pl_meta: dict[str, Any] = raw_pl_meta if isinstance(raw_pl_meta, dict) else {}
            if target in ("desktop", "cc_both"):
                actions: list[tuple[str, str]] = []
                if 2 <= len(opts) <= 2 and not pl.get("allow_multiple"):
                    for idx, opt in enumerate(opts):
                        actions.append((f"pick:{pl['id']}:{idx}", str(opt)[:32]))
                actions.append((f"answer:{pl['id']}", "Answer on Desktop"))
                dialog_spec: dict[str, Any] = {
                    "kind": "ask",
                    "request_id": str(pl["id"]),
                    "title": str(pl["question"])[:120],
                    "question": str(pl["question"]),
                    "source": str(pl.get("source") or "ask"),
                    "options": opts,
                    "allow_multiple": bool(pl.get("allow_multiple")),
                    "free_text": not opts,
                    "default_option": pl.get("default_option"),
                }
                if isinstance(pl_meta.get("questions"), list):
                    dialog_spec["questions"] = pl_meta["questions"]
                g_title, g_body = format_for_gnome(
                    title=f"{pl['id']} — {pl.get('source', 'ask')}",
                    body=str(pl["question"]),
                    source=str(pl.get("source") or "ask"),
                    kind="ask",
                )
                nid = await self._desktop.send_notification(
                    title=g_title,
                    body=g_body,
                    critical=True,
                    app_icon=resolve_gnome_icon(title=str(pl["question"]), kind="ask"),
                    actions=actions,
                    request_id=str(pl["id"]),
                    kind="ask",
                    options=opts,
                    dialog=dialog_spec,
                )
                if nid is not None and self._db is not None:
                    await self._db.pool.execute(
                        "UPDATE principal_asks SET desktop_notification_id = $2 WHERE id = $1",
                        pl["id"],
                        nid,
                    )
            if target in ("signal", "cc_both") or trigger == "signal:/unpark":
                if len(opts) >= 2 and self._polls is not None:
                    sent = await self._channel.send_poll(
                        str(pl["question"]),
                        opts,
                        allow_multiple=bool(pl.get("allow_multiple")),
                    )
                    if sent.sent_ts is not None and self._db is not None:
                        await self._db.pool.execute(
                            "UPDATE principal_asks SET sent_ts = $2, channel = $3 WHERE id = $1",
                            pl["id"],
                            sent.sent_ts,
                            sent.channel,
                        )
                else:
                    await self._channel.send_message(
                        f"❓ **{pl['id']}** ({pl.get('source', 'ask')})\n\n{pl['question']}",
                        text_mode="styled",
                    )

        if total_parked > 0 or total_deferred > 0:
            await self._log_event(
                "unpark",
                source="router",
                channel=target,
                summary=(
                    f"Unparked {len(resumed_approvals)} approval(s), {len(resumed_polls)} ask/poll(s), "
                    f"{total_deferred} deferred notice(s) (trigger={trigger})"
                ),
            )
        return {
            "ok": True,
            "trigger": trigger,
            "resumed_approvals": len(resumed_approvals),
            "resumed_polls": len(resumed_polls),
            "deferred_notifications": total_deferred,
        }

    async def _handle_presence_return(self, reason: str) -> None:
        await self.unpark_all(trigger=reason)

    async def request_system_op(
        self,
        *,
        action: Literal["restart", "upgrade"],
        target: str | None = None,
        source: str = "signal:/system",
        caller_type: str | None = None,
        llm: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Run host preflight on mypai-desktop-bridge and create a mandatory HIGH-RISK approval."""
        status_code, preflight = await self._desktop.system_preflight(action, target)
        if status_code >= 400 or not preflight.get("ok"):
            return status_code if status_code >= 400 else 400, {
                "ok": False,
                "error": str(preflight.get("error") or "Host preflight failed"),
                "preflight": preflight,
            }

        norm_target = str(preflight.get("target") or target or "mypai")
        summary = str(preflight.get("summary") or f"System {action}: {norm_target}")
        if not preflight.get("valid", True):
            summary = f"⚠️ PREFLIGHT VALIDATION FAILED\n{summary}"

        meta: dict[str, Any] = {
            "system_op": {
                "action": action,
                "target": norm_target,
                "preflight": preflight,
                "preflight_digest": preflight.get("preflight_digest"),
            }
        }
        if caller_type:
            meta["caller_type"] = caller_type
        if llm:
            meta["llm"] = llm

        approval = await self.route_approval(
            source=source,
            title=f"System {action}: {norm_target}",
            summary=summary,
            risk="high",
            mode="async",
            ttl_seconds=self._cfg.approval_default_ttl_seconds,
            metadata=meta,
        )
        return 202, {
            "ok": True,
            "action": action,
            "target": norm_target,
            "approval": approval,
            "preflight": preflight,
        }

    async def _dispatch_system_op_if_present(self, approval: dict[str, Any]) -> None:
        raw_meta = approval.get("metadata")
        meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        sys_op = meta.get("system_op")
        if not isinstance(sys_op, dict):
            return

        action = str(sys_op.get("action") or "").strip().lower()
        target = str(sys_op.get("target") or "").strip()
        ap_id = str(approval.get("id") or "")
        if ap_id and ap_id in self._dispatched_system_ops:
            return
        if ap_id:
            self._dispatched_system_ops.add(ap_id)
            if len(self._dispatched_system_ops) > 500:
                self._dispatched_system_ops.clear()

        if action == "restart":
            rc, res = await self._desktop.system_restart(target, approval_id=ap_id)
        elif action == "upgrade":
            expected_digest = str(sys_op.get("preflight_digest") or "").strip() or None
            rc, res = await self._desktop.system_upgrade(
                target,
                approval_id=ap_id,
                expected_digest=expected_digest,
            )
        else:
            log.warning("Ignoring unknown system_op action %r on approval %s", action, ap_id)
            return

        await self._log_event(
            "system_op_dispatched" if rc < 400 else "system_op_failed",
            source=str(approval.get("source") or "system-ops"),
            channel="desktop-bridge",
            summary=f"[system:{action}:{target}] approval={ap_id} http={rc}",
            payload={"action": action, "target": target, "approval_id": ap_id, "result": res},
        )
        if rc >= 400:
            err = res.get("error") or f"HTTP {rc}"
            await self._channel.send_message(
                f"❌ **System {action} failed to dispatch** · `{target}` ({err})",
                text_mode="styled",
            )

    async def on_approval_resolved(self, approval: dict[str, Any]) -> None:
        """Close any pinned desktop CRITICAL notification and execute approved system_op (idempotent)."""
        nid = approval.get("desktop_notification_id")
        if isinstance(nid, int) and nid > 0:
            await self._desktop.close_notification(nid)

        if str(approval.get("status") or "") != "approved":
            return

        await self._dispatch_system_op_if_present(approval)
