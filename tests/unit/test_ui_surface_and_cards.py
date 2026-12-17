"""Unit tests for Phase 8 M2: UiSurface schema, Pillow card renderer, form_bridge, UI actions, and StatusPad."""

from __future__ import annotations

import asyncio
import io
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from PIL import Image
from pydantic import ValidationError
from starlette.testclient import TestClient

from mypai.desktop.bridge import DesktopBridgeService
from mypai.desktop.dbus_backend import DesktopDbusBackend
from mypai.gateway.api import create_http_app
from mypai.gateway.attachments import AttachmentRecord, AttachmentStore
from mypai.gateway.card_renderer import (
    render_link_preview_png,
    render_status_pad_png,
    render_ui_surface_png,
)
from mypai.gateway.channels.base import OutboundResult
from mypai.gateway.config import GatewayConfig
from mypai.gateway.events import UiEventBus
from mypai.gateway.form_bridge import build_form_data, parse_omp_form_html, to_ui_surface
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.status_pad import (
    DEFAULT_STATUS_PAD_DEBOUNCE_SECONDS,
    STATUS_PAD_ACTIONS,
    STATUS_PAD_REQUEST_ID,
    StatusPadController,
    StatusPadState,
)
from mypai.gateway.ui_auth import UiAuthManager
from mypai.gateway.ui_surface import (
    ALLOWED_COMPONENT_TYPES,
    ChoiceGroupComponent,
    TextInputComponent,
    ToggleComponent,
    UiSurface,
    build_evidence_pack_surface,
    parse_ui_surface,
    strip_interactive_controls,
    validate_surface_submission,
)

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _sample_full_surface_dict() -> dict[str, Any]:
    return {
        "version": "a2ui/0.8",
        "surface_id": "surf-all-11",
        "title": "Release Checklist",
        "components": [
            {"type": "badge", "label": "HIGH RISK", "tone": "warn"},
            {"type": "badge", "label": "PHASE 8", "tone": "accent"},
            {
                "type": "card",
                "title": "Summary Card",
                "subtitle": "All 11 allowlisted components",
                "children": [
                    {"type": "text", "text": "Deploy release 0.3.0?", "tone": "default"},
                    {
                        "type": "text",
                        "text": "git rev-parse HEAD",
                        "tone": "muted",
                        "monospace": True,
                    },
                    {"type": "divider"},
                    {
                        "type": "kv_table",
                        "rows": [
                            {"key": "Branch", "value": "main"},
                            ["Commit", "c8a58c1"],
                        ],
                    },
                    {
                        "type": "section",
                        "title": "Checks",
                        "children": [
                            {
                                "type": "list",
                                "items": ["ruff check", "ty check", "pytest"],
                                "ordered": True,
                            },
                            {
                                "type": "choice_group",
                                "id": "env",
                                "label": "Target environment",
                                "options": [
                                    {"value": "staging", "label": "Staging"},
                                    "production",
                                ],
                                "multiple": False,
                                "required": True,
                                "default": "staging",
                            },
                            {
                                "type": "choice_group",
                                "id": "checks",
                                "label": "Run checks",
                                "options": ["lint", "tests", "docs"],
                                "multiple": True,
                                "required": False,
                                "default": ["lint"],
                            },
                            {
                                "type": "text_input",
                                "id": "reason",
                                "label": "Reason",
                                "placeholder": "Why now?",
                                "multiline": True,
                                "required": True,
                                "default": "",
                            },
                            {
                                "type": "toggle",
                                "id": "dry_run",
                                "label": "Dry run first",
                                "description": "Simulate without side effects",
                                "default": True,
                            },
                            {
                                "type": "action_bar",
                                "actions": [
                                    {"id": "preview", "label": "Preview", "style": "default"},
                                ],
                            },
                        ],
                    },
                ],
            },
        ],
        "actions": [
            {"id": "submit", "label": "Submit", "style": "primary"},
            {"id": "cancel", "label": "Cancel", "style": "danger"},
        ],
    }


