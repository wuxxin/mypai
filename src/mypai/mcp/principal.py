"""principal-mcp: stdio MCP server for mypai-principal-gateway (:22085) I/O.

Routes informs, approvals, questions, and reactions through mypai-principal-gateway
(which dispatches to GNOME Desktop, Signal, or both based on principal presence,
DND state, sticky channel, and risk).
"""

from __future__ import annotations

import argparse
import json
import os
from typing import Any, Literal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from mypai.defaults import (
    DEFAULT_APPROVAL_TTL_SECONDS,
    DEFAULT_GATEWAY_URL,
    DEFAULT_HTTP_TIMEOUT_SECONDS,
)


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


def _ascii_header_value(value: str) -> str:
    return (
        value.replace("\r", " ")
        .replace("\n", " ")
        .encode("ascii", "ignore")
        .decode("ascii")
        .strip()
    )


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
            raise ValueError("Each fields entry must be a [key, value] pair")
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


class PrincipalGatewayClient:
    """Thin async HTTP client for mypai-principal-gateway (:22085)."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        bearer_token: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = (
            base_url or os.environ.get("PRINCIPAL_GATEWAY_URL") or DEFAULT_GATEWAY_URL
        ).rstrip("/")
        self.bearer_token = (
            bearer_token
            if bearer_token is not None
            else os.environ.get("PRINCIPAL_GATEWAY_TOKEN", "")
        )
        self._transport = transport

    def _headers(
        self,
        idempotency_key: str | None = None,
        *,
        session_id: str | None = None,
        session_title: str | None = None,
        session_name: str | None = None,
    ) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if session_id:
            ascii_sid = _ascii_header_value(session_id)
            if ascii_sid:
                headers["X-MyPAI-Session-Id"] = ascii_sid
        if session_title:
            ascii_title = _ascii_header_value(session_title)
            if ascii_title:
                headers["X-MyPAI-Session-Title"] = ascii_title
        if session_name:
            ascii_name = _ascii_header_value(session_name)
            if ascii_name:
                headers["X-MyPAI-Session-Name"] = ascii_name
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        idempotency_key: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
        session_name: str | None = None,
        timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        async with httpx.AsyncClient(transport=self._transport, timeout=timeout) as client:
            try:
                resp = await client.request(
                    method,
                    url,
                    json=json_body,
                    params=params,
                    headers=self._headers(
                        idempotency_key,
                        session_id=session_id,
                        session_title=session_title,
                        session_name=session_name,
                    ),
                )
            except httpx.HTTPError as exc:
                raise ToolError(f"Principal gateway unreachable at {url}: {exc}") from exc

        if resp.status_code >= 400:
            detail = resp.text[:400]
            raise ToolError(f"Principal gateway HTTP {resp.status_code}: {detail}")
        return resp.json() if resp.content else {"ok": True}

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


def build_server(client: PrincipalGatewayClient | None = None) -> MCPServer:
    """Create the principal-mcp MCPServer instance."""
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
        """Send a unified principal inform via mypai-principal-gateway (:22085/v1/informs).

        Supports plain/Markdown `body`, optional `title` and `fields` (`[["Key", "Value"], ...]`
        or flat `{"Key": "Value"}`), `tier` (`work_complete`, `alert`, `info`), `urgency`
        (`low`, `normal`, `urgent`), interactive actions (`interaction_mode`, `reaction_actions`,
        `follow_up`), passive reply context (`conversation_seed`), `attachments`, `ui_surface`,
        `link_preview`, `voice_text`/`voice` TTS synthesis, `target_channel` (`auto`, `messenger`,
        `desktop`), and unread timeouts.
        Leave `source` unset to inherit `$MYPAI_CALLER_SOURCE` cleanly.
        Example: {"title": "Nightly Backup", "body": "Snapshot completed.", "fields": [["Status", "OK"]], "tier": "info", "urgency": "low"}
        """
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
        idempotency_key: str | None = None,
        source: str | None = None,
        ui_surface: dict[str, Any] | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
        session_name: str | None = None,
    ) -> dict[str, Any]:
        """Ask the principal a structured or free-text question via mypai-principal-gateway (:22085).

        The gateway routes to GNOME Desktop, Signal, or Attention Queue based on `urgency`,
        `target_channel`, and principal presence. Pass `options` as 2+ strings for multiple-choice,
        or omit `options` for free-text. Prefer `mode='async'` from `principal-chat` so the answer
        arrives as the next turn.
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
            idempotency_key=idempotency_key,
            source=source,
            ui_surface=ui_surface,
            session_id=session_id,
            session_title=session_title,
            session_name=session_name,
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
        idempotency_key: str | None = None,
        tool_call_id: str | None = None,
        parent_tool_call_id: str | None = None,
        plan_file_path: str | None = None,
        source: str | None = None,
        ui_surface: dict[str, Any] | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
        session_name: str | None = None,
    ) -> dict[str, Any]:
        """Request explicit principal approval via gateway; supports blocking wait or async webhook.

        Example: {"title": "Push branch", "summary": "git push origin feature/m1", "risk": "normal", "urgency": "normal", "mode": "wait", "ttl_seconds": 300}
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
            idempotency_key=idempotency_key,
            tool_call_id=tool_call_id,
            parent_tool_call_id=parent_tool_call_id,
            plan_file_path=plan_file_path,
            source=source,
            ui_surface=ui_surface,
            session_id=session_id,
            session_title=session_title,
            session_name=session_name,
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
        message on Signal Mobile. Pass `remove=True` to silently remove a previously sent reaction
        (e.g. removing `👀` or `⏳` once analysis finishes).
        Example: {"emoji": "👀", "remove": true}
        """
        return await gw.react(emoji, target_ts=target_ts, remove=remove)

    @mcp.tool()
    async def principal_gateway_health() -> dict[str, Any]:
        """Check health of mypai-principal-gateway (:22085), Postgres, and Signal SSE connection.

        Example: {}
        """
        return await gw.health()

    return mcp


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="principal-mcp stdio MCP server")
    parser.add_argument("--gateway-url", default=None)
    args = parser.parse_args(argv)
    client = PrincipalGatewayClient(base_url=args.gateway_url)
    server = build_server(client)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
