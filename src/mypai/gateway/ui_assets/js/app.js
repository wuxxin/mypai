import { connectSse } from "./sse.js";
import { renderApprovalsAndHistory } from "./requests.js";
import { renderSessionsAndTelemetry } from "./sessions.js";
import { renderNews, resetInformExpandOverrides } from "./activity.js";
import { renderProcesses, renderInference } from "./host.js";
import { initChat } from "./chat.js";
import { initBoard } from "./board.js";

const uiCfgNode = document.getElementById("mypai-ui-config");
const uiCfg = uiCfgNode ? JSON.parse(uiCfgNode.textContent || "{}") : {};
const CSRF_TOKEN = uiCfg.csrfToken || "";
const DAGU_PROXY_PATH = uiCfg.daguProxyPath || "/dagu";

let state = null;
let activeTabId = "tab-news";
let selectedSessionFilter = null;
let informsFilter = "unread";
let informsCollapsed = false;
try {
  informsCollapsed = localStorage.getItem("mypai-news-collapsed") === "1";
} catch (e) {}
let telemetryFilter = "all";
let telemetryView = "flat";
let refreshTimer = null;
let inFlight = false;
let hostSnapshotLoaded = false;
let chatInitialLoaded = false;
let chatCtrl = null;
let boardCtrl = null;
let lastActivityIso = null;
let lastActivityTopic = null;

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "className") node.className = v;
      else if (k === "text") node.textContent = String(v);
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

function showToast(msg, isError) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.style.borderColor = isError ? "var(--bad)" : "var(--border)";
  t.hidden = false;
  clearTimeout(t._hideTimer);
  t._hideTimer = setTimeout(() => { t.hidden = true; }, 4000);
}

function fmtTime(iso) {
  if (!iso) return "—";
  try {
    const d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  } catch (e) {
    return String(iso);
  }
}

function fmtActivity(iso) {
  if (!iso) return "";
  try {
    const d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    const diffSec = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000));
    if (diffSec < 60) return "just now";
    if (diffSec < 3600) return Math.floor(diffSec / 60) + "m ago";
    if (diffSec < 86400) return Math.floor(diffSec / 3600) + "h ago";
    return Math.floor(diffSec / 86400) + "d ago";
  } catch (e) {
    return String(iso);
  }
}

function updateLastActivityLabel() {
  const elNode = document.getElementById("last-event");
  if (!elNode) return;
  if (!lastActivityIso) {
    elNode.textContent = "";
    return;
  }
  elNode.textContent = "Last seen: " + fmtActivity(lastActivityIso);
  const topicSuffix = lastActivityTopic ? (" (" + lastActivityTopic + ")") : "";
  elNode.title = "Last activity" + topicSuffix + ": " + fmtTime(lastActivityIso);
}
setInterval(updateLastActivityLabel, 30000);

function fmtDur(secs) {
  if (secs === null || secs === undefined) return "—";
  const s = Math.max(0, Math.round(Number(secs)));
  if (s < 60) return s + "s";
  if (s < 3600) return Math.floor(s / 60) + "m " + (s % 60) + "s";
  return Math.floor(s / 3600) + "h " + Math.floor((s % 3600) / 60) + "m";
}

// SSE topics rebuild the approval/ask cards, so a typed note must survive a render:
// text is kept per stable control id, and focus plus caret position are restored after it.
const inputValues = new Map();

function trackedInput(tag, id, attrs) {
  const node = el(tag, Object.assign({ id }, attrs));
  if (inputValues.has(id)) node.value = inputValues.get(id);
  node.addEventListener("input", () => inputValues.set(id, node.value));
  return node;
}

function captureFocus() {
  const a = document.activeElement;
  if (!a || !a.id) return null;
  const tag = String(a.tagName).toUpperCase();
  if (tag !== "INPUT" && tag !== "TEXTAREA" && tag !== "SELECT") return null;
  let start = null;
  let end = null;
  try {
    start = a.selectionStart;
    end = a.selectionEnd;
  } catch (e) {}
  return { id: a.id, start: start, end: end };
}

function restoreFocus(spot) {
  if (!spot) return;
  const node = document.getElementById(spot.id);
  if (!node || node === document.activeElement) return;
  node.focus({ preventScroll: true });
  if (spot.start !== null && spot.end !== null) {
    try { node.setSelectionRange(spot.start, spot.end); } catch (e) {}
  }
}