def test_ui_surface_schema_all_11_types_and_strict_allowlist() -> None:
    assert len(ALLOWED_COMPONENT_TYPES) == 11
    surface = parse_ui_surface(_sample_full_surface_dict())
    assert isinstance(surface, UiSurface)
    assert surface.version == "a2ui/0.8"
    assert surface.surface_id == "surf-all-11"
    assert len(surface.actions) == 2

    # Unknown component type must fail closed
    bad_type = {
        "version": "a2ui/0.8",
        "surface_id": "bad-1",
        "components": [{"type": "script", "code": "alert(1)"}],
    }
    with pytest.raises(ValidationError):
        parse_ui_surface(bad_type)

    # Extra unknown field must be rejected
    bad_extra = {
        "version": "a2ui/0.8",
        "surface_id": "bad-2",
        "components": [{"type": "text", "text": "hi", "raw_html": "<b>x</b>"}],
    }
    with pytest.raises(ValidationError):
        parse_ui_surface(bad_extra)

    # Duplicate interactive control IDs must be rejected
    dup_ids = {
        "version": "a2ui/0.8",
        "surface_id": "bad-dup",
        "components": [
            {"type": "toggle", "id": "same", "label": "First"},
            {"type": "text_input", "id": "same", "label": "Second"},
        ],
    }
    with pytest.raises(ValidationError):
        parse_ui_surface(dup_ids)

    # Invalid choice_group default must be rejected
    bad_default = {
        "version": "a2ui/0.8",
        "surface_id": "bad-def",
        "components": [
            {
                "type": "choice_group",
                "id": "env",
                "label": "Env",
                "options": ["staging", "prod"],
                "default": "unknown",
            }
        ],
    }
    with pytest.raises(ValidationError):
        parse_ui_surface(bad_default)


def test_strip_interactive_controls_and_evidence_pack() -> None:
    surface = parse_ui_surface(_sample_full_surface_dict())
    readonly = strip_interactive_controls(surface)
    assert readonly.actions == []

    def _collect_types(comps: list[Any]) -> set[str]:
        found: set[str] = set()
        for c in comps:
            found.add(c.type)
            if hasattr(c, "children"):
                found |= _collect_types(c.children)
        return found

    types_left = _collect_types(readonly.components)
    assert {"card", "section", "text", "badge", "kv_table", "list", "divider"}.issubset(types_left)
    assert types_left.isdisjoint({"choice_group", "text_input", "toggle", "action_bar"})

    ev = build_evidence_pack_surface(
        surface_id="ev-phase9-1",
        title="Nightly Backup Evidence",
        subtitle="Host verification",
        status="VERIFIED",
        status_tone="ok",
        badges=[("SHA-256", "accent")],
        metadata={"Host": "arch-main", "Duration": "12.4s"},
        evidence_items=["Snapshot integrity OK", "0 errors in journald"],
        actions=[{"id": "approve", "label": "Approve", "style": "ok"}],
    )
    assert ev.version == "a2ui/0.8"
    assert ev.surface_id == "ev-phase9-1"
    assert len(ev.components) == 1
    assert ev.components[0].type == "card"
    assert len(ev.actions) == 1


def test_validate_surface_submission_rules() -> None:
    surface = parse_ui_surface(_sample_full_surface_dict())

    # Valid submission with boolean coercion and defaults
    validated = validate_surface_submission(
        surface,
        action_id="submit",
        values={
            "env": "production",
            "checks": ["lint", "docs"],
            "reason": "Scheduled release",
            "dry_run": "no",
        },
    )
    assert validated == {
        "env": "production",
        "checks": ["lint", "docs"],
        "reason": "Scheduled release",
        "dry_run": False,
    }

    # Action declared inside nested action_bar is also allowed
    validated_preview = validate_surface_submission(
        surface,
        action_id="preview",
        values={"reason": "Check diff", "dry_run": 1},
    )
    assert validated_preview["env"] == "staging"  # default preserved
    assert validated_preview["dry_run"] is True

    # Cancel skips required fields while still rejecting unknown keys
    cancelled = validate_surface_submission(surface, action_id="cancel", values={})
    assert cancelled["env"] == "staging"
    assert cancelled["reason"] == ""
    with pytest.raises(ValueError, match="Unknown surface input key"):
        validate_surface_submission(surface, action_id="cancel", values={"injected": "nope"})

    # Undeclared action_id fails
    with pytest.raises(ValueError, match="Unknown action_id"):
        validate_surface_submission(surface, action_id="nuke", values={"reason": "ok"})

    # Missing required text_input fails
    with pytest.raises(ValueError, match="Required text_input 'reason'"):
        validate_surface_submission(surface, action_id="submit", values={"reason": "   "})

    # Invalid choice_group option fails
    with pytest.raises(ValueError, match="invalid option"):
        validate_surface_submission(
            surface,
            action_id="submit",
            values={"env": "dev", "reason": "ok"},
        )

    # Invalid toggle coercion fails
    with pytest.raises(ValueError, match="expects a boolean"):
        validate_surface_submission(
            surface,
            action_id="submit",
            values={"reason": "ok", "dry_run": "maybe"},
        )


