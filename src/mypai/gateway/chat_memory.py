"""Chat memory persistence, hybrid RRF recall, orphan recovery, and ephemeral restart context."""

from __future__ import annotations

import base64
import inspect
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Literal

import httpx

from mypai.gateway.attachments import is_inline_safe_mime
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.media import StagedAttachment
from mypai.http_clients import strip_code_fence
from mypai.ids import PREFIX_INFORM, resolve_handle, short_handle
from mypai.prompts import load_prompt_asset
from mypai.rpc.process import iso_utc

if TYPE_CHECKING:
    from mypai.gateway.board import BoardService
    from mypai.gateway.events import UiEventBus
    from mypai.gateway.gateway_llm import GatewayLlmRunner
    from mypai.gateway.informs import InformService

log = logging.getLogger(__name__)

MAX_INLINE_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MiB cap for base64 RPC frames
DEFAULT_FRICTION_DISTILL_MAX_TOKENS = 2048
DEFAULT_SESSION_SUMMARY_MAX_TOKENS = 384
DEFAULT_SESSION_SUMMARY_TIMEOUT_SECONDS = 90.0
STATE_KEY_FRICTION_CAPTURE = "chat_friction_capture_enabled"

ChatChannelName = Literal["webui", "console", "signal"]
ChatTurnKind = Literal[
    "chat",
    "slash_command",
    "starter",
    "action_resolution",
    "inform_ack",
    "media_inbound",
]

_GATEWAY_CONTEXT_RE = re.compile(
    r"<gateway-context>.*?</gateway-context>\s*",
    re.DOTALL | re.IGNORECASE,
)
_INFORM_HANDOFF_RE = re.compile(
    r"<inform-handoff[^>]*>.*?</inform-handoff>\s*",
    re.DOTALL | re.IGNORECASE,
)
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>\s*", re.DOTALL | re.IGNORECASE)
_INFORM_REF_RE = re.compile(r"\bIN-[0-9a-fA-F-]{4,36}\b", re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

_FRICTION_DISTILL_SYSTEM_PROMPT = (
    "Internal maintenance: Extract concrete engineering/workflow FRICTION (redundant tool calls, "
    "retries, bad parameters, missing schema/doc examples) and ISSUES (unrelated errors spotted "
    "mid-task) from the transcript. Ignore normal chat or completed tasks with zero friction. "
    "Respond ONLY with valid JSON: "
    '{"items": [{"kind": "friction"|"issue", "title": "<concise <=90 chars>", '
    '"description": "<actionable problem + suggested fix>", "evidence": "<short quote/signal>"}]}. '
    'Return {"items": []} if nothing worth filing occurred.'
)


def normalize_source_channel(raw: str | None) -> ChatChannelName:
    """Normalize surface channel names to the DB CHECK allowlist (webui|console|signal)."""
    clean = (raw or "").strip().lower()
    if clean == "console":
        return "console"
    if clean in ("webui", "ui", "terminal"):
        return "webui"
    if clean in ("signal", "messenger"):
        return "signal"
    return "signal"


def strip_ephemeral_context(text: str) -> str:
    """Defensively strip any ephemeral <gateway-context> or <inform-handoff> tags from text."""
    cleaned = _GATEWAY_CONTEXT_RE.sub("", text)
    cleaned = _INFORM_HANDOFF_RE.sub("", cleaned)
    return cleaned.strip()


def _summary_prompt() -> str:
    """Return the canonical session summarization prompt."""
    return load_prompt_asset("session-summary.md")


def parse_summary_json(raw: str) -> tuple[str, list[str]]:
    """Parse JSON summary output with graceful plain-text fallback."""
    cleaned = strip_code_fence(_THINK_BLOCK_RE.sub("", raw))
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
    client: httpx.AsyncClient | None,
    text: str,
    *,
    gateway_llm: GatewayLlmRunner | None = None,
    db: GatewayDatabase | None = None,
) -> list[float] | None:
    """Embed clean turn/summary text via ``GatewayLlmRunner`` (never embeds ``<gateway-context>``)."""
    clean = strip_ephemeral_context(text)
    if not clean:
        return None
    from mypai.gateway.gateway_llm import GatewayLlmRunner

    runner = gateway_llm or GatewayLlmRunner(config, db=db)
    try:
        res = await runner.embeddings(
            text=clean[:8000],
            model=config.chat_embedding_model,
            actor="chat_memory:embed",
            client_id="mypai",
            timeout=10.0,
            http_client=client,
        )
        return res.embedding
    except Exception as exc:
        log.debug("Embedding call unavailable (%s); falling back to pgroonga-only", exc)
    return None