// Theme management (Modern Web Guidance: <meta name="color-scheme"> + storage sync)
const themeSelect = document.getElementById("theme-select");
const themeIcon = document.getElementById("theme-icon");
const THEME_ICONS = {
  light: "☀",
  dark: "🌙",
  system: "◐",
};

function applyTheme(val) {
  const meta = document.querySelector('meta[name="color-scheme"]');
  const mode = (val === "light" || val === "dark") ? val : "system";
  if (meta) {
    meta.content = mode === "system" ? "light dark" : mode;
  }
  if (themeSelect) {
    themeSelect.value = mode;
  }
  if (themeIcon) {
    themeIcon.textContent = THEME_ICONS[mode] || THEME_ICONS.system;
  }
}
try {
  applyTheme(localStorage.getItem("mypai-color-scheme") || "system");
} catch (e) {}
themeSelect.addEventListener("change", () => {
  const v = themeSelect.value;
  try {
    if (v === "system") localStorage.removeItem("mypai-color-scheme");
    else localStorage.setItem("mypai-color-scheme", v);
  } catch (e) {}
  applyTheme(v);
});
window.addEventListener("storage", (ev) => {
  if (ev.key === "mypai-color-scheme") applyTheme(ev.newValue || "system");
});

// Accessible Tabs with keyboard navigation and hidden="until-found"
const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
const panels = Array.from(document.querySelectorAll('[role="tabpanel"]'));

function activateTab(tab, focusTab) {
  activeTabId = tab.id;
  for (const t of tabs) {
    const selected = t === tab;
    t.setAttribute("aria-selected", selected ? "true" : "false");
    t.tabIndex = selected ? 0 : -1;
  }
  for (const p of panels) {
    const show = p.id === tab.dataset.panel;
    if (show) {
      p.removeAttribute("hidden");
      p.tabIndex = 0;
    } else {
      p.setAttribute("hidden", "until-found");
      p.removeAttribute("tabindex");
    }
  }
  if (focusTab) tab.focus();
  if ((tab.id === "tab-processes" || tab.id === "tab-inference") && !hostSnapshotLoaded) {
    loadOverview(true);
  }
  if (tab.id === "tab-chat" && chatCtrl && !chatInitialLoaded) {
    chatInitialLoaded = true;
    chatCtrl.loadTurns();
  }
}

for (const tab of tabs) {
  tab.addEventListener("click", () => activateTab(tab, false));
  tab.addEventListener("keydown", (ev) => {
    const idx = tabs.indexOf(tab);
    if (ev.key === "ArrowRight") { ev.preventDefault(); activateTab(tabs[(idx + 1) % tabs.length], true); }
    else if (ev.key === "ArrowLeft") { ev.preventDefault(); activateTab(tabs[(idx - 1 + tabs.length) % tabs.length], true); }
    else if (ev.key === "Home") { ev.preventDefault(); activateTab(tabs[0], true); }
    else if (ev.key === "End") { ev.preventDefault(); activateTab(tabs[tabs.length - 1], true); }
  });
}
for (const panel of panels) {
  panel.addEventListener("beforematch", () => {
    const tab = tabs.find((t) => t.dataset.panel === panel.id);
    if (tab) activateTab(tab, false);
  });
}

// Authenticated CSRF-protected mutation helper
async function postAction(payload, endpoint) {
  const url = endpoint || "/ui/actions";
  const resp = await fetch(url, {
    method: "POST",
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/json",
      "X-UI-CSRF": CSRF_TOKEN,
    },
    body: JSON.stringify(payload || {}),
  });
  if (resp.status === 401) {
    window.location.href = "/ui/login";
    return null;
  }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    showToast(data.error || ("Action failed (HTTP " + resp.status + ")"), true);
    return null;
  }
  return data;
}

