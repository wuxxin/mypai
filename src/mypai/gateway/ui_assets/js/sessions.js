function turnElapsedSecs(turn) {
  if (turn.duration_ms !== null && turn.duration_ms !== undefined) return turn.duration_ms / 1000;
  // A running turn has no duration yet; count from its start time.
  if (turn.status === "running" && turn.started_at) {
    const started = new Date(turn.started_at).getTime();
    if (!isNaN(started)) return Math.max(0, (Date.now() - started) / 1000);
  }
  return null;
}

export function renderSessionsAndTelemetry({
  state,
  el,
  fmtTime,
  fmtDur,
  getSelectedSessionFilter,
  onSelectSessionFilter,
}) {
  const sTbody = document.getElementById("sessions-tbody");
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

  const clearBtn = document.getElementById("clear-session-filter");
  const heading = document.getElementById("telemetry-heading");
  clearBtn.hidden = !selectedSessionFilter;
  heading.textContent = selectedSessionFilter
    ? ("Recent RPC Turn Telemetry · filtered: " + selectedSessionFilter)
    : "Recent RPC Turn Telemetry";

  const tTbody = document.getElementById("telemetry-tbody");
  tTbody.replaceChildren();
  const rows = (state.telemetry || []).filter((row) => {
    if (!selectedSessionFilter) return true;
    return (
      row.session === selectedSessionFilter ||
      row.session_id === selectedSessionFilter ||
      "session:" + row.session === selectedSessionFilter
    );
  });
  if (!rows.length) {
    tTbody.appendChild(el("tr", null, el("td", { colspan: 6, className: "empty", text: "No recent RPC turn telemetry." })));
  } else {
    for (const r of rows) {
      tTbody.appendChild(el("tr", null,
        el("td", { text: r.session || r.name || "—" }),
        el("td", { text: r.turn_id ? String(r.turn_id) : "—" }),
        el("td", null, el("span", { className: "badge", text: r.status || (r.active ? "running" : "done") })),
        el("td", { text: fmtDur(turnElapsedSecs(r)) }),
        el("td", { text: r.tool_calls !== undefined && r.tool_calls !== null ? String(r.tool_calls) : "—" }),
        el("td", { text: fmtTime(r.started_at) }),
      ));
    }
  }
}
