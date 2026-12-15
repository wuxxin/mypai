"""principal-mcp: stdio MCP server for mypai-principal-gateway (:22085) I/O.

Routes notifications, approvals, questions, reactions, and proactive conversations
through mypai-principal-gateway (which dispatches to GNOME Desktop, Signal, or both
based on principal presence, DND state, and risk).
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
    return (
        os.environ.get("MYPAI_PRINCIPAL_SOURCE", "").strip()
        or os.environ.get("MYPAI_CALLER_SOURCE", "").strip()
        or "principal-mcp"
    )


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
) -> tuple[str | None, str | None]:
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
    return eff_sid, eff_title


def _ascii_header_value(value: str) -> str:
    return (
        value.replace("\r", " ")
        .replace("\n", " ")
        .encode("ascii", "ignore")
        .decode("ascii")
        .strip()
    )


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

    async def notify(
        self,
        text: str = "",
        *,
        mode: Literal["text", "markdown", "structured"] = "text",
        title: str | None = None,
        description: str = "",
        icon: str = "",
        fields: dict[str, str] | None = None,
        footer: str = "",
        spoiler: str = "",
        markdown: bool = False,
        attachments: list[str] | None = None,
        voice_text: str = "",
        voice: str | None = None,
        voice_model: str | None = None,
        idempotency_key: str | None = None,
        source: str | None = None,
        ui_surface: dict[str, Any] | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
    ) -> dict[str, Any]:
        eff_sid, eff_title = _resolve_session_fields(session_id, session_title)
        payload: dict[str, Any] = {
            "mode": mode,
            "text": text,
            "spoiler": spoiler,
            "markdown": markdown,
            "attachments": attachments or [],
            "idempotency_key": idempotency_key,
            "source": source or _default_principal_source(),
            **_caller_meta_fields(),
        }
        if eff_sid:
            payload["session_id"] = eff_sid
        if eff_title:
            payload["session_title"] = eff_title
        if voice_text.strip():
            payload["voice_text"] = voice_text.strip()
            if voice:
                payload["voice"] = voice
            if voice_model:
                payload["voice_model"] = voice_model
        if ui_surface is not None:
            payload["ui_surface"] = ui_surface
        if title is not None:
            payload["title"] = title
            payload["description"] = description or text
            payload["icon"] = icon
            payload["fields"] = fields or {}
            payload["footer"] = footer
        return await self._request(
            "POST",
            "/v1/notifications",
            json_body=payload,
            idempotency_key=idempotency_key,
            session_id=eff_sid,
            session_title=eff_title,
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
        mode: Literal["wait", "async"] = "wait",
        ttl_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS,
        idempotency_key: str | None = None,
        source: str | None = None,
        ui_surface: dict[str, Any] | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
    ) -> dict[str, Any]:
        eff_sid, eff_title = _resolve_session_fields(session_id, session_title)
        opts = list(options or [])
        timeout = float(ttl_seconds) + 15.0 if mode == "wait" else DEFAULT_HTTP_TIMEOUT_SECONDS
        payload: dict[str, Any] = {
            "source": source or _default_principal_source(),
            "question": question,
            "options": opts,
            "allow_multiple": allow_multiple,
            "free_text": bool(free_text or not opts),
            "default_option": default_option,
            "mode": mode,
            "ttl_seconds": ttl_seconds,
            "idempotency_key": idempotency_key,
            **_caller_meta_fields(),
        }
        if eff_sid:
            payload["session_id"] = eff_sid
        if eff_title:
            payload["session_title"] = eff_title
        if ui_surface is not None:
            payload["ui_surface"] = ui_surface
        return await self._request(
            "POST",
            "/v1/asks",
            json_body=payload,
            idempotency_key=idempotency_key,
            session_id=eff_sid,
            session_title=eff_title,
            timeout=timeout,
        )

    async def ask_approval(
        self,
        *,
        title: str,
        summary: str,
        risk: Literal["normal", "high"] = "normal",
        mode: Literal["wait", "async"] = "wait",
        ttl_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS,
        callback_url: str | None = None,
        idempotency_key: str | None = None,
        source: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
    ) -> dict[str, Any]:
        eff_sid, eff_title = _resolve_session_fields(session_id, session_title)
        timeout = float(ttl_seconds) + 15.0 if mode == "wait" else DEFAULT_HTTP_TIMEOUT_SECONDS
        payload: dict[str, Any] = {
            "source": source or _default_principal_source(),
            "title": title,
            "summary": summary,
            "risk": risk,
            "mode": mode,
            "ttl_seconds": ttl_seconds,
            "callback_url": callback_url,
            "idempotency_key": idempotency_key,
            **_caller_meta_fields(),
        }
        if eff_sid:
            payload["session_id"] = eff_sid
        if eff_title:
            payload["session_title"] = eff_title
        return await self._request(
            "POST",
            "/v1/approvals",
            json_body=payload,
            idempotency_key=idempotency_key,
            session_id=eff_sid,
            session_title=eff_title,
            timeout=timeout,
        )

    async def list_approvals(self, *, status: str | None = None) -> dict[str, Any]:
        params = {"status": status} if status else None
        return await self._request("GET", "/v1/approvals", params=params, timeout=10.0)

    async def start_conversation(
        self,
        *,
        topic: str,
        message: str,
        context_ref: dict[str, Any] | None = None,
        ttl_seconds: int | None = None,
        idempotency_key: str | None = None,
        source: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
    ) -> dict[str, Any]:
        eff_sid, eff_title = _resolve_session_fields(session_id, session_title)
        payload: dict[str, Any] = {
            "source": source or _default_principal_source(),
            "topic": topic,
            "message": message,
            "context_ref": context_ref or {},
            "idempotency_key": idempotency_key,
            **_caller_meta_fields(),
        }
        if eff_sid:
            payload["session_id"] = eff_sid
        if eff_title:
            payload["session_title"] = eff_title
        if ttl_seconds is not None:
            payload["ttl_seconds"] = ttl_seconds
        return await self._request(
            "POST",
            "/v1/conversations/start",
            json_body=payload,
            idempotency_key=idempotency_key,
            session_id=eff_sid,
            session_title=eff_title,
            timeout=DEFAULT_HTTP_TIMEOUT_SECONDS,
        )


def build_server(client: PrincipalGatewayClient | None = None) -> MCPServer:
    """Create the principal-mcp MCPServer instance."""
    gw = client or PrincipalGatewayClient()
    mcp = MCPServer("principal-mcp")

    @mcp.tool()
    async def principal_notify(
        text: str = "",
        mode: Literal["text", "markdown", "structured"] = "text",
        title: str | None = None,
        description: str = "",
        icon: str = "",
        fields: dict[str, str] | None = None,
        footer: str = "",
        spoiler: str = "",
        markdown: bool = False,
        attachments: list[str] | None = None,
        voice_text: str = "",
        voice: str | None = None,
        voice_model: str | None = None,
        idempotency_key: str | None = None,
        source: str | None = None,
        ui_surface: dict[str, Any] | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
    ) -> dict[str, Any]:
        """Send a principal notification in plain text, Markdown->styled, or structured card mode (optional spoiler / TTS voice note).

        For mode='structured', pass `fields` as a flat string->string object (e.g.
        {"Router": "15 models", "Dagu": "3 DAGs"}), never a list of {name, value} items.
        Pass `voice_text` (alone for audio-only, or alongside `text`/`title` for atomic audio+text)
        to synthesize a gateway-native TTS voice note via `:21080/v1/audio/speech`.
        Leave `source` unset to inherit $MYPAI_PRINCIPAL_SOURCE / $MYPAI_CALLER_SOURCE cleanly.
        Optional `ui_surface` reserves a structured A2UI payload for Phase 7 rich UI rendering.
        Example: {"mode": "structured", "title": "Nightly Backup", "fields": {"Status": "OK", "Size": "1.2 GB"}}
        """
        return await gw.notify(
            text,
            mode=mode,
            title=title,
            description=description,
            icon=icon,
            fields=fields,
            footer=footer,
            spoiler=spoiler,
            markdown=markdown,
            attachments=attachments,
            voice_text=voice_text,
            voice=voice,
            voice_model=voice_model,
            idempotency_key=idempotency_key,
            source=source,
            ui_surface=ui_surface,
            session_id=session_id,
            session_title=session_title,
        )

    @mcp.tool()
    async def principal_ask_question(
        question: str,
        options: list[str] | None = None,
        allow_multiple: bool = False,
        free_text: bool = False,
        default_option: str | None = None,
        mode: Literal["wait", "async"] = "wait",
        ttl_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS,
        idempotency_key: str | None = None,
        source: str | None = None,
        ui_surface: dict[str, Any] | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
    ) -> dict[str, Any]:
        """Ask the principal a structured or free-text question via mypai-principal-gateway (:22085).

        The gateway routes to GNOME Desktop (inline choices or Libadwaita dialog), Signal
        (native poll for 2+ options or text prompt), or a delegated controller based on presence.
        Pass `options` as 2+ strings for multiple-choice, or omit `options` for free-text.
        Prefer `mode='async'` from `principal-chat` so the answer arrives as the next turn.
        Optional `ui_surface` reserves a structured A2UI payload for Phase 7 rich UI rendering.
        Example: {"question": "Deploy now?", "options": ["Deploy", "Wait"], "mode": "async", "ttl_seconds": 300}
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
            mode=mode,
            ttl_seconds=ttl_seconds,
            idempotency_key=idempotency_key,
            source=source,
            ui_surface=ui_surface,
            session_id=session_id,
            session_title=session_title,
        )

    @mcp.tool()
    async def principal_ask_approval(
        title: str,
        summary: str,
        risk: Literal["normal", "high"] = "normal",
        mode: Literal["wait", "async"] = "wait",
        ttl_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS,
        callback_url: str | None = None,
        idempotency_key: str | None = None,
        source: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
    ) -> dict[str, Any]:
        """Request explicit principal approval via gateway; supports blocking wait or async webhook.

        Example: {"title": "Push branch", "summary": "git push origin feature/m1", "risk": "normal", "mode": "wait", "ttl_seconds": 300}
        """
        return await gw.ask_approval(
            title=title,
            summary=summary,
            risk=risk,
            mode=mode,
            ttl_seconds=ttl_seconds,
            callback_url=callback_url,
            idempotency_key=idempotency_key,
            source=source,
            session_id=session_id,
            session_title=session_title,
        )

    @mcp.tool()
    async def principal_list_approvals(status: str | None = None) -> dict[str, Any]:
        """List principal approval requests (optionally filtered by status: pending|parked|approved|denied|expired).

        Example: {"status": "pending"}
        """
        return await gw.list_approvals(status=status)

    @mcp.tool()
    async def principal_start_conversation(
        topic: str,
        message: str,
        context_ref: dict[str, Any] | None = None,
        ttl_seconds: int | None = None,
        idempotency_key: str | None = None,
        source: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
    ) -> dict[str, Any]:
        """Send a proactive opener to the principal and persist its conversation seed (0 omp RAM until reply).

        Example: {"topic": "morning-brief", "message": "3 tasks ready for review. Want details?", "context_ref": {"source": "dagu"}}
        """
        return await gw.start_conversation(
            topic=topic,
            message=message,
            context_ref=context_ref,
            ttl_seconds=ttl_seconds,
            idempotency_key=idempotency_key,
            source=source,
            session_id=session_id,
            session_title=session_title,
        )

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
