"""Unified Gateway Slash-Command Registry, Deterministic Dispatcher & Session Steer Engine.

Single source of truth for deterministic 0-LLM slash commands shared across:
- Signal (`src/mypai/gateway/inbound.py`)
- WebUI `#/chat` (`POST /ui/chat/turns` & `GET /ui/chat/commands`)
- TTY / API (`POST /v1/chat/turns` & `GET /v1/chat/commands`)

Also houses the shared target-validated, audit-logged session steer dispatcher used by
both `/steer <target> <msg>` and `POST /ui/sessions/steer`.
"""

from __future__ import annotations

import inspect
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from mypai.gateway.approvals import (
    dagu_run_url,
    format_approval_badge,
    format_approval_outcome,
)
from mypai.gateway.biofeedback import (
    BioFeedbackSnapshotReader,
    build_biofeedback_checkin_surface,
    format_bio_log_confirmation,
    parse_bio_shorthand,
    resolve_biofeedback_tool_path,
    spawn_biofeedback_checkin,
)
from mypai.gateway.board import BoardError, BoardService
from mypai.gateway.board_schemas import (
    BoardCardCreateRequest,
    BoardParkRequest,
    BoardPrivacyScope,
    BoardPromoteRequest,
    BoardRequestChangesRequest,
)
from mypai.gateway.chat_memory import STATE_KEY_FRICTION_CAPTURE
from mypai.gateway.config import GatewayConfig, RoutingMode, parse_idle_duration
from mypai.gateway.media import StagedAttachment
from mypai.gateway.mesh_client import OmpMeshPusher
from mypai.gateway.overview import compute_status_summary, format_status_ribbon
from mypai.gateway.schemas import SlashCommandSpec, SlashCommandSurface
from mypai.ids import (
    PREFIX_APPROVAL,
    format_ambiguous_handle_error,
    resolve_handle,
    short_handle,
)
from mypai.omp_mesh import probe_mesh_peers
from mypai.privacy import contains_private_path_cue

if TYPE_CHECKING:
    from mypai.gateway.context import GatewayContext
    from mypai.gateway.inbound import InboundRouter

log = logging.getLogger(__name__)

_SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_MAX_STEER_MESSAGE_CHARS = 4000
_VALID_ROUTING_MODES: frozenset[str] = frozenset({"auto", "desktop", "mobile", "dnd"})

# Commands requiring a verified Principal surface (Signal, WebUI cookie+CSRF, or token:desktop-bridge).
# Unverified agent Bearer tokens fail closed with HTTP 403.
_PRINCIPAL_PRIVILEGED_COMMANDS: frozenset[str] = frozenset(
    {
        "/ok",
        "/no",
        "/system",
        "/steer",
        "/run",
        "/mode",
        "/new",
        "/close",
        "/abort",
        "/queue",
        "/wish",
        "/bio",
    }
)
_BOARD_READONLY_SUBCOMMANDS: frozenset[str] = frozenset({"", "list", "status"})
_KEYCAP_DIGITS: tuple[str, ...] = ("1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣")

SLASH_COMMANDS: list[SlashCommandSpec] = [
    SlashCommandSpec(
        name="/help",
        aliases=[],
        usage="/help [cmd]",
        summary="Show categorized command overview or usage for a single command",
        category="general",
    ),
    SlashCommandSpec(
        name="/status",
        aliases=["/update"],
        usage="/status",
        summary="Show concise digest of waiting approvals, board gates, questions, unread notices & live status (alias: /update)",
        category="general",
    ),
    SlashCommandSpec(
        name="/wish",
        aliases=[],
        usage="/wish <note>",
        summary="File a UI wish into Work Board ideas (WK-*)",
        category="general",
    ),
    SlashCommandSpec(
        name="/hotkeys",
        aliases=["/keys"],
        usage="/hotkeys [filter]",
        summary="Show concise German QWERTZ global & WebUI keymap summary (opens searchable Hotkeys modal in WebUI)",
        category="general",
    ),
    SlashCommandSpec(
        name="/bio",
        aliases=[],
        usage="/bio [+2 b1 neck note | weight 78.4 fat 14.2 muscle 61.5]",
        summary="0-LLM BioFeedback & Bodyscale logger (shorthand -> body.jsonl; no args -> Signal poll / check-in)",
        category="general",
    ),
    SlashCommandSpec(
        name="/mode",
        aliases=["/dnd"],
        usage="/mode [auto|desktop|mobile|dnd [duration]]",
        summary="View or switch 4-mode routing (alias: /dnd [on|off|30m])",
        category="routing",
    ),
    SlashCommandSpec(
        name="/new",
        aliases=[],
        usage="/new",
        summary="Close active session cleanly and prepare a fresh principal-chat session",
        category="session",
    ),
    SlashCommandSpec(
        name="/close",
        aliases=[],
        usage="/close",
        summary="Retain summary, close active principal-chat session, and return to idle",
        category="session",
    ),
    SlashCommandSpec(
        name="/abort",
        aliases=["/stop"],
        usage="/abort",
        summary="Abort the currently running principal-chat turn",
        category="session",
    ),
    SlashCommandSpec(
        name="/queue",
        aliases=[],
        usage="/queue <msg>",
        summary="Queue a follow-up message to run after the active principal-chat turn",
        category="session",
    ),
    SlashCommandSpec(
        name="/friction",
        aliases=[],
        usage="/friction [on|off]",
        summary="Inspect or toggle session Friction & Issue capture into Work Board ideas",
        category="session",
    ),
    SlashCommandSpec(
        name="/approvals",
        aliases=[],
        usage="/approvals",
        summary="List open Principal approval requests",
        category="decisions",
    ),
    SlashCommandSpec(
        name="/ok",
        aliases=["/approve"],
        usage="/approve [id] [note]",
        summary="Step through waiting AP- & Work Board gates (0 args) or approve by ID (alias: /ok)",
        category="decisions",
    ),
    SlashCommandSpec(
        name="/no",
        aliases=["/deny"],
        usage="/no <id> [note]",
        summary="Deny a pending approval by short handle or AP-ID",
        category="decisions",
    ),
    SlashCommandSpec(
        name="/askme",
        aliases=[],
        usage="/askme",
        summary="Step through waiting Principal questions (AK-) one-by-one",
        category="decisions",
    ),
    SlashCommandSpec(
        name="/board",
        aliases=[],
        usage="/board [list|add|promote|ok|ship|changes|merge|verify|park|resume ...]",
        summary="Inspect or manage Work Board cards (including /board verify [card_id])",
        category="board",
    ),
    SlashCommandSpec(
        name="/ps",
        aliases=[],
        usage="/ps",
        summary="List live gateway sessions, omp mesh peers, and running workflows",
        category="agents",
    ),
    SlashCommandSpec(
        name="/steer",
        aliases=[],
        usage="/steer <target> <msg>",
        summary="Send live steer or follow-up into session:<name>, pid:<N>, or self",
        category="agents",
    ),
    SlashCommandSpec(
        name="/run",
        aliases=["/workflow", "/workflows"],
        usage="/run [dag] [args]",
        summary="List available Dagu workflows or trigger a workflow run",
        category="workflows",
    ),
    SlashCommandSpec(
        name="/system",
        aliases=[],
        usage="/system [upgrade [target]|restart <unit>]",
        summary="Request a HIGH-RISK approval-gated host upgrade or service restart",
        category="system",
    ),
]


def _build_lookup(specs: list[SlashCommandSpec]) -> dict[str, SlashCommandSpec]:
    lookup: dict[str, SlashCommandSpec] = {}
    for spec in specs:
        lookup[spec.name.lower()] = spec
        for alias in spec.aliases:
            lookup[alias.lower()] = spec
    return lookup


SLASH_COMMAND_LOOKUP: dict[str, SlashCommandSpec] = _build_lookup(SLASH_COMMANDS)

_CATEGORY_ORDER: tuple[str, ...] = (
    "general",
    "routing",
    "session",
    "decisions",
    "board",
    "agents",
    "workflows",
    "system",
)

_CATEGORY_LABELS: dict[str, str] = {
    "general": "General",
    "routing": "Routing & DND",
    "session": "Chat Session",
    "decisions": "Approvals",
    "board": "Work Board",
    "agents": "Agents & Steering",
    "workflows": "Workflows",
    "system": "System Ops (HIGH-RISK)",
}


def serialize_slash_commands() -> list[dict[str, Any]]:
    """Serialize the canonical slash-command registry for GET /{v1,ui}/chat/commands."""
    return [spec.model_dump(mode="json") for spec in SLASH_COMMANDS]


def match_slash_command(text: str) -> SlashCommandSpec | None:
    """Return the matching SlashCommandSpec if *text* begins with a known slash command."""
    cleaned = text.strip()
    if not cleaned.startswith("/"):
        return None
    token = cleaned.split(maxsplit=1)[0].lower()
    return SLASH_COMMAND_LOOKUP.get(token)


@dataclass(slots=True)
class SlashCommandResult:
    """Structured outcome of executing one deterministic Gateway slash command."""

    ok: bool
    command: str
    invoked_as: str
    args: str
    reply: str
    category: str = "general"
    surface: SlashCommandSurface = "ui"
    data: dict[str, Any] = field(default_factory=dict)
    deferred_to_chat: bool = False
    deferred_text: str | None = None
    suppress_signal_reply: bool = False
    forbidden: bool = False
    background_action: Callable[[], Awaitable[str]] | None = None

    def to_meta_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "invoked_as": self.invoked_as,
            "args": self.args,
            "category": self.category,
            "ok": self.ok,
        }


@dataclass(slots=True)
class SessionSteerOutcome:
    """Structured outcome for shared session/peer steering (POST /ui/sessions/steer & /steer)."""

    ok: bool
    status_code: int
    target: str
    mode: Literal["steer", "follow_up"]
    detail: str = ""
    error: str | None = None