async def embed_turn(
    config: GatewayConfig,
    db: GatewayDatabase | None,
    client: httpx.AsyncClient | None,
    turn_id: int,
    text: str,
    *,
    gateway_llm: GatewayLlmRunner | None = None,
) -> None:
    """Compute and persist embedding for a stored turn (defensively strips ephemeral context)."""
    if db is None:
        return
    vec = await embed_text(config, client, text, gateway_llm=gateway_llm, db=db)
    if vec is not None:
        try:
            await db.update_chat_turn_embedding(turn_id, vec)
        except Exception:
            log.debug("Failed to persist turn embedding for id=%d", turn_id, exc_info=True)


async def persist_chat_turn(
    db: GatewayDatabase | Any | None,
    *,
    session_id: str,
    source_channel: str,
    role: Literal["principal", "assistant"],
    content: str,
    attachments: list[dict[str, Any]] | None = None,
    kind: ChatTurnKind = "chat",
    ref_entity_id: str | None = None,
) -> int | None:
    """Persist one clean principal/assistant chat turn (strictly forbids <gateway-context>)."""
    if db is None or not hasattr(db, "insert_chat_turn"):
        return None
    clean_content = strip_ephemeral_context(content)
    norm_src = normalize_source_channel(source_channel)
    kwargs: dict[str, Any] = {
        "session_id": session_id,
        "source_channel": norm_src,
        "role": role,
        "content": clean_content,
        "attachments": attachments,
    }
    insert_fn = db.insert_chat_turn
    supports_kind = False
    try:
        sig = inspect.signature(insert_fn)
        params = sig.parameters
        supports_kind = "kind" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        supports_kind = True
    if supports_kind and (kind != "chat" or ref_entity_id is not None):
        kwargs["kind"] = kind
        kwargs["ref_entity_id"] = ref_entity_id
    return await insert_fn(**kwargs)


async def append_timeline_fold(
    db: GatewayDatabase | Any | None,
    event_bus: UiEventBus | Any | None,
    *,
    kind: Literal["action_resolution", "inform_ack", "media_inbound", "starter"],
    content: str,
    source_channel: str = "webui",
    ref_entity_id: str | None = None,
    role: Literal["principal", "assistant"] = "assistant",
    session_id: str = "gateway",
    attachments: list[dict[str, Any]] | None = None,
    meta: dict[str, Any] | None = None,
) -> int | None:
    """Atomically persist a 0-LLM timeline fold row and broadcast an SSE ``chat`` delta."""
    norm_src = normalize_source_channel(source_channel)
    clean = strip_ephemeral_context(content)
    if not clean:
        return None
    turn_id: int | None = None
    if db is not None and hasattr(db, "insert_chat_turn"):
        try:
            turn_id = await persist_chat_turn(
                db,
                session_id=session_id,
                source_channel=norm_src,
                role=role,
                content=clean,
                attachments=attachments or [],
                kind=kind,
                ref_entity_id=ref_entity_id,
            )
        except Exception:
            log.debug(
                "Failed to persist timeline fold (%s, %s)", kind, ref_entity_id, exc_info=True
            )

    if event_bus is not None and hasattr(event_bus, "publish"):
        try:
            payload: dict[str, Any] = {
                "type": "chat_turn_done",
                "turn_id": turn_id,
                "session_id": session_id,
                "source_channel": norm_src,
                "role": role,
                "kind": kind,
                "ref_entity_id": ref_entity_id,
                "reply": clean,
                "text": clean,
                "attachments": list(attachments or []),
                "ts": iso_utc(datetime.now(timezone.utc)),
            }
            if meta:
                payload["meta"] = dict(meta)
            event_bus.publish("chat", payload)
        except Exception:
            log.debug("Failed to publish timeline fold SSE event", exc_info=True)
    return turn_id


def extract_referenced_inform_ids(
    text: str,
    unread_informs: list[dict[str, Any]],
) -> list[str]:
    """Return full unread ``IN-*`` IDs explicitly referenced by handle or ID in *text*."""
    if not text or not unread_informs:
        return []
    tokens = _INFORM_REF_RE.findall(text)
    if not tokens:
        return []
    candidates = [str(inf["id"]) for inf in unread_informs if inf.get("id")]
    if not candidates:
        return []
    matched: list[str] = []
    seen: set[str] = set()
    for raw_tok in tokens:
        resolved_id, _ = resolve_handle(raw_tok, candidates, prefix=PREFIX_INFORM)
        if resolved_id and resolved_id not in seen:
            seen.add(resolved_id)
            matched.append(resolved_id)
    return matched


