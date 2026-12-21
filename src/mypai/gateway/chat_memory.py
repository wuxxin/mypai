"""Chat memory persistence, hybrid RRF recall, orphan recovery, and ephemeral restart context."""

from __future__ import annotations

import base64
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Literal

import httpx

from mypai.defaults import DEFAULT_HTTP_TIMEOUT_SECONDS, default_prompts_dir
from mypai.gateway.attachments import is_inline_safe_mime
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.ids import short_handle
from mypai.gateway.media import StagedAttachment
from mypai.rpc.process import iso_utc

if TYPE_CHECKING:
    from mypai.gateway.informs import InformService

log = logging.getLogger(__name__)

MAX_INLINE_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MiB cap for base64 RPC frames

ChatChannelName = Literal["messenger", "ui", "terminal"]

_GATEWAY_CONTEXT_RE = re.compile(
    r"<gateway-context>.*?</gateway-context>\s*",
    re.DOTALL | re.IGNORECASE,
)
_INFORM_HANDOFF_RE = re.compile(
    r"<inform-handoff[^>]*>.*?</inform-handoff>\s*",
    re.DOTALL | re.IGNORECASE,
)
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>\s*", re.DOTALL | re.IGNORECASE)


def normalize_source_channel(raw: str | None) -> ChatChannelName:
    """Normalize inbound/surface channel names to the DB CHECK allowlist (messenger|ui|terminal)."""
    clean = (raw or "").strip().lower()
    if clean == "ui":
        return "ui"
    if clean == "terminal":
        return "terminal"
    return "messenger"


def strip_ephemeral_context(text: str) -> str:
    """Defensively strip any ephemeral <gateway-context> or <inform-handoff> tags from text."""
    cleaned = _GATEWAY_CONTEXT_RE.sub("", text)
    cleaned = _INFORM_HANDOFF_RE.sub("", cleaned)
    return cleaned.strip()


def load_prompt_asset(filename: str) -> str:
    """Load a canonical prompt file from ~/.omp/agent/prompts/ (fail closed if missing or empty)."""
    path = default_prompts_dir() / filename
    if not path.is_file():
        raise FileNotFoundError(
            f"Canonical prompt asset not found: {path} "
            "(deploy via `sandbox-ctl install mypai --new-config-from .` or set MYPAI_PROMPTS_DIR)"
        )
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"Canonical prompt asset is empty: {path}")
    return text


def _summary_prompt() -> str:
    """Return the canonical session summarization prompt."""
    return load_prompt_asset("session-summary.md")


def parse_summary_json(raw: str) -> tuple[str, list[str]]:
    """Parse JSON summary output with graceful plain-text fallback."""
    cleaned = _THINK_BLOCK_RE.sub("", raw).strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if len(lines) >= 2:
            cleaned = "\n".join(lines[1:-1] if lines[-1].strip().startswith("```") else lines[1:])
            cleaned = cleaned.strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict) and isinstance(parsed.get("summary"), str):
            summary = parsed["summary"].strip()
            raw_topics = parsed.get("topics")
            topics = (
                [str(t).strip() for t in raw_topics if str(t).strip()][:12]
                if isinstance(raw_topics, list)
                else []
            )
            if summary:
                return summary, topics
    except json.JSONDecodeError:
        pass
    return cleaned or "(empty session)", []


def encode_rpc_images(attachments: list[StagedAttachment] | None) -> list[dict[str, Any]]:
    """Convert staged image/* attachments into omp RPC ImageContent objects."""
    if not attachments:
        return []
    images: list[dict[str, Any]] = []
    for att in attachments:
        if not att.mime_type.lower().startswith("image/"):
            continue
        if not att.file_path.is_file():
            continue
        try:
            raw = att.file_path.read_bytes()
        except OSError:
            continue
        if len(raw) > MAX_INLINE_IMAGE_BYTES:
            log.info(
                "Skipping inline base64 for oversized image %s (%d bytes)", att.file_path, len(raw)
            )
            continue
        images.append(
            {
                "type": "image",
                "data": base64.b64encode(raw).decode("ascii"),
                "mimeType": att.mime_type.split(";")[0].strip(),
            }
        )
    return images


