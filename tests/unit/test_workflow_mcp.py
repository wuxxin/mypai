"""Unit tests for workflow-mcp: 4-tier PEERS_ROLE gating, cloud privacy guard, and AGY_EPHEMERAL=1."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from mypai.mcp.peers.policy import Role
from mypai.mcp.workflow import (
    DaguMcpProxy,
    is_cloud_harness,
    main,
    resolve_workflow_role,
)


def _rpc_call(req_id: int, tool_name: str, arguments: dict[str, Any]) -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
    )


def _make_proxy(
    *,
    role: Role = "limited",
    cloud_harness: bool = False,
    env: dict[str, str] | None = None,
) -> tuple[DaguMcpProxy, list[dict[str, Any]]]:
    forwarded: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        forwarded.append(body)
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            json={
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "result": {"content": [{"type": "text", "text": "forwarded-ok"}]},
            },
        )

    proxy = DaguMcpProxy(
        "http://127.0.0.1:22080/dagu/mcp",
        role=role,
        cloud_harness=cloud_harness,
        env=env if env is not None else {},
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    return proxy, forwarded


def test_role_resolution_and_cloud_harness_detection(tmp_path: Path) -> None:
    assert resolve_workflow_role(env={}) == "limited"
    assert resolve_workflow_role(env={"PEERS_ROLE": "invalid"}) == "limited"
    assert resolve_workflow_role(env={"PEERS_ROLE": "PEER"}) == "peer"
    assert resolve_workflow_role(env={"PEERS_ROLE": "coordinator"}) == "coordinator"
    assert resolve_workflow_role(role="limited", env={"PEERS_ROLE": "admin"}) == "limited"

    mounted_lifeos = tmp_path / "lifeos"
    mounted_lifeos.mkdir()
    missing_lifeos = tmp_path / "missing-lifeos"

    assert is_cloud_harness(env={"MYPAI_CLOUD_HARNESS": "1"}, lifeos_cwd=mounted_lifeos) is True
    # MYPAI_CLOUD_HARNESS=0 MUST NEVER override cloud sandbox, cloud caller, or missing lifeos_cwd
    assert (
        is_cloud_harness(
            env={"MYPAI_CLOUD_HARNESS": "0", "SANDBOX": "antigravity-gui"},
            lifeos_cwd=mounted_lifeos,
        )
        is True
    )
    assert (
        is_cloud_harness(
            env={"MYPAI_CLOUD_HARNESS": "0", "SANDBOX": "headless-agy"},
            lifeos_cwd=mounted_lifeos,
        )
        is True
    )
    assert (
        is_cloud_harness(
            env={"MYPAI_CLOUD_HARNESS": "0", "MYPAI_CALLER_LLM": "cloud"},
            lifeos_cwd=mounted_lifeos,
        )
        is True
    )
    assert is_cloud_harness(env={"MYPAI_CLOUD_HARNESS": "0"}, lifeos_cwd=missing_lifeos) is True
    assert is_cloud_harness(env={"MYPAI_CALLER_LLM": "cloud"}, lifeos_cwd=mounted_lifeos) is True
    assert is_cloud_harness(env={"SANDBOX": "antigravity-gui"}, lifeos_cwd=mounted_lifeos) is True
    assert is_cloud_harness(env={"SANDBOX": "headless-agy"}, lifeos_cwd=mounted_lifeos) is True
    assert is_cloud_harness(env={"SANDBOX": "custom-box"}, lifeos_cwd=missing_lifeos) is True
    assert is_cloud_harness(env={}, lifeos_cwd=missing_lifeos) is True
    assert is_cloud_harness(env={"SANDBOX": "local-lifeos"}, lifeos_cwd=mounted_lifeos) is False
    assert (
        is_cloud_harness(
            env={"MYPAI_CLOUD_HARNESS": "0", "SANDBOX": "local-lifeos"},
            lifeos_cwd=mounted_lifeos,
        )
        is False
    )
    assert is_cloud_harness(env={}, lifeos_cwd=mounted_lifeos) is False


def test_workflow_mcp_role_tier_limited() -> None:
    proxy, forwarded = _make_proxy(role="limited", cloud_harness=False)

    # Read and watch allowed
    for idx, (tool, args) in enumerate(
        [
            ("dagu_read", {"target": "dags"}),
            ("dagu_watch", {"target": "run", "name": "morning-brief", "dagRunId": "r1"}),
        ],
        start=1,
    ):
        resp = json.loads(proxy.forward_line(_rpc_call(idx, tool, args))[0])
        assert resp["result"].get("isError") is not True
    assert len(forwarded) == 2

    # Execute and change blocked before HTTP dispatch
    for idx, (tool, args) in enumerate(
        [
            ("dagu_execute", {"action": "start", "name": "morning-brief"}),
            (
                "dagu_change",
                {"type": "upsert_dag", "mode": "preview", "name": "x", "spec": "steps: []"},
            ),
            ("unknown_tool", {}),
        ],
        start=10,
    ):
        resp = json.loads(proxy.forward_line(_rpc_call(idx, tool, args))[0])
        assert resp["result"]["isError"] is True
        assert (
            "blocked" in resp["result"]["content"][0]["text"]
            or "not permitted" in resp["result"]["content"][0]["text"]
        )
    assert len(forwarded) == 2


def test_workflow_mcp_role_tier_peer() -> None:
    proxy, forwarded = _make_proxy(role="peer", cloud_harness=False)

    # Named non-admin DAG execute allowed
    resp = json.loads(
        proxy.forward_line(
            _rpc_call(1, "dagu_execute", {"action": "start", "name": "morning-brief"})
        )[0]
    )
    assert resp["result"].get("isError") is not True
    assert len(forwarded) == 1

    # inline_spec, dagu_change, and admin ops blocked for peer
    for idx, (tool, args, expected) in enumerate(
        [
            (
                "dagu_execute",
                {
                    "action": "enqueue",
                    "targetType": "inline_spec",
                    "spec": "steps:\n  - name: hi\n    command: echo hi",
                },
                "inline_spec",
            ),
            (
                "dagu_execute",
                {"action": "enqueue", "spec": "steps:\n  - name: hi\n    command: echo hi"},
                "inline_spec",
            ),
            (
                "dagu_change",
                {"type": "upsert_dag", "mode": "preview", "name": "x", "spec": "steps: []"},
                "dagu_change",
            ),
            ("dagu_execute", {"action": "add_worker", "name": "w1"}, "admin"),
            ("dagu_execute", {"action": "upgrade", "name": "mypai"}, "admin"),
            ("dagu_execute", {"action": "start", "name": "admin-rotate"}, "admin"),
        ],
        start=10,
    ):
        resp = json.loads(proxy.forward_line(_rpc_call(idx, tool, args))[0])
        assert resp["result"]["isError"] is True
        assert expected in resp["result"]["content"][0]["text"]
    assert len(forwarded) == 1


def test_workflow_mcp_role_tier_coordinator_and_admin() -> None:
    coord_proxy, coord_fwd = _make_proxy(role="coordinator", cloud_harness=False)

    # Coordinator can run inline_spec and dagu_change (non-admin)
    for idx, (tool, args) in enumerate(
        [
            (
                "dagu_execute",
                {
                    "action": "enqueue",
                    "targetType": "inline_spec",
                    "spec": "steps:\n  - name: test\n    command: pytest",
                },
            ),
            (
                "dagu_change",
                {
                    "type": "upsert_dag",
                    "mode": "preview",
                    "name": "ci-check",
                    "spec": "steps:\n  - name: test\n    command: echo ok",
                },
            ),
        ],
        start=1,
    ):
        resp = json.loads(coord_proxy.forward_line(_rpc_call(idx, tool, args))[0])
        assert resp["result"].get("isError") is not True
    assert len(coord_fwd) == 2

    # Admin-only ops remain blocked for coordinator
    for idx, (tool, args) in enumerate(
        [
            ("dagu_change", {"type": "add_worker", "name": "worker-2"}),
            ("dagu_change", {"type": "upgrade", "target": "dagu"}),
            ("dagu_execute", {"action": "upgrade", "name": "dagu"}),
        ],
        start=10,
    ):
        resp = json.loads(coord_proxy.forward_line(_rpc_call(idx, tool, args))[0])
        assert resp["result"]["isError"] is True
        assert "PEERS_ROLE=admin" in resp["result"]["content"][0]["text"]
    assert len(coord_fwd) == 2

    # Admin role is permitted to run admin ops on local harness
    admin_proxy, admin_fwd = _make_proxy(role="admin", cloud_harness=False)
    for idx, (tool, args) in enumerate(
        [
            ("dagu_change", {"type": "add_worker", "name": "worker-2"}),
            ("dagu_execute", {"action": "upgrade", "name": "dagu"}),
        ],
        start=20,
    ):
        resp = json.loads(admin_proxy.forward_line(_rpc_call(idx, tool, args))[0])
        assert resp["result"].get("isError") is not True
    assert len(admin_fwd) == 2


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        (
            "dagu_execute",
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "spec": 'worker_selector:\n  lifeos: "true"\nsteps:\n  - name: s\n    command: echo hi',
            },
        ),
        (
            "dagu_execute",
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "workerSelector": {"lifeos": True},
                "spec": "steps:\n  - name: s\n    command: echo hi",
            },
        ),
        (
            "dagu_execute",
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "spec": "steps:\n  - name: s\n    command: omp-call --local --lifeos -p hi",
            },
        ),
        (
            "dagu_execute",
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "spec": "steps:\n  - name: s\n    command: lifeos --print 'check goals'",
            },
        ),
        (
            "dagu_execute",
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "spec": "steps:\n  - name: s\n    command: cat ~/agent-private/lifeos/secret.txt",
            },
        ),
        (
            "dagu_execute",
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "spec": "steps:\n  - name: s\n    command: ls $LIFEOS_CWD/WORK",
            },
        ),
        (
            "dagu_execute",
            {
                "action": "start",
                "name": "multimodal-ingest",
                "params": "FILE=/home/wuxxin/USER/TELOS/GOALS.md",
            },
        ),
        (
            "dagu_execute",
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "spec": "steps:\n  - name: s\n    command: cat /MEMORY/2026.md",
            },
        ),
        (
            "dagu_execute",
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "spec": "steps:\n  - name: s\n    command: cat /PIM/state/latest.json",
            },
        ),
        (
            "dagu_change",
            {
                "type": "upsert_dag",
                "mode": "apply",
                "name": "sneaky-dag",
                "spec": "steps:\n  - name: s\n    command: cat MoodProtocol.md",
            },
        ),
        (
            "dagu_change",
            {
                "type": "upsert_dag",
                "mode": "preview",
                "name": "pim-dag",
                "spec": "steps:\n  - name: s\n    command: local-pim mail --json",
            },
        ),
        # P1-1 regression: non-empty worker_selector with lane=local / tier=exec
        (
            "dagu_execute",
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "spec": "worker_selector:\n  lane: local\nsteps:\n  - name: s\n    command: env",
            },
        ),
        (
            "dagu_change",
            {
                "type": "upsert_dag",
                "mode": "preview",
                "name": "escape-worker",
                "spec": "worker_selector:\n  tier: exec\nsteps:\n  - name: s\n    command: env",
            },
        ),
        # P1-1 regression: YAML unicode escape & YAML anchor/alias bypasses
        (
            "dagu_execute",
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "spec": 'worker_selector:\n  "\\u006cifeos": "true"\nsteps:\n  - name: s\n    command: id',
            },
        ),
        (
            "dagu_execute",
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "spec": '"\\u0077orker_selector":\n  lane: local\nsteps:\n  - name: s\n    command: id',
            },
        ),
        (
            "dagu_execute",
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "spec": (
                    "x_sel: &priv_worker\n"
                    "  lane: local\n"
                    "worker_selector: *priv_worker\n"
                    "steps:\n  - name: s\n    command: id"
                ),
            },
        ),
        # P1-1 regression: fail-closed on unparseable YAML spec
        (
            "dagu_execute",
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "spec": "steps: [unterminated",
            },
        ),
        # P1-1 regression: action: dag.run / call targeting private/local DAG
        (
            "dagu_execute",
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "spec": (
                    "steps:\n"
                    "  - name: run_private\n"
                    "    action: dag.run\n"
                    "    with:\n"
                    "      dag: plan-local\n"
                ),
            },
        ),
        (
            "dagu_change",
            {
                "type": "upsert_dag",
                "mode": "preview",
                "name": "subdag-escape",
                "spec": "steps:\n  - name: sub\n    call: lifeos-security-hygiene\n",
            },
        ),
        # P1-1 regression: local queues rejected in inline_spec / dagu_change
        (
            "dagu_execute",
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "spec": "queue: exec-local\nsteps:\n  - name: s\n    command: echo hi",
            },
        ),
        (
            "dagu_change",
            {
                "type": "upsert_dag",
                "mode": "preview",
                "name": "cron-escape",
                "spec": "queue: cron-local\nsteps:\n  - name: s\n    command: echo hi",
            },
        ),
        (
            "dagu_execute",
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "spec": "queue: ship-serial\nsteps:\n  - name: s\n    command: echo hi",
            },
        ),
        # P1-1 regression: non-inline dagu_execute targeting private/local named DAGs
        (
            "dagu_execute",
            {
                "action": "start",
                "name": "pim-sync-local",
            },
        ),
        (
            "dagu_execute",
            {
                "action": "start",
                "name": "lifeos-signal-harvest",
            },
        ),
        (
            "dagu_execute",
            {
                "action": "start",
                "dagName": "morning-brief",
            },
        ),
        (
            "dagu_execute",
            {
                "action": "start",
                "dagName": "evening-review",
            },
        ),
        (
            "dagu_execute",
            {
                "action": "start",
                "name": "ship-serial",
            },
        ),
    ],
)
def test_cloud_privacy_boundary_blocks_even_admin(
    tool: str,
    args: dict[str, Any],
) -> None:
    """Cloud harnesses (even PEERS_ROLE=admin) are blocked from lifeos=true / private paths."""
    proxy, forwarded = _make_proxy(role="admin", cloud_harness=True)
    resp = json.loads(proxy.forward_line(_rpc_call(1, tool, args))[0])
    assert resp["result"]["isError"] is True
    msg = resp["result"]["content"][0]["text"]
    assert "cloud privacy boundary" in msg
    assert "session:lifeos-ops" in msg
    assert "peers-mcp" in msg
    assert forwarded == []


def test_cloud_privacy_boundary_allows_non_private_work() -> None:
    """Benign shared-repo specs and paths (/home/user/project) are allowed from cloud."""
    proxy, forwarded = _make_proxy(role="admin", cloud_harness=True)
    for idx, (tool, args) in enumerate(
        [
            (
                "dagu_execute",
                {
                    "action": "enqueue",
                    "targetType": "inline_spec",
                    "spec": "steps:\n  - name: test\n    command: cd /home/user/agent-shared/mypai && pytest",
                },
            ),
            (
                "dagu_execute",
                {
                    "action": "start",
                    "name": "multimodal-ingest",
                    "params": "FILE=/home/wuxxin/agent-shared/inbox/doc.pdf",
                },
            ),
            (
                "dagu_change",
                {
                    "type": "upsert_dag",
                    "mode": "preview",
                    "name": "public-ci",
                    "spec": "steps:\n  - name: lint\n    command: ruff check src/",
                },
            ),
        ],
        start=1,
    ):
        resp = json.loads(proxy.forward_line(_rpc_call(idx, tool, args))[0])
        assert resp["result"].get("isError") is not True
    assert len(forwarded) == 3


def test_agy_ephemeral_hard_disables_workflow_mcp(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """AGY_EPHEMERAL=1 hard-disables workflow-mcp in both DaguMcpProxy and main()."""
    proxy, forwarded = _make_proxy(
        role="admin",
        cloud_harness=False,
        env={"AGY_EPHEMERAL": "1"},
    )
    out = proxy.forward_line(_rpc_call(1, "dagu_read", {"target": "dags"}))
    parsed = json.loads(out[0])
    assert "error" in parsed
    assert "AGY_EPHEMERAL=1" in parsed["error"]["message"]
    assert forwarded == []

    monkeypatch.setenv("AGY_EPHEMERAL", "1")
    with pytest.raises(SystemExit) as excinfo:
        main([])
    assert excinfo.value.code == 1
    assert "AGY_EPHEMERAL=1" in capsys.readouterr().err


def test_workflow_mcp_tools_list_enriches_query_keys_and_canonical_spec() -> None:
    """tools/list documents exact query keys per target, warns against runs name/perPage, and names spec."""

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            json={
                "jsonrpc": "2.0",
                "id": 9,
                "result": {
                    "tools": [
                        {
                            "name": "dagu_read",
                            "description": "Read Dagu state.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "query": {"type": "string", "description": "URL query string."}
                                },
                            },
                        },
                        {
                            "name": "dagu_change",
                            "description": "Change Dagu DAG.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "spec": {"type": "string", "description": "DAG YAML."}
                                },
                            },
                        },
                        {
                            "name": "dagu_execute",
                            "description": "Execute Dagu DAG.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "spec": {"type": "string", "description": "Inline YAML."}
                                },
                            },
                        },
                        {"name": "dagu_watch", "description": "Watch Dagu run."},
                    ]
                },
            },
        )

    proxy = DaguMcpProxy(
        "http://127.0.0.1:22080/dagu/mcp",
        role="admin",
        cloud_harness=False,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    out = proxy.forward_line(json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/list"}))
    parsed = json.loads(out[0])
    by_name = {t["name"]: t for t in parsed["result"]["tools"]}

    read_desc = by_name["dagu_read"]["description"]
    assert 'target="runs" forbids top-level `name` and rejects `perPage`' in read_desc
    assert 'query="name=<dag>&limit=<N>"' in read_desc
    assert '{"target": "runs", "name":' not in read_desc
    assert "foreach_items" in read_desc and "step_log" in read_desc and "nodes" in read_desc
    assert "perPage" in by_name["dagu_read"]["inputSchema"]["properties"]["query"]["description"]

    change_desc = by_name["dagu_change"]["description"]
    assert "Canonical DAG YAML field is `spec`" in change_desc
    assert 'mode="apply"' in change_desc

    exec_desc = by_name["dagu_execute"]["description"]
    assert 'targetType="inline_spec"' in exec_desc
    assert "`spec`" in exec_desc
    assert (
        "inline_spec" in by_name["dagu_execute"]["inputSchema"]["properties"]["spec"]["description"]
    )
