import { renderUiSurface } from "./a2ui.js";

const COLUMN_DEFS = [
  { key: "ideas", label: "Ideas", statuses: new Set(["ideas"]) },
  { key: "backlog", label: "Backlog", statuses: new Set(["backlog"]) },
  { key: "planning", label: "Planning", statuses: new Set(["planning", "planned"]) },
  { key: "building", label: "Building", statuses: new Set(["building", "verifying"]) },
  {
    key: "review",
    label: "Review",
    statuses: new Set(["review", "approved_to_ship", "shipping"]),
  },
  { key: "done", label: "Done", statuses: new Set(["done"]) },
];

const DEFAULT_LOCAL_ROUTES = {
  intake: { lane: "LOCAL", runner: "lifeos-local" },
  plan: { lane: "LOCAL", runner: "lifeos-local" },
  build: { lane: "LOCAL", runner: "lifeos-local" },
  verify: { lane: "LOCAL", runner: "lifeos-local" },
  ship: { lane: "LOCAL", runner: "lifeos-local" },
};

function defaultRoutesForScope(scope, cloudRunner = "agy") {
  if (scope === "non_private") {
    const cr = cloudRunner === "omp-cloud" ? "omp-cloud" : "agy";
    return {
      intake: { lane: "LOCAL", runner: "lifeos-local" },
      plan: { lane: "CLOUD", runner: cr },
      build: { lane: "CLOUD", runner: cr },
      verify: { lane: "CLOUD", runner: cr },
      ship: { lane: "LOCAL", runner: "lifeos-local" },
    };
  }
  return { ...DEFAULT_LOCAL_ROUTES };
}

function defaultEl(tag, attrs, ...children) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "className") node.className = v;
      else if (k === "text") node.textContent = String(v);
      else if (k.startsWith("on") && typeof v === "function") {
        node.addEventListener(k.slice(2).toLowerCase(), v);
      } else {
        node.setAttribute(k, v === true ? "" : String(v));
      }
    }
  }
  for (const ch of children) {
    if (ch === null || ch === undefined || ch === false) continue;
    if (typeof ch === "string" || typeof ch === "number") {
      node.appendChild(document.createTextNode(String(ch)));
    } else {
      node.appendChild(ch);
    }
  }
  return node;
}

export function shortHandle(id) {
  const raw = String(id || "").trim();
  if (!raw) return "";
  const dash = raw.indexOf("-");
  if (dash <= 0) return raw;
  const prefix = raw.slice(0, dash).toUpperCase();
  const body = raw.slice(dash + 1);
  if (/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(body)) {
    const hex = body.replace(/-/g, "").toLowerCase();
    return prefix + "-" + hex.slice(-4);
  }
  return prefix + "-" + body.toLowerCase();
}

function openDialog(dlg) {
  if (!dlg) return;
  if (typeof dlg.showModal === "function") {
    try {
      if (!dlg.open) dlg.showModal();
      return;
    } catch (e) {}
  }
  dlg.setAttribute("open", "");
  dlg.hidden = false;
}

function closeDialog(dlg) {
  if (!dlg) return;
  if (typeof dlg.close === "function") {
    try {
      if (dlg.open) dlg.close();
      return;
    } catch (e) {}
  }
  dlg.removeAttribute("open");
  dlg.hidden = true;
}

function cardPrivacyScope(card) {
  return String((card && card.privacy_scope) || "private_required") === "non_private"
    ? "non_private"
    : "private_required";
}

function privacyBadgeInfo(scope) {
  if (scope === "non_private") {
    return { text: "NON-PRIVATE", cls: "badge" };
  }
  return { text: "PRIVATE", cls: "badge accent" };
}

function cardBuildRouteLabel(card) {
  const routes = card && typeof card.stage_routes === "object" && card.stage_routes
    ? card.stage_routes
    : defaultRoutesForScope(cardPrivacyScope(card));
  const build = routes.build || { lane: "LOCAL", runner: "lifeos-local" };
  return `${build.lane}/${build.runner}`;
}

function statusPillForCard(card) {
  const st = String(card.status || "");
  if (st === "planned" && !card.plan_approved) {
    return { text: "Needs Plan OK", cls: "badge warn" };
  }
  if (st === "planned" && card.plan_approved) {
    return { text: "Plan OK · Queued", cls: "badge ok" };
  }
  if (st === "planning") {
    return { text: "Planning…", cls: "badge accent status-running" };
  }
  if (st === "building") {
    return { text: "Building…", cls: "badge accent status-running" };
  }
  if (st === "verifying") {
    return { text: "Verifying…", cls: "badge warn status-running" };
  }
  if (st === "review") {
    return { text: "Ready for Review", cls: "badge warn" };
  }
  if (st === "approved_to_ship") {
    return { text: "Approved to Ship", cls: "badge ok" };
  }
  if (st === "shipping") {
    return { text: "Shipping…", cls: "badge accent status-running" };
  }
  if (st === "done") {
    return { text: "Done", cls: "badge ok" };
  }
  if (st === "parked") {
    return { text: "Parked · " + (card.park_reason || "someday"), cls: "badge warn" };
  }
  return { text: st || "ideas", cls: "badge" };
}

function extractEvidenceSections(pack) {
  const summaryJson = pack && typeof pack.summary_json === "object" && pack.summary_json
    ? pack.summary_json
    : {};
  const goalObj = summaryJson.goal && typeof summaryJson.goal === "object"
    ? summaryJson.goal
    : (summaryJson.goal_evidence && typeof summaryJson.goal_evidence === "object"
      ? summaryJson.goal_evidence
      : summaryJson);
  const testObj = summaryJson.test && typeof summaryJson.test === "object"
    ? summaryJson.test
    : (summaryJson.tests && typeof summaryJson.tests === "object"
      ? summaryJson.tests
      : (summaryJson.test_evidence && typeof summaryJson.test_evidence === "object"
        ? summaryJson.test_evidence
        : summaryJson));
  return { summaryJson, goalObj, testObj };
}