def format_attachments_note(attachments: list[StagedAttachment] | None) -> str:
    if not attachments:
        return ""
    lines = ["[Staged attachments]"]
    for att in attachments:
        att_id_part = f"id={att.id}, " if att.id else ""
        lines.append(f"- {att.file_path} ({att_id_part}{att.mime_type}, {att.size_bytes} bytes)")
    return "\n".join(lines)


def attachments_to_json(attachments: list[StagedAttachment] | None) -> list[dict[str, Any]]:
    if not attachments:
        return []
    out: list[dict[str, Any]] = []
    for att in attachments:
        mime = att.mime_type.split(";")[0].strip().lower()
        out.append(
            {
                "id": att.id,
                "filename": att.file_path.name,
                "file_path": str(att.file_path),
                "mime_type": att.mime_type,
                "size_bytes": att.size_bytes,
                "envelope_ts": att.envelope_ts,
                "is_image": mime.startswith("image/") and is_inline_safe_mime(mime),
                "inline": is_inline_safe_mime(mime),
            }
        )
    return out


def _compact_ts(raw: Any) -> str:
    """Format a datetime or ISO timestamp into compact UTC YYYY-MM-DD HH:MMZ."""
    dt: datetime | None = None
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        except ValueError:
            return raw.strip()[:19]
    if dt is None:
        return ""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%MZ")


