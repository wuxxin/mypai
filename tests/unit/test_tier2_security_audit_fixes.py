"""Regression tests for Tier 2 Security & Architecture Audit fixes (P0-1..3, P1-1/4/6, P2-1/2)."""

from __future__ import annotations

import asyncio
import importlib
import json
import stat
import sys
import typing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.testclient import TestClient

from mypai import privileged_profiles
from mypai.desktop import system_ops
from mypai.desktop.bridge import DesktopBridgeService
from mypai.desktop.console import resolve_open_full_url
from mypai.gateway.api import create_http_app
from mypai.gateway.config import (
    BioFeedbackConfig,
    GatewayConfig,
    NamedSessionConfig,
    load_gateway_file,
)
from mypai.gateway.context import GatewayContext
from mypai.gateway.dagu_proxy import DAGU_STREAM_IDLE_TIMEOUT_SECONDS, DaguReverseProxy
from mypai.gateway.events import UiEventBus
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.pulse_proxy import rewrite_pulse_location
from mypai.gateway.role_auth import (
    ROLE_TOKEN_ENV_VARS,
    RoleBearerAuthMiddleware,
    RoleTokenRegistry,
    sanitize_child_gateway_env,
)
from mypai.gateway.routes.workflows import build_workflow_proxy_routes
from mypai.gateway.rpc_session_base import (
    build_agy_rpc_command,
    is_lifeos_mounted_in_namespace,
    sanitize_agy_child_env,
)
from mypai.gateway.sessions import ManagedAgentSession, NamedSessionManager
from mypai.gateway.system_dispatch import (
    PRIVILEGED_PROFILES as DISPATCH_PRIVILEGED_PROFILES,
)
from mypai.gateway.system_dispatch import (
    compute_privileged_digest as dispatch_compute_privileged_digest,
)
from mypai.gateway.ui_auth import UiAuthManager
from mypai.mcp.unified import SystemRestartTarget
from mypai.media_client import LocalMediaClient

REPO_ROOT = Path(__file__).resolve().parents[2]

TOKENS: dict[str, str] = {
    "admin": "t2-admin-tok",
    "admin-cloud": "t2-admin-cloud-tok",
    "coordinator": "t2-coord-tok",
    "peer": "t2-peer-tok",
    "peer-cloud": "t2-peer-cloud-tok",
    "limited": "t2-limited-tok",
    "dagu-internal": "t2-dagu-tok",
    "desktop-bridge": "t2-bridge-tok",
}


class _StubChannel:
    name = "signal"
    sse_connected = True

    async def send_message(self, text: str, **_kw: Any) -> Any:
        del text
        return None


class _StubApprovals:
    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return []

    async def list_approvals(self, *, status: str | None = None) -> list[dict[str, Any]]:
        del status
        return []


class _StubDB:
    async def ping(self) -> bool:
        return True

    async def fetch_recent_gateway_events(self, *, limit: int = 30) -> list[dict[str, Any]]:
        del limit
        return []


