"""Comprehensive unit tests for Phase 9 M1 Control Plane WebUI (:22085/ui)."""

from __future__ import annotations

import json
import re
import subprocess
from typing import Any, cast

from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.config import GatewayConfig
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.routing import PrincipalRoutingEngine
from mypai.gateway.ui_assets import ASSETS_DIR
from tests.unit.gateway_stubs import StubChatController

JS_DIR = ASSETS_DIR / "js"


class _FakeChannel:
    name = "signal"
    sse_connected = True


class _FakeApprovals:
    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return []

    async def list_approvals(self) -> list[dict[str, Any]]:
        return []


class _FakeInforms:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = [
            {
                "id": "IN-019b0000-0000-7000-8000-00000000aa01",
                "tier": "info",
                "title": "Unread 1",
                "body": "Needs attention",
                "source": "worker",
                "delivery_status": "delivered",
                "read_at": None,
                "created_at": "2026-12-17T20:00:00Z",
            },
            {
                "id": "IN-019b0000-0000-7000-8000-00000000bb02",
                "tier": "work_complete",
                "title": "Unread 2",
                "body": "Job finished",
                "source": "workflow:daily-digest",
                "delivery_status": "delivered",
                "read_at": None,
                "created_at": "2026-12-17T20:05:00Z",
            },
            {
                "id": "IN-019b0000-0000-7000-8000-00000000cc03",
                "tier": "info",
                "title": "Already Read",
                "body": "Old news",
                "source": "worker",
                "delivery_status": "delivered",
                "read_at": "2026-12-17T19:00:00Z",
                "read_channel": "ui",
                "created_at": "2026-12-17T18:55:00Z",
            },
        ]

    async def list_informs(self, *, limit: int = 50) -> list[dict[str, Any]]:
        return self.items[:limit]

    async def is_work_complete_enabled(self) -> bool:
        return True

    async def mark_read(
        self, inform_id: str, *, read_channel: str, actor: str
    ) -> dict[str, Any] | None:
        for item in self.items:
            if item["id"] == inform_id:
                item["read_at"] = "2026-12-17T20:10:00Z"
                item["read_channel"] = read_channel
                return item
        return None


class _FakeDb:
    async def ping(self) -> bool:
        return True

    async def fetch_recent_gateway_events(self, *, limit: int = 30) -> list[dict[str, Any]]:
        return [
            {
                "id": 1,
                "event_kind": "inform_created",
                "channel": "desktop",
                "source": "worker",
                "summary": "Delivered Unread 1",
                "created_at": "2026-12-17T20:00:01Z",
            }
        ]


def _make_client(informs: _FakeInforms | None = None) -> TestClient:
    cfg = GatewayConfig(bearer_token="secret-bearer", ui_password="ui-secret-password")
    pres = PrincipalPresenceState(cfg.presence)
    routing = PrincipalRoutingEngine(
        cfg, None, cast(Any, _FakeChannel()), cast(Any, _FakeApprovals()), None, pres
    )
    app = create_http_app(
        config=cfg,
        db=cast(Any, _FakeDb()),
        channel=cast(Any, _FakeChannel()),
        approvals=cast(Any, _FakeApprovals()),
        informs=cast(Any, informs or _FakeInforms()),
        chat=StubChatController(),
        presence=pres,
        routing=routing,
        probe_external_overview=False,
    )
    client = TestClient(app)
    r_login = client.post("/ui/login", json={"username": "mypai", "password": "ui-secret-password"})
    assert r_login.status_code == 200
    return client


