export function renderProcesses({ state, el, hostSnapshotLoaded }) {
  const uTbody = document.getElementById("units-tbody");
  uTbody.replaceChildren();
  const units = state.mypai_units;
  const uSummary = document.getElementById("units-summary");
  if (!units) {
    uSummary.textContent = hostSnapshotLoaded ? "Desktop bridge unavailable" : "Click Refresh or open tab to load";
    uTbody.appendChild(el("tr", null, el("td", { colspan: 6, className: "empty", text: "No systemd unit snapshot loaded." })));
  } else {
    const s = units.summary || {};
    const activeCnt = s.active_services !== undefined ? s.active_services : (s.active || 0);
    const totalCnt = s.total_services !== undefined ? s.total_services : activeCnt;
    uSummary.textContent = activeCnt + "/" + totalCnt + " active · " + (s.total_memory_mib || 0) + " MiB total";
    const allUnits = [
      ...(units.targets || []).map((u) => ({ ...u, _kind: "target" })),
      ...(units.services || []).map((u) => ({ ...u, _kind: "service" })),
      ...(units.timers || []).map((u) => ({ ...u, _kind: "timer" })),
      ...(units.slices || []).map((u) => ({ ...u, _kind: "slice" })),
    ];
    for (const u of allUnits) {
      const ok = u.active_state === "active";
      const sched = u.next_elapse || u.slice || "—";
      uTbody.appendChild(el("tr", null,
        el("td", null, el("code", { text: u.id || u.name || "—" })),
        el("td", { text: u._kind }),
        el("td", null, el("span", { className: "badge " + (ok ? "ok" : "warn"), text: (u.active_state || "?") + (u.sub_state ? " (" + u.sub_state + ")" : "") })),
        el("td", { text: u.main_pid ? String(u.main_pid) : "—" }),
        el("td", { text: u.memory_mib !== null && u.memory_mib !== undefined ? (u.memory_mib + " MiB") : "—" }),
        el("td", { text: sched }),
      ));
    }
  }

  const pBox = document.getElementById("procs-container");
  pBox.replaceChildren();
  const procs = state.mypai_procs;
  const pSummary = document.getElementById("procs-summary");
  if (!procs) {
    pSummary.textContent = "";
    pBox.appendChild(el("div", { className: "empty", text: "No cgroup process tree loaded." }));
  } else {
    const ps = procs.summary || {};
    const procCnt = ps.total_processes !== undefined ? ps.total_processes : (ps.process_count || 0);
    const unitCnt = ps.unit_count !== undefined ? (" · " + ps.unit_count + " units") : "";
    pSummary.textContent = procCnt + " procs" + unitCnt + " · " + (ps.total_rss_mib || 0) + " MiB RSS";

    const rawTree = procs.tree;
    const byUnitMeta = procs.by_unit || {};
    const grouped = new Map();
    if (Array.isArray(rawTree)) {
      for (const node of rawTree) {
        if (!node || typeof node !== "object") continue;
        const uname = node.unit || procs.slice || "mypai.slice";
        if (!grouped.has(uname)) grouped.set(uname, []);
        grouped.get(uname).push(node);
      }
    } else if (rawTree && typeof rawTree === "object") {
      for (const [uname, nodes] of Object.entries(rawTree)) {
        grouped.set(uname, Array.isArray(nodes) ? nodes : [nodes]);
      }
    }

    const unitNames = Array.from(grouped.keys()).sort();
    if (!unitNames.length) {
      pBox.appendChild(el("div", { className: "empty", text: "No processes in slice." }));
    } else {
      const appendNodes = (parentEl, nodes, depth) => {
        if (!Array.isArray(nodes)) return;
        for (const n of nodes) {
          if (!n || typeof n !== "object") continue;
          const indent = "  ".repeat(depth) + (depth > 0 ? "└─ " : "");
          const line = el("div", { className: "proc-line" },
            indent + "[" + n.pid + "] " + (n.comm || "?") + " (" + (n.rss_mib || 0) + " MiB) ",
            el("span", { className: "proc-cmd", text: n.cmdline || "" }),
          );
          parentEl.appendChild(line);
          if (Array.isArray(n.children) && n.children.length) appendNodes(parentEl, n.children, depth + 1);
        }
      };
      for (const unitName of unitNames) {
        const meta = byUnitMeta[unitName];
        const titleText = meta
          ? (unitName + " · " + meta.count + " proc" + (meta.count === 1 ? "" : "s") + " · " + meta.rss_mib + " MiB")
          : unitName;
        const grp = el("div", { className: "proc-unit-group" },
          el("div", { className: "proc-unit-title", text: titleText }),
        );
        appendNodes(grp, grouped.get(unitName) || [], 0);
        pBox.appendChild(grp);
      }
    }
  }
}

export function renderInference({ state, el }) {
  const inf = state.inference || {};
  const link = document.getElementById("inference-ui-link");
  if (inf.ui_url) link.href = inf.ui_url;

  const meta = document.getElementById("inference-meta");
  meta.replaceChildren(
    el("span", { className: "pill" },
      el("span", { className: "dot " + (inf.skipped ? "" : (inf.ok ? "ok" : "bad")) }),
      el("span", { text: inf.skipped ? "Not probed yet" : (inf.ok ? "Online" : "Offline") }),
    ),
    inf.latency_ms !== null && inf.latency_ms !== undefined
      ? el("span", { className: "pill", text: "Latency: " + inf.latency_ms + " ms" })
      : null,
    inf.count !== null && inf.count !== undefined
      ? el("span", { className: "pill", text: "Models: " + inf.count })
      : null,
  );

  const tbody = document.getElementById("inference-tbody");
  tbody.replaceChildren();
  const models = inf.models || [];
  if (!models.length) {
    tbody.appendChild(el("tr", null, el("td", { colspan: 3, className: "empty", text: inf.skipped ? "Click Refresh to probe :21080/v1/models." : "No models reported by :21080." })));
  } else {
    for (const m of models) {
      tbody.appendChild(el("tr", null,
        el("td", null, el("code", { text: m.id })),
        el("td", { text: m.owned_by || "local" }),
        el("td", { text: m.object || "model" }),
      ));
    }
  }
}
