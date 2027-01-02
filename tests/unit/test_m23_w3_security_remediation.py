"""Comprehensive regression tests for Milestone 23 Wave 3 Security & Trust-Boundary Remediation.

Covers every P0/P1/P2/P3 security finding from audit #24:
- Sec-P0-1: GatewayConfig preserves MYPAI_TOKEN_ADMIN_CLOUD & MYPAI_TOKEN_PEER_CLOUD via SSOT
- Sec-P0-2: /v1/chat/{turns,stream,starters} denied (403) for cloud-restricted tokens
- Sec-P0-3: /v1/sessions/*/turns* and /v1/peers/inbox gated + cwd/session_title redacted for cloud
- Sec-P0-4: /v1/media/{stt,extract-document} roots restricted & /v1/attachments/{id} gated for cloud/limited
- Sec-P1-5: /v1/approvals/{id}/plan, /v1/attention, /v1/{informs,approvals,asks}, /v1/overview,
            and /v1/board/validity-calibration filter/deny private data for cloud tokens
- Sec-P1-6: POST /v1/voice-notes denied (403) for cloud-restricted tokens
- Sec-P1-7: mpris_ctl.validate_default_audio_player blocks arbitrary *.desktop IDs
- Sec-P2-8: PIM backend & route error scrubbing prevents credential leakage in responses & logs
- Sec-P2-9: GET /v1/workflows/dags & POST /v1/workflows/{read,watch} filter/block private DAGs for cloud
- Sec-P2-10: _strip_ephemeral_trace_metadata recursively strips nested trace/prompt/response keys
- Sec-P2-12: sanitize_child_gateway_env has no include_pim escape hatch; hotrun-omp-real-home is local-only
- Sec-P3-14: ROUTE_POLICIES aligned with local-only handlers for sessions/{start,stop,abort} & presence/{dnd,routing}
"""

from __future__ import annotations

import imaplib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from mypai.desktop.mpris_ctl import (
    ALLOWED_AUDIO_PLAYER_DESKTOP_IDS,
    MprisController,
    validate_default_audio_player,
)
from mypai.gateway.attachments import AttachmentRecord
from mypai.gateway.config import GatewayConfig
from mypai.gateway.context import GatewayContext
from mypai.gateway.events import UiEventBus
from mypai.gateway.overview import build_overview
from mypai.gateway.pim import PimBackendError, PimService
from mypai.gateway.pim_backend import (
    CalDavBackend,
    CalDavSettings,
    CardDavBackend,
    CardDavSettings,
    ImapBackend,
    ImapSettings,
)
from mypai.gateway.role_auth import (
    ROLE_TOKEN_ENV_VARS,
    RoleBearerAuthMiddleware,
    RoleTokenRegistry,
    sanitize_child_gateway_env,
)
from mypai.gateway.routes.board import build_board_routes
from mypai.gateway.routes.mcp_bridge import build_mcp_bridge_routes
from mypai.gateway.routes.pim import build_pim_routes
from mypai.gateway.routes.principal_io import build_principal_io_routes
from mypai.gateway.routes.sessions import build_session_routes
from mypai.gateway.routes.system import build_system_routes
from mypai.gateway.routes.workflows import build_workflow_proxy_routes
from mypai.gateway.telemetry import _strip_ephemeral_trace_metadata

TOKENS: dict[str, str] = {
    "admin": "w3-tok-admin-local",
    "admin-cloud": "w3-tok-admin-cloud",
    "coordinator": "w3-tok-coordinator-local",
    "peer": "w3-tok-peer-local",
    "peer-cloud": "w3-tok-peer-cloud",
    "limited": "w3-tok-limited-ephemeral",
    "dagu-internal": "w3-tok-dagu-internal",
    "desktop-bridge": "w3-tok-desktop-bridge",
}


def _auth(role: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKENS[role]}"}


def _build_registry() -> RoleTokenRegistry:
    reg = RoleTokenRegistry()
    for role, raw in TOKENS.items():
        reg.seed_token(role, raw)
    return reg


def _make_ctx(config: GatewayConfig, **overrides: Any) -> GatewayContext:
    defaults: dict[str, Any] = {
        "config": config,
        "db": None,
        "channel": None,
        "approvals": None,
        "chat": None,
        "asks": None,
        "informs": None,
        "attachments": None,
        "lifecycle": None,
        "sessions": None,
        "presence": None,
        "routing": None,
        "workflows": None,
        "media": None,
        "ui_auth": None,
        "dagu_proxy": None,
        "event_bus": UiEventBus(),
        "started_at": datetime.now(timezone.utc),
        "probe_external_overview": False,
    }
    defaults.update(overrides)
    return GatewayContext(**defaults)


# ---------------------------------------------------------------------------
# Sec-P0-1: GatewayConfig hydrates all 8 role tokens from ROLE_TOKEN_ENV_VARS
# ---------------------------------------------------------------------------


def test_sec_p0_1_gateway_config_preserves_cloud_role_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for token_id, env_key in ROLE_TOKEN_ENV_VARS.items():
        role = token_id.removeprefix("token:")
        monkeypatch.setenv(env_key, TOKENS[role])

    cfg = GatewayConfig()
    env_map = cfg.role_token_env_map()

    assert set(env_map.keys()) == set(ROLE_TOKEN_ENV_VARS.values())
    assert env_map["MYPAI_TOKEN_ADMIN_CLOUD"] == TOKENS["admin-cloud"]
    assert env_map["MYPAI_TOKEN_PEER_CLOUD"] == TOKENS["peer-cloud"]
    assert cfg.token_for_role("admin-cloud") == TOKENS["admin-cloud"]
    assert cfg.token_for_role("peer-cloud") == TOKENS["peer-cloud"]
    assert cfg.token_for_role("token:admin-cloud") == TOKENS["admin-cloud"]

    reg = cfg.build_role_token_registry()
    admin_cloud_id = reg.verify_token(TOKENS["admin-cloud"])
    peer_cloud_id = reg.verify_token(TOKENS["peer-cloud"])
    assert admin_cloud_id is not None
    assert admin_cloud_id.role == "admin-cloud"
    assert admin_cloud_id.cloud_restricted is True
    assert peer_cloud_id is not None
    assert peer_cloud_id.role == "peer-cloud"
    assert peer_cloud_id.cloud_restricted is True