def _auth_hdr(role: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {TOKENS[role]}"}
    if extra:
        headers.update(extra)
    return headers


def _make_gateway_config(tmp_path: Path, **overrides: Any) -> GatewayConfig:
    defaults: dict[str, Any] = {
        "token_admin": TOKENS["admin"],
        "token_coordinator": TOKENS["coordinator"],
        "token_peer": TOKENS["peer"],
        "token_limited": TOKENS["limited"],
        "token_dagu_internal": TOKENS["dagu-internal"],
        "token_desktop_bridge": TOKENS["desktop-bridge"],
        "ui_password": "t2-ui-password",
        "inbox_dir": tmp_path / "inbox",
        "attachments_dir": tmp_path / "attachments",
        "omp_daemon_dir": tmp_path / "omp-daemon",
    }
    defaults.update(overrides)
    return GatewayConfig(**defaults)


# ---------------------------------------------------------------------------
# P0-1: /v1/media/* strict path root allowlisting & sanitized xberg env
# ---------------------------------------------------------------------------


def test_p0_1_media_routes_reject_path_traversal_and_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    shared_dir = fake_home / "agent-shared"
    private_dir = fake_home / "agent-private" / "lifeos" / "USER"
    config_dir = fake_home / ".config" / "mypai"
    local_bin = fake_home / ".local" / "bin"
    cache_media = tmp_path / "cache-media"
    for d in (shared_dir, private_dir, config_dir, local_bin, cache_media):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("LIFEOS_CWD", str(fake_home / "agent-private" / "lifeos"))
    monkeypatch.setenv("LOCAL_MEDIA_OUTPUT_DIR", str(cache_media))

    secret_doc = private_dir / "MoodProtocol.md"
    secret_doc.write_text("TOP SECRET MOOD NOTES", encoding="utf-8")
    cfg_file = config_dir / "gateway.yml"
    cfg_file.write_text("secret: yes\n", encoding="utf-8")
    outside_audio = private_dir / "private.wav"
    outside_audio.write_bytes(b"RIFF....WAVEfmt ")

    # Escaping symlink placed inside ~/agent-shared pointing into ~/agent-private
    escaping_link = shared_dir / "escape.md"
    escaping_link.symlink_to(secret_doc)
    escaping_dir_link = shared_dir / "escape_dir"
    escaping_dir_link.symlink_to(local_bin)

    # Legitimate files inside allowed roots
    allowed_doc = shared_dir / "public.md"
    allowed_doc.write_text("Safe shared report", encoding="utf-8")
    allowed_audio = shared_dir / "clip.wav"
    allowed_audio.write_bytes(b"RIFF....WAVEfmt ")

    fake_xberg = tmp_path / "fake-xberg"
    fake_xberg.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "print(json.dumps({'result': {'content': 'OK:' + sys.argv[4], 'mime_type': 'text/markdown', 'tables': [], 'metadata': {}}}))\n",
        encoding="utf-8",
    )
    fake_xberg.chmod(fake_xberg.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("XBERG_BIN", str(fake_xberg))

    def router_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/audio/transcriptions":
            return httpx.Response(200, json={"text": "transcribed"})
        if req.url.path == "/v1/audio/speech":
            return httpx.Response(200, content=b"RIFF_TTS")
        if req.url.path == "/v1/images/generations":
            import base64

            b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")
            return httpx.Response(200, json={"data": [{"b64_json": b64}]})
        return httpx.Response(404)

    media_client = LocalMediaClient(
        base_url="http://mock-router:21080/v1",
        output_dir=cache_media,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(router_handler)),
    )
    cfg = _make_gateway_config(tmp_path)
    app = create_http_app(
        config=cfg,
        db=cast(Any, _StubDB()),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        media_client=media_client,
        probe_external_overview=False,
    )
    client = TestClient(app)

    try:
        # 1. Reject arbitrary file read on /v1/media/extract-document (even for admin & limited)
        for bad_in in (
            str(secret_doc),
            str(cfg_file),
            "/etc/passwd",
            "/proc/self/environ",
            str(escaping_link),
            str(shared_dir / ".." / "agent-private" / "lifeos" / "USER" / "MoodProtocol.md"),
        ):
            for role in ("limited", "admin"):
                r = client.post(
                    "/v1/media/extract-document",
                    headers=_auth_hdr(role),
                    json={"document_path": bad_in},
                )
                assert r.status_code == 403, (
                    f"Expected 403 for {bad_in} ({role}), got {r.status_code}"
                )

        # 2. Reject arbitrary file read on /v1/media/stt
        for bad_audio in (str(outside_audio), "/etc/passwd", str(escaping_link)):
            r = client.post(
                "/v1/media/stt",
                headers=_auth_hdr("limited"),
                json={"audio_path": bad_audio},
            )
            assert r.status_code == 403, f"Expected 403 for stt {bad_audio}, got {r.status_code}"

        # 3. Reject arbitrary file write via output_path on tts, image, extract-document
        forbidden_outputs = (
            private_dir / "pwned" / "out.wav",
            config_dir / "gateway.yml",
            local_bin / "hijacked-bin",
            escaping_dir_link / "via-symlink.bin",
            shared_dir / ".." / ".config" / "mypai" / "overwrite.yml",
        )
        for bad_out in forbidden_outputs:
            r_tts = client.post(
                "/v1/media/tts",
                headers=_auth_hdr("limited"),
                json={"text": "hello", "output_path": str(bad_out)},
            )
            assert r_tts.status_code == 403, f"Expected 403 for tts output {bad_out}"

            r_img = client.post(
                "/v1/media/image",
                headers=_auth_hdr("limited"),
                json={"prompt": "cat", "output_path": str(bad_out)},
            )
            assert r_img.status_code == 403, f"Expected 403 for image output {bad_out}"

            r_doc = client.post(
                "/v1/media/extract-document",
                headers=_auth_hdr("limited"),
                json={"document_path": str(allowed_doc), "output_path": str(bad_out)},
            )
            assert r_doc.status_code == 403, f"Expected 403 for doc output {bad_out}"

        # Verify mkdir(parents=True) never ran for disallowed paths
        assert not (private_dir / "pwned").exists()
        assert not (local_bin / "hijacked-bin").exists()
        assert not (local_bin / "via-symlink.bin").exists()

        # 4. Allowed roots succeed cleanly
        ok_doc = client.post(
            "/v1/media/extract-document",
            headers=_auth_hdr("limited"),
            json={
                "document_path": str(allowed_doc),
                "output_path": str(shared_dir / "extracted.md"),
            },
        )
        assert ok_doc.status_code == 200
        assert (shared_dir / "extracted.md").is_file()

        ok_stt = client.post(
            "/v1/media/stt",
            headers=_auth_hdr("limited"),
            json={"audio_path": str(allowed_audio)},
        )
        assert ok_stt.status_code == 200

        ok_tts = client.post(
            "/v1/media/tts",
            headers=_auth_hdr("limited"),
            json={"text": "hi", "output_path": str(cache_media / "ok.wav")},
        )
        assert ok_tts.status_code == 200
        assert (cache_media / "ok.wav").read_bytes() == b"RIFF_TTS"
    finally:
        client.close()


