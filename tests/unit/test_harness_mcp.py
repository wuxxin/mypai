"""Unit tests for harness-mcp cross-harness visibility & switchable privacy policy."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mypai.mcp.harness import HarnessPolicy, _parse_omp_json_stdout, create_server


def test_sanitized_policy_blocks_agent_private_by_default(tmp_path: Path) -> None:
    home = tmp_path / "home"
    code_dir = home / "agent-shared" / "code" / "mypai"
    research_dir = home / "agent-shared" / "research"
    lifeos_dir = home / "agent-private" / "lifeos"
    other_dir = home / "other"
    for d in (code_dir, research_dir, lifeos_dir, other_dir):
        d.mkdir(parents=True)

    policy = HarnessPolicy.load(
        scope="sanitized",
        cli_allow_lifeos=False,
        config_path=tmp_path / "missing.yml",
        home_dir=home,
        environ={},
    )
    assert policy.allow_lifeos_delegate is False
    assert policy.check_omp_cwd(str(code_dir)) == code_dir.resolve()
    assert policy.check_omp_cwd(str(research_dir)) == research_dir.resolve()

    with pytest.raises(ToolError, match="allow_lifeos_delegate"):
        policy.check_omp_cwd(str(lifeos_dir))

    with pytest.raises(ToolError, match="outside allowed_cwds"):
        policy.check_omp_cwd(str(other_dir))


def test_sanitized_policy_switchable_via_cli_env_and_yaml(tmp_path: Path) -> None:
    home = tmp_path / "home"
    lifeos_dir = home / "agent-private" / "lifeos"
    lifeos_dir.mkdir(parents=True)

    # 1. CLI flag switch
    p_cli = HarnessPolicy.load(
        scope="sanitized",
        cli_allow_lifeos=True,
        config_path=tmp_path / "missing.yml",
        home_dir=home,
        environ={},
    )
    assert p_cli.allow_lifeos_delegate is True
    assert p_cli.check_omp_cwd(str(lifeos_dir)) == lifeos_dir.resolve()

    # 2. Env var switch
    p_env = HarnessPolicy.load(
        scope="sanitized",
        cli_allow_lifeos=False,
        config_path=tmp_path / "missing.yml",
        home_dir=home,
        environ={"HARNESS_ALLOW_LIFEOS_DELEGATE": "1"},
    )
    assert p_env.allow_lifeos_delegate is True
    assert p_env.check_omp_cwd(str(lifeos_dir)) == lifeos_dir.resolve()

    # 3. YAML config switch
    cfg = tmp_path / "harness-mcp.yml"
    cfg.write_text("allow_lifeos_delegate: true\n", encoding="utf-8")
    p_yaml = HarnessPolicy.load(
        scope="sanitized",
        cli_allow_lifeos=False,
        config_path=cfg,
        home_dir=home,
        environ={},
    )
    assert p_yaml.allow_lifeos_delegate is True
    assert p_yaml.check_omp_cwd(str(lifeos_dir)) == lifeos_dir.resolve()


def test_local_scope_always_allows_lifeos_and_registers_tools(tmp_path: Path) -> None:
    home = tmp_path / "home"
    lifeos_dir = home / "agent-private" / "lifeos"
    lifeos_dir.mkdir(parents=True)

    policy = HarnessPolicy.load(
        scope="local",
        config_path=tmp_path / "missing.yml",
        home_dir=home,
        environ={},
    )
    assert policy.allow_lifeos_delegate is True
    assert policy.check_omp_cwd(str(lifeos_dir)) == lifeos_dir.resolve()

    server = create_server(policy=policy)
    tools = {t.name for t in server._tool_manager.list_tools()}
    assert tools == {
        "harness_policy",
        "list_active_harnesses",
        "run_omp",
        "run_agy",
        "antigravity_conversations",
    }


def test_parse_omp_json_stdout() -> None:
    raw = "\n".join(
        [
            json.dumps({"type": "session_start"}),
            json.dumps(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "provider": "llama.cpp",
                        "model": "qwen3.8-flash-next",
                        "content": [{"type": "text", "text": "hello from omp"}],
                        "stopReason": "stop",
                        "usage": {"input": 40, "output": 12, "cacheRead": 10},
                    },
                }
            ),
        ]
    )
    parsed = _parse_omp_json_stdout(raw)
    assert parsed["text"] == "hello from omp"
    assert parsed["model"] == "llama.cpp/qwen3.8-flash-next"
    assert parsed["stop_reason"] == "stop"
    assert parsed["usage"] == {"input": 40, "output": 12, "cache_read": 10}
