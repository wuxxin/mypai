"""Unit tests for `mypai.cli.llm_judge` and `bin/llm-judge`."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from mypai.cli import llm_judge

REPO_ROOT = Path(__file__).resolve().parents[2]
LLM_JUDGE_BIN = REPO_ROOT / "bin" / "llm-judge"


def _mock_sync_client(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_llm_judge_bin_help() -> None:
    res = subprocess.run(
        [sys.executable, str(LLM_JUDGE_BIN), "--help"], capture_output=True, text=True
    )
    assert res.returncode == 0
    assert "llm-judge --criterion TEXT" in res.stdout
    assert "--always-zero" in res.stdout
    assert "--base-url" in res.stdout


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--input", "hello"],
        ["--criterion", "   ", "--input", "hello"],
        ["--criterion", "ok?", "--role", "invalid", "--input", "hello"],
        ["--criterion", "ok?", "--timeout", "0", "--input", "hello"],
        ["--criterion", "ok?", "--timeout", "abc", "--input", "hello"],
        ["--criterion", "ok?", "--temperature", "nope", "--input", "hello"],
        ["--criterion", "ok?", "--max-tokens", "0", "--input", "hello"],
        ["--criterion", "ok?", "--reasoning-budget", "-1", "--input", "hello"],
        ["--criterion", "ok?", "--reasoning-budget", "abc", "--input", "hello"],
        ["--criterion", "ok?", "--unknown-flag", "x"],
        ["--criterion", "ok?", "unexpected-positional"],
    ],
)
def test_llm_judge_invalid_cli_args_exit_2(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    rc = llm_judge.main(argv)
    assert rc == 2
    assert "ERROR:" in capsys.readouterr().err


def test_llm_judge_pass_fail_uncertain_exit_codes_and_request_contract(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("PRINCIPAL_GATEWAY_TOKEN", raising=False)
    seen: list[dict[str, Any]] = []

    def make_handler(reply_obj: dict[str, Any]) -> Any:
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(
                {
                    "url": str(request.url),
                    "client_id": request.headers.get("x-client-id"),
                    "call_id": request.headers.get("x-mypai-call-id"),
                    "body": json.loads(request.content.decode("utf-8")),
                }
            )
            return httpx.Response(
                200,
                json={
                    "model": "nanbeige4.3-3b",
                    "choices": [
                        {"message": {"role": "assistant", "content": json.dumps(reply_obj)}}
                    ],
                    "usage": {"prompt_tokens": 42, "completion_tokens": 18},
                },
            )

        return handler

    # 1. pass -> exit 0
    rc_pass = llm_judge.main(
        [
            "--criterion",
            "Contains valid greeting",
            "--input",
            "Hello world",
            "--context",
            "English test",
            "--base-url",
            "http://127.0.0.1:21080",
            "--timeout",
            "15",
            "--client-id",
            "dagu",
            "--json",
        ],
        http_client=_mock_sync_client(
            make_handler(
                {
                    "verdict": "PASS",
                    "confidence": 0.95,
                    "reason": "Greeting matches criterion.",
                    "details": {"matched": True},
                }
            )
        ),
    )
    assert rc_pass == 0
    out_pass = json.loads(capsys.readouterr().out)
    assert out_pass == {
        "verdict": "pass",
        "confidence": 0.95,
        "reason": "Greeting matches criterion.",
        "details": {"matched": True},
    }
    assert seen[-1]["url"] == "http://127.0.0.1:21080/v1/chat/completions"
    assert seen[-1]["client_id"] == "dagu"
    assert seen[-1]["body"]["model"] == "nanbeige4.3-3b"
    assert seen[-1]["body"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert seen[-1]["body"]["response_format"]["type"] == "json_schema"
    assert (
        seen[-1]["body"]["response_format"]["json_schema"]["schema"]["additionalProperties"]
        is False
    )

    # 2. fail -> exit 1
    rc_fail = llm_judge.main(
        ["--criterion", "Must pass", "--input", "bad"],
        http_client=_mock_sync_client(
            make_handler({"verdict": "fail", "confidence": 0.8, "reason": "Did not pass."})
        ),
    )
    assert rc_fail == 1
    out_fail = json.loads(capsys.readouterr().out)
    assert out_fail == {
        "verdict": "fail",
        "confidence": 0.8,
        "reason": "Did not pass.",
        "details": {},
    }

    # 3. uncertain -> exit 2
    rc_unc = llm_judge.main(
        ["--criterion", "Must pass", "-"],
        http_client=_mock_sync_client(
            make_handler(
                {"verdict": "uncertain", "confidence": 0.4, "reason": "Insufficient context."}
            )
        ),
        stdin_text="ambiguous input",
    )
    assert rc_unc == 2
    out_unc = json.loads(capsys.readouterr().out)
    assert out_unc["verdict"] == "uncertain"

    # 4. --always-zero overrides fail & uncertain exit codes to 0
    rc_az = llm_judge.main(
        ["--criterion", "Must pass", "--input", "bad", "--always-zero"],
        http_client=_mock_sync_client(
            make_handler({"verdict": "fail", "confidence": 0.9, "reason": "Failed check."})
        ),
    )
    assert rc_az == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == "fail"


def test_llm_judge_clamps_confidence_and_handles_fenced_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("PRINCIPAL_GATEWAY_TOKEN", raising=False)

    fenced_high = (
        "```json\n"
        '{"verdict": "pass", "confidence": 1.45, "reason": "Clamped high", "details": {"k": 1}}\n'
        "```"
    )
    fenced_low = (
        "```\n"
        '{"verdict": "fail", "confidence": -0.25, "reason": "Clamped low", "details": null}\n'
        "```"
    )

    for content, expected_conf, expected_rc in [(fenced_high, 1.0, 0), (fenced_low, 0.0, 1)]:

        def handler(request: httpx.Request, txt: str = content) -> httpx.Response:
            return httpx.Response(
                200,
                json={"model": "nanbeige4.3-3b", "choices": [{"message": {"content": txt}}]},
            )

        rc = llm_judge.main(
            ["--criterion", "Check", "--input", "sample"],
            http_client=_mock_sync_client(handler),
        )
        assert rc == expected_rc
        parsed = json.loads(capsys.readouterr().out)
        assert parsed["confidence"] == expected_conf
        assert isinstance(parsed["details"], dict)


@pytest.mark.parametrize(
    "bad_content",
    [
        "not json at all",
        "[]",
        '{"confidence": 0.5, "reason": "missing verdict"}',
        '{"verdict": "maybe", "confidence": 0.5, "reason": "bad verdict"}',
        '{"verdict": "pass", "confidence": true, "reason": "bool confidence"}',
        '{"verdict": "pass", "confidence": 0.8, "reason": ""}',
        '{"verdict": "pass", "confidence": 0.8, "reason": "bad details", "details": ["a"]}',
    ],
)
def test_llm_judge_schema_validation_errors_exit_2(
    bad_content: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("PRINCIPAL_GATEWAY_TOKEN", raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"model": "nanbeige4.3-3b", "choices": [{"message": {"content": bad_content}}]},
        )

    rc = llm_judge.main(
        ["--criterion", "Check", "--input", "sample", "--json"],
        http_client=_mock_sync_client(handler),
    )
    assert rc == 2
    captured = capsys.readouterr()
    assert "ERROR:" in captured.err
    err_json = json.loads(captured.out)
    assert err_json["verdict"] == "uncertain"
    assert err_json["confidence"] == 0.0
    assert "error" in err_json["details"]


def test_llm_judge_timeout_and_http_error_handling(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("PRINCIPAL_GATEWAY_TOKEN", raising=False)

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    rc_to = llm_judge.main(
        ["--criterion", "Check", "--input", "sample", "--timeout", "1.5", "--json"],
        http_client=_mock_sync_client(timeout_handler),
    )
    assert rc_to == 2
    cap_to = capsys.readouterr()
    assert "timed out" in cap_to.err
    assert json.loads(cap_to.out)["verdict"] == "uncertain"

    def http_503_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "tiny backend offline"})

    rc_503 = llm_judge.main(
        ["--criterion", "Check", "--input", "sample"],
        http_client=_mock_sync_client(http_503_handler),
    )
    assert rc_503 == 2
    assert "HTTP 503" in capsys.readouterr().err

    rc_az = llm_judge.main(
        ["--criterion", "Check", "--input", "sample", "--always-zero"],
        http_client=_mock_sync_client(http_503_handler),
    )
    assert rc_az == 0
    capsys.readouterr()


def test_llm_judge_reasoning_budget_flag_forwarded_to_router(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("PRINCIPAL_GATEWAY_TOKEN", raising=False)
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "model": "nanbeige4.3-3b",
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "verdict": "pass",
                                    "confidence": 0.9,
                                    "reason": "Checked with bounded thinking.",
                                }
                            )
                        }
                    }
                ],
            },
        )

    # 1. --reasoning-budget 256 -> reasoning_budget=256 and enable_thinking=True
    rc_pos = llm_judge.main(
        ["--criterion", "Check logic", "--input", "sample", "--reasoning-budget", "256"],
        http_client=_mock_sync_client(handler),
    )
    assert rc_pos == 0
    assert bodies[-1]["reasoning_budget"] == 256
    assert bodies[-1]["chat_template_kwargs"] == {"enable_thinking": True}
    capsys.readouterr()

    # 2. --reasoning-budget 0 -> reasoning_budget=0 and enable_thinking=False
    rc_zero = llm_judge.main(
        ["--criterion", "Check logic", "--input", "sample", "--reasoning-budget=0"],
        http_client=_mock_sync_client(handler),
    )
    assert rc_zero == 0
    assert bodies[-1]["reasoning_budget"] == 0
    assert bodies[-1]["chat_template_kwargs"] == {"enable_thinking": False}
    capsys.readouterr()
