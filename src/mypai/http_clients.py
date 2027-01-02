"""Shared HTTP clients and OpenAI-compatible response helpers for MyPAI.

Centralizes loopback clients for ``local-router``, ``mypai-gateway``, and ``mypai-dagu``
plus code-fence stripping and choice/usage extraction so CLI, MCP, inference, and
gateway modules never drift on headers, auth, or parsing.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Mapping, Sequence
from typing import Any, TypeVar
from urllib.parse import quote

import httpx

from mypai.defaults import (
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    normalize_router_base_url,
    resolve_dagu_auth,
    resolve_dagu_base_url,
    resolve_gateway_token,
    resolve_gateway_url,
)

RESOLVED_MODEL_HEADER = "X-MyPAI-Resolved-Model"
CLIENT_ID_HEADER = "X-Client-Id"
CALL_ID_HEADER = "X-MyPAI-Call-Id"
PARENT_CALL_ID_HEADER = "X-MyPAI-Parent-Call-Id"
MAX_CALL_ID_LENGTH = 128
_CALL_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$", re.ASCII)

# Verified Dagu v2.31.1 numeric run/step status codes (from /dagu/api/v1/openapi.json)
DAGU_STATUS_NOT_STARTED = 0
DAGU_STATUS_RUNNING = 1
DAGU_STATUS_FAILED = 2
DAGU_STATUS_ABORTED = 3
DAGU_STATUS_SUCCESS = 4
DAGU_STATUS_QUEUED = 5
DAGU_STATUS_PARTIAL_SUCCESS = 6
DAGU_STATUS_WAITING = 7
DAGU_STATUS_REJECTED = 8


def strip_code_fence(text: str) -> str:
    """Remove a single outer Markdown code fence (if present) and trim whitespace."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if len(lines) >= 2:
            inner = lines[1:-1] if lines[-1].strip().startswith("```") else lines[1:]
            return "\n".join(inner).strip()
    return cleaned


def extract_openai_choice_text(payload: Mapping[str, Any]) -> str:
    """Extract assistant text content from an OpenAI-compatible chat completion payload."""
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    msg = first.get("message") if isinstance(first, dict) else None
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        ]
        return "".join(parts)
    return ""


def _nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return 0
    return max(0, int(val))


def extract_openai_usage(payload: Mapping[str, Any]) -> dict[str, int]:
    """Normalize token usage fields from an OpenAI-compatible completion payload."""
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}

    details = usage.get("prompt_tokens_details")
    cached = _nonneg_int(details.get("cached_tokens", 0)) if isinstance(details, dict) else 0
    if cached == 0:
        cached = _nonneg_int(usage.get("cached_tokens", usage.get("cache_read_input_tokens", 0)))

    return {
        "input_tokens": _nonneg_int(usage.get("prompt_tokens", usage.get("input_tokens", 0))),
        "cached_input_tokens": cached,
        "output_tokens": _nonneg_int(usage.get("completion_tokens", usage.get("output_tokens", 0))),
    }


def _ascii_header_value(value: str) -> str:
    return value.encode("ascii", errors="ignore").decode("ascii").strip()


_UNSET_CALL_ID_PLACEHOLDERS: frozenset[str] = frozenset(
    {"MYPAI_CALL_ID", "MYPAI_PARENT_CALL_ID", "MYPAI_ROUTER_CLIENT_ID"}
)


def sanitize_call_id(raw: str | None) -> str | None:
    """Strictly validate an ASCII call/parent call ID (<=128 chars, ``^[A-Za-z0-9._:-]+$``)."""
    if not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val or len(val) > MAX_CALL_ID_LENGTH or val in _UNSET_CALL_ID_PLACEHOLDERS:
        return None
    if not _CALL_ID_RE.fullmatch(val):
        return None
    return val


