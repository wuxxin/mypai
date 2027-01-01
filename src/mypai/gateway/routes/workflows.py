"""Gateway-fronted Dagu workflow routes (/v1/workflows/*) and UI-cookie /dagu/* & /pulse/* proxies."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from typing import Any

import httpx
import yaml
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute

from mypai.gateway.config import GatewayConfig
from mypai.gateway.context import GatewayContext
from mypai.gateway.pulse_proxy import PulseReverseProxy
from mypai.gateway.role_auth import is_cloud_capable_identity
from mypai.gateway.routes.common import NO_STORE_HEADERS, read_json_dict

log = logging.getLogger(__name__)

WORKFLOW_TOOL_MAP: dict[str, str] = {
    "read": "dagu_read",
    "change": "dagu_change",
    "execute": "dagu_execute",
    "watch": "dagu_watch",
}

_ADMIN_ONLY_WORKFLOW_OPS: frozenset[str] = frozenset(
    {
        "add_worker",
        "remove_worker",
        "delete_worker",
        "upgrade",
        "server_upgrade",
        "system_upgrade",
        "update_config",
        "update_server_config",
        "reload_config",
    }
)

_CLOUD_PRIVACY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "targets lifeos=true worker",
        re.compile(r"""(?i)["']?lifeos["']?\s*[:=]\s*["']?(?:true|1|yes)["']?"""),
    ),
    (
        "invokes private omp-call --lifeos runner",
        re.compile(r"(?i)\bomp-call\b[^\n]*--lifeos\b"),
    ),
    (
        "invokes private lifeos runner",
        re.compile(
            r"(?m)(?:(?:^|[;&|:(\"'=\n])\s*(?:[\w./~$-]*/)?lifeos(?:\s|$)|\blifeos\s+(?:--[a-z]|-[a-z]|run\b|rpc\b))"
        ),
    ),
    (
        "invokes private lifeos helper CLI",
        re.compile(r"(?i)\b(?:local-pim|lifeos-(?:signal-harvest|state-prune|overlay|diff|rpc))\b"),
    ),
    (
        "references private agent-private path",
        re.compile(r"(?i)agent-private"),
    ),
    (
        "references private LIFEOS_* environment path",
        re.compile(r"\bLIFEOS_(?:CWD|CONFIG_DIR|DIR)\b"),
    ),
    (
        "references private USER/ path",
        re.compile(r"(?:^|[\s\"'$~:/])USER/"),
    ),
    (
        "references private MEMORY/ path",
        re.compile(r"(?:^|[\s\"'$~:/])MEMORY/"),
    ),
    (
        "references private PIM/ path",
        re.compile(r"(?:^|[\s\"'$~:/])PIM/"),
    ),
    (
        "references private MoodProtocol.md",
        re.compile(r"(?i)MoodProtocol\.md"),
    ),
)

_CLOUD_PRIVACY_REDIRECT = (
    "Delegate local-only LifeOS/PIM tasks to `session:lifeos-ops` via `peers` (`send_peer`)."
)

_YAML_SPEC_KEYS: frozenset[str] = frozenset(
    {"spec", "yaml", "dagspec", "dag_spec", "inlinespec", "inline_spec"}
)
_WORKER_SELECTOR_KEYS: frozenset[str] = frozenset({"worker_selector", "workerselector"})
_DAG_TARGET_KEYS: frozenset[str] = frozenset({"call", "dag", "dagname", "dag_name"})
_CLOUD_BLOCKED_QUEUES: frozenset[str] = frozenset(
    {"cron-local", "intake-local", "exec-local", "ship-serial"}
)
_CLOUD_BLOCKED_EXACT_DAGS: frozenset[str] = frozenset(
    {
        "assay-evals",
        "board-dedup-triage",
        "evening-review",
        "monthly-review",
        "morning-brief",
        "multimodal-ingest",
        "pricing-check",
        "ship-serial",
        "weekly-review",
    }
)


