"""Nightly Gateway signal harvester (`lifeos-signal-harvest`) for `lifeos-memory-consolidation`.

Runs strictly locally on `mypai-dagu-local` (mounts `private: [lifeos]`):
1. Queries bounded last-24h non-ephemeral Gateway history from `:22085`
   (`GET /v1/overview?include_host=false` events + `GET /v1/board/cards?status=done&since=<24h>`),
   explicitly excluding ephemeral `principal_turn_telemetry` / `oneoffs` noise.
2. Writes a compact local Markdown digest to
   `${LIFEOS_CWD:-$HOME/agent-private/lifeos}/MEMORY/HARVEST/YYYY-MM-DD.md`.
3. Runs `llm-call --local --json-schema` over the digest to propose at most 3
   deduplicated candidate `Ideas` cards (`source="lifeos"`, `lane="LOCAL"`,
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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from mypai.defaults import DEFAULT_GATEWAY_URL, default_lifeos_cwd
from mypai.gateway.board_schemas import BoardCardCreateRequest
from mypai.gateway.ids import short_handle

MAX_HARVEST_IDEAS = 3
MAX_EVENTS_IN_DIGEST = 50
HTTP_TIMEOUT_SECONDS = 15.0

_TELEMETRY_EXCLUDED_TOKENS = (
    "principal_turn_telemetry",
    "turn_telemetry",
    "telemetry",
    "oneoff",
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
        }
    },
    "required": ["ideas"],
    "additionalProperties": False,
}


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


def _fetch_gateway_signals(
    client: httpx.Client,
    *,
    gateway_url: str,
    token: str,
    since_dt: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    headers = {"Authorization": f"Bearer {token}"}
    since_iso = since_dt.isoformat().replace("+00:00", "Z")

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

    done_cards: list[dict[str, Any]] = []
    try:
        cards_resp = client.get(
            f"{gateway_url}/v1/board/cards",
            params={"status": "done", "since": since_iso, "limit": "50"},
            headers=headers,
            timeout=HTTP_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        raise SignalHarvestError(f"Failed to query GET /v1/board/cards: {exc}") from exc

    if cards_resp.status_code == 200:
        try:
            body = cards_resp.json()
        except ValueError as exc:
            raise SignalHarvestError("GET /v1/board/cards returned invalid JSON") from exc
        raw_cards = body.get("cards") if isinstance(body, dict) else body
        if isinstance(raw_cards, list):
            for card in raw_cards:
                if not isinstance(card, dict):
                    continue
                if str(card.get("status") or "").lower() != "done":
                    continue
                updated = _parse_iso_dt(card.get("updated_at") or card.get("created_at"))
                if updated is not None and updated < since_dt:
                    continue
                done_cards.append(card)
    elif cards_resp.status_code not in (404, 503):
        raise SignalHarvestError(
            f"GET /v1/board/cards failed (HTTP {cards_resp.status_code}): {cards_resp.text[:300]}"
        )

    return events[:MAX_EVENTS_IN_DIGEST], done_cards


def render_harvest_digest(
    *,
    date_str: str,
    hours: int,
    events: Sequence[Mapping[str, Any]],
    done_cards: Sequence[Mapping[str, Any]],
) -> str:
    lines = [
        f"# Gateway Signal Harvest — {date_str}",
        "",
        f"- **Window:** last {hours}h",
        f"- **Completed Work Board Cards:** {len(done_cards)}",
        f"- **Non-Ephemeral Gateway Events:** {len(events)}",
        "",
        "## Completed Work Board Cards",
        "",
    ]
    if not done_cards:
        lines.append("_None in window._")
    else:
        for card in done_cards:
            cid = str(card.get("short_id") or short_handle(str(card.get("id") or "")))
            title = str(card.get("title") or "").strip()
            lane = str(card.get("lane") or "LOCAL").upper()
            lines.append(f"- `{cid}` [{lane}] {title}")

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

    return "\n".join(lines).rstrip() + "\n"


def _propose_ideas_via_llm(
    *,
    digest_text: str,
    date_str: str,
    max_ideas: int,
    env: Mapping[str, str],
) -> list[dict[str, Any]]:
    llm_bin = _resolve_llm_bin(env)
    prompt = (
        f"Review this 24h Gateway signal digest ({date_str}) and propose at most {max_ideas} "
        f"high-signal, deduplicated, actionable Work Board Ideas for the Principal.\n"
        f"Return an empty list if nothing warrants a concrete follow-up task.\n"
        f"Keep slugs short lowercase kebab-case.\n\n"
        f"{digest_text}"
    )
    cmd = [
        llm_bin,
        "--local",
        "--role",
        "chat",
        "--json-schema",
        json.dumps(HARVEST_IDEAS_SCHEMA, separators=(",", ":"), ensure_ascii=False),
        "--system",
        "You are a local LifeOS nightly signal harvester. Output only strict JSON matching the schema.",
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
        return []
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

    raw_ideas = obj.get("ideas") if isinstance(obj, dict) else None
    if not isinstance(raw_ideas, list):
        return []

    cap = max(0, min(int(max_ideas), MAX_HARVEST_IDEAS))
    seen_slugs: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_ideas, start=1):
        if len(normalized) >= cap:
            break
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()[:240]
        desc = str(item.get("description") or "").strip()[:4000]
        if not title or not desc:
            continue
        slug = _sanitize_slug(str(item.get("slug") or title), idx)
        if slug in seen_slugs:
            continue
        seen_slugs.add(slug)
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
                "lane": "LOCAL",
                "runner": "lifeos-local",
                "status": "ideas",
                "idempotency_key": f"harvest:{date_str}:{slug}",
            }
        )
    return normalized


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

    owned_client = client is None
    http_client = client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)
    try:
        events, done_cards = _fetch_gateway_signals(
            http_client,
            gateway_url=gateway_url.rstrip("/"),
            token=token,
            since_dt=since_dt,
        )

        digest_text = render_harvest_digest(
            date_str=date_str,
            hours=hours,
            events=events,
            done_cards=done_cards,
        )
        digest_path = lifeos_cwd / "MEMORY" / "HARVEST" / f"{date_str}.md"
        digest_path.parent.mkdir(parents=True, exist_ok=True)
        digest_path.write_text(digest_text, encoding="utf-8")

        proposed: list[dict[str, Any]] = []
        if events or done_cards:
            proposed = _propose_ideas_via_llm(
                digest_text=digest_text,
                date_str=date_str,
                max_ideas=max_ideas,
                env=effective_env,
            )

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
                    lane="LOCAL",
                    runner="lifeos-local",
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
            "events_count": len(events),
            "done_cards_count": len(done_cards),
            "proposed_cards": proposed,
            "created_cards": created,
            "dry_run": dry_run,
        }
    finally:
        if owned_client:
            http_client.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lifeos-signal-harvest",
        description="Harvest last-24h Gateway signals into LifeOS MEMORY/HARVEST and propose up to 3 LOCAL Ideas.",
    )
    parser.add_argument("--gateway-url", default=None)
    parser.add_argument("--lifeos-cwd", default=None)
    parser.add_argument("--date", default=None, help="Harvest date YYYY-MM-DD (default: today UTC)")
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--max-ideas", type=int, default=MAX_HARVEST_IDEAS)
    parser.add_argument("--dry-run", action="store_true")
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

    token = (effective_env.get("PRINCIPAL_GATEWAY_TOKEN") or "").strip()
    if not token:
        print("lifeos-signal-harvest error: PRINCIPAL_GATEWAY_TOKEN is not set", file=sys.stderr)
        return 1

    gateway_url = (
        args.gateway_url or effective_env.get("PRINCIPAL_GATEWAY_URL") or DEFAULT_GATEWAY_URL
    ).strip()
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
    except (SignalHarvestError, ValueError) as exc:
        print(f"lifeos-signal-harvest error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(
            f"Harvested {result['events_count']} events & {result['done_cards_count']} done cards "
            f"-> {result['digest_path']} (proposed={len(result['proposed_cards'])}, "
            f"created={len(result['created_cards'])}, dry_run={result['dry_run']})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
