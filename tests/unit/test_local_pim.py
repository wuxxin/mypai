"""Unit and offline integration tests for read-only ``local-pim`` CLI."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from mypai.cli import local_pim


def _make_fake_env(tmp_path: Path) -> tuple[dict[str, str], Path]:
    lifeos = tmp_path / "lifeos"
    (lifeos / "PIM" / "config").mkdir(parents=True)
    # Mark hermetic test sandbox so resolve_gateway_token() never shells out to host KeePassXC.
    return {"HOME": str(tmp_path / "home"), "LIFEOS_CWD": str(lifeos), "SANDBOX": "test"}, lifeos


def _fake_which(available: dict[str, str | None]) -> Any:
    return lambda name: available.get(name)


def _ok_proc(
    stdout: str = "", stderr: str = "", returncode: int = 0
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def test_status_unconfigured_returns_zero_without_fallbacks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env, lifeos = _make_fake_env(tmp_path)
    rc = local_pim.main(
        ["status", "--json"],
        env=env,
        which=_fake_which(
            {
                "himalaya": "/usr/bin/himalaya",
                "pimsync": "/usr/bin/pimsync",
                "khal": "/usr/bin/khal",
                "khard": None,
            }
        ),
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["configured"] is False
    assert payload["read_only"] is True
    assert payload["pim_root"] == str(lifeos / "PIM")
    assert payload["domains"]["mail"]["configured"] is False
    assert payload["domains"]["sync"]["configured"] is False
    assert payload["domains"]["calendar"]["configured"] is False
    assert payload["domains"]["contacts"]["configured"] is False
    assert payload["domains"]["contacts"]["available"] is False
    assert payload["binaries"]["himalaya"] == "/usr/bin/himalaya"


def test_status_ignores_comment_only_placeholder_configs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env, lifeos = _make_fake_env(tmp_path)
    (lifeos / "PIM" / "config" / "himalaya.toml").write_text(
        "# placeholder only\n\n", encoding="utf-8"
    )
    (lifeos / "PIM" / "config" / "pimsync.conf").write_text("# empty\n", encoding="utf-8")

    rc = local_pim.main(["status", "--json"], env=env, which=_fake_which({}))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["configured"] is False
    assert payload["domains"]["mail"]["configured"] is False
    assert payload["domains"]["sync"]["configured"] is False


def test_sync_unconfigured_skips_gracefully_with_exit_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env, _ = _make_fake_env(tmp_path)
    called: list[list[str]] = []

    def _runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        called.append(cmd)
        return _ok_proc()

    rc = local_pim.main(["sync", "--json"], env=env, runner=_runner)
    assert rc == 0
    assert called == []
    payload = json.loads(capsys.readouterr().out)
    assert payload["configured"] is False
    assert payload["skipped"] is True
    assert payload["synced"] is False


@pytest.mark.parametrize(
    "config_body,expected_fragment",
    [
        (
            """
            status_path "/tmp/status"
            storage remote_cal {
                type caldav
                url "https://cal.example.org"
                password {
                    cmd sh -c 'printf "%s" "$PIM_CALDAV_PASSWORD"'
                }
            }
            storage local_cal {
                type vdir/icalendar
                path "/tmp/cal"
            }
            """,
            "remote storage 'remote_cal' (type 'caldav') must declare 'read_only'",
        ),
        (
            """
            storage remote_card {
                type carddav
                url "https://card.example.org"
            }
            """,
            "remote storage 'remote_card' (type 'carddav') must declare 'read_only'",
        ),
        (
            """
            storage remote_jmap {
                type jmap/icalendar
                url "https://jmap.example.org"
            }
            """,
            "remote storage 'remote_jmap' (type 'jmap/icalendar') must declare 'read_only'",
        ),
        (
            """
            storage tricky {
                type caldav
                # read_only commented out must NOT pass
                url "https://cal.example.org"
            }
            """,
            "must declare 'read_only'",
        ),
        (
            """
            storage nested_trick {
                type caldav
                password {
                    read_only
                    cmd echo x
                }
            }
            """,
            "must declare 'read_only'",
        ),
        (
            """
            status_path "/tmp/status"
            """,
            "defines no storage blocks",
        ),
    ],
)
def test_sync_refuses_pimsync_config_without_remote_read_only(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    config_body: str,
    expected_fragment: str,
) -> None:
    env, lifeos = _make_fake_env(tmp_path)
    (lifeos / "PIM" / "config" / "pimsync.conf").write_text(config_body, encoding="utf-8")
    called: list[list[str]] = []

    def _runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        called.append(cmd)
        return _ok_proc()

    rc = local_pim.main(
        ["sync", "--json"],
        env=env,
        runner=_runner,
        which=_fake_which({"pimsync": "/usr/bin/pimsync"}),
    )
    assert rc == 2
    assert called == []
    payload = json.loads(capsys.readouterr().out)
    assert payload["policy_violation"] is True
    assert expected_fragment in payload["error"]


def test_sync_allows_valid_read_only_remote_and_webcal_and_local_vdir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env, lifeos = _make_fake_env(tmp_path)
    conf = lifeos / "PIM" / "config" / "pimsync.conf"
    conf.write_text(
        """
        status_path "/tmp/status"
        storage remote_cal {
            type caldav
            url "https://cal.example.org"
            read_only
            password {
                cmd sh -c 'printf "%s" "$PIM_CALDAV_PASSWORD"'
            }
        }
        storage holidays {
            type webcal
            url "https://example.org/holidays.ics"
            collection_id holidays
        }
        storage local_cal {
            type vdir/icalendar
            path "/tmp/calendars"
        }
        """,
        encoding="utf-8",
    )
    seen_cmds: list[list[str]] = []

    def _runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        return _ok_proc(stdout="synced 3 items\n")

    rc = local_pim.main(
        ["sync", "--dry-run", "--json"],
        env=env,
        runner=_runner,
        which=_fake_which({"pimsync": "/usr/bin/pimsync"}),
    )
    assert rc == 0
    assert seen_cmds == [["/usr/bin/pimsync", "-c", str(conf), "sync", "-n"]]
    payload = json.loads(capsys.readouterr().out)
    assert payload["configured"] is True
    assert payload["dry_run"] is True
    assert payload["synced"] is False


def test_mail_list_search_read_enforce_read_only_and_preserve_seen_flags(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env, lifeos = _make_fake_env(tmp_path)
    hconf = lifeos / "PIM" / "config" / "himalaya.toml"
    hconf.write_text("[accounts.work]\ndefault = true\n", encoding="utf-8")

    captured: list[tuple[list[str], dict[str, str]]] = []

    def _runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append((cmd, kwargs.get("env", {})))
        if "list" in cmd:
            return _ok_proc(
                stdout=json.dumps({"queued": 0, "envelopes": [{"id": "42", "subject": "Hi"}]})
            )
        if "search" in cmd:
            return _ok_proc(
                stdout=json.dumps({"queued": 0, "envelopes": [{"id": "42", "subject": "Invoice"}]})
            )
        return _ok_proc(stdout=json.dumps({"parts": [{"body": {"Text": "Body text"}}]}))

    which = _fake_which({"himalaya": "/usr/bin/himalaya"})

    # 1. list
    rc1 = local_pim.main(
        ["mail", "list", "--account", "work", "--folder", "Archive", "--limit", "5", "--json"],
        env=env,
        runner=_runner,
        which=which,
    )
    assert rc1 == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["envelopes"][0]["id"] == "42"
    assert captured[-1][0] == [
        "/usr/bin/himalaya",
        "-c",
        str(hconf),
        "-a",
        "work",
        "--json",
        "envelope",
        "list",
        "-m",
        "Archive",
        "-s",
        "5",
    ]
    assert captured[-1][1]["HIMALAYA_CONFIG"] == str(hconf)

    # 2. search (uses -- separator against flag injection)
    rc2 = local_pim.main(
        ["mail", "search", "subject invoice", "--limit", "10", "--json"],
        env=env,
        runner=_runner,
        which=which,
    )
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["query"] == "subject invoice"
    assert captured[-1][0] == [
        "/usr/bin/himalaya",
        "-c",
        str(hconf),
        "--json",
        "envelope",
        "search",
        "-s",
        "10",
        "--",
        "subject",
        "invoice",
    ]

    # 3. read (NEVER passes --seen or --preview on himalaya v2.2.1; separates id with --)
    rc3 = local_pim.main(
        ["mail", "read", "42", "--account", "work", "--folder", "INBOX", "--json"],
        env=env,
        runner=_runner,
        which=which,
    )
    assert rc3 == 0
    out3 = json.loads(capsys.readouterr().out)
    assert out3["flags_preserved"] is True
    assert out3["id"] == "42"
    read_cmd = captured[-1][0]
    assert read_cmd == [
        "/usr/bin/himalaya",
        "-c",
        str(hconf),
        "-a",
        "work",
        "--json",
        "message",
        "read",
        "-m",
        "INBOX",
        "--",
        "42",
    ]
    assert "--seen" not in read_cmd
    assert "--preview" not in read_cmd


@pytest.mark.parametrize(
    "bad_argv",
    [
        ["send"],
        ["write"],
        ["delete"],
        ["mail", "send", "--json"],
        ["mail", "delete", "1"],
        ["mail", "move", "1", "Trash"],
        ["mail", "flag", "1"],
        ["mail", "compose"],
        ["mail", "reply", "1"],
        ["mail", "forward", "1"],
        ["mail", "read", "--seen", "1"],
        ["mail", "read", "1", "--seen"],
        ["mail", "read", "-1"],
        ["cal", "new", "Meeting"],
        ["cal", "edit", "Meeting"],
        ["cal", "import", "a.ics"],
        ["contacts", "new"],
        ["contacts", "remove", "Alice"],
    ],
)
def test_write_verbs_and_seen_flag_rejected_before_execution(
    tmp_path: Path, bad_argv: list[str]
) -> None:
    env, lifeos = _make_fake_env(tmp_path)
    (lifeos / "PIM" / "config" / "himalaya.toml").write_text("[accounts.a]\n", encoding="utf-8")
    (lifeos / "PIM" / "config" / "khal.conf").write_text("[calendars]\n", encoding="utf-8")
    (lifeos / "PIM" / "config" / "khard.conf").write_text("[addressbooks]\n", encoding="utf-8")

    called: list[list[str]] = []

    def _runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        called.append(cmd)
        return _ok_proc()

    rc = local_pim.main(bad_argv, env=env, runner=_runner)
    assert rc == 2
    assert called == []


def test_validate_himalaya_command_blocks_mutating_subcommands_and_flags() -> None:
    for bad_cmd in (
        ["himalaya", "--json", "message", "send"],
        ["himalaya", "--json", "message", "delete", "1"],
        ["himalaya", "--json", "flag", "add", "1", "seen"],
        ["himalaya", "-c", "/tmp/h.toml", "--json", "message", "read", "--seen", "1"],
        ["himalaya", "-c", "/tmp/h.toml", "--json", "message", "read", "--preview", "1"],
    ):
        with pytest.raises(local_pim.PimPolicyError):
            local_pim.validate_himalaya_command(bad_cmd)


def test_cal_invocations_and_multiday_json_parsing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env, lifeos = _make_fake_env(tmp_path)
    kconf = lifeos / "PIM" / "config" / "khal.conf"
    kconf.write_text("[calendars]\n", encoding="utf-8")

    seen: list[list[str]] = []

    def _runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        # Simulate khal's multi-day JSON arrays plus wrapped newline inside JSON
        return _ok_proc(
            stdout=(
                '[{"title":\n"Standup", "start-long": "2026-12-21 09:00", "end-long": "2026-12-21 09:15"}]\n'
                "[]\n"
                '[{"title": "Dentist", "start-long": "2026-12-23 14:00", "end-long": "2026-12-23 15:00"}]\n'
            )
        )

    which = _fake_which({"khal": "/usr/bin/khal"})

    assert local_pim.main(["cal", "today", "--json"], env=env, runner=_runner, which=which) == 0
    out_today = json.loads(capsys.readouterr().out)
    assert len(out_today["events"]) == 2
    assert out_today["events"][0]["title"] == "Standup"
    assert seen[-1][:4] == ["/usr/bin/khal", "-c", str(kconf), "--no-color"]
    assert seen[-1][-2:] == ["today", "1d"]

    assert local_pim.main(["cal", "week", "--json"], env=env, runner=_runner, which=which) == 0
    capsys.readouterr()
    assert seen[-1][-2:] == ["today", "7d"]

    assert (
        local_pim.main(
            ["cal", "list", "--days", "14", "--json"], env=env, runner=_runner, which=which
        )
        == 0
    )
    capsys.readouterr()
    assert seen[-1][-2:] == ["today", "14d"]

    assert (
        local_pim.main(["cal", "search", "Dentist", "--json"], env=env, runner=_runner, which=which)
        == 0
    )
    capsys.readouterr()
    assert seen[-1][-2:] == ["--", "Dentist"]


def test_contacts_search_parses_khard_and_handles_missing_gracefully(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env, lifeos = _make_fake_env(tmp_path)

    # Missing binary -> clean non-zero error
    rc_missing_bin = local_pim.main(
        ["contacts", "search", "Ada", "--json"],
        env=env,
        which=_fake_which({"khard": None}),
    )
    assert rc_missing_bin == 1
    assert "khard binary not found" in json.loads(capsys.readouterr().out)["error"]

    # Binary present, config absent -> clean non-zero error
    rc_missing_cfg = local_pim.main(
        ["contacts", "search", "Ada", "--json"],
        env=env,
        which=_fake_which({"khard": "/usr/bin/khard"}),
    )
    assert rc_missing_cfg == 1
    assert "khard.conf not configured" in json.loads(capsys.readouterr().out)["error"]

    # Configured -> invokes khard -c <khard.conf> list --parsable ...
    khard_conf = lifeos / "PIM" / "config" / "khard.conf"
    khard_conf.write_text("[addressbooks]\n", encoding="utf-8")
    seen: list[list[str]] = []

    def _runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        return _ok_proc(
            stdout="c-1\tAda Lovelace\t{'internet': ['ada@example.org']}\t{'voice': ['+123']}\tdefault\n"
        )

    rc_ok = local_pim.main(
        ["contacts", "search", "Ada", "--json"],
        env=env,
        runner=_runner,
        which=_fake_which({"khard": "/usr/bin/khard"}),
    )
    assert rc_ok == 0
    assert seen[-1] == [
        "/usr/bin/khard",
        "-c",
        str(khard_conf),
        "list",
        "--parsable",
        "-F",
        "uid,name,emails,phone_numbers,address_book",
        "--",
        "Ada",
    ]
    out = json.loads(capsys.readouterr().out)
    assert out["contacts"] == [
        {
            "uid": "c-1",
            "name": "Ada Lovelace",
            "emails": ["ada@example.org"],
            "phone_numbers": ["+123"],
            "address_book": "default",
        }
    ]


@pytest.mark.skipif(shutil.which("himalaya") is None, reason="himalaya not installed")
def test_live_himalaya_maildir_read_preserves_unread_flags(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Live offline verification against installed himalaya v2.2.1 using a temp Maildir."""
    env, lifeos = _make_fake_env(tmp_path)
    md = lifeos / "PIM" / "maildir"
    for sub in ("cur", "new", "tmp"):
        (md / "inbox" / sub).mkdir(parents=True)
    (md / "inbox" / "new" / "1700000001.M1P1.test").write_text(
        "From: alice@example.org\r\n"
        "To: bob@example.org\r\n"
        "Subject: Unread Flag Check\r\n"
        "Date: Mon, 21 Dec 2026 10:00:00 +0000\r\n"
        "Message-ID: <m1@example.org>\r\n\r\n"
        "Hello from Maildir.\r\n",
        encoding="utf-8",
    )
    (lifeos / "PIM" / "config" / "himalaya.toml").write_text(
        f'[accounts.local]\ndefault = true\nemail = "bob@example.org"\n\n'
        f'[accounts.local.maildir]\nroot = "{md}"\n',
        encoding="utf-8",
    )

    assert local_pim.main(["mail", "list", "--limit", "5", "--json"], env=env) == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed["envelopes"]) == 1
    mid = listed["envelopes"][0]["id"]
    assert listed["envelopes"][0]["flags"] == []

    assert local_pim.main(["mail", "read", mid, "--json"], env=env) == 0
    read_out = json.loads(capsys.readouterr().out)
    assert read_out["flags_preserved"] is True

    # Confirm message remains unread (no Seen flag added)
    assert local_pim.main(["mail", "list", "--limit", "5", "--json"], env=env) == 0
    listed_after = json.loads(capsys.readouterr().out)
    assert listed_after["envelopes"][0]["flags"] == []


