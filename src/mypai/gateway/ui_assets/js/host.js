function setFilterPillState(buttons) {
  for (const [id, active] of buttons) {
    const btn = document.getElementById(id);
    if (!btn) continue;
    btn.className = "btn" + (active ? " btn-accent" : "");
    btn.setAttribute("aria-pressed", active ? "true" : "false");
  }
}

function fmtCompactNum(val) {
  if (val === null || val === undefined || isNaN(Number(val))) return "0";
  const n = Number(val);
  if (n >= 1_000_000) return (n / 1_000_000).toFixed(2).replace(/\.?0+$/, "") + "M";
  if (n >= 10_000) return (n / 1_000).toFixed(1).replace(/\.0$/, "") + "k";
  return n.toLocaleString();
}

function fmtMiB(mib) {
  if (mib === null || mib === undefined || isNaN(Number(mib))) return "0 MiB";
  const n = Number(mib);
  if (n >= 1024) return (n / 1024).toFixed(1).replace(/\.0$/, "") + " GiB (" + Math.round(n) + " MiB)";
  return Math.round(n) + " MiB";
}

function fmtTempC(val) {
  if (val === null || val === undefined || isNaN(Number(val))) return "—";
  return Math.round(Number(val) * 10) / 10 + "°C";
}

function tempBadgeClass(val) {
  if (val === null || val === undefined || isNaN(Number(val))) return "badge";
  const t = Number(val);
  if (t >= 95) return "badge bad";
  if (t >= 80) return "badge warn";
  return "badge ok";
}

function collectGroupUnits(units) {
  if (!units || typeof units !== "object") return [];
  return [
    ...(units.targets || []).map((u) => ({ ...u, _kind: "target" })),
    ...(units.services || []).map((u) => ({ ...u, _kind: "service" })),
    ...(units.timers || []).map((u) => ({ ...u, _kind: "timer" })),
    ...(units.slices || []).map((u) => ({ ...u, _kind: "slice" })),
  ];
}

function renderProcTreeNodes(parentEl, nodes, depth, el) {
  if (!Array.isArray(nodes)) return;
  for (const n of nodes) {
    if (!n || typeof n !== "object") continue;
    const indent = "  ".repeat(depth) + (depth > 0 ? "└─ " : "");
    const line = el("div", { className: "proc-line" },
      indent + "[" + n.pid + "] " + (n.comm || "?") + " (" + (n.rss_mib || 0) + " MiB) ",
      el("span", { className: "proc-cmd", text: n.cmdline || "" }),
    );
    parentEl.appendChild(line);
    if (Array.isArray(n.children) && n.children.length) {
      renderProcTreeNodes(parentEl, n.children, depth + 1, el);
    }
  }
}