@dataclass(slots=True)
class SlashCommandEnv:
    """Runtime dependencies decoupled from Signal InboundRouter and HTTP GatewayContext."""

    config: GatewayConfig | None
    db: Any
    approvals: Any
    asks: Any = None
    informs: Any = None
    chat: Any = None
    sessions: Any = None
    presence: Any = None
    routing: Any = None
    workflows: Any = None
    board: Any = None
    event_bus: Any = None
    biofeedback: Any = None
    surface: SlashCommandSurface = "ui"
    source_channel: str = "webui"
    principal_verified: bool = False
    mesh_peers_reader: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None
    mesh_pusher: Callable[[int, str], Awaitable[dict[str, Any] | None]] | None = None
    event_logger: Callable[[str], Awaitable[None]] | None = None

    @classmethod
    def from_gateway_context(
        cls,
        ctx: GatewayContext,
        *,
        surface: SlashCommandSurface,
        source_channel: str,
        principal_verified: bool = False,
        mesh_peers_reader: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
        mesh_pusher: Callable[[int, str], Awaitable[dict[str, Any] | None]] | None = None,
    ) -> SlashCommandEnv:
        return cls(
            config=ctx.config,
            db=ctx.db,
            approvals=ctx.approvals,
            asks=ctx.asks,
            informs=ctx.informs,
            chat=ctx.chat,
            sessions=ctx.sessions,
            presence=ctx.presence,
            routing=ctx.routing,
            workflows=ctx.workflows,
            board=ctx.board,
            event_bus=ctx.event_bus,
            biofeedback=ctx.biofeedback,
            surface=surface,
            source_channel=source_channel,
            principal_verified=principal_verified,
            mesh_peers_reader=mesh_peers_reader,
            mesh_pusher=mesh_pusher,
        )

    @classmethod
    def from_inbound_router(cls, router: InboundRouter) -> SlashCommandEnv:
        board = getattr(router, "_board", None)
        raw_reader = getattr(router, "_read_live_mesh_peers", None)
        raw_logger = getattr(router, "_log_system_event", None)
        return cls(
            config=getattr(router, "_cfg", None),
            db=getattr(router, "_db", None),
            approvals=getattr(router, "_approvals", None),
            asks=getattr(router, "_asks", None),
            informs=getattr(router, "_informs", None),
            chat=getattr(router, "_chat", None),
            sessions=getattr(router, "_sessions", None),
            presence=getattr(router, "_presence", None),
            routing=getattr(router, "_routing", None),
            workflows=getattr(router, "_workflows", None),
            board=board if isinstance(board, BoardService) else board,
            event_bus=getattr(router, "_event_bus", None),
            biofeedback=getattr(router, "_biofeedback", None),
            surface="signal",
            source_channel="signal",
            principal_verified=True,
            mesh_peers_reader=raw_reader if callable(raw_reader) else None,
            event_logger=raw_logger if callable(raw_logger) else None,
        )

    @property
    def dagu_base_url(self) -> str:
        if self.config is not None and getattr(self.config, "dagu_base_url", None):
            return str(self.config.dagu_base_url)
        return "http://127.0.0.1:22085/dagu"

    @property
    def ttl_seconds(self) -> int:
        if self.config is not None and getattr(self.config, "gateway_event_ttl_seconds", None):
            return int(self.config.gateway_event_ttl_seconds)
        return 14 * 86400

    async def read_mesh_peers(self) -> list[dict[str, Any]]:
        if self.mesh_peers_reader is not None:
            return await self.mesh_peers_reader()
        daemon_dir = (
            getattr(self.config, "omp_daemon_dir", None) if self.config is not None else None
        )
        return await probe_mesh_peers(daemon_dir, build_label=f"gateway-{self.surface}")

    async def push_mesh(self, to_pid: int, body: str) -> dict[str, Any] | None:
        if self.mesh_pusher is not None:
            return await self.mesh_pusher(to_pid, body)
        if self.config is None:
            return None
        pusher = OmpMeshPusher(
            self.config.omp_daemon_dir,
            sender_name=f"principal:{self.surface}",
            build_label=f"mypai-gateway-{self.surface}",
        )
        return await pusher.send_to_pid(to_pid, body=body, to_agent="Main", timeout_s=5.0)

    async def log_event(
        self,
        summary: str,
        *,
        event_kind: str = "slash_command",
        source: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        if self.db is not None and hasattr(self.db, "insert_gateway_event"):
            try:
                await self.db.insert_gateway_event(
                    event_kind=event_kind,
                    source=source or f"{self.surface}:cmd",
                    channel=self.source_channel,
                    summary=summary[:600],
                    payload=payload or {},
                    ttl_seconds=self.ttl_seconds,
                )
                return
            except Exception:
                log.debug("Could not persist %s gateway event", event_kind, exc_info=True)
        if self.event_logger is not None:
            try:
                await self.event_logger(summary)
            except Exception:
                log.debug("Could not invoke event_logger", exc_info=True)

    def publish_bus(self, topic: str, data: dict[str, Any]) -> None:
        if self.event_bus is not None and hasattr(self.event_bus, "publish"):
            try:
                self.event_bus.publish(topic, data)
            except Exception:
                log.debug("Could not publish %s event to bus", topic, exc_info=True)


async def _call_chat_interrupt(
    chat: Any,
    method_name: Literal["steer", "follow_up"],
    message: str,
    *,
    attachments: list[StagedAttachment] | None = None,
    source_channel: str = "messenger",
) -> bool:
    """Invoke chat.steer / chat.follow_up while supporting both full controllers and protocol stubs."""
    fn = getattr(chat, method_name)
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        sig = None
    kwargs: dict[str, Any] = {}
    if attachments is not None:
        kwargs["attachments"] = attachments
    if sig is not None and (
        "source_channel" in sig.parameters
        or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    ):
        kwargs["source_channel"] = source_channel
    return bool(await fn(message, **kwargs))


def _is_non_steerable_mesh_peer(peer: dict[str, Any]) -> bool:
    raw_state = peer.get("state")
    state = raw_state if isinstance(raw_state, dict) else {}
    title = str(peer.get("title") or state.get("title") or peer.get("name") or "").strip().lower()
    peer_type = str(peer.get("type") or "").strip().lower()
    harness = str(peer.get("harness") or "").strip().lower()
    if "antigravity" in title or title.startswith("agy:") or title == "agy":
        return True
    if peer_type == "interactive-gui" or harness in ("antigravity", "agy", "pulse"):
        return True
    return False


async def dispatch_session_steer(
    env: SlashCommandEnv,
    *,
    target: str,
    message: str,
    mode: Literal["steer", "follow_up"] = "steer",
    allow_self_alias: bool = False,
) -> SessionSteerOutcome:
    """Validate target against live steerable peers ONLY, dispatch steer/follow-up, and audit-log."""
    raw_target = target.strip()
    if not env.principal_verified:
        return SessionSteerOutcome(
            ok=False,
            status_code=403,
            target=raw_target,
            mode=mode,
            error="Session steering requires Principal verification",
        )
    clean_msg = message.strip()
    if not raw_target:
        return SessionSteerOutcome(
            ok=False,
            status_code=400,
            target="",
            mode=mode,
            error="target is required (expected session:<name> or pid:<N>)",
        )
    if not clean_msg:
        return SessionSteerOutcome(
            ok=False,
            status_code=400,
            target=raw_target,
            mode=mode,
            error="message must not be blank",
        )
    if len(clean_msg) > _MAX_STEER_MESSAGE_CHARS:
        return SessionSteerOutcome(
            ok=False,
            status_code=400,
            target=raw_target,
            mode=mode,
            error=f"message exceeds max length ({_MAX_STEER_MESSAGE_CHARS} chars)",
        )

    lower_target = raw_target.lower()
    if lower_target == "agy" or lower_target.startswith("agy:"):
        return SessionSteerOutcome(
            ok=False,
            status_code=400,
            target=raw_target,
            mode=mode,
            error="Antigravity (agy:*) peers are not steerable",
        )
    if lower_target in ("pulse", "dagu") or lower_target.startswith(("pulse:", "dagu:")):
        return SessionSteerOutcome(
            ok=False,
            status_code=400,
            target=raw_target,
            mode=mode,
            error=(
                f"Target {raw_target!r} is not steerable "
                "(only session:<name> and live omp pid:<N> peers support steering)"
            ),
        )

    chat_name = "principal-chat"
    if env.chat is not None and hasattr(env.chat, "status"):
        try:
            chat_st = env.chat.status()
            if isinstance(chat_st, dict) and chat_st.get("name"):
                chat_name = str(chat_st["name"])
        except Exception:
            pass

    if allow_self_alias and lower_target in ("self", "principal-chat", chat_name.lower()):
        raw_target = f"session:{chat_name}"

    sender_label = f"principal:{env.surface}"

    if raw_target.startswith("session:"):
        session_name = raw_target[len("session:") :].strip()
        if not _SESSION_NAME_RE.match(session_name):
            return SessionSteerOutcome(
                ok=False,
                status_code=400,
                target=raw_target,
                mode=mode,
                error=f"Invalid session target {raw_target!r}",
            )
        canonical = f"session:{session_name}"

        if env.sessions is not None:
            sess = env.sessions.get(session_name) if hasattr(env.sessions, "get") else None
            if sess is None:
                return SessionSteerOutcome(
                    ok=False,
                    status_code=404,
                    target=canonical,
                    mode=mode,
                    error=f"Unknown session {canonical!r}",
                )
            st = sess.status() if hasattr(sess, "status") else {}
            if st.get("enabled") is False or str(st.get("state") or "").lower() == "disabled":
                return SessionSteerOutcome(
                    ok=False,
                    status_code=400,
                    target=canonical,
                    mode=mode,
                    error=f"Session {canonical!r} is disabled",
                )
            if (
                env.chat is not None
                and sess is env.chat
                and getattr(env.chat, "is_active", False)
                and getattr(env.chat, "is_busy", False)
            ):
                delivered = await _call_chat_interrupt(
                    env.chat,
                    mode,
                    clean_msg,
                    source_channel=env.source_channel,
                )
                if not delivered:
                    return SessionSteerOutcome(
                        ok=False,
                        status_code=502,
                        target=canonical,
                        mode=mode,
                        error=f"Failed to inject {mode} into active {canonical}",
                    )
                detail = f"Injected {mode} into active {canonical}"
            else:
                try:
                    send_res = await env.sessions.send_session(
                        session_name,
                        message=clean_msg,
                        mode=mode,
                        wait_reply=False,
                        sender=sender_label,
                        principal_verified=True,
                    )
                except KeyError:
                    return SessionSteerOutcome(
                        ok=False,
                        status_code=404,
                        target=canonical,
                        mode=mode,
                        error=f"Unknown session {canonical!r}",
                    )
                except Exception as exc:
                    return SessionSteerOutcome(
                        ok=False,
                        status_code=502,
                        target=canonical,
                        mode=mode,
                        error=f"Failed to steer {canonical}: {exc}",
                    )
                dispatched = (
                    str(send_res.get("dispatched") or mode) if isinstance(send_res, dict) else mode
                )
                turn_id = send_res.get("turn_id") if isinstance(send_res, dict) else None
                detail = f"Dispatched {dispatched} to {canonical}" + (
                    f" (turn {turn_id})" if turn_id else ""
                )
        elif env.chat is not None and session_name == chat_name:
            if getattr(env.chat, "is_active", False) and getattr(env.chat, "is_busy", False):
                delivered = await _call_chat_interrupt(
                    env.chat,
                    mode,
                    clean_msg,
                    source_channel=env.source_channel,
                )
                if not delivered:
                    return SessionSteerOutcome(
                        ok=False,
                        status_code=502,
                        target=canonical,
                        mode=mode,
                        error=f"Failed to inject {mode} into active {canonical}",
                    )
                detail = f"Injected {mode} into active {canonical}"
            elif hasattr(env.chat, "send_message"):
                try:
                    send_res = await env.chat.send_message(
                        clean_msg,
                        mode=mode,
                        wait_reply=False,
                        sender=sender_label,
                    )
                    turn_id = send_res.get("turn_id") if isinstance(send_res, dict) else None
                    detail = f"Dispatched {mode} to {canonical}" + (
                        f" (turn {turn_id})" if turn_id else ""
                    )
                except Exception as exc:
                    return SessionSteerOutcome(
                        ok=False,
                        status_code=502,
                        target=canonical,
                        mode=mode,
                        error=f"Failed to steer {canonical}: {exc}",
                    )
            else:
                return SessionSteerOutcome(
                    ok=False,
                    status_code=409,
                    target=canonical,
                    mode=mode,
                    error=f"Session {canonical!r} is currently idle (no active turn to {mode})",
                )
        else:
            return SessionSteerOutcome(
                ok=False,
                status_code=404,
                target=canonical,
                mode=mode,
                error=f"Unknown session {canonical!r}",
            )

        await env.log_event(
            f"[{env.surface}:steer] {mode} -> {canonical}: {clean_msg[:200]}",
            event_kind="session_steer",
            source=f"{env.surface}:steer",
            payload={
                "target": canonical,
                "mode": mode,
                "surface": env.surface,
                "message_len": len(clean_msg),
                "detail": detail,
            },
        )
        env.publish_bus(
            "sessions",
            {"action": "steer", "target": canonical, "mode": mode, "surface": env.surface},
        )
        return SessionSteerOutcome(
            ok=True,
            status_code=200,
            target=canonical,
            mode=mode,
            detail=detail,
        )

    if raw_target.startswith("pid:"):
        pid_raw = raw_target[len("pid:") :].strip()
        if not pid_raw.isdigit() or int(pid_raw) <= 0:
            return SessionSteerOutcome(
                ok=False,
                status_code=400,
                target=raw_target,
                mode=mode,
                error=f"Invalid pid target {raw_target!r} (expected pid:<positive-integer>)",
            )
        pid = int(pid_raw)
        canonical = f"pid:{pid}"
        mesh_peers = await env.read_mesh_peers()
        matched_peer = next(
            (p for p in mesh_peers if isinstance(p, dict) and p.get("pid") == pid),
            None,
        )
        if matched_peer is None:
            return SessionSteerOutcome(
                ok=False,
                status_code=404,
                target=canonical,
                mode=mode,
                error=f"Live omp peer {canonical!r} not found",
            )
        if _is_non_steerable_mesh_peer(matched_peer):
            return SessionSteerOutcome(
                ok=False,
                status_code=400,
                target=canonical,
                mode=mode,
                error=f"Peer {canonical!r} is not a steerable omp terminal",
            )
        wire_body = f"[Principal {mode} via {env.surface}]\n{clean_msg}"
        receipt = await env.push_mesh(pid, wire_body)
        if receipt is None:
            return SessionSteerOutcome(
                ok=False,
                status_code=502,
                target=canonical,
                mode=mode,
                error=f"Could not deliver {mode} to {canonical} (daemon.sock unreachable or timed out)",
            )
        outcome_str = str(receipt.get("outcome") or "delivered").strip().lower()
        if outcome_str in ("not_found", "unknown_peer", "missing"):
            return SessionSteerOutcome(
                ok=False,
                status_code=404,
                target=canonical,
                mode=mode,
                error=f"Peer {canonical!r} disconnected before delivery",
            )
        if outcome_str in ("error", "failed", "rejected"):
            return SessionSteerOutcome(
                ok=False,
                status_code=502,
                target=canonical,
                mode=mode,
                error=f"Peer {canonical!r} rejected {mode}: {receipt.get('error') or outcome_str}",
            )

        detail = f"Delivered {mode} to omp peer {canonical} ({outcome_str})"
        await env.log_event(
            f"[{env.surface}:steer] {mode} -> {canonical}: {clean_msg[:200]}",
            event_kind="session_steer",
            source=f"{env.surface}:steer",
            payload={
                "target": canonical,
                "mode": mode,
                "surface": env.surface,
                "message_len": len(clean_msg),
                "receipt": receipt,
                "detail": detail,
            },
        )
        env.publish_bus(
            "sessions",
            {"action": "steer", "target": canonical, "mode": mode, "surface": env.surface},
        )
        return SessionSteerOutcome(
            ok=True,
            status_code=200,
            target=canonical,
            mode=mode,
            detail=detail,
        )

    return SessionSteerOutcome(
        ok=False,
        status_code=400,
        target=raw_target,
        mode=mode,
        error=f"Invalid steer target {raw_target!r} (expected session:<name> or pid:<N>)",
    )


def _cmd_help(env: SlashCommandEnv, *, invoked_as: str, arg1: str) -> SlashCommandResult:
    query = arg1.strip().lower()
    if query:
        lookup_key = query if query.startswith("/") else f"/{query}"
        spec = SLASH_COMMAND_LOOKUP.get(lookup_key)
        if spec is None:
            return SlashCommandResult(
                ok=False,
                command="/help",
                invoked_as=invoked_as,
                args=arg1.strip(),
                category="general",
                surface=env.surface,
                reply=f"⚠️ **Unknown command** `{lookup_key}` · run `/help` to list all commands.",
            )
        lines = [f"ℹ️ **{spec.name}** — {spec.summary}", f"• **Usage:** `{spec.usage}`"]
        if spec.aliases:
            alias_str = ", ".join(f"`{a}`" for a in spec.aliases)
            lines.append(f"• **Aliases:** {alias_str}")
        lines.append(f"• **Category:** {_CATEGORY_LABELS.get(spec.category, spec.category)}")
        lines.append(f"• **Surfaces:** {', '.join(spec.surfaces)}")
        return SlashCommandResult(
            ok=True,
            command="/help",
            invoked_as=invoked_as,
            args=arg1.strip(),
            category="general",
            surface=env.surface,
            reply="\n".join(lines),
            data={"spec": spec.model_dump(mode="json")},
        )

    by_cat: dict[str, list[SlashCommandSpec]] = {}
    for spec in SLASH_COMMANDS:
        by_cat.setdefault(spec.category, []).append(spec)

    lines = ["📖 **MyPAI Slash Commands**"]
    for cat in _CATEGORY_ORDER:
        specs = by_cat.get(cat)
        if not specs:
            continue
        lines.append(f"\n**{_CATEGORY_LABELS.get(cat, cat)}**")
        for spec in specs:
            alias_note = (
                f" *(aliases: {', '.join(f'`{a}`' for a in spec.aliases)})*" if spec.aliases else ""
            )
            lines.append(f"• `{spec.usage}` — {spec.summary}{alias_note}")
    lines.append("\n*Tip: run `/help <cmd>` for details on any command.*")
    return SlashCommandResult(
        ok=True,
        command="/help",
        invoked_as=invoked_as,
        args="",
        category="general",
        surface=env.surface,
        reply="\n".join(lines),
    )


async def _cmd_status(env: SlashCommandEnv, *, invoked_as: str) -> SlashCommandResult:
    if env.approvals is None:
        open_approvals: list[dict[str, Any]] = []
    elif hasattr(env.approvals, "list_open_approvals"):
        open_approvals = await env.approvals.list_open_approvals()
    else:
        open_approvals = await env.approvals.list_active_pending()

    open_asks: list[dict[str, Any]] = []
    if env.asks is not None and hasattr(env.asks, "list_open_asks"):
        open_asks = await env.asks.list_open_asks()

    unread_informs: list[dict[str, Any]] = []
    if env.informs is not None and hasattr(env.informs, "list_informs"):
        all_unread = await env.informs.list_informs(unread_only=True, limit=50)
        unread_informs = [it for it in all_unread if it.get("delivery_status") != "suppressed"]

    chat_st = (
        env.chat.status()
        if env.chat is not None
        else {"state": "unconfigured", "active": False, "busy": False}
    )
    active_wf: list[dict[str, Any]] = (
        await env.workflows.active_runs()
        if env.workflows is not None and hasattr(env.workflows, "active_runs")
        else []
    )
    mesh_peers = await env.read_mesh_peers()

    session_statuses = (
        env.sessions.status()
        if env.sessions is not None
        else ([chat_st] if env.chat is not None else [])
    )
    seen_pids: set[int] = set()
    agent_rows: list[dict[str, Any]] = []
    for s in session_statuses:
        pid = s.get("pid")
        if isinstance(pid, int):
            seen_pids.add(pid)
        agent_rows.append(
            {
                "type": "headless-harness",
                "status": str(s.get("state") or "idle").lower(),
                "busy": bool(s.get("busy")),
            }
        )
    dedup_mesh: list[dict[str, Any]] = []
    for p in mesh_peers:
        pid = p.get("pid")
        if isinstance(pid, int) and pid in seen_pids:
            continue
        dedup_mesh.append(p)
        p_status = str(p.get("status") or "active").lower()
        agent_rows.append(
            {
                "type": "interactive-terminal",
                "status": p_status,
                "busy": p_status in ("running", "busy", "working"),
            }
        )

    status_summary = compute_status_summary(
        agents=agent_rows,
        running_workflows=len(active_wf),
        unread_informs=len(unread_informs),
        open_approvals=len(open_approvals),
        open_asks=len(open_asks),
    )
    ribbon = format_status_ribbon(status_summary)

    state_str = str(chat_st.get("state", "IDLE")).lower()
    lifecycle_str = str(chat_st.get("lifecycle") or chat_st.get("phase") or "ready")
    chat_detail = (
        f"`{state_str}`"
        if lifecycle_str.lower() == state_str
        else f"`{state_str}` ({lifecycle_str})"
    )
    if chat_st.get("active"):
        turns = chat_st.get("turn_count", 0)
        idle_rem = chat_st.get("idle_remaining_s")
        idle_min = (
            f", {int(round(float(idle_rem) / 60.0))}m idle left" if idle_rem is not None else ""
        )
        chat_detail = f"`{state_str}` · {turns} turns{idle_min}"

    sections = [ribbon]
    bullets = [f"• **Chat:** {chat_detail}"]
    if env.presence is not None and hasattr(env.presence, "snapshot"):
        snap = env.presence.snapshot()
        mode_val = snap.get("routing_mode") or "auto"
        target_val = snap.get("interactive_target") or snap.get("preferred_channel") or "auto"
        dnd_flag = " (DND active)" if snap.get("manual_dnd") or snap.get("burst_dnd") else ""
        bullets.append(f"• **Routing:** `{mode_val}` → `{target_val}`{dnd_flag}")
    if env.sessions is not None:
        extra_sessions = [s for s in session_statuses if s.get("name") != chat_st.get("name")]
        if extra_sessions:
            summary_parts = [
                f"`{s['name']}` ({str(s.get('state', 'IDLE')).lower()}, {s.get('start', 'on_demand')})"
                for s in extra_sessions[:6]
            ]
            bullets.append(f"• **Sessions:** {', '.join(summary_parts)}")
    if open_approvals:
        bullets.append(f"• **Approvals:** {len(open_approvals)}")
        for ap in open_approvals[:5]:
            bullets.append(f"  • `{format_approval_badge(ap)}` {ap['title']}")
    board_gates: list[dict[str, Any]] = []
    if env.board is not None and hasattr(env.board, "board_summary"):
        try:
            b_sum = await env.board.board_summary()
            for c in b_sum.get("cards") or []:
                if c.get("needs_plan_approval"):
                    board_gates.append({"gate": "PLAN REVIEW", **c})
                elif c.get("status") == "review":
                    board_gates.append({"gate": "VERIFY REVIEW", **c})
        except Exception:
            pass
    if board_gates:
        bullets.append(f"• **Board Gates:** {len(board_gates)}")
        for g in board_gates[:5]:
            bullets.append(
                f"  • `{g.get('short_id') or short_handle(str(g.get('id', '')))}` "
                f"[{g['gate']}] {g.get('title', '')}"
            )
    if open_asks:
        bullets.append(f"• **Questions:** {len(open_asks)}")
        for ak in open_asks[:5]:
            bullets.append(
                f"  • `{short_handle(str(ak['id']))}` {str(ak.get('question', ''))[:100]}"
            )
    if unread_informs:
        bullets.append(f"• **Unread Notices:** {len(unread_informs)}")
        for inf in unread_informs[:5]:
            headline = str(inf.get("title") or inf.get("body") or "").strip().splitlines()[0][:90]
            bullets.append(f"  • `{short_handle(str(inf['id']))}` {headline}")
    if active_wf:
        bullets.append(f"• **Active workflows:** {len(active_wf)}")
        for run in active_wf[:5]:
            bullets.append(f"  • `{run['name']}` ({run['status']}) `{run['dagRunId'][:8]}`")
    if dedup_mesh:
        peer_names = ", ".join(str(p.get("title") or p.get("pid") or "?") for p in dedup_mesh[:5])
        bullets.append(f"• **Mesh peers:** {len(dedup_mesh)} ({peer_names})")
    bullets.append(f"• **Dagu UI:** {env.dagu_base_url.rstrip('/')}/")
    sections.append("\n".join(bullets))
    status_msg = "\n\n".join(sections)

    actor_label = "Principal" if env.principal_verified else "API caller"
    await env.log_event(f"{actor_label} ran `{invoked_as}` -> {ribbon}")
    return SlashCommandResult(
        ok=True,
        command="/status",
        invoked_as=invoked_as,
        args="",
        category="general",
        surface=env.surface,
        reply=status_msg,
        data={
            "summary": status_summary,
            "approvals_count": len(open_approvals),
            "board_gates_count": len(board_gates),
            "asks_count": len(open_asks),
            "unread_informs_count": len(unread_informs),
        },
    )


async def _cmd_mode_or_dnd(
    env: SlashCommandEnv,
    *,
    text: str,
    invoked_as: str,
    arg1: str,
    rest: str,
) -> SlashCommandResult:
    raw_args = f"{arg1} {rest}".strip()
    if env.presence is None:
        return SlashCommandResult(
            ok=False,
            command="/mode",
            invoked_as=invoked_as,
            args=raw_args,
            category="routing",
            surface=env.surface,
            reply="⚠️ **Presence** is not configured on this gateway.",
        )

    if invoked_as == "/dnd":
        arg = arg1.strip().lower()
        if not arg or arg == "status":
            snap = env.presence.snapshot()
            parts_lbl: list[str] = []
            if snap.get("manual_dnd"):
                until_s = (
                    f" until `{snap['manual_dnd_until']}`" if snap.get("manual_dnd_until") else ""
                )
                parts_lbl.append(f"manual ON{until_s}")
            if snap.get("burst_dnd"):
                b_until = (
                    f" until `{snap['burst_dnd_until']}`" if snap.get("burst_dnd_until") else ""
                )
                parts_lbl.append(f"burst auto-DND ON{b_until}")
            state_lbl = ", ".join(parts_lbl) if parts_lbl else "`OFF`"
            mode_val = snap.get("routing_mode") or "auto"
            return SlashCommandResult(
                ok=True,
                command="/mode",
                invoked_as=invoked_as,
                args=raw_args,
                category="routing",
                surface=env.surface,
                reply=(
                    f"🌙 **DND** · {state_lbl} · mode `{mode_val}` · "
                    f"route → `{snap['interactive_target']}`"
                ),
                data={"presence": snap},
            )
        if arg in ("off", "0", "false", "no"):
            snap = env.presence.set_manual_dnd(False)
            env.publish_bus("presence", snap)
            await env.log_event(f"Principal ran `{text}` -> DND off (mode=auto)")
            return SlashCommandResult(
                ok=True,
                command="/mode",
                invoked_as=invoked_as,
                args=raw_args,
                category="routing",
                surface=env.surface,
                reply="🔔 **DND disabled** · routing active (`auto`).",
                data={"presence": snap},
            )
        dur_s: float | None = None
        if arg not in ("on", "1", "true", "yes"):
            try:
                dur_s = parse_idle_duration(arg)
            except ValueError:
                return SlashCommandResult(
                    ok=False,
                    command="/mode",
                    invoked_as=invoked_as,
                    args=raw_args,
                    category="routing",
                    surface=env.surface,
                    reply="⚠️ **Usage** · `/dnd [on|off|30m|2h|status]`",
                )
        snap = env.presence.set_manual_dnd(True, duration_seconds=dur_s)
        env.publish_bus("presence", snap)
        suffix = f" for `{arg}`" if dur_s is not None else ""
        await env.log_event(
            f"Principal ran `{text}` -> DND on ({snap.get('manual_dnd_until')})",
            payload={"mode": "dnd", "duration_seconds": dur_s},
        )
        return SlashCommandResult(
            ok=True,
            command="/mode",
            invoked_as=invoked_as,
            args=raw_args,
            category="routing",
            surface=env.surface,
            reply=f"🌙 **DND enabled**{suffix} · non-urgent alerts held quietly in Attention Queue.",
            data={"presence": snap},
        )

    # Canonical /mode [auto|desktop|mobile|dnd [duration]]
    sub = arg1.strip().lower()
    if not sub or sub == "status":
        snap = env.presence.snapshot()
        mode_val = snap.get("routing_mode") or "auto"
        target_val = snap.get("interactive_target") or snap.get("preferred_channel") or "auto"
        extra_bits: list[str] = []
        if snap.get("manual_dnd_until"):
            extra_bits.append(f"until `{snap['manual_dnd_until']}`")
        if snap.get("in_silent_hours"):
            extra_bits.append("silent hours")
        if snap.get("in_meeting"):
            extra_bits.append("in meeting")
        extra_str = f" ({', '.join(extra_bits)})" if extra_bits else ""
        return SlashCommandResult(
            ok=True,
            command="/mode",
            invoked_as=invoked_as,
            args=raw_args,
            category="routing",
            surface=env.surface,
            reply=f"🧭 **Routing Mode** · `{mode_val}`{extra_str} · route → `{target_val}`",
            data={"presence": snap},
        )

    if sub not in _VALID_ROUTING_MODES:
        return SlashCommandResult(
            ok=False,
            command="/mode",
            invoked_as=invoked_as,
            args=raw_args,
            category="routing",
            surface=env.surface,
            reply="⚠️ **Usage** · `/mode [auto|desktop|mobile|dnd [duration]]`",
        )

    dur_s = None
    dur_arg = rest.strip()
    if dur_arg:
        if sub != "dnd":
            return SlashCommandResult(
                ok=False,
                command="/mode",
                invoked_as=invoked_as,
                args=raw_args,
                category="routing",
                surface=env.surface,
                reply="⚠️ **Usage** · duration is only valid with `/mode dnd <duration>` (e.g. `30m`, `2h`).",
            )
        try:
            dur_s = parse_idle_duration(dur_arg)
        except ValueError:
            return SlashCommandResult(
                ok=False,
                command="/mode",
                invoked_as=invoked_as,
                args=raw_args,
                category="routing",
                surface=env.surface,
                reply="⚠️ **Usage** · `/mode dnd [30m|2h]`",
            )

    mode_typed: RoutingMode = (
        "desktop"
        if sub == "desktop"
        else "mobile"
        if sub == "mobile"
        else "dnd"
        if sub == "dnd"
        else "auto"
    )
    snap = env.presence.set_routing_mode(mode_typed, duration_seconds=dur_s)
    env.publish_bus("presence", snap)
    suffix = f" for `{dur_arg}`" if dur_s is not None else ""
    await env.log_event(
        f"Principal ran `{text}` -> routing mode={mode_typed}",
        payload={"mode": mode_typed, "duration_seconds": dur_s},
    )
    return SlashCommandResult(
        ok=True,
        command="/mode",
        invoked_as=invoked_as,
        args=raw_args,
        category="routing",
        surface=env.surface,
        reply=(
            f"🧭 **Routing Mode** · switched to `{mode_typed}`{suffix} · "
            f"route → `{snap['interactive_target']}`"
        ),
        data={"presence": snap},
    )


async def _cmd_abort(env: SlashCommandEnv, *, invoked_as: str) -> SlashCommandResult:
    if env.chat is None:
        return SlashCommandResult(
            ok=False,
            command="/abort",
            invoked_as=invoked_as,
            args="",
            category="session",
            surface=env.surface,
            reply="ℹ️ **Unconfigured** · no primary chat session in gateway.yml.",
        )
    aborted = await env.chat.abort()
    msg = (
        "🛑 **Aborted** active LifeOS turn."
        if aborted
        else "ℹ️ **Idle** · no active LifeOS turn to abort."
    )
    await env.log_event(f"Principal ran `{invoked_as}` -> {msg}")
    return SlashCommandResult(
        ok=True,
        command="/abort",
        invoked_as=invoked_as,
        args="",
        category="session",
        surface=env.surface,
        reply=msg,
        data={"aborted": bool(aborted)},
    )


async def _cmd_close(env: SlashCommandEnv, *, invoked_as: str) -> SlashCommandResult:
    if env.chat is None:
        return SlashCommandResult(
            ok=False,
            command="/close",
            invoked_as=invoked_as,
            args="",
            category="session",
            surface=env.surface,
            reply="ℹ️ **Unconfigured** · no primary chat session in gateway.yml.",
        )
    chat_ctrl = env.chat

    async def _run_close() -> str:
        if getattr(chat_ctrl, "is_busy", False):
            await chat_ctrl.abort()
        res = await chat_ctrl.close_session(reason="slash-close")
        msg = (
            "💤 **Closed** LifeOS session."
            if res.get("closed")
            else "ℹ️ **Idle** · no active LifeOS session."
        )
        await env.log_event(f"Principal ran `/close` -> {msg}")
        return msg

    if env.surface == "signal" and (
        getattr(chat_ctrl, "is_active", False) or getattr(chat_ctrl, "is_busy", False)
    ):
        return SlashCommandResult(
            ok=True,
            command="/close",
            invoked_as=invoked_as,
            args="",
            category="session",
            surface=env.surface,
            reply="",
            background_action=_run_close,
        )

    msg = await _run_close()
    return SlashCommandResult(
        ok=True,
        command="/close",
        invoked_as=invoked_as,
        args="",
        category="session",
        surface=env.surface,
        reply=msg,
    )


async def _cmd_new(env: SlashCommandEnv, *, invoked_as: str) -> SlashCommandResult:
    if env.chat is None:
        return SlashCommandResult(
            ok=False,
            command="/new",
            invoked_as=invoked_as,
            args="",
            category="session",
            surface=env.surface,
            reply="ℹ️ **Unconfigured** · no primary chat session in gateway.yml.",
        )
    chat_ctrl = env.chat

    async def _run_new() -> str:
        if getattr(chat_ctrl, "is_busy", False):
            await chat_ctrl.abort()
        await chat_ctrl.reset_session()
        msg = "💎 **Ready** for a fresh LifeOS session."
        await env.log_event("Principal ran `/new` -> started fresh LifeOS session.")
        return msg

    if env.surface == "signal" and (
        getattr(chat_ctrl, "is_active", False) or getattr(chat_ctrl, "is_busy", False)
    ):
        return SlashCommandResult(
            ok=True,
            command="/new",
            invoked_as=invoked_as,
            args="",
            category="session",
            surface=env.surface,
            reply="",
            background_action=_run_new,
        )

    msg = await _run_new()
    return SlashCommandResult(
        ok=True,
        command="/new",
        invoked_as=invoked_as,
        args="",
        category="session",
        surface=env.surface,
        reply=msg,
    )


async def _cmd_queue(
    env: SlashCommandEnv,
    *,
    invoked_as: str,
    queued_text: str,
    attachments: list[StagedAttachment],
) -> SlashCommandResult:
    if not queued_text and not attachments:
        return SlashCommandResult(
            ok=False,
            command="/queue",
            invoked_as=invoked_as,
            args="",
            category="session",
            surface=env.surface,
            reply="⚠️ **Usage** · `/queue <message>`",
        )
    if (
        env.chat is not None
        and getattr(env.chat, "is_active", False)
        and getattr(env.chat, "is_busy", False)
    ):
        if await _call_chat_interrupt(
            env.chat,
            "follow_up",
            queued_text,
            attachments=attachments or None,
            source_channel=env.source_channel,
        ):
            return SlashCommandResult(
                ok=True,
                command="/queue",
                invoked_as=invoked_as,
                args=queued_text,
                category="session",
                surface=env.surface,
                reply="📥 **Queued** follow-up message.",
                data={"queued": True},
            )
    return SlashCommandResult(
        ok=True,
        command="/queue",
        invoked_as=invoked_as,
        args=queued_text,
        category="session",
        surface=env.surface,
        reply="",
        deferred_to_chat=True,
        deferred_text=queued_text,
    )


async def _cmd_approvals(env: SlashCommandEnv, *, invoked_as: str) -> SlashCommandResult:
    if env.approvals is None:
        return SlashCommandResult(
            ok=False,
            command="/approvals",
            invoked_as=invoked_as,
            args="",
            category="decisions",
            surface=env.surface,
            reply="⚠️ **Approvals** service is not configured on this gateway.",
        )
    items = (
        await env.approvals.list_open_approvals()
        if hasattr(env.approvals, "list_open_approvals")
        else await env.approvals.list_active_pending()
    )
    if not items:
        return SlashCommandResult(
            ok=True,
            command="/approvals",
            invoked_as=invoked_as,
            args="",
            category="decisions",
            surface=env.surface,
            reply="✅ **Approvals** · none pending.",
            data={"count": 0},
        )
    lines = [f"📋 **Open Approvals** · {len(items)}"]
    for ap in items[:10]:
        st_tag = "🔴" if ap.get("risk") == "high" else "🟡"
        lines.append(f"• {st_tag} `{format_approval_badge(ap)}` {ap['title']} ({ap.get('status')})")
    return SlashCommandResult(
        ok=True,
        command="/approvals",
        invoked_as=invoked_as,
        args="",
        category="decisions",
        surface=env.surface,
        reply="\n".join(lines),
        data={"count": len(items)},
    )


def format_approval_stepper_card(
    item: dict[str, Any],
    *,
    index: int,
    total: int,
    dagu_base_url: str = "http://127.0.0.1:22085/dagu",
) -> str:
    """Format one card for the 0-arg ``/approve`` interactive stepper."""
    step_tag = f"[{index + 1}/{total}]"
    kind = str(item.get("stepper_kind") or "approval")
    if kind in ("board_plan", "board_review"):
        card = item["card"]
        short_id = str(card.get("short_id") or short_handle(str(card.get("id") or "")))
        gate_badge = "PLAN REVIEW" if kind == "board_plan" else "VERIFY REVIEW"
        dot = "🟣" if kind == "board_plan" else "🔵"
        lines = [f"{dot} **{step_tag} {short_id} · {gate_badge}** — {card.get('title', '')}"]
        summary = str(card.get("plan_summary") or card.get("description") or "").strip()
        if summary:
            lines.append(summary[:320])
        meta_bits = [f"Scope: `{card.get('privacy_scope', 'private_required')}`"]
        if card.get("risk_level"):
            meta_bits.append(f"Risk: `{card['risk_level']}`")
        lines.append(" · ".join(meta_bits))
        lines.append("*React 👍 Approve/Ship · 👎 Changes · 🔍 Plan/Diff · ⏸️ Park · ⏭️ Skip*")
        return "\n\n".join(lines)

    ap = item["approval"]
    is_high = ap.get("risk") == "high"
    dot = "🔴" if is_high else "🟡"
    badge = format_approval_badge(ap)
    lines = [f"{dot} **{step_tag} {badge}** {ap.get('title', '')}"]
    summary = str(ap.get("summary") or "").strip()
    if summary:
        lines.append(summary[:360])
    meta_bits = [f"Source: `{ap.get('source', 'api')}`"]
    run_url = dagu_run_url(ap.get("callback_url"), dagu_base_url)
    if run_url:
        meta_bits.append(run_url)
    lines.append(" · ".join(meta_bits))
    lines.append("*React 👍 Approve · 👎 Deny · 🔍 Details · ⏭️ Skip*")
    return "\n\n".join(lines)


def format_ask_stepper_card(
    ask: dict[str, Any],
    *,
    index: int,
    total: int,
) -> str:
    """Format one waiting ``AK-`` question (or first focused A2UI field) for ``/askme``."""
    step_tag = f"[{index + 1}/{total}]"
    badge = short_handle(str(ask.get("id") or ""))
    question = str(ask.get("question") or "").strip()
    options: list[str] = list(ask.get("options") or [])
    allow_multiple = bool(ask.get("allow_multiple"))
    surface = ask.get("ui_surface")

    lines = [f"❓ **{step_tag} {badge}** · {question}"]

    if options:
        opt_lines: list[str] = []
        for idx, opt in enumerate(options[:9]):
            keycap = _KEYCAP_DIGITS[idx] if idx < len(_KEYCAP_DIGITS) else f"{idx + 1}."
            opt_lines.append(f"{keycap} {opt}")
        lines.append("\n".join(opt_lines))
        if allow_multiple:
            lines.append('*Swipe-reply "1,2 <optional note>" to select, or react ⏭️ to skip*')
        else:
            lines.append(
                '*React 1️⃣–4️⃣ to pick, swipe-reply "1 <note>" with a note, or react ⏭️ to skip*'
            )
    elif isinstance(surface, dict) and isinstance(surface.get("components"), list):
        controls = [
            c
            for c in surface["components"]
            if isinstance(c, dict)
            and c.get("type") in ("choice_group", "text_input", "toggle", "slider")
        ]
        if controls:
            first_ctrl = controls[0]
            label = str(first_ctrl.get("label") or first_ctrl.get("id") or "Input")
            lines.append(f"**Field 1/{len(controls)}:** {label}")
            raw_opts = first_ctrl.get("options")
            if isinstance(raw_opts, list) and raw_opts:
                opt_lines = []
                for idx, opt in enumerate(raw_opts[:6]):
                    lbl = (
                        opt.get("label", opt.get("value", ""))
                        if isinstance(opt, dict)
                        else str(opt)
                    )
                    keycap = _KEYCAP_DIGITS[idx] if idx < len(_KEYCAP_DIGITS) else f"{idx + 1}."
                    opt_lines.append(f"{keycap} {lbl}")
                lines.append("\n".join(opt_lines))
        lines.append("*Swipe-reply with your answer, open WebUI form overlay, or react ⏭️ to skip*")
    else:
        lines.append("*Swipe-reply with your answer or react ⏭️ to skip*")

    return "\n\n".join(lines)


async def collect_pending_approval_stepper_items(env: SlashCommandEnv) -> list[dict[str, Any]]:
    """Collect all waiting ``AP-`` approvals plus Work Board ``plan_review`` & ``ship_review`` gates."""
    queue: list[dict[str, Any]] = []
    if env.approvals is not None:
        open_aps = (
            await env.approvals.list_open_approvals()
            if hasattr(env.approvals, "list_open_approvals")
            else await env.approvals.list_active_pending()
        )
        for ap in open_aps:
            queue.append(
                {
                    "stepper_kind": "approval",
                    "target_kind": "approval",
                    "target_id": str(ap["id"]),
                    "approval": ap,
                }
            )
    if env.board is not None and hasattr(env.board, "board_summary"):
        try:
            summary = await env.board.board_summary()
            for card in summary.get("cards") or []:
                if card.get("needs_plan_approval"):
                    queue.append(
                        {
                            "stepper_kind": "board_plan",
                            "target_kind": "board_card",
                            "target_id": str(card["id"]),
                            "card": card,
                        }
                    )
                elif card.get("status") == "review":
                    queue.append(
                        {
                            "stepper_kind": "board_review",
                            "target_kind": "board_card",
                            "target_id": str(card["id"]),
                            "card": card,
                        }
                    )
        except Exception:
            log.debug("Could not collect board gates for /approve stepper", exc_info=True)
    return queue


async def _cmd_askme(env: SlashCommandEnv, *, invoked_as: str) -> SlashCommandResult:
    if env.asks is None:
        return SlashCommandResult(
            ok=False,
            command="/askme",
            invoked_as=invoked_as,
            args="",
            category="decisions",
            surface=env.surface,
            reply="⚠️ **Questions** service is not configured on this gateway.",
        )
    open_asks = (
        await env.asks.list_open_asks()
        if hasattr(env.asks, "list_open_asks")
        else await env.asks.list_asks(status="pending")
    )
    if not open_asks:
        return SlashCommandResult(
            ok=True,
            command="/askme",
            invoked_as=invoked_as,
            args="",
            category="decisions",
            surface=env.surface,
            reply="✅ **Questions** · none waiting.",
            data={"stepper": "askme", "count": 0, "queue": []},
        )
    first = open_asks[0]
    card_text = format_ask_stepper_card(first, index=0, total=len(open_asks))
    return SlashCommandResult(
        ok=True,
        command="/askme",
        invoked_as=invoked_as,
        args="",
        category="decisions",
        surface=env.surface,
        reply=card_text,
        data={
            "stepper": "askme",
            "index": 0,
            "count": len(open_asks),
            "target_kind": "ask",
            "target_id": str(first["id"]),
            "ask": first,
            "queue": [
                {"stepper_kind": "ask", "target_kind": "ask", "target_id": str(a["id"]), "ask": a}
                for a in open_asks
            ],
        },
    )


async def _cmd_wish(env: SlashCommandEnv, *, invoked_as: str, raw_args: str) -> SlashCommandResult:
    note = raw_args.strip()
    if not note:
        return SlashCommandResult(
            ok=False,
            command="/wish",
            invoked_as=invoked_as,
            args="",
            category="general",
            surface=env.surface,
            reply="⚠️ **Usage** · `/wish <note>` (files a `WK-` UI wish into Work Board `ideas`)",
        )
    if contains_private_path_cue(note):
        return SlashCommandResult(
            ok=False,
            command="/wish",
            invoked_as=invoked_as,
            args=note,
            category="general",
            surface=env.surface,
            reply="🔒 **Refused** · UI wishes cannot reference private LifeOS paths.",
        )
    if env.board is None or not hasattr(env.board, "create_card"):
        return SlashCommandResult(
            ok=False,
            command="/wish",
            invoked_as=invoked_as,
            args=note,
            category="general",
            surface=env.surface,
            reply="❌ **Work Board unavailable** · Cannot file UI wish right now.",
        )
    title = note.splitlines()[0].strip()[:120]
    surface_map: dict[str, str] = {
        "ui": "webui",
        "signal": "signal",
        "tty": "desktop",
    }
    card_req = BoardCardCreateRequest(
        title=title,
        description=note,
        source="principal",
        privacy_scope="non_private",
        status="ideas",
        metadata={
            "origin": "ui_wish",
            "source": "ui_wish",
            "wish_source": "ui_wish",
            "surface": surface_map.get(env.surface, "webui"),
        },
    )
    try:
        card = await env.board.create_card(card_req, actor="principal")
    except (BoardError, ValueError) as exc:
        return SlashCommandResult(
            ok=False,
            command="/wish",
            invoked_as=invoked_as,
            args=note,
            category="general",
            surface=env.surface,
            reply=f"❌ **Wish rejected** · {exc}",
        )
    card_id = str(card.get("id") or "")
    badge = short_handle(card_id) if card_id else "WK"
    card_title = str(card.get("title") or title)
    await env.log_event(f"Principal ran `/wish` -> filed Work Board idea {badge}: {card_title}")
    env.publish_bus("board", {"action": "created", "card_id": card_id, "origin": "ui_wish"})
    return SlashCommandResult(
        ok=True,
        command="/wish",
        invoked_as=invoked_as,
        args=note,
        category="general",
        surface=env.surface,
        reply=f"✨ **UI Wish filed** · `{badge}` — {card_title}",
        data={
            "card_id": card_id,
            "short_id": badge,
            "title": card_title,
            "source": "ui_wish",
            "card": card,
        },
    )


_HOTKEYS_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "Global Desktop (German ISO QWERTZ)",
        (
            ("Super+Shift+< (>)", "Toggle Console (last state)"),
            ("Super+Shift+A", "Open Console -> Attention Inbox"),
            ("Super+Shift+Y", "Toggle Half (50%) <-> Full (100%) Console"),
            ("Super+Shift+S", "Interactive Screen Capture (mypai-capture)"),
            ("Ctrl+Alt+Space", "Voice 1: Dictate, Clean & Paste"),
            ("Super+Shift+E", "Voice 2: Quick Voice Note"),
            ("Super+Shift+C", "Voice 3: Live Voice / Audio Dock"),
        ),
    ),
    (
        "2D Spatial Console & Navigation",
        (
            (
                "Alt+Shift+W/S (or ↑/↓)",
                "Slide vertical rows (Sessions / Chat / Board / PIM+Bio / Host)",
            ),
            ("Alt+Shift+A/D (or ←/→)", "Slide horizontal depth / focus pane"),
            ("Alt+Shift+1..5", "Direct row jump (1=Sessions 2=Chat 3=Board 4=PIM+Bio 5=Host)"),
            ("Alt+Shift+F (or f)", "Toggle Half (50%) <-> Full (100%) layout"),
            ("Alt+Shift+H", "Toggle Focus Halo highlight"),
            ("Tab", "Switch Left <-> Right pane focus"),
            ("? or /hotkeys", "Open searchable Hotkeys & Usage modal"),
            ("/", "Focus search input"),
            ("i", "Focus chat composer"),
            ("Esc", "Layered close modal / step back / retract console"),
        ),
    ),
    (
        "Cards, Attention & Bio Actions",
        (
            ("↑/↓ · w/s · j/k", "Move Focus Halo across items"),
            (
                "1–5 (or 1–6 in #/bio)",
                "Remembered sub-tabs, Ask options, or 1-keystroke Mind ±3 ramp",
            ),
            ("a", "Unified Approve / Promote / Ship"),
            ("x", "Deny / Dismiss"),
            ("e", "Open Detail / Edit"),
            ("d", "Discuss in Chat"),
            ("v / Shift+V", "Verify Still Applicable (card / Verify All)"),
            ("m", "Merge duplicate card"),
            ("p", "Park / Resume card"),
            ("r", "Replan (Fresh vs. Extend on Branch)"),
        ),
    ),
)


