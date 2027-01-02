"""Unit tests for bin/lifeos-signal-harvest (src/mypai/cli/signal_harvest.py)."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from mypai.cli import signal_harvest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_executable(path: Path, script: str) -> Path:
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


def test_signal_harvest_filters_telemetry_caps_at_3_and_posts_cards(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 17, 3, 0, 0, tzinfo=timezone.utc)
    posted: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer tok-harvest"
        if request.method == "GET" and request.url.path == "/v1/overview":
            return httpx.Response(
                200,
                json={
                    "events": [
                        {
                            "created_at": "2026-12-16T18:00:00Z",
                            "event_type": "approval_decided",
                            "source": "gateway",
                            "summary": "Principal approved nightly backup",
                        },
                        {
                            "created_at": "2026-12-16T19:00:00Z",
                            "event_type": "principal_turn_telemetry",
                            "source": "llm-call",
                            "summary": "Ephemeral turn noise that MUST be excluded",
                        },
                        {
                            "created_at": "2026-12-16T20:00:00Z",
                            "event_type": "telemetry_upsert",
                            "source": "telemetry",
                            "summary": "More telemetry noise",
                        },
                        {
                            "created_at": "2026-12-10T10:00:00Z",
                            "event_type": "approval_decided",
                            "source": "gateway",
                            "summary": "Old event outside 24h window",
                        },
                    ],
                    "oneoffs": [{"call_id": "CL-noise", "runner": "llm-call"}],
                },
            )
        if request.method == "GET" and request.url.path == "/v1/board/cards":
            status = request.url.params["status"]
            if status == "done":
                return httpx.Response(
                    200,
                    json={
                        "cards": [
                            {
                                "id": "WK-01945a2b-1111-7aaa-8bbb-00000011affe",
                                "short_id": "WK-affe",
                                "title": "Shipped Dagu cron worker",
                                "privacy_scope": "private_required",
                                "status": "done",
                                "updated_at": "2026-12-16T21:00:00Z",
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"cards": []})
        if request.method == "POST" and request.url.path == "/v1/board/cards":
            body = json.loads(request.content.decode("utf-8"))
            posted.append(body)
            return httpx.Response(201, json={"card": body})
        return httpx.Response(500, json={"error": f"unexpected {request.method} {request.url}"})

    # Fake llm-call returning 5 ideas including a duplicate slug and priority > 199
    fake_llm = _make_executable(
        tmp_path / "fake-llm-call",
        "#!/usr/bin/env bash\n"
        "cat >/dev/null\n"
        'printf \'%s\\n\' \'{"parsed":{"ideas":['
        '{"slug":"Backup Audit!","title":"Audit nightly backups","description":"Verify backup restore","priority":250},'
        '{"slug":"backup-audit","title":"Duplicate slug should drop","description":"Dup","priority":100},'
        '{"slug":"cron-health","title":"Check cron alerts","description":"Review cron alert thresholds","priority":120},'
        '{"slug":"memory-prune","title":"Prune stale notes","description":"Archive old notes","priority":90},'
        '{"slug":"fourth-idea","title":"Should be capped out","description":"Over limit of 3","priority":80}'
        "]}}'\n",
    )

    lifeos_cwd = tmp_path / "lifeos"
    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        res = signal_harvest.run_harvest(
            gateway_url="http://127.0.0.1:22085",
            token="tok-harvest",
            lifeos_cwd=lifeos_cwd,
            date_str="2026-12-17",
            hours=24,
            max_ideas=3,
            dry_run=False,
            now_utc=now,
            env={"MYPAI_LLM_CALL_BIN": str(fake_llm)},
            client=client,
        )
    finally:
        client.close()

    digest_path = lifeos_cwd / "USER" / "MEMORY" / "HARVEST" / "2026-12-17.md"
    assert digest_path.is_file()
    digest_text = digest_path.read_text(encoding="utf-8")
    assert "Principal approved nightly backup" in digest_text
    assert "Shipped Dagu cron worker" in digest_text
    assert "Ephemeral turn noise" not in digest_text
    assert "More telemetry noise" not in digest_text
    assert "Old event outside 24h window" not in digest_text
    assert "## Open Ideas Backlog (Active)" in digest_text
    assert "## Recently Dismissed / Rejected Ideas (Negative Signal)" in digest_text
    assert "## Stale / Potentially Invalid Open Ideas (Advisory)" not in digest_text

    assert res["events_count"] == 1
    assert res["done_cards_count"] == 1
    assert res["open_ideas_count"] == 0
    assert res["dismissed_cards_count"] == 0
    assert res["stale_ideas"] == []
    assert len(res["proposed_cards"]) == 3
    assert len(posted) == 3

    keys = [c["idempotency_key"] for c in posted]
    assert keys == [
        "harvest:2026-12-17:backup-audit",
        "harvest:2026-12-17:cron-health",
        "harvest:2026-12-17:memory-prune",
    ]
    for card in posted:
        assert card["source"] == "lifeos"
        assert card["privacy_scope"] == "private_required"
        assert "lane" not in card and "runner" not in card
        assert card["status"] == "ideas"
        assert card["priority"] <= 199


def test_signal_harvest_dry_run_skips_post_and_empty_window_skips_llm(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    posted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/overview":
            return httpx.Response(
                200,
                json={
                    "events": [
                        {
                            "created_at": datetime.now(timezone.utc).isoformat(),
                            "event_type": "inform_created",
                            "source": "gateway",
                            "summary": "Test event",
                        }
                    ]
                },
            )
        if request.method == "GET" and request.url.path == "/v1/board/cards":
            return httpx.Response(200, json={"cards": []})
        if request.method == "POST":
            posted.append(request.url.path)
            return httpx.Response(201, json={})
        return httpx.Response(404)

    fake_llm = _make_executable(
        tmp_path / "fake-llm",
        "#!/usr/bin/env bash\n"
        "cat >/dev/null\n"
        'printf \'%s\\n\' \'{"parsed":{"ideas":[{"slug":"dry-idea","title":"Dry run idea","description":"Do not post"}]}}\'\n',
    )
    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        rc = signal_harvest.main(
            [
                "--lifeos-cwd",
                str(tmp_path / "lifeos"),
                "--date",
                "2026-12-17",
                "--dry-run",
                "--json",
            ],
            env={"MYPAI_GATEWAY_TOKEN": "tok", "MYPAI_LLM_CALL_BIN": str(fake_llm)},
            client=client,
        )
    finally:
        client.close()

    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True
    assert len(out["proposed_cards"]) == 1
    assert out["created_cards"] == []
    assert posted == []

    # Empty window must NOT invoke llm-call
    def empty_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/overview":
            return httpx.Response(200, json={"events": []})
        return httpx.Response(200, json={"cards": []})

    fail_llm = _make_executable(tmp_path / "fail-llm", "#!/usr/bin/env bash\nexit 99\n")
    client2 = httpx.Client(transport=httpx.MockTransport(empty_handler))
    try:
        res_empty = signal_harvest.run_harvest(
            gateway_url="http://127.0.0.1:22085",
            token="tok",
            lifeos_cwd=tmp_path / "lifeos2",
            date_str="2026-12-17",
            env={"MYPAI_LLM_CALL_BIN": str(fail_llm)},
            client=client2,
        )
    finally:
        client2.close()
    assert res_empty["proposed_cards"] == []


def test_bin_lifeos_signal_harvest_launcher_help() -> None:
    proc = subprocess.run(
        [str(REPO_ROOT / "bin" / "mypai"), "lifeos", "harvest", "--help"],
        env={**os.environ, "XDG_DATA_HOME": "/tmp/mypai-nonexistent-xdg"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--dry-run" in proc.stdout
    assert "--max-ideas" in proc.stdout
    assert "--hours" in proc.stdout


def test_harvest_ideas_schema_includes_stale_ideas_contract() -> None:
    props = signal_harvest.HARVEST_IDEAS_SCHEMA["properties"]
    assert "stale_ideas" in props
    stale_schema = props["stale_ideas"]
    assert stale_schema["type"] == "array"
    assert stale_schema["maxItems"] == 10
    item_schema = stale_schema["items"]
    assert item_schema["required"] == ["card_id", "reason"]
    assert item_schema["additionalProperties"] is False
    assert item_schema["properties"]["card_id"] == {"type": "string"}
    assert item_schema["properties"]["reason"] == {"type": "string", "maxLength": 400}


def test_negative_signal_open_dedup_advisory_stale_and_zero_mutations(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 21, 3, 0, 0, tzinfo=timezone.utc)
    seen_requests: list[tuple[str, str, dict[str, str]]] = []
    posted: list[dict[str, Any]] = []
    prompt_capture = tmp_path / "captured-prompt.txt"

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((request.method, request.url.path, dict(request.url.params)))
        if request.method == "GET" and request.url.path == "/v1/overview":
            return httpx.Response(
                200,
                json={
                    "events": [
                        {
                            "created_at": "2026-12-20T18:00:00Z",
                            "event_type": "board_shipped",
                            "source": "board",
                            "summary": "Shipped unified Dagu cron watchdog",
                        }
                    ]
                },
            )
        if request.method == "GET" and request.url.path == "/v1/board/cards":
            status = request.url.params.get("status")
            if status == "done":
                return httpx.Response(
                    200,
                    json={
                        "cards": [
                            {
                                "id": "WK-01945a2b-1111-7aaa-8bbb-000000110001",
                                "short_id": "WK-0001",
                                "title": "Unified Dagu cron watchdog",
                                "privacy_scope": "private_required",
                                "status": "done",
                                "updated_at": "2026-12-20T20:00:00Z",
                            }
                        ]
                    },
                )
            if status == "ideas":
                assert request.url.params.get("limit") == "50"
                return httpx.Response(
                    200,
                    json={
                        "cards": [
                            {
                                "id": "WK-01945a2b-1111-7aaa-8bbb-000000111111",
                                "short_id": "WK-1111",
                                "title": "Add Dagu cron watchdog alert",
                                "status": "ideas",
                                "source": "lifeos",
                                "created_at": "2026-12-16T03:00:00Z",
                            },
                            {
                                "id": "WK-01945a2b-1111-7aaa-8bbb-000000112222",
                                "short_id": "WK-2222",
                                "title": "Audit Signal retry backoff",
                                "status": "ideas",
                                "source": "principal",
                                "idempotency_key": "harvest:2026-12-21:signal-retry-key",
                                "created_at": "2026-12-21T00:00:00Z",
                            },
                        ]
                    },
                )
            if status == "cancelled":
                assert request.url.params.get("limit") == "30"
                return httpx.Response(
                    200,
                    json={
                        "cards": [
                            {
                                "id": "WK-01945a2b-1111-7aaa-8bbb-000000119999",
                                "short_id": "WK-9999",
                                "title": "Auto-restart router hourly",
                                "source": "lifeos",
                                "status": "cancelled",
                                "reason": "Too noisy during active calls",
                                "updated_at": "2026-12-10T12:00:00Z",
                            },
                            {
                                "id": "WK-01945a2b-1111-7aaa-8bbb-000000118888",
                                "short_id": "WK-8888",
                                "title": "Ancient cancelled idea outside 30d",
                                "source": "lifeos",
                                "status": "cancelled",
                                "reason": "Old rejection",
                                "updated_at": "2026-10-01T12:00:00Z",
                            },
                        ]
                    },
                )
            if status == "archived":
                assert request.url.params.get("limit") == "20"
                return httpx.Response(
                    200,
                    json={
                        "cards": [
                            {
                                "id": "WK-01945a2b-1111-7aaa-8bbb-000000117777",
                                "short_id": "WK-7777",
                                "title": "Mirror calendar to plain text",
                                "source": "principal",
                                "status": "archived",
                                "metadata": {"notes": "Replaced by PIM MCP"},
                                "updated_at": "2026-12-15T09:00:00Z",
                            }
                        ]
                    },
                )
        if request.method == "POST" and request.url.path == "/v1/board/cards":
            body = json.loads(request.content.decode("utf-8"))
            posted.append(body)
            return httpx.Response(201, json={"card": body})
        return httpx.Response(500, json={"error": f"unexpected {request.method} {request.url}"})

    # Fake LLM attempts to duplicate an open idea by title, an open idea by idempotency_key,
    # and a cancelled card by title, plus one genuinely novel idea and 1 advisory stale idea.
    llm_payload = {
        "parsed": {
            "ideas": [
                {
                    "slug": "dagu-cron-watchdog-dup",
                    "title": "  add dagu cron watchdog alert ",
                    "description": "Duplicate of open WK-1111",
                    "priority": 100,
                },
                {
                    "slug": "signal-retry-key",
                    "title": "Different title same idem key",
                    "description": "Duplicate idempotency_key of WK-2222",
                    "priority": 100,
                },
                {
                    "slug": "router-restart-dup",
                    "title": "Auto-restart router hourly",
                    "description": "Repeats dismissed WK-9999",
                    "priority": 100,
                },
                {
                    "slug": "dagu-alert-smoke",
                    "title": "Add Dagu watchdog failure smoke test",
                    "description": "Verify failure alert formatting after cron watchdog rollout.",
                    "priority": 110,
                },
            ],
            "stale_ideas": [
                {
                    "card_id": "WK-1111",
                    "reason": "Superseded by completed WK-0001 (Unified Dagu cron watchdog).",
                },
                {
                    "card_id": "WK-1111",
                    "reason": "Duplicate stale entry should drop",
                },
            ],
        }
    }
    fake_llm = _make_executable(
        tmp_path / "fake-llm",
        "#!/usr/bin/env bash\n"
        f'cat > "{prompt_capture}"\n'
        f"printf '%s\\n' '{json.dumps(llm_payload)}'\n",
    )

    lifeos_cwd = tmp_path / "lifeos"
    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        res = signal_harvest.run_harvest(
            gateway_url="http://127.0.0.1:22085",
            token="tok-harvest",
            lifeos_cwd=lifeos_cwd,
            date_str="2026-12-21",
            hours=24,
            max_ideas=3,
            dry_run=False,
            now_utc=now,
            env={"MYPAI_LLM_CALL_BIN": str(fake_llm)},
            client=client,
        )
    finally:
        client.close()

    digest_text = Path(res["digest_path"]).read_text(encoding="utf-8")
    assert "## Open Ideas Backlog (Active)" in digest_text
    assert "`WK-1111` (5d) Add Dagu cron watchdog alert" in digest_text
    assert "`WK-2222` (3h) Audit Signal retry backoff" in digest_text

    assert "## Recently Dismissed / Rejected Ideas (Negative Signal)" in digest_text
    assert (
        "`WK-9999` [cancelled, source=lifeos] Auto-restart router hourly "
        "— Reason/Notes: Too noisy during active calls"
    ) in digest_text
    assert (
        "`WK-7777` [archived, source=principal] Mirror calendar to plain text "
        "— Reason/Notes: Replaced by PIM MCP"
    ) in digest_text
    assert "Ancient cancelled idea outside 30d" not in digest_text

    assert "## Stale / Potentially Invalid Open Ideas (Advisory)" in digest_text
    assert (
        "`WK-1111` (Add Dagu cron watchdog alert): "
        "Superseded by completed WK-0001 (Unified Dagu cron watchdog)."
    ) in digest_text

    prompt_text = prompt_capture.read_text(encoding="utf-8")
    assert "Open Ideas Backlog (Active)" in prompt_text
    assert "Recently Dismissed / Rejected Ideas (Negative Signal)" in prompt_text
    assert "stale_ideas" in prompt_text

    assert res["open_ideas_count"] == 2
    assert res["dismissed_cards_count"] == 2
    assert len(res["proposed_cards"]) == 1
    assert res["proposed_cards"][0]["slug"] == "dagu-alert-smoke"
    assert res["stale_ideas"] == [
        {
            "card_id": "WK-1111",
            "reason": "Superseded by completed WK-0001 (Unified Dagu cron watchdog).",
        }
    ]

    # Zero mutation of existing cards: only GETs and a single POST for the 1 novel idea
    assert len(posted) == 1
    assert posted[0]["title"] == "Add Dagu watchdog failure smoke test"
    non_get_requests = [(m, p) for (m, p, _) in seen_requests if m != "GET"]
    assert non_get_requests == [("POST", "/v1/board/cards")]


def test_graceful_unavailable_and_empty_backlog_endpoints(tmp_path: Path) -> None:
    now = datetime(2026, 12, 21, 3, 0, 0, tzinfo=timezone.utc)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/overview":
            return httpx.Response(
                200,
                json={
                    "events": [
                        {
                            "created_at": "2026-12-20T22:00:00Z",
                            "event_type": "inform_created",
                            "source": "gateway",
                            "summary": "Disk scrub completed",
                        }
                    ]
                },
            )
        if request.method == "GET" and request.url.path == "/v1/board/cards":
            status = request.url.params.get("status")
            if status == "done":
                return httpx.Response(200, json={"cards": []})
            if status == "ideas":
                return httpx.Response(404, json={"error": "not available"})
            if status == "cancelled":
                return httpx.Response(503, json={"error": "board disabled"})
            if status == "archived":
                return httpx.Response(422, json={"error": "unsupported status"})
        return httpx.Response(500)

    fake_llm = _make_executable(
        tmp_path / "fake-llm",
        "#!/usr/bin/env bash\n"
        "cat >/dev/null\n"
        'printf \'%s\\n\' \'{"parsed":{"ideas":[],"stale_ideas":[]}}\'\n',
    )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        res = signal_harvest.run_harvest(
            gateway_url="http://127.0.0.1:22085",
            token="tok",
            lifeos_cwd=tmp_path / "lifeos",
            date_str="2026-12-21",
            hours=48,
            max_ideas=2,
            dry_run=True,
            now_utc=now,
            env={"MYPAI_LLM_CALL_BIN": str(fake_llm)},
            client=client,
        )
    finally:
        client.close()

    digest_text = Path(res["digest_path"]).read_text(encoding="utf-8")
    assert "## Open Ideas Backlog (Active)" in digest_text
    assert "_None currently open._" in digest_text
    assert "## Recently Dismissed / Rejected Ideas (Negative Signal)" in digest_text
    assert "_None in recent window._" in digest_text
    assert "## Stale / Potentially Invalid Open Ideas (Advisory)" not in digest_text
    assert res["open_ideas_count"] == 0
    assert res["dismissed_cards_count"] == 0
    assert res["proposed_cards"] == []
    assert res["stale_ideas"] == []


def test_auxiliary_http_error_degrades_gracefully(tmp_path: Path) -> None:
    now = datetime(2026, 12, 21, 3, 0, 0, tzinfo=timezone.utc)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/overview":
            return httpx.Response(
                200,
                json={
                    "events": [
                        {
                            "created_at": "2026-12-20T22:00:00Z",
                            "event_type": "inform_created",
                            "source": "gateway",
                            "summary": "Backup check ok",
                        }
                    ]
                },
            )
        if request.method == "GET" and request.url.path == "/v1/board/cards":
            status = request.url.params.get("status")
            if status == "done":
                return httpx.Response(200, json={"cards": []})
            raise httpx.ConnectError("transient auxiliary failure", request=request)
        return httpx.Response(500)

    fake_llm = _make_executable(
        tmp_path / "fake-llm",
        "#!/usr/bin/env bash\ncat >/dev/null\nprintf '%s\\n' '{\"parsed\":{\"ideas\":[]}}'\n",
    )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        res = signal_harvest.run_harvest(
            gateway_url="http://127.0.0.1:22085",
            token="tok",
            lifeos_cwd=tmp_path / "lifeos",
            date_str="2026-12-21",
            now_utc=now,
            env={"MYPAI_LLM_CALL_BIN": str(fake_llm)},
            client=client,
        )
    finally:
        client.close()

    assert res["events_count"] == 1
    assert res["open_ideas_count"] == 0
    assert res["dismissed_cards_count"] == 0


def test_signal_harvest_loads_external_prompt_asset_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom_prompts = tmp_path / "prompts"
    custom_prompts.mkdir()
    (custom_prompts / "signal-harvester.md").write_text(
        "EXTERNAL_SIGNAL_HARVESTER_MARKER", encoding="utf-8"
    )
    monkeypatch.setenv("MYPAI_PROMPTS_DIR", str(custom_prompts))

    args_capture = tmp_path / "llm-args.txt"
    fake_llm = _make_executable(
        tmp_path / "fake-llm",
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" > "{args_capture}"\n'
        "cat >/dev/null\n"
        "printf '%s\\n' '{\"parsed\":{\"ideas\":[]}}'\n",
    )
    ideas, stale = signal_harvest._propose_ideas_via_llm(
        digest_text="# Digest",
        date_str="2026-12-24",
        hours=24,
        max_ideas=3,
        env={"MYPAI_LLM_CALL_BIN": str(fake_llm)},
    )
    assert ideas == [] and stale == []
    assert "EXTERNAL_SIGNAL_HARVESTER_MARKER" in args_capture.read_text(encoding="utf-8")

    (custom_prompts / "signal-harvester.md").unlink()
    with pytest.raises(FileNotFoundError, match="signal-harvester.md"):
        signal_harvest._propose_ideas_via_llm(
            digest_text="# Digest",
            date_str="2026-12-24",
            hours=24,
            max_ideas=3,
            env={"MYPAI_LLM_CALL_BIN": str(fake_llm)},
        )