def _normalize_dedup_key(title: str) -> str:
    return _NON_ALNUM_RE.sub(" ", title.lower()).strip()


def _titles_overlap(a: str, b: str) -> bool:
    na = _normalize_dedup_key(a)
    nb = _normalize_dedup_key(b)
    if not na or not nb:
        return False
    if na == nb or na in nb or nb in na:
        return True
    ta = {tok for tok in na.split() if len(tok) > 2}
    tb = {tok for tok in nb.split() if len(tok) > 2}
    if not ta or not tb:
        return False
    overlap = len(ta & tb) / max(1, min(len(ta), len(tb)))
    return overlap >= 0.75


def parse_friction_json(raw: str) -> list[dict[str, str]]:
    """Parse structured Friction & Issue JSON items cleanly (fail-closed to empty list)."""
    cleaned = strip_code_fence(_THINK_BLOCK_RE.sub("", raw or "")).strip()
    if not cleaned:
        return []
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        return []
    raw_items = parsed.get("items") if isinstance(parsed, dict) else parsed
    if not isinstance(raw_items, list):
        return []
    out: list[dict[str, str]] = []
    for entry in raw_items[:8]:
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("kind") or "friction").strip().lower()
        if kind not in ("friction", "issue"):
            kind = "friction"
        title = " ".join(str(entry.get("title") or "").split()).strip()[:120]
        desc = str(entry.get("description") or "").strip()
        evidence = str(entry.get("evidence") or "").strip()
        if not title:
            continue
        out.append(
            {
                "kind": kind,
                "title": title,
                "description": desc or title,
                "evidence": evidence,
            }
        )
    return out


async def distill_session_friction_and_issues(
    config: GatewayConfig,
    client: httpx.AsyncClient | None,
    transcript: str,
    *,
    board: BoardService | Any | None,
    session_id: str,
    gateway_llm: GatewayLlmRunner | None = None,
    db: GatewayDatabase | None = None,
) -> list[dict[str, Any]]:
    """Run structured Friction & Issue distillation when enabled and file deduplicated Work Board ideas.

    Strictly files into Work Board ``status="ideas"`` (NEVER auto-promotes to ``backlog``).
    """
    if not getattr(config.chat, "friction_capture_enabled", False):
        return []
    if board is None or not hasattr(board, "create_card"):
        return []
    clean_transcript = strip_ephemeral_context(transcript)
    if not clean_transcript:
        return []

    from mypai.gateway.gateway_llm import GatewayLlmRunner

    runner = gateway_llm or GatewayLlmRunner(config, db=db)
    model = resolve_summary_model(config)
    try:
        res = await runner.chat_completions(
            {
                "model": model,
                "max_tokens": DEFAULT_FRICTION_DISTILL_MAX_TOKENS,
                "temperature": 0.1,
                "reasoning_effort": "none",
                "reasoning_budget": 0,
                "chat_template_kwargs": {"enable_thinking": False},
                "messages": [
                    {"role": "system", "content": _FRICTION_DISTILL_SYSTEM_PROMPT},
                    {"role": "user", "content": clean_transcript[:12000]},
                ],
            },
            actor="chat_memory:friction",
            client_id="mypai",
            title=f"friction-distill · {session_id[:16]}",
            timeout=DEFAULT_SESSION_SUMMARY_TIMEOUT_SECONDS,
            http_client=client,
            metadata={"session_id": session_id},
        )
        raw_content = res.text.strip()
    except Exception as exc:
        log.debug("Friction distillation router call skipped (%s)", exc)
        return []

    items = parse_friction_json(raw_content)
    if not items:
        return []

    existing_titles: list[str] = []
    if hasattr(board, "list_cards"):
        try:
            existing_cards = await board.list_cards(limit=200)
            for card in existing_cards:
                if str(card.get("status") or "") not in ("done", "archived"):
                    t = str(card.get("title") or "").strip()
                    if t:
                        existing_titles.append(t)
        except Exception:
            log.debug("Could not fetch existing board cards for friction dedup", exc_info=True)

    from mypai.gateway.board_schemas import BoardCardCreateRequest

    filed: list[dict[str, Any]] = []
    for item in items:
        prefix = "[Friction]" if item["kind"] == "friction" else "[Issue]"
        candidate_title = (
            item["title"] if item["title"].startswith("[") else f"{prefix} {item['title']}"
        )
        if any(_titles_overlap(candidate_title, prev) for prev in existing_titles):
            continue
        desc_parts = [item["description"]]
        if item["evidence"]:
            desc_parts.append(f"Evidence: {item['evidence']}")
        desc_parts.append(f"Source session: {session_id}")
        try:
            card = await board.create_card(
                BoardCardCreateRequest(
                    title=candidate_title[:160],
                    description="\n\n".join(desc_parts),
                    source="lifeos",
                    privacy_scope="private_required",
                    status="ideas",
                    metadata={
                        "friction_kind": item["kind"],
                        "session_id": session_id,
                        "tags": ["friction-capture", item["kind"]],
                    },
                ),
                actor="friction-capture",
            )
            filed.append(card)
            existing_titles.append(candidate_title)
        except Exception:
            log.debug("Could not file friction card %r", candidate_title, exc_info=True)
    return filed


