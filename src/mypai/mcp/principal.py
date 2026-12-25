"""principal-mcp: stdio MCP server for mypai-gateway (Human I/O, Work Board, admin Host Ops).

Exposes 15 gateway-backed tools across three strictly scoped planes:
- Human I/O (6): principal_inform, principal_ask_question, principal_request_approval,
  principal_list_approvals, principal_react, principal_gateway_health
- Work Board (7): board_list, board_get, board_create, board_update, board_action,
  board_merge, board_plan
- Host Ops (2, admin-only): gateway_system_upgrade, gateway_system_restart
"""

from __future__ import annotations

import argparse
import json
import os
import re
import urllib.parse
from typing import Any, Literal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from mypai.defaults import (
    DEFAULT_APPROVAL_TTL_SECONDS,
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    resolve_gateway_token,
    resolve_gateway_url,
)
from mypai.gateway.board_schemas import BoardStatus
from mypai.http_clients import GatewayClient
from mypai.mcp.peers.policy import VALID_ROLES, Role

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


def _validate_path_segment(value: str, label: str) -> str:
    cleaned = value.strip()
    if not cleaned or not _SAFE_SEGMENT_RE.match(cleaned) or cleaned in (".", ".."):
        raise ToolError(f"Invalid {label}: {value!r}")
    return urllib.parse.quote(cleaned, safe="")


def _default_principal_source() -> str:
    return os.environ.get("MYPAI_CALLER_SOURCE", "").strip() or "principal-mcp"


def _caller_meta_fields() -> dict[str, str]:
    out: dict[str, str] = {}
    caller_type = os.environ.get("MYPAI_CALLER_TYPE", "").strip()
    if caller_type in ("workflow", "interactive-terminal", "headless-harness", "interactive-gui"):
        out["caller_type"] = caller_type
    llm = os.environ.get("MYPAI_CALLER_LLM", "").strip()
    if llm in ("cloud", "local"):
        out["llm"] = llm
    return out