def _cmd_hotkeys(env: SlashCommandEnv, *, invoked_as: str, raw_args: str) -> SlashCommandResult:
    query = raw_args.strip().lower()
    lines = ["⌨️ **MyPAI Keymap (German ISO QWERTZ)**"]
    matched_count = 0
    for group_title, bindings in _HOTKEYS_GROUPS:
        group_lines: list[str] = []
        for chord, desc in bindings:
            if query and query not in chord.lower() and query not in desc.lower():
                continue
            group_lines.append(f"• `{chord}` — {desc}")
            matched_count += 1
        if group_lines:
            lines.append(f"\n**{group_title}**")
            lines.extend(group_lines)
    if matched_count == 0:
        lines.append(f"\n_No shortcuts matching `{query}` — run `/hotkeys` for the full list._")
    else:
        lines.append(
            "\n*Tip: press `?` anywhere in WebUI/Console to open the searchable Hotkeys modal.*"
        )
    return SlashCommandResult(
        ok=True,
        command="/hotkeys",
        invoked_as=invoked_as,
        args=raw_args.strip(),
        category="general",
        surface=env.surface,
        reply="\n".join(lines),
        data={
            "ui_action": "open_hotkeys_modal",
            "query": query,
            "matched": matched_count,
        },
    )


async def _cmd_bio(
    env: SlashCommandEnv,
    *,
    invoked_as: str,
    raw_args: str = "",
) -> SlashCommandResult:
    if env.config is not None and not env.config.biofeedback.enabled:
        return SlashCommandResult(
            ok=False,
            command="/bio",
            invoked_as=invoked_as,
            args=raw_args.strip(),
            category="general",
            surface=env.surface,
            reply="⚠️ **(Bio)-Feedback** is disabled in `gateway.yml`.",
        )

    cleaned_args = raw_args.strip()
    if cleaned_args:
        # Decoupled 0-LLM shorthand & bodyscale logger -> $LIFEOS_CWD/USER/STATE/body.jsonl
        try:
            req = parse_bio_shorthand(cleaned_args, source=env.source_channel)
        except ValueError as exc:
            return SlashCommandResult(
                ok=False,
                command="/bio",
                invoked_as=invoked_as,
                args=cleaned_args,
                category="general",
                surface=env.surface,
                reply=(
                    f"⚠️ **Invalid `/bio` shorthand** · {exc}\n"
                    "Examples: `/bio +2 b1 neck slept well` or "
                    "`/bio weight 78.4 fat 14.2 muscle 61.5`"
                ),
            )

        reader = env.biofeedback
        if reader is None or not hasattr(reader, "log_entry"):
            if env.config is not None:
                reader = BioFeedbackSnapshotReader(env.config.biofeedback)
            else:
                reader = BioFeedbackSnapshotReader()
        try:
            entry, _snapshot = reader.log_entry(req)
        except (PermissionError, OSError) as exc:
            return SlashCommandResult(
                ok=False,
                command="/bio",
                invoked_as=invoked_as,
                args=cleaned_args,
                category="general",
                surface=env.surface,
                reply=f"❌ **Could not save `/bio` entry** · {exc}",
            )

        confirm = format_bio_log_confirmation(entry)
        await env.log_event(
            f"Principal logged 0-LLM /bio ({entry.get('kind')}) on {env.surface}",
            payload={"date": entry.get("date"), "kind": entry.get("kind")},
        )
        env.publish_bus(
            "biofeedback",
            {"action": "logged", "date": entry.get("date"), "kind": entry.get("kind")},
        )
        return SlashCommandResult(
            ok=True,
            command="/bio",
            invoked_as=invoked_as,
            args=cleaned_args,
            category="general",
            surface=env.surface,
            reply=confirm,
            data={"mode": "direct_log", "entry": entry},
        )

    # 0-arg `/bio` on Signal -> native 1-tap Signal Poll card (Mind ±3, Body 0-5) with 0 LLM calls
    if env.surface == "signal":
        await env.log_event("Principal triggered 0-LLM Signal /bio 1-tap poll")
        return SlashCommandResult(
            ok=True,
            command="/bio",
            invoked_as=invoked_as,
            args="",
            category="general",
            surface=env.surface,
            reply="",
            suppress_signal_reply=True,
            data={"mode": "signal_bio_polls"},
        )

    state_dir = (
        getattr(env.biofeedback, "state_dir", None)
        if env.biofeedback is not None
        else (env.config.biofeedback.state_dir if env.config is not None else None)
    )
    tool_path = resolve_biofeedback_tool_path()
    if tool_path is not None:
        ok, detail = await spawn_biofeedback_checkin(source=env.surface, state_dir=state_dir)
        if ok:
            await env.log_event(f"Principal ran `/bio` -> {detail}")
            env.publish_bus("biofeedback", {"action": "checkin_triggered", "source": env.surface})
            return SlashCommandResult(
                ok=True,
                command="/bio",
                invoked_as=invoked_as,
                args="",
                category="general",
                surface=env.surface,
                reply=f"🩺 **(Bio)-Feedback check-in started** · {detail}",
                data={"mode": "script", "detail": detail},
            )

    # Direct AK- A2UI form fallback (works offline/sandboxed and in unit tests)
    if env.asks is not None:
        surface = build_biofeedback_checkin_surface()
        ask = await env.asks.create_ask(
            source=f"{env.surface}:/bio",
            question="(Bio)-Feedback Check-In — how are Mind & Body right now?",
            free_text=True,
            urgency="normal",
            ui_surface=surface,
            metadata={"kind": "biofeedback_checkin", "source": env.surface},
            deliver=False,
        )
        badge = short_handle(str(ask["id"]))
        await env.log_event(f"Principal ran `/bio` -> opened check-in form {badge}")
        return SlashCommandResult(
            ok=True,
            command="/bio",
            invoked_as=invoked_as,
            args="",
            category="general",
            surface=env.surface,
            reply=f"🩺 **(Bio)-Feedback check-in opened** · `{badge}` — open `#/bio` or use `/bio +2 b1 neck <note>`.",
            data={"mode": "ask_form", "ask_id": str(ask["id"]), "short_id": badge},
        )

    return SlashCommandResult(
        ok=False,
        command="/bio",
        invoked_as=invoked_as,
        args="",
        category="general",
        surface=env.surface,
        reply="⚠️ **(Bio)-Feedback** check-in unavailable — try `/bio +2 b1 neck <note>`.",
    )


