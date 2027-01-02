"""Unit & contract tests for unified bin/mypai CLI, src/mypai/privacy.py, and zero-raw-HTTP Dagu workflows."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from mypai.cli import mypai_cli
from mypai.gateway.biofeedback import WELLTRACK_BODY_PARTS
from mypai.privacy import (
    CLOUD_WORKFLOW_PRIVACY_PATTERNS,
    contains_private_path_cue,
    is_private_path,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _make_mock_client(
    recorded: list[tuple[str, str, dict[str, str], dict[str, Any] | None]],
    response_body: dict[str, Any] | None = None,
) -> httpx.Client:
    def _handler(request: httpx.Request) -> httpx.Response:
        body: dict[str, Any] | None = None
        if request.content:
            body = json.loads(request.content.decode("utf-8"))
        recorded.append((request.method, str(request.url), dict(request.headers), body))
        return httpx.Response(200, json=response_body or {"ok": True})

    return httpx.Client(transport=httpx.MockTransport(_handler))


def test_mypai_cli_chat_starter_and_turns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    (prompts_dir / "morning-brief.md").write_text("Good morning prompt.", encoding="utf-8")
    ctx_file = tmp_path / "ctx.md"
    ctx_file.write_text("### PIM Recap\n2 events", encoding="utf-8")

    monkeypatch.setenv("MYPAI_PROMPTS_DIR", str(prompts_dir))
    monkeypatch.setenv("MYPAI_GATEWAY_TOKEN", "tok-test")
    monkeypatch.setenv("PRINCIPAL_GATEWAY_URL", "http://127.0.0.1:22085")
    monkeypatch.setenv("DAG_NAME", "morning-brief")
    monkeypatch.setenv("DAG_RUN_ID", "run-42")

    recorded: list[tuple[str, str, dict[str, str], dict[str, Any] | None]] = []
    client = _make_mock_client(recorded, {"ok": True, "turn_id": 7})
    try:
        rc = mypai_cli.main(
            [
                "chat",
                "starter",
                "--topic",
                "morning-brief",
                "--prompt-asset",
                "morning-brief.md",
                "--context-file",
                str(ctx_file),
                "--preferred-if-unsure",
                "signal",
                "--inactivity-threshold",
                "7200",
                "--from-dagu",
            ],
            client=client,
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["turn_id"] == 7
        method, url, headers, body = recorded[-1]
        assert method == "POST"
        assert url.endswith("/v1/chat/starters")
        assert headers["authorization"] == "Bearer tok-test"
        assert headers["idempotency-key"] == "workflow:morning-brief:run-42:starter"
        assert body is not None
        assert body["topic"] == "morning-brief"
        assert body["source"] == "workflow:morning-brief"
        assert "Good morning prompt." in body["precomputed_context"]
        assert "2 events" in body["precomputed_context"]

        rc2 = mypai_cli.main(
            ["chat", "turns", "--session-id", "sess-1", "--q", "invoice", "--limit", "25"],
            client=client,
        )
        assert rc2 == 0
        method2, url2, _, _ = recorded[-1]
        assert method2 == "GET"
        assert "/v1/chat/turns" in url2
        assert "session_id=sess-1" in url2
        assert "q=invoice" in url2
        assert "limit=25" in url2
    finally:
        client.close()


def test_mypai_cli_board_summary_presence_and_system(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("MYPAI_GATEWAY_TOKEN", "tok-admin")
    monkeypatch.setenv("PRINCIPAL_GATEWAY_URL", "http://127.0.0.1:22085")

    recorded: list[tuple[str, str, dict[str, str], dict[str, Any] | None]] = []
    client = _make_mock_client(recorded, {"ok": True, "counts": {"ideas": 3}})
    try:
        assert mypai_cli.main(["board", "summary", "--json"], client=client) == 0
        assert json.loads(capsys.readouterr().out)["counts"]["ideas"] == 3
        assert recorded[-1][0] == "GET"
        assert recorded[-1][1].endswith("/v1/board/summary")

        assert mypai_cli.main(["presence", "routing", "dnd"], client=client) == 0
        capsys.readouterr()
        assert recorded[-1][0] == "POST"
        assert recorded[-1][1].endswith("/v1/presence/routing")
        assert recorded[-1][3] == {"mode": "dnd"}

        assert mypai_cli.main(["system", "health"], client=client) == 0
        capsys.readouterr()
        assert recorded[-1][0] == "GET"
        assert recorded[-1][1].endswith("/health")
        assert "authorization" not in recorded[-1][2]

        assert mypai_cli.main(["system", "upgrade", "--target", "all"], client=client) == 0
        capsys.readouterr()
        assert recorded[-1][0] == "POST"
        assert recorded[-1][1].endswith("/v1/system/upgrade")
        assert recorded[-1][3] == {"target": "all"}

        assert mypai_cli.main(["system", "restart", "mypai-gateway.service"], client=client) == 0
        capsys.readouterr()
        assert recorded[-1][0] == "POST"
        assert recorded[-1][1].endswith("/v1/system/restart")
        assert recorded[-1][3] == {"unit": "mypai-gateway.service"}
    finally:
        client.close()


def test_mypai_cli_lifeos_prune_dry_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = mypai_cli.main(["lifeos", "prune", "--config-dir", str(tmp_path), "--dry-run", "--json"])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["actions_count"] == 0


def test_privacy_ssot_and_cloud_workflow_blocks() -> None:
    assert contains_private_path_cue("~/agent-private/lifeos/USER/note.md") is not None
    assert contains_private_path_cue("read $LIFEOS_CWD/PIM/latest.json") is not None
    assert contains_private_path_cue("open MoodProtocol.md") is not None
    assert contains_private_path_cue("~/agent-shared/code/mypai/README.md") is None

    assert is_private_path(Path.home() / "agent-private" / "pim" / "state.json") is True
    assert is_private_path(Path.home() / "agent-shared" / "code" / "mypai") is False

    for forbidden_cmd in ("mypai pim recap", "mypai lifeos harvest", "local-pim status"):
        assert any(pat.search(forbidden_cmd) for _, pat in CLOUD_WORKFLOW_PRIVACY_PATTERNS), (
            f"CLOUD_WORKFLOW_PRIVACY_PATTERNS must block {forbidden_cmd!r}"
        )


def test_dagu_workflows_contain_zero_raw_http_calls() -> None:
    wf_root = REPO_ROOT / "config" / "workflows"
    forbidden_patterns = (
        ("urllib.request", re.compile(r"\burllib\.request\b")),
        ("httpx", re.compile(r"\bhttpx\b")),
        ("curl", re.compile(r"\bcurl\s")),
        ("fetch()", re.compile(r"\bfetch\(")),
    )
    for yaml_path in sorted(wf_root.rglob("*.yaml")):
        text = yaml_path.read_text(encoding="utf-8")
        for label, pat in forbidden_patterns:
            assert not pat.search(text), (
                f"{yaml_path.relative_to(REPO_ROOT)} must use bin/mypai or local-media instead of raw HTTP ({label})"
            )


def test_webui_biofeedback_body_part_ids_match_gateway_ssot() -> None:
    ts_text = (REPO_ROOT / "src" / "webui" / "src" / "lib" / "biofeedback.ts").read_text(
        encoding="utf-8"
    )
    block_match = re.search(
        r"BODY_PART_ENGLISH_LABELS:[^=]*=\s*\{(.*?)\};",
        ts_text,
        re.DOTALL,
    )
    assert block_match is not None
    ts_keys = set(re.findall(r"^\s*([a-z0-9_]+)\s*:", block_match.group(1), re.MULTILINE))
    assert ts_keys == set(WELLTRACK_BODY_PARTS.keys())