def _resolve_session_fields(
    session_id: str | None = None,
    session_title: str | None = None,
    session_name: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    raw_sid = session_id if session_id is not None else os.environ.get("MYPAI_SESSION_ID")
    eff_sid = raw_sid.strip()[:128] if isinstance(raw_sid, str) and raw_sid.strip() else None
    raw_title = (
        session_title if session_title is not None else os.environ.get("MYPAI_SESSION_TITLE")
    )
    eff_title = (
        " ".join(raw_title.split())[:200]
        if isinstance(raw_title, str) and raw_title.strip()
        else None
    )
    raw_name = session_name if session_name is not None else os.environ.get("MYPAI_SESSION_NAME")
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


def _resolve_role(explicit: str | None = None) -> Role:
    raw = (explicit if explicit is not None else os.environ.get("PEERS_ROLE", "")).strip().lower()
    if raw in VALID_ROLES:
        return raw  # type: ignore[return-value]
    return "limited"


class PrincipalGatewayClient:
    """Async MCP client facade over shared ``mypai.http_clients.GatewayClient``."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        bearer_token: str | None = None,
        peers_role: Role | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = resolve_gateway_url(base_url)
        self.bearer_token = bearer_token if bearer_token is not None else resolve_gateway_token()
        self.peers_role = peers_role
        self._transport = transport

    def effective_role(self) -> Role:
        return _resolve_role(self.peers_role)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        peers_role: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
        session_name: str | None = None,
        timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        try:
            async with GatewayClient(
                base_url=self.base_url,
                bearer_token=self.bearer_token,
                peers_role=peers_role,
                timeout=timeout,
                transport=self._transport,
            ) as client:
                return await client.request(
                    method,
                    path,
                    json_body=json_body,
                    params=params,
                    idempotency_key=idempotency_key,
                    peers_role=peers_role,
                    session_id=session_id,
                    session_title=session_title,
                    session_name=session_name,
                    timeout=timeout,
                )
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text[:400]
            raise ToolError(f"mypai-gateway HTTP {exc.response.status_code}: {detail}") from exc
        except httpx.HTTPError as exc:
            url = f"{self.base_url}/{path.lstrip('/')}"
            raise ToolError(f"mypai-gateway unreachable at {url}: {exc}") from exc

    async def health(self) -> dict[str, Any]:
        return await self._request("GET", "/health", timeout=5.0)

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
        return await self._request("POST", "/v1/reactions", json_body=payload, timeout=10.0)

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
            session_id, session_title, session_name
        )
        payload: dict[str, Any] = {
            "body": body,
            "tier": tier,
            "interaction_mode": interaction_mode,
            "target_channel": target_channel,
            "on_unread_timeout": on_unread_timeout,
            "attachments": list(attachments or []),
            "source": source or _default_principal_source(),
            **_caller_meta_fields(),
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
        return await self._request(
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
            session_id, session_title, session_name
        )
        opts = list(options or [])
        timeout = float(ttl_seconds) + 15.0 if mode == "wait" else DEFAULT_HTTP_TIMEOUT_SECONDS
        payload: dict[str, Any] = {
            "source": source or _default_principal_source(),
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
            **_caller_meta_fields(),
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
        return await self._request(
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
            session_id, session_title, session_name
        )
        timeout = float(ttl_seconds) + 15.0 if mode == "wait" else DEFAULT_HTTP_TIMEOUT_SECONDS
        payload: dict[str, Any] = {
            "source": source or _default_principal_source(),
            "title": title,
            "summary": summary,
            "risk": risk,
            "mode": mode,
            "ttl_seconds": ttl_seconds,
            "target_channel": target_channel,
            "callback_url": callback_url,
            "idempotency_key": idempotency_key,
            **_caller_meta_fields(),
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
        return await self._request(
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
        return await self._request("GET", "/v1/approvals", params=params, timeout=10.0)

    # Work Board operations (/v1/board/*)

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
        return await self._request("GET", "/v1/board/cards", params=params, timeout=15.0)

    async def board_get(self, card_id: str) -> dict[str, Any]:
        encoded = _validate_path_segment(card_id, "card_id")
        return await self._request("GET", f"/v1/board/cards/{encoded}", timeout=15.0)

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
        return await self._request(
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
        return await self._request(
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
            return await self._request(
                "POST", f"/v1/board/cards/{encoded}/promote", json_body=body, timeout=15.0
            )
        if action == "approve_plan":
            return await self._request(
                "POST", f"/v1/board/cards/{encoded}/approve-plan", timeout=15.0
            )
        if action == "request_changes":
            cleaned_fb = (feedback or "").strip()
            if not cleaned_fb:
                raise ToolError(
                    "board_action(action='request_changes') requires non-empty feedback"
                )
            return await self._request(
                "POST",
                f"/v1/board/cards/{encoded}/request-changes",
                json_body={"kind": kind, "feedback": cleaned_fb, "skip_replan": skip_replan},
                timeout=15.0,
            )
        if action == "replan":
            return await self._request("POST", f"/v1/board/cards/{encoded}/replan", timeout=15.0)
        if action == "ship":
            return await self._request("POST", f"/v1/board/cards/{encoded}/ship", timeout=15.0)
        if action == "park":
            body = {"reason": reason}
            if note is not None:
                body["note"] = note
            return await self._request(
                "POST", f"/v1/board/cards/{encoded}/park", json_body=body, timeout=15.0
            )
        if action == "resume":
            return await self._request("POST", f"/v1/board/cards/{encoded}/resume", timeout=15.0)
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
            return await self._request(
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
        return await self._request(
            "POST",
            f"/v1/board/cards/{encoded_target}/merge",
            json_body={"source_id": clean_src},
            timeout=15.0,
        )

    async def board_plan(self, card_id: str) -> dict[str, Any]:
        encoded = _validate_path_segment(card_id, "card_id")
        return await self._request("GET", f"/v1/board/cards/{encoded}/plan", timeout=15.0)

    # Admin Host Ops (/v1/system/*)

    def _require_admin_role(self, op_name: str) -> Role:
        role = self.effective_role()
        if role != "admin":
            raise ToolError(
                f"{op_name} requires PEERS_ROLE=admin (active role: '{role}'). "
                "Host system operations are restricted to admin callers."
            )
        return role

    async def system_upgrade(
        self,
        *,
        target: SystemUpgradeTarget = "mypai",
        source: str | None = None,
    ) -> dict[str, Any]:
        role = self._require_admin_role("gateway_system_upgrade")
        clean_target = target.strip()
        if not clean_target:
            raise ToolError("gateway_system_upgrade requires non-empty target")
        eff_sid, eff_title, eff_name = _resolve_session_fields()
        payload: dict[str, Any] = {
            "target": clean_target,
            "source": source or _default_principal_source(),
            **_caller_meta_fields(),
        }
        _attach_session_payload(
            payload,
            session_id=eff_sid,
            session_title=eff_title,
            session_name=eff_name,
        )
        return await self._request(
            "POST",
            "/v1/system/upgrade",
            json_body=payload,
            peers_role=role,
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
        role = self._require_admin_role("gateway_system_restart")
        clean_target = target.strip()
        if not clean_target:
            raise ToolError("gateway_system_restart requires non-empty target")
        eff_sid, eff_title, eff_name = _resolve_session_fields()
        payload: dict[str, Any] = {
            "unit": clean_target,
            "source": source or _default_principal_source(),
            **_caller_meta_fields(),
        }
        _attach_session_payload(
            payload,
            session_id=eff_sid,
            session_title=eff_title,
            session_name=eff_name,
        )
        return await self._request(
            "POST",
            "/v1/system/restart",
            json_body=payload,
            peers_role=role,
            session_id=eff_sid,
            session_title=eff_title,
            session_name=eff_name,
            timeout=30.0,
        )


def build_server(client: PrincipalGatewayClient | None = None) -> MCPServer:
    """Create the principal-mcp MCPServer instance exposing exact 15 gateway tools."""
    gw = client or PrincipalGatewayClient()
    mcp = MCPServer("principal-mcp")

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

        Supports plain/Markdown `body`, optional `title` and `fields` (`[["Key", "Value"], ...]`
        or flat `{"Key": "Value"}`), `tier` (`work_complete`, `alert`, `info`), `urgency`
        (`low`, `normal`, `urgent`), interactive actions (`interaction_mode`, `reaction_actions`,
        `follow_up`), passive reply context (`conversation_seed`), `attachments`, `ui_surface`,
        `link_preview`, `voice_text`/`voice` TTS synthesis, `target_channel` (`auto`, `messenger`,
        `desktop`), and unread timeouts.
        Leave `source` unset to inherit `$MYPAI_CALLER_SOURCE` cleanly.
        Examples:
        - Basic: {"title": "Nightly Backup", "body": "Snapshot completed.", "fields": [["Status", "OK"]], "tier": "info", "urgency": "low"}
        - Interactive reactions + voice: {"title": "Build Ready", "body": "Commit abc123 passed tests.", "tier": "work_complete", "interaction_mode": "reactions", "reaction_actions": {"🚀": {"type": "workflow", "workflow": "deploy", "params": {}}}, "voice_text": "Build is green.", "voice": "af_heart", "target_channel": "auto"}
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

        Routes to GNOME Desktop, Signal, or Attention Queue based on `urgency`, `target_channel`,
        and principal presence. Pass `options` as 2+ strings for multiple-choice, or omit `options`
        for free-text. Prefer `mode='async'` from `principal-chat` so the answer arrives as the next turn.
        Optional `metadata` and `action_hash` attach structured correlation context.
        Example: {"question": "Deploy now?", "options": ["Deploy", "Wait"], "urgency": "normal", "mode": "async", "ttl_seconds": 300, "metadata": {"card_id": "WK-1"}}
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

        Supports blocking wait or async webhook delivery, plus optional `action_hash` for
        tamper-evident action binding and `metadata` for structured correlation context.
        Example: {"title": "Push branch", "summary": "git push origin feature/m1", "risk": "normal", "urgency": "normal", "mode": "wait", "ttl_seconds": 300, "action_hash": "sha256:...", "metadata": {"repo": "mypai"}}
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
        """List principal approval requests (optionally filtered by status: pending|approved|denied|expired|cancelled).

        Example: {"status": "pending"}
        """
        return await gw.list_approvals(status=status)

    @mcp.tool()
    async def principal_react(
        emoji: str,
        target_ts: int | None = None,
        remove: bool = False,
    ) -> dict[str, Any]:
        """Add or silently remove an emoji reaction on a principal Signal message (defaults to latest inbound message).

        Use sparsely when adding: adding a reaction triggers the same notification sound as a new
        message on Signal Mobile. Pass `remove=True` to silently remove a previously sent reaction.
        Example: {"emoji": "👀", "remove": true}
        """
        return await gw.react(emoji, target_ts=target_ts, remove=remove)

    @mcp.tool()
    async def principal_gateway_health() -> dict[str, Any]:
        """Check health of mypai-gateway, Postgres, and Signal SSE connection.

        Example: {}
        """
        return await gw.health()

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

        Example: {"title": "Add health badge", "description": "Show runner probe state on overview", "privacy_scope": "non_private", "status": "ideas"}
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

        Example: {"card_id": "WK-0196...", "priority": 200, "risk_level": "low"}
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

        Supported actions and required/optional fields:
        - `promote`: optional `priority`, `privacy_scope`, `stage_routes`, `confirm_downgrade`
        - `approve_plan` / `replan` / `ship` / `resume`: `card_id` + `action`
        - `request_changes`: requires non-empty `feedback`; optional `kind` (`adjust`|`extend`|`replan`), `skip_replan`
        - `park`: optional `reason` (`someday`|`blocked`|`paused-in-review`), `note`
        - `privacy_scope`: requires `privacy_scope` (`private_required`|`non_private`), optional `confirm_downgrade`, `stage_routes`
        Examples:
        - Promote: {"card_id": "WK-0196...", "action": "promote", "priority": 150}
        - Request changes: {"card_id": "WK-0196...", "action": "request_changes", "kind": "adjust", "feedback": "Add unit test for empty input"}
        - Park: {"card_id": "WK-0196...", "action": "park", "reason": "blocked", "note": "Waiting on upstream release"}
        - Privacy scope: {"card_id": "WK-0196...", "action": "privacy_scope", "privacy_scope": "non_private", "confirm_downgrade": true}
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
        """Atomically merge source_id into target_id in the same non-active lane (POST /v1/board/cards/{target_id}/merge).

        Example: {"source_id": "WK-source", "target_id": "WK-target"}
        """
        return await gw.board_merge(source_id=source_id, target_id=target_id)

    @mcp.tool()
    async def board_plan(card_id: str) -> dict[str, Any]:
        """Fetch read-only structured plan artifact content for a Work Board card (GET /v1/board/cards/{card_id}/plan).

        Example: {"card_id": "WK-0196..."}
        """
        return await gw.board_plan(card_id)

    @mcp.tool()
    async def gateway_system_upgrade(
        target: SystemUpgradeTarget = "mypai",
        source: str | None = None,
    ) -> dict[str, Any]:
        """Request a host sandbox-ctl manifest upgrade via mypai-gateway (POST /v1/system/upgrade).

        Requires PEERS_ROLE=admin and triggers host preflight + HIGH-RISK Principal approval.
        Example: {"target": "mypai"}
        """
        return await gw.system_upgrade(target=target, source=source)

    @mcp.tool()
    async def gateway_system_restart(
        target: SystemRestartTarget,
        source: str | None = None,
    ) -> dict[str, Any]:
        """Request a host systemd unit restart via mypai-gateway (POST /v1/system/restart).

        Requires PEERS_ROLE=admin and triggers host preflight + HIGH-RISK Principal approval.
        Example: {"target": "mypai-gateway.service"}
        """
        return await gw.system_restart(target=target, source=source)

    return mcp


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="principal-mcp stdio MCP server")
    parser.add_argument("--gateway-url", default=None)
    parser.add_argument(
        "--role",
        choices=VALID_ROLES,
        default=None,
        help="Monotonic PEERS_ROLE tier (default: PEERS_ROLE env, else limited).",
    )
    args = parser.parse_args(argv)
    client = PrincipalGatewayClient(base_url=args.gateway_url, peers_role=args.role)
    server = build_server(client)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