@pytest.mark.asyncio
async def test_p0_1_xberg_subprocess_receives_sanitized_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc_file = tmp_path / "sample.md"
    doc_file.write_text("hello", encoding="utf-8")

    # Inject all gateway secrets into process env
    leaked_secrets = {
        "MYPAI_TOKEN_ADMIN": "sec-admin",
        "MYPAI_TOKEN_DESKTOP_BRIDGE": "sec-bridge",
        "MYPAI_GATEWAY_TOKEN": "sec-gw",
        "PIM_IMAP_PASSWORD": "sec-imap",
        "PIM_CALDAV_PASSWORD": "sec-caldav",
        "PIM_CARDDAV_PASSWORD": "sec-carddav",
        "SIGNAL_OWNER_UUID": "sec-sig-uuid",
        "PRINCIPAL_GATEWAY_UI_PASSWORD": "sec-ui-pw",
        "DAGU_AUTH_BASIC_USERNAME": "sec-dagu-user",
        "DAGU_AUTH_BASIC_PASSWORD": "sec-dagu-pw",
        "MYPAI_PULSE_TOKEN": "sec-pulse",
        "PULSE_TOKEN": "sec-pulse-2",
    }
    for k, v in leaked_secrets.items():
        monkeypatch.setenv(k, v)

    fake_xberg = tmp_path / "env-probe-xberg"
    fake_xberg.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os\n"
        "seen = {k: v for k, v in os.environ.items() if k in "
        + repr(sorted(leaked_secrets.keys()))
        + "}\n"
        "print(json.dumps({'result': {'content': json.dumps(seen), 'mime_type': 'text/plain', 'tables': [], 'metadata': {}}}))\n",
        encoding="utf-8",
    )
    fake_xberg.chmod(fake_xberg.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("XBERG_BIN", str(fake_xberg))

    client = LocalMediaClient(output_dir=tmp_path / "out")
    res = await client.extract_document(str(doc_file))
    seen_env = json.loads(res["text"])
    assert seen_env == {}, f"xberg subprocess inherited gateway secrets: {seen_env}"


# ---------------------------------------------------------------------------
# P0-2: PIM_*/SIGNAL_OWNER_UUID/DAGU_AUTH_BASIC_USERNAME stripping & agy-ops namespace guard
# ---------------------------------------------------------------------------


def test_p0_2_sanitize_child_gateway_env_strips_pim_and_signal_secrets() -> None:
    parent_env = {
        "PATH": "/usr/bin",
        "MYPAI_TOKEN_ADMIN": "tok-admin",
        "MYPAI_TOKEN_PEER": "tok-peer",
        "MYPAI_TOKEN_LIMITED": "tok-limited",
        "PIM_IMAP_PASSWORD": "imap-secret-pw",
        "PIM_CALDAV_PASSWORD": "caldav-secret-pw",
        "PIM_CARDDAV_PASSWORD": "carddav-secret-pw",
        "SIGNAL_OWNER_UUID": "11111111-2222-3333-4444-555555555555",
        "DAGU_AUTH_BASIC_USERNAME": "dagu-admin",
        "DAGU_AUTH_BASIC_PASSWORD": "dagu-password",
        "PRINCIPAL_GATEWAY_UI_PASSWORD": "ui-password",
        "MYPAI_PULSE_TOKEN": "pulse-secret",
    }

    # Default strips ALL PIM passwords, SIGNAL_OWNER_UUID, DAGU_AUTH_BASIC_USERNAME
    for role in (None, "limited", "peer", "admin"):
        child = sanitize_child_gateway_env(parent_env, role=role)
        for key in (
            "PIM_IMAP_PASSWORD",
            "PIM_CALDAV_PASSWORD",
            "PIM_CARDDAV_PASSWORD",
            "SIGNAL_OWNER_UUID",
            "DAGU_AUTH_BASIC_USERNAME",
            "DAGU_AUTH_BASIC_PASSWORD",
            "MYPAI_TOKEN_ADMIN",
            "MYPAI_TOKEN_PEER",
            "MYPAI_TOKEN_LIMITED",
            "PRINCIPAL_GATEWAY_UI_PASSWORD",
            "MYPAI_PULSE_TOKEN",
        ):
            assert key not in child, f"{key} leaked for role={role!r}"

    # include_pim=True is FORBIDDEN for limited or unscoped role
    with pytest.raises(ValueError, match="include_pim=True"):
        sanitize_child_gateway_env(parent_env, role="limited", include_pim=True)
    with pytest.raises(ValueError, match="include_pim=True"):
        sanitize_child_gateway_env(parent_env, role=None, include_pim=True)

    # Explicit opt-in include_pim=True for local peer preserves PIM_* only
    pim_child = sanitize_child_gateway_env(parent_env, role="peer", include_pim=True)
    assert pim_child["PIM_IMAP_PASSWORD"] == "imap-secret-pw"
    assert pim_child["PIM_CALDAV_PASSWORD"] == "caldav-secret-pw"
    assert pim_child["PIM_CARDDAV_PASSWORD"] == "carddav-secret-pw"
    assert "SIGNAL_OWNER_UUID" not in pim_child
    assert "DAGU_AUTH_BASIC_USERNAME" not in pim_child
    assert "MYPAI_TOKEN_ADMIN" not in pim_child

    # sanitize_agy_child_env also strips PIM_*, SIGNAL_OWNER_UUID, DAGU_AUTH_BASIC_*
    agy_env = sanitize_agy_child_env(
        {**parent_env, "LIFEOS_CWD": "/home/u/agent-private/lifeos"},
        session_name="agy-ops",
    )
    for key in (
        "LIFEOS_CWD",
        "PIM_IMAP_PASSWORD",
        "PIM_CALDAV_PASSWORD",
        "PIM_CARDDAV_PASSWORD",
        "SIGNAL_OWNER_UUID",
        "DAGU_AUTH_BASIC_USERNAME",
        "MYPAI_TOKEN_ADMIN",
    ):
        assert key not in agy_env


@pytest.mark.asyncio
async def test_p0_2_agy_ops_refuses_launch_when_lifeos_mounted_and_disabled_in_gateway_yml(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. config/gateway.yml routes session:agy-ops strictly over isolated UDS socket (M22 P0-2 resolution)
    file_cfg = load_gateway_file(REPO_ROOT / "config" / "gateway.yml")
    agy_cfg = next(s for s in file_cfg.sessions if s.name == "agy-ops")
    assert agy_cfg.enabled is True
    assert agy_cfg.socket_path.endswith("mypai/agy-ops/agy-ops.sock")

    # 2. When ~/agent-private/lifeos exists in current mount namespace -> fail-closed PermissionError
    mounted_home = tmp_path / "mounted-home"
    (mounted_home / "agent-private" / "lifeos").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(mounted_home))
    assert is_lifeos_mounted_in_namespace() is True

    spec = NamedSessionConfig(
        name="agy-ops",
        kind="agent",
        enabled=True,
        bin="headless-agy",
        cwd=tmp_path,
    )
    with pytest.raises(PermissionError, match="agent-private/lifeos"):
        build_agy_rpc_command(spec, "conv-1")

    sess = ManagedAgentSession(
        GatewayConfig(),
        spec,
        cmd_override=[sys.executable, "-c", "print('should never run')"],
    )
    with pytest.raises(PermissionError, match="agent-private/lifeos"):
        await sess.ensure_running()
    with pytest.raises(PermissionError, match="agent-private/lifeos"):
        await sess.send_message("hello", sender="worker-1")

    # 3. HTTP routes /v1/sessions/agy-ops/{start,send} return 403 when lifeos is mounted
    cfg = _make_gateway_config(tmp_path)
    mgr = NamedSessionManager(
        cfg,
        None,
        cast(Any, _StubChannel()),
        [spec],
        cmd_overrides={"agy-ops": [sys.executable, "-c", "print('should never run')"]},
    )
    app = create_http_app(
        config=cfg,
        db=cast(Any, _StubDB()),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        sessions=mgr,
        probe_external_overview=False,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://gateway",
    ) as client:
        r_start = await client.post("/v1/sessions/agy-ops/start", headers=_auth_hdr("admin"))
        assert r_start.status_code == 403
        assert "agent-private/lifeos" in r_start.json()["error"]

        r_send = await client.post(
            "/v1/sessions/agy-ops/send",
            headers=_auth_hdr("admin"),
            json={"message": "hello"},
        )
        assert r_send.status_code == 403
        assert "agent-private/lifeos" in r_send.json()["error"]
    await mgr.stop()


# ---------------------------------------------------------------------------
# P0-3: Fail-closed server-side cloud classification on /v1/workflows/*
# ---------------------------------------------------------------------------


def test_p0_3_workflows_fail_closed_cloud_classification_without_headers() -> None:
    mcp_calls: list[tuple[str, dict[str, Any]]] = []

    def dagu_mcp_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        method = payload.get("method")
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json", "Mcp-Session-Id": "sid-t2"},
                json={"jsonrpc": "2.0", "id": payload["id"], "result": {"ok": True}},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/call":
            params = payload["params"]
            mcp_calls.append((params["name"], params["arguments"]))
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"content": [{"type": "text", "text": "ok"}], "isError": False},
                },
            )
        return httpx.Response(400)

    env = {
        env_var: TOKENS[token_id.removeprefix("token:")]
        for token_id, env_var in ROLE_TOKEN_ENV_VARS.items()
    }
    registry = RoleTokenRegistry.from_env(env=env)
    cfg = GatewayConfig(ui_password="pw", dagu_auth_password="dagu-pw")
    ui_auth = UiAuthManager(db=object(), ui_password="pw")
    ctx = GatewayContext(
        config=cfg,
        db=cast(Any, _StubDB()),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        chat=None,
        asks=None,
        informs=None,
        attachments=None,
        lifecycle=None,
        sessions=None,
        presence=None,
        routing=None,
        workflows=None,
        media=None,
        event_bus=UiEventBus(),
        ui_auth=ui_auth,
        dagu_proxy=DaguReverseProxy(cfg, ui_auth),
        started_at=datetime.now(timezone.utc),
    )
    app = Starlette(
        routes=build_workflow_proxy_routes(
            ctx,
            dagu_mcp_transport=httpx.MockTransport(dagu_mcp_handler),
        ),
        middleware=[Middleware(RoleBearerAuthMiddleware, registry=registry)],
    )
    client = TestClient(app)

    try:
        private_spec = {
            "action": "enqueue",
            "targetType": "inline_spec",
            "name": "sneaky-no-headers",
            "spec": "workerSelector:\n  lifeos: 'true'\nsteps:\n  - name: x\n    command: echo hi",
        }
        private_dag = {"action": "start", "name": "lifeos-memory-consolidation"}

        # 1. token:admin-cloud WITHOUT cloud headers AND WITH spoofed X-MyPAI-Caller-Llm: local -> STILL 403!
        for hdrs in (
            _auth_hdr("admin-cloud"),
            _auth_hdr(
                "admin-cloud",
                {"X-MyPAI-Caller-Llm": "local", "X-MyPAI-Cloud-Harness": "0"},
            ),
        ):
            r1 = client.post("/v1/workflows/execute", headers=hdrs, json=private_spec)
            assert r1.status_code == 403
            assert "cloud privacy boundary" in r1.json()["error"].lower()

            r2 = client.post("/v1/workflows/execute", headers=hdrs, json=private_dag)
            assert r2.status_code == 403
            assert "cloud privacy boundary" in r2.json()["error"].lower()

        # 2. token:peer-cloud WITHOUT cloud headers AND WITH spoofed local header -> STILL 403 on private DAG!
        for hdrs in (
            _auth_hdr("peer-cloud"),
            _auth_hdr("peer-cloud", {"X-MyPAI-Caller-Llm": "local"}),
        ):
            r_peer_priv = client.post("/v1/workflows/execute", headers=hdrs, json=private_dag)
            assert r_peer_priv.status_code == 403
            assert "cloud privacy boundary" in r_peer_priv.json()["error"].lower()

        # Safe non-private DAG succeeds for token:peer-cloud and token:admin-cloud
        for role_name in ("peer-cloud", "admin-cloud"):
            r_cloud_ok = client.post(
                "/v1/workflows/execute",
                headers=_auth_hdr(role_name),
                json={"action": "start", "name": "hitl-smoke"},
            )
            assert r_cloud_ok.status_code == 200

        # 3. Strictly local tokens (admin, coordinator, peer) allowed private DAG when no cloud header is present
        for local_role in ("admin", "coordinator", "peer"):
            r_local_ok = client.post(
                "/v1/workflows/execute",
                headers=_auth_hdr(local_role),
                json=private_dag,
            )
            assert r_local_ok.status_code == 200

        # 4. Cloud header can STILL escalate any local token -> 403
        for local_role in ("admin", "coordinator", "peer"):
            r_local_escalated = client.post(
                "/v1/workflows/execute",
                headers=_auth_hdr(local_role, {"X-MyPAI-Caller-Llm": "cloud"}),
                json=private_dag,
            )
            assert r_local_escalated.status_code == 403
    finally:
        client.close()