def _run_node_module_test(script: str) -> dict[str, Any]:
    """Execute a Node ESM test script with a lightweight DOM harness and return JSON output."""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, (
        f"Node test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    return cast(dict[str, Any], json.loads(proc.stdout.strip()))


_DOM_HARNESS_JS = r"""
class MockNode {
  constructor(tag) {
    this.tagName = String(tag || "div").toUpperCase();
    this.children = [];
    this.attrs = Object.create(null);
    this.listeners = Object.create(null);
    this.dataset = Object.create(null);
    this.style = {};
    this._text = "";
    this.className = "";
    this.id = "";
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.tabIndex = 0;
    this.parentNode = null;
  }
  get childNodes() { return this.children; }
  get firstChild() { return this.children[0] || null; }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this.children.map((c) => c.textContent).join("");
  }
  set textContent(v) {
    this.children = [];
    this._text = v === null || v === undefined ? "" : String(v);
  }
  appendChild(ch) {
    if (!ch) return ch;
    ch.parentNode = this;
    this.children.push(ch);
    return ch;
  }
  insertBefore(ch, ref) {
    if (!ch) return ch;
    ch.parentNode = this;
    const idx = ref ? this.children.indexOf(ref) : -1;
    if (idx === -1) this.children.push(ch);
    else this.children.splice(idx, 0, ch);
    return ch;
  }
  remove() {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx !== -1) this.parentNode.children.splice(idx, 1);
    this.parentNode = null;
  }
  replaceChildren(...nodes) {
    this.children = [];
    this._text = "";
    for (const n of nodes) {
      if (!n) continue;
      if (n.isFragment) {
        for (const fn of n.children) this.appendChild(fn);
      } else {
        this.appendChild(n);
      }
    }
  }
  setAttribute(k, v) {
    const key = String(k);
    const val = String(v);
    this.attrs[key] = val;
    if (key === "id") this.id = val;
    if (key === "class") this.className = val;
    if (key === "hidden") this.hidden = true;
    if (key === "disabled") this.disabled = true;
    if (key.startsWith("data-")) {
      const camel = key.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      this.dataset[camel] = val;
    }
  }
  getAttribute(k) {
    if (k === "id") return this.id || null;
    if (k === "class") return this.className || null;
    return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null;
  }
  removeAttribute(k) {
    delete this.attrs[k];
    if (k === "hidden") this.hidden = false;
    if (k === "disabled") this.disabled = false;
  }
  addEventListener(type, fn) {
    const key = String(type).toLowerCase();
    if (!this.listeners[key]) this.listeners[key] = [];
    this.listeners[key].push(fn);
  }
  dispatchEvent(ev) {
    const list = this.listeners[String(ev.type || "").toLowerCase()] || [];
    for (const fn of list) fn(ev);
    return true;
  }
  click() {
    this.dispatchEvent({ type: "click", target: this, preventDefault() {} });
  }
  focus() { document.activeElement = this; }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    const out = [];
    const walk = (n) => {
      for (const ch of n.children) {
        if (matchesSel(ch, sel)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
}

function matchesSel(node, sel) {
  if (!node || !node.tagName) return false;
  if (sel.startsWith("#")) return node.id === sel.slice(1);
  if (sel.startsWith(".")) return String(node.className || "").split(/\s+/).includes(sel.slice(1));
  const attrMatch = sel.match(/^\[([^=\]]+)(?:="([^"]*)")?\]$/);
  if (attrMatch) {
    const actual = node.getAttribute(attrMatch[1]);
    return attrMatch[2] !== undefined ? actual === attrMatch[2] : actual !== null;
  }
  return node.tagName.toLowerCase() === sel.toLowerCase();
}

function makeEl(tag, attrs, ...children) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "className") node.className = v;
      else if (k === "text") node.textContent = String(v);
      else if (k === "hidden") node.hidden = Boolean(v);
      else if (k === "disabled") node.disabled = Boolean(v);
      else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2).toLowerCase(), v);
      else node.setAttribute(k, v === true ? "" : String(v));
    }
  }
  for (const ch of children) {
    if (ch === null || ch === undefined || ch === false) continue;
    if (typeof ch === "string" || typeof ch === "number") node.appendChild(document.createTextNode(String(ch)));
    else node.appendChild(ch);
  }
  return node;
}

const byId = new Map();
function registerTree(root) {
  if (root.id) byId.set(root.id, root);
  for (const ch of root.children) registerTree(ch);
}

globalThis.window = {
  location: { hash: "", href: "/ui" },
  addEventListener() {},
  dispatchEvent() { return true; },
};
globalThis.CustomEvent = class CustomEvent {
  constructor(type, init = {}) { this.type = type; this.detail = init.detail; }
};
globalThis.MutationObserver = class MutationObserver {
  constructor(cb) { this.cb = cb; }
  observe() {}
};
globalThis.document = {
  activeElement: null,
  visibilityState: "visible",
  createElement: (tag) => new MockNode(tag),
  createTextNode: (txt) => {
    const n = new MockNode("#text");
    n._text = String(txt ?? "");
    return n;
  },
  createDocumentFragment: () => {
    const f = new MockNode("#fragment");
    f.isFragment = true;
    return f;
  },
  getElementById: (id) => byId.get(id) || null,
  querySelector: (sel) => document.documentElement.querySelector(sel),
  querySelectorAll: (sel) => document.documentElement.querySelectorAll(sel),
  documentElement: new MockNode("html"),
};
"""


def test_phase9_ui_shell_header_tabs_and_clean_break() -> None:
    """Verify Phase 9 M1 header chrome, canonical tab order, News drawer, Sessions controls, and clean break."""
    client = _make_client()
    r_ui = client.get("/ui")
    assert r_ui.status_code == 200
    html = r_ui.text

    # 1. Header cleanup: autopoll & manual refresh removed; compact controls present
    assert "autopoll-select" not in html
    assert "refresh-btn" not in html
    assert 'id="presence-btn"' in html
    assert 'id="last-event"' in html
    assert 'id="theme-icon"' in html
    assert 'id="theme-select"' in html
    assert 'id="logout-btn"' in html

    # 2. Canonical tab order: News (default) -> Work Items -> Triage -> Chat -> Sessions -> Processes -> Inference
    tab_ids = re.findall(r'role="tab"\s+id="(tab-[^"]+)"', html)
    assert tab_ids == [
        "tab-news",
        "tab-board",
        "tab-triage",
        "tab-chat",
        "tab-sessions",
        "tab-processes",
        "tab-inference",
    ]
    assert "Work Items" in html
    assert "Triage" in html
    assert 'id="triage-board-container"' in html
    assert "Gateway :22085" not in client.get("/ui/assets/js/app.js").text
    assert 'id="tab-news" aria-selected="true" data-panel="panel-news"' in html
    assert 'id="badge-news"' in html
    assert 'id="badge-triage"' in html
    assert 'id="badge-chat"' in html
    assert (
        '<section id="panel-news" role="tabpanel" aria-labelledby="tab-news" tabindex="0">' in html
    )
    assert (
        '<section id="panel-triage" role="tabpanel" aria-labelledby="tab-triage" hidden="until-found">'
        in html
    )

    # 3. Clean-break purge: zero old activity/autopoll identifiers
    assert "tab-activity" not in html
    assert "panel-activity" not in html
    assert "activity-search" not in html

    # 4. News panel controls + collapsed-by-default audit drawer
    assert 'id="informs-filter-unread"' in html
    assert 'id="informs-filter-all"' in html
    assert 'id="mark-all-read-btn"' in html
    assert 'id="news-search"' in html
    assert 'id="audit-events-count"' in html
    drawer_match = re.search(r'<details\b([^>]*)class="card audit-drawer"([^>]*)>', html)
    assert drawer_match is not None
    assert "open" not in (drawer_match.group(1) + drawer_match.group(2))

    # 5. Sessions panel filter pills + Flat/Call-Tree toggle
    assert 'id="telemetry-filter-all"' in html
    assert 'id="telemetry-filter-rpc"' in html
    assert 'id="telemetry-filter-oneoffs"' in html
    assert 'id="telemetry-view-flat"' in html
    assert 'id="telemetry-view-tree"' in html
    assert 'id="telemetry-flat-wrap"' in html
    assert 'id="telemetry-tree-wrap"' in html

    # 6. JS assets: clean-break + SSE telemetry listener + zero HTML injection sinks
    r_app = client.get("/ui/assets/js/app.js")
    r_sse = client.get("/ui/assets/js/sse.js")
    assert r_app.status_code == 200 and r_sse.status_code == 200
    for dead_sym in (
        "autoPollTimer",
        "configureAutoPoll",
        "autopoll-select",
        "refresh-btn",
        "tab-activity",
        "panel-activity",
        "#activity",
    ):
        assert dead_sym not in r_app.text
    assert '"telemetry"' in r_sse.text

    for path in sorted(ASSETS_DIR.rglob("*")):
        if path.suffix in {".js", ".html"}:
            txt = path.read_text(encoding="utf-8")
            assert "innerHTML" not in txt, f"innerHTML found in {path}"
            assert "outerHTML" not in txt, f"outerHTML found in {path}"
            assert "insertAdjacentHTML" not in txt, f"insertAdjacentHTML found in {path}"
            assert "document.write" not in txt, f"document.write found in {path}"


def test_phase9_ui_js_syntax() -> None:
    """All gateway UI JavaScript modules must pass `node --check`."""
    js_files = sorted(str(p) for p in JS_DIR.glob("*.js"))
    assert js_files
    proc = subprocess.run(
        ["node", "--check", *js_files], capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, f"node --check failed:\n{proc.stderr}"


def test_news_unread_filter_mark_all_read_and_xss() -> None:
    """Verify News Unread|All filtering, audit drawer counter, search filter, and XSS escaping."""
    activity_js_url = (JS_DIR / "activity.js").resolve().as_uri()
    script = (
        _DOM_HARNESS_JS
        + f"""
const {{ renderNews }} = await import({json.dumps(activity_js_url)});
for (const id of [
  "informs-filter-unread",
  "informs-filter-all",
  "mark-all-read-btn",
  "work-complete-toggle-btn",
  "informs-container",
  "audit-events-count",
  "news-search",
  "events-tbody",
]) {{
  const n = document.createElement(id.endsWith("tbody") ? "tbody" : (id === "news-search" ? "input" : "div"));
  n.setAttribute("id", id);
  document.documentElement.appendChild(n);
  registerTree(n);
}}

const state = {{
  work_complete_enabled: true,
  informs: [
    {{
      id: "IN-019b0000-0000-7000-8000-000000001111",
      tier: "alert",
      title: "<script>alert('xss-title')</script>",
      body: "<img src=x onerror=alert(1)>",
      source: "worker",
      delivery_status: "delivered",
      read_at: null,
      created_at: "2026-12-17T20:00:00Z",
    }},
    {{
      id: "IN-019b0000-0000-7000-8000-000000002222",
      tier: "info",
      title: "Read Item",
      body: "Already seen",
      source: "worker",
      delivery_status: "delivered",
      read_at: "2026-12-17T19:00:00Z",
      read_channel: "ui",
      created_at: "2026-12-17T18:55:00Z",
    }},
    {{
      id: "IN-019b0000-0000-7000-8000-000000003333",
      tier: "work_complete",
      title: "Suppressed Item",
      body: "Should not count unread",
      source: "worker",
      delivery_status: "suppressed",
      read_at: null,
      created_at: "2026-12-17T18:50:00Z",
    }},
  ],
  events: [
    {{ event_kind: "inform_created", channel: "desktop", source: "worker", summary: "First <script>evt</script>", created_at: "2026-12-17T20:00:00Z" }},
    {{ event_kind: "approval_resolved", channel: "signal", source: "dagu", summary: "Approved deploy", created_at: "2026-12-17T19:55:00Z" }},
  ],
}};

renderNews({{
  state,
  el: makeEl,
  fmtTime: (x) => String(x || ""),
  postAction: async () => ({{ ok: true }}),
  showToast: () => {{}},
  loadOverview: () => {{}},
  informsFilter: "unread",
}});

const unreadCards = document.getElementById("informs-container").children.length;
const unreadText = document.getElementById("informs-container").textContent;
const auditCount = document.getElementById("audit-events-count").textContent;
const markAllDisabledWithUnread = document.getElementById("mark-all-read-btn").disabled;

renderNews({{
  state,
  el: makeEl,
  fmtTime: (x) => String(x || ""),
  postAction: async () => ({{ ok: true }}),
  showToast: () => {{}},
  loadOverview: () => {{}},
  informsFilter: "all",
}});
const allCards = document.getElementById("informs-container").children.length;

document.getElementById("news-search").value = "signal";
renderNews({{
  state: {{ ...state, informs: [] }},
  el: makeEl,
  fmtTime: (x) => String(x || ""),
  postAction: async () => ({{ ok: true }}),
  showToast: () => {{}},
  loadOverview: () => {{}},
  informsFilter: "unread",
}});
const filteredEventsCount = document.getElementById("events-tbody").children.length;
const filteredEventText = document.getElementById("events-tbody").textContent;
const markAllDisabledEmpty = document.getElementById("mark-all-read-btn").disabled;

console.log(JSON.stringify({{
  unreadCards,
  unreadText,
  auditCount,
  markAllDisabledWithUnread,
  allCards,
  filteredEventsCount,
  filteredEventText,
  markAllDisabledEmpty,
}}));
"""
    )
    res = _run_node_module_test(script)
    assert res["unreadCards"] == 1
    assert "<script>alert('xss-title')</script>" in res["unreadText"]
    assert "Read Item" not in res["unreadText"]
    assert res["auditCount"] == "2"
    assert res["markAllDisabledWithUnread"] is False
    assert res["allCards"] == 3
    assert res["filteredEventsCount"] == 1
    assert "Approved deploy" in res["filteredEventText"]
    assert res["markAllDisabledEmpty"] is True


def test_sessions_flat_and_call_tree_views_and_session_filter() -> None:
    """Verify Sessions RPC|One-Offs filter, Flat|Call Tree views, parent_call_id trees, and cycle safety."""
    sessions_js_url = (JS_DIR / "sessions.js").resolve().as_uri()
    script = (
        _DOM_HARNESS_JS
        + f"""
const {{ renderSessionsAndTelemetry }} = await import({json.dumps(sessions_js_url)});
for (const id of [
  "sessions-tbody",
  "clear-session-filter",
  "telemetry-heading",
  "telemetry-filter-all",
  "telemetry-filter-rpc",
  "telemetry-filter-oneoffs",
  "telemetry-view-flat",
  "telemetry-view-tree",
  "telemetry-flat-wrap",
  "telemetry-tree-wrap",
  "telemetry-tbody",
]) {{
  const tag = id.endsWith("tbody") ? "tbody" : (id.includes("filter-") || id.includes("view-") ? "button" : "div");
  const n = document.createElement(tag);
  n.setAttribute("id", id);
  document.documentElement.appendChild(n);
  registerTree(n);
}}

const state = {{
  agents: [
    {{
      id: "session:principal-chat",
      title: "Principal Chat",
      session_id: "sess-chat-1",
      type: "headless-harness",
      llm: "local",
      status: "active",
      pid: 1234,
      peers_role: "admin",
      turn_count: 5,
      idle_remaining_s: 120,
      cwd: "/tmp",
    }},
  ],
  telemetry: [
    {{
      session: "principal-chat",
      session_id: "sess-chat-1",
      turn_id: 5,
      status: "completed",
      duration_ms: 1500,
      uncached_tokens: 400,
      output_tokens: 90,
      tool_calls: 2,
      started_at: "2026-12-17T20:00:00Z",
    }},
  ],
  oneoffs: [
    {{
      call_id: "CL-019b0000-0000-7000-8000-00000000aa01",
      short_id: "CL-aa01",
      parent_call_id: null,
      source: "workflow:daily-digest",
      caller_type: "workflow",
      client_id: "dagu",
      lane: "local",
      runner: "llm-call",
      model: "qwen3-coder",
      session_id: "workflow:daily-digest:run1",
      status: "done",
      input_tokens: 1200,
      cached_input_tokens: 800,
      output_tokens: 250,
      duration_ms: 2100,
      error_summary: null,
      started_at: "2026-12-17T20:01:00Z",
    }},
    {{
      call_id: "CL-019b0000-0000-7000-8000-00000000bb02",
      short_id: "CL-bb02",
      parent_call_id: "CL-019b0000-0000-7000-8000-00000000aa01",
      source: "workflow:daily-digest/sub",
      caller_type: "workflow",
      client_id: "dagu",
      lane: "cloud",
      runner: "agy-call",
      model: "gemini-pro",
      session_id: "workflow:daily-digest:run1",
      status: "running",
      input_tokens: 500,
      output_tokens: 0,
      duration_ms: null,
      error_summary: null,
      started_at: "2026-12-17T20:02:00Z",
    }},
    {{
      call_id: "CL-019b0000-0000-7000-8000-00000000cc03",
      short_id: "CL-cc03",
      parent_call_id: "CL-missing-parent",
      source: "cli:<script>bad</script>",
      runner: "codex-shim",
      model: "local-main",
      session_id: "sess-chat-1",
      status: "error",
      input_tokens: 300,
      output_tokens: 10,
      duration_ms: 900,
      error_summary: "Timeout <script>err</script>",
      started_at: "2026-12-17T20:03:00Z",
    }},
  ],
}};

let selectedFilter = null;
const render = (telemetryFilter, telemetryView) => renderSessionsAndTelemetry({{
  state,
  el: makeEl,
  fmtTime: (x) => String(x || ""),
  fmtDur: (s) => (s === null || s === undefined ? "—" : Math.round(s) + "s"),
  getSelectedSessionFilter: () => selectedFilter,
  onSelectSessionFilter: (next) => {{ selectedFilter = next; }},
  telemetryFilter,
  telemetryView,
}});

// 1. Flat All (1 RPC + 3 oneoffs = 4 rows)
render("all", "flat");
const flatAllCount = document.getElementById("telemetry-tbody").children.length;
const flatHidden = document.getElementById("telemetry-flat-wrap").hidden;
const treeHiddenInFlat = document.getElementById("telemetry-tree-wrap").hidden;
const flatText = document.getElementById("telemetry-tbody").textContent;

// 2. Flat RPC only
render("rpc", "flat");
const flatRpcCount = document.getElementById("telemetry-tbody").children.length;

// 3. Flat One-Offs only
render("oneoffs", "flat");
const flatOneOffCount = document.getElementById("telemetry-tbody").children.length;

// 4. Call Tree All: CL-aa01 has child CL-bb02; CL-cc03 (missing parent) + RPC #5 are roots -> 3 root branches
render("all", "tree");
const treeWrap = document.getElementById("telemetry-tree-wrap");
const treeRootBranches = treeWrap.children.length;
const treeHiddenInTree = treeWrap.hidden;
const toggleBtns = treeWrap.querySelectorAll(".tree-toggle");
const childBoxes = treeWrap.querySelectorAll(".call-tree-children");
const runningBadges = treeWrap.querySelectorAll(".status-running");

// Toggle collapse on parent branch
toggleBtns[0].click();
const collapsedAfterClick = childBoxes[0].hidden;
const expandedAttrAfterClick = toggleBtns[0].getAttribute("aria-expanded");

// 5. Session click filter (filters to sess-chat-1: RPC #5 + CL-cc03)
document.getElementById("sessions-tbody").children[0].click();
render("all", "flat");
const sessionFilteredCount = document.getElementById("telemetry-tbody").children.length;

console.log(JSON.stringify({{
  flatAllCount,
  flatHidden,
  treeHiddenInFlat,
  flatText,
  flatRpcCount,
  flatOneOffCount,
  treeRootBranches,
  treeHiddenInTree,
  toggleBtnCount: toggleBtns.length,
  runningBadgeCount: runningBadges.length,
  collapsedAfterClick,
  expandedAttrAfterClick,
  selectedFilter,
  sessionFilteredCount,
}}));
"""
    )
    res = _run_node_module_test(script)
    assert res["flatAllCount"] == 4
    assert res["flatHidden"] is False
    assert res["treeHiddenInFlat"] is True
    assert "CL-aa01" in res["flatText"]
    assert "Timeout <script>err</script>" in res["flatText"]
    assert res["flatRpcCount"] == 1
    assert res["flatOneOffCount"] == 3
    assert res["treeRootBranches"] == 3
    assert res["treeHiddenInTree"] is False
    assert res["toggleBtnCount"] == 1
    assert res["runningBadgeCount"] == 1
    assert res["collapsedAfterClick"] is True
    assert res["expandedAttrAfterClick"] == "false"
    assert res["selectedFilter"] == "sess-chat-1"
    assert res["sessionFilteredCount"] == 2


def test_ui_mark_all_read_actions_endpoint() -> None:
    """Verify Mark All Read flow against POST /ui/actions (mark_inform_read + X-UI-CSRF)."""
    informs = _FakeInforms()
    client = _make_client(informs=informs)

    ov_before = client.get("/ui/overview").json()
    assert ov_before["status_summary"]["unread_informs"] == 2
    csrf_match = re.search(
        r'<script id="mypai-ui-config" type="application/json">([^<]+)</script>',
        client.get("/ui").text,
    )
    assert csrf_match is not None
    csrf = json.loads(csrf_match.group(1))["csrfToken"]

    unread_ids = [inf["id"] for inf in ov_before["informs"] if not inf.get("read_at")]
    assert len(unread_ids) == 2

    # CSRF header required (even with same-origin)
    assert (
        client.post(
            "/ui/actions",
            headers={"Origin": "http://testserver"},
            json={"action": "mark_inform_read", "inform_id": unread_ids[0]},
        ).status_code
        == 403
    )

    for inf_id in unread_ids:
        r = client.post(
            "/ui/actions",
            headers={"X-UI-CSRF": csrf, "Origin": "http://testserver"},
            json={"action": "mark_inform_read", "inform_id": inf_id},
        )
        assert r.status_code == 200
        assert r.json()["ok"] is True

    ov_after = client.get("/ui/overview").json()
    assert ov_after["status_summary"]["unread_informs"] == 0


def test_call_tree_cycle_guard_and_chat_badge_preservation() -> None:
    """Verify cycle safety in Call Tree and turn-count preservation on #badge-chat."""
    sessions_js_url = (JS_DIR / "sessions.js").resolve().as_uri()
    chat_js_url = (JS_DIR / "chat.js").resolve().as_uri()
    script = (
        _DOM_HARNESS_JS
        + f"""
const {{ renderSessionsAndTelemetry }} = await import({json.dumps(sessions_js_url)});
const {{ initChat }} = await import({json.dumps(chat_js_url)});

for (const id of [
  "sessions-tbody",
  "clear-session-filter",
  "telemetry-heading",
  "telemetry-filter-all",
  "telemetry-filter-rpc",
  "telemetry-filter-oneoffs",
  "telemetry-view-flat",
  "telemetry-view-tree",
  "telemetry-flat-wrap",
  "telemetry-tree-wrap",
  "telemetry-tbody",
  "chat-messages",
  "chat-load-more-btn",
  "chat-stream-status",
  "chat-reply-banner",
  "chat-pending-attachments",
  "chat-form",
  "chat-file-input",
  "chat-input",
  "chat-mode-select",
  "chat-send-btn",
  "tab-chat",
  "badge-chat",
]) {{
  const n = document.createElement(id.endsWith("tbody") ? "tbody" : "div");
  n.setAttribute("id", id);
  document.documentElement.appendChild(n);
  registerTree(n);
}}

// Self-referential / cyclic parent_call_id must not hang Call Tree rendering
const cyclicState = {{
  agents: [],
  telemetry: [],
  oneoffs: [
    {{ call_id: "CL-a", short_id: "CL-a", parent_call_id: "CL-b", source: "s1", runner: "llm-call", model: "m", status: "done", started_at: "2026-12-17T20:00:00Z" }},
    {{ call_id: "CL-b", short_id: "CL-b", parent_call_id: "CL-a", source: "s2", runner: "llm-call", model: "m", status: "done", started_at: "2026-12-17T20:01:00Z" }},
  ],
}};
renderSessionsAndTelemetry({{
  state: cyclicState,
  el: makeEl,
  fmtTime: (x) => String(x || ""),
  fmtDur: () => "1s",
  getSelectedSessionFilter: () => null,
  onSelectSessionFilter: () => {{}},
  telemetryFilter: "all",
  telemetryView: "tree",
}});
const cyclicRendered = document.getElementById("telemetry-tree-wrap").children.length;

// Chat badge preserves turn count when chat_turn_done arrives while hidden
const tabChat = document.getElementById("tab-chat");
const badgeChat = document.getElementById("badge-chat");
tabChat.setAttribute("aria-selected", "false");
badgeChat.textContent = "14";

let observerCb = null;
globalThis.MutationObserver = class MutationObserver {{
  constructor(cb) {{ observerCb = cb; }}
  observe() {{}}
}};

const chatCtrl = initChat({{
  el: makeEl,
  fmtTime: (x) => String(x || ""),
  csrfToken: "tok",
  showToast: () => {{}},
  activateChatTab: () => {{}},
}});
chatCtrl.handleChatEvent({{
  type: "chat_turn_done",
  turn_id: 15,
  source_channel: "ui",
  reply: "Done",
  ts: "2026-12-17T20:02:00Z",
}});
const badgeTextWhileHidden = badgeChat.textContent;
const badgeClassWhileHidden = badgeChat.className;

tabChat.setAttribute("aria-selected", "true");
if (observerCb) observerCb();
const badgeTextAfterSelect = badgeChat.textContent;
const badgeClassAfterSelect = badgeChat.className;

console.log(JSON.stringify({{
  cyclicRendered,
  badgeTextWhileHidden,
  badgeClassWhileHidden,
  badgeTextAfterSelect,
  badgeClassAfterSelect,
}}));
"""
    )
    res = _run_node_module_test(script)
    assert res["cyclicRendered"] == 1  # disconnected cycle promoted safely without infinite loop
    assert res["badgeTextWhileHidden"] == "15"
    assert res["badgeClassWhileHidden"] == "tab-badge alert"
    assert res["badgeTextAfterSelect"] == "15"
    assert res["badgeClassAfterSelect"] == "tab-badge"