def test_form_bridge_to_ui_surface_roundtrip() -> None:
    html = """
    <form>
      <p>Prepare release deployment</p>
      <booldeck yes="Deploy" no="Skip">
        <card name="run_migrations">Apply database migrations?</card>
        <card name="notify_team">Notify team on completion?</card>
      </booldeck>
      <fieldset>
        <legend>Target cluster</legend>
        <label><input type="radio" name="cluster" value="eu" checked required /> EU West</label>
        <label><input type="radio" name="cluster" value="us" /> US East</label>
      </fieldset>
      <fieldset>
        <legend>Post-deploy checks</legend>
        <label><input type="checkbox" name="checks" value="smoke" checked /> Smoke</label>
        <label><input type="checkbox" name="checks" value="perf" /> Perf</label>
      </fieldset>
      <label>Release notes <textarea name="notes" required></textarea></label>
      <input type="hidden" name="rev" value="42" />
    </form>
    """
    parsed = parse_omp_form_html(html)
    raw_surface = to_ui_surface(parsed, surface_id="form-deploy-1", title="Deploy v0.3.0")
    surface = parse_ui_surface(raw_surface)
    assert surface.version == "a2ui/0.8"
    assert [a.id for a in surface.actions] == ["submit", "cancel"]

    by_id = {
        c.id: c
        for c in surface.components
        if isinstance(c, (ToggleComponent, ChoiceGroupComponent, TextInputComponent))
    }
    assert isinstance(by_id["run_migrations"], ToggleComponent)
    assert isinstance(by_id["notify_team"], ToggleComponent)
    cluster_comp = by_id["cluster"]
    assert isinstance(cluster_comp, ChoiceGroupComponent)
    assert cluster_comp.multiple is False
    assert cluster_comp.default == "eu"
    checks_comp = by_id["checks"]
    assert isinstance(checks_comp, ChoiceGroupComponent)
    assert checks_comp.multiple is True
    assert checks_comp.default == ["smoke"]
    notes_comp = by_id["notes"]
    assert isinstance(notes_comp, TextInputComponent)
    assert notes_comp.multiline is True
    assert notes_comp.required is True

    validated = validate_surface_submission(
        surface,
        action_id="submit",
        values={
            "run_migrations": True,
            "notify_team": False,
            "cluster": "us",
            "checks": ["smoke", "perf"],
            "notes": "All checks green",
        },
    )
    omp_data = build_form_data(parsed, validated)
    assert omp_data == {
        "rev": "42",
        "run_migrations": True,
        "notify_team": False,
        "cluster": "us",
        "checks": ["smoke", "perf"],
        "notes": "All checks green",
    }


def test_pillow_card_renderer_outputs_valid_pngs_with_exact_widths() -> None:
    surf_png = render_ui_surface_png(_sample_full_surface_dict(), width=720)
    assert surf_png.startswith(PNG_MAGIC)
    img_surf = Image.open(io.BytesIO(surf_png))
    assert img_surf.format == "PNG"
    assert img_surf.width == 720
    assert img_surf.height >= 200

    pad_png = render_status_pad_png(
        open_approvals=2,
        open_asks=1,
        unread_informs=4,
        parked_count=3,
        active_sessions=2,
        inference_label="qwen3-30b",
        dnd_active=True,
        width=540,
    )
    assert pad_png.startswith(PNG_MAGIC)
    img_pad = Image.open(io.BytesIO(pad_png))
    assert img_pad.format == "PNG"
    assert img_pad.width == 540
    assert img_pad.height >= 140

    pad_idle_png = render_status_pad_png(
        open_approvals=0,
        open_asks=0,
        unread_informs=0,
        parked_count=0,
        active_sessions=1,
        inference_label="local",
        dnd_active=False,
    )
    assert Image.open(io.BytesIO(pad_idle_png)).width == 540

    link_png = render_link_preview_png(
        title="MyPAI Control Plane Documentation",
        url="https://example.local/docs/phase8/a2ui-surfaces",
        description="Unified Principal I/O, declarative A2UI v0.8 cards, and resident status pad.",
        width=540,
    )
    assert link_png.startswith(PNG_MAGIC)
    img_link = Image.open(io.BytesIO(link_png))
    assert img_link.format == "PNG"
    assert img_link.width == 540
    assert img_link.height >= 100