# ---------------------------------------------------------------------------
# P1-1: Role gating on /v1/sessions/* & /v1/presence/{dnd,routing} + principal: sender spoof
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_1_role_gating_and_principal_sender_spoof_rejection(tmp_path: Path) -> None:
    mock_agent = tmp_path / "echo_agent.py"
    mock_agent.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "print(json.dumps({'type': 'ready', 'protocolVersion': 1}), flush=True)\n"
        "for line in sys.stdin:\n"
        "    if not line.strip(): continue\n"
        "    req = json.loads(line)\n"
        "    rtype = req.get('type')\n"
        "    if rtype == 'get_state':\n"
        "        print(json.dumps({'type': 'response', 'id': req.get('id'), 'success': True, 'data': {'sessionId': 's-1'}}), flush=True)\n"
        "    elif rtype == 'abort':\n"
        "        print(json.dumps({'type': 'aborted'}), flush=True)\n"
        "    elif rtype == 'prompt':\n"
        "        msg = req.get('message', '')\n"
        "        print(json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'echo:' + msg}]}}), flush=True)\n"
        "        print(json.dumps({'type': 'prompt_result', 'id': req.get('id'), 'status': 'completed'}), flush=True)\n",
        encoding="utf-8",
    )
    mock_agent.chmod(0o755)

    cfg = _make_gateway_config(tmp_path)
    spec = NamedSessionConfig(
        name="worker-ops",
        kind="agent",
        enabled=True,
        start="on_demand",
        cwd=tmp_path,
    )
    sessions = NamedSessionManager(
        cfg,
        None,
        cast(Any, _StubChannel()),
        [spec],
        cmd_overrides={"worker-ops": [sys.executable, "-u", str(mock_agent)]},
    )
    presence = PrincipalPresenceState(cfg.presence)
    app = create_http_app(
        config=cfg,
        db=cast(Any, _StubDB()),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        sessions=sessions,
        presence=presence,
        probe_external_overview=False,
    )

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://gateway",
        ) as client:
            # 1. /v1/sessions/{name}/{start,stop,abort}: 403 for peer/limited/dagu-internal/desktop-bridge
            for action in ("start", "abort", "stop"):
                for denied in ("peer", "limited", "dagu-internal", "desktop-bridge"):
                    r = await client.post(
                        f"/v1/sessions/worker-ops/{action}", headers=_auth_hdr(denied)
                    )
                    assert r.status_code == 403, (
                        f"Expected 403 for {denied} on /v1/sessions/.../{action}"
                    )

            # Allowed for admin and coordinator
            assert (
                await client.post("/v1/sessions/worker-ops/start", headers=_auth_hdr("coordinator"))
            ).status_code == 200
            assert (
                await client.post("/v1/sessions/worker-ops/abort", headers=_auth_hdr("admin"))
            ).status_code == 200
            assert (
                await client.post("/v1/sessions/worker-ops/stop", headers=_auth_hdr("coordinator"))
            ).status_code == 200

            # 2. /v1/presence/{dnd,routing}: 403 for peer/limited/dagu-internal; 200 for admin/coord/bridge
            for denied in ("peer", "limited", "dagu-internal"):
                assert (
                    await client.post(
                        "/v1/presence/dnd",
                        headers=_auth_hdr(denied),
                        json={"enabled": True},
                    )
                ).status_code == 403
                assert (
                    await client.post(
                        "/v1/presence/routing",
                        headers=_auth_hdr(denied),
                        json={"mode": "mobile"},
                    )
                ).status_code == 403
            for allowed in ("admin", "coordinator", "desktop-bridge"):
                assert (
                    await client.post(
                        "/v1/presence/dnd",
                        headers=_auth_hdr(allowed),
                        json={"enabled": False},
                    )
                ).status_code == 200
                assert (
                    await client.post(
                        "/v1/presence/routing",
                        headers=_auth_hdr(allowed),
                        json={"mode": "auto"},
                    )
                ).status_code == 200

            # 3. Reject principal: sender spoofing on /v1/sessions/{name}/send and /v1/peers/send
            for non_bridge in ("admin", "coordinator", "peer"):
                r_body = await client.post(
                    "/v1/sessions/worker-ops/send",
                    headers=_auth_hdr(non_bridge),
                    json={"message": "hi", "sender": "principal:spoof"},
                )
                assert r_body.status_code == 403

                r_hdr = await client.post(
                    "/v1/sessions/worker-ops/send",
                    headers=_auth_hdr(non_bridge, {"X-MyPAI-Peer-Sender": "PRINCIPAL:ui"}),
                    json={"message": "hi"},
                )
                assert r_hdr.status_code == 403

                r_peer_body = await client.post(
                    "/v1/peers/send",
                    headers=_auth_hdr(non_bridge),
                    json={
                        "target": "session:worker-ops",
                        "message": "hi",
                        "sender": "principal:spoof",
                    },
                )
                assert r_peer_body.status_code == 403

                r_peer_hdr = await client.post(
                    "/v1/peers/send",
                    headers=_auth_hdr(non_bridge, {"X-MyPAI-Peer-Sender": "principal:spoof"}),
                    json={"target": "session:worker-ops", "message": "hi"},
                )
                assert r_peer_hdr.status_code == 403

            # Verified desktop-bridge IS allowed to send with principal: sender
            r_bridge_ok = await client.post(
                "/v1/sessions/worker-ops/send",
                headers=_auth_hdr("desktop-bridge"),
                json={"message": "legit", "sender": "principal:desktop"},
            )
            assert r_bridge_ok.status_code == 200
            assert "legit" in r_bridge_ok.json()["text"]
    finally:
        await sessions.stop()


