"""Unified role-gated ``mypai`` MCP stdio server (``bin/mypai-mcp``).

Collapses the legacy 4-server MCP spine (``principal``, ``peers``, ``workflow``,
``local-tools``) into one single stdio MCP server that:
- Authenticates strictly to ``mypai-gateway`` using ``MYPAI_GATEWAY_TOKEN``
  (never sends client role headers, never accesses Dagu ``:22080`` directly,
  never opens ``daemon.sock`` directly, never talks to ``local-router`` directly).
- Queries ``GET /v1/mcp/capabilities`` (passing ``ephemeral=1`` when ``AGY_EPHEMERAL=1``)
  and advertises ONLY the server-computed role-gated tool surface.
- Dispatches every allowed tool call over HTTP to ``mypai-gateway``
  (``/v1/{informs,approvals,asks,reactions,board,peers,workflows,media,system,privileged}/*``).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import urllib.parse
from collections.abc import Mapping
from typing import Annotated, Any, Literal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import Tool as MCPTool
from pydantic import Field

from mypai.defaults import (
    DEFAULT_APPROVAL_TTL_SECONDS,
    DEFAULT_GATEWAY_URL,
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    DEFAULT_TTS_VOICE,
    BannerLevel,
    BoardStatus,
    MprisAction,
)
from mypai.media_client import (
    DEFAULT_DOCUMENT_MAX_CHARS,
    DEFAULT_LOCAL_EMBED_MODEL,
    DEFAULT_LOCAL_IMAGE_MODEL,
    DEFAULT_LOCAL_STT_MODEL,
    DEFAULT_LOCAL_TTS_MODEL,
    AudioFormat,
    DocumentContentFormat,
)

log = logging.getLogger(__name__)

_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

BoardActionName = Literal[
    "promote",
    "approve_plan",
    "request_changes",
    "replan",
    "ship",
    "park",
    "resume",
    "privacy_scope",
]

SystemUpgradeTarget = Literal[
    "mypai",
    "signal",
    "syncthing",
    "local-inference",
    "all",
]

SystemRestartTarget = Literal[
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
    "mypai-console.service",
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
]

TOOL_CONTRACT_GUIDANCE: dict[str, str] = {
    "dagu_read": (
        "Allowed `query` keys per target: "
        "`dags` (page, perPage 1-200, name, labels, active, sort, order); "
        "`wiki` (page, perPage 1-200, flat, sort, order, prefix); "
        "`runs` (name, dagRunId, status [repeatable], fromDate, toDate, limit, cursor, labels — "
        'WARNING: target="runs" forbids top-level `name` and rejects `perPage` in `query`; '
        'filter by DAG name via `query="name=<dag>&limit=<N>"`); '
        "`run_logs` (tail 1-10000); "
        "`step_log` (tail, head, offset, limit 1-10000, stream=stdout|stderr); "
        "`foreach_items` (parent, status, page, perPage 1-500); "
        "`nodes` (labels, inventory, name, page, perPage 1-200)."
    ),
    "dagu_change": (
        'Canonical DAG YAML field is `spec` (string, required for `type="upsert_dag"`; '
        "do not use `yaml`, `dagSpec`, or `inline_spec`). "
        '`mode` defaults to `"preview"`; pass `mode="apply"` to write.'
    ),
    "dagu_execute": (
        'Canonical inline YAML execution uses `targetType="inline_spec"` with `spec` (YAML string) '
        'and required `name` for `action="start"` or `action="enqueue"` '
        "(do not use `yaml`, `dagSpec`, or `inlineSpec`). "
        'For stored DAGs use `targetType="dag"` with `name` (omit `spec`).'
    ),
}

TOOL_EXAMPLES: dict[str, str] = {
    "dagu_read": 'Example: {"target": "dags", "query": "perPage=20"} or {"target": "runs", "query": "name=morning-brief&limit=10"}',
    "dagu_change": 'Example: {"type": "upsert_dag", "mode": "preview", "name": "daily-check", "spec": "steps:\\n  - name: ping\\n    command: echo ok"}',
    "dagu_execute": 'Example: {"action": "start", "name": "morning-brief", "wait": false} or {"action": "enqueue", "targetType": "inline_spec", "name": "ad-hoc-check", "spec": "steps:\\n  - name: ping\\n    command: echo ok"}',
    "dagu_watch": 'Example: {"target": "run", "name": "morning-brief", "dagRunId": "<run_id>", "waitTimeoutSeconds": 60}',
}

PrivilegedProfile = Literal["git-push", "gh-pr-merge", "web-task"]
DaguReadTarget = Literal[
    "dags",
    "dag",
    "runs",
    "run",
    "run_logs",
    "step_log",
    "queues",
    "wiki",
    "nodes",
    "foreach_items",
]


def _validate_path_segment(value: str, label: str) -> str:
    cleaned = value.strip()
    if not cleaned or not _SAFE_SEGMENT_RE.match(cleaned) or cleaned in (".", ".."):
        raise ToolError(f"Invalid {label}: {value!r}")
    return urllib.parse.quote(cleaned, safe="")


def _ascii_header(value: str) -> str:
    return value.encode("ascii", errors="ignore").decode("ascii").strip()


def resolve_unified_gateway_url(
    raw: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve ``mypai-gateway`` base URL (explicit -> MYPAI_GATEWAY_URL -> PRINCIPAL_GATEWAY_URL -> default)."""
    source = os.environ if env is None else env
    return (
        (raw or "").strip()
        or (source.get("MYPAI_GATEWAY_URL") or "").strip()
        or (source.get("PRINCIPAL_GATEWAY_URL") or "").strip()
        or DEFAULT_GATEWAY_URL
    ).rstrip("/")


