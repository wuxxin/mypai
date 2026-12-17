export function renderApprovalsAndHistory({
  state,
  el,
  trackedInput,
  inputValues,
  postAction,
  showToast,
  loadOverview,
  fmtTime,
}) {
  const box = document.getElementById("open-requests-container");
  box.replaceChildren();
  const reqs = state.open_requests || [];
  const liveIds = new Set(reqs.flatMap((r) => ["req-note-" + r.id, "req-answer-" + r.id]));
  for (const id of Array.from(inputValues.keys())) {
    if (!liveIds.has(id)) inputValues.delete(id);
  }
  if (!reqs.length) {
    box.appendChild(el("div", { className: "empty", text: "No pending or parked approvals or questions." }));
  } else {
    for (const req of reqs) {
      const isHigh = req.risk === "high";
      const card = el("article", { className: "req-card" + (isHigh ? " high-risk" : "") });
      const meta = el("div", { className: "req-meta" },
        el("span", { className: "badge accent", text: req.id }),
        el("span", { className: "badge " + (req.status === "parked" ? "warn" : "ok"), text: req.status }),
        el("span", { className: "badge " + (isHigh ? "bad" : ""), text: req.kind + (isHigh ? " · HIGH-RISK" : "") }),
        req.source ? el("span", { className: "muted", text: "from " + req.source }) : null,
        req.llm ? el("span", { className: "badge", text: req.llm }) : null,
      );
      card.appendChild(meta);

      if (req.session_title || req.session_id) {
        const sText = (req.session_title || "Session") + (req.session_id ? " (" + req.session_id + ")" : "");
        card.appendChild(el("div", { className: "muted", text: "Session: " + sText }));
      }
      card.appendChild(el("div", { className: "req-title", text: req.title || req.id }));
      if (req.summary) {
        card.appendChild(el("div", { className: "req-summary", text: req.summary }));
      }

      const actions = el("div", { className: "req-actions" });
      if (req.kind === "approval") {
        const noteInput = trackedInput("input", "req-note-" + req.id, { className: "input-inline", type: "text", placeholder: "Optional note…" });
        actions.appendChild(noteInput);
        actions.appendChild(el("button", {
          type: "button", className: "btn btn-ok", text: "✓ Approve Once",
          onClick: async () => {
            const res = await postAction({ action: "approve", request_id: req.id, note: noteInput.value || null });
            if (res) { showToast("Approved " + req.id); loadOverview(false); }
          },
        }));
        actions.appendChild(el("button", {
          type: "button", className: "btn btn-bad", text: "✕ Deny",
          onClick: async () => {
            const res = await postAction({ action: "deny", request_id: req.id, note: noteInput.value || null });
            if (res) { showToast("Denied " + req.id); loadOverview(false); }
          },
        }));
        actions.appendChild(el("button", {
          type: "button", className: "btn btn-warn", text: "⏸ Park",
          onClick: async () => {
            const res = await postAction({ action: "park", request_id: req.id });
            if (res) { showToast("Parked " + req.id); loadOverview(false); }
          },
        }));
        actions.appendChild(el("button", {
          type: "button", className: "btn", text: "Cancel",
          onClick: async () => {
            const res = await postAction({ action: "cancel_approval", request_id: req.id });
            if (res) { showToast("Cancelled " + req.id); loadOverview(false); }
          },
        }));
      } else {
        const opts = Array.isArray(req.options) ? req.options : [];
        for (const opt of opts) {
          actions.appendChild(el("button", {
            type: "button", className: "btn btn-accent", text: String(opt),
            onClick: async () => {
              const res = await postAction({ action: "answer_ask", request_id: req.id, selected_options: [String(opt)], answer: String(opt) });
              if (res) { showToast("Answered " + req.id); loadOverview(false); }
            },
          }));
        }
        const ansInput = trackedInput("input", "req-answer-" + req.id, { className: "input-inline", type: "text", placeholder: "Type answer…" });
        actions.appendChild(ansInput);
        actions.appendChild(el("button", {
          type: "button", className: "btn btn-ok", text: "Answer",
          onClick: async () => {
            const val = ansInput.value.trim();
            if (!val) { showToast("Enter an answer first", true); return; }
            const res = await postAction({ action: "answer_ask", request_id: req.id, answer: val });
            if (res) { showToast("Answered " + req.id); loadOverview(false); }
          },
        }));
        actions.appendChild(el("button", {
          type: "button", className: "btn btn-warn", text: "⏸ Park",
          onClick: async () => {
            const res = await postAction({ action: "park", request_id: req.id });
            if (res) { showToast("Parked " + req.id); loadOverview(false); }
          },
        }));
        actions.appendChild(el("button", {
          type: "button", className: "btn", text: "Cancel",
          onClick: async () => {
            const res = await postAction({ action: "cancel_ask", request_id: req.id });
            if (res) { showToast("Cancelled " + req.id); loadOverview(false); }
          },
        }));
      }
      card.appendChild(actions);
      box.appendChild(card);
    }
  }

  const hTbody = document.getElementById("history-tbody");
  hTbody.replaceChildren();
  const filter = document.getElementById("history-filter").value;
  const items = (state.recent_history || []).filter((it) => filter === "all" || it.status === filter);
  if (!items.length) {
    hTbody.appendChild(el("tr", null, el("td", { colspan: 8, className: "empty", text: "No resolved items match the filter." })));
  } else {
    for (const it of items) {
      const stCls = it.status === "approved" || it.status === "answered" ? "ok" : (it.status === "denied" ? "bad" : "warn");
      const sessLbl = it.session_title || it.session_id || "—";
      hTbody.appendChild(el("tr", null,
        el("td", null, el("code", { text: it.id })),
        el("td", { text: it.kind }),
        el("td", null, el("span", { className: "badge " + stCls, text: it.status })),
        el("td", { text: it.title || "—" }),
        el("td", { text: sessLbl }),
        el("td", { text: it.resolved_by || "—" }),
        el("td", { text: it.note || "—" }),
        el("td", { text: fmtTime(it.resolved_at) }),
      ));
    }
  }
}