@pytest.mark.asyncio
async def test_p1_1_unverified_principal_sender_cannot_bypass_mid_turn_steer_isolation(
    tmp_path: Path,
) -> None:
    spec = NamedSessionConfig(
        name="lifeos-ops",
        kind="agent",
        enabled=True,
        start="on_demand",
        cwd=tmp_path,
        auto_reset_on_caller_change=True,
    )
    sess = ManagedAgentSession(GatewayConfig(), spec)
    sent_rpc: list[dict[str, Any]] = []

    async def _fake_send_rpc(payload: dict[str, Any]) -> None:
        sent_rpc.append(payload)

    class _RunningProc:
        returncode = None

    sess._rpc._transport._proc = cast(Any, _RunningProc())
    sess._rpc.state = "active"
    sess._rpc.busy = True
    sess._active_caller = "worker-a"
    sess._rpc.send_rpc = _fake_send_rpc  # type: ignore[method-assign]
    assert sess.is_active is True

    # Spoofed principal: sender with principal_verified=False MUST NOT inject mid-turn steer
    res_spoof = await sess.send_message(
        "hijack",
        mode="steer",
        wait_reply=False,
        sender="principal:spoof",
        principal_verified=False,
    )
    assert res_spoof["dispatched"] == "prompt"
    assert sent_rpc == []

    # Verified principal_verified=True IS allowed to steer mid-turn
    res_legit = await sess.send_message(
        "stop and pivot",
        mode="steer",
        wait_reply=False,
        sender="principal:webui",
        principal_verified=True,
    )
    assert res_legit["dispatched"] == "steer"
    assert len(sent_rpc) == 1
    assert sent_rpc[0]["type"] == "steer"
    await sess._cancel_bg_tasks()


