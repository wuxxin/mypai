"""Nightly Gateway signal harvester (`lifeos-signal-harvest`) for `lifeos-memory-consolidation`.

Runs strictly locally on `mypai-dagu-local` (mounts `private: [lifeos]`):
1. Queries bounded last-24h non-ephemeral Gateway history from ``mypai-gateway``
   (`GET /v1/overview?include_host=false` events + `GET /v1/board/cards?status=done&since=<24h>`),
   explicitly excluding ephemeral `principal_turn_telemetry` / `oneoffs` noise.
2. Writes a compact local Markdown digest to
   `${LIFEOS_CWD:-$HOME/agent-private/lifeos}/USER/MEMORY/HARVEST/YYYY-MM-DD.md`.
3. Runs `llm-call --local --json-schema` over the digest to propose at most 3
   deduplicated candidate `Ideas` cards (`source="lifeos"`,
   `privacy_scope="private_required"`,
   `idempotency_key="harvest:<YYYY-MM-DD>:<slug>"`, `status="ideas"`) via
   `POST /v1/board/cards` (or prints them when `--dry-run` is passed).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from mypai.defaults import default_lifeos_cwd, resolve_gateway_url
from mypai.gateway.board_schemas import BoardCardCreateRequest
from mypai.ids import short_handle
from mypai.ingest.learning import (
    LearningConsolidationError,
    consolidate_learning,
    default_local_additions_path,
)
from mypai.prompts import load_prompt_asset

MAX_HARVEST_IDEAS = 3
MAX_STALE_IDEAS = 10
MAX_EVENTS_IN_DIGEST = 50
OPEN_IDEAS_LIMIT = 50
DISMISSED_CANCELLED_LIMIT = 30
DISMISSED_ARCHIVED_LIMIT = 20
DISMISSED_WINDOW_DAYS = 30
HTTP_TIMEOUT_SECONDS = 15.0

_TELEMETRY_EXCLUDED_TOKENS = (
    "principal_turn_telemetry",
    "turn_telemetry",
    "telemetry",
    "oneoff",
)

_CARD_NOTE_KEYS = (
    "reason",
    "rejection_reason",
    "dismissal_reason",
    "cancel_reason",
    "notes",
    "note",
    "park_reason",
    "last_error",
)

_SLUG_RE = re.compile(r"[^a-z0-9]+")

HARVEST_IDEAS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "ideas": {
            "type": "array",
            "maxItems": MAX_HARVEST_IDEAS,
            "items": {
                "type": "object",
                "properties": {
                    "slug": {"type": "string", "minLength": 1, "maxLength": 64},
                    "title": {"type": "string", "minLength": 1, "maxLength": 240},
                    "description": {"type": "string", "minLength": 1, "maxLength": 4000},
                    "priority": {"type": "integer", "minimum": 0, "maximum": 199},
                },
                "required": ["slug", "title", "description"],
                "additionalProperties": False,
            },
        },
        "stale_ideas": {
            "type": "array",
            "maxItems": MAX_STALE_IDEAS,
            "items": {
                "type": "object",
                "properties": {
                    "card_id": {"type": "string"},
                    "reason": {"type": "string", "maxLength": 400},
                },
                "required": ["card_id", "reason"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["ideas"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class HarvestSignals:
    """Bounded Gateway signals collected for nightly LifeOS consolidation."""

    events: list[dict[str, Any]]
    done_cards: list[dict[str, Any]]
    open_ideas: list[dict[str, Any]]
    dismissed_cards: list[dict[str, Any]]


class SignalHarvestError(RuntimeError):
    """Operational error during nightly Gateway signal harvesting."""


def _parse_iso_dt(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_ephemeral_telemetry_event(event: Mapping[str, Any]) -> bool:
    """Return True if an event represents ephemeral turn telemetry noise."""
    for field in ("event_type", "type", "source", "table", "kind"):
        val = str(event.get(field) or "").strip().lower()
        if any(tok in val for tok in _TELEMETRY_EXCLUDED_TOKENS):
            return True
    payload = event.get("payload")
    if isinstance(payload, Mapping):
        if "call_id" in payload and "tokens" in str(payload).lower():
            return True
        if str(payload.get("table") or "").strip().lower() == "principal_turn_telemetry":
            return True
    return False


def _sanitize_slug(raw: str, fallback_idx: int) -> str:
    cleaned = _SLUG_RE.sub("-", raw.strip().lower()).strip("-")
    if not cleaned:
        return f"idea-{fallback_idx}"
    return cleaned[:48].rstrip("-") or f"idea-{fallback_idx}"


def _normalize_title(raw: str) -> str:
    return " ".join(raw.strip().lower().split())


def _card_handle(card: Mapping[str, Any]) -> str:
    short_id = str(card.get("short_id") or "").strip()
    if short_id:
        return short_id
    full_id = str(card.get("id") or "").strip()
    if full_id:
        return short_handle(full_id)
    return "WK-unknown"


def _extract_card_note(card: Mapping[str, Any]) -> str:
    """Extract the first non-empty rejection/dismissal note or reason from a card."""
    sources: list[Mapping[str, Any]] = [card]
    meta = card.get("metadata")
    if isinstance(meta, Mapping):
        sources.append(meta)
    for src in sources:
        for key in _CARD_NOTE_KEYS:
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return " ".join(val.split())[:240]
    return ""


def _format_card_age(card: Mapping[str, Any], reference_dt: datetime) -> str:
    created = _parse_iso_dt(card.get("created_at") or card.get("updated_at"))
    if created is None:
        return "age unknown"
    delta = max(timedelta(0), reference_dt - created)
    if delta.days >= 1:
        return f"{delta.days}d"
    hours = int(delta.total_seconds() // 3600)
    return f"{hours}h"


def _resolve_llm_bin(env: Mapping[str, str]) -> str:
    override = (env.get("MYPAI_LLM_CALL_BIN") or "").strip()
    if override:
        return override
    found = shutil.which("llm-call", path=env.get("PATH"))
    if found:
        return found
    repo_bin = Path(__file__).resolve().parents[3] / "bin" / "llm-call"
    if repo_bin.is_file() and os.access(repo_bin, os.X_OK):
        return str(repo_bin)
    return "llm-call"


def _fetch_board_cards(
    client: httpx.Client,
    *,
    gateway_url: str,
    headers: Mapping[str, str],
    status: str,
    limit: int,
    since_dt: datetime | None = None,
    allow_unavailable: bool = False,
) -> list[dict[str, Any]]:
    params: dict[str, str] = {"status": status, "limit": str(limit)}
    if since_dt is not None:
        params["since"] = since_dt.isoformat().replace("+00:00", "Z")

    try:
        resp = client.get(
            f"{gateway_url}/v1/board/cards",
            params=params,
            headers=dict(headers),
            timeout=HTTP_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        if allow_unavailable:
            return []
        raise SignalHarvestError(f"Failed to query GET /v1/board/cards: {exc}") from exc

    if resp.status_code != 200:
        unavailable_codes = (404, 422, 501, 503) if allow_unavailable else (404, 503)
        if resp.status_code in unavailable_codes:
            return []
        raise SignalHarvestError(
            f"GET /v1/board/cards failed (HTTP {resp.status_code}): {resp.text[:300]}"
        )

    try:
        body = resp.json()
    except ValueError as exc:
        if allow_unavailable:
            return []
        raise SignalHarvestError("GET /v1/board/cards returned invalid JSON") from exc

    raw_cards = body.get("cards") if isinstance(body, dict) else body
    if not isinstance(raw_cards, list):
        return []

    cards: list[dict[str, Any]] = []
    for card in raw_cards:
        if not isinstance(card, dict):
            continue
        if str(card.get("status") or "").strip().lower() != status:
            continue
        if since_dt is not None:
            ts = _parse_iso_dt(
                card.get("updated_at")
                or card.get("cancelled_at")
                or card.get("archived_at")
                or card.get("created_at")
            )
            if ts is not None and ts < since_dt:
                continue
        cards.append(card)
    return cards


def _fetch_gateway_signals(
    client: httpx.Client,
    *,
    gateway_url: str,
    token: str,
    since_dt: datetime,
    dismissed_since_dt: datetime | None = None,
) -> HarvestSignals:
    headers = {"Authorization": f"Bearer {token}"}

    events: list[dict[str, Any]] = []
    try:
        ov_resp = client.get(
            f"{gateway_url}/v1/overview",
            params={"include_host": "false"},
            headers=headers,
            timeout=HTTP_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        raise SignalHarvestError(f"Failed to query GET /v1/overview: {exc}") from exc

    if ov_resp.status_code != 200:
        raise SignalHarvestError(
            f"GET /v1/overview failed (HTTP {ov_resp.status_code}): {ov_resp.text[:300]}"
        )
    try:
        overview = ov_resp.json()
    except ValueError as exc:
        raise SignalHarvestError("GET /v1/overview returned invalid JSON") from exc

    raw_events = overview.get("events") if isinstance(overview, dict) else []
    if isinstance(raw_events, list):
        for item in raw_events:
            if not isinstance(item, dict):
                continue
            if _is_ephemeral_telemetry_event(item):
                continue
            ts = _parse_iso_dt(item.get("created_at"))
            if ts is not None and ts < since_dt:
                continue
            events.append(item)

    done_cards = _fetch_board_cards(
        client,
        gateway_url=gateway_url,
        headers=headers,
        status="done",
        limit=50,
        since_dt=since_dt,
        allow_unavailable=False,
    )
    open_ideas = _fetch_board_cards(
        client,
        gateway_url=gateway_url,
        headers=headers,
        status="ideas",
        limit=OPEN_IDEAS_LIMIT,
        since_dt=None,
        allow_unavailable=True,
    )

    dismissed_cutoff = dismissed_since_dt or (since_dt - timedelta(days=DISMISSED_WINDOW_DAYS - 1))
    cancelled_cards = _fetch_board_cards(
        client,
        gateway_url=gateway_url,
        headers=headers,
        status="cancelled",
        limit=DISMISSED_CANCELLED_LIMIT,
        since_dt=dismissed_cutoff,
        allow_unavailable=True,
    )
    archived_cards = _fetch_board_cards(
        client,
        gateway_url=gateway_url,
        headers=headers,
        status="archived",
        limit=DISMISSED_ARCHIVED_LIMIT,
        since_dt=dismissed_cutoff,
        allow_unavailable=True,
    )

    dismissed_cards: list[dict[str, Any]] = []
    seen_dismissed_ids: set[str] = set()
    for card in [*cancelled_cards, *archived_cards]:
        dedup_key = str(card.get("id") or card.get("short_id") or "").strip()
        if dedup_key:
            if dedup_key in seen_dismissed_ids:
                continue
            seen_dismissed_ids.add(dedup_key)
        dismissed_cards.append(card)

    return HarvestSignals(
        events=events[:MAX_EVENTS_IN_DIGEST],
        done_cards=done_cards,
        open_ideas=open_ideas,
        dismissed_cards=dismissed_cards,
    )


def render_harvest_digest(
    *,
    date_str: str,
    hours: int,
    events: Sequence[Mapping[str, Any]],
    done_cards: Sequence[Mapping[str, Any]],
    open_ideas: Sequence[Mapping[str, Any]] = (),
    dismissed_cards: Sequence[Mapping[str, Any]] = (),
    stale_ideas: Sequence[Mapping[str, Any]] = (),
    now_utc: datetime | None = None,
) -> str:
    ref_dt = now_utc or datetime.now(timezone.utc)
    lines = [
        f"# Gateway Signal Harvest — {date_str}",
        "",
        f"- **Window:** last {hours}h",
        f"- **Completed Work Board Cards:** {len(done_cards)}",
        f"- **Non-Ephemeral Gateway Events:** {len(events)}",
        f"- **Open Ideas Backlog:** {len(open_ideas)}",
        f"- **Recently Dismissed / Rejected Cards:** {len(dismissed_cards)}",
        "",
        "## Completed Work Board Cards",
        "",
    ]
    if not done_cards:
        lines.append("_None in window._")
    else:
        for card in done_cards:
            cid = _card_handle(card)
            title = str(card.get("title") or "").strip()
            scope = str(card.get("privacy_scope") or "private_required")
            lines.append(f"- `{cid}` [{scope}] {title}")

    lines.extend(["", "## Gateway Events & Principal Decisions", ""])
    if not events:
        lines.append("_None in window._")
    else:
        for ev in events:
            ts = str(ev.get("created_at") or "")[:19]
            etype = str(ev.get("event_type") or ev.get("type") or "event")
            source = str(ev.get("source") or "gateway")
            summary = str(ev.get("summary") or ev.get("title") or ev.get("message") or "").strip()
            if not summary and isinstance(ev.get("payload"), Mapping):
                p = ev["payload"]
                summary = str(
                    p.get("summary") or p.get("title") or p.get("reason") or p.get("decision") or ""
                ).strip()
            line = f"- `{ts}` **{etype}** ({source})"
            if summary:
                line += f": {summary[:220]}"
            lines.append(line)

    lines.extend(["", "## Open Ideas Backlog (Active)", ""])
    if not open_ideas:
        lines.append("_None currently open._")
    else:
        for card in open_ideas:
            cid = _card_handle(card)
            age = _format_card_age(card, ref_dt)
            title = " ".join(str(card.get("title") or "").split())
            lines.append(f"- `{cid}` ({age}) {title}")

    lines.extend(["", "## Recently Dismissed / Rejected Ideas (Negative Signal)", ""])
    if not dismissed_cards:
        lines.append("_None in recent window._")
    else:
        for card in dismissed_cards:
            cid = _card_handle(card)
            status = str(card.get("status") or "dismissed").strip().lower()
            source = str(card.get("source") or "unknown").strip()
            title = " ".join(str(card.get("title") or "").split())
            note = _extract_card_note(card)
            line = f"- `{cid}` [{status}, source={source}] {title}"
            if note:
                line += f" — Reason/Notes: {note}"
            lines.append(line)

    if stale_ideas:
        open_titles_by_id: dict[str, str] = {}
        for card in open_ideas:
            title = " ".join(str(card.get("title") or "").split())
            if not title:
                continue
            for key_name in ("id", "short_id"):
                val = str(card.get(key_name) or "").strip()
                if val:
                    open_titles_by_id[val] = title
            open_titles_by_id[_card_handle(card)] = title

        lines.extend(["", "## Stale / Potentially Invalid Open Ideas (Advisory)", ""])
        for item in stale_ideas:
            card_id = str(item.get("card_id") or "").strip()
            reason = " ".join(str(item.get("reason") or "").split())
            if not card_id or not reason:
                continue
            matched_title = open_titles_by_id.get(card_id, "")
            if matched_title:
                lines.append(f"- `{card_id}` ({matched_title}): {reason}")
            else:
                lines.append(f"- `{card_id}`: {reason}")

    return "\n".join(lines).rstrip() + "\n"


def _propose_ideas_via_llm(
    *,
    digest_text: str,
    date_str: str,
    hours: int,
    max_ideas: int,
    env: Mapping[str, str],
    open_ideas: Sequence[Mapping[str, Any]] = (),
    dismissed_cards: Sequence[Mapping[str, Any]] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    llm_bin = _resolve_llm_bin(env)
    prompt = (
        f"Review this {hours}h Gateway signal digest ({date_str}) and propose at most {max_ideas} "
        f"high-signal, deduplicated, actionable Work Board Ideas for the Principal.\n"
        f"Rules:\n"
        f"- Do NOT propose any idea that duplicates or overlaps an existing card in "
        f"'Open Ideas Backlog (Active)'.\n"
        f"- Do NOT propose any idea that overlaps or repeats a theme from "
        f"'Recently Dismissed / Rejected Ideas (Negative Signal)'.\n"
        f"- Review 'Open Ideas Backlog (Active)' against completed cards and recent events: "
        f"if any open idea appears superseded, already resolved, or no longer valid, flag it "
        f"in `stale_ideas` as {{card_id, reason}} (advisory only).\n"
        f"- Return an empty `ideas` list if nothing warrants a concrete new follow-up task.\n"
        f"- Keep slugs short lowercase kebab-case.\n\n"
        f"{digest_text}"
    )
    system_prompt = load_prompt_asset("signal-harvester.md")
    cmd = [
        llm_bin,
        "--local",
        "--role",
        "chat",
        "--json-schema",
        json.dumps(HARVEST_IDEAS_SCHEMA, separators=(",", ":"), ensure_ascii=False),
        "--system",
        system_prompt,
        "--timeout",
        "180",
        "--source",
        "workflow:lifeos-memory-consolidation",
        "--json",
        "-",
    ]
    proc = subprocess.run(
        cmd,
        input=prompt,
        capture_output=True,
        text=True,
        env=dict(env),
        timeout=210.0,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:500]
        raise SignalHarvestError(
            f"llm-call failed during signal harvest (rc={proc.returncode}): {detail}"
        )
    raw = proc.stdout.strip()
    if not raw:
        return [], []
    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SignalHarvestError(f"llm-call returned invalid JSON: {raw[:300]}") from exc

    obj: Any = envelope
    if isinstance(envelope, dict) and isinstance(envelope.get("parsed"), dict):
        obj = envelope["parsed"]
    elif isinstance(envelope, dict) and isinstance(envelope.get("text"), str):
        try:
            obj = json.loads(envelope["text"])
        except json.JSONDecodeError as exc:
            raise SignalHarvestError(f"llm-call text field is invalid JSON: {exc}") from exc

    existing_titles = {
        _normalize_title(str(card.get("title") or ""))
        for card in [*open_ideas, *dismissed_cards]
        if str(card.get("title") or "").strip()
    }
    open_idem_keys = {
        str(card.get("idempotency_key") or "").strip()
        for card in open_ideas
        if str(card.get("idempotency_key") or "").strip()
    }

    raw_ideas = obj.get("ideas") if isinstance(obj, dict) else None
    normalized: list[dict[str, Any]] = []
    if isinstance(raw_ideas, list):
        cap = max(0, min(int(max_ideas), MAX_HARVEST_IDEAS))
        seen_slugs: set[str] = set()
        seen_titles: set[str] = set()
        for idx, item in enumerate(raw_ideas, start=1):
            if len(normalized) >= cap:
                break
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()[:240]
            desc = str(item.get("description") or "").strip()[:4000]
            if not title or not desc:
                continue
            norm_title = _normalize_title(title)
            if norm_title in existing_titles or norm_title in seen_titles:
                continue
            slug = _sanitize_slug(str(item.get("slug") or title), idx)
            idem_key = f"harvest:{date_str}:{slug}"
            if slug in seen_slugs or idem_key in open_idem_keys:
                continue
            seen_slugs.add(slug)
            seen_titles.add(norm_title)
            raw_prio = item.get("priority", 100)
            try:
                prio = max(0, min(199, int(raw_prio)))
            except (TypeError, ValueError):
                prio = 100
            normalized.append(
                {
                    "slug": slug,
                    "title": title,
                    "description": desc,
                    "priority": prio,
                    "source": "lifeos",
                    "privacy_scope": "private_required",
                    "status": "ideas",
                    "idempotency_key": idem_key,
                }
            )

    raw_stale = obj.get("stale_ideas") if isinstance(obj, dict) else None
    stale_ideas: list[dict[str, str]] = []
    if isinstance(raw_stale, list):
        seen_stale_ids: set[str] = set()
        for entry in raw_stale:
            if len(stale_ideas) >= MAX_STALE_IDEAS:
                break
            if not isinstance(entry, dict):
                continue
            card_id = str(entry.get("card_id") or "").strip()
            reason = " ".join(str(entry.get("reason") or "").split())[:400]
            if not card_id or not reason:
                continue
            key = card_id.lower()
            if key in seen_stale_ids:
                continue
            seen_stale_ids.add(key)
            stale_ideas.append({"card_id": card_id, "reason": reason})

    return normalized, stale_ideas


def run_harvest(
    *,
    gateway_url: str,
    token: str,
    lifeos_cwd: Path,
    date_str: str,
    hours: int = 24,
    max_ideas: int = MAX_HARVEST_IDEAS,
    dry_run: bool = False,
    now_utc: datetime | None = None,
    env: Mapping[str, str] | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    effective_env = os.environ if env is None else env
    now = now_utc or datetime.now(timezone.utc)
    since_dt = now - timedelta(hours=max(1, hours))
    dismissed_since_dt = now - timedelta(days=DISMISSED_WINDOW_DAYS)

    owned_client = client is None
    http_client = client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)
    try:
        signals = _fetch_gateway_signals(
            http_client,
            gateway_url=gateway_url.rstrip("/"),
            token=token,
            since_dt=since_dt,
            dismissed_since_dt=dismissed_since_dt,
        )

        digest_text = render_harvest_digest(
            date_str=date_str,
            hours=hours,
            events=signals.events,
            done_cards=signals.done_cards,
            open_ideas=signals.open_ideas,
            dismissed_cards=signals.dismissed_cards,
            now_utc=now,
        )
        digest_path = lifeos_cwd / "USER" / "MEMORY" / "HARVEST" / f"{date_str}.md"
        digest_path.parent.mkdir(parents=True, exist_ok=True)
        digest_path.write_text(digest_text, encoding="utf-8")

        proposed: list[dict[str, Any]] = []
        stale_ideas: list[dict[str, str]] = []
        if signals.events or signals.done_cards:
            proposed, stale_ideas = _propose_ideas_via_llm(
                digest_text=digest_text,
                date_str=date_str,
                hours=hours,
                max_ideas=max_ideas,
                env=effective_env,
                open_ideas=signals.open_ideas,
                dismissed_cards=signals.dismissed_cards,
            )
            if stale_ideas:
                digest_text = render_harvest_digest(
                    date_str=date_str,
                    hours=hours,
                    events=signals.events,
                    done_cards=signals.done_cards,
                    open_ideas=signals.open_ideas,
                    dismissed_cards=signals.dismissed_cards,
                    stale_ideas=stale_ideas,
                    now_utc=now,
                )
                digest_path.write_text(digest_text, encoding="utf-8")

        created: list[dict[str, Any]] = []
        if not dry_run and proposed:
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
            for idea in proposed:
                req = BoardCardCreateRequest(
                    title=idea["title"],
                    description=idea["description"],
                    source="lifeos",
                    privacy_scope="private_required",
                    status="ideas",
                    priority=idea["priority"],
                    idempotency_key=idea["idempotency_key"],
                    metadata={"harvest_date": date_str, "digest_path": str(digest_path)},
                )
                try:
                    resp = http_client.post(
                        f"{gateway_url.rstrip('/')}/v1/board/cards",
                        headers=headers,
                        json=req.model_dump(exclude_none=True),
                        timeout=HTTP_TIMEOUT_SECONDS,
                    )
                except httpx.HTTPError as exc:
                    raise SignalHarvestError(f"POST /v1/board/cards failed: {exc}") from exc
                if resp.status_code not in (200, 201):
                    raise SignalHarvestError(
                        f"POST /v1/board/cards rejected (HTTP {resp.status_code}): {resp.text[:300]}"
                    )
                try:
                    created.append(resp.json())
                except ValueError:
                    created.append({"idempotency_key": idea["idempotency_key"]})

        return {
            "date": date_str,
            "digest_path": str(digest_path),
            "events_count": len(signals.events),
            "done_cards_count": len(signals.done_cards),
            "open_ideas_count": len(signals.open_ideas),
            "dismissed_cards_count": len(signals.dismissed_cards),
            "proposed_cards": proposed,
            "stale_ideas": stale_ideas,
            "created_cards": created,
            "dry_run": dry_run,
        }
    finally:
        if owned_client:
            http_client.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lifeos-signal-harvest",
        description="Harvest last-24h Gateway signals into LifeOS USER/MEMORY/HARVEST and propose up to 3 LOCAL Ideas.",
    )
    parser.add_argument("--gateway-url", default=None)
    parser.add_argument("--lifeos-cwd", default=None)
    parser.add_argument("--date", default=None, help="Harvest date YYYY-MM-DD (default: today UTC)")
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--max-ideas", type=int, default=MAX_HARVEST_IDEAS)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--consolidate-learning",
        action="store_true",
        help="Also run unified learning consolidation (non-PII fixes -> Work Board ideas, personal preferences -> 0600 LOCAL_ADDITIONS.local.md).",
    )
    parser.add_argument(
        "--local-additions",
        default=None,
        help="Override host-local LOCAL_ADDITIONS.local.md path when --consolidate-learning is set.",
    )
    parser.add_argument("--json", action="store_true")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    client: httpx.Client | None = None,
) -> int:
    effective_env = os.environ if env is None else env
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    token = (effective_env.get("MYPAI_GATEWAY_TOKEN") or "").strip()
    if not token:
        print("lifeos-signal-harvest error: MYPAI_GATEWAY_TOKEN is not set", file=sys.stderr)
        return 1

    gateway_url = resolve_gateway_url(args.gateway_url, env=effective_env)
    lifeos_raw = (args.lifeos_cwd or effective_env.get("LIFEOS_CWD") or "").strip()
    lifeos_cwd = Path(lifeos_raw).expanduser() if lifeos_raw else default_lifeos_cwd()
    date_str = (args.date or datetime.now(timezone.utc).strftime("%Y-%m-%d")).strip()

    try:
        result = run_harvest(
            gateway_url=gateway_url,
            token=token,
            lifeos_cwd=lifeos_cwd,
            date_str=date_str,
            hours=args.hours,
            max_ideas=args.max_ideas,
            dry_run=args.dry_run,
            env=effective_env,
            client=client,
        )
        if args.consolidate_learning:
            local_additions_path = (
                Path(args.local_additions).expanduser()
                if args.local_additions
                else default_local_additions_path(env=effective_env)
            )
            result["learning_consolidation"] = consolidate_learning(
                lifeos_cwd=lifeos_cwd,
                date_str=date_str,
                local_additions_path=local_additions_path,
                gateway_url=gateway_url,
                token=token,
                dry_run=args.dry_run,
                env=effective_env,
                client=client,
            )
    except (SignalHarvestError, LearningConsolidationError, ValueError) as exc:
        print(f"lifeos-signal-harvest error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(
            f"Harvested {result['events_count']} events, {result['done_cards_count']} done, "
            f"{result['open_ideas_count']} open ideas, {result['dismissed_cards_count']} dismissed "
            f"-> {result['digest_path']} (proposed={len(result['proposed_cards'])}, "
            f"stale={len(result['stale_ideas'])}, created={len(result['created_cards'])}, "
            f"dry_run={result['dry_run']})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