def test_snapshot_unconfigured_is_clean_noop_without_writing_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env, lifeos = _make_fake_env(tmp_path)
    called: list[list[str]] = []

    def _runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        called.append(cmd)
        return _ok_proc()

    rc = local_pim.main(["snapshot", "--json"], env=env, runner=_runner, which=_fake_which({}))
    assert rc == 0
    assert called == []
    payload = json.loads(capsys.readouterr().out)
    assert payload["configured"] is False
    assert payload["written"] is False
    assert payload["skipped"] is True
    assert not (lifeos / "PIM" / "state" / "latest.json").exists()


def test_snapshot_writes_atomic_0600_json_and_handles_partial_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import stat

    env, lifeos = _make_fake_env(tmp_path)
    (lifeos / "PIM" / "config" / "khal.conf").write_text("[calendars]\n", encoding="utf-8")
    (lifeos / "PIM" / "config" / "himalaya.toml").write_text("[accounts.a]\n", encoding="utf-8")
    (lifeos / "PIM" / "config" / "khard.conf").write_text("[addressbooks]\n", encoding="utf-8")

    def _runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        exe = Path(cmd[0]).name
        if exe == "khal":
            if cmd[-1] == "1d":
                return _ok_proc(stdout='[{"title": "Standup", "start-long": "2026-12-21 09:00"}]\n')
            return _ok_proc(
                stdout=(
                    '[{"title": "Standup", "start-long": "2026-12-21 09:00"}]\n'
                    '[{"title": "Dentist", "start-long": "2026-12-23 14:00"}]\n'
                )
            )
        if exe == "himalaya":
            return _ok_proc(
                stdout=json.dumps(
                    {
                        "queued": 0,
                        "envelopes": [
                            {"id": "1", "subject": "Unread msg", "flags": []},
                            {"id": "2", "subject": "Read msg", "flags": ["Seen"]},
                        ],
                    }
                )
            )
        if exe == "khard":
            return _ok_proc(stdout="c-1\tAda Lovelace\nc-2\tGrace Hopper\n")
        return _ok_proc()

    which = _fake_which(
        {
            "himalaya": "/usr/bin/himalaya",
            "pimsync": "/usr/bin/pimsync",
            "khal": "/usr/bin/khal",
            "khard": "/usr/bin/khard",
        }
    )

    rc = local_pim.main(
        ["snapshot", "--days", "10", "--mail-limit", "15", "--json"],
        env=env,
        runner=_runner,
        which=which,
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    snap_path = lifeos / "PIM" / "state" / "latest.json"
    assert snap_path.is_file()
    assert stat.S_IMODE(snap_path.stat().st_mode) == 0o600

    disk_data = json.loads(snap_path.read_text(encoding="utf-8"))
    assert disk_data == out
    assert out["configured"] is True
    assert out["written"] is True
    assert out["skipped"] is False
    assert out["calendar"]["days"] == 10
    assert len(out["calendar"]["today"]) == 1
    assert len(out["calendar"]["upcoming"]) == 2
    assert out["mail"]["limit"] == 15
    assert len(out["mail"]["envelopes"]) == 2
    assert out["mail"]["unread_count"] == 1
    assert out["contacts"]["count"] == 2
    assert "contacts" not in out["contacts"]
    assert out["errors"] == {}

    # Partial failure (himalaya errors while khal succeeds) still writes snapshot cleanly to --out inside PIM/
    custom_out = lifeos / "PIM" / "state" / "custom-snap.json"

    def _partial_fail_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if Path(cmd[0]).name == "himalaya":
            return _ok_proc(stdout='{"error":"IMAP auth failed"}', returncode=1)
        return _runner(cmd)

    rc2 = local_pim.main(
        ["snapshot", "--out", str(custom_out), "--json"],
        env=env,
        runner=_partial_fail_runner,
        which=which,
    )
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert custom_out.is_file()
    assert stat.S_IMODE(custom_out.stat().st_mode) == 0o600
    assert "IMAP auth failed" in out2["errors"]["mail"]
    assert len(out2["calendar"]["today"]) == 1
    assert out2["contacts"]["count"] == 2

    # --out outside $LIFEOS_CWD/PIM/ must be rejected fail-closed
    escaped_out = tmp_path / "escaped.json"
    rc3 = local_pim.main(
        ["snapshot", "--out", str(escaped_out), "--json"],
        env=env,
        runner=_runner,
        which=which,
    )
    assert rc3 != 0
    assert not escaped_out.exists()


def test_recap_unconfigured_compact_detailed_and_cached_fallback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env, lifeos = _make_fake_env(tmp_path)

    # 1. Unconfigured -> exits 0 with empty stdout (plain) and configured=False (--json)
    rc_empty = local_pim.main(["recap"], env=env, which=_fake_which({}))
    assert rc_empty == 0
    assert capsys.readouterr().out == ""

    rc_empty_json = local_pim.main(["recap", "--json"], env=env, which=_fake_which({}))
    assert rc_empty_json == 0
    assert json.loads(capsys.readouterr().out) == {
        "configured": False,
        "degraded": False,
        "error_sources": [],
        "style": "compact",
        "markdown": "",
        "calendar_count": 0,
        "mail_count": 0,
        "unread_count": 0,
    }

    # 2. Configured cached snapshot -> compact (evening-review) & detailed (daily-digest)
    snap_path = lifeos / "PIM" / "state" / "latest.json"
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    snap_data = {
        "configured": True,
        "calendar": {
            "today": [
                {
                    "start-long": f"2026-12-24 0{i}:00",
                    "end-long": f"2026-12-24 0{i}:30",
                    "title": f"Meeting {i}",
                    "location": f"Room {i}" if i == 1 else "",
                }
                for i in range(1, 8)
            ]
        },
        "mail": {
            "unread_count": 2,
            "envelopes": [
                {
                    "id": str(i),
                    "subject": f"Subject {i}",
                    "from": [{"name": f"Sender {i}", "email": f"s{i}@example.org"}],
                }
                for i in range(1, 8)
            ],
        },
    }
    snap_path.write_text(json.dumps(snap_data), encoding="utf-8")

    # Compact default: bold markdown headers, max 5 calendar & 5 mail
    rc_compact = local_pim.main(["recap", "--no-refresh"], env=env, which=_fake_which({}))
    assert rc_compact == 0
    out_compact = capsys.readouterr().out
    assert "**Today calendar recap:**" in out_compact
    assert "- 2026-12-24 01:00: Meeting 1" in out_compact
    assert "Meeting 6" not in out_compact
    assert "**Recent mail:** 7 listed (2 unread)" in out_compact
    assert "- Subject 5" in out_compact
    assert "Subject 6" not in out_compact

    # Detailed style: includes end-long, @ location, sender, and default 10 cap
    rc_detailed = local_pim.main(
        ["recap", "--style", "detailed", "--no-refresh"],
        env=env,
        which=_fake_which({}),
    )
    assert rc_detailed == 0
    out_detailed = capsys.readouterr().out
    assert "Today calendar events:" in out_detailed
    assert "- 2026-12-24 01:00 - 2026-12-24 01:30: Meeting 1 @ Room 1" in out_detailed
    assert "Meeting 7" in out_detailed
    assert "Recent inbox envelopes (7 listed, 2 unread):" in out_detailed
    assert "- Sender 1: Subject 1" in out_detailed
    assert "- Sender 7: Subject 7" in out_detailed

    # Custom limits + JSON envelope
    rc_lim = local_pim.main(
        ["recap", "--no-refresh", "--calendar-limit", "2", "--mail-limit", "1", "--json"],
        env=env,
        which=_fake_which({}),
    )
    assert rc_lim == 0
    lim_payload = json.loads(capsys.readouterr().out)
    assert lim_payload["configured"] is True
    assert lim_payload["calendar_count"] == 2
    assert lim_payload["mail_count"] == 1
    assert lim_payload["unread_count"] == 2


def test_init_templates_creates_strict_permissions_and_preserves_existing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lifeos = tmp_path / "lifeos"
    env = {"HOME": str(tmp_path / "home"), "LIFEOS_CWD": str(lifeos)}

    rc = local_pim.main(["init-templates", "--json"], env=env)
    assert rc == 0
    res = json.loads(capsys.readouterr().out)
    assert res["ok"] is True
    assert len(res["written"]) == 4
    assert res["skipped"] == []

    cfg_dir = lifeos / "PIM" / "config"
    assert (cfg_dir.stat().st_mode & 0o777) == 0o700
    for name in ("himalaya.toml", "pimsync.conf", "khal.conf", "khard.conf"):
        f = cfg_dir / name
        assert f.is_file()
        assert (f.stat().st_mode & 0o777) == 0o600
        assert not local_pim._config_file_configured(f)

    # Custom user edit is preserved without --force
    himalaya_path = cfg_dir / "himalaya.toml"
    himalaya_path.write_text("[accounts.me]\ndefault = true\n", encoding="utf-8")
    rc2 = local_pim.main(["init-templates", "--json"], env=env)
    assert rc2 == 0
    res2 = json.loads(capsys.readouterr().out)
    assert res2["written"] == []
    assert len(res2["skipped"]) == 4
    assert "[accounts.me]" in himalaya_path.read_text(encoding="utf-8")

    # --force overwrites templates cleanly
    rc3 = local_pim.main(["init-templates", "--force", "--json"], env=env)
    assert rc3 == 0
    res3 = json.loads(capsys.readouterr().out)
    assert len(res3["written"]) == 4
    assert "[accounts.me]" not in himalaya_path.read_text(encoding="utf-8")


def test_doctor_zero_secret_health_check_and_failure_modes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env, lifeos = _make_fake_env(tmp_path)
    secret_imap = "SUPER_SECRET_IMAP_TOKEN_98765"
    secret_cal = "SUPER_SECRET_CALDAV_TOKEN_43210"
    env["PIM_IMAP_PASSWORD"] = secret_imap
    env["PIM_CALDAV_PASSWORD"] = secret_cal

    cfg_dir = lifeos / "PIM" / "config"
    (cfg_dir / "himalaya.toml").write_text("[accounts.me]\ndefault = true\n", encoding="utf-8")
    (cfg_dir / "himalaya.toml").chmod(0o600)
    (cfg_dir / "pimsync.conf").write_text(
        "storage local_cal { type vdir/icalendar; path /tmp/cal }\n"
        "storage remote_cal { type caldav; read_only; url https://cal.example.test/ }\n",
        encoding="utf-8",
    )
    (cfg_dir / "pimsync.conf").chmod(0o600)
    (cfg_dir / "khal.conf").write_text("[calendars]\n", encoding="utf-8")
    (cfg_dir / "khal.conf").chmod(0o600)

    snap_path = lifeos / "PIM" / "state" / "latest.json"
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    snap_path.write_text(
        json.dumps(
            {
                "configured": True,
                "generated_at": "2026-12-24T23:50:00Z",
                "calendar": {"today": [{"title": "Standup"}], "upcoming": [{"title": "Standup"}]},
                "mail": {"envelopes": [{"subject": "Hello"}], "unread_count": 1},
                "contacts": {"count": 3},
            }
        ),
        encoding="utf-8",
    )

    all_bins: dict[str, str | None] = {
        "himalaya": "/usr/bin/himalaya",
        "pimsync": "/usr/bin/pimsync",
        "khal": "/usr/bin/khal",
        "khard": "/usr/bin/khard",
    }

    def fake_gw_ok(url: str, headers: Any, timeout_s: float) -> tuple[int, dict[str, Any] | None]:
        assert url.endswith("/v1/pim/summary")
        assert timeout_s > 0
        return 200, {"configured": True, "unread_mail_count": 1}

    rc_ok = local_pim.main(
        ["doctor", "--json"],
        env=env,
        which=_fake_which(all_bins),
        http_get=fake_gw_ok,
    )
    assert rc_ok == 0
    raw_out = capsys.readouterr().out
    assert secret_imap not in raw_out
    assert secret_cal not in raw_out
    payload = json.loads(raw_out)
    assert payload["ok"] is True
    assert payload["fail_count"] == 0
    assert payload["secrets"] == {
        "PIM_IMAP_PASSWORD": True,
        "PIM_CALDAV_PASSWORD": True,
        "PIM_CARDDAV_PASSWORD": False,
    }
    assert payload["snapshot"]["valid"] is True
    assert payload["snapshot"]["counts"]["today_events"] == 1
    assert payload["gateway"]["reachable"] is True
    assert payload["gateway"]["configured"] is True

    # Human output must also never echo secret values
    rc_human = local_pim.main(
        ["doctor"],
        env=env,
        which=_fake_which(all_bins),
        http_get=fake_gw_ok,
    )
    assert rc_human == 0
    human_out = capsys.readouterr().out
    assert "local-pim doctor [PASS]" in human_out
    assert secret_imap not in human_out
    assert secret_cal not in human_out

    # Read-only policy violation in pimsync.conf must fail doctor with exit 1
    (cfg_dir / "pimsync.conf").write_text(
        "storage remote_cal { type caldav; url https://cal.example.test/ }\n",
        encoding="utf-8",
    )
    rc_fail = local_pim.main(
        ["doctor", "--json"],
        env=env,
        which=_fake_which(all_bins),
        http_get=fake_gw_ok,
    )
    assert rc_fail == 1
    fail_payload = json.loads(capsys.readouterr().out)
    assert fail_payload["ok"] is False
    assert fail_payload["fail_count"] >= 1
    assert fail_payload["configs"]["sync"]["read_only_valid"] is False


def test_himalaya_v221_starter_template_parses_as_valid_toml_and_read_only(
    tmp_path: Path,
) -> None:
    """Regression test (Phase 20 T4-b): starter himalaya.toml matches verified Himalaya v2.2.1."""
    if sys.version_info < (3, 11):  # pragma: no cover - repo runs Python 3.11+
        pytest.skip("tomllib requires Python 3.11+")
    import tomllib

    env, lifeos = _make_fake_env(tmp_path)
    paths = local_pim.resolve_pim_paths(env)
    tpl = local_pim._render_starter_templates(paths)[paths.himalaya_conf]

    # Commented by default so unconfigured detection stays clean
    assert all(line.startswith("#") for line in tpl.splitlines() if line.strip())

    # Strip leading `# ` from TOML body lines and parse strictly via tomllib
    uncommented_lines: list[str] = []
    in_body = False
    for line in tpl.splitlines():
        if line.startswith("# [accounts."):
            in_body = True
        if in_body:
            if line == "#":
                uncommented_lines.append("")
            elif line.startswith("# "):
                uncommented_lines.append(line[2:])
    uncommented = "\n".join(uncommented_lines) + "\n"

    parsed = tomllib.loads(uncommented)
    primary = parsed["accounts"]["primary"]
    assert primary["default"] is True
    assert primary["email"] == "you@example.com"
    assert primary["display-name"] == "Your Name"
    assert "backend" not in primary, "Legacy Himalaya v1 backend.* keys must not be emitted"
    assert "smtp" not in primary, "Starter template must be strictly read-only (no SMTP backend)"
    assert "sendmail" not in primary

    imap = primary["imap"]
    assert imap["server"] == "imap.example.com:993"
    plain = imap["sasl"]["plain"]
    assert plain["username"] == "you@example.com"
    assert plain["password"] == {"cmd": "printenv PIM_IMAP_PASSWORD"}

    # Verify against real installed himalaya v2.2.1 binary when present
    himalaya_bin = shutil.which("himalaya")
    if himalaya_bin:
        cfg_file = lifeos / "PIM" / "config" / "himalaya.toml"
        cfg_file.write_text(uncommented, encoding="utf-8")
        proc = subprocess.run(
            [himalaya_bin, "-c", str(cfg_file), "--json", "account", "list"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, (
            f"himalaya v2.2.1 rejected template: {proc.stdout} {proc.stderr}"
        )
        listed = json.loads(proc.stdout)
        assert listed["accounts"] == [{"name": "primary", "default": True, "backends": ["imap"]}]


def test_sync_json_error_path_preserves_actual_configured_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression test (Phase 20 T4-c): sync --json failure reports configured=True when configured."""
    env, lifeos = _make_fake_env(tmp_path)
    (lifeos / "PIM" / "config" / "pimsync.conf").write_text(
        "storage remote_cal { type caldav; read_only; url https://cal.example.org }\n"
        "storage local_cal { type vdir/icalendar; path /tmp/cal }\n",
        encoding="utf-8",
    )

    def _failing_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _ok_proc(stderr="401 Unauthorized", returncode=1)

    rc = local_pim.main(
        ["sync", "--json"],
        env=env,
        runner=_failing_runner,
        which=_fake_which({"pimsync": "/usr/bin/pimsync"}),
    )
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["configured"] is True
    assert "401 Unauthorized" in payload["error"]

    # Mail error when himalaya.toml IS configured also reports configured=True
    (lifeos / "PIM" / "config" / "himalaya.toml").write_text(
        "[accounts.primary]\ndefault = true\n", encoding="utf-8"
    )
    rc_mail = local_pim.main(
        ["mail", "list", "--json"],
        env=env,
        runner=_failing_runner,
        which=_fake_which({"himalaya": "/usr/bin/himalaya"}),
    )
    assert rc_mail == 1
    mail_payload = json.loads(capsys.readouterr().out)
    assert mail_payload["configured"] is True


def test_sync_skip_missing_secrets_and_snapshot_sync_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Phase 20 T4-a: --skip-missing-secrets avoids 30m alert spam while preserving read_only enforcement."""
    env, lifeos = _make_fake_env(tmp_path)
    conf = lifeos / "PIM" / "config" / "pimsync.conf"
    conf.write_text(
        """
        storage local_cal {
            type vdir/icalendar
            path /tmp/cal
        }
        storage remote_cal {
            type caldav
            read_only
            url https://cal.example.org
            password {
                cmd printenv PIM_CALDAV_PASSWORD
            }
        }
        # commented PIM_CARDDAV_PASSWORD must be ignored
        """,
        encoding="utf-8",
    )

    called: list[list[str]] = []

    def _runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        called.append(cmd)
        return _ok_proc(stdout="synced\n")

    which = _fake_which({"pimsync": "/usr/bin/pimsync", "khal": "/usr/bin/khal"})

    # 1. Missing PIM_CALDAV_PASSWORD with --skip-missing-secrets -> clean degraded skip (exit 0)
    rc_skip = local_pim.main(
        ["sync", "--skip-missing-secrets", "--json"],
        env=env,
        runner=_runner,
        which=which,
    )
    assert rc_skip == 0
    assert called == []
    skip_payload = json.loads(capsys.readouterr().out)
    assert skip_payload["configured"] is True
    assert skip_payload["skipped"] is True
    assert skip_payload["degraded"] is True
    assert skip_payload["missing_secrets"] == ["PIM_CALDAV_PASSWORD"]
    assert "PIM_CALDAV_PASSWORD" in skip_payload["reason"]

    # 2. Propagating --sync-error to snapshot records errors['sync'] in latest.json
    rc_snap = local_pim.main(
        ["snapshot", "--sync-error", skip_payload["reason"], "--json"],
        env=env,
        runner=_runner,
        which=which,
    )
    assert rc_snap == 0
    snap_payload = json.loads(capsys.readouterr().out)
    assert snap_payload["errors"]["sync"] == skip_payload["reason"]

    # 3. With PIM_CALDAV_PASSWORD set (even starting with '$'), sync proceeds normally
    env_with_secret = {**env, "PIM_CALDAV_PASSWORD": "$uperSecretCal"}
    rc_ok = local_pim.main(
        ["sync", "--skip-missing-secrets", "--json"],
        env=env_with_secret,
        runner=_runner,
        which=which,
    )
    assert rc_ok == 0
    assert len(called) == 1
    ok_payload = json.loads(capsys.readouterr().out)
    assert ok_payload["synced"] is True
    assert ok_payload["skipped"] is False

    # 4. Read-only policy violation MUST still exit 2 even when --skip-missing-secrets is passed
    conf.write_text(
        "storage remote_cal { type caldav; url https://cal.example.org; password { cmd printenv PIM_CALDAV_PASSWORD } }\n",
        encoding="utf-8",
    )
    rc_policy = local_pim.main(
        ["sync", "--skip-missing-secrets", "--json"],
        env=env,
        runner=_runner,
        which=which,
    )
    assert rc_policy == 2
    assert json.loads(capsys.readouterr().out)["policy_violation"] is True


def test_recap_surfaces_degraded_errors_upcoming_lookahead_and_corrupt_snapshot(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Phase 20 T4-e: morning/evening recaps surface upcoming events and degraded PIM cleanly."""
    env, lifeos = _make_fake_env(tmp_path)
    snap_path = lifeos / "PIM" / "state" / "latest.json"
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    snap_path.write_text(
        json.dumps(
            {
                "configured": True,
                "calendar": {
                    "configured": True,
                    "today": [
                        {
                            "start-long": "2026-12-25 09:00",
                            "end-long": "2026-12-25 09:30",
                            "title": "Standup",
                        }
                    ],
                    "upcoming": [
                        {
                            "start-long": "2026-12-25 09:00",
                            "end-long": "2026-12-25 09:30",
                            "title": "Standup",
                        },
                        {
                            "start-long": "2026-12-26 10:00",
                            "end-long": "2026-12-26 11:00",
                            "title": "Tomorrow Review",
                            "location": "Studio",
                        },
                    ],
                },
                "mail": {"configured": True, "envelopes": [], "unread_count": 0},
                "errors": {
                    "mail": "himalaya envelope list failed: IMAP auth failed",
                    "sync": "Missing credential(s): PIM_CALDAV_PASSWORD",
                },
            }
        ),
        encoding="utf-8",
    )

    rc_det = local_pim.main(
        ["recap", "--style", "detailed", "--no-refresh", "--json"],
        env=env,
        which=_fake_which({}),
    )
    assert rc_det == 0
    det = json.loads(capsys.readouterr().out)
    assert det["degraded"] is True
    assert det["error_sources"] == ["mail", "sync"]
    assert "Today calendar events:" in det["markdown"]
    assert "Upcoming calendar events:" in det["markdown"]
    assert "Tomorrow Review @ Studio" in det["markdown"]
    assert "PIM degraded (affected sources: mail, sync):" in det["markdown"]
    assert "IMAP auth failed" in det["markdown"]

    rc_cmp = local_pim.main(
        ["recap", "--style", "compact", "--no-refresh", "--json"],
        env=env,
        which=_fake_which({}),
    )
    assert rc_cmp == 0
    cmp = json.loads(capsys.readouterr().out)
    assert cmp["degraded"] is True
    assert cmp["error_sources"] == ["mail", "sync"]
    assert "**Upcoming calendar:**" in cmp["markdown"]
    assert "Tomorrow Review" in cmp["markdown"]
    assert "**PIM status:** degraded (mail, sync)" in cmp["markdown"]

    # Corrupt latest.json on --no-refresh -> degraded snapshot recap rather than silent empty
    snap_path.write_text("{corrupt-json", encoding="utf-8")
    rc_corrupt = local_pim.main(
        ["recap", "--style", "compact", "--no-refresh", "--json"],
        env=env,
        which=_fake_which({}),
    )
    assert rc_corrupt == 0
    corrupt = json.loads(capsys.readouterr().out)
    assert corrupt["degraded"] is True
    assert corrupt["error_sources"] == ["snapshot"]
    assert "degraded (snapshot)" in corrupt["markdown"]


def test_pim_dagu_dags_least_privilege_secrets_and_no_refresh_rituals() -> None:
    """Phase 20 T4-a & T4-e: PIM secrets scoped strictly to pim-sync-local.yaml; rituals read cached snapshot."""
    import yaml

    repo_root = Path(__file__).resolve().parents[2]
    dagu_root = repo_root / "config" / "workflows"

    base_doc = yaml.safe_load((dagu_root / "base.yaml").read_text(encoding="utf-8"))
    base_secret_names = {s["name"] for s in (base_doc.get("secrets") or []) if isinstance(s, dict)}
    assert base_secret_names.isdisjoint(local_pim.PIM_SECRET_ENV_VARS), (
        "PIM secrets must NEVER be placed globally in base.yaml"
    )

    pim_sync_doc = yaml.safe_load(
        (dagu_root / "dags" / "pim-sync-local.yaml").read_text(encoding="utf-8")
    )
    pim_secret_names = {
        s["name"] for s in (pim_sync_doc.get("secrets") or []) if isinstance(s, dict)
    }
    assert set(local_pim.PIM_SECRET_ENV_VARS).issubset(pim_secret_names)
    assert "MYPAI_GATEWAY_TOKEN" in pim_secret_names
    pim_sync_text = (dagu_root / "dags" / "pim-sync-local.yaml").read_text(encoding="utf-8")
    assert "--skip-missing-secrets" in pim_sync_text
    assert "--sync-error" in pim_sync_text

    for ritual in ("morning-brief.yaml", "evening-review.yaml"):
        ritual_text = (dagu_root / "dags" / ritual).read_text(encoding="utf-8")
        ritual_doc = yaml.safe_load(ritual_text)
        ritual_secrets = {
            s["name"] for s in (ritual_doc.get("secrets") or []) if isinstance(s, dict)
        }
        assert ritual_secrets.isdisjoint(local_pim.PIM_SECRET_ENV_VARS)
        assert "--no-refresh" in ritual_text


def test_doctor_warns_on_degraded_snapshot_and_gateway_without_leaking_secrets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env, lifeos = _make_fake_env(tmp_path)
    secret_val = "TOP_SECRET_DOCTOR_CHECK_XYZ"
    env["PIM_IMAP_PASSWORD"] = secret_val
    snap_path = lifeos / "PIM" / "state" / "latest.json"
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    snap_path.write_text(
        json.dumps(
            {
                "configured": True,
                "generated_at": "2026-12-25T00:00:00Z",
                "calendar": {"today": [], "upcoming": []},
                "mail": {"envelopes": [], "unread_count": 0},
                "contacts": {"count": 0},
                "errors": {"mail": "IMAP auth failed"},
            }
        ),
        encoding="utf-8",
    )

    def fake_gw_degraded(
        url: str, headers: Any, timeout_s: float
    ) -> tuple[int, dict[str, Any] | None]:
        return 200, {"configured": True, "degraded": True, "error_sources": ["mail"]}

    rc = local_pim.main(
        ["doctor", "--json"],
        env=env,
        which=_fake_which(
            {
                "himalaya": "/usr/bin/himalaya",
                "pimsync": "/usr/bin/pimsync",
                "khal": "/usr/bin/khal",
                "khard": "/usr/bin/khard",
            }
        ),
        http_get=fake_gw_degraded,
    )
    assert rc == 0
    raw = capsys.readouterr().out
    assert secret_val not in raw
    payload = json.loads(raw)
    assert payload["snapshot"]["degraded"] is True
    assert payload["snapshot"]["error_sources"] == ["mail"]
    assert payload["gateway"]["degraded"] is True
    assert payload["gateway"]["error_sources"] == ["mail"]
    checks_by_name = {c["name"]: c for c in payload["checks"]}
    assert checks_by_name["snapshot:latest"]["status"] == "warn"
    assert "degraded=[mail]" in checks_by_name["snapshot:latest"]["detail"]
    assert checks_by_name["gateway:pim_summary"]["status"] == "warn"
    assert "degraded=[mail]" in checks_by_name["gateway:pim_summary"]["detail"]