async def _cmd_friction(
    env: SlashCommandEnv,
    *,
    invoked_as: str,
    arg1: str,
) -> SlashCommandResult:
    sub = arg1.strip().lower()
    if env.config is None:
        return SlashCommandResult(
            ok=False,
            command="/friction",
            invoked_as=invoked_as,
            args=sub,
            category="session",
            surface=env.surface,
            reply="⚠️ **Gateway config** is unavailable.",
        )

    if not sub or sub == "status":
        enabled = bool(env.config.chat.friction_capture_enabled)
        state_lbl = "`ON`" if enabled else "`OFF`"
        hint = "run `/friction off` to disable" if enabled else "run `/friction on` to enable"
        return SlashCommandResult(
            ok=True,
            command="/friction",
            invoked_as=invoked_as,
            args=sub,
            category="session",
            surface=env.surface,
            reply=(
                f"🧪 **Friction & Issue Capture** · {state_lbl} ({hint}; "
                "files deduplicated findings strictly into Work Board `ideas`)."
            ),
            data={"friction_capture_enabled": enabled},
        )

    if sub not in ("on", "off", "true", "false", "1", "0"):
        return SlashCommandResult(
            ok=False,
            command="/friction",
            invoked_as=invoked_as,
            args=sub,
            category="session",
            surface=env.surface,
            reply="⚠️ **Usage** · `/friction [on|off]`",
        )

    if not env.principal_verified:
        return _forbidden_slash_result(
            env,
            command="/friction",
            invoked_as=invoked_as,
            args=sub,
            category="session",
        )

    desired = sub in ("on", "true", "1")
    env.config.chat.friction_capture_enabled = desired
    if env.chat is not None and hasattr(env.chat, "set_friction_capture_enabled"):
        await env.chat.set_friction_capture_enabled(desired)
    else:
        if env.db is not None and hasattr(env.db, "set_state"):
            try:
                await env.db.set_state(STATE_KEY_FRICTION_CAPTURE, desired)
            except Exception:
                log.debug("Could not persist friction_capture_enabled state", exc_info=True)
        env.publish_bus("chat", {"type": "chat_settings", "friction_capture_enabled": desired})

    state_lbl = "`ON`" if desired else "`OFF`"
    await env.log_event(f"Principal ran `/friction {sub}` -> friction_capture_enabled={desired}")
    return SlashCommandResult(
        ok=True,
        command="/friction",
        invoked_as=invoked_as,
        args=sub,
        category="session",
        surface=env.surface,
        reply=(
            f"🧪 **Friction & Issue Capture** · switched to {state_lbl} "
            "(distills session saves into Work Board `ideas` only)."
        ),
        data={"friction_capture_enabled": desired},
    )


