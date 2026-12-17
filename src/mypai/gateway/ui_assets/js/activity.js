export function renderActivity({ state, el, fmtTime }) {
  const dTbody = document.getElementById("digest-tbody");
  dTbody.replaceChildren();
  const deferred = state.deferred_notifications || [];
  if (!deferred.length) {
    dTbody.appendChild(el("tr", null, el("td", { colspan: 5, className: "empty", text: "Deferred digest queue is empty." })));
  } else {
    for (const n of deferred) {
      const text = (n.title ? n.title + " — " : "") + (n.body || "");
      dTbody.appendChild(el("tr", null,
        el("td", { text: fmtTime(n.created_at) }),
        el("td", { text: n.source || "—" }),
        el("td", null, el("span", { className: "badge", text: n.priority || "normal" })),
        el("td", { text: text }),
        el("td", { text: n.session_title || n.session_id || "—" }),
      ));
    }
  }

  const eTbody = document.getElementById("events-tbody");
  eTbody.replaceChildren();
  const q = (document.getElementById("activity-search").value || "").trim().toLowerCase();
  const events = (state.events || []).filter((ev) => {
    if (!q) return true;
    const hay = [ev.event_kind, ev.channel, ev.source, ev.summary, ev.session_title, ev.session_id].join(" ").toLowerCase();
    return hay.includes(q);
  });
  if (!events.length) {
    eTbody.appendChild(el("tr", null, el("td", { colspan: 6, className: "empty", text: "No routing or notification events." })));
  } else {
    for (const ev of events) {
      eTbody.appendChild(el("tr", null,
        el("td", { text: fmtTime(ev.created_at) }),
        el("td", null, el("span", { className: "badge", text: ev.event_kind || "event" })),
        el("td", { text: ev.channel || "—" }),
        el("td", { text: ev.source || "—" }),
        el("td", { text: ev.session_title || ev.session_id || "—" }),
        el("td", { text: ev.summary || "—" }),
      ));
    }
  }
}