def _parse_iso_dt(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def build_inform_handoff_prefix(inform: dict[str, Any]) -> str:
    """Build an ephemeral <inform-handoff> prompt prefix with full inform body & conversation_seed.

    Strictly ephemeral: injected only into the LLM prompt for this turn, never persisted into
    ``principal_chat_turns`` or fed to long-term summary prompts.
    """
    inform_id = str(inform.get("id") or "").strip()
    badge = short_handle(inform_id) if inform_id else ""
    source = str(inform.get("source") or "inform").strip()
    tier = str(inform.get("tier") or "info").strip()
    title = str(inform.get("title") or "").strip()
    body = str(inform.get("body") or "").strip()
    created_at = _compact_ts(inform.get("created_at"))

    header_bits = [bit for bit in (badge or inform_id, tier, f"source={source}", created_at) if bit]
    lines: list[str] = [f'<inform-handoff id="{inform_id}">']
    lines.append(f"Inform ({' | '.join(header_bits)})")
    if title:
        lines.append(f"Title: {title}")
    if body:
        lines.append(f"Body:\n{body}")

    raw_fields = inform.get("fields")
    if isinstance(raw_fields, list) and raw_fields:
        field_lines: list[str] = []
        for entry in raw_fields:
            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                field_lines.append(f"- {entry[0]}: {entry[1]}")
        if field_lines:
            lines.append("Fields:\n" + "\n".join(field_lines))
    elif isinstance(raw_fields, dict) and raw_fields:
        field_lines = [f"- {k}: {v}" for k, v in raw_fields.items()]
        lines.append("Fields:\n" + "\n".join(field_lines))

    raw_seed = inform.get("conversation_seed")
    if isinstance(raw_seed, dict) and raw_seed:
        topic = str(raw_seed.get("topic") or "").strip()
        context_ref = raw_seed.get("context_ref")
        system_hint = str(raw_seed.get("system_hint") or "").strip()
        seed_lines: list[str] = []
        if topic:
            seed_lines.append(f"Topic: {topic}")
        if context_ref:
            seed_lines.append(f"Context Ref: {json.dumps(context_ref, ensure_ascii=False)}")
        if system_hint:
            seed_lines.append(f"Hint: {system_hint}")
        if seed_lines:
            lines.append("Conversation Seed:\n" + "\n".join(seed_lines))

    lines.append("</inform-handoff>")
    return "\n".join(lines)


def build_summary_transcript(turns: list[dict[str, Any]], *, max_turns: int = 40) -> str:
    """Build a clean principal/assistant transcript for summarization (never includes <gateway-context>)."""
    lines: list[str] = []
    for turn in turns[-max_turns:]:
        role = str(turn.get("role") or "")
        if role not in ("principal", "assistant"):
            continue
        clean = strip_ephemeral_context(str(turn.get("content") or ""))
        if not clean:
            continue
        lines.append(f"{role}: {clean[:600]}")
    return "\n".join(lines)


def _extract_last_turn_pair(recent_turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the most recent principal input + assistant output pair in chronological order."""
    last_principal_idx: int | None = None
    last_assistant_idx: int | None = None
    for idx in range(len(recent_turns) - 1, -1, -1):
        role = str(recent_turns[idx].get("role") or "")
        if role == "assistant" and last_assistant_idx is None:
            last_assistant_idx = idx
        elif role == "principal" and last_principal_idx is None:
            if last_assistant_idx is None or idx < last_assistant_idx:
                last_principal_idx = idx
        if last_principal_idx is not None and last_assistant_idx is not None:
            break

    picked: list[tuple[int, dict[str, Any]]] = []
    if last_principal_idx is not None:
        picked.append((last_principal_idx, recent_turns[last_principal_idx]))
    if last_assistant_idx is not None:
        picked.append((last_assistant_idx, recent_turns[last_assistant_idx]))
    picked.sort(key=lambda item: item[0])
    return [item[1] for item in picked]


async def embed_text(
    config: GatewayConfig,
    client: httpx.AsyncClient,
    text: str,
) -> list[float] | None:
    """Embed clean turn/summary text via local inference router (never embeds <gateway-context>)."""
    clean = strip_ephemeral_context(text)
    if not clean:
        return None
    url = f"{config.router_base_url.rstrip('/')}/embeddings"
    try:
        resp = await client.post(
            url,
            json={"model": config.chat_embedding_model, "input": clean[:8000]},
            headers={"X-Client-Id": "mypai"},
            timeout=10.0,
        )
        resp.raise_for_status()
        payload = resp.json()
        data = payload.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            vec = data[0].get("embedding")
            if isinstance(vec, list) and vec:
                return [float(x) for x in vec]
    except Exception as exc:
        log.debug("Embedding call unavailable (%s); falling back to pgroonga-only", exc)
    return None


async def embed_turn(
    config: GatewayConfig,
    db: GatewayDatabase | None,
    client: httpx.AsyncClient,
    turn_id: int,
    text: str,
) -> None:
    """Compute and persist embedding for a stored turn (defensively strips ephemeral context)."""
    if db is None:
        return
    vec = await embed_text(config, client, text)
    if vec is not None:
        try:
            await db.update_chat_turn_embedding(turn_id, vec)
        except Exception:
            log.debug("Failed to persist turn embedding for id=%d", turn_id, exc_info=True)


async def persist_chat_turn(
    db: GatewayDatabase | None,
    *,
    session_id: str,
    source_channel: str,
    role: Literal["principal", "assistant"],
    content: str,
    attachments: list[dict[str, Any]] | None = None,
) -> int | None:
    """Persist one clean principal/assistant chat turn (strictly forbids <gateway-context>)."""
    if db is None:
        return None
    clean_content = strip_ephemeral_context(content)
    norm_src = normalize_source_channel(source_channel)
    return await db.insert_chat_turn(
        session_id=session_id,
        source_channel=norm_src,
        role=role,
        content=clean_content,
        attachments=attachments,
    )


def resolve_summary_model(config: GatewayConfig) -> str:
    """Resolve chat summarization model, preferring ``chat.summary_model`` (``nanbeige4.3-3b``)."""
    fields_set = getattr(config, "model_fields_set", set())
    if "chat_summary_model" in fields_set and config.chat_summary_model.strip():
        raw = config.chat_summary_model.strip()
    elif getattr(config, "chat", None) is not None and config.chat.summary_model.strip():
        raw = config.chat.summary_model.strip()
    else:
        raw = config.chat_summary_model.strip() or "nanbeige4.3-3b"
    return raw.removeprefix("llama.cpp/")


async def summarize_transcript_via_router(
    config: GatewayConfig,
    client: httpx.AsyncClient,
    transcript: str,
) -> str | None:
    """Summarize a clean conversation transcript via local router using _summary_prompt()."""
    clean_transcript = strip_ephemeral_context(transcript)
    if not clean_transcript:
        return None
    url = f"{config.router_base_url.rstrip('/')}/chat/completions"
    model = resolve_summary_model(config)
    try:
        resp = await client.post(
            url,
            json={
                "model": model,
                "temperature": 0.2,
                "reasoning_effort": "none",
                "reasoning_budget": 0,
                "chat_template_kwargs": {"enable_thinking": False},
                "messages": [
                    {
                        "role": "system",
                        "content": _summary_prompt(),
                    },
                    {"role": "user", "content": clean_transcript[:12000]},
                ],
            },
            headers={"X-Client-Id": "mypai"},
            timeout=DEFAULT_HTTP_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        payload = resp.json()
        choices = payload.get("choices")
        if isinstance(choices, list) and choices:
            msg = choices[0].get("message")
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                return msg["content"].strip()
    except Exception as exc:
        log.debug("Router summary call failed (will retry later): %s", exc)
    return None


async def summarize_session_from_db(
    config: GatewayConfig,
    db: GatewayDatabase | None,
    client: httpx.AsyncClient,
    *,
    session_id: str,
    turn_count: int,
    started_at: datetime,
    ended_at: datetime,
) -> bool:
    """Summarize a session from clean persisted principal_chat_turns only (zero <gateway-context>)."""
    if db is None:
        return False
    turns = await db.fetch_session_turns(session_id)
    if not turns:
        return False
    transcript = build_summary_transcript(turns)
    if not transcript:
        return False
    summary_raw = await summarize_transcript_via_router(config, client, transcript)
    if not summary_raw:
        return False
    summary_text, topics = parse_summary_json(summary_raw)
    vec = await embed_text(config, client, summary_text)
    await db.upsert_chat_summary(
        session_id=session_id,
        summary_text=summary_text,
        topics=topics,
        turn_count=max(turn_count, len(turns)),
        started_at=started_at,
        ended_at=ended_at,
        embedding=vec,
    )
    return True


async def reconcile_orphaned_sessions(
    config: GatewayConfig,
    db: GatewayDatabase | None,
    client: httpx.AsyncClient,
    *,
    active_session_id: str | None = None,
) -> int:
    """Startup crash-recovery: summarize any unsummarized past sessions from clean stored turns."""
    if db is None:
        return 0
    try:
        orphans = await db.fetch_orphaned_sessions()
    except Exception as exc:
        log.debug("Orphan session scan skipped: %s", exc)
        return 0

    recovered = 0
    for orphan in orphans:
        sid = str(orphan["session_id"])
        if active_session_id is not None and sid == active_session_id:
            continue
        try:
            turns = await db.fetch_session_turns(sid)
            if not turns:
                continue
            transcript = build_summary_transcript(turns)
            if not transcript:
                continue
            summary_raw = await summarize_transcript_via_router(config, client, transcript)
            if not summary_raw:
                # Local router offline at boot — leave intact so a future pass can retry
                continue
            summary_text, topics = parse_summary_json(summary_raw)
            vec = await embed_text(config, client, summary_text)
            await db.upsert_chat_summary(
                session_id=sid,
                summary_text=summary_text,
                topics=topics,
                turn_count=int(orphan["turn_count"]),
                started_at=orphan["started_at"],
                ended_at=orphan["ended_at"],
                embedding=vec,
            )
            recovered += 1
            log.info("Recovered orphaned chat session %s (%d turns)", sid, orphan["turn_count"])
        except Exception as exc:
            log.warning("Orphan recovery failed for %s: %s", sid, exc)
    return recovered


async def fetch_unseen_gateway_activity(
    db: GatewayDatabase | None,
    last_seen_event_id: int,
) -> tuple[str, int]:
    """Fetch operational gateway events since last warm turn, returning (formatted_block, new_watermark)."""
    if db is None:
        return "", last_seen_event_id
    try:
        events = await db.fetch_gateway_events_since(last_seen_event_id)
    except Exception:
        events = []
    if not events:
        return "", last_seen_event_id
    new_wm = max(last_seen_event_id, max(int(e["id"]) for e in events))
    lines = ["[Gateway activity since last message]"]
    for ev in events:
        ts_str = _compact_ts(ev.get("created_at"))
        ts_prefix = f"{ts_str} " if ts_str else ""
        lines.append(f"- {ts_prefix}{ev['summary']}")
    return "\n".join(lines), new_wm


async def _fetch_recent_informs_window(
    informs: InformService | None,
    db: GatewayDatabase | None,
    *,
    hours: int,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """Fetch informs from the last ``hours`` hours (ascending chronological order)."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max(1, int(hours)))
    items: list[dict[str, Any]] = []
    if informs is not None and hasattr(informs, "list_informs"):
        try:
            raw = await informs.list_informs(limit=max(limit, 50))
            for inf in raw:
                dt = _parse_iso_dt(inf.get("created_at"))
                if dt is None or dt >= cutoff:
                    items.append(inf)
            items.reverse()
            return items[-limit:]
        except Exception:
            log.debug("Could not list informs via InformService for restart context", exc_info=True)
    if db is not None and hasattr(db, "pool"):
        try:
            rows = await db.pool.fetch(
                """
                SELECT id, source, tier, title, body, delivery_status, read_at, reacted_emoji, created_at
                FROM principal_informs
                WHERE created_at >= now() - make_interval(hours => $1)
                ORDER BY created_at ASC
                LIMIT $2
                """,
                max(1, int(hours)),
                limit,
            )
            return [dict(r) for r in rows]
        except Exception:
            log.debug("Could not query principal_informs window for restart context", exc_info=True)
    return []


async def build_restart_gateway_context(
    *,
    config: GatewayConfig,
    db: GatewayDatabase | None,
    client: httpx.AsyncClient,
    query_text: str,
    current_session_id: str | None = None,
    previous_session_id: str | None = None,
    previous_session_file: str | None = None,
    informs: InformService | None = None,
    last_seen_event_id: int = 0,
) -> tuple[str, int]:
    """Build strictly ephemeral ``<gateway-context>...</gateway-context>`` for an idle restart.

    Contains:
    1. Compact summary / hybrid RRF recall of prior decisions, facts, tasks, and open threads.
    2. Timestamped gateway inform & event feed for the last ``config.chat.restart_context_hours``.
    3. Last principal input + assistant output turn pair.
    4. ``previous_session_id`` (and optional ``previous_session_file`` if known).

    Returns ``(context_xml_block, updated_last_seen_event_id)``.
    """
    sections: list[str] = []
    new_watermark = last_seen_event_id
    eff_prev_sid = previous_session_id

    if db is not None:
        # 1. Compact summary + hybrid RRF recall
        clean_query = query_text.strip()
        query_vec = await embed_text(config, client, clean_query) if clean_query else None
        try:
            recalled = await db.hybrid_rrf_recall(
                query_text=clean_query,
                query_embedding=query_vec,
                summary_limit=config.chat_recall_summary_limit,
                turn_limit=config.chat_recall_turn_limit,
                exclude_session_id=current_session_id,
            )
        except Exception as exc:
            log.warning("Hybrid RRF recall failed: %s", exc)
            recalled = {"summaries": [], "turns": []}

        summaries = recalled.get("summaries") or []
        if summaries:
            lines = ["[Recalled past chat session summaries]"]
            for s in summaries:
                topics = ", ".join(s.get("topics") or [])
                tag = f" ({topics})" if topics else ""
                lines.append(f"- Session {s['session_id']}{tag}:\n{s['summary_text']}")
            sections.append("\n".join(lines))

        old_turns = recalled.get("turns") or []
        if old_turns:
            lines = ["[Recalled relevant earlier turns]"]
            for t in old_turns:
                ch = t.get("source_channel") or "messenger"
                ts_str = _compact_ts(t.get("created_at"))
                ts_bit = f" {ts_str}" if ts_str else ""
                content = strip_ephemeral_context(str(t.get("content") or ""))[:400]
                lines.append(f"- [{ch}{ts_bit}] {t['role']}: {content}")
            sections.append("\n".join(lines))

        # 2. Timestamped gateway inform & event feed (last restart_context_hours)
        hours = max(1, int(config.chat.restart_context_hours))
        recent_informs = await _fetch_recent_informs_window(informs, db, hours=hours)
        try:
            window_events = (
                await db.fetch_gateway_events_window(hours=hours, limit=50)
                if hasattr(db, "fetch_gateway_events_window")
                else await db.fetch_gateway_events_since(last_seen_event_id)
            )
        except Exception:
            window_events = []

        if window_events:
            new_watermark = max(new_watermark, max(int(e["id"]) for e in window_events))

        seen_inform_ids: set[str] = set()
        feed_entries: list[tuple[str, str]] = []
        for inf in recent_informs:
            inf_id = str(inf.get("id") or "")
            if inf_id:
                seen_inform_ids.add(inf_id)
            ts_iso = str(iso_utc(_parse_iso_dt(inf.get("created_at"))) or "")
            ts_lbl = _compact_ts(inf.get("created_at"))
            badge = short_handle(inf_id) if inf_id else "inform"
            tier = str(inf.get("tier") or "info")
            status_bits: list[str] = [tier]
            if inf.get("delivery_status") == "suppressed":
                status_bits.append("suppressed")
            elif inf.get("read_at"):
                status_bits.append("read")
            else:
                status_bits.append("unread")
            if inf.get("reacted_emoji"):
                status_bits.append(f"reacted:{inf['reacted_emoji']}")
            title = str(inf.get("title") or "").strip()
            body_snip = " ".join(str(inf.get("body") or "").split())[:220]
            headline = f"{title} — {body_snip}" if title and body_snip else (title or body_snip)
            feed_entries.append(
                (
                    ts_iso,
                    f"- [{ts_lbl}] inform {badge} ({', '.join(status_bits)}, src={inf.get('source', 'api')}): {headline}",
                )
            )

        for ev in window_events:
            raw_payload = ev.get("payload")
            ev_inform_id = (
                str(raw_payload.get("inform_id") or "") if isinstance(raw_payload, dict) else ""
            )
            if ev_inform_id and ev_inform_id in seen_inform_ids:
                continue
            ts_iso = str(iso_utc(_parse_iso_dt(ev.get("created_at"))) or "")
            ts_lbl = _compact_ts(ev.get("created_at"))
            feed_entries.append((ts_iso, f"- [{ts_lbl}] {ev.get('summary', '')}"))

        if feed_entries:
            feed_entries.sort(key=lambda item: item[0])
            lines = [f"[Gateway informs & events (last {hours}h)]"]
            lines.extend(line for _, line in feed_entries[-40:])
            sections.append("\n".join(lines))

        # 3. Last principal input + assistant output turn pair
        try:
            recent = await db.fetch_recent_chat_turns(limit=max(6, config.chat_recent_turn_limit))
        except Exception:
            recent = []
        if recent:
            if eff_prev_sid is None:
                for row in reversed(recent):
                    row_sid = str(row.get("session_id") or "").strip()
                    if row_sid and row_sid != current_session_id and row_sid != "gateway":
                        eff_prev_sid = row_sid
                        break
            pair = _extract_last_turn_pair(recent)
            if pair:
                lines = ["[Last turn pair]"]
                for t in pair:
                    ch = t.get("source_channel") or "messenger"
                    ts_lbl = _compact_ts(t.get("created_at"))
                    ts_bit = f" {ts_lbl}" if ts_lbl else ""
                    content = strip_ephemeral_context(str(t.get("content") or ""))[:600]
                    lines.append(f"- [{ch}{ts_bit}] {t['role']}: {content}")
                sections.append("\n".join(lines))

    # 4. Previous session ID (and optional session JSONL file)
    if eff_prev_sid or previous_session_file:
        cont_lines = ["[Session continuity]"]
        if eff_prev_sid:
            cont_lines.append(f"previous_session_id: {eff_prev_sid}")
        if previous_session_file:
            cont_lines.append(f"previous_session_file: {previous_session_file}")
        cont_lines.append(
            "Use the `chat-history-recall` skill (GET /v1/chat/turns?session_id=<previous_session_id>&q=...) "
            "if you need earlier turns from the previous session."
        )
        sections.append("\n".join(cont_lines))

    if not sections:
        return "", new_watermark

    body = "\n\n".join(sections)
    return f"<gateway-context>\n{body}\n</gateway-context>", new_watermark