async def _cmd_ok_or_no(
    env: SlashCommandEnv,
    *,
    text: str,
    canonical_cmd: Literal["/ok", "/no"],
    invoked_as: str,
    arg1: str,
    rest: str,
) -> SlashCommandResult:
    raw_args = f"{arg1} {rest}".strip()
    if canonical_cmd == "/ok" and not arg1:
        # 0-arg interactive stepper over waiting AP- approvals & Work Board gates
        queue = await collect_pending_approval_stepper_items(env)
        if not queue:
            return SlashCommandResult(
                ok=True,
                command="/ok",
                invoked_as=invoked_as,
                args="",
                category="decisions",
                surface=env.surface,
                reply="✅ **Approvals & Board Gates** · none pending.",
                data={"stepper": "approve", "count": 0, "queue": []},
            )
        first = queue[0]
        card_text = format_approval_stepper_card(
            first, index=0, total=len(queue), dagu_base_url=env.dagu_base_url
        )
        return SlashCommandResult(
            ok=True,
            command="/ok",
            invoked_as=invoked_as,
            args="",
            category="decisions",
            surface=env.surface,
            reply=card_text,
            data={
                "stepper": "approve",
                "index": 0,
                "count": len(queue),
                "target_kind": first["target_kind"],
                "target_id": first["target_id"],
                "queue": queue,
            },
        )

    if env.approvals is None:
        return SlashCommandResult(
            ok=False,
            command=canonical_cmd,
            invoked_as=invoked_as,
            args=raw_args,
            category="decisions",
            surface=env.surface,
            reply="⚠️ **Approvals** service is not configured on this gateway.",
        )
    if not arg1:
        return SlashCommandResult(
            ok=False,
            command=canonical_cmd,
            invoked_as=invoked_as,
            args="",
            category="decisions",
            surface=env.surface,
            reply=f"⚠️ **Usage** · `{invoked_as} <handle|AP-ID> [note]`",
        )

    open_aps = (
        await env.approvals.list_open_approvals()
        if hasattr(env.approvals, "list_open_approvals")
        else await env.approvals.list_active_pending()
    )
    resolved_id, matches = resolve_handle(
        arg1,
        [str(ap["id"]) for ap in open_aps],
        prefix=PREFIX_APPROVAL,
    )
    if resolved_id is None and len(matches) > 1:
        return SlashCommandResult(
            ok=False,
            command=canonical_cmd,
            invoked_as=invoked_as,
            args=raw_args,
            category="decisions",
            surface=env.surface,
            reply=f"⚠️ **Ambiguous handle** · {format_ambiguous_handle_error(arg1, matches)}",
        )

    ap_id = resolved_id or (f"AP-{arg1}" if arg1.isdigit() else arg1.upper())
    decision: Literal["approved", "denied"] = "approved" if canonical_cmd == "/ok" else "denied"
    resolved_by = f"{env.source_channel}:cmd"
    resolved = await env.approvals.resolve_approval(
        ap_id,
        decision=decision,
        resolved_by=resolved_by,
        note=rest or None,
    )
    if resolved is None:
        existing = (
            await env.approvals.get_approval(ap_id)
            if hasattr(env.approvals, "get_approval")
            else None
        )
        if existing is not None:
            badge = format_approval_badge(existing)
            msg = f"⚠️ **Not pending** · `{badge}` ({existing.get('status', 'closed')})"
            run_url = dagu_run_url(existing.get("callback_url"), env.dagu_base_url)
            if run_url:
                msg = f"{msg}\n{run_url}"
        else:
            msg = f"⚠️ **Not pending** · `{ap_id}` is not pending or has expired."
        return SlashCommandResult(
            ok=False,
            command=canonical_cmd,
            invoked_as=invoked_as,
            args=raw_args,
            category="decisions",
            surface=env.surface,
            reply=msg,
        )

    if env.routing is not None and hasattr(env.routing, "desktop_bridge"):
        try:
            await env.routing.desktop_bridge.close_request(str(resolved["id"]))
        except Exception:
            pass
    env.publish_bus("approvals", {"request_id": str(resolved["id"]), "status": decision})
    outcome_msg = format_approval_outcome(resolved, decision, dagu_base_url=env.dagu_base_url)
    await env.log_event(f"Principal ran `{text}` -> {outcome_msg}")
    return SlashCommandResult(
        ok=True,
        command=canonical_cmd,
        invoked_as=invoked_as,
        args=raw_args,
        category="decisions",
        surface=env.surface,
        reply=outcome_msg,
        data={"approval_id": str(resolved["id"]), "decision": decision},
    )