def _is_truthy_lifeos_value(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return False


def _is_non_empty_selector(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, Mapping):
        return len(value) > 0
    if isinstance(value, (list, tuple, set)):
        return len(value) > 0
    if isinstance(value, str):
        return bool(value.strip())
    return True


def _is_private_dag_name(raw: Any) -> bool:
    if not isinstance(raw, str):
        return False
    text = raw.strip().lower()
    if not text:
        return False
    first_token = text.split()[0]
    base = first_token.rsplit("/", 1)[-1]
    for ext in (".yaml", ".yml"):
        if base.endswith(ext):
            base = base[: -len(ext)]
    if base in _CLOUD_BLOCKED_EXACT_DAGS:
        return True
    return base.endswith("-local") or base.startswith(("lifeos-", "pim-"))


def _scan_cloud_privacy(
    payload: Any,
    *,
    check_dag_name_key: bool = False,
    ancestors: set[int] | None = None,
) -> str | None:
    if ancestors is None:
        ancestors = set()

    if isinstance(payload, Mapping):
        obj_id = id(payload)
        if obj_id in ancestors:
            return "contains cyclic YAML structure (fail-closed)"
        ancestors.add(obj_id)
        try:
            for key, value in payload.items():
                key_str = str(key).strip().lower()
                if key_str in _WORKER_SELECTOR_KEYS and _is_non_empty_selector(value):
                    return (
                        "specifies worker_selector "
                        "(registered Dagu local workers are private lifeos=true)"
                    )
                if (
                    key_str == "queue"
                    and isinstance(value, str)
                    and value.strip().lower() in _CLOUD_BLOCKED_QUEUES
                ):
                    return f"targets private local queue '{value.strip()}'"
                if key_str == "lifeos" and _is_truthy_lifeos_value(value):
                    return "targets lifeos=true worker"
                if (
                    key_str in _DAG_TARGET_KEYS or (check_dag_name_key and key_str == "name")
                ) and _is_private_dag_name(value):
                    return f"targets private/local DAG '{str(value).strip()}'"

                key_hit = _scan_cloud_privacy(str(key), ancestors=ancestors)
                if key_hit:
                    return key_hit

                if key_str in _YAML_SPEC_KEYS and isinstance(value, str) and value.strip():
                    raw_hit = _scan_cloud_privacy(value, ancestors=ancestors)
                    if raw_hit:
                        return raw_hit
                    try:
                        docs = list(yaml.safe_load_all(value))
                    except yaml.YAMLError as exc:
                        return f"contains unparseable YAML spec ({type(exc).__name__}; fail-closed)"
                    for doc in docs:
                        doc_hit = _scan_cloud_privacy(
                            doc,
                            check_dag_name_key=True,
                            ancestors=ancestors,
                        )
                        if doc_hit:
                            return doc_hit
                    continue

                val_hit = _scan_cloud_privacy(value, ancestors=ancestors)
                if val_hit:
                    return val_hit
            return None
        finally:
            ancestors.discard(obj_id)

    if isinstance(payload, (list, tuple, set)):
        obj_id = id(payload)
        if obj_id in ancestors:
            return "contains cyclic YAML structure (fail-closed)"
        ancestors.add(obj_id)
        try:
            for item in payload:
                hit = _scan_cloud_privacy(item, ancestors=ancestors)
                if hit:
                    return hit
            return None
        finally:
            ancestors.discard(obj_id)

    if isinstance(payload, str):
        for reason, pattern in _CLOUD_PRIVACY_PATTERNS:
            if pattern.search(payload):
                return reason
    return None


def find_cloud_workflow_privacy_violation(payload: Any) -> str | None:
    """Recursively scan workflow payloads and parsed YAML specs for cloud privacy violations."""
    return _scan_cloud_privacy(payload, check_dag_name_key=isinstance(payload, Mapping))


def _is_inline_spec_execute(arguments: Mapping[str, Any]) -> bool:
    target_type = (
        str(arguments.get("targetType") or arguments.get("target_type") or "").strip().lower()
    )
    if target_type == "inline_spec":
        return True
    for key in ("spec", "yaml", "dagSpec", "dag_spec", "inlineSpec", "inline_spec"):
        val = arguments.get(key)
        if isinstance(val, str) and val.strip():
            return True
        if isinstance(val, Mapping) and val:
            return True
    return False


def _extract_admin_op(arguments: Mapping[str, Any]) -> str | None:
    for key in ("action", "type", "operation", "op", "target"):
        raw = arguments.get(key)
        if isinstance(raw, str):
            norm = raw.strip().lower()
            if norm in _ADMIN_ONLY_WORKFLOW_OPS:
                return norm
    return None


def _is_admin_dag_name(arguments: Mapping[str, Any]) -> bool:
    for key in ("name", "dagName", "dag_name", "dag"):
        raw = arguments.get(key)
        if isinstance(raw, str):
            norm = raw.strip().lower()
            if norm.startswith(("admin-", "admin_", "system-", "system_")) or norm in (
                "upgrade",
                "add-worker",
                "add_worker",
            ):
                return True
    return False


def _is_ephemeral_request(request: Request, body: Mapping[str, Any]) -> bool:
    q = (request.query_params.get("ephemeral") or "").strip().lower()
    h = (request.headers.get("x-mypai-ephemeral") or "").strip().lower()
    b = body.get("ephemeral")
    return q in ("1", "true", "yes") or h in ("1", "true", "yes") or b is True


def _is_cloud_caller_request(
    request: Request,
    body: Mapping[str, Any],
    *,
    default_cloud: bool = False,
) -> bool:
    """Fail-closed server-side cloud-caller classification (headers can only escalate, never downgrade)."""
    if default_cloud:
        return True
    state_cloud = getattr(request.state, "is_cloud_caller", None)
    if state_cloud is True:
        return True
    if state_cloud is None:
        identity = getattr(request.state, "caller_identity", None)
        token_id = getattr(request.state, "token_id", None)
        caller_role = getattr(request.state, "caller_role", None)
        if is_cloud_capable_identity(
            identity,
            role=caller_role if isinstance(caller_role, str) else None,
            token_id=token_id if isinstance(token_id, str) else None,
        ):
            return True
    if (request.headers.get("x-mypai-caller-llm") or "").strip().lower() == "cloud":
        return True
    if (request.headers.get("x-mypai-cloud-harness") or "").strip().lower() in (
        "1",
        "true",
        "yes",
    ):
        return True
    sandbox = (request.headers.get("x-mypai-sandbox") or "").strip().lower()
    if sandbox and any(marker in sandbox for marker in ("antigravity", "agy", "cloud")):
        return True
    if str(body.get("caller_llm") or body.get("llm") or "").strip().lower() == "cloud":
        return True
    if body.get("cloud_harness") is True:
        return True
    return False


def evaluate_gateway_workflow_policy(
    op: str,
    arguments: Mapping[str, Any],
    *,
    caller_role: str,
    ephemeral: bool,
    cloud_caller: bool,
) -> str | None:
    """Enforce Gateway token role, ephemeral lockout, and fail-closed cloud privacy boundary."""
    role = (caller_role or "").strip().lower()
    if ephemeral or role in ("", "limited"):
        return "Workflow operations are denied for limited or ephemeral callers."
    if role not in ("admin", "coordinator", "peer", "dagu-internal"):
        return f"Workflow operation '{op}' is not permitted for role '{role}'."

    tool_name = WORKFLOW_TOOL_MAP.get(op)
    if tool_name is None:
        return f"Unknown workflow operation '{op}'."

    admin_op = _extract_admin_op(arguments)
    if admin_op is not None and role != "admin":
        return (
            f"Admin workflow operation '{admin_op}' on '{tool_name}' requires token:admin "
            f"(caller role: '{role}')."
        )

    if op == "change":
        if role not in ("admin", "coordinator"):
            return f"Workflow '{tool_name}' requires coordinator or admin role (caller role: '{role}')."
        if cloud_caller:
            violation = find_cloud_workflow_privacy_violation(arguments)
            if violation:
                return (
                    f"Blocked by cloud privacy boundary on '{tool_name}': payload {violation}. "
                    f"{_CLOUD_PRIVACY_REDIRECT}"
                )
        return None

    if op == "execute":
        if _is_inline_spec_execute(arguments) and role not in ("admin", "coordinator"):
            return (
                f"Workflow '{tool_name}' with inline_spec requires coordinator or admin role "
                f"(caller role: '{role}')."
            )
        if role != "admin" and _is_admin_dag_name(arguments):
            return f"Execution of admin DAGs requires token:admin (caller role: '{role}')."
        if cloud_caller:
            violation = find_cloud_workflow_privacy_violation(arguments)
            if violation:
                return (
                    f"Blocked by cloud privacy boundary on '{tool_name}': payload {violation}. "
                    f"{_CLOUD_PRIVACY_REDIRECT}"
                )
        return None

    # read / watch: enforce cloud privacy guard on explicit private DAG names or private paths.
    if cloud_caller:
        violation = find_cloud_workflow_privacy_violation(arguments)
        if violation:
            return (
                f"Blocked by cloud privacy boundary on '{tool_name}': payload {violation}. "
                f"{_CLOUD_PRIVACY_REDIRECT}"
            )
        raw_query = str(arguments.get("query") or "")
        if raw_query:
            for token in raw_query.replace("&", " ").replace("=", " ").split():
                if _is_private_dag_name(token):
                    return (
                        f"Blocked by cloud privacy boundary on '{tool_name}': "
                        f"query targets private/local DAG '{token}'. {_CLOUD_PRIVACY_REDIRECT}"
                    )
    return None


def _extract_sse_messages(raw_text: str) -> list[str]:
    messages: list[str] = []
    data_lines: list[str] = []
    for line in raw_text.splitlines():
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        elif not line.strip() and data_lines:
            joined = "\n".join(data_lines).strip()
            if joined:
                messages.append(joined)
            data_lines.clear()
    if data_lines:
        joined = "\n".join(data_lines).strip()
        if joined:
            messages.append(joined)
    return messages


class DaguMcpForwarder:
    """Async Gateway-side client forwarding role-checked workflow tool calls to Dagu's ``/mcp``."""

    def __init__(
        self,
        config: GatewayConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 330.0,
    ) -> None:
        self._cfg = config
        self._mcp_url = f"{config.dagu_base_url.rstrip('/')}/mcp"
        self._transport = transport
        self._timeout = httpx.Timeout(timeout_seconds, connect=10.0)
        self._session_id: str | None = None
        self._req_seq = 0

    def _next_id(self) -> int:
        self._req_seq += 1
        return self._req_seq

    def _make_client(self) -> httpx.AsyncClient:
        auth = (
            httpx.BasicAuth(self._cfg.dagu_auth_user, self._cfg.dagu_auth_password)
            if self._cfg.dagu_auth_password
            else None
        )
        return httpx.AsyncClient(
            auth=auth,
            timeout=self._timeout,
            transport=self._transport,
        )

    async def _post_rpc(
        self,
        client: httpx.AsyncClient,
        payload: dict[str, Any],
    ) -> httpx.Response:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        resp = await client.post(self._mcp_url, json=payload, headers=headers)
        sid = resp.headers.get("mcp-session-id")
        if sid:
            self._session_id = sid
        return resp

    async def _ensure_initialized(self, client: httpx.AsyncClient) -> None:
        if self._session_id:
            return
        init_req = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "mypai-gateway", "version": "1.0"},
            },
        }
        resp = await self._post_rpc(client, init_req)
        resp.raise_for_status()
        await self._post_rpc(
            client,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        )

    async def call_tool(self, tool_name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Call a Dagu MCP tool over Streamable HTTP with transparent 404 session recovery."""
        call_payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": "tools/call",
            "params": {
                "name": tool_name,
                "arguments": dict(arguments),
            },
        }
        async with self._make_client() as client:
            await self._ensure_initialized(client)
            resp = await self._post_rpc(client, call_payload)
            if resp.status_code == 404 and self._session_id:
                self._session_id = None
                await self._ensure_initialized(client)
                resp = await self._post_rpc(client, call_payload)
            resp.raise_for_status()
            ctype = resp.headers.get("content-type", "").lower()
            raw_msgs = (
                _extract_sse_messages(resp.text)
                if "text/event-stream" in ctype
                else [resp.text.strip()]
            )
            for msg_str in reversed(raw_msgs):
                if not msg_str:
                    continue
                parsed = json.loads(msg_str)
                if isinstance(parsed, dict):
                    return parsed
            return {"jsonrpc": "2.0", "result": {}}


def build_workflow_proxy_routes(
    ctx: GatewayContext,
    *,
    pulse_proxy: PulseReverseProxy | None = None,
    dagu_mcp_transport: httpx.AsyncBaseTransport | None = None,
    default_cloud_caller: bool = False,
) -> list[Route | WebSocketRoute]:
    """Mount Gateway-fronted ``/v1/workflows/*`` plus UI-cookie ``/dagu/*`` and ``/pulse/*``."""
    forwarder = DaguMcpForwarder(ctx.config, transport=dagu_mcp_transport)
    eff_pulse = (
        pulse_proxy
        or getattr(ctx, "pulse_proxy", None)
        or PulseReverseProxy(ctx.config, ctx.ui_auth)
    )

    def _make_workflow_handler(op: str) -> Any:
        tool_name = WORKFLOW_TOOL_MAP[op]

        async def _handler(request: Request) -> JSONResponse:
            try:
                body = await read_json_dict(request, allow_empty=True)
            except ValueError as exc:
                return JSONResponse(
                    {"ok": False, "error": str(exc)},
                    status_code=400,
                    headers=NO_STORE_HEADERS,
                )

            raw_args = body.get("arguments")
            if isinstance(raw_args, Mapping):
                arguments: dict[str, Any] = dict(raw_args)
            else:
                arguments = {
                    k: v
                    for k, v in body.items()
                    if k not in ("ephemeral", "cloud_harness", "caller_llm", "llm")
                }

            if op == "change" and "mode" not in arguments:
                arguments["mode"] = "preview"

            caller_role = str(getattr(request.state, "caller_role", "") or "").strip().lower()
            ephemeral = _is_ephemeral_request(request, body)
            cloud_caller = _is_cloud_caller_request(
                request, body, default_cloud=default_cloud_caller
            )

            denial = evaluate_gateway_workflow_policy(
                op,
                arguments,
                caller_role=caller_role,
                ephemeral=ephemeral,
                cloud_caller=cloud_caller,
            )
            if denial is not None:
                return JSONResponse(
                    {"ok": False, "error": denial},
                    status_code=403,
                    headers=NO_STORE_HEADERS,
                )

            try:
                rpc_resp = await forwarder.call_tool(tool_name, arguments)
            except httpx.HTTPStatusError as exc:
                log.warning("Dagu MCP %s returned HTTP %d", tool_name, exc.response.status_code)
                return JSONResponse(
                    {
                        "ok": False,
                        "error": f"Dagu MCP upstream returned HTTP {exc.response.status_code}",
                    },
                    status_code=502,
                    headers=NO_STORE_HEADERS,
                )
            except httpx.HTTPError as exc:
                log.warning("Dagu MCP %s failed: %s", tool_name, type(exc).__name__)
                return JSONResponse(
                    {
                        "ok": False,
                        "error": f"Dagu MCP upstream unavailable ({type(exc).__name__})",
                    },
                    status_code=503,
                    headers=NO_STORE_HEADERS,
                )
            except ValueError:
                return JSONResponse(
                    {"ok": False, "error": "Invalid JSON response from Dagu MCP upstream"},
                    status_code=502,
                    headers=NO_STORE_HEADERS,
                )

            if "error" in rpc_resp and isinstance(rpc_resp["error"], Mapping):
                err_msg = str(rpc_resp["error"].get("message") or "Dagu MCP error")
                return JSONResponse(
                    {"ok": False, "tool": tool_name, "error": err_msg},
                    status_code=502,
                    headers=NO_STORE_HEADERS,
                )

            result = rpc_resp.get("result")
            is_tool_err = isinstance(result, Mapping) and bool(result.get("isError"))
            if op == "execute" and not is_tool_err and ctx.hitl_bridge is not None:
                wake_fn = getattr(ctx.hitl_bridge, "wake", None)
                if callable(wake_fn):
                    try:
                        wake_fn(delay_seconds=1.0)
                    except TypeError:
                        wake_fn()
            return JSONResponse(
                {
                    "ok": not is_tool_err,
                    "tool": tool_name,
                    "result": result,
                },
                status_code=400 if is_tool_err else 200,
                headers=NO_STORE_HEADERS,
            )

        return _handler

    async def _hitl_wake_handler(request: Request) -> JSONResponse:
        try:
            body = await read_json_dict(request, allow_empty=True)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)},
                status_code=400,
                headers=NO_STORE_HEADERS,
            )
        bridge = ctx.hitl_bridge
        woken = False
        if bridge is not None:
            event_kind = str(body.get("event") or "").strip().lower()
            delay_s = 1.0 if event_kind == "pre_gate" else 0.0
            wake_fn = getattr(bridge, "wake", None)
            if callable(wake_fn):
                try:
                    wake_fn(delay_seconds=delay_s)
                except TypeError:
                    wake_fn()
                woken = True
        return JSONResponse(
            {
                "ok": True,
                "woken": woken,
                "dag_name": body.get("dag_name"),
                "dag_run_id": body.get("dag_run_id"),
                "event": body.get("event"),
            },
            headers=NO_STORE_HEADERS,
        )

    async def _board_wake_handler(request: Request) -> JSONResponse:
        try:
            body = await read_json_dict(request, allow_empty=True)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)},
                status_code=400,
                headers=NO_STORE_HEADERS,
            )
        dispatcher = ctx.board_dispatcher
        woken = False
        if dispatcher is not None:
            event_kind = str(body.get("event") or "").strip().lower()
            wake_fn = getattr(dispatcher, "wake", None)
            if callable(wake_fn):
                wake_fn()
                # handler_on.{exit,success,failure} fires while the finishing DAG still holds its
                # Dagu queue slot; schedule one short post-exit re-check so queued cards dispatch.
                if event_kind in ("exit", "success", "failure"):
                    try:
                        wake_fn(delay_seconds=2.0)
                    except TypeError:
                        pass
                woken = True
        return JSONResponse(
            {
                "ok": True,
                "woken": woken,
                "card_id": body.get("card_id"),
                "dag_name": body.get("dag_name"),
                "dag_run_id": body.get("dag_run_id"),
                "event": body.get("event"),
            },
            headers=NO_STORE_HEADERS,
        )

    async def _dagu_proxy_handler(request: Request) -> Response:
        return await ctx.dagu_proxy.handle(request)

    async def _pulse_proxy_handler(request: Request) -> Response:
        return await eff_pulse.handle(request)

    async def _pulse_ws_handler(websocket: Any) -> None:
        await eff_pulse.handle_websocket(websocket)

    proxy_methods = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
    return [
        Route("/v1/workflows/read", _make_workflow_handler("read"), methods=["POST"]),
        Route("/v1/workflows/change", _make_workflow_handler("change"), methods=["POST"]),
        Route("/v1/workflows/execute", _make_workflow_handler("execute"), methods=["POST"]),
        Route("/v1/workflows/watch", _make_workflow_handler("watch"), methods=["POST"]),
        Route("/internal/workflows/hitl/wake", _hitl_wake_handler, methods=["POST"]),
        Route("/internal/board/wake", _board_wake_handler, methods=["POST"]),
        Route("/dagu", _dagu_proxy_handler, methods=proxy_methods),
        Route("/dagu/{path:path}", _dagu_proxy_handler, methods=proxy_methods),
        Route("/pulse", _pulse_proxy_handler, methods=proxy_methods),
        Route("/pulse/{path:path}", _pulse_proxy_handler, methods=proxy_methods),
        WebSocketRoute("/pulse", _pulse_ws_handler),
        WebSocketRoute("/pulse/{path:path}", _pulse_ws_handler),
    ]


__all__ = [
    "WORKFLOW_TOOL_MAP",
    "DaguMcpForwarder",
    "build_workflow_proxy_routes",
    "evaluate_gateway_workflow_policy",
    "find_cloud_workflow_privacy_violation",
]