def resolve_unified_gateway_token(
    raw: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve role-bound ``MYPAI_GATEWAY_TOKEN`` strictly (never falls back to shared legacy tokens)."""
    if raw is not None:
        return raw.strip()
    source = os.environ if env is None else env
    return (source.get("MYPAI_GATEWAY_TOKEN") or "").strip()


def is_ephemeral_mode(
    explicit: bool | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True when ``AGY_EPHEMERAL=1`` (or explicit ``ephemeral=True``)."""
    if explicit is not None:
        return bool(explicit)
    source = os.environ if env is None else env
    return (source.get("AGY_EPHEMERAL") or "").strip().lower() in ("1", "true", "yes")


def _default_caller_source(*, env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    return (source.get("MYPAI_CALLER_SOURCE") or "").strip() or "mypai-mcp"


def _caller_meta_fields(*, env: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if env is None else env
    out: dict[str, str] = {}
    caller_type = (source.get("MYPAI_CALLER_TYPE") or "").strip()
    if caller_type in ("workflow", "interactive-terminal", "headless-harness", "interactive-gui"):
        out["caller_type"] = caller_type
    llm = (source.get("MYPAI_CALLER_LLM") or "").strip()
    if llm in ("cloud", "local"):
        out["llm"] = llm
    return out


def _resolve_session_fields(
    session_id: str | None = None,
    session_title: str | None = None,
    session_name: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[str | None, str | None, str | None]:
    source = os.environ if env is None else env
    raw_sid = session_id if session_id is not None else source.get("MYPAI_SESSION_ID")
    eff_sid = raw_sid.strip()[:128] if isinstance(raw_sid, str) and raw_sid.strip() else None
    raw_title = session_title if session_title is not None else source.get("MYPAI_SESSION_TITLE")
    eff_title = (
        " ".join(raw_title.split())[:200]
        if isinstance(raw_title, str) and raw_title.strip()
        else None
    )
    raw_name = session_name if session_name is not None else source.get("MYPAI_SESSION_NAME")
    eff_name = raw_name.strip()[:128] if isinstance(raw_name, str) and raw_name.strip() else None
    return eff_sid, eff_title, eff_name


def _normalize_fields(
    fields: list[tuple[str, str]] | list[list[str]] | dict[str, str] | None,
) -> list[list[str]]:
    if not fields:
        return []
    if isinstance(fields, dict):
        return [[str(k), str(v)] for k, v in fields.items()]
    out: list[list[str]] = []
    for item in fields:
        if len(item) != 2:
            raise ToolError("Each fields entry must be a [key, value] pair")
        out.append([str(item[0]), str(item[1])])
    return out


def _attach_session_payload(
    payload: dict[str, Any],
    *,
    session_id: str | None,
    session_title: str | None,
    session_name: str | None,
) -> None:
    if session_id:
        payload["session_id"] = session_id
    if session_title:
        payload["session_title"] = session_title
    if session_name:
        payload["session_name"] = session_name


class UnifiedGatewayClient:
    """Async HTTP client strictly targeting ``mypai-gateway`` with role-bound ``MYPAI_GATEWAY_TOKEN``.

    Never emits client role headers, never connects to ``daemon.sock``,
    never connects to Dagu ``:22080``, and never connects to ``local-router`` directly.
    """

    def __init__(
        self,
        *,
        base_url: str | None = None,
        bearer_token: str | None = None,
        ephemeral: bool | None = None,
        caller_id: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._env = dict(env) if env is not None else None
        self.base_url = resolve_unified_gateway_url(base_url, env=self._env)
        self.bearer_token = resolve_unified_gateway_token(bearer_token, env=self._env)
        self.ephemeral = is_ephemeral_mode(ephemeral, env=self._env)
        source = os.environ if self._env is None else self._env
        self.caller_id = (
            (caller_id or "").strip()
            or (source.get("MYPAI_CALLER_ID") or "").strip()
            or (source.get("MYPAI_SESSION_NAME") or "").strip()
            or None
        )
        self._transport = transport

    def _build_headers(
        self,
        *,
        idempotency_key: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
        session_name: str | None = None,
        extra: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        if self.ephemeral:
            headers["X-MyPAI-Ephemeral"] = "1"
        if self.caller_id:
            clean_cid = _ascii_header(self.caller_id)
            if clean_cid:
                headers["X-MyPAI-Caller-Id"] = clean_cid
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if session_id:
            clean_sid = _ascii_header(session_id)
            if clean_sid:
                headers["X-MyPAI-Session-Id"] = clean_sid
        if session_title:
            clean_title = _ascii_header(session_title)
            if clean_title:
                headers["X-MyPAI-Session-Title"] = clean_title
        if session_name:
            clean_name = _ascii_header(session_name)
            if clean_name:
                headers["X-MyPAI-Session-Name"] = clean_name
        source = os.environ if self._env is None else self._env
        caller_llm = _ascii_header(source.get("MYPAI_CALLER_LLM") or "").lower()
        if caller_llm in ("cloud", "local"):
            headers["X-MyPAI-Caller-Llm"] = caller_llm
        cloud_flag = _ascii_header(source.get("MYPAI_CLOUD_HARNESS") or "").lower()
        if cloud_flag in ("1", "true", "yes"):
            headers["X-MyPAI-Cloud-Harness"] = "1"
        sandbox_name = _ascii_header(
            (source.get("SANDBOX") or source.get("SANDBOX_NAME") or "").strip()
        )
        if sandbox_name:
            headers["X-MyPAI-Sandbox"] = sandbox_name
        if extra:
            for k, v in extra.items():
                # Defense in depth: never emit spoofable role headers
                if k.lower() == "x-mypai-peers-role":
                    continue
                headers[k] = v
        return headers

    async def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
        session_name: str | None = None,
        extra_headers: Mapping[str, str] | None = None,
        timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        headers = self._build_headers(
            idempotency_key=idempotency_key,
            session_id=session_id,
            session_title=session_title,
            session_name=session_name,
            extra=extra_headers,
        )
        req_kwargs: dict[str, Any] = {"headers": headers}
        if json_body is not None:
            req_kwargs["json"] = dict(json_body)
        if params is not None:
            req_kwargs["params"] = dict(params)
        url_path = path.lstrip("/")
        try:
            async with httpx.AsyncClient(
                base_url=f"{self.base_url}/",
                transport=self._transport,
                timeout=timeout,
            ) as client:
                resp = await client.request(method, url_path, **req_kwargs)
                resp.raise_for_status()
                if not resp.content:
                    return {"ok": True}
                payload = resp.json()
                return payload if isinstance(payload, dict) else {"data": payload}
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text.strip()[:400]
            raise ToolError(f"mypai-gateway HTTP {exc.response.status_code}: {detail}") from exc
        except httpx.HTTPError as exc:
            url = f"{self.base_url}/{url_path}"
            raise ToolError(f"mypai-gateway unreachable at {url}: {exc}") from exc

    async def capabilities(self) -> dict[str, Any]:
        params = {"ephemeral": "1"} if self.ephemeral else None
        return await self.request("GET", "/v1/mcp/capabilities", params=params, timeout=10.0)

    # Human I/O (/health, /v1/{informs,asks,approvals,reactions})
    async def health(self) -> dict[str, Any]:
        return await self.request("GET", "/health", timeout=5.0)

    async def react(
        self,
        emoji: str,
        *,
        target_ts: int | None = None,
        remove: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"emoji": emoji}
        if target_ts is not None:
            payload["target_ts"] = target_ts
        if remove:
            payload["remove"] = True
        return await self.request("POST", "/v1/reactions", json_body=payload, timeout=10.0)

    async def inform(
        self,
        body: str = "",
        *,
        title: str | None = None,
        fields: list[tuple[str, str]] | list[list[str]] | dict[str, str] | None = None,
        tier: Literal["work_complete", "alert", "info"] = "info",
        urgency: Literal["low", "normal", "urgent"] | None = None,
        interaction_mode: Literal["none", "confirm", "reactions"] = "none",
        reaction_actions: dict[str, dict[str, Any]] | None = None,
        follow_up: dict[str, Any] | None = None,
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
        target_channel: Literal["auto", "messenger", "desktop"] = "auto",
        unread_timeout_seconds: int | None = None,
        on_unread_timeout: Literal["callback", "escalate_messenger", "noop"] = "noop",
        unread_timeout_action: dict[str, Any] | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
        session_name: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        eff_sid, eff_title, eff_name = _resolve_session_fields(
            session_id, session_title, session_name, env=self._env
        )
        payload: dict[str, Any] = {
            "body": body,
            "tier": tier,
            "interaction_mode": interaction_mode,
            "target_channel": target_channel,
            "on_unread_timeout": on_unread_timeout,
            "attachments": list(attachments or []),
            "source": source or _default_caller_source(env=self._env),
            **_caller_meta_fields(env=self._env),
        }
        if urgency is not None:
            payload["urgency"] = urgency
        if title is not None:
            payload["title"] = title
        norm_fields = _normalize_fields(fields)
        if norm_fields:
            payload["fields"] = norm_fields
        if reaction_actions is not None:
            payload["reaction_actions"] = reaction_actions
        if follow_up is not None:
            payload["follow_up"] = follow_up
        if conversation_seed is not None:
            payload["conversation_seed"] = conversation_seed
        if ui_surface is not None:
            payload["ui_surface"] = ui_surface
        if link_preview is not None:
            payload["link_preview"] = link_preview
        if render_preview_card:
            payload["render_preview_card"] = True
        if voice_note:
            payload["voice_note"] = True
        if view_once:
            payload["view_once"] = True
        if no_urgent:
            payload["no_urgent"] = True
        if voice_text and voice_text.strip():
            payload["voice_text"] = voice_text.strip()
            if voice:
                payload["voice"] = voice
            if voice_model:
                payload["voice_model"] = voice_model
        if unread_timeout_seconds is not None:
            payload["unread_timeout_seconds"] = unread_timeout_seconds
        if unread_timeout_action is not None:
            payload["unread_timeout_action"] = unread_timeout_action
        if idempotency_key is not None:
            payload["idempotency_key"] = idempotency_key
        if metadata is not None:
            payload["metadata"] = metadata
        _attach_session_payload(
            payload,
            session_id=eff_sid,
            session_title=eff_title,
            session_name=eff_name,
        )
        return await self.request(
            "POST",
            "/v1/informs",
            json_body=payload,
            idempotency_key=idempotency_key,
            session_id=eff_sid,
            session_title=eff_title,
            session_name=eff_name,
            timeout=DEFAULT_HTTP_TIMEOUT_SECONDS,
        )

    async def ask_question(
        self,
        *,
        question: str,
        options: list[str] | None = None,
        allow_multiple: bool = False,
        free_text: bool = False,
        default_option: str | None = None,
        urgency: Literal["low", "normal", "urgent"] = "normal",
        mode: Literal["wait", "async"] = "wait",
        ttl_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS,
        target_channel: Literal["auto", "messenger", "desktop"] = "auto",
        action_hash: str | None = None,
        idempotency_key: str | None = None,
        source: str | None = None,
        ui_surface: dict[str, Any] | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
        session_name: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        eff_sid, eff_title, eff_name = _resolve_session_fields(
            session_id, session_title, session_name, env=self._env
        )
        opts = list(options or [])
        timeout = float(ttl_seconds) + 15.0 if mode == "wait" else DEFAULT_HTTP_TIMEOUT_SECONDS
        payload: dict[str, Any] = {
            "source": source or _default_caller_source(env=self._env),
            "question": question,
            "options": opts,
            "allow_multiple": allow_multiple,
            "free_text": bool(free_text or not opts),
            "default_option": default_option,
            "urgency": urgency,
            "mode": mode,
            "ttl_seconds": ttl_seconds,
            "target_channel": target_channel,
            "idempotency_key": idempotency_key,
            **_caller_meta_fields(env=self._env),
        }
        if ui_surface is not None:
            payload["ui_surface"] = ui_surface
        effective_meta: dict[str, Any] | None = dict(metadata) if metadata is not None else None
        if action_hash is not None:
            if effective_meta is None:
                effective_meta = {}
            effective_meta["action_hash"] = action_hash
        if effective_meta is not None:
            payload["metadata"] = effective_meta
        _attach_session_payload(
            payload,
            session_id=eff_sid,
            session_title=eff_title,
            session_name=eff_name,
        )
        return await self.request(
            "POST",
            "/v1/asks",
            json_body=payload,
            idempotency_key=idempotency_key,
            session_id=eff_sid,
            session_title=eff_title,
            session_name=eff_name,
            timeout=timeout,
        )

    async def request_approval(
        self,
        *,
        title: str,
        summary: str,
        risk: Literal["normal", "high"] = "normal",
        urgency: Literal["low", "normal", "urgent"] | None = None,
        mode: Literal["wait", "async"] = "wait",
        ttl_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS,
        target_channel: Literal["auto", "messenger", "desktop"] = "auto",
        callback_url: str | None = None,
        action_hash: str | None = None,
        idempotency_key: str | None = None,
        tool_call_id: str | None = None,
        parent_tool_call_id: str | None = None,
        plan_file_path: str | None = None,
        source: str | None = None,
        ui_surface: dict[str, Any] | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
        session_name: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        eff_sid, eff_title, eff_name = _resolve_session_fields(
            session_id, session_title, session_name, env=self._env
        )
        timeout = float(ttl_seconds) + 15.0 if mode == "wait" else DEFAULT_HTTP_TIMEOUT_SECONDS
        payload: dict[str, Any] = {
            "source": source or _default_caller_source(env=self._env),
            "title": title,
            "summary": summary,
            "risk": risk,
            "mode": mode,
            "ttl_seconds": ttl_seconds,
            "target_channel": target_channel,
            "callback_url": callback_url,
            "idempotency_key": idempotency_key,
            **_caller_meta_fields(env=self._env),
        }
        if urgency is not None:
            payload["urgency"] = urgency
        if action_hash is not None:
            payload["action_hash"] = action_hash
        if tool_call_id is not None:
            payload["tool_call_id"] = tool_call_id
        if parent_tool_call_id is not None:
            payload["parent_tool_call_id"] = parent_tool_call_id
        if plan_file_path is not None:
            payload["plan_file_path"] = plan_file_path
        if ui_surface is not None:
            payload["ui_surface"] = ui_surface
        if metadata is not None:
            payload["metadata"] = metadata
        _attach_session_payload(
            payload,
            session_id=eff_sid,
            session_title=eff_title,
            session_name=eff_name,
        )
        return await self.request(
            "POST",
            "/v1/approvals",
            json_body=payload,
            idempotency_key=idempotency_key,
            session_id=eff_sid,
            session_title=eff_title,
            session_name=eff_name,
            timeout=timeout,
        )

    async def list_approvals(self, *, status: str | None = None) -> dict[str, Any]:
        params = {"status": status} if status else None
        return await self.request("GET", "/v1/approvals", params=params, timeout=10.0)

    # Work Board (/v1/board/*)
    async def board_list(
        self,
        *,
        status: BoardStatus | None = None,
        privacy_scope: Literal["private_required", "non_private"] | None = None,
        since: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": max(1, min(int(limit), 500))}
        if status and status.strip():
            params["status"] = status.strip()
        if privacy_scope:
            params["privacy_scope"] = privacy_scope
        if since and since.strip():
            params["since"] = since.strip()
        return await self.request("GET", "/v1/board/cards", params=params, timeout=15.0)

    async def board_get(self, card_id: str) -> dict[str, Any]:
        encoded = _validate_path_segment(card_id, "card_id")
        return await self.request("GET", f"/v1/board/cards/{encoded}", timeout=15.0)

    async def board_create(
        self,
        *,
        title: str,
        description: str,
        source: Literal["lifeos", "principal"] = "principal",
        privacy_scope: Literal["non_private", "private_required"] = "private_required",
        stage_routes: dict[str, Any] | None = None,
        status: Literal["ideas", "backlog"] = "ideas",
        priority: int = 100,
        risk_level: Literal["low", "high"] = "low",
        repo_path: str | None = None,
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "title": title,
            "description": description,
            "source": source,
            "privacy_scope": privacy_scope,
            "status": status,
            "priority": priority,
            "risk_level": risk_level,
        }
        if stage_routes is not None:
            payload["stage_routes"] = stage_routes
        if repo_path is not None:
            payload["repo_path"] = repo_path
        if idempotency_key is not None:
            payload["idempotency_key"] = idempotency_key
        if metadata is not None:
            payload["metadata"] = metadata
        return await self.request(
            "POST",
            "/v1/board/cards",
            json_body=payload,
            idempotency_key=idempotency_key,
            timeout=15.0,
        )

    async def board_update(
        self,
        card_id: str,
        *,
        title: str | None = None,
        description: str | None = None,
        priority: int | None = None,
        risk_level: Literal["low", "high"] | None = None,
        repo_path: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        encoded = _validate_path_segment(card_id, "card_id")
        payload: dict[str, Any] = {}
        if title is not None:
            payload["title"] = title
        if description is not None:
            payload["description"] = description
        if priority is not None:
            payload["priority"] = priority
        if risk_level is not None:
            payload["risk_level"] = risk_level
        if repo_path is not None:
            payload["repo_path"] = repo_path
        if metadata is not None:
            payload["metadata"] = metadata
        if not payload:
            raise ToolError("board_update requires at least one field to update")
        return await self.request(
            "PATCH", f"/v1/board/cards/{encoded}", json_body=payload, timeout=15.0
        )

    async def board_action(
        self,
        card_id: str,
        action: BoardActionName,
        *,
        feedback: str | None = None,
        kind: Literal["adjust", "extend", "replan"] = "adjust",
        skip_replan: bool = False,
        reason: Literal["someday", "blocked", "paused-in-review"] = "someday",
        note: str | None = None,
        privacy_scope: Literal["non_private", "private_required"] | None = None,
        stage_routes: dict[str, Any] | None = None,
        priority: int | None = None,
        confirm_downgrade: bool = False,
    ) -> dict[str, Any]:
        encoded = _validate_path_segment(card_id, "card_id")
        if action == "promote":
            body: dict[str, Any] = {"confirm_downgrade": confirm_downgrade}
            if privacy_scope is not None:
                body["privacy_scope"] = privacy_scope
            if stage_routes is not None:
                body["stage_routes"] = stage_routes
            if priority is not None:
                body["priority"] = priority
            return await self.request(
                "POST", f"/v1/board/cards/{encoded}/promote", json_body=body, timeout=15.0
            )
        if action == "approve_plan":
            return await self.request(
                "POST", f"/v1/board/cards/{encoded}/approve-plan", timeout=15.0
            )
        if action == "request_changes":
            cleaned_fb = (feedback or "").strip()
            if not cleaned_fb:
                raise ToolError(
                    "board_action(action='request_changes') requires non-empty feedback"
                )
            return await self.request(
                "POST",
                f"/v1/board/cards/{encoded}/request-changes",
                json_body={"kind": kind, "feedback": cleaned_fb, "skip_replan": skip_replan},
                timeout=15.0,
            )
        if action == "replan":
            return await self.request("POST", f"/v1/board/cards/{encoded}/replan", timeout=15.0)
        if action == "ship":
            return await self.request("POST", f"/v1/board/cards/{encoded}/ship", timeout=15.0)
        if action == "park":
            body = {"reason": reason}
            if note is not None:
                body["note"] = note
            return await self.request(
                "POST", f"/v1/board/cards/{encoded}/park", json_body=body, timeout=15.0
            )
        if action == "resume":
            return await self.request("POST", f"/v1/board/cards/{encoded}/resume", timeout=15.0)
        if action == "privacy_scope":
            if privacy_scope is None:
                raise ToolError(
                    "board_action(action='privacy_scope') requires privacy_scope "
                    "('private_required' or 'non_private')"
                )
            body = {
                "privacy_scope": privacy_scope,
                "confirm_downgrade": confirm_downgrade,
            }
            if stage_routes is not None:
                body["stage_routes"] = stage_routes
            return await self.request(
                "POST",
                f"/v1/board/cards/{encoded}/privacy-scope",
                json_body=body,
                timeout=15.0,
            )
        raise ToolError(f"Unsupported board_action: {action!r}")

    async def board_merge(self, *, source_id: str, target_id: str) -> dict[str, Any]:
        clean_src = source_id.strip()
        clean_tgt = target_id.strip()
        if not clean_src or not clean_tgt:
            raise ToolError("board_merge requires non-empty source_id and target_id")
        if clean_src == clean_tgt:
            raise ToolError("board_merge requires distinct source_id and target_id")
        encoded_target = _validate_path_segment(clean_tgt, "target_id")
        _validate_path_segment(clean_src, "source_id")
        return await self.request(
            "POST",
            f"/v1/board/cards/{encoded_target}/merge",
            json_body={"source_id": clean_src},
            timeout=15.0,
        )

    async def board_plan(self, card_id: str) -> dict[str, Any]:
        encoded = _validate_path_segment(card_id, "card_id")
        return await self.request("GET", f"/v1/board/cards/{encoded}/plan", timeout=15.0)

    # Peers (/v1/peers/* — Gateway-owned daemon.sock hub)
    async def peers_policy(self) -> dict[str, Any]:
        return await self.request("GET", "/v1/peers/policy", timeout=10.0)

    async def list_peers(self) -> dict[str, Any]:
        return await self.request("GET", "/v1/peers", timeout=15.0)

    async def send_peer(
        self,
        *,
        target: str,
        message: str,
        mode: Literal["prompt", "steer", "follow_up"] = "prompt",
        wait_reply: bool = True,
        timeout_s: int = 60,
    ) -> dict[str, Any]:
        if not message.strip():
            raise ToolError("message must not be empty")
        bounded_timeout = max(5, min(int(timeout_s), 1800))
        payload: dict[str, Any] = {
            "target": target.strip(),
            "message": message,
            "mode": mode,
            "wait_reply": wait_reply,
            "timeout_s": bounded_timeout,
            "sender": _default_caller_source(env=self._env),
        }
        http_timeout = float(bounded_timeout) + 15.0 if wait_reply else 30.0
        return await self.request("POST", "/v1/peers/send", json_body=payload, timeout=http_timeout)

    async def read_inbox(
        self,
        *,
        peer_id: str = "",
        clear: bool = True,
        turn_id: str = "",
        limit: int = 20,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "clear": "true" if clear else "false",
            "limit": max(1, min(int(limit), 100)),
        }
        if peer_id.strip():
            params["peer_id"] = peer_id.strip()
        if turn_id.strip():
            params["turn_id"] = turn_id.strip()
        return await self.request("GET", "/v1/peers/inbox", params=params, timeout=15.0)

    async def start_peer(self, peer_id: str) -> dict[str, Any]:
        return await self.request(
            "POST", "/v1/peers/start", json_body={"peer_id": peer_id.strip()}, timeout=30.0
        )

    async def abort_peer(self, peer_id: str) -> dict[str, Any]:
        return await self.request(
            "POST", "/v1/peers/abort", json_body={"peer_id": peer_id.strip()}, timeout=15.0
        )

    async def stop_peer(self, peer_id: str) -> dict[str, Any]:
        return await self.request(
            "POST", "/v1/peers/stop", json_body={"peer_id": peer_id.strip()}, timeout=30.0
        )

    # Workflows (/v1/workflows/* — Gateway-fronted Dagu MCP/API)
    async def dagu_read(
        self,
        *,
        target: str,
        name: str | None = None,
        dagRunId: str | None = None,
        stepName: str | None = None,
        query: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"target": target}
        if name is not None:
            payload["name"] = name
        if dagRunId is not None:
            payload["dagRunId"] = dagRunId
        if stepName is not None:
            payload["stepName"] = stepName
        if query is not None:
            payload["query"] = query
        if extra:
            payload.update(extra)
        return await self.request("POST", "/v1/workflows/read", json_body=payload, timeout=30.0)

    async def dagu_change(
        self,
        *,
        type: str,
        mode: Literal["preview", "apply"] = "preview",
        name: str | None = None,
        spec: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"type": type, "mode": mode}
        if name is not None:
            payload["name"] = name
        if spec is not None:
            payload["spec"] = spec
        if extra:
            payload.update(extra)
        return await self.request("POST", "/v1/workflows/change", json_body=payload, timeout=30.0)

    async def dagu_execute(
        self,
        *,
        action: str,
        name: str | None = None,
        targetType: Literal["dag", "inline_spec"] | None = None,
        spec: str | None = None,
        dagRunId: str | None = None,
        params: str | dict[str, Any] | None = None,
        queue: str | None = None,
        wait: bool | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"action": action}
        if name is not None:
            payload["name"] = name
        if targetType is not None:
            payload["targetType"] = targetType
        if spec is not None:
            payload["spec"] = spec
        if dagRunId is not None:
            payload["dagRunId"] = dagRunId
        if params is not None:
            payload["params"] = params
        if queue is not None:
            payload["queue"] = queue
        if wait is not None:
            payload["wait"] = wait
        if extra:
            payload.update(extra)
        timeout = 330.0 if wait else 30.0
        return await self.request(
            "POST", "/v1/workflows/execute", json_body=payload, timeout=timeout
        )

    async def dagu_watch(
        self,
        *,
        target: str = "run",
        name: str | None = None,
        dagRunId: str | None = None,
        waitTimeoutSeconds: int = 60,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        bounded_wait = max(1, min(int(waitTimeoutSeconds), 300))
        payload: dict[str, Any] = {"target": target, "waitTimeoutSeconds": bounded_wait}
        if name is not None:
            payload["name"] = name
        if dagRunId is not None:
            payload["dagRunId"] = dagRunId
        if extra:
            payload.update(extra)
        return await self.request(
            "POST",
            "/v1/workflows/watch",
            json_body=payload,
            timeout=float(bounded_wait) + 15.0,
        )

    # Media & Documents (/v1/media/*)
    async def list_media_models(self) -> dict[str, Any]:
        return await self.request("GET", "/v1/media/models", timeout=15.0)

    async def transcribe_audio(
        self,
        *,
        audio_path: str,
        language: str | None = None,
        model: str = DEFAULT_LOCAL_STT_MODEL,
        prompt: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"audio_path": audio_path, "model": model}
        if language is not None:
            payload["language"] = language
        if prompt is not None:
            payload["prompt"] = prompt
        return await self.request("POST", "/v1/media/stt", json_body=payload, timeout=120.0)

    async def speak_text(
        self,
        *,
        text: str,
        voice: str = DEFAULT_TTS_VOICE,
        model: str = DEFAULT_LOCAL_TTS_MODEL,
        response_format: AudioFormat = "wav",
        speed: float = 1.0,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "text": text,
            "voice": voice,
            "model": model,
            "response_format": response_format,
            "speed": speed,
        }
        if output_path is not None:
            payload["output_path"] = output_path
        return await self.request("POST", "/v1/media/tts", json_body=payload, timeout=120.0)

    async def embed_text(
        self,
        *,
        texts: list[str] | str,
        model: str = DEFAULT_LOCAL_EMBED_MODEL,
        query_prefix: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "texts": texts,
            "model": model,
            "query_prefix": query_prefix,
        }
        return await self.request("POST", "/v1/media/embedding", json_body=payload, timeout=60.0)

    async def generate_image(
        self,
        *,
        prompt: str,
        model: str = DEFAULT_LOCAL_IMAGE_MODEL,
        size: str = "1024x1024",
        n: int = 1,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "prompt": prompt,
            "model": model,
            "size": size,
            "n": n,
        }
        if output_path is not None:
            payload["output_path"] = output_path
        return await self.request("POST", "/v1/media/image", json_body=payload, timeout=180.0)

    async def extract_document(
        self,
        *,
        document_path: str,
        content_format: DocumentContentFormat = "markdown",
        ocr: bool = False,
        force_ocr: bool = False,
        ocr_language: str | None = None,
        pdf_page_limit: int | None = None,
        max_chars: int = DEFAULT_DOCUMENT_MAX_CHARS,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "document_path": document_path,
            "content_format": content_format,
            "ocr": ocr,
            "force_ocr": force_ocr,
            "max_chars": max_chars,
        }
        if ocr_language is not None:
            payload["ocr_language"] = ocr_language
        if pdf_page_limit is not None:
            payload["pdf_page_limit"] = pdf_page_limit
        if output_path is not None:
            payload["output_path"] = output_path
        return await self.request(
            "POST", "/v1/media/extract-document", json_body=payload, timeout=120.0
        )

    # Desktop Audio & MPRIS (/v1/media/{desktop-sound,mpris})
    async def desktop_play_sound(
        self,
        *,
        sound: str | None = None,
        file_path: str | None = None,
        volume: float | None = None,
    ) -> dict[str, Any]:
        if not (sound and sound.strip()) and not (file_path and file_path.strip()):
            raise ToolError("desktop_play_sound requires either 'sound' or 'file_path'")
        payload: dict[str, Any] = {}
        if sound is not None and sound.strip():
            payload["sound"] = sound.strip()
        if file_path is not None and file_path.strip():
            payload["file_path"] = file_path.strip()
        if volume is not None:
            payload["volume"] = volume
        return await self.request(
            "POST", "/v1/media/desktop-sound", json_body=payload, timeout=15.0
        )

    async def desktop_mpris(
        self,
        *,
        action: MprisAction,
        player: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"action": action}
        if player is not None and player.strip():
            payload["player"] = player.strip()
        return await self.request("POST", "/v1/media/mpris", json_body=payload, timeout=15.0)

    async def desktop_banner(
        self,
        *,
        text: str,
        title: str = "",
        level: BannerLevel = "info",
        duration_ms: int = 4500,
        source: str = "mcp",
    ) -> dict[str, Any]:
        if not text.strip():
            raise ToolError("desktop_banner requires non-empty 'text'")
        payload: dict[str, Any] = {
            "text": text.strip(),
            "title": title.strip(),
            "level": level,
            "duration_ms": max(1000, min(60000, int(duration_ms))),
            "source": source.strip() or "mcp",
        }
        return await self.request(
            "POST", "/v1/media/desktop-banner", json_body=payload, timeout=10.0
        )

    # Privileged Ephemeral Execution (/v1/privileged/run)
    async def privileged_run(
        self,
        *,
        profile: PrivilegedProfile,
        args: list[str] | None = None,
        reason: str | None = None,
        mode: Literal["async", "wait"] = "async",
        source: str | None = None,
        timeout_seconds: int = 120,
    ) -> dict[str, Any]:
        arg_list = [str(a) for a in (args or [])]
        for item in arg_list:
            if "kpxc://" in item.lower():
                raise ToolError(
                    "privileged_run rejects arbitrary kpxc:// secret URIs; "
                    "secrets are bound strictly to pre-declared capability profiles."
                )
        eff_sid, eff_title, eff_name = _resolve_session_fields(env=self._env)
        payload: dict[str, Any] = {
            "profile": profile,
            "args": arg_list,
            "mode": mode,
            "source": source or _default_caller_source(env=self._env),
            "timeout_seconds": max(5, min(int(timeout_seconds), 600)),
            **_caller_meta_fields(env=self._env),
        }
        if reason is not None and reason.strip():
            payload["reason"] = reason.strip()
        _attach_session_payload(
            payload,
            session_id=eff_sid,
            session_title=eff_title,
            session_name=eff_name,
        )
        return await self.request(
            "POST",
            "/v1/privileged/run",
            json_body=payload,
            session_id=eff_sid,
            session_title=eff_title,
            session_name=eff_name,
            timeout=max(30.0, float(timeout_seconds) + 30.0),
        )

    # Admin Host Ops (/v1/system/* — Gateway derives role strictly from token)
    async def system_upgrade(
        self,
        *,
        target: SystemUpgradeTarget = "mypai",
        source: str | None = None,
    ) -> dict[str, Any]:
        clean_target = target.strip()
        if not clean_target:
            raise ToolError("gateway_system_upgrade requires non-empty target")
        eff_sid, eff_title, eff_name = _resolve_session_fields(env=self._env)
        payload: dict[str, Any] = {
            "target": clean_target,
            "source": source or _default_caller_source(env=self._env),
            **_caller_meta_fields(env=self._env),
        }
        _attach_session_payload(
            payload,
            session_id=eff_sid,
            session_title=eff_title,
            session_name=eff_name,
        )
        return await self.request(
            "POST",
            "/v1/system/upgrade",
            json_body=payload,
            session_id=eff_sid,
            session_title=eff_title,
            session_name=eff_name,
            timeout=30.0,
        )

    async def system_restart(
        self,
        *,
        target: SystemRestartTarget,
        source: str | None = None,
    ) -> dict[str, Any]:
        clean_target = target.strip()
        if not clean_target:
            raise ToolError("gateway_system_restart requires non-empty target")
        eff_sid, eff_title, eff_name = _resolve_session_fields(env=self._env)
        payload: dict[str, Any] = {
            "unit": clean_target,
            "source": source or _default_caller_source(env=self._env),
            **_caller_meta_fields(env=self._env),
        }
        _attach_session_payload(
            payload,
            session_id=eff_sid,
            session_title=eff_title,
            session_name=eff_name,
        )
        return await self.request(
            "POST",
            "/v1/system/restart",
            json_body=payload,
            session_id=eff_sid,
            session_title=eff_title,
            session_name=eff_name,
            timeout=30.0,
        )

    # Gateway Sole PIM Vault (/v1/pim/* — local roles only; cloud tokens denied 403)
    async def pim_summary(self) -> dict[str, Any]:
        return await self.request("GET", "/v1/pim/summary", timeout=15.0)

    async def pim_sync(
        self,
        *,
        days: int | None = None,
        mail_limit: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if days is not None:
            payload["days"] = max(1, min(int(days), 90))
        if mail_limit is not None:
            payload["mail_limit"] = max(1, min(int(mail_limit), 200))
        return await self.request("POST", "/v1/pim/sync", json_body=payload, timeout=90.0)

    async def pim_mail_list(
        self,
        *,
        folder: str | None = None,
        limit: int = 20,
        query: str | None = None,
        unread_only: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": max(1, min(int(limit), 200))}
        if folder and folder.strip():
            params["folder"] = folder.strip()
        if query and query.strip():
            params["q"] = query.strip()
        if unread_only:
            params["unread"] = "1"
        return await self.request("GET", "/v1/pim/mail", params=params, timeout=30.0)

    async def pim_mail_read(
        self,
        *,
        message_id: str,
        folder: str | None = None,
    ) -> dict[str, Any]:
        enc_id = _validate_path_segment(message_id, "message_id")
        params: dict[str, Any] | None = (
            {"folder": folder.strip()} if (folder and folder.strip()) else None
        )
        return await self.request("GET", f"/v1/pim/mail/{enc_id}", params=params, timeout=30.0)

    async def pim_mail_draft(
        self,
        *,
        to: str,
        subject: str,
        body: str,
        cc: str | None = None,
        reply_to_message_id: str | None = None,
        folder: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"to": to, "subject": subject, "body": body}
        if cc and cc.strip():
            payload["cc"] = cc.strip()
        if reply_to_message_id and reply_to_message_id.strip():
            payload["reply_to_message_id"] = reply_to_message_id.strip()
        if folder and folder.strip():
            payload["folder"] = folder.strip()
        return await self.request("POST", "/v1/pim/mail/drafts", json_body=payload, timeout=30.0)

    async def pim_mail_move(
        self,
        *,
        message_id: str,
        dest_folder: str,
        folder: str | None = None,
    ) -> dict[str, Any]:
        enc_id = _validate_path_segment(message_id, "message_id")
        payload: dict[str, Any] = {"dest_folder": dest_folder}
        if folder and folder.strip():
            payload["folder"] = folder.strip()
        return await self.request(
            "POST", f"/v1/pim/mail/{enc_id}/move", json_body=payload, timeout=30.0
        )

    async def pim_mail_flag(
        self,
        *,
        message_id: str,
        add_flags: list[str] | None = None,
        remove_flags: list[str] | None = None,
        folder: str | None = None,
    ) -> dict[str, Any]:
        enc_id = _validate_path_segment(message_id, "message_id")
        payload: dict[str, Any] = {
            "add_flags": list(add_flags or []),
            "remove_flags": list(remove_flags or []),
        }
        if folder and folder.strip():
            payload["folder"] = folder.strip()
        return await self.request(
            "POST", f"/v1/pim/mail/{enc_id}/flag", json_body=payload, timeout=30.0
        )

    async def pim_cal_list(
        self,
        *,
        days: int = 7,
        start: str | None = None,
        end: str | None = None,
        query: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"days": max(1, min(int(days), 365))}
        if start and start.strip():
            params["start"] = start.strip()
        if end and end.strip():
            params["end"] = end.strip()
        if query and query.strip():
            params["q"] = query.strip()
        return await self.request("GET", "/v1/pim/calendar", params=params, timeout=30.0)

    async def pim_cal_upsert(
        self,
        *,
        title: str,
        start: str,
        end: str | None = None,
        uid: str | None = None,
        all_day: bool = False,
        location: str = "",
        description: str = "",
        calendar: str | None = None,
        etag: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "title": title,
            "start": start,
            "all_day": bool(all_day),
            "location": location,
            "description": description,
        }
        if end and end.strip():
            payload["end"] = end.strip()
        if uid and uid.strip():
            payload["uid"] = uid.strip()
        if calendar and calendar.strip():
            payload["calendar"] = calendar.strip()
        if etag and etag.strip():
            payload["etag"] = etag.strip()
        return await self.request(
            "POST", "/v1/pim/calendar/events", json_body=payload, timeout=30.0
        )

    async def pim_contacts_list(
        self,
        *,
        query: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": max(1, min(int(limit), 1000))}
        if query and query.strip():
            params["q"] = query.strip()
        return await self.request("GET", "/v1/pim/contacts", params=params, timeout=30.0)

    async def pim_contacts_upsert(
        self,
        *,
        name: str,
        emails: list[str] | None = None,
        phone_numbers: list[str] | None = None,
        org: str = "",
        note: str = "",
        uid: str | None = None,
        etag: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": name,
            "emails": list(emails or []),
            "phone_numbers": list(phone_numbers or []),
            "org": org,
            "note": note,
        }
        if uid and uid.strip():
            payload["uid"] = uid.strip()
        if etag and etag.strip():
            payload["etag"] = etag.strip()
        return await self.request("POST", "/v1/pim/contacts", json_body=payload, timeout=30.0)


class UnifiedMcpServer(MCPServer):
    """MCPServer subclass that dynamically filters advertised and callable tools via Gateway."""

    def __init__(
        self,
        gateway: UnifiedGatewayClient,
        *,
        initial_capabilities: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(
            name="mypai",
            instructions=(
                "Unified role-gated MyPAI control-plane MCP server backed strictly by "
                "mypai-gateway (/v1/*): Human I/O, Work Board, live conversational peers, "
                "durable Dagu workflows, local media & xberg document extraction, desktop "
                "sound/MPRIS, privileged ephemeral execution, and admin host ops."
            ),
        )
        self._gateway = gateway
        self._cap_lock = asyncio.Lock()
        self._capabilities: dict[str, Any] | None = None
        self._allowed_tools: frozenset[str] | None = None
        if initial_capabilities is not None:
            self._apply_capabilities(initial_capabilities)

    @property
    def gateway(self) -> UnifiedGatewayClient:
        return self._gateway

    @property
    def capabilities(self) -> dict[str, Any] | None:
        return dict(self._capabilities) if self._capabilities is not None else None

    @property
    def allowed_tools(self) -> frozenset[str] | None:
        return self._allowed_tools

    def _apply_capabilities(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        raw_tools = payload.get("tools")
        if not isinstance(raw_tools, list):
            raise ToolError("Gateway /v1/mcp/capabilities response missing 'tools' list")
        allowed = frozenset(str(t).strip() for t in raw_tools if isinstance(t, str) and t.strip())
        normalized = dict(payload)
        self._capabilities = normalized
        self._allowed_tools = allowed
        return normalized

    async def sync_capabilities(self, *, force: bool = False) -> dict[str, Any]:
        """Query ``GET /v1/mcp/capabilities`` and cache the server-computed tool allowlist."""
        if not force and self._capabilities is not None and self._allowed_tools is not None:
            return dict(self._capabilities)
        async with self._cap_lock:
            if not force and self._capabilities is not None and self._allowed_tools is not None:
                return dict(self._capabilities)
            payload = await self._gateway.capabilities()
            return self._apply_capabilities(payload)

    async def list_tools(self) -> list[MCPTool]:
        """Advertise ONLY the server-computed tool list from ``GET /v1/mcp/capabilities``."""
        try:
            await self.sync_capabilities()
        except ToolError as exc:
            log.warning("Failed to fetch Gateway MCP capabilities (fail-closed): %s", exc)
            return []
        allowed = self._allowed_tools or frozenset()
        all_tools = await super().list_tools()
        return [tool for tool in all_tools if tool.name in allowed]

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Any = None,
    ) -> Any:
        """Enforce server-computed capability allowlist before dispatching tool execution."""
        await self.sync_capabilities()
        allowed = self._allowed_tools or frozenset()
        if name not in allowed:
            role = (self._capabilities or {}).get("role", "limited")
            eph = bool((self._capabilities or {}).get("ephemeral", self._gateway.ephemeral))
            raise ToolError(
                f"Tool '{name}' is not permitted for caller role '{role}' (ephemeral={eph})."
            )
        return await super().call_tool(name, arguments, context)


def build_server(
    client: UnifiedGatewayClient | None = None,
    *,
    initial_capabilities: Mapping[str, Any] | None = None,
) -> UnifiedMcpServer:
    """Create the unified role-gated ``mypai`` MCP server registering all 35 canonical tools."""
    gw = client or UnifiedGatewayClient()
    mcp = UnifiedMcpServer(gw, initial_capabilities=initial_capabilities)

    # Human I/O (6)
    @mcp.tool()
    async def principal_inform(
        body: str = "",
        title: str | None = None,
        fields: list[tuple[str, str]] | list[list[str]] | dict[str, str] | None = None,
        tier: Literal["work_complete", "alert", "info"] = "info",
        urgency: Literal["low", "normal", "urgent"] | None = None,
        interaction_mode: Literal["none", "confirm", "reactions"] = "none",
        reaction_actions: dict[str, dict[str, Any]] | None = None,
        follow_up: dict[str, Any] | None = None,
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
        target_channel: Literal["auto", "messenger", "desktop"] = "auto",
        unread_timeout_seconds: int | None = None,
        on_unread_timeout: Literal["callback", "escalate_messenger", "noop"] = "noop",
        unread_timeout_action: dict[str, Any] | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
        session_name: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send a unified principal inform via mypai-gateway (/v1/informs).

        Example: {"title": "Nightly Backup", "body": "Snapshot completed.", "fields": [["Status", "OK"]], "tier": "info", "urgency": "low"}
        """
        try:
            return await gw.inform(
                body,
                title=title,
                fields=fields,
                tier=tier,
                urgency=urgency,
                interaction_mode=interaction_mode,
                reaction_actions=reaction_actions,
                follow_up=follow_up,
                conversation_seed=conversation_seed,
                attachments=attachments,
                ui_surface=ui_surface,
                link_preview=link_preview,
                render_preview_card=render_preview_card,
                voice_note=voice_note,
                view_once=view_once,
                no_urgent=no_urgent,
                voice_text=voice_text,
                voice=voice,
                voice_model=voice_model,
                target_channel=target_channel,
                unread_timeout_seconds=unread_timeout_seconds,
                on_unread_timeout=on_unread_timeout,
                unread_timeout_action=unread_timeout_action,
                source=source,
                idempotency_key=idempotency_key,
                session_id=session_id,
                session_title=session_title,
                session_name=session_name,
                metadata=metadata,
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool()
    async def principal_ask_question(
        question: str,
        options: list[str] | None = None,
        allow_multiple: bool = False,
        free_text: bool = False,
        default_option: str | None = None,
        urgency: Literal["low", "normal", "urgent"] = "normal",
        mode: Literal["wait", "async"] = "wait",
        ttl_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS,
        target_channel: Literal["auto", "messenger", "desktop"] = "auto",
        action_hash: str | None = None,
        idempotency_key: str | None = None,
        source: str | None = None,
        ui_surface: dict[str, Any] | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
        session_name: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Ask the principal a structured or free-text question via mypai-gateway (/v1/asks).

        Example: {"question": "Deploy now?", "options": ["Deploy", "Wait"], "urgency": "normal", "mode": "async", "ttl_seconds": 300}
        """
        normalized_options = list(options or [])
        if len(normalized_options) == 1 and normalized_options[0].strip().startswith("["):
            try:
                parsed = json.loads(normalized_options[0])
                if isinstance(parsed, list) and all(isinstance(x, str) for x in parsed):
                    normalized_options = parsed
            except json.JSONDecodeError:
                pass
        return await gw.ask_question(
            question=question,
            options=normalized_options,
            allow_multiple=allow_multiple,
            free_text=bool(free_text or not normalized_options),
            default_option=default_option,
            urgency=urgency,
            mode=mode,
            ttl_seconds=ttl_seconds,
            target_channel=target_channel,
            action_hash=action_hash,
            idempotency_key=idempotency_key,
            source=source,
            ui_surface=ui_surface,
            session_id=session_id,
            session_title=session_title,
            session_name=session_name,
            metadata=metadata,
        )

    @mcp.tool()
    async def principal_request_approval(
        title: str,
        summary: str,
        risk: Literal["normal", "high"] = "normal",
        urgency: Literal["low", "normal", "urgent"] | None = None,
        mode: Literal["wait", "async"] = "wait",
        ttl_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS,
        target_channel: Literal["auto", "messenger", "desktop"] = "auto",
        callback_url: str | None = None,
        action_hash: str | None = None,
        idempotency_key: str | None = None,
        tool_call_id: str | None = None,
        parent_tool_call_id: str | None = None,
        plan_file_path: str | None = None,
        source: str | None = None,
        ui_surface: dict[str, Any] | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
        session_name: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Request explicit principal approval via mypai-gateway (/v1/approvals).

        Example: {"title": "Push branch", "summary": "git push origin feature/m1", "risk": "normal", "mode": "wait"}
        """
        return await gw.request_approval(
            title=title,
            summary=summary,
            risk=risk,
            urgency=urgency,
            mode=mode,
            ttl_seconds=ttl_seconds,
            target_channel=target_channel,
            callback_url=callback_url,
            action_hash=action_hash,
            idempotency_key=idempotency_key,
            tool_call_id=tool_call_id,
            parent_tool_call_id=parent_tool_call_id,
            plan_file_path=plan_file_path,
            source=source,
            ui_surface=ui_surface,
            session_id=session_id,
            session_title=session_title,
            session_name=session_name,
            metadata=metadata,
        )

    @mcp.tool()
    async def principal_list_approvals(status: str | None = None) -> dict[str, Any]:
        """List principal approval requests (pending|approved|denied|expired|cancelled).

        Example: {"status": "pending"}
        """
        return await gw.list_approvals(status=status)

    @mcp.tool()
    async def principal_react(
        emoji: str,
        target_ts: int | None = None,
        remove: bool = False,
    ) -> dict[str, Any]:
        """Add or silently remove an emoji reaction on a principal Signal message.

        Example: {"emoji": "👀", "remove": true}
        """
        return await gw.react(emoji, target_ts=target_ts, remove=remove)

    @mcp.tool()
    async def principal_gateway_health() -> dict[str, Any]:
        """Check health of mypai-gateway, Postgres, and Signal SSE connection.

        Example: {}
        """
        return await gw.health()

    # Work Board (7)
    @mcp.tool()
    async def board_list(
        status: BoardStatus | None = None,
        privacy_scope: Literal["private_required", "non_private"] | None = None,
        since: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        """List Work Board cards via mypai-gateway (GET /v1/board/cards).

        Example: {"status": "review", "limit": 20}
        """
        return await gw.board_list(
            status=status,
            privacy_scope=privacy_scope,
            since=since,
            limit=limit,
        )

    @mcp.tool()
    async def board_get(card_id: str) -> dict[str, Any]:
        """Fetch full details for a Work Board card (GET /v1/board/cards/{card_id}).

        Example: {"card_id": "WK-0196..."}
        """
        return await gw.board_get(card_id)

    @mcp.tool()
    async def board_create(
        title: str,
        description: str,
        source: Literal["lifeos", "principal"] = "principal",
        privacy_scope: Literal["non_private", "private_required"] = "private_required",
        stage_routes: dict[str, Any] | None = None,
        status: Literal["ideas", "backlog"] = "ideas",
        priority: int = 100,
        risk_level: Literal["low", "high"] = "low",
        repo_path: str | None = None,
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a new Work Board card via mypai-gateway (POST /v1/board/cards).

        Example: {"title": "Add health badge", "description": "Show probe state", "privacy_scope": "non_private"}
        """
        return await gw.board_create(
            title=title,
            description=description,
            source=source,
            privacy_scope=privacy_scope,
            stage_routes=stage_routes,
            status=status,
            priority=priority,
            risk_level=risk_level,
            repo_path=repo_path,
            idempotency_key=idempotency_key,
            metadata=metadata,
        )

    @mcp.tool()
    async def board_update(
        card_id: str,
        title: str | None = None,
        description: str | None = None,
        priority: int | None = None,
        risk_level: Literal["low", "high"] | None = None,
        repo_path: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update editable fields on a Work Board card (PATCH /v1/board/cards/{card_id}).

        Example: {"card_id": "WK-0196...", "priority": 200}
        """
        return await gw.board_update(
            card_id,
            title=title,
            description=description,
            priority=priority,
            risk_level=risk_level,
            repo_path=repo_path,
            metadata=metadata,
        )

    @mcp.tool()
    async def board_action(
        card_id: str,
        action: BoardActionName,
        feedback: str | None = None,
        kind: Literal["adjust", "extend", "replan"] = "adjust",
        skip_replan: bool = False,
        reason: Literal["someday", "blocked", "paused-in-review"] = "someday",
        note: str | None = None,
        privacy_scope: Literal["non_private", "private_required"] | None = None,
        stage_routes: dict[str, Any] | None = None,
        priority: int | None = None,
        confirm_downgrade: bool = False,
    ) -> dict[str, Any]:
        """Perform a canonical lifecycle action on a Work Board card.

        Example: {"card_id": "WK-0196...", "action": "promote"}
        """
        return await gw.board_action(
            card_id,
            action,
            feedback=feedback,
            kind=kind,
            skip_replan=skip_replan,
            reason=reason,
            note=note,
            privacy_scope=privacy_scope,
            stage_routes=stage_routes,
            priority=priority,
            confirm_downgrade=confirm_downgrade,
        )

    @mcp.tool()
    async def board_merge(source_id: str, target_id: str) -> dict[str, Any]:
        """Atomically merge source_id into target_id in the same non-active lane.

        Example: {"source_id": "WK-source", "target_id": "WK-target"}
        """
        return await gw.board_merge(source_id=source_id, target_id=target_id)

    @mcp.tool()
    async def board_plan(card_id: str) -> dict[str, Any]:
        """Fetch read-only structured plan artifact content for a Work Board card.

        Example: {"card_id": "WK-0196..."}
        """
        return await gw.board_plan(card_id)

    # Live Peers (7 — via Gateway /v1/peers/*)
    @mcp.tool()
    async def peers_policy() -> dict[str, Any]:
        """Inspect caller's active role capabilities and Gateway-owned daemon.sock mesh status.

        Example: {}
        """
        return await gw.peers_policy()

    @mcp.tool()
    async def list_peers() -> dict[str, Any]:
        """List live conversational peers (omp/lifeos terminals, Gateway sessions, Pulse) with role-computed actions[].

        Example: {}
        """
        return await gw.list_peers()

    @mcp.tool()
    async def send_peer(
        target: str,
        message: str,
        mode: Literal["prompt", "steer", "follow_up"] = "prompt",
        wait_reply: bool = True,
        timeout_s: Annotated[
            int,
            Field(ge=5, le=1800, description="Reply wait timeout in seconds (5 to 1800)."),
        ] = 60,
    ) -> dict[str, Any]:
        """Send a live message/steer to a peer (`session:<name>` or `pid:<N>[/<subagent>]`) via Gateway.

        Example: {"target": "session:lifeos-ops", "message": "Summarize PIM status", "mode": "prompt", "wait_reply": true}
        """
        return await gw.send_peer(
            target=target,
            message=message,
            mode=mode,
            wait_reply=wait_reply,
            timeout_s=timeout_s,
        )

    @mcp.tool()
    async def read_inbox(
        peer_id: str = "",
        clear: bool = True,
        turn_id: str = "",
        limit: Annotated[
            int,
            Field(ge=1, le=100, description="Maximum session turns to return (1 to 100)."),
        ] = 20,
    ) -> dict[str, Any]:
        """Read per-caller Gateway mesh inbox (empty peer_id) or named session turns (`session:<name>`).

        Example: {"peer_id": "session:lifeos-ops", "turn_id": "TN-019..."}
        """
        return await gw.read_inbox(peer_id=peer_id, clear=clear, turn_id=turn_id, limit=limit)

    @mcp.tool()
    async def start_peer(peer_id: str) -> dict[str, Any]:
        """Start a configured mypai-gateway named session (`session:<name>`, coordinator/admin).

        Example: {"peer_id": "session:principal-chat"}
        """
        return await gw.start_peer(peer_id)

    @mcp.tool()
    async def abort_peer(peer_id: str) -> dict[str, Any]:
        """Abort an in-flight turn on `session:<name>` (coordinator/admin) or SIGINT `pid:<N>` (admin).

        Example: {"peer_id": "session:principal-chat"}
        """
        return await gw.abort_peer(peer_id)

    @mcp.tool()
    async def stop_peer(peer_id: str) -> dict[str, Any]:
        """Gracefully stop `session:<name>` (coordinator/admin), `pulse` (admin), or `pid:<N>` (admin).

        Example: {"peer_id": "session:principal-chat"}
        """
        return await gw.stop_peer(peer_id)

    # Durable Workflows (4 — via Gateway /v1/workflows/*)
    @mcp.tool(
        description=(
            "Read Dagu DAG definitions, runs, logs, queues, wiki, or worker nodes via mypai-gateway.\n"
            f"{TOOL_CONTRACT_GUIDANCE['dagu_read']}\n"
            f"{TOOL_EXAMPLES['dagu_read']}"
        ),
    )
    async def dagu_read(
        target: DaguReadTarget | str,
        name: str | None = None,
        dagRunId: str | None = None,
        stepName: str | None = None,
        query: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await gw.dagu_read(
            target=str(target),
            name=name,
            dagRunId=dagRunId,
            stepName=stepName,
            query=query,
            extra=extra,
        )

    @mcp.tool(
        description=(
            "Preview or apply Dagu DAG/wiki changes via mypai-gateway (coordinator/admin; cloud privacy-guarded).\n"
            f"{TOOL_CONTRACT_GUIDANCE['dagu_change']}\n"
            f"{TOOL_EXAMPLES['dagu_change']}"
        ),
    )
    async def dagu_change(
        type: str,
        mode: Literal["preview", "apply"] = "preview",
        name: str | None = None,
        spec: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await gw.dagu_change(
            type=type,
            mode=mode,
            name=name,
            spec=spec,
            extra=extra,
        )

    @mcp.tool(
        description=(
            "Execute or control a stored DAG or inline YAML spec via mypai-gateway (cloud privacy-guarded).\n"
            f"{TOOL_CONTRACT_GUIDANCE['dagu_execute']}\n"
            f"{TOOL_EXAMPLES['dagu_execute']}"
        ),
    )
    async def dagu_execute(
        action: str,
        name: str | None = None,
        targetType: Literal["dag", "inline_spec"] | None = None,
        spec: str | None = None,
        dagRunId: str | None = None,
        params: str | dict[str, Any] | None = None,
        queue: str | None = None,
        wait: bool | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await gw.dagu_execute(
            action=action,
            name=name,
            targetType=targetType,
            spec=spec,
            dagRunId=dagRunId,
            params=params,
            queue=queue,
            wait=wait,
            extra=extra,
        )

    @mcp.tool(
        description=(
            "Watch a running Dagu DAG execution until completion or timeout via mypai-gateway.\n"
            f"{TOOL_EXAMPLES['dagu_watch']}"
        ),
    )
    async def dagu_watch(
        target: str = "run",
        name: str | None = None,
        dagRunId: str | None = None,
        waitTimeoutSeconds: Annotated[
            int,
            Field(ge=1, le=300, description="Maximum seconds to wait (1 to 300)."),
        ] = 60,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await gw.dagu_watch(
            target=target,
            name=name,
            dagRunId=dagRunId,
            waitTimeoutSeconds=waitTimeoutSeconds,
            extra=extra,
        )

    # Local Media & Documents (6 — via Gateway /v1/media/*)
    @mcp.tool()
    async def list_media_models() -> dict[str, Any]:
        """List logical models exposed by local-router via mypai-gateway (GET /v1/media/models).

        Example: {}
        """
        return await gw.list_media_models()

    @mcp.tool()
    async def transcribe_audio(
        audio_path: str,
        language: str | None = None,
        model: str = DEFAULT_LOCAL_STT_MODEL,
        prompt: str | None = None,
    ) -> dict[str, Any]:
        """Transcribe a local audio file via mypai-gateway (/v1/media/stt, default model: `stt`).

        Example: {"audio_path": "/tmp/voice.ogg", "language": "de"}
        """
        return await gw.transcribe_audio(
            audio_path=audio_path,
            language=language,
            model=model,
            prompt=prompt,
        )

    @mcp.tool()
    async def speak_text(
        text: str,
        voice: str = DEFAULT_TTS_VOICE,
        model: str = DEFAULT_LOCAL_TTS_MODEL,
        response_format: AudioFormat = "wav",
        speed: Annotated[
            float,
            Field(ge=0.25, le=4.0, description="Playback speed multiplier (0.25 to 4.0)."),
        ] = 1.0,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        """Synthesize text to an audio file via mypai-gateway (/v1/media/tts, default model: `tts`).

        Example: {"text": "Build complete.", "voice": "af_heart", "response_format": "wav"}
        """
        return await gw.speak_text(
            text=text,
            voice=voice,
            model=model,
            response_format=response_format,
            speed=speed,
            output_path=output_path,
        )

    @mcp.tool()
    async def embed_text(
        texts: list[str] | str,
        model: str = DEFAULT_LOCAL_EMBED_MODEL,
        query_prefix: bool = False,
    ) -> dict[str, Any]:
        """Generate dense vector embeddings via mypai-gateway (/v1/media/embedding).

        Example: {"texts": ["Find recent meeting notes"], "query_prefix": true}
        """
        return await gw.embed_text(texts=texts, model=model, query_prefix=query_prefix)

    @mcp.tool()
    async def generate_image(
        prompt: str,
        model: str = DEFAULT_LOCAL_IMAGE_MODEL,
        size: Annotated[
            str,
            Field(
                pattern=r"^\d{2,4}x\d{2,4}$",
                description="Image dimensions in WxH format (e.g. '1024x1024').",
            ),
        ] = "1024x1024",
        n: Annotated[
            int,
            Field(ge=1, le=4, description="Number of images to generate (1 to 4)."),
        ] = 1,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        """Generate image(s) via mypai-gateway (/v1/media/image, default model: `image`).

        Example: {"prompt": "Minimalist isometric server rack diagram", "size": "1024x1024", "n": 1}
        """
        return await gw.generate_image(
            prompt=prompt,
            model=model,
            size=size,
            n=n,
            output_path=output_path,
        )

    @mcp.tool()
    async def extract_document(
        document_path: str,
        content_format: DocumentContentFormat = "markdown",
        ocr: bool = False,
        force_ocr: bool = False,
        ocr_language: str | None = None,
        pdf_page_limit: Annotated[
            int | None,
            Field(ge=1, description="Optional maximum number of PDF pages to extract (>= 1)."),
        ] = None,
        max_chars: Annotated[
            int,
            Field(
                ge=1,
                le=1_000_000,
                description="Maximum inline characters before spilling to output_path.",
            ),
        ] = DEFAULT_DOCUMENT_MAX_CHARS,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        """Extract text, tables, and metadata from PDF/Office/HTML/scanned docs via Gateway (/v1/media/extract-document).

        Example: {"document_path": "/home/user/device/inbox/invoice.pdf", "ocr": false}
        """
        return await gw.extract_document(
            document_path=document_path,
            content_format=content_format,
            ocr=ocr,
            force_ocr=force_ocr,
            ocr_language=ocr_language,
            pdf_page_limit=pdf_page_limit,
            max_chars=max_chars,
            output_path=output_path,
        )

    # Desktop Audio, MPRIS+ & Bauchbinde Banner (3 — via Gateway -> host mypai-desktop-bridge)
    @mcp.tool()
    async def desktop_play_sound(
        sound: str | None = None,
        file_path: str | None = None,
        volume: Annotated[
            float | None,
            Field(ge=0.0, le=2.0, description="Optional playback volume multiplier (0.0 to 2.0)."),
        ] = None,
    ) -> dict[str, Any]:
        """Play an allowlisted desktop notification sound or validated audio file via host desktop-bridge.

        Example: {"sound": "complete", "volume": 0.8}
        """
        return await gw.desktop_play_sound(sound=sound, file_path=file_path, volume=volume)

    @mcp.tool()
    async def desktop_mpris(
        action: MprisAction,
        player: str | None = None,
    ) -> dict[str, Any]:
        """Control host MPRIS+ media players (play_pause|play|pause|next|previous|status|rescan|players|select_player|launch_default).

        Example: {"action": "players"}
        """
        return await gw.desktop_mpris(action=action, player=player)

    @mcp.tool()
    async def desktop_banner(
        text: str,
        title: str = "",
        level: BannerLevel = "info",
        duration_ms: Annotated[
            int,
            Field(
                ge=1000,
                le=60000,
                description="Display duration in milliseconds (1000 to 60000).",
            ),
        ] = 4500,
        source: str = "mcp",
    ) -> dict[str, Any]:
        """Show a smooth click-through Bauchbinde lower-third banner overlay via GNOME mypai@mypai.

        Example: {"text": "Headache logged to body.jsonl", "title": "BioFeedback", "level": "success", "duration_ms": 4500}
        """
        return await gw.desktop_banner(
            text=text,
            title=title,
            level=level,
            duration_ms=duration_ms,
            source=source,
        )

    # Privileged Ephemeral Execution (1 — via Gateway POST /v1/privileged/run)
    @mcp.tool()
    async def privileged_run(
        profile: PrivilegedProfile,
        args: list[str] | None = None,
        reason: str | None = None,
        mode: Literal["async", "wait"] = "async",
        source: str | None = None,
        timeout_seconds: Annotated[
            int,
            Field(ge=5, le=600, description="Execution timeout in seconds (5 to 600)."),
        ] = 120,
    ) -> dict[str, Any]:
        """Request a Principal-approved privileged ephemeral run for a pre-declared profile (`git-push`, `gh-pr-merge`, `web-task`).

        Always triggers host preflight, TOCTOU digest binding, and HIGH-RISK Principal approval.
        Example: {"profile": "git-push", "args": ["origin", "main"], "reason": "Push verified release branch"}
        """
        return await gw.privileged_run(
            profile=profile,
            args=args,
            reason=reason,
            mode=mode,
            source=source,
            timeout_seconds=timeout_seconds,
        )

    # Admin Host Ops (2 — strictly admin token, Gateway derives role from token)
    @mcp.tool()
    async def gateway_system_upgrade(
        target: SystemUpgradeTarget = "mypai",
        source: str | None = None,
    ) -> dict[str, Any]:
        """Request a host sandbox-ctl manifest upgrade via mypai-gateway (POST /v1/system/upgrade, admin token + HIGH-RISK approval).

        Example: {"target": "mypai"}
        """
        return await gw.system_upgrade(target=target, source=source)

    @mcp.tool()
    async def gateway_system_restart(
        target: SystemRestartTarget,
        source: str | None = None,
    ) -> dict[str, Any]:
        """Request a host systemd unit restart via mypai-gateway (POST /v1/system/restart, admin token + HIGH-RISK approval).

        Example: {"target": "mypai-gateway.service"}
        """
        return await gw.system_restart(target=target, source=source)

    # Gateway Sole PIM Vault (11 — strictly local roles; cloud & ephemeral tokens never see or invoke)
    @mcp.tool()
    async def pim_summary() -> dict[str, Any]:
        """Return strictly non-PII PIM counts and status from Gateway (GET /v1/pim/summary).

        Example: {}
        """
        return await gw.pim_summary()

    @mcp.tool()
    async def pim_sync(
        days: Annotated[
            int | None,
            Field(ge=1, le=90, description="Optional upcoming calendar days to sync (1 to 90)."),
        ] = None,
        mail_limit: Annotated[
            int | None,
            Field(ge=1, le=200, description="Optional recent mail envelope limit (1 to 200)."),
        ] = None,
    ) -> dict[str, Any]:
        """Trigger Gateway pure-Python IMAP/CalDAV/CardDAV sync and snapshot refresh (POST /v1/pim/sync).

        Example: {"days": 7, "mail_limit": 20}
        """
        return await gw.pim_sync(days=days, mail_limit=mail_limit)

    @mcp.tool()
    async def pim_mail_list(
        folder: str | None = None,
        limit: Annotated[
            int,
            Field(ge=1, le=200, description="Maximum mail envelopes to return (1 to 200)."),
        ] = 20,
        query: str | None = None,
        unread_only: bool = False,
    ) -> dict[str, Any]:
        """List or search IMAP mail envelopes via Gateway's sole PIM vault (GET /v1/pim/mail).

        Example: {"folder": "INBOX", "limit": 20, "unread_only": true}
        """
        return await gw.pim_mail_list(
            folder=folder,
            limit=limit,
            query=query,
            unread_only=unread_only,
        )

    @mcp.tool()
    async def pim_mail_read(
        message_id: str,
        folder: str | None = None,
    ) -> dict[str, Any]:
        """Read full IMAP message detail without mutating unread \\Seen flags (GET /v1/pim/mail/{id}).

        Example: {"message_id": "101", "folder": "INBOX"}
        """
        return await gw.pim_mail_read(message_id=message_id, folder=folder)

    @mcp.tool()
    async def pim_mail_draft(
        to: str,
        subject: str,
        body: str,
        cc: str | None = None,
        reply_to_message_id: str | None = None,
        folder: str | None = None,
    ) -> dict[str, Any]:
        """Create a strictly reversible IMAP draft in Drafts via Gateway (POST /v1/pim/mail/drafts; never sends).

        Example: {"to": "alice@example.org", "subject": "Follow-up", "body": "Draft notes."}
        """
        return await gw.pim_mail_draft(
            to=to,
            subject=subject,
            body=body,
            cc=cc,
            reply_to_message_id=reply_to_message_id,
            folder=folder,
        )

    @mcp.tool()
    async def pim_mail_move(
        message_id: str,
        dest_folder: str,
        folder: str | None = None,
    ) -> dict[str, Any]:
        """Move an IMAP message between folders reversibly (POST /v1/pim/mail/{id}/move; zero expunge).

        Example: {"message_id": "101", "dest_folder": "Archive", "folder": "INBOX"}
        """
        return await gw.pim_mail_move(
            message_id=message_id,
            dest_folder=dest_folder,
            folder=folder,
        )

    @mcp.tool()
    async def pim_mail_flag(
        message_id: str,
        add_flags: list[str] | None = None,
        remove_flags: list[str] | None = None,
        folder: str | None = None,
    ) -> dict[str, Any]:
        """Add or remove reversible IMAP flags (`Seen`, `Flagged`, `Answered`, `Draft`; rejects `Deleted`).

        Example: {"message_id": "101", "add_flags": ["Flagged"], "folder": "INBOX"}
        """
        return await gw.pim_mail_flag(
            message_id=message_id,
            add_flags=add_flags,
            remove_flags=remove_flags,
            folder=folder,
        )

    @mcp.tool()
    async def pim_cal_list(
        days: Annotated[
            int,
            Field(ge=1, le=365, description="Upcoming days window when end is omitted (1 to 365)."),
        ] = 7,
        start: str | None = None,
        end: str | None = None,
        query: str | None = None,
    ) -> dict[str, Any]:
        """List or search CalDAV calendar events via Gateway (GET /v1/pim/calendar).

        Example: {"days": 7, "query": "Dentist"}
        """
        return await gw.pim_cal_list(days=days, start=start, end=end, query=query)

    @mcp.tool()
    async def pim_cal_upsert(
        title: str,
        start: str,
        end: str | None = None,
        uid: str | None = None,
        all_day: bool = False,
        location: str = "",
        description: str = "",
        calendar: str | None = None,
        etag: str | None = None,
    ) -> dict[str, Any]:
        """Create or update a CalDAV calendar event via Gateway (POST /v1/pim/calendar/events; zero DELETE).

        Example: {"title": "Architecture Sync", "start": "2027-01-05T10:00:00Z", "end": "2027-01-05T11:00:00Z"}
        """
        return await gw.pim_cal_upsert(
            title=title,
            start=start,
            end=end,
            uid=uid,
            all_day=all_day,
            location=location,
            description=description,
            calendar=calendar,
            etag=etag,
        )

    @mcp.tool()
    async def pim_contacts_list(
        query: str | None = None,
        limit: Annotated[
            int,
            Field(ge=1, le=1000, description="Maximum contacts to return (1 to 1000)."),
        ] = 200,
    ) -> dict[str, Any]:
        """List or search CardDAV contacts via Gateway (GET /v1/pim/contacts).

        Example: {"query": "Alice", "limit": 50}
        """
        return await gw.pim_contacts_list(query=query, limit=limit)

    @mcp.tool()
    async def pim_contacts_upsert(
        name: str,
        emails: list[str] | None = None,
        phone_numbers: list[str] | None = None,
        org: str = "",
        note: str = "",
        uid: str | None = None,
        etag: str | None = None,
    ) -> dict[str, Any]:
        """Create or update a CardDAV contact via Gateway (POST /v1/pim/contacts; zero DELETE).

        Example: {"name": "Alice Example", "emails": ["alice@example.org"], "org": "Acme"}
        """
        return await gw.pim_contacts_upsert(
            name=name,
            emails=emails,
            phone_numbers=phone_numbers,
            org=org,
            note=note,
            uid=uid,
            etag=etag,
        )

    return mcp


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Unified role-gated mypai MCP stdio server (backed by mypai-gateway)."
    )
    parser.add_argument(
        "--gateway-url",
        default=None,
        help="mypai-gateway base URL (default: $MYPAI_GATEWAY_URL, $PRINCIPAL_GATEWAY_URL, or loopback default).",
    )
    parser.add_argument(
        "--ephemeral",
        action="store_true",
        default=None,
        help="Force ephemeral minimal tool surface (also enabled automatically when AGY_EPHEMERAL=1).",
    )
    parser.add_argument(
        "--caller-id",
        default=None,
        help="Optional per-caller inbox discriminator (default: $MYPAI_CALLER_ID or $MYPAI_SESSION_NAME).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    client = UnifiedGatewayClient(
        base_url=args.gateway_url,
        ephemeral=True if args.ephemeral else None,
        caller_id=args.caller_id,
    )
    server = build_server(client)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()


__all__ = [
    "DaguReadTarget",
    "PrivilegedProfile",
    "UnifiedGatewayClient",
    "UnifiedMcpServer",
    "build_server",
    "is_ephemeral_mode",
    "main",
    "parse_args",
    "resolve_unified_gateway_token",
    "resolve_unified_gateway_url",
]