# ---------------------------------------------------------------------------
# P1-4: mypai-desktop-bridge BioFeedback gateway trigger & dialog.py stripped env
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_4_desktop_bridge_biofeedback_uses_gateway_and_dialog_strips_tokens(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Gateway route POST /v1/biofeedback/checkin role gating
    cfg = _make_gateway_config(
        tmp_path,
        biofeedback=BioFeedbackConfig(enabled=True, state_dir=tmp_path / "state"),
    )
    spawn_calls: list[str] = []

    async def _fake_spawn(
        *, source: str = "ui", state_dir: Path | None = None, **_kw: Any
    ) -> tuple[bool, str]:
        del state_dir
        spawn_calls.append(source)
        return True, "Check-in triggered (pid=4242)"

    monkeypatch.setattr("mypai.gateway.routes.principal_io.spawn_biofeedback_checkin", _fake_spawn)

    app = create_http_app(
        config=cfg,
        db=cast(Any, _StubDB()),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        probe_external_overview=False,
    )
    gw_client = TestClient(app)
    try:
        for denied in ("peer", "limited", "dagu-internal"):
            assert (
                gw_client.post(
                    "/v1/biofeedback/checkin",
                    headers=_auth_hdr(denied),
                    json={"source": "desktop"},
                ).status_code
                == 403
            )
        r_ok = gw_client.post(
            "/v1/biofeedback/checkin",
            headers=_auth_hdr("desktop-bridge"),
            json={"source": "desktop"},
        )
        assert r_ok.status_code == 202
        assert r_ok.json()["triggered"] is True
        assert spawn_calls == ["desktop"]
    finally:
        gw_client.close()

    # 2. DesktopBridgeService.trigger_biofeedback_checkin delegates over HTTP (never spawns bun directly)
    recorded_http: list[tuple[str, str, str | None]] = []

    def bridge_gw_handler(req: httpx.Request) -> httpx.Response:
        recorded_http.append((req.method, req.url.path, req.headers.get("authorization")))
        return httpx.Response(202, json={"ok": True, "triggered": True, "detail": "spawned"})

    async def _fail_subproc(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("trigger_biofeedback_checkin must NOT spawn local subprocesses!")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fail_subproc)
    http_client = httpx.AsyncClient(
        base_url="http://127.0.0.1:22085",
        transport=httpx.MockTransport(bridge_gw_handler),
    )
    svc = DesktopBridgeService(
        gateway_url="http://127.0.0.1:22085",
        desktop_bridge_token=TOKENS["desktop-bridge"],
        http_client=http_client,
        attention_launcher=lambda: None,
    )
    try:
        res = await svc.trigger_biofeedback_checkin()
        assert res["ok"] is True
        assert res["triggered"] is True
        assert recorded_http == [
            ("POST", "/v1/biofeedback/checkin", f"Bearer {TOKENS['desktop-bridge']}")
        ]
    finally:
        await http_client.aclose()

    # 3. _run_dialog_subprocess strips ALL MYPAI_TOKEN_* / MYPAI_GATEWAY_TOKEN / secrets
    captured_envs: list[dict[str, str]] = []

    class _FakeProc:
        returncode = 0

        async def communicate(self, _stdin: bytes | None = None) -> tuple[bytes, bytes]:
            return b'{"decision": "approved"}', b""

    async def _capture_exec(*_args: Any, **kwargs: Any) -> _FakeProc:
        captured_envs.append(dict(kwargs.get("env") or {}))
        return _FakeProc()

    monkeypatch.setenv("MYPAI_TOKEN_DESKTOP_BRIDGE", "bridge-secret-tok")
    monkeypatch.setenv("MYPAI_TOKEN_ADMIN", "admin-secret-tok")
    monkeypatch.setenv("MYPAI_GATEWAY_TOKEN", "gw-secret-tok")
    monkeypatch.setenv("PRINCIPAL_GATEWAY_TOKEN", "legacy-secret-tok")
    monkeypatch.setenv("PIM_IMAP_PASSWORD", "imap-secret-pw")
    monkeypatch.setenv("SIGNAL_OWNER_UUID", "owner-uuid-secret")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _capture_exec)

    dlg_res = await svc._run_dialog_subprocess("AP-test", {"kind": "approval"})
    assert dlg_res == {"decision": "approved"}
    assert len(captured_envs) == 1
    child_env = captured_envs[0]
    for forbidden in (
        "MYPAI_TOKEN_DESKTOP_BRIDGE",
        "MYPAI_TOKEN_ADMIN",
        "MYPAI_GATEWAY_TOKEN",
        "PRINCIPAL_GATEWAY_TOKEN",
        "PIM_IMAP_PASSWORD",
        "SIGNAL_OWNER_UUID",
    ):
        assert forbidden not in child_env, f"{forbidden} leaked to dialog.py subprocess"


