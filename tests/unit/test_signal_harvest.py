"""Unit tests for bin/lifeos-signal-harvest (src/mypai/cli/signal_harvest.py)."""

from __future__ import annotations

import json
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
            assert request.url.params["status"] == "done"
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

    digest_path = lifeos_cwd / "MEMORY" / "HARVEST" / "2026-12-17.md"
    assert digest_path.is_file()
    digest_text = digest_path.read_text(encoding="utf-8")
    assert "Principal approved nightly backup" in digest_text
    assert "Shipped Dagu cron worker" in digest_text
    assert "Ephemeral turn noise" not in digest_text
    assert "More telemetry noise" not in digest_text
    assert "Old event outside 24h window" not in digest_text

    assert res["events_count"] == 1
    assert res["done_cards_count"] == 1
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
            env={"PRINCIPAL_GATEWAY_TOKEN": "tok", "MYPAI_LLM_CALL_BIN": str(fake_llm)},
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
        [str(REPO_ROOT / "bin" / "lifeos-signal-harvest"), "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--dry-run" in proc.stdout
    assert "--max-ideas" in proc.stdout
