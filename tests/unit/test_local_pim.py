"""Hermetic unit tests for the thin Gateway HTTP ``mypai pim`` CLI (``src/mypai/cli/local_pim.py``)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from mypai.cli import local_pim

REPO_ROOT = Path(__file__).resolve().parents[2]
LOCAL_PIM_SRC = REPO_ROOT / "src" / "mypai" / "cli" / "local_pim.py"
PIM_SYNC_DAG = REPO_ROOT / "config" / "workflows" / "dags" / "pim-sync-local.yaml"


def _base_env() -> dict[str, str]:
    return {
        "PRINCIPAL_GATEWAY_URL": "http://127.0.0.1:22085",
        "MYPAI_GATEWAY_TOKEN": "tok-local-admin",
    }


def _mock_transport(
    routes: dict[tuple[str, str], tuple[int, dict[str, Any]]],
    seen: list[httpx.Request],
) -> httpx.MockTransport:
    def _handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        key = (req.method.upper(), req.url.path)
        if key in routes:
            code, body = routes[key]
            return httpx.Response(code, json=body)
        return httpx.Response(404, json={"error": f"unmocked {key}"})

    return httpx.MockTransport(_handler)


def test_local_pim_source_has_zero_legacy_binaries_or_direct_protocols() -> None:
    text = LOCAL_PIM_SRC.read_text(encoding="utf-8")
    assert len(text) < 40_000, "local_pim.py should stay a thin Gateway HTTP client"
    for forbidden_import in ("import subprocess", "import imaplib", "import smtplib"):
        assert forbidden_import not in text
    for legacy_call in (
        "subprocess.run",
        "himalaya.toml",
        "pimsync.conf",
        "khal.conf",
        "khard.conf",
    ):
        assert legacy_call not in text


def test_pim_sync_dag_holds_zero_pim_secrets_and_uses_thin_cli() -> None:
    raw = PIM_SYNC_DAG.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    secret_names = {
        s["name"] for s in (doc.get("secrets") or []) if isinstance(s, dict) and s.get("name")
    }
    assert secret_names == {"MYPAI_GATEWAY_TOKEN"}
    for forbidden in (
        "PIM_IMAP_PASSWORD",
        "PIM_CALDAV_PASSWORD",
        "PIM_CARDDAV_PASSWORD",
        "pimsync",
        "himalaya",
        "khal",
        "khard",
        "curl ",
        "urllib",
    ):
        assert forbidden not in raw
    steps = doc.get("steps") or []
    assert len(steps) == 1
    assert "mypai pim sync" in steps[0]["run"]


def test_summary_status_sync_and_doctor(capsys: pytest.CaptureFixture[str]) -> None:
    seen: list[httpx.Request] = []
    transport = _mock_transport(
        {
            ("GET", "/v1/pim/summary"): (
                200,
                {
                    "configured": True,
                    "stale": False,
                    "degraded": False,
                    "error_sources": [],
                    "today_event_count": 2,
                    "upcoming_event_count": 5,
                    "unread_count": 3,
                    "contacts_count": 42,
                    "in_meeting": False,
                    "next_event_in_minutes": 18,
                },
            ),
            ("GET", "/v1/pim/status"): (
                200,
                {
                    "enabled": True,
                    "configured": True,
                    "root_dir": "/home/test/agent-private/pim",
                    "domains": {
                        "mail": {"configured": True},
                        "calendar": {"configured": True},
                        "contacts": {"configured": False},
                    },
                    "summary": {"configured": True, "unread_count": 3},
                },
            ),
            ("POST", "/v1/pim/sync"): (
                200,
                {
                    "ok": True,
                    "configured": True,
                    "degraded": False,
                    "summary": {
                        "configured": True,
                        "today_event_count": 2,
                        "upcoming_event_count": 5,
                        "unread_count": 3,
                        "contacts_count": 42,
                    },
                },
            ),
        },
        seen,
    )

    # summary JSON & human
    assert local_pim.main(["summary", "--json"], env=_base_env(), transport=transport) == 0
    assert json.loads(capsys.readouterr().out)["unread_count"] == 3
    assert local_pim.main(["summary"], env=_base_env(), transport=transport) == 0
    assert "unread_mail=3" in capsys.readouterr().out

    # status
    assert local_pim.main(["status"], env=_base_env(), transport=transport) == 0
    status_out = capsys.readouterr().out
    assert "mail: configured" in status_out
    assert "contacts: unconfigured" in status_out

    # sync with options
    assert (
        local_pim.main(
            ["sync", "--days", "14", "--mail-limit", "30", "--json"],
            env=_base_env(),
            transport=transport,
        )
        == 0
    )
    sync_out = json.loads(capsys.readouterr().out)
    assert sync_out["ok"] is True
    sync_req = [r for r in seen if r.url.path == "/v1/pim/sync"][-1]
    assert json.loads(sync_req.content.decode()) == {"days": 14, "mail_limit": 30}
    assert sync_req.headers.get("authorization") == "Bearer tok-local-admin"

    # doctor pass (with 1 warn for unconfigured contacts)
    assert local_pim.main(["doctor", "--json"], env=_base_env(), transport=transport) == 0
    doc_out = json.loads(capsys.readouterr().out)
    assert doc_out["ok"] is True
    assert doc_out["warn_count"] == 1


def test_doctor_fails_cleanly_without_token(capsys: pytest.CaptureFixture[str]) -> None:
    rc = local_pim.main(["doctor", "--json"], env={"SANDBOX": "mypai"})
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["fail_count"] >= 1


def test_mail_cal_and_contacts_gateway_dispatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[httpx.Request] = []
    transport = _mock_transport(
        {
            ("GET", "/v1/pim/mail"): (
                200,
                {
                    "configured": True,
                    "envelopes": [
                        {
                            "id": "101",
                            "subject": "Weekly Report",
                            "from": {"name": "Alice", "email": "alice@example.org"},
                            "date": "2027-01-02",
                            "unread": True,
                        }
                    ],
                },
            ),
            ("GET", "/v1/pim/mail/101"): (
                200,
                {
                    "id": "101",
                    "uid": "101",
                    "folder": "INBOX",
                    "from": {"name": "Alice", "email": "alice@example.org"},
                    "to": "me@example.org",
                    "subject": "Weekly Report",
                    "flags": [],
                    "text_body": "Hello team!",
                },
            ),
            ("POST", "/v1/pim/mail/drafts"): (
                201,
                {
                    "ok": True,
                    "draft": True,
                    "sent": False,
                    "folder": "Drafts",
                    "uid": "55",
                    "subject": "Re: Hi",
                },
            ),
            ("POST", "/v1/pim/mail/101/move"): (
                200,
                {"ok": True, "uid": "101", "src_folder": "INBOX", "dest_folder": "Archive"},
            ),
            ("POST", "/v1/pim/mail/101/flag"): (
                200,
                {"ok": True, "uid": "101", "flags": ["Seen", "Flagged"]},
            ),
            ("GET", "/v1/pim/calendar"): (
                200,
                {
                    "configured": True,
                    "events": [
                        {
                            "uid": "ev-1",
                            "title": "Dentist",
                            "start": "2027-01-03T09:00:00Z",
                            "end": "2027-01-03T10:00:00Z",
                            "calendar": "personal",
                            "location": "Main St",
                        }
                    ],
                },
            ),
            ("POST", "/v1/pim/calendar/events"): (200, {"ok": True, "uid": "ev-2"}),
            ("GET", "/v1/pim/contacts"): (
                200,
                {
                    "configured": True,
                    "count": 1,
                    "contacts": [
                        {
                            "uid": "c-1",
                            "name": "Bob",
                            "emails": ["bob@example.org"],
                            "phone_numbers": ["+43123"],
                        }
                    ],
                },
            ),
            ("POST", "/v1/pim/contacts"): (200, {"ok": True, "uid": "c-2"}),
        },
        seen,
    )

    # mail list/search/read/draft/move/flag
    assert (
        local_pim.main(
            ["mail", "list", "--folder", "INBOX", "--unread"], env=_base_env(), transport=transport
        )
        == 0
    )
    assert "Weekly Report" in capsys.readouterr().out
    assert seen[-1].url.params["unread"] == "1"

    assert (
        local_pim.main(
            ["mail", "search", "Quarterly", "Invoice", "--json"],
            env=_base_env(),
            transport=transport,
        )
        == 0
    )
    _ = capsys.readouterr()
    assert seen[-1].url.params["q"] == "Quarterly Invoice"

    assert local_pim.main(["mail", "read", "101"], env=_base_env(), transport=transport) == 0
    assert "Hello team!" in capsys.readouterr().out

    body_file = tmp_path / "draft.txt"
    body_file.write_text("Draft body from file.", encoding="utf-8")
    assert (
        local_pim.main(
            [
                "mail",
                "draft",
                "--to",
                "alice@example.org",
                "--subject",
                "Re: Hi",
                "--body-file",
                str(body_file),
            ],
            env=_base_env(),
            transport=transport,
        )
        == 0
    )
    assert "Draft saved" in capsys.readouterr().out
    assert json.loads(seen[-1].content.decode())["body"] == "Draft body from file."

    assert (
        local_pim.main(
            ["mail", "move", "101", "--to", "Archive"], env=_base_env(), transport=transport
        )
        == 0
    )
    assert "Archive" in capsys.readouterr().out

    assert (
        local_pim.main(
            ["mail", "flag", "101", "--add", "Flagged"], env=_base_env(), transport=transport
        )
        == 0
    )
    assert "Flagged" in capsys.readouterr().out

    # calendar today/week/search/upsert
    assert local_pim.main(["cal", "today"], env=_base_env(), transport=transport) == 0
    assert "Dentist" in capsys.readouterr().out
    assert seen[-1].url.params["days"] == "1"

    assert local_pim.main(["cal", "week", "--json"], env=_base_env(), transport=transport) == 0
    _ = capsys.readouterr()
    assert seen[-1].url.params["days"] == "7"

    assert (
        local_pim.main(
            ["cal", "upsert", "--title", "Standup", "--start", "2027-01-05T09:00:00Z", "--json"],
            env=_base_env(),
            transport=transport,
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["uid"] == "ev-2"

    # contacts list/search/upsert
    assert local_pim.main(["contacts", "list"], env=_base_env(), transport=transport) == 0
    assert "Bob" in capsys.readouterr().out
    assert (
        local_pim.main(
            ["contacts", "upsert", "--name", "Carol", "--email", "carol@example.org", "--json"],
            env=_base_env(),
            transport=transport,
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["uid"] == "c-2"


@pytest.mark.parametrize(
    "bad_argv",
    [
        ["send", "--json"],
        ["mail", "send", "--json"],
        ["mail", "delete", "101", "--json"],
        ["mail", "expunge", "--json"],
        ["cal", "delete", "ev-1", "--json"],
        ["contacts", "delete", "c-1", "--json"],
    ],
)
def test_forbidden_smtp_and_delete_actions_rejected_locally(
    bad_argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[httpx.Request] = []
    transport = _mock_transport({}, seen)
    rc = local_pim.main(bad_argv, env=_base_env(), transport=transport)
    assert rc == 2
    assert seen == [], "Forbidden actions must be rejected before any HTTP call"
    out = json.loads(capsys.readouterr().out)
    assert out["policy_violation"] is True