async def _cmd_ps(env: SlashCommandEnv, *, invoked_as: str) -> SlashCommandResult:
    mesh_peers = await env.read_mesh_peers()
    active_wf: list[dict[str, Any]] = (
        await env.workflows.active_runs()
        if env.workflows is not None and hasattr(env.workflows, "active_runs")
        else []
    )
    lines = ["🧭 **Active Agents & Sessions**"]
    seen_pids: set[int] = set()
    if env.sessions is not None:
        for s in env.sessions.status():
            pid = s.get("pid")
            if isinstance(pid, int):
                seen_pids.add(pid)
            lines.append(
                f"• `session:{s['name']}` ({s.get('kind', 'agent')}) · "
                f"`{str(s.get('state', 'idle')).lower()}` · turns={s.get('turn_count', 0)}"
            )
    elif env.chat is not None:
        chat_st = env.chat.status()
        pid = chat_st.get("pid")
        if isinstance(pid, int):
            seen_pids.add(pid)
        lines.append(
            f"• `session:{chat_st.get('name', 'principal-chat')}` (chat) · "
            f"`{str(chat_st.get('state', 'idle')).lower()}` · turns={chat_st.get('turn_count', 0)}"
        )

    for p in mesh_peers:
        pid = p.get("pid")
        if isinstance(pid, int) and pid in seen_pids:
            continue
        raw_st = p.get("state")
        st: dict[str, Any] = raw_st if isinstance(raw_st, dict) else {}
        lines.append(
            f"• `pid:{pid}` · {st.get('title') or p.get('title') or 'omp'} "
            f"(`{str(st.get('status') or p.get('status') or 'active').lower()}`)"
        )
    for run in active_wf[:5]:
        lines.append(f"• `dagu:{run['name']}/{run['dagRunId'][:8]}` · `{run['status']}`")
    if env.config is not None:
        lines.append(f"*UI: http://{env.config.host}:{env.config.port}/ui*")
    return SlashCommandResult(
        ok=True,
        command="/ps",
        invoked_as=invoked_as,
        args="",
        category="agents",
        surface=env.surface,
        reply="\n".join(lines),
    )


async def _cmd_steer(
    env: SlashCommandEnv,
    *,
    invoked_as: str,
    raw_args: str,
) -> SlashCommandResult:
    cleaned = raw_args.strip()
    mode: Literal["steer", "follow_up"] = "steer"
    if cleaned.startswith("--follow-up "):
        mode = "follow_up"
        cleaned = cleaned[len("--follow-up ") :].strip()
    elif cleaned.startswith("--queue "):
        mode = "follow_up"
        cleaned = cleaned[len("--queue ") :].strip()

    parts = cleaned.split(maxsplit=1)
    if len(parts) < 2 or not parts[0].strip() or not parts[1].strip():
        return SlashCommandResult(
            ok=False,
            command="/steer",
            invoked_as=invoked_as,
            args=raw_args.strip(),
            category="agents",
            surface=env.surface,
            reply=(
                "⚠️ **Usage** · `/steer <session:<name>|pid:<N>|self> <message>` "
                "(optional `--follow-up` flag)"
            ),
        )

    target_arg = parts[0].strip()
    msg_arg = parts[1].strip()
    outcome = await dispatch_session_steer(
        env,
        target=target_arg,
        message=msg_arg,
        mode=mode,
        allow_self_alias=True,
    )
    if not outcome.ok:
        return SlashCommandResult(
            ok=False,
            command="/steer",
            invoked_as=invoked_as,
            args=raw_args.strip(),
            category="agents",
            surface=env.surface,
            reply=f"❌ **Steer failed** · {outcome.error}",
            data={
                "target": outcome.target,
                "mode": outcome.mode,
                "status_code": outcome.status_code,
            },
        )
    verb = "Queued follow-up" if mode == "follow_up" else "Steered"
    return SlashCommandResult(
        ok=True,
        command="/steer",
        invoked_as=invoked_as,
        args=raw_args.strip(),
        category="agents",
        surface=env.surface,
        reply=f"🎯 **{verb}** · `{outcome.target}` — {outcome.detail}",
        data={"target": outcome.target, "mode": outcome.mode, "detail": outcome.detail},
    )


