const collapsedCallIds = new Set();

function shortHandle(id) {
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

function turnElapsedSecs(turn) {
  if (turn.duration_ms !== null && turn.duration_ms !== undefined) return turn.duration_ms / 1000;
  // A running turn has no duration yet; count from its start time.
  if (turn.status === "running" && turn.started_at) {
    const started = new Date(turn.started_at).getTime();
    if (!isNaN(started)) return Math.max(0, (Date.now() - started) / 1000);
  }
  return null;
}

function fmtTokenCount(val) {
  if (val === null || val === undefined || isNaN(Number(val))) return null;
  const n = Number(val);
  if (n >= 10000) return (n / 1000).toFixed(1).replace(/\.0$/, "") + "k";
  return String(n);
}

function formatTokensSummary(row) {
  const inTok = fmtTokenCount(row.input_tokens);
  const outTok = fmtTokenCount(row.output_tokens);
  if (inTok === null && outTok === null) {
    if (row.tool_calls !== undefined && row.tool_calls !== null) {
      return { text: row.tool_calls + " tools", title: "Tool calls: " + row.tool_calls };
    }
    return { text: "—", title: "" };
  }
  const text = (inTok ?? "0") + " / " + (outTok ?? "0");
  const parts = [];
  if (row.input_tokens !== null && row.input_tokens !== undefined) {
    let inPart = "In: " + row.input_tokens;
    if (row.cached_input_tokens !== null && row.cached_input_tokens !== undefined) {
      inPart += " (cached: " + row.cached_input_tokens + ")";
    }
    parts.push(inPart);
  }
  if (row.output_tokens !== null && row.output_tokens !== undefined) {
    parts.push("Out: " + row.output_tokens);
  }
  if (row.tool_calls !== undefined && row.tool_calls !== null) {
    parts.push("Tools: " + row.tool_calls);
  }
  return { text, title: parts.join(" · ") };
}

function statusBadgeClass(status) {
  const st = String(status || "").toLowerCase();
  if (st === "running") return "badge accent status-running";
  if (st === "done" || st === "completed") return "badge ok";
  if (st === "error" || st === "failed") return "badge bad";
  if (st === "cancelled" || st === "aborted") return "badge warn";
  return "badge";
}

function normalizeRpcTurn(r) {
  const sessionName = r.session || r.name || "—";
  const status = String(r.status || (r.active ? "running" : "done")).toLowerCase();
  const inTok = r.input_tokens !== undefined && r.input_tokens !== null
    ? r.input_tokens
    : (r.uncached_tokens !== undefined ? r.uncached_tokens : null);
  return {
    _kind: "rpc",
    call_id: r.call_id ? String(r.call_id) : ("rpc:" + sessionName + ":" + (r.turn_id ?? "")),
    short_id: r.short_id || (r.turn_id !== undefined && r.turn_id !== null ? ("RPC #" + r.turn_id) : "RPC"),
    parent_call_id: r.parent_call_id || null,
    runner: r.runner || "omp-rpc",
    lane: r.lane || null,
    source: r.source || sessionName,
    caller_type: r.caller_type || null,
    client_id: r.client_id || null,
    model: r.model || "—",
    session_id: r.session_id || null,
    session_name: sessionName,
    status,
    input_tokens: inTok,
    cached_input_tokens: r.cached_input_tokens ?? r.cached_tokens ?? null,
    output_tokens: r.output_tokens ?? null,
    tool_calls: r.tool_calls ?? null,
    duration_ms: r.duration_ms ?? null,
    error_summary: r.error_summary || null,
    started_at: r.started_at || null,
  };
}

function normalizeOneOffTurn(r) {
  const callId = String(r.call_id || "");
  return {
    _kind: "oneoff",
    call_id: callId,
    short_id: r.short_id || shortHandle(callId) || "CL-?",
    parent_call_id: r.parent_call_id || null,
    runner: r.runner || "oneoff",
    lane: r.lane || null,
    source: r.source || "—",
    caller_type: r.caller_type || null,
    client_id: r.client_id || null,
    model: r.model || "—",
    session_id: r.session_id || null,
    session_name: null,
    status: String(r.status || "running").toLowerCase(),
    input_tokens: r.input_tokens ?? null,
    cached_input_tokens: r.cached_input_tokens ?? null,
    output_tokens: r.output_tokens ?? null,
    tool_calls: null,
    duration_ms: r.duration_ms ?? null,
    error_summary: r.error_summary || null,
    started_at: r.started_at || null,
  };
}

function matchesSessionFilter(row, selectedSessionFilter) {
  if (!selectedSessionFilter) return true;
  return (
    row.session_id === selectedSessionFilter ||
    row.session_name === selectedSessionFilter ||
    row.source === selectedSessionFilter ||
    (row.session_name && ("session:" + row.session_name) === selectedSessionFilter) ||
    ("session:" + row.source) === selectedSessionFilter
  );
}

function compareDescTime(a, b) {
  const ta = a.started_at ? new Date(a.started_at).getTime() : 0;
  const tb = b.started_at ? new Date(b.started_at).getTime() : 0;
  if (!isNaN(tb) && !isNaN(ta) && tb !== ta) return tb - ta;
  return String(b.call_id).localeCompare(String(a.call_id));
}

function compareAscTime(a, b) {
  const ta = a.started_at ? new Date(a.started_at).getTime() : 0;
  const tb = b.started_at ? new Date(b.started_at).getTime() : 0;
  if (!isNaN(ta) && !isNaN(tb) && ta !== tb) return ta - tb;
  return String(a.call_id).localeCompare(String(b.call_id));
}

function buildCallTree(rows) {
  const byId = new Map();
  for (const r of rows) {
    if (r.call_id) byId.set(r.call_id, r);
  }
  const childrenMap = new Map();
  const roots = [];
  for (const r of rows) {
    const pid = r.parent_call_id;
    if (pid && pid !== r.call_id && byId.has(pid)) {
      if (!childrenMap.has(pid)) childrenMap.set(pid, []);
      childrenMap.get(pid).push(r);
    } else {
      roots.push(r);
    }
  }
  roots.sort(compareDescTime);
  for (const list of childrenMap.values()) {
    list.sort(compareAscTime);
  }
  return { roots, childrenMap };
}

function setToggleGroupState(buttons) {
  for (const [id, active] of buttons) {
    const btn = document.getElementById(id);
    if (!btn) continue;
    btn.className = "btn" + (active ? " btn-accent" : "");
    btn.setAttribute("aria-pressed", active ? "true" : "false");
  }
}

export function renderSessionsAndTelemetry({
  state,
  el,
  fmtTime,
  fmtDur,
  getSelectedSessionFilter,
  onSelectSessionFilter,
  telemetryFilter = "all",
  telemetryView = "flat",
}) {
  const sTbody = document.getElementById("sessions-tbody");
  if (sTbody) {
    sTbody.replaceChildren();
    const agents = state.agents || [];
    const selectedSessionFilter = getSelectedSessionFilter();
    if (!agents.length) {
      sTbody.appendChild(el("tr", null, el("td", { colspan: 9, className: "empty", text: "No active sessions or agents." })));
    } else {
      for (const ag of agents) {
        const key = ag.session_id || ag.id || "";
        const isSel = selectedSessionFilter && selectedSessionFilter === key;
        const tr = el("tr", {
          className: "clickable" + (isSel ? " selected-row" : ""),
          onClick: () => {
            onSelectSessionFilter(isSel ? null : key);
          },
        },
          el("td", null,
            el("strong", { text: ag.session_title || ag.title || ag.id || "—" }),
            ag.session_id ? el("div", { className: "muted", text: ag.session_id }) : null,
          ),
          el("td", { text: ag.caller_type || ag.type || ag.kind || "—" }),
          el("td", { text: ag.llm || "—" }),
          el("td", null, el("span", { className: "badge " + (ag.status === "active" || ag.status === "running" ? "ok" : ""), text: ag.status || "—" })),
          el("td", { text: ag.pid ? String(ag.pid) : "—" }),
          el("td", { text: (ag.peers_role || "—") + (ag.approver ? " → " + ag.approver : "") }),
          el("td", { text: ag.turn_count !== undefined && ag.turn_count !== null ? String(ag.turn_count) : "—" }),
          el("td", { text: fmtDur(ag.idle_remaining_s) }),
          el("td", { text: ag.cwd || "—" }),
        );
        sTbody.appendChild(tr);
      }
    }
  }

  const selectedSessionFilter = getSelectedSessionFilter();
  const clearBtn = document.getElementById("clear-session-filter");
  const heading = document.getElementById("telemetry-heading");
  if (clearBtn) clearBtn.hidden = !selectedSessionFilter;
  if (heading) {
    heading.textContent = selectedSessionFilter
      ? ("Turn Telemetry · filtered: " + selectedSessionFilter)
      : "Turn Telemetry";
  }

  setToggleGroupState([
    ["telemetry-filter-all", telemetryFilter === "all"],
    ["telemetry-filter-rpc", telemetryFilter === "rpc"],
    ["telemetry-filter-oneoffs", telemetryFilter === "oneoffs"],
    ["telemetry-view-flat", telemetryView === "flat"],
    ["telemetry-view-tree", telemetryView === "tree"],
  ]);

  const rawRpc = Array.isArray(state.rpc_turns)
    ? state.rpc_turns
    : (Array.isArray(state.telemetry) ? state.telemetry : []);
  const rawOneOffs = Array.isArray(state.oneoffs) ? state.oneoffs : [];

  const allRows = [];
  if (telemetryFilter === "all" || telemetryFilter === "rpc") {
    for (const r of rawRpc) {
      if (r && typeof r === "object") allRows.push(normalizeRpcTurn(r));
    }
  }
  if (telemetryFilter === "all" || telemetryFilter === "oneoffs") {
    for (const r of rawOneOffs) {
      if (r && typeof r === "object") allRows.push(normalizeOneOffTurn(r));
    }
  }

  const rows = allRows.filter((row) => matchesSessionFilter(row, selectedSessionFilter));
  rows.sort(compareDescTime);

  const flatWrap = document.getElementById("telemetry-flat-wrap");
  const treeWrap = document.getElementById("telemetry-tree-wrap");
  const isTree = telemetryView === "tree";
  if (flatWrap) flatWrap.hidden = isTree;
  if (treeWrap) treeWrap.hidden = !isTree;

  if (!isTree) {
    const tTbody = document.getElementById("telemetry-tbody");
    if (!tTbody) return;
    tTbody.replaceChildren();
    if (!rows.length) {
      tTbody.appendChild(el("tr", null, el("td", { colspan: 8, className: "empty", text: "No recent turn telemetry." })));
    } else {
      for (const r of rows) {
        const tok = formatTokensSummary(r);
        const runnerCell = el("td", null, el("span", { className: "badge", text: r.runner }));
        if (r.lane) {
          runnerCell.appendChild(document.createTextNode(" "));
          runnerCell.appendChild(el("span", { className: "badge", text: r.lane }));
        }
        const sourceCell = el("td", null, el("div", { text: r.source }));
        if (r.client_id) {
          sourceCell.appendChild(el("div", { className: "muted", text: "client: " + r.client_id }));
        }
        if (r.error_summary) {
          sourceCell.appendChild(el("div", { className: "telemetry-error", text: r.error_summary }));
        }
        tTbody.appendChild(el("tr", null,
          el("td", null, el("code", { text: r.short_id, title: r.call_id })),
          runnerCell,
          sourceCell,
          el("td", null, el("code", { text: r.model })),
          el("td", { text: tok.text, title: tok.title }),
          el("td", { text: fmtDur(turnElapsedSecs(r)) }),
          el("td", null, el("span", {
            className: statusBadgeClass(r.status),
            text: r.status,
            title: r.error_summary || "",
          })),
          el("td", { text: fmtTime(r.started_at) }),
        ));
      }
    }
    return;
  }

  if (!treeWrap) return;
  treeWrap.replaceChildren();
  if (!rows.length) {
    treeWrap.appendChild(el("div", { className: "empty", text: "No recent turn telemetry." }));
    return;
  }

  const { roots, childrenMap } = buildCallTree(rows);
  const visited = new Set();

  function renderBranch(node) {
    if (visited.has(node.call_id)) return null;
    visited.add(node.call_id);

    const children = (childrenMap.get(node.call_id) || []).filter((c) => !visited.has(c.call_id));
    const hasChildren = children.length > 0;
    const isCollapsed = hasChildren && collapsedCallIds.has(node.call_id);
    const tok = formatTokensSummary(node);

    const branch = el("div", { className: "call-tree-branch" });
    let childBox = null;
    let toggleBtn = null;

    if (hasChildren) {
      toggleBtn = el("button", {
        type: "button",
        className: "btn tree-toggle",
        text: isCollapsed ? "▸" : "▾",
        "aria-expanded": isCollapsed ? "false" : "true",
        "aria-label": (isCollapsed ? "Expand " : "Collapse ") + node.short_id,
        onClick: () => {
          if (collapsedCallIds.has(node.call_id)) {
            collapsedCallIds.delete(node.call_id);
          } else {
            collapsedCallIds.add(node.call_id);
          }
          const nowCollapsed = collapsedCallIds.has(node.call_id);
          toggleBtn.textContent = nowCollapsed ? "▸" : "▾";
          toggleBtn.setAttribute("aria-expanded", nowCollapsed ? "false" : "true");
          if (childBox) childBox.hidden = nowCollapsed;
        },
      });
    }

    const row = el("div", { className: "call-tree-row" },
      hasChildren ? toggleBtn : el("span", { className: "tree-leaf-dot", text: "•" }),
      el("span", { className: "badge accent", text: node.short_id, title: node.call_id }),
      el("span", { className: "badge", text: node.runner }),
      node.lane ? el("span", { className: "badge", text: node.lane }) : null,
      el("span", { text: node.source }),
      el("code", { className: "muted", text: node.model }),
      tok.text !== "—" ? el("span", { className: "muted", text: tok.text, title: tok.title }) : null,
      el("span", { className: "muted", text: fmtDur(turnElapsedSecs(node)) }),
      el("span", {
        className: statusBadgeClass(node.status),
        text: node.status,
        title: node.error_summary || "",
      }),
      node.error_summary ? el("span", { className: "telemetry-error", text: node.error_summary }) : null,
    );
    branch.appendChild(row);

    if (hasChildren) {
      childBox = el("div", { className: "call-tree-children", hidden: isCollapsed });
      for (const ch of children) {
        const chNode = renderBranch(ch);
        if (chNode) childBox.appendChild(chNode);
      }
      branch.appendChild(childBox);
    }
    return branch;
  }

  for (const root of roots) {
    const branchNode = renderBranch(root);
    if (branchNode) treeWrap.appendChild(branchNode);
  }
  // If any disconnected cycle remained unvisited, render it cleanly without looping.
  for (const r of rows) {
    if (!visited.has(r.call_id)) {
      const branchNode = renderBranch(r);
      if (branchNode) treeWrap.appendChild(branchNode);
    }
  }
}