async function loadOverview(includeHost) {
  if (inFlight) return;
  inFlight = true;
  const wantHost = includeHost === true || activeTabId === "tab-processes" || activeTabId === "tab-inference";
  try {
    const resp = await fetch("/ui/overview?include_host=" + (wantHost ? "1" : "0"), {
      credentials: "same-origin",
      cache: "no-store",
    });
    if (resp.status === 401) {
      window.location.href = "/ui/login";
      return;
    }
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const next = await resp.json();
    if (wantHost) {
      hostSnapshotLoaded = true;
    } else if (state) {
      // Preserve cached host snapshots when doing lightweight SSE updates
      if (!next.mypai_units && state.mypai_units) next.mypai_units = state.mypai_units;
      if (!next.mypai_procs && state.mypai_procs) next.mypai_procs = state.mypai_procs;
      if (next.inference && next.inference.skipped && state.inference && !state.inference.skipped) {
        next.inference = state.inference;
      }
      if (next.daemons && state.daemons) {
        for (const key of ["local_router", "dagu", "pulse", "syncthing"]) {
          if (next.daemons[key] && next.daemons[key].skipped && state.daemons[key] && !state.daemons[key].skipped) {
            next.daemons[key] = state.daemons[key];
          }
        }
      }
    }
    state = next;
    renderAll();
  } catch (err) {
    showToast("Overview refresh failed: " + err.message, "bad");
  } finally {
    inFlight = false;
  }
}

function scheduleLightweightRefresh() {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(() => loadOverview(false), 180);
}

function renderPresencePill(p) {
  const pDot = document.getElementById("presence-dot");
  const pLbl = document.getElementById("presence-label");
  const dndOn = Boolean(p.manual_dnd || p.burst_dnd || p.desktop_dnd || p.in_silent_hours);
  pDot.className = "dot " + (dndOn ? "warn" : (p.desktop_available ? "ok" : ""));
  if (p.manual_dnd) {
    pLbl.textContent = "DND: ON (Click to resume)";
  } else if (p.burst_dnd) {
    pLbl.textContent = "Burst DND: ON";
  } else if (p.desktop_dnd) {
    pLbl.textContent = "Desktop DND: ON";
  } else if (p.in_silent_hours) {
    pLbl.textContent = "Silent Hours";
  } else {
    const target = p.notification_target || p.preferred_channel || (p.desktop_available ? "desktop" : "active");
    pLbl.textContent = "Presence: " + target;
  }
}

function renderNewsTab() {
  if (!state) return;
  renderNews({
    state,
    el,
    fmtTime,
    postAction,
    showToast,
    loadOverview,
    informsFilter,
    informsCollapsed,
  });
}

function renderSessionsTab() {
  if (!state) return;
  renderSessionsAndTelemetry({
    state,
    el,
    fmtTime,
    fmtDur,
    getSelectedSessionFilter: () => selectedSessionFilter,
    onSelectSessionFilter: (nextFilter) => {
      selectedSessionFilter = nextFilter;
      renderSessionsTab();
    },
    telemetryFilter,
    telemetryView,
  });
}