class _MemChannel:
    name = "signal"
    sse_connected = True

    async def send_message(self, text: str, **_kw: Any) -> OutboundResult:
        return OutboundResult(channel="signal", sent_ts=1)


class _MemDb:
    def __init__(self) -> None:
        self.ui_sessions: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.state: dict[str, Any] = {}
        self._hook: Any = None

    def set_on_gateway_event(self, cb: Any) -> None:
        self._hook = cb

    async def ping(self) -> bool:
        return True

    async def create_ui_session(
        self,
        *,
        session_hash: str,
        csrf_token: str,
        pw_fingerprint: str,
        auth_method: str,
        expires_at: Any,
    ) -> None:
        self.ui_sessions[session_hash] = {
            "session_hash": session_hash,
            "csrf_token": csrf_token,
            "pw_fingerprint": pw_fingerprint,
            "auth_method": auth_method,
            "expires_at": expires_at,
        }

    async def get_ui_session(self, session_hash: str) -> dict[str, Any] | None:
        row = self.ui_sessions.get(session_hash)
        if row is None or row["expires_at"] <= datetime.now(timezone.utc):
            return None
        return dict(row)

    async def delete_ui_session(self, session_hash: str) -> None:
        self.ui_sessions.pop(session_hash, None)

    async def get_state(self, key: str, default: Any = None) -> Any:
        return self.state.get(key, default)

    async def set_state(self, key: str, value: Any) -> None:
        self.state[key] = value

    async def insert_gateway_event(self, **kwargs: Any) -> int:
        row = {"id": len(self.events) + 1, **kwargs}
        self.events.append(row)
        return row["id"]


class _MemApprovals:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}

    async def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        item = self.items.get(approval_id)
        return dict(item) if item else None

    async def resolve_approval(
        self,
        approval_id: str,
        *,
        decision: str,
        resolved_by: str = "ui",
        note: str | None = None,
    ) -> dict[str, Any] | None:
        item = self.items.get(approval_id)
        if item is None or item.get("status") not in ("pending", "parked"):
            return None
        item["status"] = decision
        item["resolved_by"] = resolved_by
        item["note"] = note
        return dict(item)


class _MemAsks:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}

    async def get_ask(self, ask_id: str) -> dict[str, Any] | None:
        item = self.items.get(ask_id)
        return dict(item) if item else None

    async def answer_ask(
        self,
        ask_id: str,
        *,
        selected_options: list[str] | None = None,
        answer: str | None = None,
        form_answers: dict[str, Any] | None = None,
        resolved_by: str = "ui",
    ) -> dict[str, Any] | None:
        item = self.items.get(ask_id)
        if item is None or item.get("status") not in ("pending", "parked"):
            return None
        item["status"] = "answered"
        item["selected_options"] = selected_options or []
        item["answer"] = answer
        item["form_answers"] = form_answers
        item["resolved_by"] = resolved_by
        return dict(item)

    async def close_ask(
        self,
        ask_id: str,
        *,
        status: str = "cancelled",
        resolved_by: str = "ui",
    ) -> dict[str, Any] | None:
        item = self.items.get(ask_id)
        if item is None or item.get("status") not in ("pending", "parked"):
            return None
        item["status"] = status
        item["resolved_by"] = resolved_by
        return dict(item)


class _MemInforms:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}

    async def get_inform(self, inform_id: str) -> dict[str, Any] | None:
        item = self.items.get(inform_id)
        return dict(item) if item else None

    async def mark_read(
        self, inform_id: str, *, read_channel: str = "ui", actor: str | None = None
    ) -> dict[str, Any] | None:
        item = self.items.get(inform_id)
        if item is None:
            return None
        item["read_channel"] = read_channel
        item["read_at"] = "2026-12-17T00:00:00Z"
        return dict(item)

    async def react(
        self, inform_id: str, *, emoji: str, channel: str = "ui"
    ) -> dict[str, Any] | None:
        item = self.items.get(inform_id)
        if item is None:
            return None
        item["reacted_emoji"] = emoji
        item["reacted_channel"] = channel
        item["read_at"] = "2026-12-17T00:00:00Z"
        return {"inform_id": inform_id, "emoji": emoji, "matched": True, "inform": dict(item)}


