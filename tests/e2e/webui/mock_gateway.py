"""In-process ASGI mock Principal Gateway for Layer 2 (WebUI) and Layer 3 (Console) E2E tests.

Serves the real built Svelte 5 SPA from ``src/webui/dist`` alongside deterministic JSON,
SSE, and cookie/ticket auth endpoints with zero Postgres or live daemon dependencies.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import secrets
import socket
import threading
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Route

from mypai.gateway.context import UI_LOGIN_CSP, UI_SECURITY_HEADERS, UI_SPA_CSP
from mypai.gateway.ui_auth import sanitize_next_path
from mypai.gateway.ui_login import render_login_page

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_WEB_DIST_DIR = REPO_ROOT / "src" / "webui" / "dist"

MOCK_UI_USERNAME = "mypai"
MOCK_UI_PASSWORD = "e2e-test-password"
MOCK_BRIDGE_TOKEN = "e2e-desktop-bridge-token"
MOCK_COOKIE_NAME = "mypai_ui_session"

_ASSET_CONTENT_TYPES: dict[str, str] = {
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".json": "application/json; charset=utf-8",
    ".wasm": "application/wasm",
}


def _iso_now(offset_seconds: int = 0) -> str:
    dt = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return dt.isoformat().replace("+00:00", "Z")


def _default_stage_routes(scope: str) -> dict[str, dict[str, str]]:
    if scope == "private_required":
        local = {"lane": "LOCAL", "runner": "lifeos-local"}
        return {"intake": local, "plan": local, "build": local, "verify": local, "ship": local}
    return {
        "intake": {"lane": "LOCAL", "runner": "lifeos-local"},
        "plan": {"lane": "CLOUD", "runner": "agy"},
        "build": {"lane": "CLOUD", "runner": "omp-cloud"},
        "verify": {"lane": "CLOUD", "runner": "omp-cloud"},
        "ship": {"lane": "LOCAL", "runner": "lifeos-local"},
    }


def _seed_cards() -> list[dict[str, Any]]:
    now = "2027-01-02T14:00:00Z"
    earlier = "2027-01-02T12:30:00Z"
    return [
        {
            "id": "WK-00000000-0000-7000-8000-000000000101",
            "short_id": "WK-0101",
            "idempotency_key": None,
            "title": "Tighten OKLCH surface contrast in Half Console",
            "description": "Calibrate 3-tier neutral surfaces and low-chroma hairline dividers.",
            "source": "principal",
            "privacy_scope": "non_private",
            "stage_routes": _default_stage_routes("non_private"),
            "status": "review",
            "park_reason": None,
            "resume_status": None,
            "priority": 10,
            "risk_level": "low",
            "repo_path": "/repo/mypai",
            "plan_id": "PL-0101",
            "plan_short_id": "PL-0101",
            "plan_approved": True,
            "needs_plan_approval": False,
            "worktree_path": None,
            "branch_name": "board/WK-0101",
            "base_commit_sha": "e720214",
            "build_commit_sha": "a1b2c3d",
            "plan_base_commit_sha": "e720214",
            "applicability_json": None,
            "applicability_checked_at": None,
            "latest_evidence_id": "EV-0101",
            "latest_evidence_short_id": "EV-0101",
            "approval_id": None,
            "approval_short_id": None,
            "active_dagu_run_id": None,
            "active_dagu_dag": None,
            "attempt_count": 1,
            "infra_retry_count": 0,
            "backoff_until": None,
            "stage_started_at": earlier,
            "merged_from_ids": [],
            "revision_count": 0,
            "revisions_json": [],
            "last_error": None,
            "error_class": None,
            "error_detail": "",
            "metadata": {},
            "created_at": earlier,
            "updated_at": now,
        },
        {
            "id": "WK-00000000-0000-7000-8000-000000000102",
            "short_id": "WK-0102",
            "idempotency_key": None,
            "title": "Add unified preferences facade for Console and WebUI",
            "description": "Synchronize theme, zoom, focus halo, and half-dock position via Gateway.",
            "source": "principal",
            "privacy_scope": "non_private",
            "stage_routes": _default_stage_routes("non_private"),
            "status": "planned",
            "park_reason": None,
            "resume_status": None,
            "priority": 20,
            "risk_level": "low",
            "repo_path": "/repo/mypai",
            "plan_id": "PL-0102",
            "plan_short_id": "PL-0102",
            "plan_approved": False,
            "needs_plan_approval": True,
            "worktree_path": None,
            "branch_name": "board/WK-0102",
            "base_commit_sha": "e720214",
            "build_commit_sha": None,
            "plan_base_commit_sha": "e720214",
            "applicability_json": None,
            "applicability_checked_at": None,
            "latest_evidence_id": None,
            "latest_evidence_short_id": None,
            "approval_id": None,
            "approval_short_id": None,
            "active_dagu_run_id": None,
            "active_dagu_dag": None,
            "attempt_count": 1,
            "infra_retry_count": 0,
            "backoff_until": None,
            "stage_started_at": earlier,
            "merged_from_ids": [],
            "revision_count": 0,
            "revisions_json": [],
            "last_error": None,
            "error_class": None,
            "error_detail": "",
            "metadata": {},
            "created_at": earlier,
            "updated_at": now,
        },
        {
            "id": "WK-00000000-0000-7000-8000-000000000103",
            "short_id": "WK-0103",
            "idempotency_key": None,
            "title": "Audit local PIM CalDAV sync cadence",
            "description": "Verify local-only IMAP/CalDAV sync interval and stale threshold.",
            "source": "lifeos",
            "privacy_scope": "private_required",
            "stage_routes": _default_stage_routes("private_required"),
            "status": "ideas",
            "park_reason": None,
            "resume_status": None,
            "priority": 40,
            "risk_level": "low",
            "repo_path": "/repo/mypai",
            "plan_id": None,
            "plan_short_id": None,
            "plan_approved": False,
            "needs_plan_approval": False,
            "worktree_path": None,
            "branch_name": None,
            "base_commit_sha": None,
            "build_commit_sha": None,
            "plan_base_commit_sha": None,
            "applicability_json": None,
            "applicability_checked_at": None,
            "latest_evidence_id": None,
            "latest_evidence_short_id": None,
            "approval_id": None,
            "approval_short_id": None,
            "active_dagu_run_id": None,
            "active_dagu_dag": None,
            "attempt_count": 0,
            "infra_retry_count": 0,
            "backoff_until": None,
            "stage_started_at": earlier,
            "merged_from_ids": [],
            "revision_count": 0,
            "revisions_json": [],
            "last_error": None,
            "error_class": None,
            "error_detail": "",
            "metadata": {},
            "created_at": earlier,
            "updated_at": now,
        },
        {
            "id": "WK-00000000-0000-7000-8000-000000000104",
            "short_id": "WK-0104",
            "idempotency_key": None,
            "title": "Shipped baseline Playwright E2E harness",
            "description": "Verified 4-layer E2E harness across WebUI, Console, and GNOME 51.",
            "source": "principal",
            "privacy_scope": "non_private",
            "stage_routes": _default_stage_routes("non_private"),
            "status": "shipped",
            "park_reason": None,
            "resume_status": None,
            "priority": 50,
            "risk_level": "low",
            "repo_path": "/repo/mypai",
            "plan_id": "PL-0104",
            "plan_short_id": "PL-0104",
            "plan_approved": True,
            "needs_plan_approval": False,
            "worktree_path": None,
            "branch_name": "board/WK-0104",
            "base_commit_sha": "e720214",
            "build_commit_sha": "d4e5f60",
            "plan_base_commit_sha": "e720214",
            "applicability_json": None,
            "applicability_checked_at": None,
            "latest_evidence_id": None,
            "latest_evidence_short_id": None,
            "approval_id": None,
            "approval_short_id": None,
            "active_dagu_run_id": None,
            "active_dagu_dag": None,
            "attempt_count": 1,
            "infra_retry_count": 0,
            "backoff_until": None,
            "stage_started_at": earlier,
            "merged_from_ids": [],
            "revision_count": 0,
            "revisions_json": [],
            "last_error": None,
            "error_class": None,
            "error_detail": "",
            "metadata": {},
            "created_at": earlier,
            "updated_at": now,
        },
        {
            "id": "WK-00000000-0000-7000-8000-000000000105",
            "short_id": "WK-0105",
            "idempotency_key": None,
            "title": "Defer LibreWolf bookmark sync until M24",
            "description": "Hold browser extension integration cleanly for Milestone 24.",
            "source": "principal",
            "privacy_scope": "non_private",
            "stage_routes": _default_stage_routes("non_private"),
            "status": "parked",
            "park_reason": "someday",
            "resume_status": "ideas",
            "priority": 80,
            "risk_level": "low",
            "repo_path": "/repo/mypai",
            "plan_id": None,
            "plan_short_id": None,
            "plan_approved": False,
            "needs_plan_approval": False,
            "worktree_path": None,
            "branch_name": None,
            "base_commit_sha": None,
            "build_commit_sha": None,
            "plan_base_commit_sha": None,
            "applicability_json": None,
            "applicability_checked_at": None,
            "latest_evidence_id": None,
            "latest_evidence_short_id": None,
            "approval_id": None,
            "approval_short_id": None,
            "active_dagu_run_id": None,
            "active_dagu_dag": None,
            "attempt_count": 0,
            "infra_retry_count": 0,
            "backoff_until": None,
            "stage_started_at": earlier,
            "merged_from_ids": [],
            "revision_count": 0,
            "revisions_json": [],
            "last_error": None,
            "error_class": None,
            "error_detail": "",
            "metadata": {},
            "created_at": earlier,
            "updated_at": now,
        },
    ]


def _seed_turns() -> list[dict[str, Any]]:
    return [
        {
            "id": 1,
            "role": "principal",
            "source_channel": "console",
            "content": "Summarize active MyPAI services and open review cards.",
            "created_at": "2027-01-02T13:55:00Z",
            "attachments": [],
            "kind": "chat",
            "ref_entity_id": None,
            "slash_command": None,
            "metadata": {},
        },
        {
            "id": 2,
            "role": "assistant",
            "source_channel": "console",
            "content": (
                "All 5 core daemons are healthy. You have **1 card in review** (`WK-0101`) "
                "and **1 plan awaiting approval** (`WK-0102`)."
            ),
            "created_at": "2027-01-02T13:55:04Z",
            "attachments": [],
            "kind": "chat",
            "ref_entity_id": None,
            "slash_command": None,
            "metadata": {"model": "strata:chat"},
        },
    ]


@dataclass
class MockSession:
    token: str
    csrf_token: str
    auth_method: str
    expires_at: str


@dataclass
class MockGatewayState:
    """Mutable deterministic state backing the in-process ASGI mock Gateway."""

    dist_dir: Path = DEFAULT_WEB_DIST_DIR
    username: str = MOCK_UI_USERNAME
    password: str = MOCK_UI_PASSWORD
    bridge_token: str = MOCK_BRIDGE_TOKEN
    base_url: str = "http://127.0.0.1:22085"

    sessions: dict[str, MockSession] = field(default_factory=dict)
    tickets: dict[str, str] = field(default_factory=dict)
    ticket_mints: list[dict[str, Any]] = field(default_factory=list)
    action_log: list[dict[str, Any]] = field(default_factory=list)
    steer_log: list[dict[str, Any]] = field(default_factory=list)

    # Test control hooks (used by Layer 3 Console 401 re-mint tests)
    force_next_ui_401: int = 0
    force_next_session_401: int = 0

    routing_mode: str = "auto"
    friction_capture_enabled: bool = False
    work_complete_enabled: bool = True
    preferences: dict[str, Any] = field(
        default_factory=lambda: {
            "theme": "dark",
            "color_scheme": "dark",
            "font_scale": 100,
            "focus_halo": True,
            "default_console_mode": "half",
            "half_console_position": "right",
            "show_myinfo": True,
            "show_net_disk": True,
            "hide_activities_button": True,
            "myinfo_position": "left",
            "mypai_position": "right",
            "myinfo_refresh_seconds": 2,
            "friction_capture_enabled": False,
            "bauchbinde_enabled": True,
            "bauchbinde_source": "",
            "bauchbinde_interval_seconds": 30,
            "bauchbinde_duration_ms": 6000,
            "default_audio_player": "strawberry",
        }
    )
    gateway_active_calls: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {
                "call_id": "CL-gw-e2e-1",
                "parent_call_id": None,
                "root_session_class": "gateway",
                "actor": "review-judge",
                "source": "review-judge",
                "title": "Evaluate WK-0101 diff",
                "model": "strata:chat",
                "resolved_model": "strata:chat",
                "lane": "local",
                "runner": "gateway-llm",
                "tools": [{"id": "t-gw-1", "name": "diff_inspect", "status": "done"}],
                "thinking": "Checking contrast tokens and hairline borders.",
                "text_preview": "No WCAG contrast regressions detected.",
                "tokens": {"input": 420, "cached_input": 180, "output": 95, "total": 515},
                "status": "running",
                "abortable": True,
                "started_at": "2027-01-02T13:59:10Z",
                "updated_at": "2027-01-02T13:59:18Z",
            }
        ]
    )

    cards: list[dict[str, Any]] = field(default_factory=_seed_cards)
    chat_turns: list[dict[str, Any]] = field(default_factory=_seed_turns)
    next_turn_id: int = 3
    sse_seq: int = 1
    sse_subscribers: list[asyncio.Queue[tuple[str, dict[str, Any]]]] = field(default_factory=list)
    _loop: asyncio.AbstractEventLoop | None = None

    def reset(self) -> None:
        """Reset all mutable domain state while keeping server port and subscriber list valid."""
        self.sessions.clear()
        self.tickets.clear()
        self.ticket_mints.clear()
        self.action_log.clear()
        self.steer_log.clear()
        self.force_next_ui_401 = 0
        self.force_next_session_401 = 0
        self.routing_mode = "auto"
        self.friction_capture_enabled = False
        self.work_complete_enabled = True
        self.preferences = {
            "theme": "dark",
            "color_scheme": "dark",
            "font_scale": 100,
            "focus_halo": True,
            "default_console_mode": "half",
            "half_console_position": "right",
            "show_myinfo": True,
            "show_net_disk": True,
            "hide_activities_button": True,
            "myinfo_position": "left",
            "mypai_position": "right",
            "myinfo_refresh_seconds": 2,
            "friction_capture_enabled": False,
            "bauchbinde_enabled": True,
            "bauchbinde_source": "",
            "bauchbinde_interval_seconds": 30,
            "bauchbinde_duration_ms": 6000,
            "default_audio_player": "strawberry",
        }
        self.gateway_active_calls = [
            {
                "call_id": "CL-gw-e2e-1",
                "parent_call_id": None,
                "root_session_class": "gateway",
                "actor": "review-judge",
                "source": "review-judge",
                "title": "Evaluate WK-0101 diff",
                "model": "strata:chat",
                "resolved_model": "strata:chat",
                "lane": "local",
                "runner": "gateway-llm",
                "tools": [{"id": "t-gw-1", "name": "diff_inspect", "status": "done"}],
                "thinking": "Checking contrast tokens and hairline borders.",
                "text_preview": "No WCAG contrast regressions detected.",
                "tokens": {"input": 420, "cached_input": 180, "output": 95, "total": 515},
                "status": "running",
                "abortable": True,
                "started_at": "2027-01-02T13:59:10Z",
                "updated_at": "2027-01-02T13:59:18Z",
            }
        ]
        self.cards = _seed_cards()
        self.chat_turns = _seed_turns()
        self.next_turn_id = 3

    def create_session(self, *, auth_method: str = "password") -> MockSession:
        token = f"sess_{secrets.token_urlsafe(24)}"
        csrf = f"csrf_{secrets.token_urlsafe(18)}"
        sess = MockSession(
            token=token,
            csrf_token=csrf,
            auth_method=auth_method,
            expires_at=_iso_now(3600),
        )
        self.sessions[token] = sess
        return sess

    def mint_ticket(self, next_path: str = "/ui") -> tuple[str, str]:
        safe_next = sanitize_next_path(next_path)
        ticket = f"tkt_{secrets.token_urlsafe(18)}"
        self.tickets[ticket] = safe_next
        self.ticket_mints.append({"ticket": ticket, "next": safe_next, "ts": _iso_now()})
        return ticket, safe_next

    def publish_sse(self, event_name: str, payload: dict[str, Any]) -> None:
        self.sse_seq += 1
        data = {**payload, "seq": self.sse_seq, "ts": _iso_now()}
        loop = self._loop
        for queue in list(self.sse_subscribers):
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(queue.put_nowait, (event_name, data))
            else:
                queue.put_nowait((event_name, data))

    def build_overview(self, *, include_host: bool = True) -> dict[str, Any]:
        counts_by_status: dict[str, int] = {}
        for c in self.cards:
            st = str(c.get("status") or "ideas")
            counts_by_status[st] = counts_by_status.get(st, 0) + 1
        attention_count = sum(
            1
            for c in self.cards
            if c.get("status") == "review"
            or (c.get("status") == "planned" and bool(c.get("needs_plan_approval")))
        )
        in_flight_count = sum(
            1
            for c in self.cards
            if c.get("status") in ("planning", "building", "verifying", "shipping")
        )
        active_count = sum(1 for c in self.cards if c.get("status") not in ("shipped", "parked"))
        presence: dict[str, Any] = {
            "preferred_channel": "messenger" if self.routing_mode == "mobile" else "desktop",
            "last_interaction_channel": "desktop",
            "last_interaction_surface": "console",
            "last_interaction_at": "2027-01-02T14:00:00Z",
            "desktop_bridge_connected": True,
            "desktop_active": True,
            "desktop_available": True,
            "desktop_idle_ms": 1200,
            "desktop_locked": False,
            "desktop_dnd": self.routing_mode == "dnd",
            "manual_dnd": self.routing_mode == "dnd",
            "in_silent_hours": False,
            "in_meeting": False,
            "mobile_available": True,
            "mobile_connected_count": 1,
            "phone_call_active": False,
            "call_state": "idle",
            "routing_mode": self.routing_mode,
            "desktop_music": {
                "status": "paused",
                "player": "org.mpris.MediaPlayer2.strawberry",
                "title": "Ambient Focus Loop",
                "artist": "MyPAI Radio",
                "players": [
                    {
                        "name": "org.mpris.MediaPlayer2.strawberry",
                        "identity": "Strawberry",
                        "status": "paused",
                        "title": "Ambient Focus Loop",
                    },
                    {
                        "name": "org.mpris.MediaPlayer2.mpv",
                        "identity": "mpv",
                        "status": "stopped",
                    },
                ],
            },
            "mic_recording": {"active": False, "mode": "idle"},
        }
        return {
            "generated_at": _iso_now(),
            "last_event_ts": _iso_now(),
            "include_host": include_host,
            "active_runs": {
                "active_sessions": 2,
                "busy_sessions": 1,
                "running_turns": 1,
                "active_board_cards": in_flight_count,
                "total_running": 1,
            },
            "status_summary": {
                "running": 1,
                "running_workflows": 0,
                "idle": 2,
                "unread_informs": 1,
                "open_approvals": 1,
                "open_asks": 1,
            },
            "status_ribbon": "1 running · 1 approval · 1 ask",
            "counts": {
                "open_approvals": 1,
                "open_asks": 1,
                "unread_informs": 1,
                "board_cards": len(self.cards),
            },
            "board": {
                "cards": copy.deepcopy(self.cards),
                "counts": counts_by_status,
                "wip": {"planning": 0, "building": 0, "verifying": 0, "shipping": 0},
                "attention_count": attention_count,
                "in_flight_count": in_flight_count,
                "active_count": active_count,
            },
            "chat": {
                "state": "idle",
                "session_id": "principal-chat-e2e",
                "turn_count": len(self.chat_turns),
            },
            "daemons": {
                "gateway": {
                    "ok": True,
                    "db": True,
                    "sse_connected": True,
                    "uptime_s": 4200,
                    "url": self.base_url,
                },
                "local_router": {
                    "ok": True,
                    "models": 4,
                    "latency_ms": 11,
                    "url": "http://127.0.0.1:21080",
                },
                "dagu": {
                    "ok": True,
                    "active_runs": 1,
                    "latency_ms": 14,
                    "url": "http://127.0.0.1:22086",
                    "proxy_url": "/dagu/",
                },
                "pulse": {"ok": True, "latency_ms": 9, "url": "http://127.0.0.1:22087"},
                "syncthing": {"ok": True, "latency_ms": 8, "url": "http://127.0.0.1:8384"},
            },
            "inference": {
                "ok": True,
                "latency_ms": 11,
                "count": 3,
                "models": [
                    {"id": "chat", "owned_by": "local-chat-strata"},
                    {"id": "tiny", "owned_by": "local-tiny"},
                    {"id": "embedding", "owned_by": "local-embedding"},
                ],
                "ui_url": "http://127.0.0.1:21080/ui",
                "base_url": "http://127.0.0.1:21080/v1",
            },
            "host": {
                "mypai": {
                    "ok": True,
                    "summary": {
                        "active_services": 5,
                        "total_services": 5,
                        "total_memory_mib": 412,
                    },
                    "services": [
                        {
                            "name": "mypai-gateway.service",
                            "active_state": "active",
                            "sub_state": "running",
                            "main_pid": 1101,
                            "memory_mib": 124,
                        },
                        {
                            "name": "mypai-console.service",
                            "active_state": "active",
                            "sub_state": "running",
                            "main_pid": 1102,
                            "memory_mib": 188,
                        },
                    ],
                },
                "local_inference": {
                    "ok": True,
                    "summary": {
                        "active_services": 3,
                        "total_services": 3,
                        "total_memory_mib": 2048,
                    },
                    "services": [
                        {
                            "name": "local-router.service",
                            "active_state": "active",
                            "sub_state": "running",
                            "main_pid": 1201,
                            "memory_mib": 96,
                        },
                    ],
                },
                "procs": None,
                "local_inference_procs": None,
                "inference_host": {
                    "gpus": [
                        {
                            "card": "card0",
                            "name": "Radeon 7900 XTX (dGPU)",
                            "role": "dgpu",
                            "vram_used_mib": 14336,
                            "vram_total_mib": 24576,
                            "gpu_busy_percent": 18,
                            "temp_edge_c": 48,
                        }
                    ],
                    "s3_hook": {"installed": True, "executable": True, "freeze_dropin_ok": True},
                },
                "inference_router": {
                    "ok": True,
                    "status": "healthy",
                    "degraded": False,
                    "latency_ms": 11,
                    "ui_url": "http://127.0.0.1:21080/ui",
                    "base_url": "http://127.0.0.1:21080/v1",
                    "backends": [
                        {
                            "role": "chat",
                            "status": "online",
                            "enabled": True,
                            "online": True,
                            "port": 20080,
                            "alias": "strata-chat",
                            "active_calls": 0,
                            "calls_24h": 42,
                            "tokens_24h": 128400,
                        }
                    ],
                    "slots": {"available": True, "active": 0, "total": 4},
                    "models": [{"id": "chat"}, {"id": "tiny"}],
                    "usage_24h": {
                        "calls": 42,
                        "calls_active": 0,
                        "input_tokens": 98000,
                        "cached_input_tokens": 62000,
                        "output_tokens": 30400,
                        "total_tokens": 128400,
                        "cache_pct": 63.2,
                        "total_duration_s": 88.4,
                        "estimated_cost_usd": 0.0,
                        "errors": 0,
                    },
                },
                "mobile_devices": {
                    "ok": True,
                    "available": True,
                    "count": 1,
                    "connected_count": 1,
                    "devices": [
                        {
                            "id": "dev-pixel-1",
                            "name": "Pixel 9",
                            "type": "phone",
                            "connected": True,
                            "reachable": True,
                            "paired": True,
                            "battery_level": 84,
                            "battery_charging": False,
                            "call_state": "idle",
                            "phone_call_active": False,
                        }
                    ],
                },
                "mobile_presence": presence,
            },
            "presence": presence,
            "mobile_presence": presence,
            "pim": {
                "configured": True,
                "stale": False,
                "generated_at": "2027-01-02T13:50:00Z",
                "today_event_count": 2,
                "upcoming_event_count": 3,
                "unread_count": 2,
                "contacts_count": 48,
                "in_meeting": False,
                "next_event_in_minutes": 45,
            },
            "last_interaction_channel": "desktop",
            "work_complete_enabled": self.work_complete_enabled,
            "agents": [
                {
                    "id": "session:principal-chat",
                    "pid": 2001,
                    "source": "gateway",
                    "type": "named_session",
                    "kind": "chat",
                    "caller_type": "principal",
                    "llm": "strata:chat",
                    "created_at": "2027-01-02T10:00:00Z",
                    "title": "Principal Chat",
                    "session_id": "principal-chat-e2e",
                    "session_title": "Principal Chat",
                    "status": "idle",
                    "lifecycle_state": "idle",
                    "stall_reason": None,
                    "steerable": True,
                    "steer_target": "session:principal-chat",
                    "busy": False,
                    "cwd": "/home/user/agent-private/lifeos",
                    "owner": "mypai-gateway",
                    "peers_role": "coordinator",
                    "approver": "principal",
                    "turn_count": len(self.chat_turns),
                    "idle_remaining_s": 540,
                    "start": "2027-01-02T10:00:00Z",
                    "context_tokens": 18400,
                    "max_context_tokens": 131072,
                },
                {
                    "id": "session:lifeos-ops",
                    "pid": 2002,
                    "source": "gateway",
                    "type": "named_session",
                    "kind": "ops",
                    "caller_type": "peer",
                    "llm": "strata:chat",
                    "created_at": "2027-01-02T11:15:00Z",
                    "title": "LifeOS Ops",
                    "session_id": "lifeos-ops-e2e",
                    "session_title": "LifeOS Ops",
                    "status": "running",
                    "lifecycle_state": "running",
                    "stall_reason": None,
                    "steerable": True,
                    "steer_target": "session:lifeos-ops",
                    "busy": True,
                    "cwd": "/home/user/agent-private/lifeos",
                    "owner": "mypai-gateway",
                    "peers_role": "peer",
                    "approver": "principal",
                    "turn_count": 4,
                    "idle_remaining_s": None,
                    "start": "2027-01-02T11:15:00Z",
                    "context_tokens": 24100,
                    "max_context_tokens": 131072,
                },
            ],
            "informs": [
                {
                    "id": "IN-0001",
                    "title": "Nightly backup completed",
                    "body": "ZFS snapshot completed cleanly in 14s.",
                    "tier": "work_complete",
                    "urgency": "low",
                    "source": "dagu",
                    "interaction_mode": "confirm",
                    "read_at": None,
                    "created_at": "2027-01-02T13:30:00Z",
                    "metadata": {},
                }
            ],
            "asks": [
                {
                    "id": "AK-0001",
                    "short_id": "AK-0001",
                    "status": "pending",
                    "urgency": "normal",
                    "source": "session:lifeos-ops",
                    "title": "Schedule weekly review?",
                    "summary": "Pick a preferred slot for Sunday review.",
                    "options": ["17:00", "19:00", "Skip"],
                    "allow_multiple": False,
                    "free_text": True,
                    "created_at": "2027-01-02T13:45:00Z",
                }
            ],
            "approvals": [
                {
                    "id": "AP-0001",
                    "short_id": "AP-0001",
                    "status": "pending",
                    "risk": "normal",
                    "urgency": "normal",
                    "source": "dagu:board-ship",
                    "title": "Restart mypai-console.service",
                    "summary": "Apply updated CSS bundle after build verification.",
                    "created_at": "2027-01-02T13:50:00Z",
                }
            ],
            "open_requests": [
                {
                    "id": "AP-0001",
                    "kind": "approval",
                    "status": "pending",
                    "risk": "normal",
                    "urgency": "normal",
                    "source": "dagu:board-ship",
                    "title": "Restart mypai-console.service",
                    "summary": "Apply updated CSS bundle after build verification.",
                    "created_at": "2027-01-02T13:50:00Z",
                },
                {
                    "id": "AK-0001",
                    "kind": "ask",
                    "status": "pending",
                    "risk": "normal",
                    "urgency": "normal",
                    "source": "session:lifeos-ops",
                    "title": "Schedule weekly review?",
                    "summary": "Pick a preferred slot for Sunday review.",
                    "options": ["17:00", "19:00", "Skip"],
                    "created_at": "2027-01-02T13:45:00Z",
                },
            ],
            "recent_history": [],
            "decision_audit": [],
            "events": [],
            "telemetry": [
                {
                    "call_id": "CL-e2e-root-1",
                    "short_id": "CL-root1",
                    "parent_call_id": None,
                    "root_session_class": "chat",
                    "runner": "omp",
                    "lane": "LOCAL",
                    "source": "session:principal-chat",
                    "caller_type": "principal",
                    "client_id": "principal-chat",
                    "model": "chat",
                    "resolved_model": "strata-chat",
                    "title": "Principal Chat Turn",
                    "status": "ok",
                    "input_tokens": 4200,
                    "cached_input_tokens": 2800,
                    "output_tokens": 310,
                    "tool_calls": 1,
                    "duration_ms": 1450,
                    "cost_usd": 0.0,
                    "api_equiv_usd": 0.012,
                    "error_summary": None,
                    "started_at": "2027-01-02T13:55:00Z",
                    "finished_at": "2027-01-02T13:55:01Z",
                }
            ],
            "turns": [],
            "finished_agents": [
                {
                    "agent_id": "dagu:board-verify/run-e2e-42",
                    "session_id": None,
                    "source": "dagu:board-verify",
                    "harness_call": "omp-call",
                    "title": "board-verify · WK-0101",
                    "session_size_bytes": 16384,
                    "model": "chat",
                    "resolved_model": "strata-chat",
                    "status": "ok",
                    "duration_ms": 18200,
                    "finished_at": "2027-01-02T13:40:00Z",
                    "total_tokens": 9420,
                    "cost_usd": 0.0,
                    "api_equiv_usd": 0.028,
                    "call_id": "CL-e2e-dagu-42",
                }
            ],
            "router_usage": {"models_hierarchy": []},
            "rpc_turns": [],
            "oneoffs": [],
        }

    def build_attention(self, *, include_informs: bool = False) -> dict[str, Any]:
        items: list[dict[str, Any]] = [
            {
                "id": "AP-0001",
                "short_id": "AP-0001",
                "kind": "approval",
                "urgency": "normal",
                "title": "Restart mypai-console.service",
                "summary": "Apply updated CSS bundle after build verification.",
                "source": "dagu:board-ship",
                "status": "pending",
                "risk": "normal",
                "created_at": "2027-01-02T13:50:00Z",
                "expires_at": None,
                "tool_call_id": None,
                "parent_tool_call_id": None,
                "plan_file_path": None,
                "options": [],
                "allow_multiple": False,
                "free_text": False,
                "metadata": {},
            },
            {
                "id": "AK-0001",
                "short_id": "AK-0001",
                "kind": "ask",
                "urgency": "normal",
                "title": "Schedule weekly review?",
                "summary": "Pick a preferred slot for Sunday review.",
                "source": "session:lifeos-ops",
                "status": "pending",
                "risk": None,
                "created_at": "2027-01-02T13:45:00Z",
                "expires_at": None,
                "tool_call_id": None,
                "parent_tool_call_id": None,
                "plan_file_path": None,
                "options": ["17:00", "19:00", "Skip"],
                "allow_multiple": False,
                "free_text": True,
                "metadata": {},
            },
        ]
        if include_informs:
            items.append(
                {
                    "id": "IN-0001",
                    "short_id": "IN-0001",
                    "kind": "inform",
                    "urgency": "low",
                    "title": "Nightly backup completed",
                    "summary": "ZFS snapshot completed cleanly in 14s.",
                    "source": "dagu",
                    "status": "unread",
                    "risk": None,
                    "created_at": "2027-01-02T13:30:00Z",
                    "expires_at": None,
                    "tool_call_id": None,
                    "parent_tool_call_id": None,
                    "plan_file_path": None,
                    "options": [],
                    "allow_multiple": False,
                    "free_text": False,
                    "metadata": {},
                }
            )
        return {
            "count": len(items),
            "urgent_count": 0,
            "normal_count": 2,
            "low_count": 1 if include_informs else 0,
            "items": items,
        }


def _resolve_asset(dist_dir: Path, rel_path: str) -> Path | None:
    cleaned = rel_path.strip().lstrip("/")
    if not cleaned or "\\" in cleaned or "\x00" in cleaned or ".." in Path(cleaned).parts:
        return None
    assets_root = (dist_dir / "assets").resolve()
    try:
        candidate = (assets_root / cleaned).resolve()
    except OSError:
        return None
    if not candidate.is_relative_to(assets_root) or not candidate.is_file():
        return None
    if candidate.suffix.lower() not in _ASSET_CONTENT_TYPES:
        return None
    return candidate


def create_mock_gateway_app(state: MockGatewayState) -> Starlette:
    """Construct the Starlette ASGI app backed by *state*."""

    spa_headers = {**UI_SECURITY_HEADERS, "Content-Security-Policy": UI_SPA_CSP}
    login_headers = {
        **UI_SECURITY_HEADERS,
        "Content-Security-Policy": UI_LOGIN_CSP,
        "Referrer-Policy": "same-origin",
    }

    def _get_session(request: Request) -> MockSession | None:
        raw = request.cookies.get(MOCK_COOKIE_NAME, "")
        if not raw:
            return None
        return state.sessions.get(raw)

    def _require_session(
        request: Request, *, allow_html_redirect: bool = False
    ) -> tuple[MockSession | None, Response | None]:
        sess = _get_session(request)
        if sess is not None:
            return sess, None
        if allow_html_redirect:
            qs = urlencode({"next": sanitize_next_path(request.url.path)})
            return None, RedirectResponse(
                url=f"/ui/login?{qs}",
                status_code=303,
                headers=UI_SECURITY_HEADERS,
            )
        return None, JSONResponse(
            {"error": "UI authentication required"},
            status_code=401,
            headers=UI_SECURITY_HEADERS,
        )

    def _require_mutation(request: Request) -> tuple[MockSession | None, Response | None]:
        sess, err = _require_session(request, allow_html_redirect=False)
        if err is not None or sess is None:
            return None, err
        csrf = request.headers.get("x-csrf-token", "").strip()
        if not csrf or csrf != sess.csrf_token:
            return None, JSONResponse(
                {"error": "Invalid or missing CSRF token"},
                status_code=403,
                headers=UI_SECURITY_HEADERS,
            )
        return sess, None

    def _find_card(card_id: str) -> dict[str, Any] | None:
        for card in state.cards:
            if card["id"] == card_id or card["short_id"] == card_id:
                return card
        return None

    async def health(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "service": "mypai-mock-gateway"})

    async def ui_login_get(request: Request) -> Response:
        next_path = sanitize_next_path(request.query_params.get("next"))
        err_code = request.query_params.get("error", "").strip()
        err_msg = (
            "Your launch ticket expired or was already used — please sign in."
            if err_code == "ticket_expired"
            else None
        )
        return HTMLResponse(
            render_login_page(
                error=err_msg,
                next_path=next_path,
                default_username=state.username,
            ),
            headers=login_headers,
        )

    async def ui_login_post(request: Request) -> Response:
        ct = request.headers.get("content-type", "").lower()
        username = ""
        password = ""
        next_path = "/ui"
        if "application/json" in ct:
            body = await request.json()
            username = str(body.get("username") or "")
            password = str(body.get("password") or "")
            next_path = sanitize_next_path(str(body.get("next") or "/ui"))
        else:
            form = await request.form()
            username = str(form.get("username") or "")
            password = str(form.get("password") or "")
            next_path = sanitize_next_path(str(form.get("next") or "/ui"))

        if username != state.username or password != state.password:
            if "application/json" in ct:
                return JSONResponse({"error": "Invalid credentials"}, status_code=401)
            return HTMLResponse(
                render_login_page(
                    error="Invalid username or password.",
                    next_path=next_path,
                    default_username=state.username,
                ),
                status_code=401,
                headers=login_headers,
            )

        sess = state.create_session(auth_method="password")
        resp: Response
        if "application/json" in ct:
            resp = JSONResponse(
                {"ok": True, "csrf_token": sess.csrf_token, "next": next_path},
                headers=UI_SECURITY_HEADERS,
            )
        else:
            resp = RedirectResponse(url=next_path, status_code=303, headers=UI_SECURITY_HEADERS)
        resp.set_cookie(
            MOCK_COOKIE_NAME,
            sess.token,
            httponly=True,
            samesite="lax",
            path="/",
        )
        return resp

    async def create_ui_ticket(request: Request) -> JSONResponse:
        auth = request.headers.get("authorization", "").strip()
        if auth != f"Bearer {state.bridge_token}":
            return JSONResponse(
                {"error": "Ticket minting requires verified token:desktop-bridge"},
                status_code=403,
                headers={"Cache-Control": "no-store"},
            )
        next_path = "/ui"
        raw_body = await request.body()
        if raw_body.strip():
            parsed = json.loads(raw_body)
            if isinstance(parsed, dict) and isinstance(parsed.get("next"), str):
                next_path = parsed["next"]
        ticket, safe_next = state.mint_ticket(next_path)
        launch_url = f"{state.base_url.rstrip('/')}/ui/auth?{urlencode({'ticket': ticket})}"
        return JSONResponse(
            {
                "ok": True,
                "ticket": ticket,
                "url": launch_url,
                "next": safe_next,
                "expires_in": 60,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def ui_auth_ticket(request: Request) -> Response:
        ticket = request.query_params.get("ticket", "").strip()
        next_path = state.tickets.pop(ticket, None)
        if next_path is None:
            accept = request.headers.get("accept", "")
            if "text/html" in accept:
                return RedirectResponse(
                    url="/ui/login?error=ticket_expired",
                    status_code=303,
                    headers=UI_SECURITY_HEADERS,
                )
            return JSONResponse(
                {"error": "Invalid or expired launch ticket"},
                status_code=401,
                headers=UI_SECURITY_HEADERS,
            )
        sess = state.create_session(auth_method="ticket")
        resp = RedirectResponse(url=next_path, status_code=303, headers=UI_SECURITY_HEADERS)
        resp.set_cookie(
            MOCK_COOKIE_NAME,
            sess.token,
            httponly=True,
            samesite="lax",
            path="/",
        )
        return resp

    async def ui_session(request: Request) -> Response:
        if state.force_next_session_401 > 0:
            state.force_next_session_401 -= 1
            return JSONResponse(
                {"error": "Forced session expiry"},
                status_code=401,
                headers=UI_SECURITY_HEADERS,
            )
        sess, err = _require_session(request, allow_html_redirect=False)
        if err is not None or sess is None:
            return err or JSONResponse({"error": "Unauthorized"}, status_code=401)
        return JSONResponse(
            {
                "ok": True,
                "username": state.username,
                "csrf_token": sess.csrf_token,
                "auth_method": sess.auth_method,
                "expires_at": sess.expires_at,
            },
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_logout(request: Request) -> Response:
        sess, err = _require_mutation(request)
        if err is not None or sess is None:
            return err or JSONResponse({"error": "Unauthorized"}, status_code=401)
        state.sessions.pop(sess.token, None)
        resp = JSONResponse({"ok": True}, headers=UI_SECURITY_HEADERS)
        resp.delete_cookie(MOCK_COOKIE_NAME, path="/")
        return resp

    async def ui_page(request: Request) -> Response:
        if state.force_next_ui_401 > 0:
            state.force_next_ui_401 -= 1
            return JSONResponse(
                {"error": "Forced UI 401"},
                status_code=401,
                headers=UI_SECURITY_HEADERS,
            )
        sess, err = _require_session(request, allow_html_redirect=True)
        if err is not None or sess is None:
            return err or JSONResponse({"error": "Unauthorized"}, status_code=401)
        index_path = state.dist_dir / "index.html"
        if not index_path.is_file():
            return JSONResponse(
                {"ok": False, "error": "Control-plane UI bundle not built — run `make web-build`"},
                status_code=503,
            )
        return HTMLResponse(index_path.read_text(encoding="utf-8"), headers=spa_headers)

    async def ui_asset(request: Request) -> Response:
        _sess, err = _require_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        target = _resolve_asset(state.dist_dir, str(request.path_params.get("path") or ""))
        if target is None:
            return JSONResponse({"error": "Asset not found"}, status_code=404)
        media_type = _ASSET_CONTENT_TYPES.get(target.suffix.lower(), "application/octet-stream")
        return Response(
            content=target.read_bytes(),
            media_type=media_type,
            headers={
                "Cache-Control": "public, max-age=31536000, immutable",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def ui_overview(request: Request) -> Response:
        _sess, err = _require_session(request)
        if err is not None:
            return err
        include_host = request.query_params.get("include_host", "1").lower() not in (
            "0",
            "false",
            "no",
        )
        return JSONResponse(
            state.build_overview(include_host=include_host), headers=UI_SECURITY_HEADERS
        )

    async def ui_attention(request: Request) -> Response:
        _sess, err = _require_session(request)
        if err is not None:
            return err
        inc = request.query_params.get("include_informs", "").lower() in ("1", "true", "yes")
        return JSONResponse(state.build_attention(include_informs=inc), headers=UI_SECURITY_HEADERS)

    async def ui_events(request: Request) -> Response:
        _sess, err = _require_session(request)
        if err is not None:
            return err
        state._loop = asyncio.get_running_loop()

        async def _stream() -> AsyncIterator[str]:
            queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()
            state.sse_subscribers.append(queue)
            try:
                init = json.dumps({"seq": state.sse_seq, "ts": _iso_now()}, separators=(",", ":"))
                yield f"event: connected\ndata: {init}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        event_name, payload = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield f"event: {event_name}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                if queue in state.sse_subscribers:
                    state.sse_subscribers.remove(queue)

        return StreamingResponse(
            _stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    async def ui_actions(request: Request) -> Response:
        _sess, err = _require_mutation(request)
        if err is not None:
            return err
        body = await request.json()
        state.action_log.append(body)
        return JSONResponse({"ok": True, "action": body.get("action")}, headers=UI_SECURITY_HEADERS)

    async def ui_preferences_get(request: Request) -> Response:
        _sess, err = _require_session(request)
        if err is not None:
            return err
        return JSONResponse(
            {
                "ok": True,
                "partial": False,
                "host_bridge_online": True,
                "preferences": copy.deepcopy(state.preferences),
            },
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_preferences_patch(request: Request) -> Response:
        _sess, err = _require_mutation(request)
        if err is not None:
            return err
        body = await request.json()
        if isinstance(body, dict):
            if "color_scheme" in body and "theme" not in body:
                body["theme"] = body["color_scheme"]
            if "theme" in body and "color_scheme" not in body:
                body["color_scheme"] = body["theme"]
            for k, v in body.items():
                if k in state.preferences:
                    state.preferences[k] = v
            if "friction_capture_enabled" in body:
                state.friction_capture_enabled = bool(body["friction_capture_enabled"])
        state.action_log.append({"endpoint": "/ui/preferences", "patch": body})
        state.publish_sse("preferences", copy.deepcopy(state.preferences))
        return JSONResponse(
            {
                "ok": True,
                "partial": False,
                "host_bridge_online": True,
                "host_synced": True,
                "preferences": copy.deepcopy(state.preferences),
            },
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_chat_turns_get(request: Request) -> Response:
        _sess, err = _require_session(request)
        if err is not None:
            return err
        return JSONResponse(
            {"turns": copy.deepcopy(state.chat_turns), "has_more": False, "next_before_id": None},
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_chat_turns_post(request: Request) -> Response:
        _sess, err = _require_mutation(request)
        if err is not None:
            return err
        body = await request.json()
        text = str(body.get("text") or "").strip()
        channel = str(body.get("source_channel") or "webui")
        user_id = state.next_turn_id
        state.next_turn_id += 1
        assistant_id = state.next_turn_id
        state.next_turn_id += 1
        reply_text = f"Mock reply received: {text}"
        state.chat_turns.append(
            {
                "id": user_id,
                "role": "principal",
                "source_channel": channel,
                "content": text,
                "created_at": _iso_now(),
                "attachments": [],
                "kind": "slash_command" if text.startswith("/") else "chat",
                "ref_entity_id": None,
                "slash_command": text.split()[0] if text.startswith("/") else None,
                "metadata": {},
            }
        )
        state.chat_turns.append(
            {
                "id": assistant_id,
                "role": "assistant",
                "source_channel": channel,
                "content": reply_text,
                "created_at": _iso_now(),
                "attachments": [],
                "kind": "chat",
                "ref_entity_id": None,
                "slash_command": None,
                "metadata": {"model": "strata:chat"},
            }
        )
        state.action_log.append({"endpoint": "/ui/chat/turns", "text": text})
        state.publish_sse(
            "chat",
            {
                "type": "assistant_reply",
                "turn_id": assistant_id,
                "role": "assistant",
                "reply": reply_text,
                "source_channel": channel,
            },
        )
        return JSONResponse(
            {
                "ok": True,
                "dispatched": "principal-chat",
                "turn_id": user_id,
                "assistant_turn_id": assistant_id,
                "reply": reply_text,
                "session_id": "principal-chat-e2e",
                "source_channel": channel,
            },
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_chat_commands(request: Request) -> Response:
        _sess, err = _require_session(request)
        if err is not None:
            return err
        return JSONResponse(
            {
                "commands": [
                    {
                        "name": "status",
                        "aliases": ["st"],
                        "usage": "/status",
                        "summary": "Show live MyPAI daemon and session status",
                        "category": "ops",
                        "surfaces": ["webui", "console", "signal"],
                    },
                    {
                        "name": "hotkeys",
                        "aliases": ["keys"],
                        "usage": "/hotkeys",
                        "summary": "Open searchable keyboard shortcut reference",
                        "category": "ui",
                        "surfaces": ["webui", "console"],
                    },
                    {
                        "name": "board",
                        "aliases": ["wk"],
                        "usage": "/board [query]",
                        "summary": "Summarize or filter Work Board cards",
                        "category": "board",
                        "surfaces": ["webui", "console", "signal"],
                    },
                ]
            },
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_chat_settings(request: Request) -> Response:
        if request.method == "GET":
            _sess, err = _require_session(request)
            if err is not None:
                return err
            return JSONResponse(
                {"ok": True, "friction_capture_enabled": state.friction_capture_enabled},
                headers=UI_SECURITY_HEADERS,
            )
        _sess, err = _require_mutation(request)
        if err is not None:
            return err
        body = await request.json()
        state.friction_capture_enabled = bool(body.get("friction_capture_enabled"))
        state.preferences["friction_capture_enabled"] = state.friction_capture_enabled
        return JSONResponse(
            {"ok": True, "friction_capture_enabled": state.friction_capture_enabled},
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_board_cards(request: Request) -> Response:
        if request.method == "GET":
            _sess, err = _require_session(request)
            if err is not None:
                return err
            return JSONResponse({"cards": copy.deepcopy(state.cards)}, headers=UI_SECURITY_HEADERS)
        _sess, err = _require_mutation(request)
        if err is not None:
            return err
        body = await request.json()
        idx = len(state.cards) + 200
        scope = str(body.get("privacy_scope") or "non_private")
        card = {
            "id": f"WK-00000000-0000-7000-8000-000000000{idx}",
            "short_id": f"WK-{idx}",
            "idempotency_key": None,
            "title": str(body.get("title") or "Untitled card"),
            "description": str(body.get("description") or ""),
            "source": "principal",
            "privacy_scope": scope,
            "stage_routes": body.get("stage_routes") or _default_stage_routes(scope),
            "status": str(body.get("status") or "ideas"),
            "park_reason": None,
            "resume_status": None,
            "priority": int(body.get("priority") or 100),
            "risk_level": str(body.get("risk_level") or "low"),
            "repo_path": body.get("repo_path"),
            "plan_id": None,
            "plan_short_id": None,
            "plan_approved": False,
            "needs_plan_approval": False,
            "worktree_path": None,
            "branch_name": None,
            "base_commit_sha": None,
            "build_commit_sha": None,
            "latest_evidence_id": None,
            "latest_evidence_short_id": None,
            "approval_id": None,
            "approval_short_id": None,
            "active_dagu_run_id": None,
            "active_dagu_dag": None,
            "attempt_count": 0,
            "revision_count": 0,
            "revisions_json": [],
            "last_error": None,
            "metadata": {},
            "created_at": _iso_now(),
            "updated_at": _iso_now(),
        }
        state.cards.insert(0, card)
        return JSONResponse({"ok": True, "card": copy.deepcopy(card)}, headers=UI_SECURITY_HEADERS)

    async def ui_board_card_detail(request: Request) -> Response:
        card_id = str(request.path_params["card_id"])
        if request.method == "GET":
            _sess, err = _require_session(request)
            if err is not None:
                return err
            card = _find_card(card_id)
            if card is None:
                return JSONResponse({"error": "Work Board card not found"}, status_code=404)
            evidence_packs = []
            if card.get("latest_evidence_id"):
                evidence_packs.append(
                    {
                        "id": card["latest_evidence_id"],
                        "short_id": card["latest_evidence_short_id"],
                        "card_id": card["id"],
                        "card_short_id": card["short_id"],
                        "attempt_no": 1,
                        "dagu_run_id": "run-e2e-42",
                        "plan_id": card.get("plan_id") or "PL-0101",
                        "plan_short_id": card.get("plan_short_id") or "PL-0101",
                        "build_commit_sha": card.get("build_commit_sha"),
                        "goal_status": "pass",
                        "test_status": "pass",
                        "artifact_dir": "/tmp/mock-artifacts",
                        "summary_json": {"tests": "42 passed", "files_changed": 3},
                        "ui_surface": None,
                        "validity_json": {
                            "verdict": "approve",
                            "confidence": "high",
                            "reasoning": "All unit and accessibility checks passed.",
                            "checks": ["pytest", "axe-core"],
                            "model": "strata-chat",
                            "duration_ms": 840,
                            "shadow_mode": False,
                            "auto_approved": False,
                        },
                        "principal_outcome": None,
                        "principal_decided_at": None,
                        "created_at": "2027-01-02T13:50:00Z",
                    }
                )
            return JSONResponse(
                {
                    "card": copy.deepcopy(card),
                    "evidence_packs": evidence_packs,
                    "events": [
                        {
                            "id": 1,
                            "card_id": card["id"],
                            "actor": "principal",
                            "event_type": "created",
                            "stage": "intake",
                            "payload": {},
                            "created_at": card.get("created_at"),
                        }
                    ],
                },
                headers=UI_SECURITY_HEADERS,
            )

        _sess, err = _require_mutation(request)
        if err is not None:
            return err
        card = _find_card(card_id)
        if card is None:
            return JSONResponse({"error": "Work Board card not found"}, status_code=404)
        if request.method == "DELETE":
            state.cards = [c for c in state.cards if c["id"] != card["id"]]
            state.action_log.append({"action": "delete_card", "card_id": card["id"]})
            return JSONResponse({"ok": True, "deleted": True}, headers=UI_SECURITY_HEADERS)
        body = await request.json()
        for field_name in ("title", "description", "priority", "risk_level", "repo_path"):
            if field_name in body:
                card[field_name] = body[field_name]
        card["updated_at"] = _iso_now()
        return JSONResponse({"ok": True, "card": copy.deepcopy(card)}, headers=UI_SECURITY_HEADERS)

    async def ui_board_card_subresource(request: Request) -> Response:
        _sess, err = _require_session(request)
        if err is not None:
            return err
        card_id = str(request.path_params["card_id"])
        sub = str(request.path_params["sub"])
        card = _find_card(card_id)
        if card is None:
            return JSONResponse({"error": "Work Board card not found"}, status_code=404)
        if sub == "plan":
            return JSONResponse(
                {
                    "card_id": card["id"],
                    "short_id": card["short_id"],
                    "plan_id": card.get("plan_id"),
                    "plan_short_id": card.get("plan_short_id"),
                    "plan_path": "plans/mock-plan.md" if card.get("plan_id") else None,
                    "plan_summary": "1. Calibrate OKLCH tokens\n2. Verify Half/Full contrast",
                    "plan": (
                        {
                            "summary": "Calibrate OKLCH tokens and run axe-core checks.",
                            "steps": ["Update CSS tokens", "Run Playwright WebKit E2E"],
                        }
                        if card.get("plan_id")
                        else None
                    ),
                    "truncated": False,
                },
                headers=UI_SECURITY_HEADERS,
            )
        if sub == "artifacts":
            return JSONResponse(
                {
                    "artifacts": [
                        {
                            "name": "verify-summary.md",
                            "kind": "report",
                            "size_bytes": 512,
                            "content_type": "text/markdown",
                            "modified_at": "2027-01-02T13:50:00Z",
                        }
                    ],
                    "count": 1,
                },
                headers=UI_SECURITY_HEADERS,
            )
        if sub == "run":
            return JSONResponse(
                {
                    "card_id": card["id"],
                    "dag_name": "board-verify-cloud",
                    "run_id": "run-e2e-42",
                    "status": "succeeded",
                    "started_at": "2027-01-02T13:35:00Z",
                    "finished_at": "2027-01-02T13:40:00Z",
                    "steps": [
                        {
                            "name": "verify",
                            "status": "succeeded",
                            "stdout_tail": "All 42 checks passed.",
                            "exit_code": 0,
                        }
                    ],
                },
                headers=UI_SECURITY_HEADERS,
            )
        return JSONResponse({"error": "Unknown subresource"}, status_code=404)

    async def ui_board_card_evidence_diff(request: Request) -> Response:
        _sess, err = _require_session(request)
        if err is not None:
            return err
        pack_id = str(request.path_params["pack_id"])
        html = (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<style>body{margin:0;padding:12px;font-family:ui-monospace,monospace;font-size:12px;"
            "background:#0f172a;color:#e2e8f0;line-height:1.6} .add{color:#34d399} .del{color:#fb7185}"
            ".hdr{color:#7dd3fc;margin-bottom:8px}</style></head><body>"
            f"<div class='hdr'>diff --git a/src/webui/src/app.css b/src/webui/src/app.css ({pack_id})</div>"
            "<div class='del'>- --surface-page: light-dark(#f8fafc, #020617);</div>"
            "<div class='add'>+ --surface-canvas: light-dark(oklch(0.965 0.004 250), oklch(0.145 0.008 255));</div>"
            "<div class='add'>+ --border-hairline: color-mix(in oklab, var(--text-primary) 9%, transparent);</div>"
            "</body></html>"
        )
        return HTMLResponse(html, headers=UI_SECURITY_HEADERS)

    async def ui_board_card_action(request: Request) -> Response:
        _sess, err = _require_mutation(request)
        if err is not None:
            return err
        card_id = str(request.path_params["card_id"])
        action = str(request.path_params["action"])
        card = _find_card(card_id)
        if card is None:
            return JSONResponse({"error": "Work Board card not found"}, status_code=404)
        body = await request.json() if (await request.body()).strip() else {}
        state.action_log.append({"action": f"board:{action}", "card_id": card["id"], "body": body})
        if action == "approve-plan":
            card["plan_approved"] = True
            card["needs_plan_approval"] = False
            card["status"] = "building"
        elif action == "ship":
            card["status"] = "shipped"
        elif action == "promote":
            card["status"] = "backlog"
        elif action == "park":
            card["resume_status"] = card["status"]
            card["status"] = "parked"
            card["park_reason"] = str(body.get("reason") or "someday")
        elif action == "resume":
            card["status"] = card.get("resume_status") or "backlog"
            card["park_reason"] = None
        elif action == "verify-applicable":
            verdict = {
                "status": "valid",
                "confidence": "high",
                "still_valid_summary": "Still applicable against HEAD e720214.",
                "reasoning": "Target files exist and issue remains open.",
                "checked_at": _iso_now(),
                "head_commit_sha": "e720214",
                "outcome": "kept",
            }
            card["applicability_json"] = verdict
            card["applicability_checked_at"] = _iso_now()
            return JSONResponse(
                {"ok": True, "card": copy.deepcopy(card), "verdict": verdict, "outcome": "kept"},
                headers=UI_SECURITY_HEADERS,
            )
        card["updated_at"] = _iso_now()
        return JSONResponse({"ok": True, "card": copy.deepcopy(card)}, headers=UI_SECURITY_HEADERS)

    async def ui_board_verify_all(request: Request) -> Response:
        _sess, err = _require_mutation(request)
        if err is not None:
            return err
        return JSONResponse(
            {"ok": True, "checked": 1, "results": [], "summary": {"kept": 1}},
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_board_validity_calibration(request: Request) -> Response:
        _sess, err = _require_session(request)
        if err is not None:
            return err
        return JSONResponse(
            {
                "auto_approve_low_risk": False,
                "totals": {"evaluated": 5, "decided": 5, "undecided": 0, "auto_approved": 0},
                "matrix": {"approve": {"shipped": 5}},
                "low_risk_approve": {"total": 5, "shipped": 5, "overridden": 0, "precision": 1.0},
                "recent": [],
            },
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_pim(request: Request) -> Response:
        _sess, err = _require_session(request)
        if err is not None:
            return err
        return JSONResponse(
            {
                "configured": True,
                "stale": False,
                "degraded": False,
                "generated_at": "2027-01-02T13:50:00Z",
                "in_meeting": False,
                "active_event": None,
                "next_event": {
                    "title": "Architecture Sync",
                    "start": "2027-01-02T15:00:00Z",
                    "end": "2027-01-02T15:30:00Z",
                    "calendar": "Work",
                },
                "next_event_in_minutes": 45,
                "calendar": {
                    "configured": True,
                    "today": [
                        {
                            "title": "Architecture Sync",
                            "start": "2027-01-02T15:00:00Z",
                            "end": "2027-01-02T15:30:00Z",
                            "calendar": "Work",
                        }
                    ],
                    "upcoming": [
                        {
                            "title": "Weekly Review",
                            "start": "2027-01-03T17:00:00Z",
                            "end": "2027-01-03T17:45:00Z",
                            "calendar": "Personal",
                        }
                    ],
                },
                "mail": {
                    "configured": True,
                    "unread_count": 2,
                    "envelopes": [
                        {
                            "id": "m-1",
                            "subject": "Milestone 23 Review Notes",
                            "from": "team@example.org",
                            "date": "2027-01-02T12:15:00Z",
                            "unread": True,
                            "folder": "INBOX",
                        },
                        {
                            "id": "m-2",
                            "subject": "Build Report Green",
                            "from": "ci@example.org",
                            "date": "2027-01-02T11:00:00Z",
                            "unread": True,
                            "folder": "INBOX",
                        },
                    ],
                },
                "contacts": {"configured": True, "count": 48},
                "errors": {},
            },
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_biofeedback(request: Request) -> Response:
        _sess, err = _require_session(request)
        if err is not None:
            return err
        return JSONResponse(
            {
                "configured": True,
                "available": True,
                "day_start": "05:00",
                "current_day": "2027-01-02",
                "generated_at": "2027-01-02T13:50:00Z",
                "last_mind_at": "2027-01-02T09:00:00Z",
                "last_body_at": "2027-01-02T09:00:00Z",
                "stale_dimensions_count": 0,
                "mind_dimensions": [
                    {
                        "key": "mood",
                        "label": "Mood",
                        "code": "M",
                        "value": 2,
                        "updated_at": "2027-01-02T09:00:00Z",
                        "stale": False,
                    }
                ],
                "latest_mind_note": "Focused morning session.",
                "body_active_regions": [],
                "body_pain_free_today": True,
                "body_pain_free_days_14d": 12,
                "body_logged_days_14d": 14,
                "history_14d": [],
                "trend_14d": [
                    {"day": "2027-01-01", "mind_avg": 1.5, "body_max": 0, "pain_free": True},
                    {"day": "2027-01-02", "mind_avg": 2.0, "body_max": 0, "pain_free": True},
                ],
                "errors": {},
            },
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_biofeedback_post(request: Request) -> Response:
        _sess, err = _require_mutation(request)
        if err is not None:
            return err
        body = await request.json()
        state.action_log.append({"endpoint": str(request.url.path), "body": body})
        return JSONResponse({"ok": True, "detail": "Logged"}, headers=UI_SECURITY_HEADERS)

    async def ui_sessions_live_rpc(request: Request) -> Response:
        _sess, err = _require_session(request)
        if err is not None:
            return err
        name = str(request.path_params["session_name"])
        return JSONResponse(
            {
                "session_name": name,
                "status": "running" if name == "lifeos-ops" else "idle",
                "active_turn_id": "turn-live-1",
                "started_at": "2027-01-02T13:58:00Z",
                "thinking_preview": "Checking local worktree status and telemetry counters.",
                "tools": [
                    {
                        "id": "tool-1",
                        "name": "board_list",
                        "status": "done",
                        "duration_ms": 120,
                        "preview": "5 cards loaded",
                    }
                ],
                "events": [
                    {
                        "ts": "2027-01-02T13:58:01Z",
                        "kind": "tool_end",
                        "tool_id": "tool-1",
                        "tool_name": "board_list",
                        "status": "done",
                        "duration_ms": 120,
                    }
                ],
                "read_only": False,
                "steerable": True,
                "steer_target": f"session:{name}",
                "lifecycle_state": "running" if name == "lifeos-ops" else "idle",
                "stall_reason": None,
                "context_tokens": 24100,
                "max_context_tokens": 131072,
            },
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_sessions_live_dagu(request: Request) -> Response:
        _sess, err = _require_session(request)
        if err is not None:
            return err
        dag_name = str(request.path_params["dag_name"])
        run_id = str(request.path_params["run_id"])
        return JSONResponse(
            {
                "dag_name": dag_name,
                "run_id": run_id,
                "status": "succeeded",
                "started_at": "2027-01-02T13:35:00Z",
                "finished_at": "2027-01-02T13:40:00Z",
                "steps": [
                    {
                        "name": "run-tests",
                        "status": "succeeded",
                        "log_tail": "42 passed in 2.1s",
                    }
                ],
                "active_calls": [
                    {
                        "call_id": "CL-dagu-e2e-1",
                        "actor": "omp-call",
                        "model": "strata:chat",
                        "status": "running",
                        "tools": [{"id": "dt-1", "name": "edit_file", "status": "running"}],
                        "thinking": "Verifying E2E step parity.",
                        "text_preview": "Running pytest assertions",
                        "tokens": {"input": 320, "cached_input": 100, "output": 80, "total": 400},
                    }
                ],
                "call_trees": [
                    {
                        "root_call_id": "CL-dagu-e2e-1",
                        "node_count": 2,
                        "max_depth": 1,
                        "totals": {"total_tokens": 400},
                        "router": {"available": True, "requests_total": 1, "error": None},
                        "root": {
                            "call_id": "CL-dagu-e2e-1",
                            "status": "running",
                            "depth": 0,
                            "children": [],
                        },
                        "nodes": [],
                    }
                ],
                "router_requests": [
                    {
                        "id": 7,
                        "model": "strata:chat",
                        "status_code": 200,
                        "tok_per_sec": 88.5,
                        "duration_ms": 640,
                    }
                ],
                "router_available": True,
                "read_only": True,
                "steerable": False,
                "lifecycle_state": "finished",
            },
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_sessions_live_gateway(request: Request) -> Response:
        _sess, err = _require_session(request)
        if err is not None:
            return err
        active = [c for c in state.gateway_active_calls if c.get("status") == "running"]
        recent = [c for c in state.gateway_active_calls if c.get("status") != "running"]
        return JSONResponse(
            {
                "id": "mypai-gateway",
                "entity": "mypai-gateway",
                "name": "mypai-gateway",
                "kind": "gateway",
                "root_session_class": "gateway",
                "state": "running" if active else "idle",
                "status": "running" if active else "idle",
                "busy": bool(active),
                "in_flight_count": len(active),
                "active_model": active[0]["model"] if active else None,
                "active_models": [active[0]["model"]] if active else [],
                "active_tokens": active[0]["tokens"]
                if active
                else {"input": 0, "cached_input": 0, "output": 0, "total": 0},
                "active_calls": copy.deepcopy(active),
                "recent_calls": copy.deepcopy(recent),
                "read_only": True,
            },
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_sessions_gateway_abort(request: Request) -> Response:
        _sess, err = _require_mutation(request)
        if err is not None:
            return err
        call_id = str(request.path_params["call_id"])
        for c in state.gateway_active_calls:
            if c.get("call_id") == call_id:
                c["status"] = "cancelled"
                c["abortable"] = False
                state.action_log.append({"action": "gateway_call_abort", "call_id": call_id})
                return JSONResponse(
                    {"ok": True, "call_id": call_id, "aborted": True, "status": "cancelled"},
                    headers=UI_SECURITY_HEADERS,
                )
        return JSONResponse(
            {"ok": False, "call_id": call_id, "error": "Unknown call"},
            status_code=404,
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_sessions_steer(request: Request) -> Response:
        _sess, err = _require_mutation(request)
        if err is not None:
            return err
        body = await request.json()
        state.steer_log.append(body)
        return JSONResponse(
            {
                "ok": True,
                "target": str(body.get("target") or ""),
                "mode": str(body.get("mode") or "steer"),
                "detail": "Delivered steer message",
            },
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_sessions_abort(request: Request) -> Response:
        _sess, err = _require_mutation(request)
        if err is not None:
            return err
        body = await request.json()
        target = str(body.get("target") or "")
        state.action_log.append({"action": "abort_session", "target": target})
        return JSONResponse(
            {"ok": True, "target": target, "aborted": True, "lifecycle_state": "aborted"},
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_telemetry_summary(request: Request) -> Response:
        _sess, err = _require_session(request)
        if err is not None:
            return err
        rng = request.query_params.get("range", "7d")
        return JSONResponse(
            {
                "range": rng,
                "retention_days": 30,
                "since": "2026-12-26T00:00:00Z",
                "turns": 18,
                "success_turns": 18,
                "input_tokens": 92000,
                "cached_input_tokens": 58000,
                "output_tokens": 14200,
                "total_tokens": 106200,
                "cost_usd": 0.0,
                "api_equiv_usd": 0.34,
                "avg_duration_ms": 1840,
                "local_turn_ratio": 1.0,
                "buckets": [],
                "pricing_meta": {
                    "updated_at": "2027-01-01",
                    "stale": False,
                    "stale_after_days": 30,
                    "unmapped_models": [],
                },
            },
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_telemetry_roi(request: Request) -> Response:
        _sess, err = _require_session(request)
        if err is not None:
            return err
        rng = request.query_params.get("range", "7d")
        return JSONResponse(
            {
                "range": rng,
                "retention_days": 30,
                "since": "2026-12-26T00:00:00Z",
                "total_turns": 18,
                "hook_turns": 4,
                "subcall_turns": 2,
                "total_catches": 1,
                "total_duration_ms": 33120,
                "hook_duration_ms": 1240,
                "subcall_duration_ms": 2100,
                "hook_overhead_pct": 3.7,
                "total_tokens": 106200,
                "hook_tokens": 4200,
                "subcall_tokens": 5600,
                "hook_token_share_pct": 4.0,
                "total_api_equiv_usd": 0.34,
                "hook_api_equiv_usd": 0.01,
                "hooks": [],
                "context_breakdown": {
                    "samples": 5,
                    "avg_context_window": 131072,
                    "avg_used_tokens": 21200,
                    "avg_free_tokens": 109872,
                    "avg_occupancy_pct": 16.2,
                    "categories": [],
                },
            },
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_telemetry_weekly(request: Request) -> Response:
        _sess, err = _require_session(request)
        if err is not None:
            return err
        return JSONResponse(
            {
                "weeks_requested": 12,
                "retention_weeks": 104,
                "timezone": "Europe/Vienna",
                "gateway": [
                    {
                        "iso_week": "2026-W53",
                        "turns": 18,
                        "total_tokens": 106200,
                        "api_equiv_usd": 0.34,
                        "error_rate_pct": 0.0,
                    }
                ],
                "router": {"available": True, "weeks": []},
                "anomalies": [],
            },
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_telemetry_tree(request: Request) -> Response:
        _sess, err = _require_session(request)
        if err is not None:
            return err
        call_id = str(request.path_params["call_id"])
        root = {
            "call_id": call_id,
            "short_id": call_id[:8],
            "root_session_class": "chat",
            "depth": 0,
            "total_tokens": 4510,
            "cost_usd": 0.0,
            "api_equiv_usd": 0.012,
            "children": [],
        }
        return JSONResponse(
            {
                "root_call_id": call_id,
                "root_session_class": "chat",
                "node_count": 1,
                "max_depth": 0,
                "totals": {"total_tokens": 4510},
                "router": {"available": True, "requests_total": 1},
                "root": root,
                "nodes": [root],
            },
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_telemetry_requests(request: Request) -> Response:
        _sess, err = _require_session(request)
        if err is not None:
            return err
        return JSONResponse(
            {"call_id": str(request.path_params["call_id"]), "requests": []},
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_presence_routing(request: Request) -> Response:
        _sess, err = _require_mutation(request)
        if err is not None:
            return err
        body = await request.json()
        mode = str(body.get("mode") or "auto").lower()
        if mode in ("auto", "desktop", "mobile", "dnd"):
            state.routing_mode = mode
            state.preferences["routing_mode"] = mode
        state.action_log.append({"endpoint": "/ui/presence/routing", "mode": state.routing_mode})
        return JSONResponse(
            {"ok": True, "routing_mode": state.routing_mode},
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_host_media(request: Request) -> Response:
        _sess, err = _require_mutation(request)
        if err is not None:
            return err
        body = await request.json()
        action = str(body.get("action") or "play_pause")
        return JSONResponse(
            {
                "ok": True,
                "action": action,
                "desktop_music": {
                    "status": "playing" if action == "play_pause" else "paused",
                    "player": "org.mpris.MediaPlayer2.strawberry",
                    "title": "Ambient Focus Loop",
                    "artist": "MyPAI Radio",
                },
            },
            headers=UI_SECURITY_HEADERS,
        )

    async def ui_device_action(request: Request) -> Response:
        _sess, err = _require_mutation(request)
        if err is not None:
            return err
        body = await request.json()
        return JSONResponse(
            {
                "ok": True,
                "device_id": str(request.path_params["device_id"]),
                "action": str(body.get("action") or "ping"),
                "detail": "OK",
            },
            headers=UI_SECURITY_HEADERS,
        )

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/ui/login", ui_login_get, methods=["GET"]),
        Route("/ui/login", ui_login_post, methods=["POST"]),
        Route("/ui/auth", ui_auth_ticket, methods=["GET"]),
        Route("/ui/session", ui_session, methods=["GET"]),
        Route("/ui/logout", ui_logout, methods=["POST"]),
        Route("/v1/ui/tickets", create_ui_ticket, methods=["POST"]),
        Route("/ui", ui_page, methods=["GET"]),
        Route("/ui/", ui_page, methods=["GET"]),
        Route("/ui/assets/{path:path}", ui_asset, methods=["GET"]),
        Route("/ui/overview", ui_overview, methods=["GET"]),
        Route("/ui/attention", ui_attention, methods=["GET"]),
        Route("/ui/events", ui_events, methods=["GET"]),
        Route("/ui/actions", ui_actions, methods=["POST"]),
        Route("/ui/preferences", ui_preferences_get, methods=["GET"]),
        Route("/ui/preferences", ui_preferences_patch, methods=["PATCH"]),
        Route("/ui/chat/turns", ui_chat_turns_get, methods=["GET"]),
        Route("/ui/chat/turns", ui_chat_turns_post, methods=["POST"]),
        Route("/ui/chat/commands", ui_chat_commands, methods=["GET"]),
        Route("/ui/chat/settings", ui_chat_settings, methods=["GET", "POST"]),
        Route("/ui/board/cards", ui_board_cards, methods=["GET", "POST"]),
        Route("/ui/board/verify-all", ui_board_verify_all, methods=["POST"]),
        Route("/ui/board/validity-calibration", ui_board_validity_calibration, methods=["GET"]),
        Route(
            "/ui/board/cards/{card_id}",
            ui_board_card_detail,
            methods=["GET", "PATCH", "DELETE"],
        ),
        Route(
            "/ui/board/cards/{card_id}/evidence/{pack_id}/diff.html",
            ui_board_card_evidence_diff,
            methods=["GET"],
        ),
        Route(
            "/ui/board/cards/{card_id}/{sub:str}",
            ui_board_card_subresource,
            methods=["GET"],
        ),
        Route("/ui/board/cards/{card_id}/{action}", ui_board_card_action, methods=["POST"]),
        Route("/ui/pim", ui_pim, methods=["GET"]),
        Route("/ui/biofeedback", ui_biofeedback, methods=["GET"]),
        Route("/ui/biofeedback/checkin", ui_biofeedback_post, methods=["POST"]),
        Route("/ui/biofeedback/log", ui_biofeedback_post, methods=["POST"]),
        Route("/ui/sessions/live/rpc/{session_name}", ui_sessions_live_rpc, methods=["GET"]),
        Route(
            "/ui/sessions/live/dagu/{dag_name}/{run_id}",
            ui_sessions_live_dagu,
            methods=["GET"],
        ),
        Route("/ui/sessions/live/gateway", ui_sessions_live_gateway, methods=["GET"]),
        Route(
            "/ui/sessions/gateway/abort/{call_id}",
            ui_sessions_gateway_abort,
            methods=["POST"],
        ),
        Route("/ui/sessions/steer", ui_sessions_steer, methods=["POST"]),
        Route("/ui/sessions/abort", ui_sessions_abort, methods=["POST"]),
        Route("/ui/telemetry/summary", ui_telemetry_summary, methods=["GET"]),
        Route("/ui/telemetry/roi", ui_telemetry_roi, methods=["GET"]),
        Route("/ui/telemetry/weekly", ui_telemetry_weekly, methods=["GET"]),
        Route("/ui/telemetry/tree/{call_id}", ui_telemetry_tree, methods=["GET"]),
        Route(
            "/ui/telemetry/turns/{call_id}/requests",
            ui_telemetry_requests,
            methods=["GET"],
        ),
        Route("/ui/presence/routing", ui_presence_routing, methods=["POST"]),
        Route("/ui/host/media", ui_host_media, methods=["POST"]),
        Route("/ui/devices/{device_id}/action", ui_device_action, methods=["POST"]),
    ]
    return Starlette(routes=routes)


def _find_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class MockGatewayServer:
    """In-process threaded Uvicorn server hosting the deterministic mock Principal Gateway."""

    def __init__(
        self,
        *,
        dist_dir: Path = DEFAULT_WEB_DIST_DIR,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        self.host = host
        self.port = port or _find_free_loopback_port()
        self.base_url = f"http://{self.host}:{self.port}"
        self.state = MockGatewayState(dist_dir=dist_dir, base_url=self.base_url)
        self._app = create_mock_gateway_app(self.state)
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    def start(self, timeout: float = 10.0) -> str:
        config = uvicorn.Config(
            self._app,
            host=self.host,
            port=self.port,
            log_level="error",
            access_log=False,
        )
        self._server = uvicorn.Server(config)
        setattr(self._server, "install_signal_handlers", lambda: None)
        self._thread = threading.Thread(
            target=self._server.run,
            name="mypai-mock-gateway",
            daemon=True,
        )
        self._thread.start()

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._server.started:
                return self.base_url
            if not self._thread.is_alive():
                raise RuntimeError("MockGatewayServer thread exited before starting")
            time.sleep(0.02)
        raise TimeoutError(f"MockGatewayServer failed to bind {self.base_url} within {timeout}s")

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
        self._server = None

    def __enter__(self) -> MockGatewayServer:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run standalone MyPAI mock Gateway for E2E.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=22095)
    parser.add_argument("--dist-dir", type=Path, default=DEFAULT_WEB_DIST_DIR)
    args = parser.parse_args(argv)
    state = MockGatewayState(dist_dir=args.dist_dir, base_url=f"http://{args.host}:{args.port}")
    uvicorn.run(create_mock_gateway_app(state), host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