function renderAll() {
  if (!state) return;
  const focusSpot = captureFocus();
  document.getElementById("status-ribbon").textContent = state.status_ribbon || "";
  if (state.last_event_ts) {
    const nextTs = new Date(state.last_event_ts).getTime();
    const curTs = lastActivityIso ? new Date(lastActivityIso).getTime() : NaN;
    if (!lastActivityIso || (!isNaN(nextTs) && (isNaN(curTs) || nextTs > curTs))) {
      lastActivityIso = state.last_event_ts;
    }
  }
  updateLastActivityLabel();

  renderPresencePill(state.presence || {});

  const pillRow = document.getElementById("daemon-pills");
  pillRow.replaceChildren();
  const d = state.daemons || {};
  const pillSpecs = [
    { key: "dagu", label: "Dagu ↗", href: (d.dagu && d.dagu.proxy_url) || DAGU_PROXY_PATH },
    { key: "local_router", label: "Inference :21080 ↗", href: d.local_router && d.local_router.url },
    { key: "pulse", label: "Pulse :31337 ↗", href: d.pulse && d.pulse.url },
    { key: "syncthing", label: "Syncthing :8384 ↗", href: d.syncthing && d.syncthing.url },
  ];
  for (const spec of pillSpecs) {
    const info = d[spec.key] || {};
    const dotCls = info.skipped ? "dot" : (info.ok ? "dot ok" : "dot bad");
    const content = [el("span", { className: dotCls }), el("span", { text: spec.label })];
    if (spec.href) {
      pillRow.appendChild(el("a", { className: "pill", href: spec.href, target: "_blank", rel: "noopener" }, ...content));
    } else {
      pillRow.appendChild(el("span", { className: "pill" }, ...content));
    }
  }

  const openReqs = state.open_requests || [];
  const boardAttention = state.board && typeof state.board.attention_count === "number"
    ? state.board.attention_count
    : ((state.counts && state.counts.board_attention) || 0);
  const triageTotal = openReqs.length + boardAttention;
  const bTriage = document.getElementById("badge-triage");
  if (bTriage) {
    bTriage.textContent = String(triageTotal);
    bTriage.className = "tab-badge" + (triageTotal > 0 ? " alert" : "");
    bTriage.title = `${openReqs.length} approval/question(s), ${boardAttention} work item(s) awaiting decision`;
  }

  const agentCount = (state.agents || []).length;
  const runningOneoffs = (state.oneoffs || []).filter((o) => o && o.status === "running").length;
  const bSess = document.getElementById("badge-sessions");
  if (bSess) {
    bSess.textContent = String(agentCount + runningOneoffs);
    bSess.className = "tab-badge" + (runningOneoffs > 0 ? " accent" : "");
    bSess.title = runningOneoffs > 0
      ? (agentCount + " active session(s), " + runningOneoffs + " running one-off(s)")
      : (agentCount + " active session(s)");
  }

  const unreadInforms = (state.informs || []).filter(
    (i) => !i.read_at && i.delivery_status !== "suppressed",
  ).length;
  const bNews = document.getElementById("badge-news");
  if (bNews) {
    bNews.textContent = String(unreadInforms);
    bNews.className = "tab-badge" + (unreadInforms > 0 ? " alert" : "");
  }

  const bBoard = document.getElementById("badge-board");
  if (bBoard) {
    bBoard.textContent = String(boardAttention);
    bBoard.className = "tab-badge" + (boardAttention > 0 ? " alert" : "");
    const boardTotal = state.board && Array.isArray(state.board.cards) ? state.board.cards.length : 0;
    bBoard.title = `${boardAttention} needing attention, ${boardTotal} total card(s)`;
  }

  const chatAgent = (state.agents || []).find(
    (a) => a.id === "session:principal-chat" || a.id === "session:chat",
  );
  const chatTurns =
    state.counts && state.counts.chat_turns !== undefined && state.counts.chat_turns !== null
      ? state.counts.chat_turns
      : state.chat && state.chat.turn_count !== undefined && state.chat.turn_count !== null
        ? state.chat.turn_count
        : chatAgent && chatAgent.turn_count !== undefined && chatAgent.turn_count !== null
          ? chatAgent.turn_count
          : "";
  const bChat = document.getElementById("badge-chat");
  if (bChat && chatTurns !== "") {
    delete bChat.dataset.unreadOnly;
    bChat.textContent = String(chatTurns);
  } else if (bChat && !bChat.dataset.unreadOnly) {
    bChat.textContent = "";
  }

  const svcCount = state.mypai_units && state.mypai_units.services ? state.mypai_units.services.length : 0;
  document.getElementById("badge-processes").textContent = String(svcCount);
  const modelCount = state.inference && state.inference.count !== null && state.inference.count !== undefined ? state.inference.count : 0;
  document.getElementById("badge-inference").textContent = String(modelCount);

  renderApprovalsAndHistory({
    state,
    el,
    trackedInput,
    inputValues,
    postAction,
    showToast,
    loadOverview,
    fmtTime,
  });
  renderSessionsTab();
  renderNewsTab();
  if (boardCtrl) boardCtrl.render(state);
  renderProcesses({ state, el, hostSnapshotLoaded });
  renderInference({ state, el });
  restoreFocus(focusSpot);
}

