"""Unit tests for Signal polls, spoilers, and peers-mcp Dagu LLM visibility."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from mypai.gateway.channels.signal import parse_signal_envelope
from mypai.gateway.formatting import (
    format_markdown_for_signal,
    format_spoiler_block,
    format_structured_card,
)
from mypai.mcp.peers import _query_running_dagu_llm_calls_async


def test_parse_signal_envelope_poll_vote() -> None:
    owner = "11111111-2222-3333-4444-555555555555"
    payload = {
        "envelope": {
            "sourceUuid": owner,
            "timestamp": 1796500001000,
            "dataMessage": {
                "timestamp": 1796500001000,
                "pollVote": {
                    "targetSentTimestamp": 1796500000000,
                    "optionIndexes": [1],
                },
            },
        }
    }
    ev = parse_signal_envelope(payload, owner_uuid=owner)
    assert ev is not None
    assert ev.event_kind == "poll_vote"
    assert ev.poll_target_ts == 1796500000000
    assert ev.poll_option_indexes == [1]


def test_spoiler_formatting_and_details_conversion() -> None:
    assert format_spoiler_block("secret || detail") == "||secret ¦¦ detail||"
    assert format_spoiler_block("   ") == ""

    md = "Summary line.\n\n<details><summary>Details</summary>Hidden body</details>"
    rendered = format_markdown_for_signal(md)
    assert "**Details**" in rendered
    assert "||Hidden body||" in rendered

    card = format_structured_card(
        title="Digest",
        description="Executive abstract",
        spoiler="Verbose trace here",
        footer="Run 123",
    )
    assert "**Digest**" in card
    assert "||Verbose trace here||" in card
    assert "*Run 123*" in card


@pytest.mark.asyncio
async def test_query_running_dagu_llm_calls_formats_uniform_ids() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/dag-runs":
            return httpx.Response(
                200,
                json={
                    "dagRuns": [
                        {
                            "name": "hybrid-coding",
                            "dagRunId": "run-abc",
                            "statusLabel": "running",
                            "startedAt": "2026-12-06T12:00:00Z",
                        }
                    ]
                },
            )
        if request.url.path == "/api/v1/dag-runs/hybrid-coding/run-abc":
            return httpx.Response(
                200,
                json={
                    "dagRunDetails": {
                        "nodes": [
                            {
                                "statusLabel": "running",
                                "startedAt": "2026-12-06T12:00:05Z",
                                "step": {
                                    "name": "implement_agy",
                                    "script": "ephemeral-agy --mode accept-edits -p hello",
                                },
                            },
                            {
                                "statusLabel": "running",
                                "step": {
                                    "name": "plain_shell",
                                    "script": "echo hi",
                                },
                            },
                        ]
                    }
                },
            )
        return httpx.Response(404)

    calls = await _query_running_dagu_llm_calls_async(
        "http://127.0.0.1:22080",
        username="mypai",
        password="pw",
        transport=httpx.MockTransport(handler),
    )
    assert len(calls) == 1
    item: dict[str, Any] = calls[0]
    assert item["id"] == "dagu:hybrid-coding/run-abc/implement_agy"
    assert item["dag"] == "hybrid-coding"
    assert item["run_id"] == "run-abc"
    assert item["step"] == "implement_agy"
    assert item["harness"] == "agy"


@pytest.mark.asyncio
async def test_principal_mcp_ask_poll_contract() -> None:
    from mypai.mcp.principal import PrincipalGatewayClient, build_server

    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content.decode("utf-8"))
        captured.append({"path": request.url.path, "body": body})
        return httpx.Response(
            200,
            json={
                "id": "PL-12345678",
                "status": "answered",
                "selected_options": ["Option B"],
            },
        )

    client = PrincipalGatewayClient(
        base_url="http://127.0.0.1:22085",
        bearer_token="tok",
        transport=httpx.MockTransport(handler),
    )
    srv = build_server(client)
    res = await srv.call_tool(
        "principal_ask_question",
        {
            "question": "Pick one?",
            "options": ["Option A", "Option B"],
            "default_option": "Option A",
            "ttl_seconds": 60,
        },
    )
    assert res is not None
    assert captured[0]["path"] == "/v1/asks"
    assert captured[0]["body"]["options"] == ["Option A", "Option B"]
    assert captured[0]["body"]["default_option"] == "Option A"
