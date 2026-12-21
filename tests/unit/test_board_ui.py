"""Unit tests for Hybrid Work Board Evidence Pack UiSurface, /v1/board/* API, and board.js."""

from __future__ import annotations

import io
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from PIL import Image
from starlette.applications import Starlette
from starlette.testclient import TestClient

from mypai.gateway.board import BoardService
from mypai.gateway.board_schemas import default_stage_routes
from mypai.gateway.card_renderer import render_ui_surface_png
from mypai.gateway.config import BoardConfig, GatewayConfig, ValidityGateConfig
from mypai.gateway.context import GatewayContext
from mypai.gateway.dagu_proxy import DaguReverseProxy
from mypai.gateway.events import UiEventBus
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.routes.board import build_board_routes
from mypai.gateway.routing import PrincipalRoutingEngine
from mypai.gateway.ui_assets import ASSETS_DIR
from mypai.gateway.ui_auth import UiAuthManager
from mypai.gateway.ui_surface import (
    build_board_card_evidence_surface,
    parse_ui_surface,
    render_evidence_pack_surface,
)
from tests.unit.gateway_stubs import StubChatController
from tests.unit.test_board import InMemoryBoardDb

JS_DIR = ASSETS_DIR / "js"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class _FakeChannel:
    name = "signal"
    sse_connected = True


class _FakeApprovals:
    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return []

    async def list_approvals(self) -> list[dict[str, Any]]:
        return []


def _sample_card(
    card_id: str = "WK-019b0000-0000-7000-8000-00000000aa01",
    *,
    privacy_scope: str = "private_required",
    status: str = "review",
    plan_approved: bool = True,
    risk_level: str = "high",
) -> dict[str, Any]:
    scope = "non_private" if privacy_scope == "non_private" else "private_required"
    return {
        "id": card_id,
        "short_id": f"WK-{card_id[-4:]}",
        "title": "Harden gateway CSRF checks",
        "description": "Ensure all UI mutations verify Origin and X-UI-CSRF.",
        "source": "principal",
        "privacy_scope": scope,
        "stage_routes": default_stage_routes(scope).model_dump(mode="json"),
        "status": status,
        "priority": 120,
        "risk_level": risk_level,
        "repo_path": "/home/wuxxin/agent-shared/code/mypai",
        "plan_id": "PL-019b0000-0000-7000-8000-00000000bb01",
        "plan_approved": plan_approved,
        "build_commit_sha": "abcdef1234567890fedcba0987654321",
        "attempt_count": 2,
        "revision_count": 1,
        "revisions_json": [
            {
                "revision_no": 1,
                "kind": "adjust",
                "feedback": "Tighten CSRF header check",
                "target_stage": "build",
                "requested_by": "principal",
                "base_commit_sha": "abcdef1234567890fedcba0987654321",
                "created_at": "2026-12-21T18:00:00Z",
            }
        ],
    }


def _sample_evidence_pack(artifact_dir: str = "/tmp/ev") -> dict[str, Any]:
    return {
        "id": "EP-019b0000-0000-7000-8000-00000000cc01",
        "card_id": "WK-019b0000-0000-7000-8000-00000000aa01",
        "attempt_no": 2,
        "dagu_run_id": "run-123",
        "plan_id": "PL-019b0000-0000-7000-8000-00000000bb01",
        "build_commit_sha": "abcdef1234567890fedcba0987654321",
        "goal_status": "partial",
        "test_status": "pass",
        "artifact_dir": artifact_dir,
        "validity_json": {
            "verdict": "needs_principal",
            "confidence": "medium",
            "reasoning": "High-risk CSRF change requires manual Principal sign-off.",
            "checks": ["confinement", "csrf"],
            "model": "qwen3.8-flash-next",
            "duration_ms": 1420,
            "shadow_mode": True,
            "auto_approved": False,
        },
        "summary_json": {
            "goal": {
                "goal_status": "partial",
                "summary": "Core guards verified; manual UI walkthrough pending.",
                "criteria": [
                    {
                        "criterion": "All board POST routes enforce auth",
                        "verdict": "PASS",
                        "evidence": "test_board_guardrails passed",
                    },
                    {
                        "criterion": "Live Signal reaction flow checked",
                        "verdict": "UNVERIFIED",
                        "evidence": "Signal daemon offline in unit run",
                    },
                    {
                        "criterion": "No regressions in existing suite",
                        "verdict": "FAIL",
                        "evidence": "1 flaky timeout observed",
                    },
                ],
            },
            "test": {
                "test_status": "pass",
                "files_changed": 4,
                "insertions": 142,
                "deletions": 19,
                "commands": [
                    {
                        "command": "pytest tests/unit/test_board_ui.py -v",
                        "exit_code": 0,
                        "duration_ms": 845,
                        "output_excerpt": "12 passed in 0.85s",
                    }
                ],
            },
        },
    }