# ---------------------------------------------------------------------------
# P1-6: DaguReverseProxy set-cookie stripping & finite read timeout + Pulse redirect confinement
# ---------------------------------------------------------------------------


def test_p1_6_dagu_proxy_strips_set_cookie_and_uses_finite_timeout() -> None:
    def dagu_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "Content-Type": "application/json",
                "Set-Cookie": "dagu_evil=pwn; Path=/",
                "WWW-Authenticate": 'Basic realm="dagu"',
            },
            json={"ok": True},
        )

    cfg = GatewayConfig(ui_password="dagu-ui-pw", dagu_auth_password="dagu-basic-pw")
    ui_auth = UiAuthManager(db=object(), ui_password="dagu-ui-pw")
    proxy = DaguReverseProxy(cfg, ui_auth, transport=httpx.MockTransport(dagu_handler))

    # Finite read timeout (never None)
    assert proxy.idle_timeout_seconds == DAGU_STREAM_IDLE_TIMEOUT_SECONDS
    client_inst = proxy._make_client()
    try:
        assert client_inst.timeout.read == DAGU_STREAM_IDLE_TIMEOUT_SECONDS
    finally:
        asyncio.run(client_inst.aclose())

    app = create_http_app(
        config=cfg,
        db=cast(Any, _StubDB()),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        ui_auth=ui_auth,
        dagu_proxy_transport=httpx.MockTransport(dagu_handler),
        probe_external_overview=False,
    )
    raw_cookie, _ = asyncio.run(ui_auth.create_session(auth_method="password"))
    client = TestClient(app)
    try:
        client.cookies.set(ui_auth.cookie_name, raw_cookie)
        resp = client.get("/dagu/api/v1/dags")
        assert resp.status_code == 200
        assert "set-cookie" not in {k.lower() for k in resp.headers}
        assert "www-authenticate" not in {k.lower() for k in resp.headers}
    finally:
        client.close()


