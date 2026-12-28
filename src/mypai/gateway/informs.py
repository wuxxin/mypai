"""Unified InformService: informs, typed actions, attachments, TTS, work_complete switch & urgency routing."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import shlex
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from mypai.gateway.attachments import AttachmentRecord, AttachmentStore
from mypai.gateway.backends import WorkflowTrigger
from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.chat_memory import append_timeline_fold
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.delivery import (
    close_desktop_for_entity,
    deliver_callback_with_retry,
    deliver_with_desktop_fallback,
    publish_event_safe,
    should_fallback_to_messenger,
    surface_from_resolved_by,
)
from mypai.gateway.desktop_client import DesktopBridgeClient
from mypai.gateway.formatting import (
    format_for_desktop,
    format_markdown_for_signal,
    format_structured_card,
    resolve_desktop_icon,
)
from mypai.gateway.ids import new_inform_id, short_handle
from mypai.gateway.media import MediaPipeline
from mypai.gateway.mesh_client import OmpMeshPusher, parse_caller_pid
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.schemas import (
    AttentionUrgency,
    InformAction,
    InformDeliveryStatus,
    InformInteractionMode,
    InformTier,
    OnUnreadTimeout,
    ReadChannel,
    TargetChannel,
    resolve_inform_urgency,
    validate_callback_url,
)
from mypai.rpc.process import iso_utc

if TYPE_CHECKING:
    from mypai.gateway.events import UiEventBus
    from mypai.gateway.sessions import NamedSessionManager

log = logging.getLogger(__name__)

STATE_KEY_WORK_COMPLETE = "work_complete_enabled"

_THUMBS_UP_VARIANTS = frozenset({"👍", "👍🏻", "👍🏼", "👍🏽", "👍🏾", "👍🏿"})
_THUMBS_DOWN_VARIANTS = frozenset({"👎", "👎🏻", "👎🏼", "👎🏽", "👎🏾", "👎🏿"})


def _row_to_dict(row: Any) -> dict[str, Any]:
    out = dict(row)
    for key in (
        "created_at",
        "expires_at",
        "read_at",
        "reacted_at",
        "unread_expires_at",
        "unread_timeout_fired_at",
    ):
        val = out.get(key)
        if isinstance(val, datetime):
            out[key] = iso_utc(val)
    return out


def _dump_action(action: InformAction | dict[str, Any] | None) -> dict[str, Any] | None:
    if action is None:
        return None
    if isinstance(action, dict):
        return dict(action)
    return action.model_dump(mode="json")


def _normalize_emoji_key(emoji: str, reaction_actions: dict[str, Any]) -> str | None:
    clean = emoji.strip()
    if clean in reaction_actions:
        return clean
    if clean in _THUMBS_UP_VARIANTS and "👍" in reaction_actions:
        return "👍"
    if clean in _THUMBS_DOWN_VARIANTS and "👎" in reaction_actions:
        return "👎"
    return None


def _format_workflow_params(params: dict[str, Any]) -> str:
    tokens: list[str] = []
    for k, v in params.items():
        key = str(k).strip()
        if not key:
            continue
        tokens.append(f"{key}={shlex.quote(str(v))}")
    return " ".join(tokens)


def _detect_workflow_failure_dag(
    *,
    source: str,
    caller_type: str | None,
    tier: InformTier,
    title: str | None,
    idempotency_key: str | None,
    metadata: dict[str, Any],
) -> str | None:
    """Return the DAG name if this inform represents a Dagu workflow failure, else None."""
    meta_dag = str(metadata.get("dag_name") or "").strip()
    dag_name = meta_dag
    if not dag_name:
        src = source.strip()
        if src.startswith("workflow:"):
            dag_name = src.split(":", 1)[1].strip()
        elif src.startswith("dagu:"):
            dag_name = src.split(":", 1)[1].split("/", 1)[0].strip()
    if not dag_name:
        return None
    is_workflow = (
        caller_type == "workflow"
        or bool(metadata.get("from_dagu"))
        or source.strip().startswith(("workflow:", "dagu:"))
    )
    if not is_workflow:
        return None
    idem_lower = (idempotency_key or "").strip().lower()
    step_lower = str(metadata.get("step") or metadata.get("step_name") or "").strip().lower()
    title_lower = (title or "").strip().lower()
    is_failure = (
        bool(metadata.get("workflow_failure"))
        or str(metadata.get("event") or "").strip().lower() == "failure"
        or step_lower in ("failure", "on_failure", "handler_on_failure", "fail")
        or idem_lower.endswith((":failure", ":on_failure", ":fail"))
        or tier == "alert"
        or "failed" in title_lower
        or "failure" in title_lower
    )
    return dag_name if is_failure else None


def _workflow_failure_error_hash(title: str | None, body: str) -> str:
    raw = f"{(title or '').strip()}\n{body.strip()}".encode()
    return hashlib.sha256(raw).hexdigest()[:32]


def format_inform_for_messenger(inform: dict[str, Any]) -> str:
    """Render an inform record into Signal-styled text."""
    title = str(inform.get("title") or "").strip()
    body = str(inform.get("body") or "").strip()
    raw_fields = inform.get("fields") or []
    fields_dict: dict[str, str] = {}
    if isinstance(raw_fields, list):
        for entry in raw_fields:
            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                fields_dict[str(entry[0])] = str(entry[1])
    elif isinstance(raw_fields, dict):
        fields_dict = {str(k): str(v) for k, v in raw_fields.items()}

    tier = str(inform.get("tier") or "info")
    icon = "🚨" if tier == "alert" else ("✅" if tier == "work_complete" else "")
    badge = short_handle(str(inform.get("id") or ""))

    footer_parts: list[str] = []
    mode = str(inform.get("interaction_mode") or "none")
    actions = inform.get("reaction_actions") or {}
    if mode == "confirm":
        footer_parts.append("React 👍 to confirm or 👎 to dismiss")
    elif mode == "reactions" and isinstance(actions, dict) and actions:
        emojis = " / ".join(str(e) for e in list(actions.keys())[:5])
        footer_parts.append(f"React {emojis}")
    if badge:
        footer_parts.append(badge)
    footer = " · ".join(footer_parts)

    if title or fields_dict:
        return format_structured_card(
            title=title or str(inform.get("source") or "MyPAI"),
            description=body,
            icon=icon,
            fields=fields_dict or None,
            footer=footer,
            render_markdown=True,
        )
    rendered = format_markdown_for_signal(body) if body else ""
    if icon and rendered:
        rendered = f"{icon} {rendered}"
    if footer:
        rendered = f"{rendered}\n\n*{footer}*" if rendered else f"*{footer}*"
    return rendered


def _db_read_channel(channel: str) -> str:
    """Normalize surface channel to principal_informs CHECK allowlist (desktop|messenger|ui|terminal)."""
    clean = str(channel or "ui").strip().lower()
    if clean in ("signal", "messenger"):
        return "messenger"
    if clean == "desktop":
        return "desktop"
    if clean == "terminal":
        return "terminal"
    return "ui"


class InformService:
    """Manages first-class informs, work_complete switch, typed reaction actions, and urgency routing."""

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase | None,
        channel: ChannelAdapter,
        attachments: AttachmentStore,
        presence: PrincipalPresenceState,
        *,
        desktop_bridge: DesktopBridgeClient | None = None,
        sessions: NamedSessionManager | None = None,
        workflows: WorkflowTrigger | None = None,
        media: MediaPipeline | None = None,
        mesh_pusher: OmpMeshPusher | None = None,
        http_client: httpx.AsyncClient | None = None,
        event_bus: UiEventBus | None = None,
    ) -> None:
        self._cfg = config
        self._db = db
        self._channel = channel
        self._attachments = attachments
        self._presence = presence
        self._desktop = desktop_bridge or DesktopBridgeClient(config.presence.desktop_bridge_socket)
        self._sessions = sessions
        self._workflows = workflows
        self._media = media
        self._mesh_pusher = mesh_pusher or OmpMeshPusher(config.omp_daemon_dir)
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=15.0)
        self._event_bus = event_bus
        self._work_complete_enabled: bool = bool(config.routing.work_complete_enabled)
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        # In-memory fallback for workflow failure cooldowns when DB is unavailable (unit tests)
        self._workflow_cooldowns: dict[str, tuple[str, float, int]] = {}

    async def stop(self) -> None:
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        self._bg_tasks.clear()
        if self._owns_client:
            await self._client.aclose()

    def _publish(self, topic: str, data: dict[str, Any]) -> None:
        publish_event_safe(self._event_bus, topic, data)

    async def _check_workflow_failure_cooldown(
        self,
        *,
        dag_name: str,
        error_hash: str,
        cooldown_seconds: int,
    ) -> tuple[bool, int]:
        if self._db is not None and hasattr(self._db, "check_and_record_workflow_failure_cooldown"):
            try:
                return await self._db.check_and_record_workflow_failure_cooldown(
                    dag_name=dag_name,
                    error_hash=error_hash,
                    cooldown_seconds=cooldown_seconds,
                )
            except Exception:
                log.debug(
                    "Workflow cooldown DB check failed for %s; falling back to in-memory cache",
                    dag_name,
                    exc_info=True,
                )
        now = time.monotonic()
        if cooldown_seconds > 0:
            prev = self._workflow_cooldowns.get(dag_name)
            if prev is not None:
                prev_hash, prev_ts, prev_suppressed = prev
                if prev_hash == error_hash and (now - prev_ts) < float(cooldown_seconds):
                    new_count = prev_suppressed + 1
                    self._workflow_cooldowns[dag_name] = (prev_hash, prev_ts, new_count)
                    return True, new_count
        self._workflow_cooldowns[dag_name] = (error_hash, now, 0)
        return False, 0

    async def load_state(self) -> None:
        """Hydrate persisted work_complete_enabled toggle from principal_gateway_state."""
        if self._db is None or not hasattr(self._db, "get_state"):
            return
        try:
            saved = await self._db.get_state(STATE_KEY_WORK_COMPLETE)
            if isinstance(saved, bool):
                self._work_complete_enabled = saved
            elif isinstance(saved, dict) and isinstance(saved.get("enabled"), bool):
                self._work_complete_enabled = saved["enabled"]
        except Exception:
            log.debug("Could not load work_complete_enabled state", exc_info=True)

    async def is_work_complete_enabled(self) -> bool:
        return self._work_complete_enabled

    async def set_work_complete_enabled(self, enabled: bool) -> bool:
        self._work_complete_enabled = bool(enabled)
        if self._db is not None and hasattr(self._db, "set_state"):
            await self._db.set_state(STATE_KEY_WORK_COMPLETE, self._work_complete_enabled)
        self._publish("informs", {"work_complete_enabled": self._work_complete_enabled})
        return self._work_complete_enabled

    def _queued_status_for(
        self, *, target_channel: TargetChannel, routing_reason: str
    ) -> InformDeliveryStatus:
        if target_channel == "desktop":
            return "queued_desktop"
        if target_channel == "messenger":
            return "queued_messenger"
        if routing_reason == "silent_hours_deferred":
            return "queued_messenger"
        if (
            self._presence.desktop_bridge_connected
            and not self._presence.desktop_locked
            and self._presence.desktop_dnd
            and self._presence.last_interaction_channel == "desktop"
        ):
            return "queued_desktop"
        return "queued_messenger"

    async def create_inform(
        self,
        *,
        body: str = "",
        title: str | None = None,
        fields: list[tuple[str, str]] | None = None,
        tier: InformTier = "info",
        urgency: AttentionUrgency | None = None,
        interaction_mode: InformInteractionMode = "none",
        reaction_actions: dict[str, Any] | None = None,
        follow_up: InformAction | dict[str, Any] | None = None,
        conversation_seed: dict[str, Any] | None = None,
        attachments: list[str] | None = None,
        ui_surface: dict[str, Any] | None = None,
        link_preview: dict[str, Any] | None = None,
        render_preview_card: bool = False,
        voice_note: bool = False,
        view_once: bool = False,
        no_urgent: bool = False,
        voice_text: str | None = None,
        voice: str | None = None,
        voice_model: str | None = None,
        target_channel: TargetChannel = "auto",
        unread_timeout_seconds: int | None = None,
        on_unread_timeout: OnUnreadTimeout = "noop",
        unread_timeout_action: InformAction | dict[str, Any] | None = None,
        source: str = "api",
        caller_type: str | None = None,
        llm: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
        force_messenger: bool = False,
    ) -> dict[str, Any]:
        """Persist, route, and deliver a unified inform."""
        if idempotency_key and self._db is not None:
            existing = await self._db.pool.fetchrow(
                "SELECT * FROM principal_informs WHERE idempotency_key = $1",
                idempotency_key,
            )
            if existing is not None:
                item = _row_to_dict(existing)
                return {
                    "ok": True,
                    "inform_id": item["id"],
                    "urgency": item.get("urgency", resolve_inform_urgency(tier, urgency)),
                    "routing_target": item["routing_target"],
                    "routing_reason": item["routing_reason"],
                    "delivery_status": item["delivery_status"],
                    "attachment_ids": list(item.get("attachments") or []),
                    "deduplicated": True,
                    "inform": item,
                }

        inform_id = new_inform_id()
        meta_payload = dict(metadata or {})
        att_records: list[AttachmentRecord] = []
        if attachments:
            att_records = await self._attachments.resolve_attachments(
                list(attachments),
                owner_kind="inform",
                owner_id=inform_id,
                source_channel="api",
            )

        has_voice = bool(voice_text and voice_text.strip())
        call_mutes_tts = bool(has_voice and getattr(self._presence, "phone_call_active", False))
        eff_voice_note = bool(voice_note)
        tts_synthesized = False
        tts_path: Path | None = None
        if has_voice and call_mutes_tts:
            meta_payload["tts_muted_call_active"] = True
            log.info(
                "Suppressing Gateway voice_text TTS for inform %s while phone_call_active=True",
                inform_id,
            )
        elif has_voice:
            if self._media is None:
                raise RuntimeError("Media pipeline not configured for voice_text")
            try:
                tts_path = await self._media.synthesize_tts(
                    voice_text.strip() if voice_text else "",
                    voice=voice,
                    model=voice_model,
                )
                audio_bytes = tts_path.read_bytes()
                tts_rec = await self._attachments.store_bytes(
                    audio_bytes,
                    owner_kind="inform",
                    owner_id=inform_id,
                    source_channel="api",
                    filename=tts_path.name,
                    mime_type="audio/mpeg",
                )
                att_records.insert(0, tts_rec)
                eff_voice_note = True
                tts_synthesized = True
            finally:
                if tts_path is not None:
                    try:
                        tts_path.unlink(missing_ok=True)
                    except OSError:
                        pass

        # Ingest optional link_preview thumbnail into AttachmentStore
        norm_link_preview: dict[str, Any] | None = dict(link_preview) if link_preview else None
        if (
            norm_link_preview is not None
            and norm_link_preview.get("thumbnail_path")
            and not norm_link_preview.get("thumbnail_attachment_id")
        ):
            thumb_rec = await self._attachments.ingest_local_file(
                str(norm_link_preview["thumbnail_path"]),
                owner_kind="inform",
                owner_id=inform_id,
                source_channel="api",
            )
            norm_link_preview["thumbnail_attachment_id"] = thumb_rec.id

        # Normalize interaction_mode & reaction_actions
        norm_follow_up = _dump_action(follow_up)
        norm_reactions: dict[str, Any] = {}
        for k, v in (reaction_actions or {}).items():
            dumped = _dump_action(v)
            if dumped is not None:
                norm_reactions[str(k)] = dumped
        if interaction_mode == "confirm":
            norm_reactions.setdefault("👍", norm_follow_up or {"type": "ack"})
            norm_reactions.setdefault("👎", {"type": "ack"})

        norm_timeout_action = _dump_action(unread_timeout_action)
        norm_fields = [[str(k), str(v)] for k, v in (fields or [])]
        attachment_ids = [r.id for r in att_records]

        # Urgency resolution, workflow failure quietness/cooldown & work_complete suppression
        wf_failure_dag = _detect_workflow_failure_dag(
            source=source,
            caller_type=caller_type,
            tier=tier,
            title=title,
            idempotency_key=idempotency_key,
            metadata=meta_payload,
        )
        if urgency is not None:
            eff_urgency: AttentionUrgency = urgency
        elif wf_failure_dag is not None:
            wf_notif_cfg = self._cfg.notifications.workflows
            if wf_failure_dag in wf_notif_cfg.urgent_dags:
                eff_urgency = "urgent"
            else:
                eff_urgency = wf_notif_cfg.default_failure_urgency
        elif force_messenger:
            eff_urgency = "normal"
        else:
            eff_urgency = resolve_inform_urgency(tier, None)

        eff_target_channel: TargetChannel = (
            "messenger"
            if (force_messenger or (tts_synthesized and target_channel == "auto"))
            else target_channel
        )
        eff_body = (
            body
            if body.strip()
            else (
                voice_text.strip()
                if call_mutes_tts and voice_text
                else (f"[voice note] {voice_text.strip()}" if has_voice and voice_text else "")
            )
        )

        cooldown_suppressed = False
        if wf_failure_dag is not None:
            wf_notif_cfg = self._cfg.notifications.workflows
            if wf_notif_cfg.failure_cooldown_seconds > 0:
                err_hash = _workflow_failure_error_hash(title, eff_body)
                cooldown_suppressed, suppressed_count = await self._check_workflow_failure_cooldown(
                    dag_name=wf_failure_dag,
                    error_hash=err_hash,
                    cooldown_seconds=wf_notif_cfg.failure_cooldown_seconds,
                )
                meta_payload["dag_name"] = wf_failure_dag
                if cooldown_suppressed:
                    meta_payload["workflow_cooldown_suppressed"] = True
                    meta_payload["suppressed_count"] = suppressed_count

        if cooldown_suppressed:
            routing_target = "suppressed"
            routing_reason = "workflow_cooldown_suppressed"
            delivery_status: InformDeliveryStatus = "suppressed"
        elif tier == "work_complete" and not await self.is_work_complete_enabled():
            routing_target = "suppressed"
            routing_reason = "work_complete_suppressed"
            delivery_status = "suppressed"
        else:
            routing_target, routing_reason = self._presence.resolve_inform_target(
                target_channel=eff_target_channel,
                tier=tier,
                urgency=eff_urgency,
                attention=self._cfg.attention,
            )
            if routing_target == "attention_queue":
                delivery_status = self._queued_status_for(
                    target_channel=eff_target_channel,
                    routing_reason=routing_reason,
                )
            else:
                delivery_status = "delivered"

        # Persist inform row before outbound push so message_refs and callbacks always find it
        inform: dict[str, Any]
        if self._db is not None:
            row = await self._db.pool.fetchrow(
                """
                INSERT INTO principal_informs (
                    id, idempotency_key, source, caller_type, llm, session_id, session_title,
                    tier, urgency, title, body, fields, ui_surface,
                    interaction_mode, reaction_actions, follow_up, conversation_seed,
                    attachments, link_preview, render_preview_card,
                    voice_note, view_once, no_urgent,
                    target_channel, routing_target, routing_reason, delivery_status,
                    unread_timeout_seconds, unread_expires_at,
                    on_unread_timeout, unread_timeout_action, metadata
                )
                VALUES (
                    $1, $2, $3, $4, $5, $6, $7,
                    $8, $9, $10, $11, $12::jsonb, $13::jsonb,
                    $14, $15::jsonb, $16::jsonb, $17::jsonb,
                    $18::jsonb, $19::jsonb, $20,
                    $21, $22, $23,
                    $24, $25, $26, $27,
                    $28,
                    CASE WHEN $28::int IS NULL THEN NULL
                         ELSE now() + make_interval(secs => $28::double precision) END,
                    $29, $30::jsonb, $31::jsonb
                )
                RETURNING *
                """,
                inform_id,
                idempotency_key,
                source,
                caller_type,
                llm,
                session_id,
                session_title,
                tier,
                eff_urgency,
                title,
                eff_body,
                norm_fields,
                ui_surface,
                interaction_mode,
                norm_reactions,
                norm_follow_up,
                conversation_seed,
                attachment_ids,
                norm_link_preview,
                render_preview_card,
                eff_voice_note,
                view_once,
                no_urgent,
                eff_target_channel,
                routing_target,
                routing_reason,
                delivery_status,
                unread_timeout_seconds,
                on_unread_timeout,
                norm_timeout_action,
                meta_payload,
            )
            assert row is not None
            inform = _row_to_dict(row)
        else:
            inform = {
                "id": inform_id,
                "source": source,
                "caller_type": caller_type,
                "llm": llm,
                "session_id": session_id,
                "session_title": session_title,
                "tier": tier,
                "urgency": eff_urgency,
                "title": title,
                "body": eff_body,
                "fields": norm_fields,
                "ui_surface": ui_surface,
                "interaction_mode": interaction_mode,
                "reaction_actions": norm_reactions,
                "follow_up": norm_follow_up,
                "conversation_seed": conversation_seed,
                "attachments": attachment_ids,
                "link_preview": norm_link_preview,
                "render_preview_card": render_preview_card,
                "voice_note": eff_voice_note,
                "view_once": view_once,
                "no_urgent": no_urgent,
                "target_channel": eff_target_channel,
                "routing_target": routing_target,
                "routing_reason": routing_reason,
                "delivery_status": delivery_status,
                "unread_timeout_seconds": unread_timeout_seconds,
                "on_unread_timeout": on_unread_timeout,
                "unread_timeout_action": norm_timeout_action,
                "metadata": meta_payload,
            }

        # Deliver to active channel(s)
        if delivery_status == "delivered":
            final_target, final_status = await self._deliver_inform(
                inform,
                att_records=att_records,
                routing_target=routing_target,
                idempotency_key=idempotency_key,
            )
            if final_target != routing_target or final_status != delivery_status:
                routing_target = final_target
                delivery_status = final_status
                inform["routing_target"] = routing_target
                inform["delivery_status"] = delivery_status
                if self._db is not None:
                    await self._db.pool.execute(
                        """
                        UPDATE principal_informs
                        SET routing_target = $2, delivery_status = $3
                        WHERE id = $1
                        """,
                        inform_id,
                        routing_target,
                        delivery_status,
                    )

        await self._log_event(
            event_kind="inform_suppressed"
            if delivery_status == "suppressed"
            else ("inform_queued" if delivery_status.startswith("queued_") else "inform"),
            source=source,
            channel=routing_target,
            summary=f"[inform:{short_handle(inform_id)}:{tier}:{eff_urgency}] {(title or eff_body)[:240]}",
            payload={
                "inform_id": inform_id,
                "tier": tier,
                "urgency": eff_urgency,
                "routing_target": routing_target,
                "routing_reason": routing_reason,
                "delivery_status": delivery_status,
                "attachment_ids": attachment_ids,
            },
            caller_type=caller_type,
            llm=llm,
            session_id=session_id,
            session_title=session_title,
        )
        self._publish(
            "informs",
            {
                "inform_id": inform_id,
                "tier": tier,
                "urgency": eff_urgency,
                "delivery_status": delivery_status,
                "routing_target": routing_target,
            },
        )
        return {
            "ok": True,
            "inform_id": inform_id,
            "urgency": eff_urgency,
            "routing_target": routing_target,
            "routing_reason": routing_reason,
            "delivery_status": delivery_status,
            "attachment_ids": attachment_ids,
            "deduplicated": False,
            "inform": inform,
        }

    def _build_desktop_actions(self, inform: dict[str, Any]) -> list[tuple[str, str]]:
        inform_id = str(inform["id"])
        mode = str(inform.get("interaction_mode") or "none")
        actions: list[tuple[str, str]] = []
        if mode == "confirm":
            actions.append((f"react:{inform_id}:👍", "Confirm"))
            actions.append((f"react:{inform_id}:👎", "Dismiss"))
        elif mode == "reactions":
            raw = inform.get("reaction_actions") or {}
            if isinstance(raw, dict):
                for emoji, spec in list(raw.items())[:3]:
                    act_type = spec.get("type", "ack") if isinstance(spec, dict) else "ack"
                    label = f"{emoji} {act_type.capitalize()}"
                    actions.append((f"react:{inform_id}:{emoji}", label[:24]))
        return actions[:3]

    async def _send_to_desktop(
        self,
        inform: dict[str, Any],
        *,
        att_records: list[AttachmentRecord],
    ) -> int | None:
        inform_id = str(inform["id"])
        tier = str(inform.get("tier") or "info")
        is_urgent = str(inform.get("urgency") or "") == "urgent" or tier == "alert"
        raw_fields = inform.get("fields") or []
        fields_dict = (
            {str(k): str(v) for k, v in raw_fields}
            if isinstance(raw_fields, list)
            else (raw_fields if isinstance(raw_fields, dict) else None)
        )
        g_title, g_body = format_for_desktop(
            title=str(inform.get("title") or f"MyPAI ({inform.get('source', 'api')})"),
            body=str(inform.get("body") or ""),
            fields=fields_dict,
            source=str(inform.get("source") or "api"),
            kind="inform",
            high_risk=is_urgent,
        )
        att_ids = [r.id for r in att_records]
        image_atts = [r for r in att_records if r.to_dict().get("is_image")]
        preview_att_id = image_atts[0].id if len(image_atts) == 1 else None
        actions = self._build_desktop_actions(inform)
        nid = await self._desktop.send_notification(
            title=g_title,
            body=g_body,
            critical=is_urgent,
            app_icon=resolve_desktop_icon(
                title=str(inform.get("title") or ""),
                kind="inform",
                high_risk=is_urgent,
            ),
            actions=actions or None,
            request_id=inform_id,
            kind="inform",
            attachment_ids=att_ids or None,
            preview_attachment_id=preview_att_id,
        )
        if nid is not None and self._db is not None and hasattr(self._db, "save_message_ref"):
            await self._db.save_message_ref(
                channel="desktop",
                external_id=str(nid),
                target_kind="inform",
                target_id=inform_id,
                is_primary=True,
            )
        return nid

    async def _render_preview_card_attachment(self, inform: dict[str, Any]) -> str | None:
        """Render UiSurface (or summary card) PNG via Pillow and store it as a surface_card attachment."""
        from mypai.gateway.card_renderer import render_ui_surface_png

        inform_id = str(inform["id"])
        raw_surface = inform.get("ui_surface")
        surface_payload: dict[str, Any]
        if isinstance(raw_surface, dict) and raw_surface:
            surface_payload = raw_surface
        else:
            tier = str(inform.get("tier") or "info")
            tone = "bad" if tier == "alert" else ("ok" if tier == "work_complete" else "accent")
            components: list[dict[str, Any]] = [
                {"type": "badge", "label": tier.upper(), "tone": tone},
            ]
            body_text = str(inform.get("body") or "").strip()
            if body_text:
                components.append({"type": "text", "text": body_text[:1200]})
            raw_fields = inform.get("fields") or []
            rows: list[dict[str, str]] = []
            if isinstance(raw_fields, list):
                for entry in raw_fields:
                    if isinstance(entry, (list, tuple)) and len(entry) == 2:
                        rows.append({"key": str(entry[0]), "value": str(entry[1])})
            elif isinstance(raw_fields, dict):
                rows = [{"key": str(k), "value": str(v)} for k, v in raw_fields.items()]
            if rows:
                components.append({"type": "kv_table", "rows": rows[:12]})
            surface_payload = {
                "version": "a2ui/0.8",
                "surface_id": f"inform-{short_handle(inform_id)}",
                "title": str(inform.get("title") or inform.get("source") or "MyPAI"),
                "components": components,
            }
        try:
            png_bytes = render_ui_surface_png(surface_payload)
            rec = await self._attachments.store_bytes(
                png_bytes,
                owner_kind="surface_card",
                owner_id=inform_id,
                source_channel="api",
                filename=f"card-{short_handle(inform_id)}.png",
                mime_type="image/png",
            )
            return str(self._attachments.file_path(rec))
        except Exception:
            log.warning("Failed to render preview card PNG for inform %s", inform_id, exc_info=True)
            return None

    async def _build_signal_link_preview(self, inform: dict[str, Any]) -> dict[str, Any] | None:
        """Resolve link_preview dict for SignalChannel, generating a Pillow thumbnail when absent."""
        raw_lp = inform.get("link_preview")
        if not isinstance(raw_lp, dict):
            return None
        url = str(raw_lp.get("url") or "").strip()
        if not url:
            return None
        title = str(raw_lp.get("title") or url).strip()
        description = str(raw_lp.get("description") or "").strip() or None
        preview: dict[str, Any] = {"url": url, "title": title}
        if description:
            preview["description"] = description

        # 1. Existing stored attachment thumbnail
        thumb_att_id = raw_lp.get("thumbnail_attachment_id")
        if isinstance(thumb_att_id, str) and thumb_att_id.strip():
            rec = await self._attachments.get(thumb_att_id.strip())
            if rec is not None:
                p = self._attachments.file_path(rec)
                if p.is_file():
                    preview["image"] = str(p)
                    return preview

        # 2. Direct thumbnail_path on disk
        thumb_path_raw = raw_lp.get("thumbnail_path")
        if isinstance(thumb_path_raw, str) and thumb_path_raw.strip():
            p = Path(thumb_path_raw.strip()).expanduser()
            if p.is_file():
                preview["image"] = str(p)
                return preview

        # 3. Synthesize compact dark-theme Pillow link preview PNG
        try:
            from mypai.gateway.card_renderer import render_link_preview_png

            inform_id = str(inform["id"])
            png_bytes = render_link_preview_png(title=title, url=url, description=description)
            rec = await self._attachments.store_bytes(
                png_bytes,
                owner_kind="surface_card",
                owner_id=inform_id,
                source_channel="api",
                filename=f"preview-{short_handle(inform_id)}.png",
                mime_type="image/png",
            )
            preview["image"] = str(self._attachments.file_path(rec))
        except Exception:
            log.debug(
                "Could not render link preview thumbnail for inform %s",
                inform.get("id"),
                exc_info=True,
            )
        return preview

    async def _send_to_messenger(
        self,
        inform: dict[str, Any],
        *,
        att_records: list[AttachmentRecord],
        idempotency_key: str | None = None,
    ) -> int | None:
        inform_id = str(inform["id"])
        rendered = format_inform_for_messenger(inform)
        att_paths = [str(self._attachments.file_path(rec)) for rec in att_records]

        if bool(inform.get("render_preview_card")):
            card_path = await self._render_preview_card_attachment(inform)
            if card_path is not None:
                att_paths.append(card_path)

        signal_preview = await self._build_signal_link_preview(inform)
        if signal_preview and signal_preview["url"] not in rendered:
            rendered = f"{rendered}\n{signal_preview['url']}" if rendered else signal_preview["url"]

        res = await self._channel.send_message(
            rendered,
            attachments=att_paths or None,
            idempotency_key=idempotency_key or f"inform:{inform_id}",
            text_mode="styled",
            link_preview=signal_preview,
            voice_note=bool(inform.get("voice_note", False)),
            view_once=bool(inform.get("view_once", False)),
            no_urgent=bool(inform.get("no_urgent", False)),
        )
        if (
            res.sent_ts is not None
            and self._db is not None
            and hasattr(self._db, "save_message_ref")
        ):
            await self._db.save_message_ref(
                channel="messenger",
                external_id=str(res.sent_ts),
                target_kind="inform",
                target_id=inform_id,
                is_primary=True,
            )
        return res.sent_ts

    async def _deliver_inform(
        self,
        inform: dict[str, Any],
        *,
        att_records: list[AttachmentRecord],
        routing_target: str,
        idempotency_key: str | None = None,
    ) -> tuple[str, InformDeliveryStatus]:
        tier = str(inform.get("tier") or "info")
        is_urgent = str(inform.get("urgency") or "") == "urgent" or tier == "alert"

        async def _send_desktop() -> bool:
            nid = await self._send_to_desktop(inform, att_records=att_records)
            return nid is not None

        async def _send_messenger() -> bool:
            sent_ts = await self._send_to_messenger(
                inform,
                att_records=att_records,
                idempotency_key=idempotency_key,
            )
            return sent_ts is not None

        final_target, desktop_ok, messenger_ok = await deliver_with_desktop_fallback(
            routing_target=routing_target,
            presence=self._presence,
            config=self._cfg,
            is_urgent=is_urgent,
            send_desktop=_send_desktop,
            send_messenger=_send_messenger,
        )
        if final_target == "attention_queue":
            return "attention_queue", "queued_desktop"
        if desktop_ok or messenger_ok:
            return final_target, "delivered"
        return final_target, "failed"

    async def list_informs(
        self,
        *,
        unread_only: bool = False,
        delivery_status: str | None = None,
        tier: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if self._db is None:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if unread_only:
            clauses.append("read_at IS NULL")
        if delivery_status:
            params.append(delivery_status)
            clauses.append(f"delivery_status = ${len(params)}")
        if tier:
            params.append(tier)
            clauses.append(f"tier = ${len(params)}")
        params.append(max(1, min(limit, 200)))
        limit_param = f"${len(params)}"
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self._db.pool.fetch(
            f"""
            SELECT *
            FROM principal_informs
            {where}
            ORDER BY created_at DESC
            LIMIT {limit_param}
            """,
            *params,
        )
        return [_row_to_dict(r) for r in rows]

    async def get_inform(self, inform_id: str) -> dict[str, Any] | None:
        if self._db is None:
            return None
        row = await self._db.pool.fetchrow(
            "SELECT * FROM principal_informs WHERE id = $1",
            inform_id,
        )
        return _row_to_dict(row) if row is not None else None

    async def get_inform_by_message_ref(
        self, channel: str, external_id: str
    ) -> dict[str, Any] | None:
        if self._db is None or not hasattr(self._db, "lookup_message_ref"):
            return None
        ref = await self._db.lookup_message_ref(channel, str(external_id))
        if ref is None or ref.get("target_kind") != "inform":
            return None
        return await self.get_inform(str(ref["target_id"]))

    async def _close_desktop_notifications(self, inform_id: str) -> None:
        await close_desktop_for_entity(
            self._desktop,
            self._db,
            kind="inform",
            entity_id=inform_id,
        )

    async def _lookup_messenger_sent_ts(self, inform_id: str) -> int | None:
        if self._db is None or not hasattr(self._db, "list_message_refs"):
            return None
        for chan in ("messenger", "signal"):
            refs = await self._db.list_message_refs("inform", inform_id, channel=chan)
            if refs:
                ext = str(refs[0].get("external_id") or "")
                if ext.isdigit():
                    return int(ext)
        return None

    async def _sync_messenger_read(self, inform: dict[str, Any]) -> None:
        mode = self._cfg.signal.inform_read_action
        if mode == "none":
            return
        try:
            sent_ts = await self._lookup_messenger_sent_ts(str(inform["id"]))
            if sent_ts is None:
                return
            if mode == "react":
                await self._channel.send_reaction("✅", sent_ts)
            elif mode == "edit":
                rendered = format_inform_for_messenger(inform)
                await self._channel.send_message(
                    f"{rendered}\n\n✓ Read",
                    edit_timestamp=sent_ts,
                    text_mode="styled",
                )
        except Exception:
            log.debug("Signal inform read sync failed for %s", inform.get("id"), exc_info=True)

    async def delete_inform(self, inform_id: str) -> bool:
        if self._db is None:
            return False
        existing = await self.get_inform(inform_id)
        if existing is None:
            return False
        await self._close_desktop_notifications(inform_id)
        await self._attachments.delete_for_owner("inform", inform_id)
        await self._attachments.delete_for_owner("surface_card", inform_id)
        if hasattr(self._db, "delete_message_refs"):
            await self._db.delete_message_refs("inform", inform_id)
        await self._db.pool.execute("DELETE FROM principal_informs WHERE id = $1", inform_id)
        self._publish("informs", {"inform_id": inform_id, "deleted": True})
        return True

    async def mark_read(
        self,
        inform_id: str,
        *,
        read_channel: ReadChannel = "webui",
        actor: str | None = None,
        record_presence: bool = True,
        silent: bool = False,
    ) -> dict[str, Any] | None:
        """Mark an inform read, close GNOME notifications, fold timeline pill (if non-silent), and sync Signal."""
        if self._db is None:
            return None
        prev = await self.get_inform(inform_id)
        was_unread = prev is None or prev.get("read_at") is None
        db_channel = _db_read_channel(read_channel)
        row = await self._db.pool.fetchrow(
            """
            UPDATE principal_informs
            SET read_at = COALESCE(read_at, now()),
                read_channel = COALESCE(read_channel, $2)
            WHERE id = $1
            RETURNING *
            """,
            inform_id,
            db_channel,
        )
        if row is None:
            return None
        updated = _row_to_dict(row)
        await self._close_desktop_notifications(inform_id)
        if read_channel not in ("messenger", "signal"):
            await self._sync_messenger_read(updated)
        if record_presence:
            self._presence.record_interaction(surface_from_resolved_by(read_channel))
        if hasattr(self._db, "notify_request_resolved"):
            try:
                await self._db.notify_request_resolved("inform", inform_id)
            except Exception:
                pass
        self._publish(
            "informs",
            {
                "inform_id": inform_id,
                "read_channel": read_channel,
                "actor": actor,
                "silent": silent,
                "read_at": updated.get("read_at"),
                "unread_timeout_cancelled": bool(updated.get("unread_expires_at")),
            },
        )
        if not silent and was_unread:
            badge = short_handle(inform_id)
            headline = (
                str(updated.get("title") or "").strip()
                or (" ".join(str(updated.get("body") or "").split())[:120])
            )
            fold_line = f"✓ READ {badge} · {headline}" if headline else f"✓ READ {badge}"
            await append_timeline_fold(
                self._db,
                self._event_bus,
                kind="inform_ack",
                content=fold_line,
                source_channel=surface_from_resolved_by(read_channel),
                ref_entity_id=inform_id,
                meta={
                    "entity_kind": "inform",
                    "inform_id": inform_id,
                    "title": updated.get("title") or "",
                    "source": updated.get("source") or "",
                    "actor": actor,
                },
            )
        return updated

    async def mark_read_for_board_card(
        self,
        card_id: str,
        *,
        gates: tuple[str, ...] | None = None,
        read_channel: ReadChannel = "webui",
        actor: str | None = None,
        silent: bool = True,
    ) -> int:
        """Mark unread Work Board gate informs for *card_id* settled/read."""
        if self._db is None or not card_id:
            return 0
        if gates:
            rows = await self._db.pool.fetch(
                """
                SELECT id FROM principal_informs
                WHERE source = 'board'
                  AND read_at IS NULL
                  AND metadata->>'board_card_id' = $1
                  AND metadata->>'board_gate' = ANY($2::text[])
                """,
                card_id,
                list(gates),
            )
        else:
            rows = await self._db.pool.fetch(
                """
                SELECT id FROM principal_informs
                WHERE source = 'board'
                  AND read_at IS NULL
                  AND metadata->>'board_card_id' = $1
                """,
                card_id,
            )
        settled = 0
        for row in rows:
            res = await self.mark_read(
                str(row["id"]),
                read_channel=read_channel,
                actor=actor,
                record_presence=False,
                silent=silent,
            )
            if res is not None:
                settled += 1
        return settled

    async def react(
        self,
        inform_id: str,
        *,
        emoji: str,
        channel: ReadChannel = "ui",
        original_ts: int | None = None,
    ) -> dict[str, Any] | None:
        """Record an emoji reaction on an inform, mark read, and dispatch matched InformAction."""
        if self._db is None:
            return None
        inform = await self.get_inform(inform_id)
        if inform is None:
            return None

        actions_map = inform.get("reaction_actions") or {}
        if not isinstance(actions_map, dict):
            actions_map = {}
        matched_key = _normalize_emoji_key(emoji, actions_map)
        action = actions_map.get(matched_key) if matched_key is not None else None

        db_channel = _db_read_channel(channel)
        row = await self._db.pool.fetchrow(
            """
            UPDATE principal_informs
            SET reacted_emoji = $2,
                reacted_at = now(),
                reacted_channel = $3,
                read_at = COALESCE(read_at, now()),
                read_channel = COALESCE(read_channel, $3)
            WHERE id = $1
            RETURNING *
            """,
            inform_id,
            emoji,
            db_channel,
        )
        updated = _row_to_dict(row) if row is not None else inform

        await self._close_desktop_notifications(inform_id)
        if channel not in ("messenger", "signal"):
            await self._sync_messenger_read(updated)
        self._presence.record_interaction(surface_from_resolved_by(channel))

        action_result: dict[str, Any] = {"dispatched": False, "type": None}
        if isinstance(action, dict):
            action_result = await self.dispatch_action(
                action,
                inform=updated,
                trigger=f"react:{emoji}:{channel}",
                source_channel=channel,
                original_ts=original_ts,
            )

        if hasattr(self._db, "notify_request_resolved"):
            try:
                await self._db.notify_request_resolved("inform", inform_id)
            except Exception:
                pass
        self._publish(
            "informs",
            {
                "inform_id": inform_id,
                "reacted_emoji": emoji,
                "channel": channel,
                "action_type": action_result.get("type"),
            },
        )
        return {
            "ok": True,
            "inform_id": inform_id,
            "emoji": emoji,
            "matched": action is not None,
            "action": action_result,
            "inform": updated,
        }

    async def dispatch_action(
        self,
        action: dict[str, Any],
        *,
        inform: dict[str, Any],
        trigger: str,
        source_channel: ReadChannel | None = None,
        original_ts: int | None = None,
    ) -> dict[str, Any]:
        """Execute one of the 4 orthogonal InformAction types: ack, session, workflow, callback."""
        act_type = str(action.get("type") or "ack").strip().lower()
        inform_id = str(inform.get("id") or "")

        if act_type == "ack":
            return {"dispatched": True, "type": "ack"}

        if act_type == "session":
            prompt = str(action.get("prompt") or "").strip()
            if not prompt:
                return {"dispatched": False, "type": "session", "error": "Missing prompt"}
            quote_original = bool(action.get("quote_original", True))
            full_msg = (
                f'[Inform {short_handle(inform_id)}: "{inform.get("title") or inform.get("source")}"]\n'
                f"{inform.get('body', '')}\n\n[Follow-up ({trigger})]\n{prompt}"
                if quote_original
                else prompt
            )
            target_sid = action.get("session_id")
            if target_sid and self._mesh_pusher is not None:
                pid = parse_caller_pid(target_sid, None)
                if pid is not None:
                    receipt = await self._mesh_pusher.send_to_pid(pid, body=full_msg)
                    return {
                        "dispatched": receipt is not None,
                        "type": "session",
                        "target": f"pid:{pid}",
                        "receipt": receipt,
                    }

            session_name = (
                str(action.get("session") or "principal-chat").strip() or "principal-chat"
            )
            if self._sessions is None:
                return {
                    "dispatched": False,
                    "type": "session",
                    "error": "Session manager not configured",
                }
            if source_channel in ("messenger", "signal"):
                orig_ts = (
                    original_ts
                    if original_ts is not None
                    else await self._lookup_messenger_sent_ts(inform_id)
                )
                reply_quote_ts = orig_ts if (quote_original and orig_ts is not None) else None
                res = await self._sessions.send_session(
                    session_name,
                    message=full_msg,
                    mode="follow_up",
                    wait_reply=True,
                )
                reply_text = str(res.get("text") or "").strip() if isinstance(res, dict) else ""
                reply_sent = False
                if reply_text:
                    await self._channel.send_message(
                        format_markdown_for_signal(reply_text),
                        quote_ts=reply_quote_ts,
                        text_mode="styled",
                    )
                    reply_sent = True
                return {
                    "dispatched": True,
                    "type": "session",
                    "target": f"session:{session_name}",
                    "quote_ts": reply_quote_ts,
                    "reply_sent": reply_sent,
                    "result": res,
                }
            res = await self._sessions.send_session(
                session_name,
                message=full_msg,
                mode="follow_up",
                wait_reply=False,
            )
            return {
                "dispatched": True,
                "type": "session",
                "target": f"session:{session_name}",
                "result": res,
            }

        if act_type == "workflow":
            wf_name = str(action.get("workflow") or "").strip()
            if not wf_name or self._workflows is None:
                return {
                    "dispatched": False,
                    "type": "workflow",
                    "error": "Workflow trigger not configured or missing workflow name",
                }
            params = action.get("params")
            param_str = _format_workflow_params(params) if isinstance(params, dict) else ""
            reply = await self._workflows.trigger(wf_name, param_str)
            return {
                "dispatched": True,
                "type": "workflow",
                "workflow": wf_name,
                "reply": reply,
            }

        if act_type == "callback":
            raw_url = str(action.get("callback_url") or "").strip()
            try:
                url = validate_callback_url(raw_url)
            except ValueError as exc:
                return {"dispatched": False, "type": "callback", "error": str(exc)}
            if not url:
                return {"dispatched": False, "type": "callback", "error": "Missing callback_url"}

            payload = {
                "inform_id": inform_id,
                "trigger": trigger,
                "reacted_emoji": inform.get("reacted_emoji"),
                "payload": action.get("payload") or {},
            }
            delivered, last_err = await deliver_callback_with_retry(
                url=url,
                payload=payload,
                http_client=self._client,
                workflows=self._workflows,
                dagu_decision="approved",
                dagu_note=f"inform:{inform_id}:{trigger}",
                log_label=f"Inform callback {inform_id}",
            )
            return {
                "dispatched": delivered,
                "type": "callback",
                "callback_url": url,
                **({"error": last_err} if not delivered and last_err else {}),
            }

        return {"dispatched": False, "type": act_type, "error": f"Unknown action type: {act_type}"}

    async def escalate_unread_inform(self, inform: dict[str, Any]) -> bool:
        """Escalate an unread inform to messenger (bypassing sticky/desktop unless silent)."""
        tier = str(inform.get("tier") or "info")
        is_urgent = str(inform.get("urgency") or "") == "urgent" or tier == "alert"
        if not should_fallback_to_messenger(self._presence, self._cfg, is_urgent=is_urgent):
            return False
        att_ids = list(inform.get("attachments") or [])
        att_records = await self._attachments.get_many(att_ids) if att_ids else []
        sent_ts = await self._send_to_messenger(
            inform,
            att_records=att_records,
            idempotency_key=f"inform-escalate:{inform['id']}",
        )
        return sent_ts is not None

    async def reap_unread_timeouts(self) -> list[dict[str, Any]]:
        """Fire overdue unread_timeout policies on unread informs (called by LifecycleEngine)."""
        if self._db is None:
            return []
        rows = await self._db.pool.fetch(
            """
            UPDATE principal_informs
            SET unread_timeout_fired_at = now()
            WHERE read_at IS NULL
              AND unread_timeout_fired_at IS NULL
              AND unread_expires_at IS NOT NULL
              AND unread_expires_at <= now()
            RETURNING *
            """
        )
        fired = [_row_to_dict(r) for r in rows]
        for item in fired:
            policy = str(item.get("on_unread_timeout") or "noop")
            try:
                if policy == "callback":
                    act = item.get("unread_timeout_action")
                    if isinstance(act, dict):
                        await self.dispatch_action(act, inform=item, trigger="unread_timeout")
                elif policy == "escalate_messenger":
                    await self.escalate_unread_inform(item)
            except Exception:
                log.warning(
                    "Unread timeout handler (%s) failed for inform %s",
                    policy,
                    item.get("id"),
                    exc_info=True,
                )
        return fired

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
            log.debug("Could not persist inform gateway event", exc_info=True)
