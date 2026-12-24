"""Unit tests for omp 19.8.6 RPC approval dialog metadata (toolCallId/parentToolCallId/planFilePath) and config hygiene."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from mypai.gateway.chat_forms import ChatRpcFormBridge
from mypai.gateway.config import GatewayConfig, NamedSessionConfig

REPO_ROOT = Path(__file__).resolve().parents[2]


class _StubRpc:
    def __init__(self, *, session_id: str = "sid-1", session_title: str = "Chat") -> None:
        self.session_id = session_id
        self.session_title = session_title
        self.sent: list[dict[str, Any]] = []

    async def send_rpc(self, payload: dict[str, Any]) -> None:
        self.sent.append(payload)


@pytest.mark.asyncio
async def test_approval_select_propagates_tool_call_ids_and_plan_path() -> None:
    rpc = _StubRpc(session_id="sid-omp-1986", session_title="LifeOS Chat")
    routed: list[dict[str, Any]] = []
    bg_tasks: list[asyncio.Task[Any]] = []

    class _FakeRouting:
        async def route_approval(self, **kwargs: Any) -> dict[str, Any]:
            routed.append(kwargs)
            return {"id": "AP-1", "status": "approved"}

    bridge = ChatRpcFormBridge(
        config=GatewayConfig(),
        session_config=NamedSessionConfig(name="principal-chat", kind="chat"),
        rpc=cast(Any, rpc),
        on_cancel_typing=lambda: None,
        spawn_bg=lambda coro: bg_tasks.append(asyncio.create_task(coro)),
    )
    bridge.set_routing_engine(cast(Any, _FakeRouting()))

    bridge.dispatch(
        {
            "type": "extension_ui_request",
            "id": "ui-1",
            "method": "select",
            "approval": True,
            "title": "Approve nested bash tool call?",
            "options": ["Allow once", "Deny"],
            "toolCallId": "tc-inner-42",
            "parentToolCallId": "tc-eval-7",
            "planFilePath": "/tmp/plan.md",
            "timeout": 45_000,
        }
    )
    bridge.dispatch(
        {
            "type": "extension_ui_request",
            "id": "ui-2",
            "method": "select",
            "approval": True,
            "title": "Simple approval without tool call IDs",
            "options": ["Allow once", "Deny"],
            "toolCallId": "   ",
        }
    )
    await asyncio.sleep(0.05)

    assert len(routed) == 2
    meta1 = routed[0]["metadata"]
    assert meta1["tool_call_id"] == "tc-inner-42"
    assert meta1["parent_tool_call_id"] == "tc-eval-7"
    assert meta1["plan_file_path"] == "/tmp/plan.md"
    assert "Plan: /tmp/plan.md" in routed[0]["summary"]
    assert routed[0]["ttl_seconds"] == 45

    meta2 = routed[1]["metadata"]
    assert "tool_call_id" not in meta2
    assert "parent_tool_call_id" not in meta2
    assert "plan_file_path" not in meta2

    assert rpc.sent == [
        {"type": "extension_ui_response", "id": "ui-1", "value": "Allow once"},
        {"type": "extension_ui_response", "id": "ui-2", "value": "Allow once"},
    ]


def test_omp_agent_config_and_shared_mcp_env_keying() -> None:
    """Verify omp 19.8.6 modelRoleStorage: session and shared stdio MCP caller isolation."""
    cfg = yaml.safe_load((REPO_ROOT / "omp" / "agent" / "config.yml").read_text(encoding="utf-8"))
    assert cfg.get("modelRoleStorage") == "session"
    assert (cfg.get("task") or {}).get("capEffortAtParent") is False
    assert (cfg.get("mcp") or {}).get("shared") is True

    mcp = json.loads((REPO_ROOT / "omp" / "agent" / "mcp.json").read_text(encoding="utf-8"))
    servers = mcp["mcpServers"]
    assert servers["peers"]["env"]["PEERS_ROLE"] == "${PEERS_ROLE:-limited}"
    assert servers["peers"]["env"]["MYPAI_CALLER_SOURCE"] == "${MYPAI_CALLER_SOURCE:-}"
    assert servers["peers"]["env"]["MYPAI_SESSION_ID"] == "${MYPAI_SESSION_ID:-}"
    assert servers["principal"]["env"]["PEERS_ROLE"] == "${PEERS_ROLE:-limited}"
    assert servers["principal"]["env"]["MYPAI_CALLER_SOURCE"] == "${MYPAI_CALLER_SOURCE:-}"
    assert servers["principal"]["env"]["MYPAI_SESSION_ID"] == "${MYPAI_SESSION_ID:-}"
    assert servers["workflow"]["env"]["PEERS_ROLE"] == "${PEERS_ROLE:-limited}"
    # Stateless media server stays un-keyed per session so it remains shared across concurrent sessions
    assert "env" not in servers["local-tools"]