async def _cmd_run(
    env: SlashCommandEnv,
    *,
    text: str,
    invoked_as: str,
    arg1: str,
    rest: str,
    attachments: list[StagedAttachment],
) -> SlashCommandResult:
    raw_args = f"{arg1} {rest}".strip()
    if env.workflows is None:
        return SlashCommandResult(
            ok=False,
            command="/run",
            invoked_as=invoked_as,
            args=raw_args,
            category="workflows",
            surface=env.surface,
            reply="⚠️ **Workflows** (Dagu) are not configured on this gateway.",
        )
    if not arg1 or arg1.lower() == "list":
        reply = await env.workflows.list_workflows()
    else:
        reply = await env.workflows.trigger(arg1, rest, attachments=attachments or None)
    await env.log_event(f"Principal ran `{text}` -> {reply[:240]}")
    return SlashCommandResult(
        ok=True,
        command="/run",
        invoked_as=invoked_as,
        args=raw_args,
        category="workflows",
        surface=env.surface,
        reply=reply,
    )


async def _cmd_system(
    env: SlashCommandEnv,
    *,
    text: str,
    invoked_as: str,
    arg1: str,
    rest: str,
) -> SlashCommandResult:
    raw_args = f"{arg1} {rest}".strip()
    if env.routing is None:
        return SlashCommandResult(
            ok=False,
            command="/system",
            invoked_as=invoked_as,
            args=raw_args,
            category="system",
            surface=env.surface,
            reply="⚠️ **System ops** require the routing engine.",
        )
    sub = arg1.strip().lower()
    target_arg = rest.strip()
    source_label = f"{env.surface}:/system"
    if sub == "restart":
        if not target_arg:
            return SlashCommandResult(
                ok=False,
                command="/system",
                invoked_as=invoked_as,
                args=raw_args,
                category="system",
                surface=env.surface,
                reply=(
                    "⚠️ **Usage** · `/system restart <unit>` "
                    "(e.g. `mypai-gateway.service`, `mypai-io.target`, `mypai.target`)"
                ),
            )
        rc, res = await env.routing.request_system_op(
            action="restart",
            target=target_arg,
            source=source_label,
        )
    elif sub == "upgrade":
        rc, res = await env.routing.request_system_op(
            action="upgrade",
            target=target_arg or "mypai",
            source=source_label,
        )
    else:
        return SlashCommandResult(
            ok=False,
            command="/system",
            invoked_as=invoked_as,
            args=raw_args,
            category="system",
            surface=env.surface,
            reply=(
                "⚠️ **Usage** · `/system restart <unit>` or "
                "`/system upgrade [mypai|signal|syncthing|local-inference|all]`"
            ),
        )

    if rc >= 400 or not res.get("ok"):
        err = str(res.get("error") or f"HTTP {rc}")
        return SlashCommandResult(
            ok=False,
            command="/system",
            invoked_as=invoked_as,
            args=raw_args,
            category="system",
            surface=env.surface,
            reply=f"❌ **System {sub} rejected** · {err}",
        )

    ap = res.get("approval") or {}
    ap_raw_id = str(ap.get("id") or res.get("approval_id") or "?")
    ap_id = short_handle(ap_raw_id) if ap_raw_id != "?" else "?"
    await env.log_event(f"Principal ran `{text}` -> HIGH-RISK approval {ap_id} created")
    env.publish_bus(
        "approvals",
        {"action": f"system_{sub}", "target": target_arg or "mypai", "request_id": ap_raw_id},
    )
    return SlashCommandResult(
        ok=True,
        command="/system",
        invoked_as=invoked_as,
        args=raw_args,
        category="system",
        surface=env.surface,
        reply=(
            f"🛡️ **HIGH-RISK approval requested** · `{ap_id}` (`system {sub}`) — "
            f"confirm in Attention Queue or with `/ok {ap_id}`."
        ),
        data={"approval_id": ap_raw_id, "short_id": ap_id, "action": sub},
        # On Signal, route_approval already delivered the HIGH-RISK approval card.
        suppress_signal_reply=env.surface == "signal",
    )


def _parse_board_add_args(
    raw: str,
) -> tuple[str, str, BoardPrivacyScope, Literal["ideas", "backlog"]]:
    """Parse `/board add <title> [| <description>] [--non-private|--private] [--backlog]`."""
    scope: BoardPrivacyScope = "private_required"
    status: Literal["ideas", "backlog"] = "ideas"
    tokens = raw.split()
    kept: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if low in ("--non-private", "--non_private", "--cloud"):
            scope = "non_private"
        elif low in ("--private", "--private-required", "--private_required", "--local"):
            scope = "private_required"
        elif low == "--backlog":
            status = "backlog"
        else:
            kept.append(tok)
    cleaned = " ".join(kept).strip()
    if "|" in cleaned:
        title_part, desc_part = cleaned.split("|", 1)
        title = title_part.strip()
        description = desc_part.strip() or title
    else:
        title = cleaned
        description = cleaned
    return title, description, scope, status


async def _cmd_board(
    env: SlashCommandEnv,
    *,
    text: str,
    invoked_as: str,
    arg1: str,
    rest: str,
) -> SlashCommandResult:
    raw_args = f"{arg1} {rest}".strip()
    board = env.board
    if board is None:
        return SlashCommandResult(
            ok=False,
            command="/board",
            invoked_as=invoked_as,
            args=raw_args,
            category="board",
            surface=env.surface,
            reply="⚠️ **Work Board** is not configured on this gateway.",
        )

    sub = arg1.strip().lower()
    if not sub or sub in ("list", "status"):
        summary = await board.board_summary()
        cards: list[dict[str, Any]] = summary.get("cards") or []
        counts: dict[str, int] = summary.get("counts") or {}
        wip: dict[str, Any] = summary.get("wip") or {}
        local_wip = wip.get("local") or {}
        cloud_wip = wip.get("cloud") or {}

        needs_plan = [c for c in cards if c.get("needs_plan_approval")]
        in_review = [c for c in cards if c.get("status") == "review"]
        active = [
            c for c in cards if c.get("status") in ("planning", "building", "verifying", "shipping")
        ]

        lines = [
            f"📌 **Work Board** · Attention: {summary.get('attention_count', 0)} · "
            f"Ideas: {counts.get('ideas', 0)} · Backlog: {counts.get('backlog', 0)} · "
            f"Parked: {counts.get('parked', 0)}"
        ]
        lines.append(
            f"• **WIP:** LOCAL plan {local_wip.get('planning', 0)}/{local_wip.get('planning_cap', 1)} "
            f"build {local_wip.get('building', 0)}/{local_wip.get('building_cap', 1)} · "
            f"CLOUD plan {cloud_wip.get('planning', 0)}/{cloud_wip.get('planning_cap', 3)} "
            f"build {cloud_wip.get('building', 0)}/{cloud_wip.get('building_cap', 3)} "
            f"verify {cloud_wip.get('verifying', 0)}/{cloud_wip.get('verifying_cap', 3)}"
        )
        if needs_plan:
            lines.append(f"• **Needs Plan OK ({len(needs_plan)}):**")
            for c in needs_plan[:6]:
                scope_tag = c.get("privacy_scope", "private_required")
                lines.append(f"  • `{c['short_id']}` [{scope_tag}] {c['title']}")
        if in_review:
            lines.append(f"• **Review ({len(in_review)}):**")
            for c in in_review[:6]:
                scope_tag = c.get("privacy_scope", "private_required")
                lines.append(f"  • `{c['short_id']}` [{scope_tag}] {c['title']}")
        if active:
            lines.append(f"• **Active ({len(active)}):**")
            for c in active[:6]:
                scope_tag = c.get("privacy_scope", "private_required")
                lines.append(f"  • `{c['short_id']}` [{scope_tag}] `{c['status']}` — {c['title']}")
        lines.append(
            "*Commands: `/board add|promote|ok|ship|changes|merge|verify|park|resume ...`*"
        )
        msg = "\n".join(lines)
        actor_label = "Principal" if env.principal_verified else "API caller"
        await env.log_event(
            f"{actor_label} ran `/board` -> attention={summary.get('attention_count', 0)}"
        )
        return SlashCommandResult(
            ok=True,
            command="/board",
            invoked_as=invoked_as,
            args=raw_args,
            category="board",
            surface=env.surface,
            reply=msg,
        )

    if not env.principal_verified:
        return _forbidden_slash_result(
            env,
            command="/board",
            invoked_as=invoked_as,
            args=raw_args,
            category="board",
        )

    board_actor = "principal" if env.principal_verified else "api"
    rest_tokens = rest.split(maxsplit=1)
    target_id = rest_tokens[0].strip() if rest_tokens else ""
    tail = rest_tokens[1].strip() if len(rest_tokens) > 1 else ""

    try:
        if sub == "add":
            title, description, scope_val, status_val = _parse_board_add_args(rest)
            if not title:
                return SlashCommandResult(
                    ok=False,
                    command="/board",
                    invoked_as=invoked_as,
                    args=raw_args,
                    category="board",
                    surface=env.surface,
                    reply="⚠️ **Usage** · `/board add <title> [| <description>] [--non-private] [--backlog]`",
                )
            card = await board.create_card(
                BoardCardCreateRequest(
                    title=title,
                    description=description,
                    source="principal" if env.principal_verified else "api",
                    privacy_scope=scope_val,
                    status=status_val,
                ),
                actor=board_actor,
            )
            msg = (
                f"🆕 **Created** · `{card['short_id']}` {card['title']} "
                f"→ `{card['status']}` (`{card['privacy_scope']}`)"
            )

        elif sub == "promote":
            if not target_id:
                return SlashCommandResult(
                    ok=False,
                    command="/board",
                    invoked_as=invoked_as,
                    args=raw_args,
                    category="board",
                    surface=env.surface,
                    reply="⚠️ **Usage** · `/board promote <id> [private_required|non_private]`",
                )
            scope_arg: BoardPrivacyScope | None = None
            confirm_downgrade = False
            if tail:
                raw_scope = tail.split()[0].lower()
                if raw_scope in ("private", "private_required", "local"):
                    scope_arg = "private_required"
                elif raw_scope in ("non_private", "hybrid", "cloud"):
                    scope_arg = "non_private"
                    confirm_downgrade = bool(env.principal_verified)
                else:
                    return SlashCommandResult(
                        ok=False,
                        command="/board",
                        invoked_as=invoked_as,
                        args=raw_args,
                        category="board",
                        surface=env.surface,
                        reply="⚠️ **Usage** · `/board promote <id> [private_required|non_private]`",
                    )
            card = await board.promote_card(
                target_id,
                BoardPromoteRequest(
                    privacy_scope=scope_arg,
                    confirm_downgrade=confirm_downgrade,
                ),
                actor=board_actor,
            )
            msg = (
                f"⬆️ **Promoted** · `{card['short_id']}` {card['title']} "
                f"→ `backlog` (`{card['privacy_scope']}`)"
            )

        elif sub == "ok":
            if not target_id:
                return SlashCommandResult(
                    ok=False,
                    command="/board",
                    invoked_as=invoked_as,
                    args=raw_args,
                    category="board",
                    surface=env.surface,
                    reply="⚠️ **Usage** · `/board ok <id>`",
                )
            card = await board.approve_plan(target_id, actor=board_actor)
            msg = f"✅ **Plan approved** · `{card['short_id']}` {card['title']} — queued for build."

        elif sub == "ship":
            if not target_id:
                return SlashCommandResult(
                    ok=False,
                    command="/board",
                    invoked_as=invoked_as,
                    args=raw_args,
                    category="board",
                    surface=env.surface,
                    reply="⚠️ **Usage** · `/board ship <id>`",
                )
            card = await board.ship_card(target_id, actor=board_actor)
            ap_short = card.get("approval_short_id") or "AP"
            msg = (
                f"🚀 **Approved to ship** · `{card['short_id']}` {card['title']} "
                f"(`{ap_short}` → `ship-serial`)"
            )

        elif sub == "changes":
            if not target_id or not tail:
                return SlashCommandResult(
                    ok=False,
                    command="/board",
                    invoked_as=invoked_as,
                    args=raw_args,
                    category="board",
                    surface=env.surface,
                    reply="⚠️ **Usage** · `/board changes <id> <feedback...>`",
                )
            card = await board.request_changes(
                target_id,
                BoardRequestChangesRequest(feedback=tail),
                actor=board_actor,
            )
            dest = "plan" if card.get("status") == "backlog" else "build"
            msg = (
                f"🔁 **Changes requested** · `{card['short_id']}` {card['title']} "
                f"→ re-queued for {dest}."
            )

        elif sub == "merge":
            merge_target = tail.split()[0].strip() if tail else ""
            if not target_id or not merge_target:
                return SlashCommandResult(
                    ok=False,
                    command="/board",
                    invoked_as=invoked_as,
                    args=raw_args,
                    category="board",
                    surface=env.surface,
                    reply="⚠️ **Usage** · `/board merge <source_id> <target_id>`",
                )
            card = await board.merge_cards(target_id, merge_target, actor=board_actor)
            msg = f"🔀 **Merged** · `{target_id}` → `{card['short_id']}` {card['title']}"

        elif sub == "park":
            if not target_id:
                return SlashCommandResult(
                    ok=False,
                    command="/board",
                    invoked_as=invoked_as,
                    args=raw_args,
                    category="board",
                    surface=env.surface,
                    reply="⚠️ **Usage** · `/board park <id> [someday|blocked|paused-in-review]`",
                )
            reason_raw = tail.split()[0].lower() if tail else "someday"
            if reason_raw not in ("someday", "blocked", "paused-in-review"):
                return SlashCommandResult(
                    ok=False,
                    command="/board",
                    invoked_as=invoked_as,
                    args=raw_args,
                    category="board",
                    surface=env.surface,
                    reply="⚠️ **Usage** · `/board park <id> [someday|blocked|paused-in-review]`",
                )
            card = await board.park_card(
                target_id,
                BoardParkRequest(reason=reason_raw),
                actor=board_actor,
            )
            msg = f"🅿️ **Parked** · `{card['short_id']}` {card['title']} (`{reason_raw}`)"

        elif sub == "verify":
            if target_id:
                verify_res = await board.verify_card_applicable(target_id, actor=board_actor)
                v_card = verify_res.get("card") or {}
                v_app = verify_res.get("applicability") or {}
                v_outcome = str(verify_res.get("outcome") or "kept_valid")
                v_status = str(v_app.get("status") or "valid")
                v_conf = str(v_app.get("confidence") or "high")
                v_reason = str(v_app.get("reasoning") or "").strip()[:180]
                v_short = str(
                    v_card.get("short_id") or short_handle(str(v_card.get("id") or target_id))
                )
                msg = (
                    f"🔎 **Verified** · `{v_short}` → `{v_outcome}` "
                    f"(`{v_status}` / `{v_conf}`)" + (f" — {v_reason}" if v_reason else "")
                )
                await env.log_event(f"Principal ran `{text}` -> {msg}")
                return SlashCommandResult(
                    ok=True,
                    command="/board",
                    invoked_as=invoked_as,
                    args=raw_args,
                    category="board",
                    surface=env.surface,
                    reply=msg,
                    data={
                        "card_id": v_card.get("id"),
                        "short_id": v_short,
                        "outcome": v_outcome,
                        "applicability": v_app,
                    },
                )
            verify_all = await board.verify_all_cards(actor=board_actor)
            counts_map = verify_all.get("counts") or {}
            total_checked = int(
                verify_all.get("checked") or verify_all.get("total") or sum(counts_map.values())
            )
            valid_n = int(counts_map.get("kept_valid", 0)) + int(
                counts_map.get("skipped_precheck_unchanged", 0)
            )
            rewritten_n = int(counts_map.get("auto_rewritten_partial", 0))
            archived_n = int(counts_map.get("auto_archived_obsolete", 0))
            parked_n = int(counts_map.get("parked_needs_principal", 0))
            msg = (
                f"🔎 **Verified {total_checked} card(s)** · "
                f"valid: {valid_n} · rewritten: {rewritten_n} · "
                f"archived: {archived_n} · parked: {parked_n}"
            )
            await env.log_event(f"Principal ran `{text}` -> {msg}")
            return SlashCommandResult(
                ok=True,
                command="/board",
                invoked_as=invoked_as,
                args=raw_args,
                category="board",
                surface=env.surface,
                reply=msg,
                data=dict(verify_all),
            )

        elif sub == "resume":
            if not target_id:
                return SlashCommandResult(
                    ok=False,
                    command="/board",
                    invoked_as=invoked_as,
                    args=raw_args,
                    category="board",
                    surface=env.surface,
                    reply="⚠️ **Usage** · `/board resume <id>`",
                )
            card = await board.resume_card(target_id, actor=board_actor)
            msg = f"▶️ **Resumed** · `{card['short_id']}` {card['title']} → `{card['status']}`"

        else:
            return SlashCommandResult(
                ok=False,
                command="/board",
                invoked_as=invoked_as,
                args=raw_args,
                category="board",
                surface=env.surface,
                reply="⚠️ **Usage** · `/board [list|add|promote|ok|ship|changes|merge|verify|park|resume] ...`",
            )
    except BoardError as exc:
        return SlashCommandResult(
            ok=False,
            command="/board",
            invoked_as=invoked_as,
            args=raw_args,
            category="board",
            surface=env.surface,
            reply=f"❌ **Board error** · {exc}",
        )

    if getattr(board, "_event_bus", None) is not env.event_bus:
        env.publish_bus("board", {"action": f"board_{sub}", "card_id": card.get("id")})
    await env.log_event(f"Principal ran `{text}` -> {msg}")
    return SlashCommandResult(
        ok=True,
        command="/board",
        invoked_as=invoked_as,
        args=raw_args,
        category="board",
        surface=env.surface,
        reply=msg,
        data={"card_id": card.get("id"), "short_id": card.get("short_id")},
    )


