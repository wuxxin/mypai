"""Hermetic unit tests for Phase 19 advisory `board-stage dedup-ideas`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from mypai.cli.board_stage import main as board_stage_main

REPO_ROOT = Path(__file__).resolve().parents[2]
PROMPTS_ROOT = REPO_ROOT / "omp" / "agent" / "prompts"


def test_board_dedup_ideas_posts_advisory_ask_and_never_auto_merges(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("MYPAI_PROMPTS_DIR", str(PROMPTS_ROOT))

    cards = [
        # Pair 1 (non_private / cloud): very similar -> confirmed duplicate -> ask posted
        {
            "id": "WK-0194f000-0000-7000-8000-000000000001",
            "title": "Add column collapse toggle to Work Board",
            "description": "Allow collapsing each Kanban column independently and persist in localStorage.",
            "status": "ideas",
            "privacy_scope": "non_private",
            "priority": 120,
            "active_dagu_run_id": None,
        },
        {
            "id": "WK-0194f000-0000-7000-8000-000000000002",
            "title": "Collapsible Kanban columns on Board view",
            "description": "Each Work Board lane should collapse to a compact vertical rail.",
            "status": "ideas",
            "privacy_scope": "non_private",
            "priority": 100,
            "active_dagu_run_id": None,
        },
        # Card 3 (non_private): unrelated embedding -> below threshold
        {
            "id": "WK-0194f000-0000-7000-8000-000000000003",
            "title": "Benchmark German Thorsten TTS voices",
            "description": "Compare RTF and WER against Kokoro.",
            "status": "ideas",
            "privacy_scope": "non_private",
            "priority": 90,
            "active_dagu_run_id": None,
        },
        # Card 4 (private_required): identical text to Card 1, but DIFFERENT privacy_scope -> never cross-grouped
        {
            "id": "WK-0194f000-0000-7000-8000-000000000004",
            "title": "Add column collapse toggle to Work Board",
            "description": "Private version touching USER/CONFIG.",
            "status": "ideas",
            "privacy_scope": "private_required",
            "priority": 100,
            "active_dagu_run_id": None,
        },
        # Card 5 (non_private): active Dagu run -> skipped
        {
            "id": "WK-0194f000-0000-7000-8000-000000000005",
            "title": "Add column collapse toggle to Work Board (in flight)",
            "description": "Running intake right now.",
            "status": "ideas",
            "privacy_scope": "non_private",
            "priority": 100,
            "active_dagu_run_id": "run-123",
        },
    ]

    posted_asks: list[dict[str, Any]] = []
    seen_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(f"{request.method} {request.url.path}")
        # Hard invariant: dedup-ideas MUST NEVER call /merge
        assert "/merge" not in request.url.path

        if request.method == "GET" and request.url.path == "/v1/board/cards":
            return httpx.Response(200, json={"cards": cards})

        if request.method == "POST" and request.url.path.endswith("/embeddings"):
            payload = json.loads(request.content)
            assert payload["model"] == "embedding"
            # Expect 3 non_private active-free ideas
            assert len(payload["input"]) == 3
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"index": 0, "embedding": [1.0, 0.0, 0.0]},
                        {"index": 1, "embedding": [0.96, 0.28, 0.0]},  # cos = 0.96 >= 0.84
                        {"index": 2, "embedding": [0.0, 0.0, 1.0]},  # cos = 0.0
                    ]
                },
            )

        if request.method == "POST" and request.url.path.endswith("/chat/completions"):
            payload = json.loads(request.content)
            assert payload["model"] == "tiny"
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "is_duplicate": True,
                                        "confidence": "high",
                                        "recommended_target_id": "WK-0194f000-0000-7000-8000-000000000001",
                                        "reason": "Both cards request independent collapsible Work Board Kanban columns.",
                                    }
                                )
                            }
                        }
                    ]
                },
            )

        if request.method == "POST" and request.url.path == "/v1/asks":
            ask_body = json.loads(request.content)
            posted_asks.append(ask_body)
            return httpx.Response(
                202,
                json={"id": "AK-0194f000-0000-7000-8000-000000000099", "status": "pending"},
            )

        return httpx.Response(404)

    env = {
        "PRINCIPAL_GATEWAY_TOKEN": "gw-tok",
        "PRINCIPAL_GATEWAY_URL": "http://gateway.test",
        "LOCAL_ROUTER_BASE_URL": "http://router.test/v1",
        "MYPAI_PROMPTS_DIR": str(PROMPTS_ROOT),
    }

    with httpx.Client(transport=httpx.MockTransport(_handler)) as http_client:
        rc = board_stage_main(["dedup-ideas", "--json"], env=env, client=http_client)

    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["count"] == 1
    assert out["candidate_pairs_checked"] == 1

    prop = out["proposals"][0]
    assert prop["source_id"] == "WK-0194f000-0000-7000-8000-000000000002"
    assert prop["target_id"] == "WK-0194f000-0000-7000-8000-000000000001"
    assert prop["similarity"] >= 0.84
    assert prop["lane"] == "cloud"
    assert prop["ask_id"] == "AK-0194f000-0000-7000-8000-000000000099"

    assert len(posted_asks) == 1
    ask = posted_asks[0]
    assert ask["source"] == "board:dedup"
    assert ask["urgency"] == "low"
    assert ask["mode"] == "async"
    assert ask["metadata"]["source_id"] == "WK-0194f000-0000-7000-8000-000000000002"
    assert ask["metadata"]["target_id"] == "WK-0194f000-0000-7000-8000-000000000001"
    assert ask["metadata"]["lane"] == "cloud"
    assert ask["metadata"]["similarity"] == prop["similarity"]
    assert ask["metadata"]["reason"] == prop["reason"]


def test_board_dedup_dry_run_and_low_confidence_rejection(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("MYPAI_PROMPTS_DIR", str(PROMPTS_ROOT))

    cards = [
        {
            "id": "WK-0194f000-0000-7000-8000-000000000011",
            "title": "Idea A",
            "description": "First local idea",
            "status": "ideas",
            "privacy_scope": "private_required",
            "priority": 100,
            "active_dagu_run_id": None,
        },
        {
            "id": "WK-0194f000-0000-7000-8000-000000000012",
            "title": "Idea B",
            "description": "Second local idea",
            "status": "ideas",
            "privacy_scope": "private_required",
            "priority": 100,
            "active_dagu_run_id": None,
        },
    ]

    verdict_holder = [
        {
            "is_duplicate": True,
            "confidence": "medium",  # must be rejected (only high confidence proposed)
            "recommended_target_id": "WK-0194f000-0000-7000-8000-000000000011",
            "reason": "Somewhat related",
        },
        {
            "is_duplicate": True,
            "confidence": "high",
            "recommended_target_id": "WK-0194f000-0000-7000-8000-000000000012",
            "reason": "Exact duplicate local idea",
        },
    ]
    posted_asks: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/board/cards":
            return httpx.Response(200, json={"cards": cards})
        if request.method == "POST" and request.url.path.endswith("/embeddings"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"index": 0, "embedding": [1.0, 0.0]},
                        {"index": 1, "embedding": [0.99, 0.14]},
                    ]
                },
            )
        if request.method == "POST" and request.url.path.endswith("/chat/completions"):
            verdict = verdict_holder.pop(0)
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps(verdict)}}]},
            )
        if request.method == "POST" and request.url.path == "/v1/asks":
            posted_asks.append(json.loads(request.content))
            return httpx.Response(202, json={"id": "AK-should-not-happen"})
        return httpx.Response(404)

    env = {
        "PRINCIPAL_GATEWAY_TOKEN": "gw-tok",
        "PRINCIPAL_GATEWAY_URL": "http://gateway.test",
        "LOCAL_ROUTER_BASE_URL": "http://router.test/v1",
        "MYPAI_PROMPTS_DIR": str(PROMPTS_ROOT),
    }

    with httpx.Client(transport=httpx.MockTransport(_handler)) as http_client:
        # 1. Medium confidence rejected -> 0 proposals
        rc1 = board_stage_main(["dedup-ideas"], env=env, client=http_client)
        assert rc1 == 0
        out1 = json.loads(capsys.readouterr().out)
        assert out1["count"] == 0

        # 2. High confidence + --dry-run -> 1 proposal returned, 0 asks posted
        rc2 = board_stage_main(["dedup-ideas", "--dry-run"], env=env, client=http_client)
        assert rc2 == 0
        out2 = json.loads(capsys.readouterr().out)
        assert out2["dry_run"] is True
        assert out2["count"] == 1
        assert out2["proposals"][0]["lane"] == "local"
        assert out2["proposals"][0]["target_id"] == "WK-0194f000-0000-7000-8000-000000000012"
        assert out2["proposals"][0]["ask_id"] is None
        assert posted_asks == []