def test_build_board_card_evidence_surface_with_validity_gate_and_pillow_render() -> None:
    """Canonical Evidence Pack UiSurface renders hybrid privacy_scope, Validity Gate & PNG card."""
    card = _sample_card()
    pack = _sample_evidence_pack()
    assert render_evidence_pack_surface is build_board_card_evidence_surface
    surface = render_evidence_pack_surface(card, pack)

    parsed = parse_ui_surface(surface.model_dump(mode="json"))
    assert parsed.version == "a2ui/0.8"
    assert "WK-aa01" in (parsed.title or "")

    flat_json = json.dumps(parsed.model_dump(mode="json"))
    assert "GOAL: PARTIAL" in flat_json
    assert "TESTS: PASS" in flat_json
    assert "PRIVATE (LOCAL)" in flat_json
    assert "VALIDITY: NEEDS PRINCIPAL" in flat_json
    assert "High-risk CSRF change requires manual Principal sign-off." in flat_json
    assert "Attempt #2" in flat_json
    assert "1 UNVERIFIED" in flat_json
    assert "PL-bb01" in flat_json
    assert "abcdef123456" in flat_json
    assert "1 pass / 1 fail / 1 unverified" in flat_json

    png_bytes = render_ui_surface_png(parsed.model_dump(mode="json"), width=680)
    assert png_bytes.startswith(PNG_MAGIC)
    img = Image.open(io.BytesIO(png_bytes))
    assert img.width == 680


def test_board_v1_routes_crud_revision_and_privacy_scope(tmp_path: Path) -> None:
    """Directly exercise /v1/board/* routes cleanly without touching T1 routes/ui.py."""
    cfg = GatewayConfig(
        bearer_token="secret-bearer",
        ui_password="pw",
        board=BoardConfig(
            local_work_root=tmp_path / "local-work",
            cloud_work_root=tmp_path / "cloud-work",
            validity_gate=ValidityGateConfig(enabled=False),
        ),
    )
    db = InMemoryBoardDb()
    bus = UiEventBus()
    board = BoardService(cfg, db, event_bus=bus)
    pres = PrincipalPresenceState(cfg.presence)
    ui_auth = UiAuthManager(db=cast(Any, db), ui_password=cfg.ui_password)
    ctx = GatewayContext(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _FakeChannel()),
        approvals=cast(Any, _FakeApprovals()),
        chat=StubChatController(),
        asks=None,
        informs=None,
        attachments=None,
        lifecycle=None,
        sessions=None,
        presence=pres,
        routing=PrincipalRoutingEngine(
            cfg, None, cast(Any, _FakeChannel()), cast(Any, _FakeApprovals()), None, pres
        ),
        workflows=None,
        media=None,
        event_bus=bus,
        ui_auth=ui_auth,
        dagu_proxy=DaguReverseProxy(cfg, ui_auth),
        started_at=datetime.now(timezone.utc),
        probe_external_overview=False,
        board=board,
    )
    app = Starlette(routes=build_board_routes(ctx))
    client = TestClient(app)

    # Create non_private card
    r_create = client.post(
        "/v1/board/cards",
        json={
            "title": "Hybrid Card",
            "description": "Cloud build with local validity gate",
            "privacy_scope": "non_private",
            "status": "ideas",
        },
    )
    assert r_create.status_code == 201
    cid = r_create.json()["card"]["id"]
    assert r_create.json()["card"]["privacy_scope"] == "non_private"

    # List filtered by privacy_scope
    r_list = client.get("/v1/board/cards?privacy_scope=non_private")
    assert r_list.status_code == 200
    assert len(r_list.json()["cards"]) == 1

    # Escalate to private_required via /privacy-scope
    r_esc = client.post(
        f"/v1/board/cards/{cid}/privacy-scope",
        json={"privacy_scope": "private_required"},
    )
    assert r_esc.status_code == 200
    assert r_esc.json()["card"]["privacy_scope"] == "private_required"

    # Move card to review & submit structured request-changes (extend)
    db.cards[cid]["status"] = "review"
    r_rc = client.post(
        f"/v1/board/cards/{cid}/request-changes",
        json={"kind": "extend", "feedback": "Add metrics counter", "skip_replan": True},
    )
    assert r_rc.status_code == 200
    card_after = r_rc.json()["card"]
    assert card_after["status"] == "planned"
    assert card_after["revision_count"] == 1
    assert card_after["revisions_json"][0]["kind"] == "extend"

    # Legacy /lane route returns 404
    assert client.post(f"/v1/board/cards/{cid}/lane", json={}).status_code == 404