# ---------------------------------------------------------------------------
# Sec-P0-2, P1-6, P2-12, P3-14: role_auth.py ROUTE_POLICIES & env sanitizer
# ---------------------------------------------------------------------------


def test_sec_p0_2_p1_6_p3_14_route_policies_enforce_local_only_boundaries() -> None:
    async def ok(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    app = Starlette(
        routes=[
            Route("/v1/chat/turns", ok, methods=["GET", "POST"]),
            Route("/v1/chat/stream", ok, methods=["GET"]),
            Route("/v1/chat/starters", ok, methods=["POST"]),
            Route("/v1/voice-notes", ok, methods=["POST"]),
            Route("/v1/sessions/{name}/start", ok, methods=["POST"]),
            Route("/v1/sessions/{name}/stop", ok, methods=["POST"]),
            Route("/v1/sessions/{name}/abort", ok, methods=["POST"]),
            Route("/v1/presence/dnd", ok, methods=["POST"]),
            Route("/v1/presence/routing", ok, methods=["POST"]),
        ]
    )
    app.add_middleware(RoleBearerAuthMiddleware, registry=_build_registry())
    client = TestClient(app)

    # Sec-P0-2: /v1/chat/{turns,stream,starters} blocked for cloud & limited, allowed for local
    for method, path in (
        ("GET", "/v1/chat/turns"),
        ("POST", "/v1/chat/turns"),
        ("GET", "/v1/chat/stream"),
        ("POST", "/v1/chat/starters"),
    ):
        for cloud_role in ("admin-cloud", "peer-cloud", "limited"):
            resp = client.request(method, path, headers=_auth(cloud_role))
            assert resp.status_code == 403, f"{method} {path} should be 403 for {cloud_role}"
        for local_role in ("admin", "coordinator", "peer", "dagu-internal", "desktop-bridge"):
            resp = client.request(method, path, headers=_auth(local_role))
            assert resp.status_code == 200, f"{method} {path} should be 200 for {local_role}"

    # Sec-P1-6: POST /v1/voice-notes blocked for cloud & limited, allowed for local
    for cloud_role in ("admin-cloud", "peer-cloud", "limited"):
        assert client.post("/v1/voice-notes", headers=_auth(cloud_role)).status_code == 403
    for local_role in ("admin", "coordinator", "peer", "dagu-internal", "desktop-bridge"):
        assert client.post("/v1/voice-notes", headers=_auth(local_role)).status_code == 200

    # Sec-P3-14: sessions/{start,stop,abort} & presence/{dnd,routing} deny admin-cloud at middleware
    for action in ("start", "stop", "abort"):
        path = f"/v1/sessions/principal-chat/{action}"
        assert client.post(path, headers=_auth("admin-cloud")).status_code == 403
        assert client.post(path, headers=_auth("peer-cloud")).status_code == 403
        assert client.post(path, headers=_auth("admin")).status_code == 200
        assert client.post(path, headers=_auth("coordinator")).status_code == 200

    for path in ("/v1/presence/dnd", "/v1/presence/routing"):
        assert client.post(path, headers=_auth("admin-cloud")).status_code == 403
        assert client.post(path, headers=_auth("peer-cloud")).status_code == 403
        assert client.post(path, headers=_auth("admin")).status_code == 200
        assert client.post(path, headers=_auth("coordinator")).status_code == 200
        assert client.post(path, headers=_auth("desktop-bridge")).status_code == 200


def test_sec_p2_12_sanitize_child_gateway_env_has_no_include_pim_hatch() -> None:
    env = {
        "PATH": "/usr/bin",
        "MYPAI_TOKEN_PEER": "tok-peer",
        "MYPAI_TOKEN_ADMIN_CLOUD": "tok-admin-cloud",
        "PIM_IMAP_PASSWORD": "secret-imap-password",
        "PIM_CALDAV_PASSWORD": "secret-caldav-password",
        "PIM_CARDDAV_PASSWORD": "secret-carddav-password",
    }
    sanitized = sanitize_child_gateway_env(env, role="peer")
    assert sanitized["MYPAI_GATEWAY_TOKEN"] == "tok-peer"
    assert "PIM_IMAP_PASSWORD" not in sanitized
    assert "PIM_CALDAV_PASSWORD" not in sanitized
    assert "PIM_CARDDAV_PASSWORD" not in sanitized
    assert "MYPAI_TOKEN_ADMIN_CLOUD" not in sanitized

    with pytest.raises(TypeError):
        cast(Any, sanitize_child_gateway_env)(env, role="peer", include_pim=True)


# ---------------------------------------------------------------------------
# Sec-P0-3: /v1/sessions/*/turns*, /v1/sessions, /v1/peers, /v1/peers/inbox
# ---------------------------------------------------------------------------


class _FakeSessionManager:
    def __init__(self) -> None:
        self._statuses = [
            {
                "name": "principal-chat",
                "kind": "chat",
                "state": "idle",
                "cwd": str(Path.home() / "agent-private" / "lifeos"),
                "session_title": "Private Medical Discussion",
                "session_file": str(Path.home() / "agent-private" / "lifeos" / "sess.jsonl"),
                "lane": "local",
            },
            {
                "name": "lifeos-ops",
                "kind": "agent",
                "state": "idle",
                "cwd": str(Path.home() / "agent-private" / "lifeos"),
                "session_title": "Private Tax Review",
                "lane": "local",
            },
            {
                "name": "agy-ops",
                "kind": "agent",
                "state": "idle",
                "cwd": str(Path.home() / "agent-shared" / "code" / "mypai"),
                "session_title": "Public Repo Refactor",
                "lane": "cloud",
            },
        ]
        self._turns: dict[str, dict[str, dict[str, Any]]] = {
            "principal-chat": {
                "TN-chat-1": {
                    "turn_id": "TN-chat-1",
                    "sender": "principal:signal",
                    "text": "Private journal entry",
                }
            },
            "lifeos-ops": {
                "TN-priv-1": {
                    "turn_id": "TN-priv-1",
                    "sender": "session:principal-chat",
                    "text": "Private doctor appointment details",
                },
                "TN-cloud-direct": {
                    "turn_id": "TN-cloud-direct",
                    "sender": "token:peer-cloud",
                    "text": "Sanitized lifeos-ops reply for peer-cloud",
                },
            },
            "agy-ops": {
                "TN-agy-1": {
                    "turn_id": "TN-agy-1",
                    "sender": "token:peer-cloud",
                    "text": "Public PR summary",
                }
            },
        }

    def status(self) -> list[dict[str, Any]]:
        return [dict(s) for s in self._statuses]

    def get_status(self, name: str) -> dict[str, Any] | None:
        for s in self._statuses:
            if s["name"] == name:
                return dict(s)
        return None

    def list_turns(self, name: str, *, limit: int = 20) -> list[dict[str, Any]]:
        if name not in self._turns:
            raise KeyError(name)
        return list(self._turns[name].values())[:limit]

    def get_turn(self, name: str, turn_id: str) -> dict[str, Any] | None:
        if name not in self._turns:
            raise KeyError(name)
        return self._turns[name].get(turn_id)

    async def send_session(
        self,
        name: str,
        *,
        message: str,
        mode: str = "prompt",
        wait_reply: bool = True,
        timeout_s: float = 60.0,
        sender: str | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        if name not in self._turns:
            raise KeyError(name)
        tid = "TN-sent-by-cloud"
        rec = {"turn_id": tid, "sender": sender, "status": "running", "text": f"reply:{message}"}
        self._turns[name][tid] = rec
        return rec


class _FakeMeshHub:
    async def policy_summary(self, role: str) -> dict[str, Any]:
        return {"role": role}

    async def list_peers(self, **_kwargs: Any) -> dict[str, Any]:
        return {
            "caller": {"role": "admin"},
            "agents": [
                {
                    "id": "session:principal-chat",
                    "title": "Private Medical Discussion",
                    "session_title": "Private Medical Discussion",
                    "cwd": str(Path.home() / "agent-private" / "lifeos"),
                    "meta": {
                        "cwd": str(Path.home() / "agent-private" / "lifeos"),
                        "session_title": "Private Medical Discussion",
                    },
                },
                {
                    "id": "session:lifeos-ops",
                    "title": "Private Tax Review",
                    "session_title": "Private Tax Review",
                    "cwd": str(Path.home() / "agent-private" / "lifeos"),
                    "meta": {
                        "cwd": str(Path.home() / "agent-private" / "lifeos"),
                        "session_title": "Private Tax Review",
                    },
                },
                {
                    "id": "session:agy-ops",
                    "title": "Public Repo Refactor",
                    "session_title": "Public Repo Refactor",
                    "cwd": str(Path.home() / "agent-shared" / "code" / "mypai"),
                    "meta": {
                        "cwd": str(Path.home() / "agent-shared" / "code" / "mypai"),
                        "session_title": "Public Repo Refactor",
                    },
                },
            ],
        }

    async def send_peer(
        self, *, target: str, message: str, sessions: Any, **kwargs: Any
    ) -> dict[str, Any]:
        sess_name = target.split(":", 1)[1]
        return await sessions.send_session(sess_name, message=message, sender=kwargs.get("sender"))

    async def read_inbox(
        self,
        *,
        peer_id: str,
        turn_id: str,
        limit: int,
        sessions: Any,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        sess_name = peer_id.split(":", 1)[1]
        if turn_id:
            turn = sessions.get_turn(sess_name, turn_id)
            return {"source": peer_id, "session": sess_name, "turn": turn, "messages": [turn]}
        turns = sessions.list_turns(sess_name, limit=limit)
        return {"source": peer_id, "session": sess_name, "turns": turns, "messages": turns}


def test_sec_p0_3_sessions_and_peers_privacy_boundaries() -> None:
    cfg = GatewayConfig()
    sessions = _FakeSessionManager()
    ctx = _make_ctx(cfg, sessions=sessions)
    app = Starlette(
        routes=[
            *build_session_routes(ctx),
            *build_mcp_bridge_routes(ctx, mesh_hub=cast(Any, _FakeMeshHub())),
        ]
    )
    app.add_middleware(RoleBearerAuthMiddleware, registry=_build_registry())
    client = TestClient(app)

    # 1. GET /v1/sessions/{principal-chat,lifeos-ops}/turns* denied for cloud tokens
    for cloud_role in ("admin-cloud", "peer-cloud"):
        for priv_sess, tid in (("principal-chat", "TN-chat-1"), ("lifeos-ops", "TN-priv-1")):
            assert (
                client.get(f"/v1/sessions/{priv_sess}/turns", headers=_auth(cloud_role)).status_code
                == 403
            )
            assert (
                client.get(
                    f"/v1/sessions/{priv_sess}/turns/{tid}", headers=_auth(cloud_role)
                ).status_code
                == 403
            )
        # Non-private session turns remain accessible
        assert (
            client.get("/v1/sessions/agy-ops/turns", headers=_auth(cloud_role)).status_code == 200
        )

    # Local admin can still read private session turns
    assert (
        client.get("/v1/sessions/principal-chat/turns", headers=_auth("admin")).status_code == 200
    )

    # 2. GET /v1/sessions redacts private cwd/session_title for cloud, preserves for local
    r_cloud_sess = client.get("/v1/sessions", headers=_auth("admin-cloud"))
    assert r_cloud_sess.status_code == 200
    by_name = {s["name"]: s for s in r_cloud_sess.json()["sessions"]}
    assert by_name["principal-chat"]["cwd"] is None
    assert by_name["principal-chat"]["session_title"] is None
    assert by_name["lifeos-ops"]["cwd"] is None
    assert by_name["lifeos-ops"]["session_title"] is None
    assert by_name["agy-ops"]["session_title"] == "Public Repo Refactor"

    r_local_sess = client.get("/v1/sessions", headers=_auth("admin"))
    local_by_name = {s["name"]: s for s in r_local_sess.json()["sessions"]}
    assert local_by_name["principal-chat"]["session_title"] == "Private Medical Discussion"

    # 3. GET /v1/peers redacts private cwd/session_title/title for cloud
    r_peers = client.get("/v1/peers", headers=_auth("peer-cloud"))
    assert r_peers.status_code == 200
    agents = {a["id"]: a for a in r_peers.json()["agents"]}
    assert agents["session:principal-chat"]["cwd"] is None
    assert agents["session:principal-chat"]["session_title"] is None
    assert agents["session:principal-chat"]["title"] == "principal-chat"
    assert agents["session:principal-chat"]["meta"]["cwd"] is None
    assert agents["session:lifeos-ops"]["cwd"] is None
    assert agents["session:agy-ops"]["session_title"] == "Public Repo Refactor"

    # 4. GET /v1/peers/inbox:
    # - session:principal-chat ALWAYS 403 for cloud
    assert (
        client.get(
            "/v1/peers/inbox?peer_id=session:principal-chat", headers=_auth("admin-cloud")
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/v1/peers/inbox?peer_id=session:principal-chat&turn_id=TN-chat-1",
            headers=_auth("admin-cloud"),
        ).status_code
        == 403
    )
    # - session:lifeos-ops bulk history -> 403 for cloud
    assert (
        client.get(
            "/v1/peers/inbox?peer_id=session:lifeos-ops", headers=_auth("peer-cloud")
        ).status_code
        == 403
    )
    # - session:lifeos-ops foreign turn_id -> 403 for cloud
    assert (
        client.get(
            "/v1/peers/inbox?peer_id=session:lifeos-ops&turn_id=TN-priv-1",
            headers=_auth("peer-cloud"),
        ).status_code
        == 403
    )
    # - session:lifeos-ops own turn via peers/send -> 200 for same cloud token, 403 for other cloud token
    r_send = client.post(
        "/v1/peers/send",
        headers=_auth("peer-cloud"),
        json={
            "target": "session:lifeos-ops",
            "message": "check calendar count",
            "wait_reply": False,
        },
    )
    assert r_send.status_code == 202
    own_tid = r_send.json()["turn_id"]
    assert (
        client.get(
            f"/v1/peers/inbox?peer_id=session:lifeos-ops&turn_id={own_tid}",
            headers=_auth("peer-cloud"),
        ).status_code
        == 200
    )
    assert (
        client.get(
            f"/v1/peers/inbox?peer_id=session:lifeos-ops&turn_id={own_tid}",
            headers=_auth("admin-cloud"),
        ).status_code
        == 403
    )
    # - local admin can still read lifeos-ops bulk history
    assert (
        client.get("/v1/peers/inbox?peer_id=session:lifeos-ops", headers=_auth("admin")).status_code
        == 200
    )


# ---------------------------------------------------------------------------
# Sec-P0-4: Media input roots & /v1/attachments/{id} privacy gate
# ---------------------------------------------------------------------------


class _FakeMediaClient:
    def __init__(self, output_dir: Path) -> None:
        self.output_dir = output_dir

    async def transcribe_audio(self, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "text": "transcribed", "audio_path": kwargs["audio_path"]}

    async def extract_document(self, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "content": "extracted", "document_path": kwargs["document_path"]}


class _FakeAttachmentStore:
    def __init__(self, records: dict[str, tuple[AttachmentRecord, bytes]]) -> None:
        self._records = records

    async def get(self, att_id: str) -> AttachmentRecord | None:
        pair = self._records.get(att_id)
        return pair[0] if pair is not None else None

    def read_bytes(self, rec: AttachmentRecord) -> bytes:
        return self._records[rec.id][1]


def test_sec_p0_4_media_roots_and_attachment_download_gate(tmp_path: Path) -> None:
    inbox_dir = tmp_path / "signal-inbox"
    syncthing_dir = tmp_path / "device-inbox"
    att_dir = tmp_path / "attachments"
    media_out = tmp_path / "media-out"
    for d in (inbox_dir, syncthing_dir, att_dir, media_out):
        d.mkdir(parents=True)

    priv_audio = syncthing_dir / "private_voice.wav"
    priv_audio.write_bytes(b"RIFF....WAVE")
    priv_pdf = inbox_dir / "private_tax.pdf"
    priv_pdf.write_bytes(b"%PDF-1.4")
    priv_att_file = att_dir / "secret.pdf"
    priv_att_file.write_bytes(b"%PDF-1.4")
    shared_audio = media_out / "public.wav"
    shared_audio.write_bytes(b"RIFF....WAVE")
    shared_doc = media_out / "public.txt"
    shared_doc.write_text("hello", encoding="utf-8")

    cfg = GatewayConfig(inbox_dir=inbox_dir, attachments_dir=att_dir)
    cfg.syncthing.inbox_dir = syncthing_dir

    att_records: dict[str, tuple[AttachmentRecord, bytes]] = {
        "AT-signal": (
            AttachmentRecord(
                id="AT-signal",
                owner_kind="inbound",
                owner_id=None,
                source_channel="signal",
                filename="voice.ogg",
                mime_type="audio/ogg",
                size_bytes=4,
                sha256="a" * 64,
                storage_path="AT-signal",
            ),
            b"OGGS",
        ),
        "AT-chat": (
            AttachmentRecord(
                id="AT-chat",
                owner_kind="chat_turn",
                owner_id="CT-1",
                source_channel="api",
                filename="note.txt",
                mime_type="text/plain",
                size_bytes=6,
                sha256="b" * 64,
                storage_path="AT-chat",
            ),
            b"secret",
        ),
        "AT-ui": (
            AttachmentRecord(
                id="AT-ui",
                owner_kind="upload",
                owner_id=None,
                source_channel="ui",
                filename="screen.png",
                mime_type="image/png",
                size_bytes=4,
                sha256="c" * 64,
                storage_path="AT-ui",
            ),
            b"\x89PNG",
        ),
        "AT-public": (
            AttachmentRecord(
                id="AT-public",
                owner_kind="upload",
                owner_id=None,
                source_channel="api",
                filename="diagram.png",
                mime_type="image/png",
                size_bytes=4,
                sha256="d" * 64,
                storage_path="AT-public",
            ),
            b"\x89PNG",
        ),
    }

    ctx = _make_ctx(cfg, attachments=_FakeAttachmentStore(att_records))
    app = Starlette(
        routes=[
            *build_mcp_bridge_routes(ctx, media_client=cast(Any, _FakeMediaClient(media_out))),
            *build_principal_io_routes(ctx),
        ]
    )
    app.add_middleware(RoleBearerAuthMiddleware, registry=_build_registry())
    client = TestClient(app)

    # Cloud & limited tokens CANNOT read inbox_dir / syncthing.inbox_dir / attachments_dir
    for role in ("admin-cloud", "peer-cloud", "limited"):
        assert (
            client.post(
                "/v1/media/stt", headers=_auth(role), json={"audio_path": str(priv_audio)}
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/v1/media/extract-document",
                headers=_auth(role),
                json={"document_path": str(priv_pdf)},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/v1/media/extract-document",
                headers=_auth(role),
                json={"document_path": str(priv_att_file)},
            ).status_code
            == 403
        )
        # media.output_dir IS allowed
        assert (
            client.post(
                "/v1/media/stt", headers=_auth(role), json={"audio_path": str(shared_audio)}
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/v1/media/extract-document",
                headers=_auth(role),
                json={"document_path": str(shared_doc)},
            ).status_code
            == 200
        )

    # Local admin CAN read syncthing inbox_dir
    assert (
        client.post(
            "/v1/media/stt", headers=_auth("admin"), json={"audio_path": str(priv_audio)}
        ).status_code
        == 200
    )

    # GET /v1/attachments/{id}: private channels & chat_turn blocked for cloud/limited
    for role in ("admin-cloud", "peer-cloud", "limited"):
        for priv_id in ("AT-signal", "AT-chat", "AT-ui"):
            assert (
                client.get(f"/v1/attachments/{priv_id}", headers=_auth(role)).status_code == 403
            ), f"{priv_id} must be 403 for {role}"
        assert client.get("/v1/attachments/AT-public", headers=_auth(role)).status_code == 200

    # Local admin can download private attachments
    assert client.get("/v1/attachments/AT-signal", headers=_auth("admin")).status_code == 200
    assert client.get("/v1/attachments/AT-chat", headers=_auth("admin")).status_code == 200


# ---------------------------------------------------------------------------
# Sec-P1-5: Approval plan, attention, informs/approvals/asks, overview, calibration
# ---------------------------------------------------------------------------


class _FakeApprovals:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self._items = {it["id"]: it for it in items}

    async def list_approvals(self, status: str | None = None) -> list[dict[str, Any]]:
        vals = list(self._items.values())
        return [v for v in vals if status is None or v.get("status") == status]

    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return [v for v in self._items.values() if v.get("status") == "pending"]

    async def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        return self._items.get(approval_id)


class _FakeAsks:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self._items = {it["id"]: it for it in items}

    async def list_asks(self, status: str | None = None) -> list[dict[str, Any]]:
        vals = list(self._items.values())
        return [v for v in vals if status is None or v.get("status") == status]

    async def list_open_asks(self) -> list[dict[str, Any]]:
        return [v for v in self._items.values() if v.get("status") == "pending"]

    async def get_ask(self, ask_id: str) -> dict[str, Any] | None:
        return self._items.get(ask_id)


class _FakeInforms:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self._items = {it["id"]: it for it in items}

    async def list_informs(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return list(self._items.values())

    async def get_inform(self, inform_id: str) -> dict[str, Any] | None:
        return self._items.get(inform_id)

    async def is_work_complete_enabled(self) -> bool:
        return True


class _FakeBoard:
    def __init__(self, cards: list[dict[str, Any]]) -> None:
        self._cards = cards

    async def list_cards(
        self,
        *,
        privacy_scope: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        out = self._cards
        if privacy_scope is not None:
            out = [c for c in out if c.get("privacy_scope") == privacy_scope]
        return out[:limit]

    async def get_validity_calibration(self) -> dict[str, Any]:
        return {
            "auto_approve_low_risk": False,
            "totals": {"evaluated": 2, "decided": 1, "undecided": 1, "auto_approved": 0},
            "matrix": {},
            "low_risk_approve": {"total": 1, "shipped": 1, "overridden": 0, "precision": 1.0},
            "recent": [
                {"pack_id": "EP-1", "card_id": "WK-priv", "title": "Private Medical Card"},
                {"pack_id": "EP-2", "card_id": "WK-pub", "title": "Public CLI Card"},
            ],
        }


@pytest.mark.asyncio
async def test_sec_p1_5_principal_io_board_calibration_and_overview_cloud_redaction(
    tmp_path: Path,
) -> None:
    local_work = tmp_path / "agent-private" / "workboard"
    cloud_work = tmp_path / "cloud-work"
    local_work.mkdir(parents=True)
    cloud_work.mkdir(parents=True)
    priv_plan = local_work / "priv-plan.md"
    priv_plan.write_text("# Private Secret Plan\n", encoding="utf-8")
    pub_plan = cloud_work / "pub-plan.md"
    pub_plan.write_text("# Public Repo Plan\n", encoding="utf-8")

    cfg = GatewayConfig()
    cfg.board.local_work_root = local_work
    cfg.board.cloud_work_root = cloud_work

    approvals = _FakeApprovals(
        [
            {
                "id": "AP-priv-src",
                "status": "pending",
                "risk": "normal",
                "source": "session:lifeos-ops",
                "title": "Approve private PIM action",
                "summary": "Private summary",
                "plan_file_path": str(pub_plan),
            },
            {
                "id": "AP-priv-path",
                "status": "pending",
                "risk": "normal",
                "source": "board",
                "title": "Plan in private root",
                "summary": "Check plan",
                "plan_file_path": str(priv_plan),
            },
            {
                "id": "AP-pub",
                "status": "pending",
                "risk": "normal",
                "source": "board:public",
                "title": "Approve public refactor",
                "summary": "Clean refactor",
                "plan_file_path": str(pub_plan),
            },
        ]
    )
    asks = _FakeAsks(
        [
            {
                "id": "AK-priv",
                "status": "pending",
                "source": "pim:mail",
                "question": "Reply to private email?",
            },
            {
                "id": "AK-pub",
                "status": "pending",
                "source": "agy:worker",
                "question": "Pick CI target?",
            },
        ]
    )
    informs = _FakeInforms(
        [
            {
                "id": "IN-priv",
                "source": "biofeedback",
                "title": "Mood check-in logged",
                "body": "Private mood score",
                "tier": "alert",
                "urgency": "normal",
            },
            {
                "id": "IN-pub",
                "source": "ci",
                "title": "Tests passed",
                "body": "All green",
                "tier": "alert",
                "urgency": "normal",
            },
        ]
    )
    board = _FakeBoard(
        [
            {
                "id": "WK-priv",
                "title": "Private Medical Card",
                "status": "review",
                "privacy_scope": "private_required",
                "risk_level": "low",
            },
            {
                "id": "WK-pub",
                "title": "Public CLI Card",
                "status": "review",
                "privacy_scope": "non_private",
                "risk_level": "low",
            },
        ]
    )

    ctx = _make_ctx(
        cfg,
        approvals=approvals,
        asks=asks,
        informs=informs,
        board=board,
    )
    app = Starlette(
        routes=[
            *build_principal_io_routes(ctx),
            *build_board_routes(ctx),
        ]
    )
    app.add_middleware(RoleBearerAuthMiddleware, registry=_build_registry())
    client = TestClient(app)

    # 1. get_approval_plan blocks private approval & private path for cloud, allows public
    assert (
        client.get("/v1/approvals/AP-priv-src/plan", headers=_auth("admin-cloud")).status_code
        == 403
    )
    assert (
        client.get("/v1/approvals/AP-priv-path/plan", headers=_auth("admin-cloud")).status_code
        == 403
    )
    assert client.get("/v1/approvals/AP-pub/plan", headers=_auth("admin-cloud")).status_code == 200
    assert client.get("/v1/approvals/AP-priv-path/plan", headers=_auth("admin")).status_code == 200

    # 2. get_attention filters private approvals, asks, informs, and private_required cards
    r_att = client.get("/v1/attention?include_informs=true", headers=_auth("peer-cloud"))
    assert r_att.status_code == 200
    att_ids = {it["id"] for it in r_att.json()["items"]}
    assert att_ids == {"AP-pub", "AK-pub", "IN-pub", "WK-pub"}

    # 3. list_* filters private items & get_* returns 403 on private items for cloud
    assert [
        i["id"] for i in client.get("/v1/informs", headers=_auth("peer-cloud")).json()["informs"]
    ] == ["IN-pub"]
    assert client.get("/v1/informs/IN-priv", headers=_auth("peer-cloud")).status_code == 403
    assert client.get("/v1/informs/IN-pub", headers=_auth("peer-cloud")).status_code == 200

    assert [
        a["id"]
        for a in client.get("/v1/approvals", headers=_auth("peer-cloud")).json()["approvals"]
    ] == ["AP-pub"]
    assert client.get("/v1/approvals/AP-priv-src", headers=_auth("peer-cloud")).status_code == 403
    assert client.get("/v1/approvals/AP-priv-path", headers=_auth("peer-cloud")).status_code == 403

    assert [
        a["id"] for a in client.get("/v1/asks", headers=_auth("peer-cloud")).json()["asks"]
    ] == ["AK-pub"]
    assert client.get("/v1/asks/AK-priv", headers=_auth("peer-cloud")).status_code == 403
    assert client.get("/v1/asks/AK-priv", headers=_auth("admin")).status_code == 200

    # 4. GET /v1/board/validity-calibration filters private_required cards out of recent[]
    r_cal_cloud = client.get("/v1/board/validity-calibration", headers=_auth("peer-cloud"))
    assert r_cal_cloud.status_code == 200
    assert [e["card_id"] for e in r_cal_cloud.json()["recent"]] == ["WK-pub"]
    r_cal_local = client.get("/v1/board/validity-calibration", headers=_auth("admin"))
    assert {e["card_id"] for e in r_cal_local.json()["recent"]} == {"WK-priv", "WK-pub"}

    # 5. build_overview filters finished_agents, turns, telemetry, oneoffs, and redacts mypai_procs
    class _FakeDb:
        async def ping(self) -> bool:
            return True

        async def list_turn_telemetry(self, **_kwargs: Any) -> list[dict[str, Any]]:
            return [
                {
                    "call_id": "CL-priv",
                    "source": "session:lifeos-ops",
                    "caller_type": "session",
                    "title": "Private Medical Review",
                    "status": "done",
                    "started_at": "2027-01-02T10:00:00Z",
                    "finished_at": "2027-01-02T10:01:00Z",
                },
                {
                    "call_id": "CL-priv-oneoff",
                    "source": "lifeos-signal-harvest",
                    "caller_type": "workflow",
                    "title": "Signal harvest",
                    "status": "done",
                    "started_at": "2027-01-02T10:02:00Z",
                    "finished_at": "2027-01-02T10:03:00Z",
                },
                {
                    "call_id": "CL-pub",
                    "source": "agy:worker",
                    "caller_type": "workflow",
                    "title": "Public build",
                    "status": "done",
                    "started_at": "2027-01-02T10:04:00Z",
                    "finished_at": "2027-01-02T10:05:00Z",
                },
            ]

    class _FakeBridge:
        async def get_mypai_units(self) -> dict[str, Any]:
            return {"ok": True, "units": []}

        async def get_mypai_procs(self) -> dict[str, Any]:
            return {
                "ok": True,
                "summary": {"total_processes": 2},
                "processes": [
                    {
                        "pid": 100,
                        "unit": "mypai-signal-cli.service",
                        "cmdline": "signal-cli --config ~/agent-private/signal",
                    },
                    {
                        "pid": 101,
                        "unit": "mypai-gateway.service",
                        "cmdline": "python -m mypai.gateway",
                    },
                ],
                "by_unit": {
                    "mypai-signal-cli.service": [{"pid": 100, "cmdline": "signal-cli"}],
                    "mypai-gateway.service": [{"pid": 101, "cmdline": "python -m mypai.gateway"}],
                },
            }

    class _FakeRouting:
        desktop_bridge = _FakeBridge()

    class _FakeChannel:
        name = "signal"
        sse_connected = True

    ov = await build_overview(
        config=cfg,
        db=cast(Any, _FakeDb()),
        channel=cast(Any, _FakeChannel()),
        approvals=cast(Any, approvals),
        asks=cast(Any, asks),
        informs=cast(Any, informs),
        routing=cast(Any, _FakeRouting()),
        started_at=datetime.now(timezone.utc),
        probe_external=False,
        include_host=True,
        cloud_restricted=True,
    )
    assert [t["call_id"] for t in ov["turns"]] == ["CL-pub"]
    assert [t["call_id"] for t in ov["telemetry"]] == ["CL-pub"]
    assert [t["call_id"] for t in ov["oneoffs"]] == ["CL-pub"]
    assert [fa["call_id"] for fa in ov["finished_agents"]] == ["CL-pub"]

    # Also verify _redact_procs_for_cloud directly via GET /v1/proc for cloud vs local
    sys_ctx = _make_ctx(
        cfg,
        db=_FakeDb(),
        channel=_FakeChannel(),
        approvals=approvals,
        routing=_FakeRouting(),
    )
    sys_app = Starlette(routes=build_system_routes(sys_ctx))
    sys_app.add_middleware(RoleBearerAuthMiddleware, registry=_build_registry())
    sys_client = TestClient(sys_app)
    r_proc_cloud = sys_client.get("/v1/proc", headers=_auth("admin-cloud"))
    assert r_proc_cloud.status_code == 200
    proc_data = r_proc_cloud.json()
    assert [p["pid"] for p in proc_data["processes"]] == [101]
    assert "mypai-signal-cli.service" not in proc_data["by_unit"]


# ---------------------------------------------------------------------------
# Sec-P1-7: mpris_ctl blocks arbitrary *.desktop IDs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sec_p1_7_mpris_blocks_arbitrary_desktop_ids() -> None:
    # Explicit allowlisted audio player desktop IDs succeed
    assert "org.strawberrymusicplayer.strawberry.desktop" in ALLOWED_AUDIO_PLAYER_DESKTOP_IDS
    assert (
        validate_default_audio_player("org.strawberrymusicplayer.strawberry.desktop")
        == "org.strawberrymusicplayer.strawberry.desktop"
    )
    assert validate_default_audio_player("vlc.desktop") == "vlc.desktop"

    # Arbitrary non-allowlisted .desktop apps MUST be rejected
    for arbitrary in (
        "org.gnome.Terminal.desktop",
        "org.gnome.Console.desktop",
        "firefox.desktop",
        "evil-launcher.desktop",
    ):
        with pytest.raises(ValueError):
            validate_default_audio_player(arbitrary)

    launched: list[list[str]] = []
    ctrl = MprisController(
        player_launcher=lambda cmd: launched.append(cmd) or True,
        which=lambda name: f"/usr/bin/{name}",
    )
    res = await ctrl.launch_default_player(player_override="org.gnome.Terminal.desktop")
    assert res["ok"] is False
    assert res["launched"] is False
    assert launched == []


# ---------------------------------------------------------------------------
# Sec-P2-8: PIM backend & route error scrubbing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sec_p2_8_pim_errors_scrub_credentials_in_backend_and_routes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_imap = "super-secret-imap-pw-9911"
    secret_caldav = "super-secret-caldav-tok-8822"
    secret_carddav = "super-secret-carddav-pw-7733"

    class _BoomImap:
        def login(self, _user: str, password: str) -> tuple[str, list[bytes]]:
            raise imaplib.IMAP4.error(f"LOGIN failed for password={password}")

        def logout(self) -> None:
            pass

    imap = ImapBackend(
        ImapSettings(host="imap.example.com", username="u@example.com", password=secret_imap),
        imap_factory=lambda _s: _BoomImap(),
    )
    with pytest.raises(PimBackendError) as imap_exc:
        await imap.list_messages()
    assert secret_imap not in str(imap_exc.value)
    assert "[REDACTED]" in str(imap_exc.value)

    async def _boom_caldav(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed with Authorization: Bearer {secret_caldav}")

    caldav = CalDavBackend(
        CalDavSettings(url="https://dav.example.com/cal", bearer_token=secret_caldav),
        transport=httpx.MockTransport(_boom_caldav),
    )
    with pytest.raises(PimBackendError) as cal_exc:
        await caldav.list_events()
    assert secret_caldav not in str(cal_exc.value)
    assert "[REDACTED]" in str(cal_exc.value)

    async def _boom_carddav(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"timeout pw={secret_carddav}")

    carddav = CardDavBackend(
        CardDavSettings(url="https://dav.example.com/card", username="u", password=secret_carddav),
        transport=httpx.MockTransport(_boom_carddav),
    )
    with pytest.raises(PimBackendError) as card_exc:
        await carddav.list_contacts()
    assert secret_carddav not in str(card_exc.value)
    assert "[REDACTED]" in str(card_exc.value)

    # Route-level scrubbing: even an unexpected exception leaking env secret is scrubbed in response & logs
    cfg = GatewayConfig()
    svc = PimService(
        cfg.pim,
        env={"PIM_IMAP_PASSWORD": secret_imap},
        imap_backend=imap,
    )
    ctx = _make_ctx(cfg, pim=svc)
    app = Starlette(routes=build_pim_routes(ctx))
    app.add_middleware(RoleBearerAuthMiddleware, registry=_build_registry())
    client = TestClient(app)

    with caplog.at_level(logging.WARNING, logger="mypai.gateway.routes.pim"):
        resp = client.get("/v1/pim/mail", headers=_auth("admin"))
    assert resp.status_code == 502
    assert secret_imap not in resp.text
    for rec in caplog.records:
        assert secret_imap not in rec.getMessage()


# ---------------------------------------------------------------------------
# Sec-P2-9 & P2-12: Workflow response filtering & hotrun-omp-real-home local-only
# ---------------------------------------------------------------------------


def test_sec_p2_9_and_p2_12_workflow_cloud_filtering_and_hotrun_local_only() -> None:
    cfg = GatewayConfig()

    class _FakeWorkflows:
        async def list_dags(self, **_kwargs: Any) -> list[dict[str, Any]]:
            return [
                {
                    "fileName": "lifeos-daily.yaml",
                    "dag": {"name": "lifeos-daily", "queue": "cron-local"},
                },
                {
                    "fileName": "pim-sync-local.yaml",
                    "dag": {"name": "pim-sync-local", "queue": "cron-local"},
                },
                {
                    "fileName": "personal-signal-ingest.yaml",
                    "dag": {"name": "personal-signal-ingest"},
                },
                {
                    "fileName": "board-build-cloud.yaml",
                    "dag": {"name": "board-build-cloud", "queue": "build-cloud"},
                },
            ]

    def _dagu_mcp_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        if method == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"protocolVersion": "2025-03-26"},
                },
                headers={"mcp-session-id": "sess-1"},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        params = body.get("params") or {}
        args = params.get("arguments") or {}
        op_name = args.get("action") or args.get("op")
        if op_name == "list_dags":
            payload = {
                "count": 3,
                "dags": [
                    {"name": "lifeos-daily", "queue": "cron-local"},
                    {"name": "pim-sync-local", "queue": "cron-local"},
                    {"name": "board-build-cloud", "queue": "build-cloud"},
                ],
            }
        else:
            # Simulates get_dag_run / watch by dagRunId alone resolving to a private DAG
            payload = {
                "dagRun": {
                    "dagRunId": args.get("dagRunId", "run-1"),
                    "name": "lifeos-security-hygiene",
                    "status": "running",
                }
            }
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
            },
        )

    class _FakeRouting:
        desktop_bridge = None

        async def route_approval(self, **_kwargs: Any) -> dict[str, Any]:
            return {"id": "AP-1", "status": "pending"}

    ctx = _make_ctx(
        cfg,
        workflows=_FakeWorkflows(),
        routing=_FakeRouting(),
    )
    app = Starlette(
        routes=[
            *build_system_routes(ctx),
            *build_workflow_proxy_routes(
                ctx,
                dagu_mcp_transport=httpx.MockTransport(_dagu_mcp_handler),
            ),
        ]
    )
    app.add_middleware(RoleBearerAuthMiddleware, registry=_build_registry())
    client = TestClient(app)

    # 1. GET /v1/workflows/dags filters private DAGs for cloud callers, keeps all for local
    r_dags_cloud = client.get("/v1/workflows/dags", headers=_auth("admin-cloud"))
    assert r_dags_cloud.status_code == 200
    assert [d["dag"]["name"] for d in r_dags_cloud.json()["dags"]] == ["board-build-cloud"]
    assert r_dags_cloud.json()["count"] == 1

    r_dags_local = client.get("/v1/workflows/dags", headers=_auth("admin"))
    assert r_dags_local.status_code == 200
    assert r_dags_local.json()["count"] == 4

    # 2. POST /v1/workflows/read filters private DAGs in list_dags response for cloud
    r_read_list = client.post(
        "/v1/workflows/read",
        headers=_auth("peer-cloud"),
        json={"arguments": {"action": "list_dags"}},
    )
    assert r_read_list.status_code == 200
    text_body = r_read_list.json()["result"]["content"][0]["text"]
    parsed_list = json.loads(text_body)
    assert [d["name"] for d in parsed_list["dags"]] == ["board-build-cloud"]
    assert parsed_list["count"] == 1

    # 3. POST /v1/workflows/{read,watch} by dagRunId resolving to private DAG -> 403 for cloud
    for ep in ("/v1/workflows/read", "/v1/workflows/watch"):
        r_priv_run = client.post(
            ep,
            headers=_auth("peer-cloud"),
            json={"arguments": {"action": "get_dag_run", "dagRunId": "run-secret-123"}},
        )
        assert r_priv_run.status_code == 403

    # Local admin can still read that private run
    r_local_run = client.post(
        "/v1/workflows/read",
        headers=_auth("admin"),
        json={"arguments": {"action": "get_dag_run", "dagRunId": "run-secret-123"}},
    )
    assert r_local_run.status_code == 200

    # 4. Sec-P2-12: hotrun-omp-real-home denied for cloud tokens (403)
    for cloud_role in ("admin-cloud", "peer-cloud", "limited"):
        r_hotrun = client.post(
            "/v1/privileged/run",
            headers=_auth(cloud_role),
            json={"profile": "hotrun-omp-real-home", "args": []},
        )
        assert r_hotrun.status_code == 403


# ---------------------------------------------------------------------------
# Sec-P2-10: Recursive _strip_ephemeral_trace_metadata
# ---------------------------------------------------------------------------


def test_sec_p2_10_strip_ephemeral_trace_metadata_is_recursive() -> None:
    raw = {
        "safe_top": 42,
        "thinking": "secret chain of thought",
        "system_prompt": "secret system prompt",
        "messages": [{"role": "user", "content": "private"}],
        "raw_response": {"body": "full raw"},
        "nested": {
            "keep": "yes",
            "prompt": "nested prompt",
            "tools": [{"name": "bash"}],
            "deep": {
                "assistant_text": "nested reply",
                "text_preview": "preview",
                "live_trace": ["step1"],
                "System_Prompt": "case-variant prompt",
                "ok_metric": 3.14,
            },
        },
        "items": [
            {"id": 1, "thinking": "inside list", "messages": ["a"], "raw_response": "raw"},
            ["plain", {"prompt": "deep list", "keep": True}],
        ],
    }
    cleaned = _strip_ephemeral_trace_metadata(raw)
    assert cleaned == {
        "safe_top": 42,
        "nested": {
            "keep": "yes",
            "deep": {
                "ok_metric": 3.14,
            },
        },
        "items": [
            {"id": 1},
            ["plain", {"keep": True}],
        ],
    }