def resolve_summary_model(config: GatewayConfig) -> str:
    """Resolve chat summarization model, preferring ``chat.summary_model`` (``tiny``)."""
    fields_set = getattr(config, "model_fields_set", set())
    if "chat_summary_model" in fields_set and config.chat_summary_model.strip():
        raw = config.chat_summary_model.strip()
    elif getattr(config, "chat", None) is not None and config.chat.summary_model.strip():
        raw = config.chat.summary_model.strip()
    else:
        raw = config.chat_summary_model.strip() or "tiny"
    return raw.removeprefix("llama.cpp/")


async def summarize_transcript_via_router(
    config: GatewayConfig,
    client: httpx.AsyncClient | None,
    transcript: str,
    *,
    gateway_llm: GatewayLlmRunner | None = None,
    db: GatewayDatabase | None = None,
) -> str | None:
    """Summarize a clean conversation transcript via ``GatewayLlmRunner`` using ``_summary_prompt()``."""
    clean_transcript = strip_ephemeral_context(transcript)
    if not clean_transcript:
        return None
    from mypai.gateway.gateway_llm import GatewayLlmRunner

    runner = gateway_llm or GatewayLlmRunner(config, db=db)
    model = resolve_summary_model(config)
    try:
        res = await runner.chat_completions(
            {
                "model": model,
                "max_tokens": DEFAULT_SESSION_SUMMARY_MAX_TOKENS,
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
            actor="chat_memory:summary",
            client_id="mypai",
            title="chat-session-summary",
            timeout=DEFAULT_SESSION_SUMMARY_TIMEOUT_SECONDS,
            http_client=client,
        )
        return res.text.strip() or None
    except Exception as exc:
        log.debug("Router summary call failed (will retry later): %s", exc)
    return None


async def summarize_session_from_db(
    config: GatewayConfig,
    db: GatewayDatabase | None,
    client: httpx.AsyncClient | None,
    *,
    session_id: str,
    turn_count: int,
    started_at: datetime,
    ended_at: datetime,
    board: BoardService | Any | None = None,
    gateway_llm: GatewayLlmRunner | None = None,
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
    summary_raw = await summarize_transcript_via_router(
        config, client, transcript, gateway_llm=gateway_llm, db=db
    )
    if not summary_raw:
        return False
    summary_text, topics = parse_summary_json(summary_raw)
    vec = await embed_text(config, client, summary_text, gateway_llm=gateway_llm, db=db)
    await db.upsert_chat_summary(
        session_id=session_id,
        summary_text=summary_text,
        topics=topics,
        turn_count=max(turn_count, len(turns)),
        started_at=started_at,
        ended_at=ended_at,
        embedding=vec,
    )
    if getattr(config.chat, "friction_capture_enabled", False) and board is not None:
        try:
            await distill_session_friction_and_issues(
                config,
                client,
                transcript,
                board=board,
                session_id=session_id,
                gateway_llm=gateway_llm,
                db=db,
            )
        except Exception as exc:
            log.warning("Friction distillation failed for %s: %s", session_id, exc)
    return True


async def reconcile_orphaned_sessions(
    config: GatewayConfig,
    db: GatewayDatabase | None,
    client: httpx.AsyncClient | None,
    *,
    active_session_id: str | None = None,
    gateway_llm: GatewayLlmRunner | None = None,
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
            summary_raw = await summarize_transcript_via_router(
                config, client, transcript, gateway_llm=gateway_llm, db=db
            )
            if not summary_raw:
                # Local router offline at boot — leave intact so a future pass can retry
                continue
            summary_text, topics = parse_summary_json(summary_raw)
            vec = await embed_text(config, client, summary_text, gateway_llm=gateway_llm, db=db)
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


async def fetch_unread_informs_list(
    informs: InformService | Any | None,
    db: GatewayDatabase | None,
    *,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Fetch currently unread non-suppressed ``IN-`` notices for passive ``<gateway-context>``."""
    if informs is not None and hasattr(informs, "list_informs"):
        try:
            raw = await informs.list_informs(unread_only=True, limit=max(limit, 30))
            return [it for it in raw if it.get("delivery_status") != "suppressed"][:limit]
        except Exception:
            log.debug("Could not list unread informs via InformService", exc_info=True)
    if db is not None and hasattr(db, "pool"):
        try:
            rows = await db.pool.fetch(
                """
                SELECT id, source, tier, title, body, delivery_status, read_at, created_at
                FROM principal_informs
                WHERE read_at IS NULL AND delivery_status <> 'suppressed'
                ORDER BY created_at DESC
                LIMIT $1
                """,
                limit,
            )
            return [dict(r) for r in rows]
        except Exception:
            log.debug("Could not query unread informs from DB", exc_info=True)
    return []


def format_unread_informs_section(unread_informs: list[dict[str, Any]]) -> str:
    """Format unread ``IN-`` handles and titles concisely for passive ``<gateway-context>``."""
    if not unread_informs:
        return ""
    lines = ["[Unread notices (IN-*) — mention handle to answer; auto-marked read if referenced]"]
    for inf in unread_informs[:15]:
        inf_id = str(inf.get("id") or "")
        badge = short_handle(inf_id) if inf_id else "IN-?"
        title = str(inf.get("title") or "").strip()
        body_snip = " ".join(str(inf.get("body") or "").split())[:140]
        headline = f"{title} — {body_snip}" if title and body_snip else (title or body_snip)
        src = str(inf.get("source") or "api").strip()
        lines.append(f"- {badge} ({src}): {headline}")
    return "\n".join(lines)


async def build_passive_gateway_context(
    *,
    db: GatewayDatabase | None,
    informs: InformService | Any | None,
    last_seen_event_id: int,
    last_seen_resolution_turn_id: int = 0,
) -> tuple[str, int, int, list[dict[str, Any]]]:
    """Build ephemeral warm-turn ``<gateway-context>`` with recent resolved outcomes & unread ``IN-`` notices.

    Returns ``(context_xml_block, new_event_watermark, new_resolution_watermark, unread_informs)``.
    """
    sections: list[str] = []
    gw_activity, new_event_wm = await fetch_unseen_gateway_activity(db, last_seen_event_id)
    if gw_activity:
        sections.append(gw_activity)

    new_res_wm = last_seen_resolution_turn_id
    if db is not None and hasattr(db, "fetch_recent_timeline_resolutions"):
        try:
            resolutions = await db.fetch_recent_timeline_resolutions(
                after_id=last_seen_resolution_turn_id,
                limit=10,
            )
        except Exception:
            resolutions = []
        if resolutions:
            new_res_wm = max(new_res_wm, max(int(r.get("id") or 0) for r in resolutions))
            lines = ["[Recent resolved actions & acknowledged notices]"]
            for row in resolutions:
                ts_lbl = _compact_ts(row.get("created_at"))
                ts_bit = f" {ts_lbl}" if ts_lbl else ""
                ch = row.get("source_channel") or "webui"
                content = strip_ephemeral_context(str(row.get("content") or ""))[:240]
                lines.append(f"- [{ch}{ts_bit}] {content}")
            sections.append("\n".join(lines))

    unread_informs = await fetch_unread_informs_list(informs, db)
    unread_sec = format_unread_informs_section(unread_informs)
    if unread_sec:
        sections.append(unread_sec)

    if not sections:
        return "", new_event_wm, new_res_wm, unread_informs
    body = "\n\n".join(sections)
    return (
        f"<gateway-context>\n{body}\n</gateway-context>",
        new_event_wm,
        new_res_wm,
        unread_informs,
    )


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
    gateway_llm: GatewayLlmRunner | None = None,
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
        query_vec = (
            await embed_text(config, client, clean_query, gateway_llm=gateway_llm, db=db)
            if clean_query
            else None
        )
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
                ch = t.get("source_channel") or "signal"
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
                    ch = t.get("source_channel") or "signal"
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