def build_router_headers(
    *,
    client_id: str | None = None,
    call_id: str | None = None,
    parent_call_id: str | None = None,
    extra: Mapping[str, str] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build standard loopback headers for ``local-router`` requests."""
    source = os.environ if env is None else env
    headers: dict[str, str] = {}
    if extra:
        headers.update(extra)
    resolved_client_id = (
        (client_id or "").strip() or (source.get("MYPAI_ROUTER_CLIENT_ID") or "").strip() or "mypai"
    )
    if not any(k.lower() == "x-client-id" for k in headers):
        headers[CLIENT_ID_HEADER] = _ascii_header_value(resolved_client_id) or "mypai"
    raw_call_id = (call_id or "").strip() or (source.get("MYPAI_CALL_ID") or "").strip()
    clean_call_id = sanitize_call_id(raw_call_id)
    if clean_call_id and not any(k.lower() == "x-mypai-call-id" for k in headers):
        headers[CALL_ID_HEADER] = clean_call_id
    raw_parent_id = (parent_call_id or "").strip() or (
        source.get("MYPAI_PARENT_CALL_ID") or ""
    ).strip()
    clean_parent_id = sanitize_call_id(raw_parent_id)
    if clean_parent_id and not any(k.lower() == "x-mypai-parent-call-id" for k in headers):
        headers[PARENT_CALL_ID_HEADER] = clean_parent_id
    return headers


def build_gateway_headers(
    *,
    bearer_token: str = "",
    idempotency_key: str | None = None,
    session_id: str | None = None,
    session_title: str | None = None,
    session_name: str | None = None,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build standard authenticated headers for ``mypai-gateway`` requests.

    Role identity is derived strictly server-side from the role-bound Bearer token
    (``MYPAI_GATEWAY_TOKEN``); no client role header is ever emitted.
    """
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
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
    if extra:
        headers.update(extra)
    return headers


def format_dagu_params(params: str | Mapping[str, Any] | None) -> str:
    """Serialize string or mapping DAG parameters for Dagu's v1 enqueue API."""
    if params is None:
        return ""
    if isinstance(params, str):
        return params.strip()
    tokens: list[str] = []
    for key, value in params.items():
        clean_key = str(key).strip()
        if not clean_key or value is None:
            continue
        tokens.append(f"{clean_key}={shlex.quote(str(value))}")
    return " ".join(tokens)


_ClientSelfT = TypeVar("_ClientSelfT", bound="_AsyncHttpBase")


class _AsyncHttpBase:
    """Minimal shared lifecycle wrapper for injectable or owned ``httpx.AsyncClient``."""

    def __init__(
        self,
        *,
        base_url: str,
        timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
        auth: httpx.Auth | None = None,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=f"{self.base_url}/",
            auth=auth,
            transport=transport,
            timeout=timeout,
        )

    async def __aenter__(self: _ClientSelfT) -> _ClientSelfT:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()


class RouterClient(_AsyncHttpBase):
    """Shared async client for loopback ``local-router`` OpenAI-compatible endpoints."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        client_id: str | None = None,
        call_id: str | None = None,
        parent_call_id: str | None = None,
        timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        resolved_base = normalize_router_base_url(base_url, env=env)
        super().__init__(
            base_url=resolved_base, timeout=timeout, client=client, transport=transport
        )
        self._env = dict(env) if env is not None else None
        self.client_id = client_id
        self.call_id = call_id
        self.parent_call_id = parent_call_id

    def _resolve_url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        clean = path.lstrip("/")
        client_base = str(self._client.base_url).rstrip("/")
        if not client_base or not client_base.endswith("/v1"):
            return f"{self.base_url}/{clean}"
        return clean

    async def request(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
        call_id: str | None = None,
        parent_call_id: str | None = None,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        merged_headers = build_router_headers(
            client_id=self.client_id,
            call_id=call_id if call_id is not None else self.call_id,
            parent_call_id=parent_call_id if parent_call_id is not None else self.parent_call_id,
            extra=headers,
            env=self._env,
        )
        req_kwargs: dict[str, Any] = dict(kwargs)
        if timeout is not None:
            req_kwargs["timeout"] = timeout
        resp = await self._client.request(
            method,
            self._resolve_url(path),
            headers=merged_headers,
            **req_kwargs,
        )
        resp.raise_for_status()
        return resp

    async def get_json(self, path: str, **kwargs: Any) -> dict[str, Any]:
        resp = await self.request("GET", path, **kwargs)
        payload = resp.json() if resp.content else {}
        return payload if isinstance(payload, dict) else {}

    async def post_json(
        self,
        path: str,
        json_body: Mapping[str, Any],
        **kwargs: Any,
    ) -> dict[str, Any]:
        resp = await self.request("POST", path, json=dict(json_body), **kwargs)
        payload = resp.json() if resp.content else {}
        return payload if isinstance(payload, dict) else {}

    async def list_models(self, **kwargs: Any) -> dict[str, Any]:
        return await self.get_json("models", **kwargs)

    @property
    def root_url(self) -> str:
        """Return router root URL without trailing ``/v1``."""
        return self.base_url.rstrip("/").removesuffix("/v1")

    async def chat_completions(
        self,
        body: Mapping[str, Any],
        *,
        headers: Mapping[str, str] | None = None,
        call_id: str | None = None,
        parent_call_id: str | None = None,
        timeout: float | None = None,
    ) -> tuple[dict[str, Any], str | None]:
        """POST ``/v1/chat/completions`` and return ``(payload, X-MyPAI-Resolved-Model)``."""
        resp = await self.request(
            "POST",
            "chat/completions",
            json=dict(body),
            headers=headers,
            call_id=call_id,
            parent_call_id=parent_call_id,
            timeout=timeout,
        )
        payload = resp.json() if resp.content else {}
        if not isinstance(payload, dict):
            raise ValueError("local-router returned non-object JSON payload")
        resolved_header = resp.headers.get(RESOLVED_MODEL_HEADER, "").strip() or None
        return payload, resolved_header

    async def embeddings(
        self,
        body: Mapping[str, Any],
        *,
        headers: Mapping[str, str] | None = None,
        call_id: str | None = None,
        parent_call_id: str | None = None,
        timeout: float | None = None,
    ) -> tuple[dict[str, Any], str | None]:
        """POST ``/v1/embeddings`` and return ``(payload, X-MyPAI-Resolved-Model)``."""
        resp = await self.request(
            "POST",
            "embeddings",
            json=dict(body),
            headers=headers,
            call_id=call_id,
            parent_call_id=parent_call_id,
            timeout=timeout,
        )
        payload = resp.json() if resp.content else {}
        if not isinstance(payload, dict):
            raise ValueError("local-router returned non-object embeddings payload")
        resolved_header = resp.headers.get(RESOLVED_MODEL_HEADER, "").strip() or None
        return payload, resolved_header

    async def health(self, *, timeout: float = 3.0) -> dict[str, Any]:
        """GET ``/health`` on the local-router root."""
        resp = await self._client.request(
            "GET",
            f"{self.root_url}/health",
            headers=build_router_headers(client_id=self.client_id, env=self._env),
            timeout=timeout,
        )
        resp.raise_for_status()
        payload = resp.json() if resp.content else {}
        return payload if isinstance(payload, dict) else {}

    async def status(self, *, timeout: float = 3.0) -> dict[str, Any]:
        """GET ``/v1/status`` on local-router."""
        return await self.get_json("status", timeout=timeout)

    async def usage(
        self,
        *,
        range_filter: str | None = None,
        day: str | None = None,
        timeout: float = 3.0,
    ) -> dict[str, Any]:
        """GET ``/v1/usage`` with optional ``range`` or ``day`` filter."""
        params: dict[str, Any] = {}
        if range_filter and range_filter.strip():
            params["range"] = range_filter.strip()
        if day and day.strip():
            params["day"] = day.strip()
        return await self.get_json("usage", params=params or None, timeout=timeout)

    async def usage_weekly(
        self,
        *,
        weeks: int = 12,
        timeout: float = 3.0,
    ) -> dict[str, Any]:
        """GET ``/v1/usage/weekly`` for 2-year ISO-week router rollups."""
        return await self.get_json("usage/weekly", params={"weeks": int(weeks)}, timeout=timeout)

    async def usage_requests(
        self,
        *,
        call_id: str | None = None,
        parent_call_id: str | None = None,
        include_children: bool = False,
        service: str | None = None,
        exclude_service: str | None = None,
        limit: int = 50,
        timeout: float = 3.0,
    ) -> dict[str, Any]:
        """GET ``/v1/usage/requests`` for per-call router request correlation."""
        params: dict[str, Any] = {"limit": max(1, int(limit))}
        if call_id and call_id.strip():
            params["call_id"] = call_id.strip()
        if parent_call_id and parent_call_id.strip():
            params["parent_call_id"] = parent_call_id.strip()
        if include_children:
            params["include_children"] = "true"
        if service and service.strip():
            params["service"] = service.strip()
        if exclude_service and exclude_service.strip():
            params["exclude_service"] = exclude_service.strip()
        return await self.get_json("usage/requests", params=params, timeout=timeout)

    async def usage_audit(
        self,
        *,
        range_filter: str | None = None,
        day: str | None = None,
        service: str | None = None,
        exclude_service: str | None = None,
        limit: int = 50,
        timeout: float = 3.0,
    ) -> dict[str, Any]:
        """GET ``/v1/usage/audit`` for router error and client-attribution audit."""
        params: dict[str, Any] = {"limit": max(1, int(limit))}
        if range_filter and range_filter.strip():
            params["range"] = range_filter.strip()
        if day and day.strip():
            params["day"] = day.strip()
        if service and service.strip():
            params["service"] = service.strip()
        if exclude_service and exclude_service.strip():
            params["exclude_service"] = exclude_service.strip()
        return await self.get_json("usage/audit", params=params, timeout=timeout)


class GatewayClient(_AsyncHttpBase):
    """Shared async client for authenticated ``mypai-gateway`` HTTP endpoints."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        bearer_token: str | None = None,
        timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        resolved_base = resolve_gateway_url(base_url, env=env)
        super().__init__(
            base_url=resolved_base, timeout=timeout, client=client, transport=transport
        )
        self.bearer_token = (
            bearer_token if bearer_token is not None else resolve_gateway_token(env=env)
        )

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
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        merged_headers = build_gateway_headers(
            bearer_token=self.bearer_token,
            idempotency_key=idempotency_key,
            session_id=session_id,
            session_title=session_title,
            session_name=session_name,
            extra=headers,
        )
        req_kwargs: dict[str, Any] = {"headers": merged_headers}
        if json_body is not None:
            req_kwargs["json"] = dict(json_body)
        if params is not None:
            req_kwargs["params"] = dict(params)
        if timeout is not None:
            req_kwargs["timeout"] = timeout
        req_url = (
            path.lstrip("/")
            if str(self._client.base_url)
            else f"{self.base_url}/{path.lstrip('/')}"
        )
        resp = await self._client.request(method, req_url, **req_kwargs)
        resp.raise_for_status()
        if not resp.content:
            return {"ok": True}
        payload = resp.json()
        return payload if isinstance(payload, dict) else {"data": payload}

    async def get_json(self, path: str, **kwargs: Any) -> dict[str, Any]:
        return await self.request("GET", path, **kwargs)

    async def post_json(
        self,
        path: str,
        json_body: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        return await self.request("POST", path, json_body=json_body, **kwargs)

    async def patch_json(
        self,
        path: str,
        json_body: Mapping[str, Any],
        **kwargs: Any,
    ) -> dict[str, Any]:
        return await self.request("PATCH", path, json_body=json_body, **kwargs)

    async def delete_json(self, path: str, **kwargs: Any) -> dict[str, Any]:
        return await self.request("DELETE", path, **kwargs)

    async def health(self, *, timeout: float = 5.0) -> dict[str, Any]:
        return await self.get_json("health", timeout=timeout)

    async def overview(self, *, timeout: float = 10.0) -> dict[str, Any]:
        return await self.get_json("v1/overview", timeout=timeout)

    async def presence(self, *, timeout: float = 5.0) -> dict[str, Any]:
        return await self.get_json("v1/presence", timeout=timeout)

    async def upsert_turn_telemetry(
        self,
        payload: Mapping[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return await self.post_json("v1/telemetry/turns", payload, timeout=timeout)

    async def push_live_trace(
        self,
        call_id: str,
        payload: Mapping[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        clean_id = sanitize_call_id(call_id)
        if not clean_id:
            raise ValueError(f"Invalid call_id: {call_id!r}")
        return await self.post_json(
            f"v1/telemetry/turns/{quote(clean_id, safe='')}/live",
            payload,
            timeout=timeout,
        )

    async def list_turns(
        self,
        *,
        limit: int = 50,
        source: str | None = None,
        parent_call_id: str | None = None,
        root_session_class: str | None = None,
        since: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": max(1, min(int(limit), 500))}
        if source:
            params["source"] = source
        if parent_call_id:
            params["parent_call_id"] = parent_call_id
        if root_session_class:
            params["root_session_class"] = root_session_class
        if since:
            params["since"] = since
        return await self.get_json("v1/telemetry/turns", params=params, timeout=timeout)

    async def get_call_tree(
        self,
        call_id: str,
        *,
        max_depth: int = 16,
        requests_limit: int = 50,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        clean_id = sanitize_call_id(call_id)
        if not clean_id:
            raise ValueError(f"Invalid call_id: {call_id!r}")
        return await self.get_json(
            f"v1/telemetry/tree/{quote(clean_id, safe='')}",
            params={"max_depth": int(max_depth), "requests_limit": int(requests_limit)},
            timeout=timeout,
        )

    async def get_telemetry_roi(
        self,
        *,
        range_key: str = "7d",
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return await self.get_json(
            "v1/telemetry/roi",
            params={"range": range_key},
            timeout=timeout,
        )

    async def biofeedback_summary(self, *, timeout: float | None = None) -> dict[str, Any]:
        return await self.get_json("v1/biofeedback/summary", timeout=timeout)

    async def biofeedback_log(
        self,
        payload: Mapping[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return await self.post_json("v1/biofeedback/log", payload, timeout=timeout)


class DaguClient(_AsyncHttpBase):
    """Shared async client for loopback Dagu REST API v1 (Basic-Auth protected)."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        username: str | None = None,
        password: str | None = None,
        timeout: float = 15.0,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        resolved_base = resolve_dagu_base_url(base_url, env=env)
        env_user, env_pass = resolve_dagu_auth(env=env)
        auth_user = (username or "").strip() or env_user
        auth_pass = password if password is not None else env_pass
        auth = httpx.BasicAuth(auth_user, auth_pass) if auth_pass else None
        super().__init__(
            base_url=resolved_base,
            timeout=timeout,
            auth=auth,
            client=client,
            transport=transport,
        )

    async def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        req_kwargs: dict[str, Any] = {}
        if json_body is not None:
            req_kwargs["json"] = dict(json_body)
        if params is not None:
            req_kwargs["params"] = dict(params)
        if timeout is not None:
            req_kwargs["timeout"] = timeout
        return await self._client.request(method, path.lstrip("/"), **req_kwargs)

    async def health(self) -> dict[str, Any]:
        resp = await self.request("GET", "api/v1/health", timeout=5.0)
        resp.raise_for_status()
        payload = resp.json() if resp.content else {}
        return payload if isinstance(payload, dict) else {}

    async def list_dags(self, *, per_page: int = 100) -> list[dict[str, Any]]:
        resp = await self.request("GET", "api/v1/dags", params={"perPage": per_page})
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        raw = data.get("dags") if isinstance(data, dict) else None
        return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []

    async def get_dag(self, name: str) -> dict[str, Any] | None:
        resp = await self.request("GET", f"api/v1/dags/{quote(name.strip(), safe='')}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        return data if isinstance(data, dict) else None

    async def list_dag_runs(
        self,
        *,
        status: int | None = None,
        name: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Query ``GET /api/v1/dag-runs`` (Dagu requires numeric ``status`` codes, never strings)."""
        params: dict[str, Any] = {"limit": limit}
        if status is not None:
            params["status"] = int(status)
        if name and name.strip():
            params["name"] = name.strip()
        resp = await self.request("GET", "api/v1/dag-runs", params=params)
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        raw = data.get("dagRuns") if isinstance(data, dict) else None
        return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []

    async def get_dag_run(self, name: str, run_id: str) -> dict[str, Any] | None:
        enc_name = quote(name.strip(), safe="")
        enc_run = quote(run_id.strip(), safe="")
        resp = await self.request("GET", f"api/v1/dag-runs/{enc_name}/{enc_run}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        if not isinstance(data, dict):
            return None
        details = data.get("dagRunDetails")
        return details if isinstance(details, dict) else data

    async def enqueue_dag(
        self,
        name: str,
        *,
        queue: str | None = None,
        params: str | Mapping[str, Any] = "",
        labels: Sequence[str] | str | None = None,
        dag_run_id: str | None = None,
    ) -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("DAG name is required")
        body: dict[str, Any] = {}
        param_str = format_dagu_params(params)
        if param_str:
            body["params"] = param_str
        if queue and queue.strip():
            body["queue"] = queue.strip()
        if dag_run_id and dag_run_id.strip():
            body["dagRunId"] = dag_run_id.strip()
        if labels:
            clean_labels = (
                [p.strip() for p in labels.split(",") if p.strip()]
                if isinstance(labels, str)
                else [str(lbl).strip() for lbl in labels if str(lbl).strip()]
            )
            if clean_labels:
                body["labels"] = clean_labels
        resp = await self.request(
            "POST",
            f"api/v1/dags/{quote(clean_name, safe='')}/enqueue",
            json_body=body,
        )
        resp.raise_for_status()
        payload = resp.json() if resp.content else {}
        if not isinstance(payload, dict):
            payload = {}
        return {
            "dagRunId": str(payload.get("dagRunId") or dag_run_id or ""),
            "name": clean_name,
            "queue": queue,
            "raw": payload,
        }

    async def stop_dag_run(self, name: str, run_id: str) -> bool:
        enc_name = quote(name.strip(), safe="")
        enc_run = quote(run_id.strip(), safe="")
        if not enc_name or not enc_run:
            return False
        resp = await self.request("POST", f"api/v1/dag-runs/{enc_name}/{enc_run}/stop")
        if resp.status_code in (400, 404, 409):
            return False
        resp.raise_for_status()
        return True

    async def list_queues(self) -> list[dict[str, Any]]:
        resp = await self.request("GET", "api/v1/queues")
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        raw = data.get("queues") if isinstance(data, dict) else None
        return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []

    async def approve_step(
        self,
        name: str,
        run_id: str,
        step_name: str,
        *,
        inputs: Mapping[str, Any] | None = None,
    ) -> httpx.Response:
        enc_name = quote(name.strip(), safe="")
        enc_run = quote(run_id.strip(), safe="")
        enc_step = quote(step_name.strip(), safe="")
        body: dict[str, Any] = {}
        if inputs is not None:
            body["inputs"] = {str(k): str(v) for k, v in inputs.items()}
        return await self.request(
            "POST",
            f"api/v1/dag-runs/{enc_name}/{enc_run}/steps/{enc_step}/approve",
            json_body=body,
        )

    async def reject_step(
        self,
        name: str,
        run_id: str,
        step_name: str,
        *,
        reason: str = "",
    ) -> httpx.Response:
        enc_name = quote(name.strip(), safe="")
        enc_run = quote(run_id.strip(), safe="")
        enc_step = quote(step_name.strip(), safe="")
        body: dict[str, Any] = {"reason": reason} if reason else {}
        return await self.request(
            "POST",
            f"api/v1/dag-runs/{enc_name}/{enc_run}/steps/{enc_step}/reject",
            json_body=body,
        )

    async def push_back_step(
        self,
        name: str,
        run_id: str,
        step_name: str,
        *,
        feedback: str = "",
        inputs: Mapping[str, Any] | None = None,
    ) -> httpx.Response:
        enc_name = quote(name.strip(), safe="")
        enc_run = quote(run_id.strip(), safe="")
        enc_step = quote(step_name.strip(), safe="")
        merged_inputs: dict[str, str] = (
            {str(k): str(v) for k, v in inputs.items()} if inputs is not None else {}
        )
        if feedback and "feedback" not in merged_inputs:
            merged_inputs["feedback"] = feedback
        body: dict[str, Any] = {"inputs": merged_inputs} if merged_inputs else {}
        return await self.request(
            "POST",
            f"api/v1/dag-runs/{enc_name}/{enc_run}/steps/{enc_step}/push-back",
            json_body=body,
        )

    async def complete_human_task(
        self,
        name: str,
        run_id: str,
        step_id: str,
        *,
        inputs: Mapping[str, Any] | None = None,
    ) -> httpx.Response:
        """POST ``api/v1/dag-runs/{name}/{dagRunId}/human-tasks/{stepId}/complete``."""
        enc_name = quote(name.strip(), safe="")
        enc_run = quote(run_id.strip(), safe="")
        enc_step = quote(step_id.strip(), safe="")
        body: dict[str, Any] = dict(inputs) if inputs is not None else {}
        return await self.request(
            "POST",
            f"api/v1/dag-runs/{enc_name}/{enc_run}/human-tasks/{enc_step}/complete",
            json_body=body,
        )

    async def push_back_human_task(
        self,
        name: str,
        run_id: str,
        step_id: str,
        *,
        inputs: Mapping[str, Any] | None = None,
        expected_iteration: int | None = None,
    ) -> httpx.Response:
        """POST ``api/v1/dag-runs/{name}/{dagRunId}/human-tasks/{stepId}/push-back``."""
        enc_name = quote(name.strip(), safe="")
        enc_run = quote(run_id.strip(), safe="")
        enc_step = quote(step_id.strip(), safe="")
        params: dict[str, Any] | None = None
        if expected_iteration is not None:
            params = {"expectedIteration": int(expected_iteration)}
        body: dict[str, Any] = dict(inputs) if inputs is not None else {}
        return await self.request(
            "POST",
            f"api/v1/dag-runs/{enc_name}/{enc_run}/human-tasks/{enc_step}/push-back",
            json_body=body,
            params=params,
        )

    async def resume_human_tasks(self, name: str, run_id: str) -> httpx.Response:
        """POST ``api/v1/dag-runs/{name}/{dagRunId}/human-tasks/resume``."""
        enc_name = quote(name.strip(), safe="")
        enc_run = quote(run_id.strip(), safe="")
        return await self.request(
            "POST",
            f"api/v1/dag-runs/{enc_name}/{enc_run}/human-tasks/resume",
        )

    async def get_step_log(
        self,
        name: str,
        run_id: str,
        step_name: str,
        *,
        tail: int | None = None,
        head: int | None = None,
        offset: int | None = None,
        limit: int | None = None,
        stream: str | None = None,
    ) -> dict[str, Any] | None:
        """GET ``api/v1/dag-runs/{name}/{dagRunId}/steps/{stepName}/log``."""
        enc_name = quote(name.strip(), safe="")
        enc_run = quote(run_id.strip(), safe="")
        enc_step = quote(step_name.strip(), safe="")
        params: dict[str, Any] = {}
        if tail is not None:
            params["tail"] = max(1, int(tail))
        if head is not None:
            params["head"] = max(1, int(head))
        if offset is not None:
            params["offset"] = max(0, int(offset))
        if limit is not None:
            params["limit"] = max(1, int(limit))
        if stream and stream.strip() in ("stdout", "stderr"):
            params["stream"] = stream.strip()
        resp = await self.request(
            "GET",
            f"api/v1/dag-runs/{enc_name}/{enc_run}/steps/{enc_step}/log",
            params=params or None,
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        return data if isinstance(data, dict) else {"content": str(data)}


__all__ = [
    "CALL_ID_HEADER",
    "CLIENT_ID_HEADER",
    "DAGU_STATUS_ABORTED",
    "DAGU_STATUS_FAILED",
    "DAGU_STATUS_NOT_STARTED",
    "DAGU_STATUS_PARTIAL_SUCCESS",
    "DAGU_STATUS_QUEUED",
    "DAGU_STATUS_REJECTED",
    "DAGU_STATUS_RUNNING",
    "DAGU_STATUS_SUCCESS",
    "DAGU_STATUS_WAITING",
    "MAX_CALL_ID_LENGTH",
    "PARENT_CALL_ID_HEADER",
    "RESOLVED_MODEL_HEADER",
    "DaguClient",
    "GatewayClient",
    "RouterClient",
    "build_gateway_headers",
    "build_router_headers",
    "extract_openai_choice_text",
    "extract_openai_usage",
    "format_dagu_params",
    "sanitize_call_id",
    "strip_code_fence",
]