// Header & panel button wiring
document.getElementById("presence-btn").addEventListener("click", async () => {
  const p = (state && state.presence) || {};
  const nextEnabled = !Boolean(p.manual_dnd);
  const res = await postAction({ enabled: nextEnabled }, "/ui/presence");
  if (res) {
    showToast(nextEnabled ? "Manual DND enabled" : "Manual DND disabled");
    loadOverview(false);
  }
});
document.getElementById("logout-btn").addEventListener("click", async () => {
  await postAction({}, "/ui/logout");
  window.location.href = "/ui/login";
});
document.getElementById("park-all-btn").addEventListener("click", async () => {
  const res = await postAction({ action: "park" });
  if (res) { showToast("Parked all pending requests"); loadOverview(false); }
});
document.getElementById("unpark-all-btn").addEventListener("click", async () => {
  const res = await postAction({ action: "unpark" });
  if (res) { showToast("Resumed parked requests"); loadOverview(false); }
});
document.getElementById("work-complete-toggle-btn").addEventListener("click", async () => {
  const nextEnabled = !(state && state.work_complete_enabled);
  const res = await postAction({ action: "toggle_work_complete", enabled: nextEnabled });
  if (res) {
    showToast("Work Complete informs " + (res.work_complete_enabled ? "enabled" : "suppressed"));
    loadOverview(false);
  }
});
document.getElementById("informs-filter-unread").addEventListener("click", () => {
  informsFilter = "unread";
  renderNewsTab();
});
document.getElementById("informs-filter-all").addEventListener("click", () => {
  informsFilter = "all";
  renderNewsTab();
});
const collapseToggleBtn = document.getElementById("informs-collapse-toggle-btn");
if (collapseToggleBtn) {
  collapseToggleBtn.addEventListener("click", () => {
    informsCollapsed = !informsCollapsed;
    resetInformExpandOverrides();
    try {
      localStorage.setItem("mypai-news-collapsed", informsCollapsed ? "1" : "0");
    } catch (e) {}
    renderNewsTab();
  });
}
document.getElementById("mark-all-read-btn").addEventListener("click", async () => {
  if (!state) return;
  const unread = (state.informs || []).filter(
    (i) => i && i.id && !i.read_at && i.delivery_status !== "suppressed",
  );
  if (!unread.length) return;
  const btn = document.getElementById("mark-all-read-btn");
  if (btn) btn.disabled = true;
  try {
    let okCount = 0;
    const results = await Promise.all(
      unread.map((inf) => postAction({ action: "mark_inform_read", inform_id: inf.id })),
    );
    for (const r of results) {
      if (r) okCount += 1;
    }
    if (okCount > 0) {
      showToast("Marked " + okCount + " inform" + (okCount === 1 ? "" : "s") + " read");
      loadOverview(false);
    }
  } finally {
    if (btn) btn.disabled = false;
  }
});
document.getElementById("history-filter").addEventListener("change", () => {
  if (!state) return;
  renderApprovalsAndHistory({
    state,
    el,
    trackedInput,
    inputValues,
    postAction,
    showToast,
    loadOverview,
    fmtTime,
  });
});
document.getElementById("news-search").addEventListener("input", () => {
  renderNewsTab();
});
document.getElementById("telemetry-filter-all").addEventListener("click", () => {
  telemetryFilter = "all";
  renderSessionsTab();
});
document.getElementById("telemetry-filter-rpc").addEventListener("click", () => {
  telemetryFilter = "rpc";
  renderSessionsTab();
});
document.getElementById("telemetry-filter-oneoffs").addEventListener("click", () => {
  telemetryFilter = "oneoffs";
  renderSessionsTab();
});
document.getElementById("telemetry-view-flat").addEventListener("click", () => {
  telemetryView = "flat";
  renderSessionsTab();
});
document.getElementById("telemetry-view-tree").addEventListener("click", () => {
  telemetryView = "tree";
  renderSessionsTab();
});
document.getElementById("clear-session-filter").addEventListener("click", () => {
  selectedSessionFilter = null;
  renderSessionsTab();
});

chatCtrl = initChat({
  el,
  fmtTime,
  csrfToken: CSRF_TOKEN,
  showToast,
  activateChatTab: () => activateTab(document.getElementById("tab-chat"), false),
});

boardCtrl = initBoard({
  el,
  fmtTime,
  csrfToken: CSRF_TOKEN,
  showToast,
  loadOverview,
});

// Deep-link hash support (#news, #board, #triage, #chat, #sessions, #processes, #inference)
const hashMap = {
  "#news": "tab-news",
  "#board": "tab-board",
  "#triage": "tab-triage",
  "#chat": "tab-chat",
  "#sessions": "tab-sessions",
  "#processes": "tab-processes",
  "#inference": "tab-inference",
};
if (hashMap[window.location.hash]) {
  const t = document.getElementById(hashMap[window.location.hash]);
  if (t) activateTab(t, false);
}

loadOverview(true);
connectSse({
  onActivity: (ts, topic, initialOnly) => {
    if (initialOnly) {
      if (!lastActivityIso) {
        lastActivityIso = ts;
        updateLastActivityLabel();
      }
      return;
    }
    lastActivityIso = ts;
    lastActivityTopic = topic;
    updateLastActivityLabel();
  },
  onRefresh: scheduleLightweightRefresh,
  onChatEvent: (ev) => chatCtrl.handleChatEvent(ev),
});