def _build_ui_test_client() -> tuple[TestClient, _MemDb, _MemApprovals, _MemAsks, _MemInforms, str]:
    cfg = GatewayConfig(bearer_token="tok-secret", ui_password="pw-secret")
    db = _MemDb()
    approvals = _MemApprovals()
    asks = _MemAsks()
    informs = _MemInforms()
    presence = PrincipalPresenceState(cfg.presence)
    ui_auth = UiAuthManager(db=cast(Any, db), ui_password="pw-secret")
    event_bus = UiEventBus()

    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _MemChannel()),
        approvals=cast(Any, approvals),
        asks=cast(Any, asks),
        informs=cast(Any, informs),
        presence=presence,
        ui_auth=ui_auth,
        event_bus=event_bus,
        probe_external_overview=False,
    )
    client = TestClient(app)
    login = client.post(
        "/ui/login",
        json={"username": cfg.ui.username, "password": "pw-secret"},
    )
    assert login.status_code == 200
    csrf = login.json()["csrf_token"]
    return client, db, approvals, asks, informs, csrf


def test_ui_actions_submit_surface_and_toggle_status_pad() -> None:
    client, db, approvals, asks, informs, csrf = _build_ui_test_client()
    headers = {"X-UI-CSRF": csrf, "Origin": "http://testserver"}

    # Seed an ask, an approval, and an inform with UiSurface payloads
    asks.items["AK-SURF-1"] = {
        "id": "AK-SURF-1",
        "status": "pending",
        "question": "Configure deploy",
        "ui_surface": {
            "version": "a2ui/0.8",
            "surface_id": "ask-surf-1",
            "title": "Deploy options",
            "components": [
                {
                    "type": "choice_group",
                    "id": "env",
                    "label": "Environment",
                    "options": ["staging", "prod"],
                    "required": True,
                },
                {"type": "toggle", "id": "dry_run", "label": "Dry run", "default": False},
            ],
            "actions": [
                {"id": "submit", "label": "Submit", "style": "primary"},
                {"id": "cancel", "label": "Cancel", "style": "default"},
            ],
        },
    }
    approvals.items["AP-SURF-1"] = {
        "id": "AP-SURF-1",
        "status": "pending",
        "title": "Deploy prod",
        "ui_surface": {
            "version": "a2ui/0.8",
            "surface_id": "ap-surf-1",
            "components": [
                {"type": "text_input", "id": "note", "label": "Approval note", "required": False}
            ],
            "actions": [
                {"id": "approve", "label": "Approve", "style": "ok"},
                {"id": "deny", "label": "Deny", "style": "danger"},
            ],
        },
    }
    informs.items["IN-SURF-1"] = {
        "id": "IN-SURF-1",
        "interaction_mode": "confirm",
        "reaction_actions": {"👍": {"type": "ack"}, "👎": {"type": "ack"}},
        "ui_surface": {
            "version": "a2ui/0.8",
            "surface_id": "in-surf-1",
            "components": [{"type": "text", "text": "Backup complete"}],
            "actions": [{"id": "confirm", "label": "Confirm", "style": "ok"}],
        },
    }

    # 1. Missing target -> 404
    r_404 = client.post(
        "/ui/actions",
        headers=headers,
        json={
            "action": "submit_surface",
            "target_kind": "ask",
            "target_id": "AK-MISSING",
            "action_id": "submit",
            "values": {},
        },
    )
    assert r_404.status_code == 404

    # 2. Invalid values -> 422
    r_422 = client.post(
        "/ui/actions",
        headers=headers,
        json={
            "action": "submit_surface",
            "target_kind": "ask",
            "target_id": "AK-SURF-1",
            "action_id": "submit",
            "values": {"env": "invalid-env"},
        },
    )
    assert r_422.status_code == 422

    # 3. Valid ask submission -> 200 + audit row + form_answers persisted
    r_ok = client.post(
        "/ui/actions",
        headers=headers,
        json={
            "action": "submit_surface",
            "target_kind": "ask",
            "target_id": "AK-SURF-1",
            "action_id": "submit",
            "values": {"env": "prod", "dry_run": "true"},
        },
    )
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["ok"] is True
    assert body["values"] == {"env": "prod", "dry_run": True}
    assert asks.items["AK-SURF-1"]["status"] == "answered"
    assert asks.items["AK-SURF-1"]["form_answers"] == {"env": "prod", "dry_run": True}
    assert asks.items["AK-SURF-1"]["resolved_by"] == "ui"

    # Audit event written with source="ui", channel="ui"
    assert any(
        ev["source"] == "ui"
        and ev["channel"] == "ui"
        and ev["payload"].get("action") == "submit_surface"
        and ev["payload"].get("target_id") == "AK-SURF-1"
        for ev in db.events
    )

    # 4. Duplicate submission -> 409 Conflict
    r_dup = client.post(
        "/ui/actions",
        headers=headers,
        json={
            "action": "submit_surface",
            "target_kind": "ask",
            "target_id": "AK-SURF-1",
            "action_id": "submit",
            "values": {"env": "prod"},
        },
    )
    assert r_dup.status_code == 409

    # 5. Approval submit_surface -> approved + 409 on retry
    r_ap = client.post(
        "/ui/actions",
        headers=headers,
        json={
            "action": "submit_surface",
            "target_kind": "approval",
            "target_id": "AP-SURF-1",
            "action_id": "approve",
            "values": {"note": "Ship it"},
        },
    )
    assert r_ap.status_code == 200
    assert approvals.items["AP-SURF-1"]["status"] == "approved"
    assert approvals.items["AP-SURF-1"]["note"] == "Ship it"
    r_ap_dup = client.post(
        "/ui/actions",
        headers=headers,
        json={
            "action": "submit_surface",
            "target_kind": "approval",
            "target_id": "AP-SURF-1",
            "action_id": "deny",
            "values": {},
        },
    )
    assert r_ap_dup.status_code == 409

    # 6. Inform submit_surface -> triggers confirm reaction
    r_inf = client.post(
        "/ui/actions",
        headers=headers,
        json={
            "action": "submit_surface",
            "target_kind": "inform",
            "target_id": "IN-SURF-1",
            "action_id": "confirm",
            "values": {},
        },
    )
    assert r_inf.status_code == 200
    assert informs.items["IN-SURF-1"]["reacted_emoji"] == "👍"

    # 7. toggle_status_pad persists status_pad_enabled in principal_gateway_state
    r_off = client.post(
        "/ui/actions",
        headers=headers,
        json={"action": "toggle_status_pad", "enabled": False},
    )
    assert r_off.status_code == 200
    assert r_off.json()["status_pad_enabled"] is False
    assert db.state["status_pad_enabled"] is False

    r_toggle = client.post(
        "/ui/actions",
        headers=headers,
        json={"action": "toggle_status_pad"},
    )
    assert r_toggle.status_code == 200
    assert r_toggle.json()["status_pad_enabled"] is True
    assert db.state["status_pad_enabled"] is True