def test_board_js_hybrid_badges_validity_revision_and_downgrade_in_node() -> None:
    """Verify board.js renders privacy_scope, Validity Gate, revision controls, /privacy-scope, and sandboxed iframe."""
    board_js_url = (JS_DIR / "board.js").resolve().as_uri()
    from tests.unit.test_gateway_ui import _DOM_HARNESS_JS, _run_node_module_test

    card = _sample_card(status="review", privacy_scope="private_required", plan_approved=True)
    pack = _sample_evidence_pack()
    pack["ui_surface"] = build_board_card_evidence_surface(card, pack).model_dump(mode="json")

    script = (
        _DOM_HARNESS_JS
        + f"""
const {{ initBoard }} = await import({json.dumps(board_js_url)});

const ids = [
  "board-wip-bar",
  "board-scope-filter",
  "board-new-card-btn",
  "board-col-count-ideas", "board-col-ideas",
  "board-col-count-backlog", "board-col-backlog",
  "board-col-count-planning", "board-col-planning",
  "board-col-count-building", "board-col-building",
  "board-col-count-review", "board-col-review",
  "board-col-count-done", "board-col-done",
  "board-parked-count", "board-parked-list",
  "board-new-modal", "board-new-form", "board-new-title", "board-new-desc",
  "board-new-privacy-scope", "board-new-status", "board-new-risk",
  "board-new-priority", "board-new-repo", "board-new-cancel", "board-new-cancel-top",
  "board-detail-dialog", "board-detail-title", "board-detail-close", "board-detail-body",
  "board-downgrade-dialog", "board-downgrade-summary", "board-downgrade-cancel", "board-downgrade-confirm",
];
for (const id of ids) {{
  const tag = id.includes("dialog") || id.includes("modal") ? "dialog"
    : (id.includes("select") || id.endsWith("-scope") || id.endsWith("-status") || id.endsWith("-risk") || id === "board-scope-filter" ? "select"
    : (id.endsWith("-form") ? "form" : (id.endsWith("-desc") ? "textarea" : (id.endsWith("-title") || id.endsWith("-priority") || id.endsWith("-repo") ? "input" : "div"))));
  const n = document.createElement(tag);
  n.setAttribute("id", id);
  document.documentElement.appendChild(n);
  registerTree(n);
}}

const fetchCalls = [];
const cardReview = {json.dumps(card)};
const packObj = {json.dumps(pack)};
const state = {{
  board: {{
    wip: {{
      local_planning: 1, local_building: 0, local_planning_cap: 1, local_building_cap: 1,
      cloud_planning: 0, cloud_building: 1, cloud_verifying: 1, cloud_planning_cap: 3, cloud_building_cap: 3, cloud_verifying_cap: 3,
    }},
    cards: [
      {{ id: "WK-019b0000-0000-7000-8000-000000000001", short_id: "WK-0001", title: "<script>xss</script>", privacy_scope: "private_required", status: "ideas", risk_level: "low" }},
      {{ id: "WK-019b0000-0000-7000-8000-000000000002", short_id: "WK-0002", title: "Plan awaiting OK", privacy_scope: "private_required", status: "planned", plan_approved: false, risk_level: "high" }},
      {{ id: "WK-019b0000-0000-7000-8000-000000000003", short_id: "WK-0003", title: "Active Verify", privacy_scope: "non_private", status: "verifying", risk_level: "low" }},
      cardReview,
      {{ id: "WK-019b0000-0000-7000-8000-000000000005", short_id: "WK-0005", title: "Parked task", privacy_scope: "private_required", status: "parked", park_reason: "blocked", resume_status: "backlog", risk_level: "low" }},
    ],
  }},
}};

globalThis.fetch = async (url, opts = {{}}) => {{
  fetchCalls.push({{ url, method: opts.method || "GET", headers: opts.headers || {{}}, body: opts.body ? JSON.parse(opts.body) : null }});
  if (url.endsWith("/cards/" + encodeURIComponent(cardReview.id))) {{
    return {{
      ok: true,
      status: 200,
      json: async () => ({{ card: cardReview, evidence_packs: [packObj], events: [] }}),
    }};
  }}
  return {{
    ok: true,
    status: 200,
    json: async () => ({{ ok: true, card: cardReview }}),
  }};
}};

const ctrl = initBoard({{
  el: makeEl,
  fmtTime: (x) => String(x || ""),
  csrfToken: "csrf-123",
  showToast: () => {{}},
  loadOverview: () => {{}},
}});
ctrl.render(state);

const wipText = document.getElementById("board-wip-bar").textContent;
const ideasText = document.getElementById("board-col-ideas").textContent;
const planningText = document.getElementById("board-col-planning").textContent;
const buildingText = document.getElementById("board-col-building").textContent;
const parkedText = document.getElementById("board-parked-list").textContent;

await ctrl.openCardDetail(cardReview.id);
const detailBody = document.getElementById("board-detail-body");
const hasSurface = detailBody.querySelectorAll(".a2ui-surface").length === 1;
const hasValidityCard = detailBody.querySelectorAll(".board-validity-card").length === 1;
const unverifiedRows = detailBody.querySelectorAll(".criterion-unverified").length;

// Switch to Test Evidence subtab
detailBody.querySelector("#board-subtab-test").click();
const testText = detailBody.textContent;

// Switch to Source Diff subtab: collapsed by default, lazy-loads sandboxed iframe WITHOUT allow-same-origin
detailBody.querySelector("#board-subtab-diff").click();
const iframesBeforeOpen = detailBody.querySelectorAll("iframe").length;
const diffDetails = detailBody.querySelector(".board-diff-details");
diffDetails.open = true;
diffDetails.dispatchEvent({{ type: "toggle", target: diffDetails }});
const iframesAfterOpen = detailBody.querySelectorAll("iframe");
const iframeSandbox = iframesAfterOpen[0] ? iframesAfterOpen[0].getAttribute("sandbox") : "";
const iframeSrc = iframesAfterOpen[0] ? iframesAfterOpen[0].getAttribute("src") : "";

// Trigger structured Request Changes (kind=extend, skip_replan=true)
const kindSel = detailBody.querySelector("#board-request-changes-kind");
const skipCb = detailBody.querySelector("#board-request-changes-skip-replan");
const fbBox = detailBody.querySelector("#board-request-changes-input");
kindSel.value = "extend";
skipCb.checked = true;
fbBox.value = "Add structured audit metric";
const reqChangesBtn = detailBody.querySelectorAll("button").find((b) => b.textContent === "Request Changes");
await reqChangesBtn.click();

// Trigger Privacy Scope downgrade private_required -> non_private confirmation
const updateScopeBtn = detailBody.querySelectorAll("button").find((b) => b.textContent === "Update Privacy & Routing");
const selects = detailBody.querySelectorAll("select");
const scopeSel = selects.find((s) => s.getAttribute("aria-label") === "Privacy scope");
scopeSel.value = "non_private";
await updateScopeBtn.click();
const downgradeOpen = document.getElementById("board-downgrade-dialog").getAttribute("open") !== null;
await document.getElementById("board-downgrade-confirm").click();

console.log(JSON.stringify({{
  wipText,
  ideasText,
  planningText,
  buildingText,
  parkedText,
  hasSurface,
  hasValidityCard,
  unverifiedRows,
  testTextHasCmd: testText.includes("pytest tests/unit/test_board_ui.py -v"),
  iframesBeforeOpen,
  iframesAfterOpenCount: iframesAfterOpen.length,
  iframeSandbox,
  iframeSrc,
  downgradeOpen,
  fetchCalls,
}}));
"""
    )
    res = _run_node_module_test(script)
    assert "LOCALPlan 1/1 · Build 0/1" in res["wipText"]
    assert "CLOUDPlan 0/3 · Build 1/3 · Verify 1/3" in res["wipText"]
    assert "<script>xss</script>" in res["ideasText"]
    assert "PRIVATE" in res["ideasText"]
    assert "Needs Plan OK" in res["planningText"]
    assert "NON-PRIVATE" in res["buildingText"]
    assert "Parked task" in res["parkedText"]
    assert res["hasSurface"] is True
    assert res["hasValidityCard"] is True
    assert res["unverifiedRows"] == 1
    assert res["testTextHasCmd"] is True
    assert res["iframesBeforeOpen"] == 0
    assert res["iframesAfterOpenCount"] == 1
    assert res["iframeSandbox"] == "allow-scripts"
    assert "allow-same-origin" not in res["iframeSandbox"]
    assert res["iframeSrc"] == f"/ui/board/cards/{card['id']}/evidence/{pack['id']}/diff.html"
    assert res["downgradeOpen"] is True

    rc_call = next(c for c in res["fetchCalls"] if c["url"].endswith("/request-changes"))
    assert rc_call["body"] == {
        "kind": "extend",
        "feedback": "Add structured audit metric",
        "skip_replan": True,
    }
    scope_call = next(c for c in res["fetchCalls"] if c["url"].endswith("/privacy-scope"))
    assert scope_call["body"]["privacy_scope"] == "non_private"
    assert scope_call["body"]["confirm_downgrade"] is True
    assert scope_call["body"]["stage_routes"]["ship"]["lane"] == "LOCAL"