function renderSliceProcessGroup(group, el) {
  const procs = group.data;
  const sliceWrap = el("div", { className: "proc-slice-group", "data-proc-group": group.key });
  const ps = (procs && procs.summary) || {};
  const procCnt = ps.total_processes !== undefined ? ps.total_processes : (ps.process_count || 0);
  const unitCnt = ps.unit_count !== undefined ? ps.unit_count : 0;
  const rssMib = ps.total_rss_mib || 0;

  sliceWrap.appendChild(el("div", { className: "proc-slice-header" },
    el("span", { text: group.label }),
    el("span", { className: "muted", text: procCnt + " procs · " + unitCnt + " units · " + rssMib + " MiB RSS" }),
  ));

  if (procs && procs.ok === false && (!procs.tree || !procs.tree.length)) {
    sliceWrap.appendChild(el("div", { className: "empty", text: procs.error || "Slice inactive or unavailable." }));
    return sliceWrap;
  }

  const rawTree = procs ? procs.tree : null;
  const byUnitMeta = (procs && procs.by_unit) || {};
  const grouped = new Map();
  if (Array.isArray(rawTree)) {
    for (const node of rawTree) {
      if (!node || typeof node !== "object") continue;
      const uname = node.unit || (procs && procs.slice) || group.sliceName;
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
    sliceWrap.appendChild(el("div", { className: "empty", text: "No processes in slice." }));
  } else {
    for (const unitName of unitNames) {
      const meta = byUnitMeta[unitName];
      const titleText = meta
        ? (unitName + " · " + meta.count + " proc" + (meta.count === 1 ? "" : "s") + " · " + meta.rss_mib + " MiB")
        : unitName;
      const grp = el("div", { className: "proc-unit-group" },
        el("div", { className: "proc-unit-title", text: titleText }),
      );
      renderProcTreeNodes(grp, grouped.get(unitName) || [], 0, el);
      sliceWrap.appendChild(grp);
    }
  }
  return sliceWrap;
}

export function renderProcesses({ state, el, hostSnapshotLoaded, procsFilter = "all" }) {
  const filter = procsFilter === "mypai" || procsFilter === "inference" ? procsFilter : "all";
  setFilterPillState([
    ["procs-filter-all", filter === "all"],
    ["procs-filter-mypai", filter === "mypai"],
    ["procs-filter-inference", filter === "inference"],
  ]);

  const host = (state && state.host) || {};
  const mypaiUnits = host.mypai || (state && state.mypai_units) || null;
  const infUnits = host.local_inference || (state && state.local_inference_units) || null;
  const mypaiProcs = host.procs || (state && state.mypai_procs) || null;
  const infProcs = host.local_inference_procs || (state && state.local_inference_procs) || null;

  const uTbody = document.getElementById("units-tbody");
  const uSummary = document.getElementById("units-summary");
  if (uTbody && uSummary) {
    uTbody.replaceChildren();
    const unitGroups = [];
    if ((filter === "all" || filter === "mypai") && mypaiUnits) {
      unitGroups.push({ key: "mypai", label: "MyPAI (mypai.target)", data: mypaiUnits });
    }
    if ((filter === "all" || filter === "inference") && infUnits) {
      unitGroups.push({ key: "inference", label: "Local Inference (local-inference.target)", data: infUnits });
    }

    if (!unitGroups.length) {
      uSummary.textContent = hostSnapshotLoaded ? "Desktop bridge unavailable" : "Open tab to load";
      uTbody.appendChild(el("tr", null, el("td", { colspan: 6, className: "empty", text: "No systemd unit snapshot loaded." })));
    } else {
      let totalActive = 0;
      let totalSvcs = 0;
      let totalMem = 0;
      for (const grp of unitGroups) {
        const s = grp.data.summary || {};
        const activeCnt = s.active_services !== undefined ? s.active_services : (s.active || 0);
        const totalCnt = s.total_services !== undefined ? s.total_services : activeCnt;
        const memMib = Number(s.total_memory_mib || 0);
        totalActive += activeCnt;
        totalSvcs += totalCnt;
        totalMem += memMib;

        const grpSummaryText = activeCnt + "/" + totalCnt + " active · " + (Math.round(memMib * 10) / 10) + " MiB";
        uTbody.appendChild(el("tr", { className: "proc-group-row", "data-unit-group": grp.key },
          el("td", { colspan: 6, text: grp.label + " — " + grpSummaryText }),
        ));

        const rows = collectGroupUnits(grp.data);
        if (!rows.length) {
          uTbody.appendChild(el("tr", null,
            el("td", { colspan: 6, className: "empty", text: grp.data.error || "No units discovered for " + grp.label }),
          ));
        } else {
          for (const u of rows) {
            const ok = u.active_state === "active";
            const bad = u.active_state === "failed";
            const badgeTone = ok ? "ok" : (bad ? "bad" : "warn");
            const sched = u.next_elapse || u.slice || "—";
            uTbody.appendChild(el("tr", null,
              el("td", null, el("code", { text: u.id || u.name || "—" })),
              el("td", { text: u._kind }),
              el("td", null, el("span", { className: "badge " + badgeTone, text: (u.active_state || "?") + (u.sub_state ? " (" + u.sub_state + ")" : "") })),
              el("td", { text: u.main_pid ? String(u.main_pid) : "—" }),
              el("td", { text: u.memory_mib !== null && u.memory_mib !== undefined ? (u.memory_mib + " MiB") : "—" }),
              el("td", { text: sched }),
            ));
          }
        }
      }
      uSummary.textContent = totalActive + "/" + totalSvcs + " active · " + (Math.round(totalMem * 10) / 10) + " MiB total";
    }
  }

  const pBox = document.getElementById("procs-container");
  const pSummary = document.getElementById("procs-summary");
  if (pBox && pSummary) {
    pBox.replaceChildren();
    const procGroups = [];
    if ((filter === "all" || filter === "mypai") && mypaiProcs) {
      procGroups.push({ key: "mypai", label: "MyPAI (mypai.slice)", sliceName: "mypai.slice", data: mypaiProcs });
    }
    if ((filter === "all" || filter === "inference") && infProcs) {
      procGroups.push({ key: "inference", label: "Local Inference (local-inference.slice)", sliceName: "local-inference.slice", data: infProcs });
    }

    if (!procGroups.length) {
      pSummary.textContent = "";
      pBox.appendChild(el("div", { className: "empty", text: "No cgroup process tree loaded." }));
    } else {
      let totalProcs = 0;
      let totalUnits = 0;
      let totalRss = 0;
      for (const grp of procGroups) {
        const ps = grp.data.summary || {};
        totalProcs += ps.total_processes !== undefined ? ps.total_processes : (ps.process_count || 0);
        totalUnits += ps.unit_count !== undefined ? ps.unit_count : 0;
        totalRss += Number(ps.total_rss_mib || 0);
        pBox.appendChild(renderSliceProcessGroup(grp, el));
      }
      pSummary.textContent = totalProcs + " procs · " + totalUnits + " units · " + (Math.round(totalRss * 10) / 10) + " MiB RSS";
    }
  }
}

function renderS3HookStatus({ s3, hostSnapshotLoaded, el, fmtTime }) {
  const pill = document.getElementById("inference-s3-status");
  const details = document.getElementById("inference-s3-details");
  if (pill) {
    pill.replaceChildren();
    let dotCls = "dot";
    let labelText = hostSnapshotLoaded ? "S3 Hook: Unavailable" : "S3 Hook: Not probed";
    if (s3 && typeof s3 === "object") {
      if (s3.installed && s3.executable !== false && s3.freeze_dropin_ok) {
        dotCls = "dot ok";
        labelText = "S3 Hook: Ready";
      } else if (s3.installed) {
        dotCls = "dot warn";
        labelText = "S3 Hook: Partial";
      } else {
        dotCls = "dot bad";
        labelText = "S3 Hook: Not Installed";
      }
    }
    pill.appendChild(el("span", { className: dotCls }));
    pill.appendChild(el("span", { text: labelText }));
  }

  if (details) {
    details.replaceChildren();
    if (!s3 || typeof s3 !== "object") return;
    const freezeText = s3.freeze_dropin_ok
      ? "Freeze drop-in: OK"
      : ("Freeze drop-in: Missing" + (s3.freeze_dropin_checked ? ` (${s3.freeze_dropin_ok_count ?? 0}/${s3.freeze_dropin_checked})` : ""));
    details.appendChild(el("span", {
      className: "badge " + (s3.installed && s3.executable !== false ? "ok" : (s3.installed ? "warn" : "bad")),
      text: s3.installed ? (s3.executable === false ? "Sleep script not executable" : "Sleep script installed") : "Sleep script missing",
      title: s3.script_path || "",
    }));
    details.appendChild(el("span", {
      className: "badge " + (s3.freeze_dropin_ok ? "ok" : "warn"),
      text: freezeText,
    }));
    if (s3.marker_dir) {
      details.appendChild(el("span", {
        className: "badge " + (s3.marker_present ? "accent" : ""),
        text: "Marker: " + (s3.marker_present ? "Present" : "Idle"),
        title: s3.marker_dir,
      }));
    }
    if (s3.last_reclaim_ts) {
      const tsLabel = typeof fmtTime === "function" ? fmtTime(s3.last_reclaim_ts) : String(s3.last_reclaim_ts);
      details.appendChild(el("span", { className: "muted", text: "Last reclaim: " + tsLabel }));
    }
  }
}

function renderGpuCards({ gpus, hostSnapshotLoaded, el }) {
  const box = document.getElementById("inference-gpus");
  const summary = document.getElementById("inference-gpu-summary");
  if (!box) return;
  box.replaceChildren();

  if (!Array.isArray(gpus) || !gpus.length) {
    if (summary) summary.textContent = hostSnapshotLoaded ? "No AMD/DRM GPUs detected" : "Open Inference tab to load";
    box.appendChild(el("div", {
      className: "empty",
      text: hostSnapshotLoaded ? "No GPU telemetry reported by host inspector." : "Open Inference tab to load live GPU sysfs telemetry.",
    }));
    return;
  }

  let totalUsedMib = 0;
  let totalCapMib = 0;
  for (const g of gpus) {
    const usedMib = g.vram_used_mib !== null && g.vram_used_mib !== undefined
      ? Number(g.vram_used_mib)
      : (g.vram_used_bytes ? Number(g.vram_used_bytes) / (1024 * 1024) : 0);
    const totalMib = g.vram_total_mib !== null && g.vram_total_mib !== undefined
      ? Number(g.vram_total_mib)
      : (g.vram_total_bytes ? Number(g.vram_total_bytes) / (1024 * 1024) : 0);
    totalUsedMib += usedMib;
    totalCapMib += totalMib;

    const pct = totalMib > 0 ? Math.min(100, Math.round((usedMib / totalMib) * 100)) : 0;
    const fillTone = pct >= 90 ? "bad" : (pct >= 75 ? "warn" : "");
    const roleRaw = String(g.role || "").toLowerCase();
    const roleLabel = roleRaw === "dgpu" ? "dGPU" : (roleRaw === "igpu" ? "iGPU" : (g.role || "GPU"));

    const cardNode = el("article", { className: "gpu-card", "data-gpu-card": g.card || "" },
      el("div", { className: "gpu-card-header" },
        el("span", { className: "gpu-card-title", text: g.name || g.card || "GPU" }),
        el("span", { className: "gpu-badges" },
          el("span", { className: "badge " + (roleRaw === "dgpu" ? "accent" : ""), text: roleLabel }),
          g.card ? el("span", { className: "badge", text: g.card }) : null,
        ),
      ),
      el("div", { className: "vram-bar-wrap" },
        el("div", { className: "vram-bar-label" },
          el("span", { className: "muted", text: "VRAM" }),
          el("span", { text: fmtMiB(usedMib) + " / " + fmtMiB(totalMib) + " (" + pct + "%)" }),
        ),
        el("div", { className: "vram-bar-track", role: "progressbar", "aria-valuenow": pct, "aria-valuemin": 0, "aria-valuemax": 100 },
          el("div", { className: "vram-bar-fill" + (fillTone ? " " + fillTone : ""), style: "width:" + pct + "%" }),
        ),
      ),
      el("div", { className: "gpu-metrics-row" },
        el("span", {
          className: "badge",
          text: "Busy: " + (g.gpu_busy_percent !== null && g.gpu_busy_percent !== undefined ? g.gpu_busy_percent + "%" : "—"),
        }),
        el("span", { className: tempBadgeClass(g.temp_edge_c), text: "Edge: " + fmtTempC(g.temp_edge_c) }),
        el("span", { className: tempBadgeClass(g.temp_junction_c), text: "Junction: " + fmtTempC(g.temp_junction_c) }),
      ),
      (g.vendor_id || g.device_id)
        ? el("div", { className: "muted", text: "PCI ID: " + (g.vendor_id || "?") + ":" + (g.device_id || "?") })
        : null,
    );
    box.appendChild(cardNode);
  }
  if (summary) {
    summary.textContent = gpus.length + " GPU" + (gpus.length === 1 ? "" : "s") + " · " + fmtMiB(totalUsedMib) + " / " + fmtMiB(totalCapMib) + " VRAM";
  }
}

export function renderInference({ state, el, hostSnapshotLoaded, fmtTime }) {
  const host = (state && state.host) || {};
  const infHost = host.inference_host || (state && state.inference_host) || {};
  const infRouter = host.inference_router || (state && state.inference_router) || {};
  const inf = (state && state.inference) || {};

  const link = document.getElementById("inference-ui-link");
  const uiUrl = infRouter.ui_url || inf.ui_url || "http://127.0.0.1:21080/ui";
  if (link) {
    link.href = uiUrl;
    if (typeof link.setAttribute === "function") link.setAttribute("href", uiUrl);
  }

  const models = Array.isArray(infRouter.models) && infRouter.models.length
    ? infRouter.models
    : (Array.isArray(inf.models) ? inf.models : []);
  const modelCount = models.length || (inf.count ?? null);

  const meta = document.getElementById("inference-meta");
  if (meta) {
    const routerSkipped = infRouter.ok === undefined && Boolean(inf.skipped);
    const routerOk = infRouter.ok !== undefined ? Boolean(infRouter.ok) : Boolean(inf.ok);
    const routerDegraded = Boolean(infRouter.degraded || infRouter.status === "degraded");
    const statusDot = routerSkipped ? "" : (routerOk ? (routerDegraded ? "warn" : "ok") : "bad");
    const statusLabel = routerSkipped
      ? "Not probed yet"
      : (routerOk ? (routerDegraded ? "Degraded" : "Online") : "Offline");
    const latency = infRouter.latency_ms !== undefined && infRouter.latency_ms !== null
      ? infRouter.latency_ms
      : inf.latency_ms;
    const slots = infRouter.slots;
    const usage = infRouter.usage_24h;

    meta.replaceChildren(
      el("span", { className: "pill" },
        el("span", { className: "dot " + statusDot }),
        el("span", { text: "Router: " + statusLabel }),
      ),
      latency !== null && latency !== undefined
        ? el("span", { className: "pill", text: "Latency: " + latency + " ms" })
        : null,
      modelCount !== null && modelCount !== undefined
        ? el("span", { className: "pill", text: "Models: " + modelCount })
        : null,
      slots && typeof slots === "object" && (slots.total !== undefined || slots.available !== undefined)
        ? el("span", {
            className: "pill",
            text: "Chat Slots: " + (slots.active ?? 0) + "/" + (slots.total ?? ((slots.active ?? 0) + (slots.available ?? 0))) + " active",
          })
        : null,
      usage && usage.calls_active !== undefined
        ? el("span", { className: "pill", text: "Active Calls: " + usage.calls_active })
        : null,
    );
  }

  renderS3HookStatus({ s3: infHost.s3_hook || null, hostSnapshotLoaded, el, fmtTime });
  renderGpuCards({ gpus: infHost.gpus || [], hostSnapshotLoaded, el });

  const bTbody = document.getElementById("inference-backends-tbody");
  const bSummary = document.getElementById("inference-backends-summary");
  if (bTbody) {
    bTbody.replaceChildren();
    const backends = Array.isArray(infRouter.backends) ? infRouter.backends : [];
    if (!backends.length) {
      if (bSummary) bSummary.textContent = "";
      bTbody.appendChild(el("tr", null, el("td", {
        colspan: 6,
        className: "empty",
        text: hostSnapshotLoaded ? "No backend roles reported by :21080." : "Open Inference tab to load backend health.",
      })));
    } else {
      const enabledList = backends.filter((b) => b && b.enabled !== false);
      const onlineList = enabledList.filter((b) => b && (b.online || b.status === "online"));
      if (bSummary) {
        bSummary.textContent = onlineList.length + "/" + enabledList.length + " enabled online";
      }
      for (const b of backends) {
        const st = String(b.status || (b.enabled === false ? "disabled" : (b.online ? "online" : "offline"))).toLowerCase();
        const stCls = st === "online" ? "ok" : (st === "disabled" ? "" : "bad");
        bTbody.appendChild(el("tr", null,
          el("td", null, el("code", { text: b.role || "—" })),
          el("td", null, el("span", { className: "badge " + stCls, text: st })),
          el("td", { text: b.port !== null && b.port !== undefined ? String(b.port) : "—" }),
          el("td", null, el("code", { text: b.alias || "—" })),
          el("td", { text: (b.active_calls ?? 0) + " active / " + fmtCompactNum(b.calls_24h ?? 0) + " calls" }),
          el("td", { text: fmtCompactNum(b.tokens_24h ?? 0) }),
        ));
      }
    }
  }

  const tbody = document.getElementById("inference-tbody");
  const mSummary = document.getElementById("inference-models-summary");
  if (tbody) {
    tbody.replaceChildren();
    if (mSummary) {
      mSummary.textContent = models.length ? (models.length + " model" + (models.length === 1 ? "" : "s")) : "";
    }
    if (!models.length) {
      tbody.appendChild(el("tr", null, el("td", {
        colspan: 3,
        className: "empty",
        text: inf.skipped && !hostSnapshotLoaded ? "Open Inference tab to probe :21080/v1/models." : "No models reported by :21080.",
      })));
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

  const uBox = document.getElementById("inference-usage-summary");
  const uPeriod = document.getElementById("inference-usage-period");
  if (uBox) {
    uBox.replaceChildren();
    const u = infRouter.usage_24h;
    if (!u || typeof u !== "object") {
      if (uPeriod) uPeriod.textContent = "";
      uBox.appendChild(el("div", {
        className: "empty",
        text: hostSnapshotLoaded ? "No 24h usage summary available." : "Open Inference tab to load 24h usage summary.",
      }));
    } else {
      if (uPeriod) uPeriod.textContent = "Last 24h · :21080";
      const kpis = [
        { label: "Calls", val: fmtCompactNum(u.calls ?? 0), sub: (u.calls_active ?? 0) + " active" },
        { label: "Input Tokens", val: fmtCompactNum(u.input_tokens ?? 0), sub: "uncached" },
        { label: "Cached Input", val: fmtCompactNum(u.cached_input_tokens ?? 0), sub: (Number(u.cache_pct || 0).toFixed(1)) + "% hit" },
        { label: "Output Tokens", val: fmtCompactNum(u.output_tokens ?? 0), sub: "total " + fmtCompactNum(u.total_tokens ?? 0) },
        { label: "Duration", val: (Math.round(Number(u.total_duration_s || 0) * 10) / 10) + "s", sub: "cumulative" },
        { label: "Errors", val: String(u.errors ?? 0), sub: "est. $" + Number(u.estimated_cost_usd || 0).toFixed(4) },
      ];
      for (const k of kpis) {
        uBox.appendChild(el("div", { className: "usage-kpi-card" },
          el("span", { className: "usage-kpi-label", text: k.label }),
          el("span", { className: "usage-kpi-val", text: k.val }),
          el("span", { className: "usage-kpi-sub", text: k.sub }),
        ));
      }
    }
  }
}