class _FakeAttachmentStore:
    def __init__(self, root: Path) -> None:
        self._root = root
        self.records: dict[str, AttachmentRecord] = {}
        self.deleted: list[str] = []
        self._seq = 0

    async def store_bytes(
        self,
        data: bytes,
        *,
        owner_kind: str,
        owner_id: str | None,
        source_channel: str,
        filename: str | None = None,
        mime_type: str | None = None,
        ttl_seconds: int | None = None,
    ) -> AttachmentRecord:
        self._seq += 1
        att_id = f"AT-card-{self._seq}"
        self._root.mkdir(parents=True, exist_ok=True)
        path = self._root / att_id
        path.write_bytes(data)
        rec = AttachmentRecord(
            id=att_id,
            owner_kind=owner_kind,
            owner_id=owner_id,
            source_channel=source_channel,
            filename=filename or "status-pad.png",
            mime_type=mime_type or "image/png",
            size_bytes=len(data),
            sha256="0" * 64,
            storage_path=att_id,
        )
        self.records[att_id] = rec
        return rec

    async def delete(self, attachment_id: str) -> bool:
        self.deleted.append(attachment_id)
        self.records.pop(attachment_id, None)
        return True


class _FakeDesktopClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.closed: list[int] = []
        self._next_nid = 50

    async def send_notification(self, **kwargs: Any) -> int:
        replaces_id = int(kwargs.get("replaces_id") or 0)
        nid = replaces_id if replaces_id > 0 else self._next_nid
        if replaces_id <= 0:
            self._next_nid += 1
        self.calls.append({"nid": nid, **kwargs})
        return nid

    async def close_notification(self, notification_id: int) -> bool:
        self.closed.append(notification_id)
        return True