function verdictBadgeClass(verdict) {
  const v = String(verdict || "").toUpperCase();
  if (v === "PASS" || v === "APPROVE") return "badge ok";
  if (v === "FAIL" || v === "REVISE") return "badge bad";
  return "badge warn";
}

function normalizeScopeFilter(raw) {
  const v = String(raw || "all").trim().toLowerCase();
  if (v === "private_required" || v === "local") return "private_required";
  if (v === "non_private" || v === "cloud") return "non_private";
  return "all";
}

export function renderBoard({
  state,
  el = defaultEl,
  fmtTime = (x) => String(x || "—"),
  scopeFilter = "all",
  onOpenCard = null,
  onReorderBacklog = null,
  onQuickResume = null,
}) {
  const make = typeof el === "function" ? el : defaultEl;
  const board = (state && state.board) || {};
  const cards = Array.isArray(board.cards) ? board.cards : [];
  const wip = board.wip || {};

  const wipBar = document.getElementById("board-wip-bar");
  if (wipBar) {
    wipBar.replaceChildren(
      make(
        "span",
        { className: "pill board-wip-pill" },
        make("span", { className: "badge accent", text: "LOCAL" }),
        `Plan ${wip.local_planning ?? 0}/${wip.local_planning_cap ?? 1} · Build ${wip.local_building ?? 0}/${wip.local_building_cap ?? 1}`,
      ),
      make(
        "span",
        { className: "pill board-wip-pill" },
        make("span", { className: "badge", text: "CLOUD" }),
        `Plan ${wip.cloud_planning ?? 0}/${wip.cloud_planning_cap ?? 3} · Build ${wip.cloud_building ?? 0}/${wip.cloud_building_cap ?? 3} · Verify ${wip.cloud_verifying ?? 0}/${wip.cloud_verifying_cap ?? 3}`,
      ),
    );
  }

  const normalizedFilter = normalizeScopeFilter(scopeFilter);
  const visibleCards = normalizedFilter !== "all"
    ? cards.filter((c) => cardPrivacyScope(c) === normalizedFilter)
    : cards;

  const backlogCards = visibleCards.filter((c) => c.status === "backlog");

  for (const col of COLUMN_DEFS) {
    const colCards = visibleCards.filter((c) => col.statuses.has(String(c.status || "")));
    const countNode = document.getElementById("board-col-count-" + col.key);
    if (countNode) {
      const needsOkCount = col.key === "planning"
        ? colCards.filter((c) => c.status === "planned" && !c.plan_approved).length
        : 0;
      const reviewAttention = col.key === "review"
        ? colCards.filter((c) => c.status === "review").length
        : 0;
      countNode.textContent = String(colCards.length);
      countNode.className = "tab-badge" + (needsOkCount > 0 || reviewAttention > 0 ? " alert" : "");
    }

    const listNode = document.getElementById("board-col-" + col.key);
    if (!listNode) continue;
    listNode.replaceChildren();

    if (!colCards.length) {
      listNode.appendChild(make("div", { className: "empty board-empty", text: "No cards" }));
      continue;
    }

    for (let idx = 0; idx < colCards.length; idx += 1) {
      const card = colCards[idx];
      const handle = card.short_id || shortHandle(card.id) || card.id;
      const pill = statusPillForCard(card);
      const scope = cardPrivacyScope(card);
      const pBadge = privacyBadgeInfo(scope);
      const isAttention = (card.status === "planned" && !card.plan_approved) || card.status === "review";
      const cardNode = make("article", {
        className: "board-card" + (isAttention ? " attention" : "") + (card.risk_level === "high" ? " high-risk" : ""),
        tabIndex: 0,
        role: "button",
        "aria-label": `${handle} ${card.title || ""}`,
        "data-card-id": card.id,
        onClick: () => {
          if (typeof onOpenCard === "function") onOpenCard(card.id);
        },
        onKeydown: (ev) => {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            if (typeof onOpenCard === "function") onOpenCard(card.id);
          }
        },
      });

      const meta = make(
        "div",
        { className: "board-card-meta" },
        make("span", { className: "badge accent", text: handle, title: card.id }),
        make("span", { className: pBadge.cls, text: pBadge.text }),
        card.risk_level === "high" ? make("span", { className: "badge bad", text: "HIGH" }) : null,
        card.source === "lifeos" ? make("span", { className: "badge", text: "lifeos" }) : null,
        card.revision_count > 0
          ? make("span", { className: "badge", text: "rev " + card.revision_count })
          : null,
      );
      cardNode.appendChild(meta);

      cardNode.appendChild(make("div", { className: "board-card-title", text: card.title || handle }));

      const statusRow = make(
        "div",
        { className: "board-card-status-row" },
        make("span", { className: pill.cls, text: pill.text }),
        card.attempt_count > 0
          ? make("span", { className: "muted", text: "#" + card.attempt_count })
          : null,
      );
      cardNode.appendChild(statusRow);

      if (card.last_error) {
        cardNode.appendChild(make("div", { className: "board-card-error", text: String(card.last_error) }));
      }

      const footer = make("div", { className: "board-card-footer" });
      footer.appendChild(make("span", { className: "muted", text: cardBuildRouteLabel(card) }));
      if (col.key === "backlog" && typeof onReorderBacklog === "function" && backlogCards.length > 1) {
        const bIdx = backlogCards.findIndex((b) => b.id === card.id);
        const reorderWrap = make("span", { className: "board-reorder-btns" });
        if (bIdx > 0) {
          reorderWrap.appendChild(
            make("button", {
              type: "button",
              className: "btn board-mini-btn",
              text: "↑",
              title: "Move up in backlog",
              onClick: (ev) => {
                ev.stopPropagation();
                const ids = backlogCards.map((b) => b.id);
                const tmp = ids[bIdx - 1];
                ids[bIdx - 1] = ids[bIdx];
                ids[bIdx] = tmp;
                onReorderBacklog(ids);
              },
            }),
          );
        }
        if (bIdx !== -1 && bIdx < backlogCards.length - 1) {
          reorderWrap.appendChild(
            make("button", {
              type: "button",
              className: "btn board-mini-btn",
              text: "↓",
              title: "Move down in backlog",
              onClick: (ev) => {
                ev.stopPropagation();
                const ids = backlogCards.map((b) => b.id);
                const tmp = ids[bIdx + 1];
                ids[bIdx + 1] = ids[bIdx];
                ids[bIdx] = tmp;
                onReorderBacklog(ids);
              },
            }),
          );
        }
        footer.appendChild(reorderWrap);
      } else if (card.updated_at) {
        footer.appendChild(make("span", { className: "muted", text: fmtTime(card.updated_at) }));
      }
      cardNode.appendChild(footer);

      listNode.appendChild(cardNode);
    }
  }

  const parkedCards = visibleCards.filter((c) => c.status === "parked");
  const parkedCountNode = document.getElementById("board-parked-count");
  if (parkedCountNode) {
    parkedCountNode.textContent = String(parkedCards.length);
  }
  const parkedList = document.getElementById("board-parked-list");
  if (parkedList) {
    parkedList.replaceChildren();
    if (!parkedCards.length) {
      parkedList.appendChild(make("div", { className: "empty", text: "No parked cards." }));
    } else {
      for (const card of parkedCards) {
        const handle = card.short_id || shortHandle(card.id) || card.id;
        const pBadge = privacyBadgeInfo(cardPrivacyScope(card));
        const pCard = make("article", {
          className: "board-card board-parked-card",
          tabIndex: 0,
          role: "button",
          "data-card-id": card.id,
          onClick: () => {
            if (typeof onOpenCard === "function") onOpenCard(card.id);
          },
          onKeydown: (ev) => {
            if (ev.key === "Enter" || ev.key === " ") {
              ev.preventDefault();
              if (typeof onOpenCard === "function") onOpenCard(card.id);
            }
          },
        });
        pCard.appendChild(
          make(
            "div",
            { className: "board-card-meta" },
            make("span", { className: "badge accent", text: handle, title: card.id }),
            make("span", { className: pBadge.cls, text: pBadge.text }),
            make("span", { className: "badge warn", text: card.park_reason || "someday" }),
            card.resume_status
              ? make("span", { className: "muted", text: "→ " + card.resume_status })
              : null,
          ),
        );
        pCard.appendChild(make("div", { className: "board-card-title", text: card.title || handle }));
        if (typeof onQuickResume === "function") {
          pCard.appendChild(
            make(
              "div",
              { className: "board-card-footer" },
              make("button", {
                type: "button",
                className: "btn btn-ok board-mini-btn",
                text: "▶ Resume",
                onClick: (ev) => {
                  ev.stopPropagation();
                  onQuickResume(card.id);
                },
              }),
            ),
          );
        }
        parkedList.appendChild(pCard);
      }
    }
  }
}

