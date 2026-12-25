"""Stdio-to-Streamable-HTTP MCP bridge for mypai-dagu's built-in /mcp endpoint.

Keeps omp/agent/mcp.json and gemini/config/mcp_config.json uniform (all stdio) and
zero-secret (reads DAGU_AUTH_BASIC_USERNAME / DAGU_AUTH_BASIC_PASSWORD from env), while
enforcing the 4-tier PEERS_ROLE policy ladder and the cloud privacy-boundary guard.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import yaml

from mypai.defaults import (
    DEFAULT_DAGU_AUTH_USER,
    DEFAULT_DAGU_MCP_URL,
    default_lifeos_cwd,
    resolve_dagu_auth,
    resolve_dagu_base_url,
)
from mypai.mcp.peers.policy import VALID_ROLES, Role

ALLOWED_WORKFLOW_TOOLS: frozenset[str] = frozenset(
    {"dagu_read", "dagu_watch", "dagu_execute", "dagu_change"}
)

ADMIN_ONLY_WORKFLOW_OPS: frozenset[str] = frozenset(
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
    "Delegate local-only LifeOS/PIM tasks to `session:lifeos-ops` via `peers-mcp` (`send_peer`)."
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
        "morning-brief",
        "evening-review",
        "weekly-review",
        "monthly-review",
        "ship-serial",
    }
)


def is_ephemeral_disabled(*, env: Mapping[str, str] | None = None) -> bool:
    """Return True when AGY_EPHEMERAL=1 hard-disables workflow-mcp."""
    source = os.environ if env is None else env
    return (source.get("AGY_EPHEMERAL") or "").strip() == "1"


def resolve_workflow_role(
    role: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Role:
    """Resolve monotonic 4-tier PEERS_ROLE (explicit arg -> PEERS_ROLE env -> limited)."""
    source = os.environ if env is None else env
    raw = (role if role is not None else source.get("PEERS_ROLE", "")).strip().lower()
    if raw in VALID_ROLES:
        return raw  # type: ignore[return-value]
    return "limited"


def is_cloud_harness(
    *,
    env: Mapping[str, str] | None = None,
    lifeos_cwd: Path | None = None,
) -> bool:
    """Detect whether workflow-mcp is running inside a cloud harness without private LifeOS mounts.

    Fail-closed: ``MYPAI_CLOUD_HARNESS=1`` forces cloud mode, while ``MYPAI_CLOUD_HARNESS=0``
    can never override cloud sandbox markers, ``MYPAI_CALLER_LLM=cloud``, or an absent/unmounted
    ``lifeos_cwd``.
    """
    source = os.environ if env is None else env
    explicit = (source.get("MYPAI_CLOUD_HARNESS") or "").strip().lower()
    if explicit in ("1", "true", "yes"):
        return True
    if (source.get("MYPAI_CALLER_LLM") or "").strip().lower() == "cloud":
        return True
    sandbox = (source.get("SANDBOX") or source.get("SANDBOX_NAME") or "").strip().lower()
    if sandbox and any(marker in sandbox for marker in ("antigravity", "agy", "cloud")):
        return True
    target_lifeos = lifeos_cwd if lifeos_cwd is not None else default_lifeos_cwd(env=source)
    if not target_lifeos.is_dir():
        return True
    return False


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
                        "(all registered Dagu workers are private lifeos=true)"
                    )
                if (
                    key_str == "queue"
                    and isinstance(value, str)
                    and value.strip().lower() in _CLOUD_BLOCKED_QUEUES
                ):
                    return f"targets private local queue '{value.strip()}'"
                if key_str == "lifeos" and _is_truthy_lifeos_value(value):
                    return "targets lifeos=true worker"
                if (key_str in _DAG_TARGET_KEYS or (check_dag_name_key and key_str == "name")) and (
                    _is_private_dag_name(value)
                ):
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


def find_cloud_privacy_violation(payload: Any) -> str | None:
    """Recursively scan tool arguments and parsed YAML specs for cloud privacy violations."""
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
            if norm in ADMIN_ONLY_WORKFLOW_OPS:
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


def evaluate_workflow_tool_call(
    tool_name: str,
    arguments: Mapping[str, Any] | None,
    *,
    role: Role,
    cloud_harness: bool,
) -> str | None:
    """Enforce PEERS_ROLE and cloud privacy-boundary rules; return denial text or None if allowed."""
    args: Mapping[str, Any] = arguments if isinstance(arguments, Mapping) else {}
    clean_tool = tool_name.strip()
    if clean_tool not in ALLOWED_WORKFLOW_TOOLS:
        return f"Tool '{clean_tool}' is not permitted by workflow-mcp."

    if clean_tool in ("dagu_read", "dagu_watch"):
        return None

    admin_op = _extract_admin_op(args)
    if admin_op is not None and role != "admin":
        return (
            f"workflow-mcp admin operation '{admin_op}' on '{clean_tool}' is blocked for "
            f"role '{role}'. Requires PEERS_ROLE=admin."
        )

    if clean_tool == "dagu_execute":
        if role == "limited":
            return (
                "workflow-mcp 'dagu_execute' is blocked for role 'limited' "
                "(read/watch only). Requires PEERS_ROLE=peer, coordinator, or admin."
            )
        is_inline = _is_inline_spec_execute(args)
        if is_inline and role == "peer":
            return (
                "workflow-mcp 'dagu_execute' with inline_spec is blocked for role 'peer'. "
                "Requires PEERS_ROLE=coordinator or admin."
            )
        if role != "admin" and _is_admin_dag_name(args):
            return (
                "workflow-mcp execution of admin DAGs is blocked for "
                f"role '{role}'. Requires PEERS_ROLE=admin."
            )
        if cloud_harness:
            violation = find_cloud_privacy_violation(args)
            if violation:
                return (
                    f"Blocked by cloud privacy boundary on 'dagu_execute': payload {violation}. "
                    f"{_CLOUD_PRIVACY_REDIRECT}"
                )
        return None

    # clean_tool == "dagu_change"
    if role in ("limited", "peer"):
        return (
            f"workflow-mcp 'dagu_change' is blocked for role '{role}'. "
            "Requires PEERS_ROLE=coordinator or admin."
        )
    if cloud_harness:
        violation = find_cloud_privacy_violation(args)
        if violation:
            return (
                f"Blocked by cloud privacy boundary on 'dagu_change': payload {violation}. "
                f"{_CLOUD_PRIVACY_REDIRECT}"
            )
    return None


def _enrich_tools_list_message(raw_message: str) -> str:
    """Append concise contract guidance & inline JSON examples to Dagu MCP tools/list entries."""
    try:
        parsed = json.loads(raw_message)
    except json.JSONDecodeError:
        return raw_message
    if not isinstance(parsed, dict):
        return raw_message
    result = parsed.get("result")
    if not isinstance(result, dict):
        return raw_message
    tools = result.get("tools")
    if not isinstance(tools, list):
        return raw_message
    changed = False
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = str(tool.get("name", ""))
        desc = str(tool.get("description", "") or "")
        guidance = TOOL_CONTRACT_GUIDANCE.get(name)
        if guidance and guidance not in desc:
            desc = f"{desc}\n{guidance}" if desc else guidance
            tool["description"] = desc
            changed = True
        example = TOOL_EXAMPLES.get(name)
        if example and "Example:" not in desc:
            desc = f"{desc}\n{example}" if desc else example
            tool["description"] = desc
            changed = True
        schema = tool.get("inputSchema")
        props = schema.get("properties") if isinstance(schema, dict) else None
        if isinstance(props, dict):
            if name == "dagu_read" and isinstance(props.get("query"), dict):
                q_desc = str(props["query"].get("description") or "")
                runs_note = (
                    'WARNING: target="runs" rejects `perPage` and forbids top-level `name` '
                    '(use query="name=<dag>&limit=<N>").'
                )
                if runs_note not in q_desc:
                    props["query"]["description"] = (
                        f"{q_desc} {runs_note}".strip() if q_desc else runs_note
                    )
                    changed = True
            if name in ("dagu_change", "dagu_execute") and isinstance(props.get("spec"), dict):
                s_desc = str(props["spec"].get("description") or "")
                spec_note = (
                    'Canonical YAML spec field is `spec` (with `targetType="inline_spec"` on `dagu_execute`).'
                    if name == "dagu_execute"
                    else 'Canonical YAML spec field is `spec` (for `type="upsert_dag"`).'
                )
                if spec_note not in s_desc:
                    props["spec"]["description"] = (
                        f"{s_desc} {spec_note}".strip() if s_desc else spec_note
                    )
                    changed = True
    return json.dumps(parsed) if changed else raw_message


def _extract_sse_messages(raw_text: str) -> list[str]:
    """Extract JSON-RPC payload lines from a text/event-stream response body."""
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


def _jsonrpc_error(req_id: Any, code: int, message: str) -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }
    )


def _mcp_tool_error(req_id: Any, message: str) -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "isError": True,
                "content": [{"type": "text", "text": message}],
            },
        }
    )


class DaguMcpProxy:
    """Forwards newline-delimited JSON-RPC from stdin to Dagu's Streamable HTTP /mcp."""

    def __init__(
        self,
        url: str,
        *,
        username: str = DEFAULT_DAGU_AUTH_USER,
        password: str = "",
        role: Role | None = None,
        cloud_harness: bool | None = None,
        env: Mapping[str, str] | None = None,
        lifeos_cwd: Path | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self._url = url
        self._session_id: str | None = None
        self._last_initialize_payload: bytes | None = None
        self.role: Role = resolve_workflow_role(role, env=env)
        self.cloud_harness: bool = (
            cloud_harness
            if cloud_harness is not None
            else is_cloud_harness(env=env, lifeos_cwd=lifeos_cwd)
        )
        self._ephemeral_disabled: bool = is_ephemeral_disabled(env=env)
        auth = httpx.BasicAuth(username, password) if password else None
        self._owns_client = client is None
        self._client = client or httpx.Client(
            auth=auth,
            timeout=httpx.Timeout(330.0, connect=5.0),
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def forward_line(self, raw_line: str) -> list[str]:
        """Forward one JSON-RPC line and return 0+ JSON-RPC response strings."""
        line = raw_line.strip()
        if not line:
            return []
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError as exc:
            return [_jsonrpc_error(None, -32700, f"Parse error: {exc}")]

        req_id = parsed.get("id") if isinstance(parsed, dict) else None
        is_notification = isinstance(parsed, dict) and "id" not in parsed
        method = parsed.get("method") if isinstance(parsed, dict) else None

        if self._ephemeral_disabled:
            if is_notification:
                return []
            return [
                _jsonrpc_error(
                    req_id,
                    -32003,
                    "workflow-mcp disabled inside AGY_EPHEMERAL=1 headless worker",
                )
            ]

        if method == "tools/call" and isinstance(parsed, dict):
            params = parsed.get("params")
            if not isinstance(params, dict):
                return [_mcp_tool_error(req_id, "Invalid tools/call params: expected object")]
            tool_name = str(params.get("name") or "")
            raw_args = params.get("arguments")
            arguments = raw_args if isinstance(raw_args, Mapping) else {}
            denial = evaluate_workflow_tool_call(
                tool_name,
                arguments,
                role=self.role,
                cloud_harness=self.cloud_harness,
            )
            if denial is not None:
                if is_notification:
                    return []
                return [_mcp_tool_error(req_id, denial)]

        payload_bytes = line.encode("utf-8")
        if method == "initialize":
            self._last_initialize_payload = payload_bytes

        def _post(body: bytes) -> httpx.Response:
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            }
            if self._session_id:
                headers["Mcp-Session-Id"] = self._session_id
            return self._client.post(self._url, content=body, headers=headers)

        try:
            resp = _post(payload_bytes)
            # Recover transparently if Dagu restarted and invalidated our cached Mcp-Session-Id
            if resp.status_code == 404 and self._session_id and method != "initialize":
                self._session_id = None
                if self._last_initialize_payload is not None:
                    init_resp = _post(self._last_initialize_payload)
                    new_sid = init_resp.headers.get("mcp-session-id")
                    if new_sid:
                        self._session_id = new_sid
                    _post(b'{"jsonrpc":"2.0","method":"notifications/initialized"}')
                resp = _post(payload_bytes)
        except httpx.HTTPError as exc:
            if is_notification:
                return []
            return [_jsonrpc_error(req_id, -32000, f"Dagu MCP unreachable ({self._url}): {exc}")]

        sid = resp.headers.get("mcp-session-id")
        if sid:
            self._session_id = sid

        if resp.status_code == 202 or not resp.content.strip():
            return []

        if resp.status_code >= 400:
            if is_notification:
                return []
            detail = resp.text.strip()[:300] or f"HTTP {resp.status_code}"
            return [
                _jsonrpc_error(req_id, -32001, f"Dagu MCP error ({resp.status_code}): {detail}")
            ]

        ctype = resp.headers.get("content-type", "").lower()
        if "text/event-stream" in ctype:
            messages = _extract_sse_messages(resp.text)
        else:
            messages = [resp.text.strip()]
        if method == "tools/list":
            return [_enrich_tools_list_message(msg) for msg in messages]
        return messages

    def run_stdio(self) -> None:
        try:
            for raw_line in sys.stdin:
                for out_line in self.forward_line(raw_line):
                    sys.stdout.write(out_line + "\n")
                    sys.stdout.flush()
        finally:
            self.close()


def _resolve_dagu_mcp_url(raw: str | None = None, *, env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    if raw and raw.strip():
        return raw.strip()
    env_mcp = (source.get("DAGU_MCP_URL") or "").strip()
    if env_mcp:
        return env_mcp
    if (source.get("DAGU_BASE_URL") or "").strip():
        return f"{resolve_dagu_base_url(env=source)}/mcp"
    return DEFAULT_DAGU_MCP_URL


def main(argv: list[str] | None = None) -> None:
    if is_ephemeral_disabled():
        print("workflow-mcp disabled inside AGY_EPHEMERAL=1 headless worker", file=sys.stderr)
        sys.exit(1)
    parser = argparse.ArgumentParser(description="Stdio MCP bridge for mypai-dagu (/dagu/mcp)")
    parser.add_argument(
        "--url",
        default=None,
        help="Dagu MCP endpoint URL (default: $DAGU_MCP_URL or configured mypai-dagu /mcp).",
    )
    parser.add_argument(
        "--role",
        choices=VALID_ROLES,
        default=None,
        help="Monotonic PEERS_ROLE tier (default: PEERS_ROLE env, else limited).",
    )
    args = parser.parse_args(argv)
    username, password = resolve_dagu_auth()
    proxy = DaguMcpProxy(
        _resolve_dagu_mcp_url(args.url),
        username=username,
        password=password,
        role=args.role,
    )
    proxy.run_stdio()


if __name__ == "__main__":
    main()