@pytest.mark.asyncio
async def test_status_pad_controller_debounce_replaces_id_and_dismissal(tmp_path: Path) -> None:
    assert DEFAULT_STATUS_PAD_DEBOUNCE_SECONDS == 1.5

    cfg = GatewayConfig()
    db = _MemDb()
    desktop = _FakeDesktopClient()
    att_store = _FakeAttachmentStore(tmp_path / "att")

    current_state = StatusPadState(
        open_approvals=1,
        open_asks=0,
        unread_informs=2,
        parked_count=1,
        active_sessions=1,
        inference_label="local",
        dnd_active=False,
    )

    async def _provider() -> StatusPadState:
        return current_state

    ctrl = StatusPadController(
        cfg,
        db,
        cast(Any, desktop),
        attachments=cast(AttachmentStore, att_store),
        state_provider=_provider,
        debounce_seconds=0.04,
    )

    # 1. Rapid burst of schedule_refresh calls coalesces into ONE push
    for _ in range(5):
        ctrl.schedule_refresh()
        await asyncio.sleep(0.005)
    await asyncio.sleep(0.08)

    assert len(desktop.calls) == 1
    first = desktop.calls[0]
    assert first["kind"] == "status_pad"
    assert first["urgency"] == "low"
    assert first["resident"] is True
    assert first["expire_timeout"] == 0
    assert first["replaces_id"] == 0
    assert first["request_id"] == STATUS_PAD_REQUEST_ID
    assert first["actions"] == STATUS_PAD_ACTIONS
    assert first["preview_attachment_id"] == "AT-card-1"
    assert att_store.records["AT-card-1"].owner_kind == "surface_card"
    assert (tmp_path / "att" / "AT-card-1").read_bytes().startswith(PNG_MAGIC)
    assert db.state["status_pad_nid"] == 50

    # 2. Unchanged state tuple does NOT push again
    pushed_same = await ctrl.refresh()
    assert pushed_same is False
    assert len(desktop.calls) == 1

    # 3. Changed state tuple pushes using replaces_id=50 and deletes old card attachment
    current_state = StatusPadState(
        open_approvals=2,
        open_asks=1,
        unread_informs=2,
        parked_count=1,
        active_sessions=1,
        inference_label="local",
        dnd_active=False,
    )
    pushed_changed = await ctrl.refresh()
    assert pushed_changed is True
    assert len(desktop.calls) == 2
    assert desktop.calls[1]["replaces_id"] == 50
    assert desktop.calls[1]["preview_attachment_id"] == "AT-card-2"
    assert "AT-card-1" in att_store.deleted

    # 4. User dismisses notification (reason == 2) -> stays suppressed while state unchanged
    dismiss_res = await ctrl.handle_dismissed(reason=2, notification_id=50)
    assert dismiss_res["status_pad"] == "dismissed"
    assert ctrl.is_dismissed is True
    assert db.state["status_pad_nid"] == 0

    assert await ctrl.refresh() is False
    assert len(desktop.calls) == 2

    # 5. Meaningful state change lifts dismissal and pushes fresh notification (replaces_id=0)
    current_state = StatusPadState(
        open_approvals=2,
        open_asks=1,
        unread_informs=2,
        parked_count=1,
        active_sessions=1,
        inference_label="local",
        dnd_active=True,
    )
    assert await ctrl.refresh() is True
    assert ctrl.is_dismissed is False
    assert len(desktop.calls) == 3
    assert desktop.calls[2]["replaces_id"] == 0
    assert db.state["status_pad_nid"] == 51

    # 6. Dismiss again, then explicit UI toggle ON forces re-show even without state change
    await ctrl.handle_dismissed(reason=2, notification_id=51)
    assert await ctrl.refresh() is False
    assert await ctrl.set_enabled(True) is True
    assert len(desktop.calls) == 4

    # 7. Disabling closes active notification and suppresses future pushes
    assert await ctrl.set_enabled(False) is False
    assert db.state["status_pad_enabled"] is False
    assert desktop.closed[-1] == 52
    assert await ctrl.refresh() is False
    await ctrl.stop()