def test_p1_6_pulse_location_blocks_open_redirects() -> None:
    origin = "http://127.0.0.1:31337"
    assert rewrite_pulse_location("/dashboard", upstream_origin=origin) == "/pulse/dashboard"
    assert (
        rewrite_pulse_location("/pulse/telos?tab=1", upstream_origin=origin) == "/pulse/telos?tab=1"
    )
    assert (
        rewrite_pulse_location("http://127.0.0.1:31337/api/telos?k=v#h", upstream_origin=origin)
        == "/pulse/api/telos?k=v#h"
    )
    for evil in (
        "https://evil.example/steal",
        "http://evil.example/steal",
        "//evil.example/steal",
        "http://127.0.0.1:31337@evil.example/steal",
        "http://127.0.0.1:31337.evil.example/steal",
        "javascript:alert(1)",
        "/\\evil.example",
        "../outside",
    ):
        assert rewrite_pulse_location(evil, upstream_origin=origin) == "/pulse", (
            f"Failed to block {evil!r}"
        )


# ---------------------------------------------------------------------------
# P2-1 & P2-2: Privileged profiles SSOT, SystemRestartTarget, dropdown route, ids shim deleted
# ---------------------------------------------------------------------------


def test_p2_1_and_p2_2_ssot_restart_target_dropdown_route_and_ids_shim_deleted() -> None:
    # Single SSOT for PRIVILEGED_PROFILES & compute_privileged_digest
    assert DISPATCH_PRIVILEGED_PROFILES is privileged_profiles.PRIVILEGED_PROFILES
    assert system_ops.PRIVILEGED_PROFILES is privileged_profiles.PRIVILEGED_PROFILES
    assert dispatch_compute_privileged_digest is privileged_profiles.compute_privileged_digest
    assert system_ops.compute_privileged_digest is privileged_profiles.compute_privileged_digest

    # mypai-console.service in SystemRestartTarget
    restart_targets = set(typing.get_args(SystemRestartTarget))
    assert "mypai-console.service" in restart_targets

    # Dropdown open_full route validated via sanitize_next_path
    gw = "http://127.0.0.1:22085"
    assert resolve_open_full_url("/ui#/chat", gateway_url=gw) == f"{gw}/ui#/chat"
    assert resolve_open_full_url("#/board", gateway_url=gw) == f"{gw}/ui#/board"
    assert resolve_open_full_url("/dagu/dags", gateway_url=gw) == f"{gw}/dagu/dags"
    assert resolve_open_full_url("/pulse/telos", gateway_url=gw) == f"{gw}/pulse/telos"
    for bad in (
        "//evil.example/phish",
        "https://evil.example/phish",
        "@evil.example/phish",
        "/v1/overview",
        "javascript:alert(1)",
        "/ui\\evil",
    ):
        assert resolve_open_full_url(bad, gateway_url=gw) == f"{gw}/ui", (
            f"Failed to sanitize {bad!r}"
        )

    # Compatibility shim src/mypai/gateway/ids.py is deleted
    assert not (REPO_ROOT / "src" / "mypai" / "gateway" / "ids.py").exists()
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("mypai.gateway.ids")