export function initBoard({
  el = defaultEl,
  fmtTime = (x) => String(x || "—"),
  csrfToken = "",
  showToast = () => {},
  loadOverview = () => {},
}) {
  const make = typeof el === "function" ? el : defaultEl;
  let lastState = null;
  let scopeFilter = "all";
  let currentCardDetail = null;
  const triageFeedbackDrafts = new Map();
  let currentSubTab = "goal";
  let currentPackIndex = 0;
  let pendingDowngradeConfirm = null;

  async function apiRequest(url, { method = "GET", body = undefined } = {}) {
    const headers = {};
    if (method !== "GET" && method !== "HEAD") {
      headers["X-UI-CSRF"] = csrfToken;
      if (body !== undefined) headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(url, {
      method,
      credentials: "same-origin",
      cache: "no-store",
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
    if (resp.status === 401) {
      window.location.href = "/ui/login";
      return null;
    }
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      showToast(data.error || `Board request failed (HTTP ${resp.status})`, true);
      return null;
    }
    return data;
  }

  function requestDowngradeConfirm(summaryText, onConfirm) {
    const dlg = document.getElementById("board-downgrade-dialog");
    const msg = document.getElementById("board-downgrade-summary");
    if (msg) msg.textContent = summaryText;
    pendingDowngradeConfirm = onConfirm;
    openDialog(dlg);
  }

  const downgradeCancel = document.getElementById("board-downgrade-cancel");
  const downgradeConfirm = document.getElementById("board-downgrade-confirm");
  if (downgradeCancel) {
    downgradeCancel.addEventListener("click", () => {
      pendingDowngradeConfirm = null;
      closeDialog(document.getElementById("board-downgrade-dialog"));
    });
  }
  if (downgradeConfirm) {
    downgradeConfirm.addEventListener("click", async () => {
      const fn = pendingDowngradeConfirm;
      pendingDowngradeConfirm = null;
      closeDialog(document.getElementById("board-downgrade-dialog"));
      if (typeof fn === "function") await fn();
    });
  }

  function renderDetailDrawer() {
    const body = document.getElementById("board-detail-body");
    const titleNode = document.getElementById("board-detail-title");
    if (!body || !currentCardDetail || !currentCardDetail.card) return;

    const card = currentCardDetail.card;
    const packs = Array.isArray(currentCardDetail.evidence_packs)
      ? currentCardDetail.evidence_packs
      : [];
    const events = Array.isArray(currentCardDetail.events) ? currentCardDetail.events : [];
    const handle = card.short_id || shortHandle(card.id) || card.id;
    const pill = statusPillForCard(card);
    const scope = cardPrivacyScope(card);
    const pBadge = privacyBadgeInfo(scope);

    if (titleNode) {
      titleNode.textContent = `${handle} · ${card.title || ""}`;
    }

    body.replaceChildren();

    if (currentPackIndex >= packs.length) currentPackIndex = 0;
    const activePack = packs[currentPackIndex] || null;

    // 1. Header: Canonical UiSurface when latestPack.ui_surface is present, plus metadata fallback
    const headerWrap = make("div", { className: "board-drawer-section" });
    if (activePack && activePack.ui_surface && typeof activePack.ui_surface === "object") {
      headerWrap.appendChild(renderUiSurface(activePack.ui_surface, { el: make, readOnly: true }));
    } else {
      const fallback = make(
        "div",
        { className: "card board-detail-fallback" },
        make(
          "div",
          { className: "req-meta" },
          make("span", { className: "badge accent", text: handle, title: card.id }),
          make("span", { className: pBadge.cls, text: pBadge.text }),
          make("span", { className: pill.cls, text: pill.text }),
          card.risk_level === "high" ? make("span", { className: "badge bad", text: "HIGH RISK" }) : null,
          make("span", { className: "badge", text: cardBuildRouteLabel(card) }),
          card.source ? make("span", { className: "muted", text: "source: " + card.source }) : null,
        ),
        make("div", { className: "board-detail-desc", text: card.description || "" }),
      );
      const kvRows = [
        ["Card ID", card.id],
        ["Privacy Scope", scope],
        ["Build Route", cardBuildRouteLabel(card)],
        ["Priority", String(card.priority ?? 100)],
        ["Revisions", String(card.revision_count ?? 0)],
        ["Plan ID", card.plan_id ? (card.plan_short_id || shortHandle(card.plan_id)) : "—"],
        ["Build Commit", card.build_commit_sha ? String(card.build_commit_sha).slice(0, 12) : "—"],
        ["Branch", card.branch_name || "—"],
        ["Repo", card.repo_path || "—"],
      ];
      const kvTbody = make("tbody");
      for (const [k, v] of kvRows) {
        kvTbody.appendChild(make("tr", null, make("th", { text: k }), make("td", { text: v })));
      }
      fallback.appendChild(make("table", { className: "a2ui-kv" }, kvTbody));
      headerWrap.appendChild(fallback);
    }

    if (activePack && activePack.validity_json && typeof activePack.validity_json === "object") {
      const vg = activePack.validity_json;
      const vgVerdict = String(vg.verdict || "needs_principal");
      const vgConf = String(vg.confidence || "low");
      const vgMode = vg.auto_approved ? "auto-approved" : (vg.shadow_mode ? "shadow" : "active");
      headerWrap.appendChild(
        make(
          "div",
          { className: "card board-validity-card" },
          make(
            "div",
            { className: "req-meta" },
            make("span", {
              className: verdictBadgeClass(vgVerdict),
              text: "Validity: " + vgVerdict.toUpperCase(),
            }),
            make("span", { className: "badge", text: "confidence: " + vgConf }),
            make("span", { className: "muted", text: vgMode + (vg.model ? " · " + vg.model : "") }),
          ),
          vg.reasoning
            ? make("p", { className: "board-validity-reason", text: String(vg.reasoning) })
            : null,
        ),
      );
    }

    if (card.last_error) {
      headerWrap.appendChild(
        make("div", { className: "a2ui-error", text: "Last Error: " + String(card.last_error) }),
      );
    }
    body.appendChild(headerWrap);

    // 2. Principal Action Controls
    const actionsCard = make("div", { className: "card board-actions-card" });
    actionsCard.appendChild(make("h3", { className: "board-subhead", text: "Principal Actions" }));
    const actionBar = make("div", { className: "board-action-bar" });

    const runCardMutation = async (path, payload, toastMsg, { closeAfter = false } = {}) => {
      const res = await apiRequest(`/ui/board/cards/${encodeURIComponent(card.id)}${path}`, {
        method: path === "" ? "DELETE" : "POST",
        body: payload,
      });
      if (!res) return;
      showToast(toastMsg);
      loadOverview(false);
      if (closeAfter) {
        closeDialog(document.getElementById("board-detail-dialog"));
        currentCardDetail = null;
      } else {
        await openCardDetail(card.id);
      }
    };

    if (card.status === "ideas") {
      const promoteScope = make(
        "select",
        { className: "select", "aria-label": "Promote privacy scope" },
        make("option", {
          value: "private_required",
          text: "Scope: private_required (LOCAL)",
          selected: scope === "private_required",
        }),
        make("option", {
          value: "non_private",
          text: "Scope: non_private (Hybrid CLOUD)",
          selected: scope === "non_private",
        }),
      );
      actionBar.appendChild(promoteScope);
      actionBar.appendChild(
        make("button", {
          type: "button",
          className: "btn btn-ok",
          text: "Promote → Backlog",
          onClick: async () => {
            const targetScope = promoteScope.value;
            if (scope === "private_required" && targetScope === "non_private") {
              requestDowngradeConfirm(
                `Downgrading ${handle} from private_required to non_private copies only the approved card spec/plan metadata to the non-private work root (never symlinking private LifeOS files).`,
                () => runCardMutation(
                  "/promote",
                  { privacy_scope: "non_private", confirm_downgrade: true },
                  `Promoted ${handle} to non_private backlog`,
                ),
              );
              return;
            }
            await runCardMutation(
              "/promote",
              { privacy_scope: targetScope },
              `Promoted ${handle} to ${targetScope} backlog`,
            );
          },
        }),
      );
    }

    if (card.status === "planned" && !card.plan_approved) {
      actionBar.appendChild(
        make("button", {
          type: "button",
          className: "btn btn-ok",
          text: "✓ OK Plan",
          onClick: () => runCardMutation("/approve-plan", {}, `Approved plan for ${handle}`),
        }),
      );
    }

    if (card.status === "review") {
      actionBar.appendChild(
        make("button", {
          type: "button",
          className: "btn btn-ok",
          text: "🚀 Ship",
          onClick: () => runCardMutation("/ship", {}, `Approved shipping for ${handle}`),
        }),
      );
    }

    if (card.status === "review" || card.status === "planned") {
      actionBar.appendChild(
        make("button", {
          type: "button",
          className: "btn",
          text: "↺ Re-plan",
          onClick: () => runCardMutation("/replan", {}, `Returned ${handle} for re-planning`),
        }),
      );
    }

    if (card.status !== "parked" && card.status !== "done") {
      const parkReason = make(
        "select",
        { className: "select", "aria-label": "Park reason" },
        make("option", { value: "someday", text: "Reason: someday" }),
        make("option", { value: "blocked", text: "Reason: blocked" }),
        make("option", { value: "paused-in-review", text: "Reason: paused-in-review" }),
      );
      if (card.status === "review") parkReason.value = "paused-in-review";
      actionBar.appendChild(parkReason);
      actionBar.appendChild(
        make("button", {
          type: "button",
          className: "btn btn-warn",
          text: "⏸ Park",
          onClick: () => runCardMutation("/park", { reason: parkReason.value }, `Parked ${handle}`),
        }),
      );
    }

    if (card.status === "parked") {
      actionBar.appendChild(
        make("button", {
          type: "button",
          className: "btn btn-ok",
          text: "▶ Resume",
          onClick: () => runCardMutation("/resume", {}, `Resumed ${handle}`),
        }),
      );
    }

    // Privacy Scope & Hybrid Routing controls
    if (card.status !== "done") {
      const scopeSel = make(
        "select",
        { className: "select", "aria-label": "Privacy scope" },
        make("option", {
          value: "private_required",
          text: "Scope: private_required (LOCAL)",
          selected: scope === "private_required",
        }),
        make("option", {
          value: "non_private",
          text: "Scope: non_private (Hybrid)",
          selected: scope === "non_private",
        }),
      );
      const cloudRunnerSel = make(
        "select",
        { className: "select", "aria-label": "Cloud stage runner" },
        make("option", { value: "agy", text: "Cloud runner: agy" }),
        make("option", { value: "omp-cloud", text: "Cloud runner: omp-cloud" }),
      );
      const existingBuildRunner = card.stage_routes && card.stage_routes.build && card.stage_routes.build.runner;
      if (existingBuildRunner === "omp-cloud") cloudRunnerSel.value = "omp-cloud";
      actionBar.appendChild(scopeSel);
      actionBar.appendChild(cloudRunnerSel);
      actionBar.appendChild(
        make("button", {
          type: "button",
          className: "btn btn-accent",
          text: "Update Privacy & Routing",
          onClick: async () => {
            const targetScope = scopeSel.value;
            const routes = defaultRoutesForScope(targetScope, cloudRunnerSel.value);
            if (scope === "private_required" && targetScope === "non_private") {
              requestDowngradeConfirm(
                `Downgrading ${handle} from private_required to non_private copies ONLY the approved card spec/plan metadata cleanly to the non-private work root. Continue?`,
                () => runCardMutation(
                  "/privacy-scope",
                  { privacy_scope: "non_private", stage_routes: routes, confirm_downgrade: true },
                  `Updated ${handle} to non_private (${cloudRunnerSel.value})`,
                ),
              );
              return;
            }
            await runCardMutation(
              "/privacy-scope",
              { privacy_scope: targetScope, stage_routes: routes, confirm_downgrade: false },
              `Updated ${handle} privacy scope to ${targetScope}`,
            );
          },
        }),
      );
    }

    if (["ideas", "backlog", "parked", "done"].includes(card.status)) {
      actionBar.appendChild(
        make("button", {
          type: "button",
          className: "btn btn-bad",
          text: "Delete",
          onClick: () => runCardMutation("", undefined, `Deleted ${handle}`, { closeAfter: true }),
        }),
      );
    }

    actionsCard.appendChild(actionBar);

    if (card.status === "review") {
      const kindSel = make(
        "select",
        { id: "board-request-changes-kind", className: "select", "aria-label": "Revision kind" },
        make("option", { value: "adjust", text: "Adjust (keep plan & worktree → build)" }),
        make("option", { value: "extend", text: "Extend (keep branch → plan/build)" }),
        make("option", { value: "replan", text: "Replan (fresh plan from backlog)" }),
      );
      const skipReplanCb = make("input", {
        type: "checkbox",
        id: "board-request-changes-skip-replan",
      });
      const skipReplanLbl = make(
        "label",
        { className: "muted" },
        skipReplanCb,
        " Skip replan (extend directly to build)",
      );
      const feedbackBox = make("textarea", {
        id: "board-request-changes-input",
        className: "input-inline board-feedback-input",
        rows: 2,
        placeholder: "Describe requested changes / extension feedback…",
      });
      const feedbackRow = make(
        "div",
        { className: "board-feedback-row" },
        kindSel,
        skipReplanLbl,
        feedbackBox,
        make("button", {
          type: "button",
          className: "btn btn-warn",
          text: "Request Changes",
          onClick: async () => {
            const feedback = feedbackBox.value.trim();
            if (!feedback) {
              showToast("Enter feedback before requesting changes", true);
              feedbackBox.focus();
              return;
            }
            await runCardMutation(
              "/request-changes",
              {
                kind: kindSel.value || "adjust",
                feedback,
                skip_replan: Boolean(skipReplanCb.checked),
              },
              `Requested ${kindSel.value || "adjust"} on ${handle}`,
            );
          },
        }),
      );
      actionsCard.appendChild(feedbackRow);
    }

    body.appendChild(actionsCard);

    // 3. Evidence Pack Viewer (Goal Evidence | Test Evidence | Source Diff)
    const evCard = make("div", { className: "card board-evidence-card" });
    const evHeader = make("div", { className: "card-header" });
    evHeader.appendChild(make("h3", { className: "board-subhead", text: "Evidence Pack" }));
    if (packs.length > 1) {
      const packSel = make("select", { className: "select", "aria-label": "Select evidence attempt" });
      packs.forEach((p, idx) => {
        const pHandle = p.short_id || shortHandle(p.id);
        packSel.appendChild(
          make("option", {
            value: String(idx),
            text: `Attempt #${p.attempt_no} (${pHandle}) — Goal: ${p.goal_status}`,
            selected: idx === currentPackIndex,
          }),
        );
      });
      packSel.addEventListener("change", () => {
        currentPackIndex = Number(packSel.value) || 0;
        renderDetailDrawer();
      });
      evHeader.appendChild(packSel);
    }
    evCard.appendChild(evHeader);

    if (!activePack) {
      evCard.appendChild(
        make("div", { className: "empty", text: "No verification evidence pack recorded yet." }),
      );
    } else {
      const subTabBar = make("div", { className: "pill-toggle-group board-subtabs", role: "tablist" });
      const subTabDefs = [
        { key: "goal", label: "Goal Evidence" },
        { key: "test", label: "Test Evidence" },
        { key: "diff", label: "Source Diff" },
      ];
      for (const st of subTabDefs) {
        const active = currentSubTab === st.key;
        subTabBar.appendChild(
          make("button", {
            type: "button",
            role: "tab",
            id: "board-subtab-" + st.key,
            className: "btn" + (active ? " btn-accent" : ""),
            "aria-selected": active ? "true" : "false",
            text: st.label,
            onClick: () => {
              currentSubTab = st.key;
              renderDetailDrawer();
            },
          }),
        );
      }
      evCard.appendChild(subTabBar);

      const { summaryJson, goalObj, testObj } = extractEvidenceSections(activePack);
      const subBody = make("div", { className: "board-subtab-body" });

      if (currentSubTab === "goal") {
        const criteria = Array.isArray(goalObj.criteria) ? goalObj.criteria : [];
        const notes = Array.isArray(goalObj.notes) ? goalObj.notes : [];
        const goalSummaryText = String(goalObj.summary || summaryJson.summary || "").trim();
        if (goalSummaryText) {
          subBody.appendChild(make("p", { className: "board-goal-summary", text: goalSummaryText }));
        }
        if (!criteria.length) {
          subBody.appendChild(make("div", { className: "empty", text: "No acceptance criteria breakdown recorded." }));
        } else {
          const tbody = make("tbody");
          for (const row of criteria) {
            const verdict = String(row.verdict || "UNVERIFIED").toUpperCase();
            const isUnverified = verdict === "UNVERIFIED";
            tbody.appendChild(
              make(
                "tr",
                { className: isUnverified ? "criterion-unverified" : "" },
                make(
                  "td",
                  null,
                  make("span", { className: verdictBadgeClass(verdict), text: verdict }),
                ),
                make("td", { text: String(row.criterion || "") }),
                make("td", { className: "board-criterion-ev", text: String(row.evidence || "—") }),
              ),
            );
          }
          subBody.appendChild(
            make(
              "div",
              { className: "table-wrapper" },
              make(
                "table",
                null,
                make(
                  "thead",
                  null,
                  make("tr", null, make("th", { text: "Verdict" }), make("th", { text: "Criterion" }), make("th", { text: "Evidence" })),
                ),
                tbody,
              ),
            ),
          );
        }
        if (notes.length) {
          const ul = make("ul", { className: "a2ui-list" });
          for (const note of notes) ul.appendChild(make("li", { text: String(note) }));
          subBody.appendChild(ul);
        }
      } else if (currentSubTab === "test") {
        const cmds = Array.isArray(testObj.commands) ? testObj.commands : [];
        const statsText = typeof testObj.files_changed === "number"
          ? `${testObj.files_changed} file(s) changed (+${testObj.insertions ?? 0}/-${testObj.deletions ?? 0})`
          : "";
        subBody.appendChild(
          make(
            "div",
            { className: "req-meta" },
            make("span", {
              className: activePack.test_status === "pass" ? "badge ok" : (activePack.test_status === "fail" ? "badge bad" : "badge"),
              text: "Tests: " + String(activePack.test_status || "none").toUpperCase(),
            }),
            statsText ? make("span", { className: "muted", text: statsText }) : null,
          ),
        );
        if (!cmds.length) {
          subBody.appendChild(make("div", { className: "empty", text: "No deterministic test commands recorded." }));
        } else {
          const tbody = make("tbody");
          for (const cmd of cmds) {
            const exitCode = Number(cmd.exit_code ?? -1);
            const durText = cmd.duration_ms !== null && cmd.duration_ms !== undefined
              ? `${cmd.duration_ms} ms`
              : "—";
            const outputCell = make("td");
            const excerpt = String(cmd.output_excerpt || "").trim();
            if (excerpt) {
              outputCell.appendChild(
                make(
                  "details",
                  { className: "board-output-details" },
                  make("summary", { text: "Show output" }),
                  make("pre", { className: "board-output-pre" }, make("code", { text: excerpt })),
                ),
              );
            } else {
              outputCell.textContent = "—";
            }
            tbody.appendChild(
              make(
                "tr",
                null,
                make("td", null, make("code", { text: String(cmd.command || "") })),
                make(
                  "td",
                  null,
                  make("span", {
                    className: exitCode === 0 ? "badge ok" : "badge bad",
                    text: "exit " + exitCode,
                  }),
                ),
                make("td", { text: durText }),
                outputCell,
              ),
            );
          }
          subBody.appendChild(
            make(
              "div",
              { className: "table-wrapper" },
              make(
                "table",
                null,
                make(
                  "thead",
                  null,
                  make(
                    "tr",
                    null,
                    make("th", { text: "Command" }),
                    make("th", { text: "Exit" }),
                    make("th", { text: "Duration" }),
                    make("th", { text: "Output" }),
                  ),
                ),
                tbody,
              ),
            ),
          );
        }
      } else {
        // Source Diff: collapsed <details> by default; lazy-loads sandboxed iframe WITHOUT allow-same-origin!
        const diffUrl = `/ui/board/cards/${encodeURIComponent(card.id)}/evidence/${encodeURIComponent(activePack.id)}/diff.html`;
        const diffContainer = make("div", { className: "board-diff-frame-wrap" });
        const diffDetails = make(
          "details",
          { className: "card board-diff-details" },
          make("summary", { className: "audit-drawer-summary", text: "Load Interactive Source Diff (Sandboxed)" }),
          diffContainer,
        );
        let iframeLoaded = false;
        diffDetails.addEventListener("toggle", () => {
          if (diffDetails.open && !iframeLoaded) {
            iframeLoaded = true;
            diffContainer.replaceChildren(
              make("iframe", {
                className: "board-diff-iframe",
                sandbox: "allow-scripts",
                referrerpolicy: "no-referrer",
                title: "Source Diff for " + (activePack.short_id || activePack.id),
                src: diffUrl,
              }),
            );
          }
        });
        subBody.appendChild(diffDetails);
      }

      evCard.appendChild(subBody);
    }
    body.appendChild(evCard);

    // 4. Recent Board Audit Events (collapsible)
    const evListDetails = make(
      "details",
      { className: "card audit-drawer" },
      make("summary", { className: "audit-drawer-summary", text: `Card Audit Events (${events.length})` }),
    );
    if (!events.length) {
      evListDetails.appendChild(make("div", { className: "empty", text: "No events recorded." }));
    } else {
      const tbody = make("tbody");
      for (const ev of events) {
        tbody.appendChild(
          make(
            "tr",
            null,
            make("td", { text: fmtTime(ev.created_at) }),
            make("td", { text: String(ev.actor || "") }),
            make("td", { text: String(ev.event_type || "") }),
            make("td", null, make("code", { text: JSON.stringify(ev.payload || {}) })),
          ),
        );
      }
      evListDetails.appendChild(
        make(
          "div",
          { className: "table-wrapper" },
          make(
            "table",
            null,
            make(
              "thead",
              null,
              make(
                "tr",
                null,
                make("th", { text: "Time" }),
                make("th", { text: "Actor" }),
                make("th", { text: "Event" }),
                make("th", { text: "Payload" }),
              ),
            ),
            tbody,
          ),
        ),
      );
    }
    body.appendChild(evListDetails);
  }

  async function openCardDetail(cardId) {
    const dlg = document.getElementById("board-detail-dialog");
    const body = document.getElementById("board-detail-body");
    if (body) {
      body.replaceChildren(make("div", { className: "muted", text: "Loading card details…" }));
    }
    openDialog(dlg);
    const data = await apiRequest(`/ui/board/cards/${encodeURIComponent(cardId)}`);
    if (!data || !data.card) {
      if (body) {
        body.replaceChildren(make("div", { className: "a2ui-error", text: "Failed to load card details." }));
      }
      return;
    }
    currentCardDetail = data;
    currentSubTab = "goal";
    currentPackIndex = 0;
    renderDetailDrawer();
  }

  async function reorderBacklog(orderedIds) {
    const res = await apiRequest("/ui/board/reorder", {
      method: "POST",
      body: { ordered_ids: orderedIds },
    });
    if (res) {
      showToast("Backlog order updated");
      loadOverview(false);
    }
  }

  async function quickResume(cardId) {
    const res = await apiRequest(`/ui/board/cards/${encodeURIComponent(cardId)}/resume`, {
      method: "POST",
      body: {},
    });
    if (res) {
      showToast("Resumed card " + shortHandle(cardId));
      loadOverview(false);
    }
  }

  function renderTriage(state) {
    const container = document.getElementById("triage-board-container");
    if (!container) return;
    const board = (state && state.board) || {};
    const cards = Array.isArray(board.cards) ? board.cards : [];
    const pending = cards.filter(
      (c) => c && (c.needs_plan_approval || (c.status === "planned" && !c.plan_approved) || c.status === "review"),
    );
    const countBadge = document.getElementById("triage-board-count");
    if (countBadge) {
      countBadge.textContent = String(pending.length);
      countBadge.className = "tab-badge" + (pending.length > 0 ? " alert" : "");
    }
    container.replaceChildren();
    if (!pending.length) {
      container.appendChild(
        make("div", {
          className: "muted",
          text: "No work items awaiting plan approval or review.",
        }),
      );
      return;
    }

    for (const card of pending) {
      const cardId = String(card.id || "");
      const handle = card.short_id || shortHandle(cardId);
      const isReview = card.status === "review";
      const pBadge = privacyBadgeInfo(cardPrivacyScope(card));
      const gatePill = isReview
        ? make("span", { className: "badge ok", text: "Open Review" })
        : make("span", { className: "badge warn", text: "Needs Plan OK" });

      const metaParts = [
        cardBuildRouteLabel(card),
        card.plan_short_id ? `plan: ${card.plan_short_id}` : "",
        card.latest_evidence_short_id ? `evidence: ${card.latest_evidence_short_id}` : "",
        card.updated_at ? fmtTime(card.updated_at) : "",
      ].filter(Boolean);

      const actionButtons = [
        make("button", {
          type: "button",
          className: "btn btn-accent",
          text: isReview ? "Inspect Evidence & Diff" : "Inspect Plan & Details",
          onClick: () => openCardDetail(cardId),
        }),
      ];

      let feedbackRow = null;
      if (!isReview) {
        actionButtons.push(
          make("button", {
            type: "button",
            className: "btn btn-ok",
            text: "✓ OK Plan",
            onClick: async () => {
              const res = await apiRequest(`/ui/board/cards/${encodeURIComponent(cardId)}/approve-plan`, {
                method: "POST",
                body: {},
              });
              if (res) {
                showToast("Approved plan for " + handle);
                loadOverview(false);
              }
            },
          }),
          make("button", {
            type: "button",
            className: "btn btn-warn",
            text: "⏸ Park",
            onClick: async () => {
              const res = await apiRequest(`/ui/board/cards/${encodeURIComponent(cardId)}/park`, {
                method: "POST",
                body: { reason: "paused-in-review" },
              });
              if (res) {
                showToast("Parked " + handle);
                loadOverview(false);
              }
            },
          }),
        );
      } else {
        const fbId = `triage-fb-${handle}`;
        const fbInput = make("input", {
          type: "text",
          className: "input-inline",
          id: fbId,
          placeholder: "Change request feedback…",
          "aria-label": `Feedback for ${handle}`,
        });
        if (triageFeedbackDrafts.has(fbId)) fbInput.value = triageFeedbackDrafts.get(fbId);
        fbInput.addEventListener("input", () => triageFeedbackDrafts.set(fbId, fbInput.value));
        actionButtons.push(
          make("button", {
            type: "button",
            className: "btn btn-ok",
            text: "🚀 Ship",
            onClick: async () => {
              const res = await apiRequest(`/ui/board/cards/${encodeURIComponent(cardId)}/ship`, {
                method: "POST",
                body: {},
              });
              if (res) {
                showToast("Queued ship for " + handle);
                loadOverview(false);
              }
            },
          }),
          make("button", {
            type: "button",
            className: "btn btn-warn",
            text: "↩ Request Changes",
            onClick: async () => {
              const feedback = (fbInput.value || "").trim();
              if (!feedback) {
                showToast("Enter feedback before requesting changes", true);
                fbInput.focus();
                return;
              }
              const res = await apiRequest(`/ui/board/cards/${encodeURIComponent(cardId)}/request-changes`, {
                method: "POST",
                body: { kind: "adjust", feedback },
              });
              if (res) {
                triageFeedbackDrafts.delete(fbId);
                fbInput.value = "";
                showToast("Requested changes on " + handle);
                loadOverview(false);
              }
            },
          }),
          make("button", {
            type: "button",
            className: "btn",
            text: "⏸ Park",
            onClick: async () => {
              const res = await apiRequest(`/ui/board/cards/${encodeURIComponent(cardId)}/park`, {
                method: "POST",
                body: { reason: "paused-in-review" },
              });
              if (res) {
                showToast("Parked " + handle);
                loadOverview(false);
              }
            },
          }),
        );
        feedbackRow = make("div", { className: "req-actions" }, fbInput);
      }

      const itemNode = make(
        "article",
        { className: "req-card", "data-triage-card-id": cardId },
        make(
          "div",
          { className: "req-top" },
          make(
            "div",
            { className: "req-badges" },
            make("span", { className: "badge mono", text: handle }),
            make("span", { className: pBadge.cls, text: pBadge.text }),
            gatePill,
          ),
          make("span", { className: "muted mono", text: metaParts.join(" · ") }),
        ),
        make("h3", { className: "req-title", text: card.title || handle }),
        make("p", {
          className: "req-body",
          text: String(card.description || "").slice(0, 280),
        }),
        feedbackRow,
        make("div", { className: "req-actions" }, ...actionButtons),
      );
      container.appendChild(itemNode);
    }
  }

  function render(state) {
    lastState = state;
    renderBoard({
      state,
      el: make,
      fmtTime,
      scopeFilter,
      onOpenCard: openCardDetail,
      onReorderBacklog: reorderBacklog,
      onQuickResume: quickResume,
    });
    renderTriage(state);
  }

  // Wire toolbar controls & + New Card modal
  const scopeFilterSel = document.getElementById("board-scope-filter") || document.getElementById("board-lane-filter");
  if (scopeFilterSel) {
    scopeFilterSel.addEventListener("change", () => {
      scopeFilter = normalizeScopeFilter(scopeFilterSel.value);
      if (lastState) render(lastState);
    });
  }

  const newModal = document.getElementById("board-new-modal");
  const newBtn = document.getElementById("board-new-card-btn");
  const newForm = document.getElementById("board-new-form");
  const newCancel = document.getElementById("board-new-cancel");
  const newCancelTop = document.getElementById("board-new-cancel-top");

  if (newBtn) {
    newBtn.addEventListener("click", () => {
      if (newForm && typeof newForm.reset === "function") newForm.reset();
      openDialog(newModal);
    });
  }
  if (newCancel) newCancel.addEventListener("click", () => closeDialog(newModal));
  if (newCancelTop) newCancelTop.addEventListener("click", () => closeDialog(newModal));
  if (newForm) {
    newForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const title = (document.getElementById("board-new-title")?.value || "").trim();
      const description = (document.getElementById("board-new-desc")?.value || "").trim();
      const rawScope = document.getElementById("board-new-privacy-scope")?.value
        || document.getElementById("board-new-lane")?.value
        || "private_required";
      const privacyScope = rawScope === "non_private" || rawScope === "CLOUD"
        ? "non_private"
        : "private_required";
      const status = document.getElementById("board-new-status")?.value || "ideas";
      const riskLevel = document.getElementById("board-new-risk")?.value || "low";
      const priority = Number(document.getElementById("board-new-priority")?.value || 100);
      const repoRaw = (document.getElementById("board-new-repo")?.value || "").trim();
      if (!title || !description) {
        showToast("Title and description are required", true);
        return;
      }
      const res = await apiRequest("/ui/board/cards", {
        method: "POST",
        body: {
          title,
          description,
          source: "principal",
          privacy_scope: privacyScope,
          status,
          risk_level: riskLevel,
          priority: Number.isFinite(priority) ? priority : 100,
          repo_path: repoRaw || null,
        },
      });
      if (res && res.card) {
        showToast("Created card " + (res.card.short_id || shortHandle(res.card.id)));
        closeDialog(newModal);
        loadOverview(false);
      }
    });
  }

  const detailClose = document.getElementById("board-detail-close");
  if (detailClose) {
    detailClose.addEventListener("click", () => {
      closeDialog(document.getElementById("board-detail-dialog"));
      currentCardDetail = null;
    });
  }

  return { render, openCardDetail };
}