class _StubDbus(DesktopDbusBackend):
    def __init__(self) -> None:
        super().__init__()
        self._connected = True
        self.sent: list[dict[str, Any]] = []
        self.next_nid = 200

    async def notify(
        self,
        *,
        title: str,
        body: str,
        urgency: str = "normal",
        app_icon: str = "dialog-information",
        actions: list[tuple[str, str]] | None = None,
        replaces_id: int = 0,
        image_path: str | None = None,
        resident: bool = False,
        expire_timeout: int | None = None,
    ) -> int:
        nid = replaces_id if replaces_id > 0 else self.next_nid
        if replaces_id <= 0:
            self.next_nid += 1
        self.sent.append(
            {
                "nid": nid,
                "title": title,
                "body": body,
                "urgency": urgency,
                "actions": list(actions or []),
                "replaces_id": replaces_id,
                "image_path": image_path,
                "resident": resident,
                "expire_timeout": expire_timeout,
            }
        )
        return nid


@pytest.mark.asyncio
async def test_desktop_bridge_status_pad_actions_and_closed(tmp_path: Path) -> None:
    dbus = _StubDbus()
    calls: list[tuple[str, str, Any]] = []
    opened_urls: list[str] = []
    dnd_state = {"manual_dnd": False}
    png_card = render_status_pad_png(
        open_approvals=1,
        open_asks=0,
        unread_informs=1,
        parked_count=1,
        active_sessions=1,
        inference_label="local",
        dnd_active=False,
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/v1/attachments/AT-pad-1":
            calls.append(("GET", path, None))
            return httpx.Response(
                200,
                content=png_card,
                headers={
                    "content-type": "image/png",
                    "content-disposition": 'attachment; filename="status-pad.png"',
                },
            )
        if request.method == "GET" and path == "/v1/presence":
            calls.append(("GET", path, None))
            return httpx.Response(200, json={"manual_dnd": dnd_state["manual_dnd"]})
        payload = request.read().decode("utf-8")
        body = httpx.Response(200, content=payload).json() if payload else {}
        calls.append((request.method, path, body))
        if path == "/v1/ui/tickets":
            return httpx.Response(
                200,
                json={"url": "http://127.0.0.1:22085/ui/login?ticket=abc", "expires_in": 30},
            )
        if path == "/v1/presence/dnd":
            dnd_state["manual_dnd"] = bool(body.get("enabled"))
            return httpx.Response(200, json={"manual_dnd": dnd_state["manual_dnd"]})
        return httpx.Response(200, json={"ok": True})

    http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        base_url="http://127.0.0.1:22085",
    )
    svc = DesktopBridgeService(
        gateway_url="http://127.0.0.1:22085",
        callback_token="cb-tok",
        dbus_backend=dbus,
        http_client=http_client,
        attachments_dir=tmp_path / "desktop-att",
    )
    svc._url_opener = opened_urls.append

    nid = await svc.send_notification(
        title="MyPAI Status",
        body="Approvals: 1",
        kind="status_pad",
        actions=list(STATUS_PAD_ACTIONS),
        preview_attachment_id="AT-pad-1",
    )
    assert nid == 200
    assert dbus.sent[-1]["urgency"] == "low"
    assert dbus.sent[-1]["resident"] is True
    assert dbus.sent[-1]["expire_timeout"] == 0
    assert dbus.sent[-1]["image_path"] is not None
    assert Path(dbus.sent[-1]["image_path"]).read_bytes().startswith(PNG_MAGIC)

    # 1. status_pad:open_ui -> opens UI via ticket
    await svc.handle_action_invoked(nid, "status_pad:open_ui")
    assert len(opened_urls) == 1
    assert "ticket=abc" in opened_urls[0]

    # 2. status_pad:unpark -> POST /v1/unpark and opens UI
    await svc.handle_action_invoked(nid, "status_pad:unpark")
    assert any(m == "POST" and p == "/v1/unpark" for m, p, _ in calls)
    assert len(opened_urls) == 2

    # 3. status_pad:toggle_dnd -> reads /v1/presence and toggles /v1/presence/dnd
    await svc.handle_action_invoked(nid, "status_pad:toggle_dnd")
    assert dnd_state["manual_dnd"] is True
    await svc.handle_action_invoked(nid, "status_pad:toggle_dnd")
    assert dnd_state["manual_dnd"] is False

    # 4. Clicking resident status pad buttons does NOT suppress later reason == 2 dismissal
    await svc.handle_notification_closed(nid, 2)
    dismissed_posts = [body for m, p, body in calls if m == "POST" and p == "/v1/desktop/dismissed"]
    assert len(dismissed_posts) == 1
    assert dismissed_posts[0] == {
        "request_id": "status_pad",
        "kind": "status_pad",
        "notification_id": nid,
        "reason": 2,
    }

    await http_client.aclose()