def _forbidden_slash_result(
    env: SlashCommandEnv,
    *,
    command: str,
    invoked_as: str,
    args: str,
    category: str,
) -> SlashCommandResult:
    return SlashCommandResult(
        ok=False,
        command=command,
        invoked_as=invoked_as,
        args=args,
        category=category,
        surface=env.surface,
        forbidden=True,
        reply=(
            f"🔒 **Forbidden** · `{invoked_as}` requires Principal verification "
            "(Signal, WebUI session, or host desktop-bridge callback token)."
        ),
    )


async def execute_slash_command(
    env: SlashCommandEnv,
    text: str,
    attachments: list[StagedAttachment] | None = None,
    *,
    allow_unknown: bool = False,
) -> SlashCommandResult | None:
    """Execute one deterministic 0-LLM slash command from the unified registry.

    Returns ``None`` if *text* does not match a known command and *allow_unknown* is False.
    """
    cleaned = text.strip()
    if not cleaned.startswith("/"):
        return None
    parts = cleaned.split(maxsplit=2)
    invoked = parts[0].lower()
    arg1 = parts[1] if len(parts) > 1 else ""
    rest = parts[2] if len(parts) > 2 else ""
    raw_args = cleaned[len(parts[0]) :].strip()
    atts = list(attachments or [])

    spec = SLASH_COMMAND_LOOKUP.get(invoked)
    if spec is None:
        if not allow_unknown:
            return None
        return SlashCommandResult(
            ok=False,
            command=invoked,
            invoked_as=invoked,
            args=raw_args,
            category="general",
            surface=env.surface,
            reply=(
                f"⚠️ **Unknown command** `{invoked}` · run `/help` "
                "(e.g. `/status`, `/mode`, `/board`, `/ps`, `/steer`, `/approvals`, `/ok`, `/no`, `/run`, `/system`)."
            ),
        )

    cmd = spec.name
    if not env.principal_verified:
        if cmd in _PRINCIPAL_PRIVILEGED_COMMANDS:
            return _forbidden_slash_result(
                env,
                command=cmd,
                invoked_as=invoked,
                args=raw_args,
                category=spec.category,
            )
        if cmd == "/board" and arg1.strip().lower() not in _BOARD_READONLY_SUBCOMMANDS:
            return _forbidden_slash_result(
                env,
                command=cmd,
                invoked_as=invoked,
                args=raw_args,
                category=spec.category,
            )
    if cmd == "/help":
        return _cmd_help(env, invoked_as=invoked, arg1=arg1)
    if cmd == "/hotkeys":
        return _cmd_hotkeys(env, invoked_as=invoked, raw_args=raw_args)
    if cmd == "/status":
        return await _cmd_status(env, invoked_as=invoked)
    if cmd == "/wish":
        return await _cmd_wish(env, invoked_as=invoked, raw_args=raw_args)
    if cmd == "/bio":
        return await _cmd_bio(env, invoked_as=invoked, raw_args=raw_args)
    if cmd == "/friction":
        return await _cmd_friction(env, invoked_as=invoked, arg1=arg1)
    if cmd == "/askme":
        return await _cmd_askme(env, invoked_as=invoked)
    if cmd == "/mode":
        return await _cmd_mode_or_dnd(env, text=cleaned, invoked_as=invoked, arg1=arg1, rest=rest)
    if cmd == "/abort":
        return await _cmd_abort(env, invoked_as=invoked)
    if cmd == "/close":
        return await _cmd_close(env, invoked_as=invoked)
    if cmd == "/new":
        return await _cmd_new(env, invoked_as=invoked)
    if cmd == "/queue":
        return await _cmd_queue(env, invoked_as=invoked, queued_text=raw_args, attachments=atts)
    if cmd == "/approvals":
        return await _cmd_approvals(env, invoked_as=invoked)
    if cmd in ("/ok", "/no"):
        return await _cmd_ok_or_no(
            env,
            text=cleaned,
            canonical_cmd=cmd,
            invoked_as=invoked,
            arg1=arg1,
            rest=rest,
        )
    if cmd == "/board":
        return await _cmd_board(env, text=cleaned, invoked_as=invoked, arg1=arg1, rest=rest)
    if cmd == "/ps":
        return await _cmd_ps(env, invoked_as=invoked)
    if cmd == "/steer":
        return await _cmd_steer(env, invoked_as=invoked, raw_args=raw_args)
    if cmd == "/run":
        return await _cmd_run(
            env, text=cleaned, invoked_as=invoked, arg1=arg1, rest=rest, attachments=atts
        )
    if cmd == "/system":
        return await _cmd_system(env, text=cleaned, invoked_as=invoked, arg1=arg1, rest=rest)

    return SlashCommandResult(
        ok=False,
        command=cmd,
        invoked_as=invoked,
        args=raw_args,
        category=spec.category,
        surface=env.surface,
        reply=f"⚠️ Command `{cmd}` is not implemented.",
    )


async def handle_slash_command(
    router: InboundRouter,
    text: str,
    attachments: list[StagedAttachment],
    *,
    envelope_ts: int | None = None,
) -> SlashCommandResult:
    """Signal InboundRouter adapter over the unified Gateway slash-command engine."""
    env = SlashCommandEnv.from_inbound_router(router)
    result = await execute_slash_command(env, text, attachments, allow_unknown=True)
    assert result is not None

    if result.background_action is not None:
        bg_fn = result.background_action

        async def _run_and_send() -> None:
            msg = await bg_fn()
            if msg:
                await router._channel.send_message(msg, text_mode="styled")

        if envelope_ts is not None and hasattr(router._channel, "send_reaction"):
            await router._channel.send_reaction("⏳", envelope_ts)
        router._spawn_bg(_run_and_send(), name=f"slash-{result.command.lstrip('/')}")
        return result

    if result.deferred_to_chat:
        await router._route_chat_text(
            "messenger",
            result.deferred_text or "",
            attachments=attachments,
        )
        return result

    if (
        isinstance(result.data, dict)
        and result.data.get("mode") == "signal_bio_polls"
        and hasattr(router, "send_bio_polls")
    ):
        await router.send_bio_polls()
        return result

    if result.reply and not result.suppress_signal_reply:
        send_res = await router._channel.send_message(result.reply, text_mode="styled")
        stepper_kind = result.data.get("stepper") if isinstance(result.data, dict) else None
        if stepper_kind in ("approve", "askme") and result.data.get("queue"):
            target_kind = str(result.data.get("target_kind") or "")
            target_id = str(result.data.get("target_id") or "")
            if (
                send_res.sent_ts is not None
                and target_kind
                and target_id
                and getattr(router, "_db", None) is not None
                and hasattr(router._db, "save_message_ref")
            ):
                try:
                    await router._db.save_message_ref(
                        channel="messenger",
                        external_id=str(send_res.sent_ts),
                        target_kind=target_kind,
                        target_id=target_id,
                        is_primary=False,
                    )
                except Exception:
                    log.debug("Could not save stepper card message ref", exc_info=True)
            set_stepper = getattr(router, "set_active_stepper", None)
            if callable(set_stepper):
                set_stepper(
                    stepper_kind,
                    queue=list(result.data["queue"]),
                    current_ts=send_res.sent_ts,
                )
            persist_stepper = getattr(router, "persist_active_stepper", None)
            if callable(persist_stepper):
                await persist_stepper()
    return result
