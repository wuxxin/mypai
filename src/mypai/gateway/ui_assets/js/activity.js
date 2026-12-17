import { renderUiSurface } from "./a2ui.js";

const INLINE_IMAGE_MIMES = new Set([
  "image/png",
  "image/jpeg",
  "image/gif",
  "image/webp",
  "image/avif",
  "image/bmp",
  "image/tiff",
]);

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

function safeAttachmentUrl(attId) {
  const raw = String(attId || "").trim();
  if (!raw || !/^[A-Za-z0-9_-]+$/.test(raw)) return null;
  return "/ui/attachments/" + encodeURIComponent(raw);
}

function normalizeAttachments(inf) {
  const byId = new Map();
  if (Array.isArray(inf.attachment_records)) {
    for (const rec of inf.attachment_records) {
      if (rec && typeof rec === "object" && rec.id) {
        byId.set(String(rec.id), rec);
      }
    }
  }
  const raw = Array.isArray(inf.attachments) ? inf.attachments : [];
  if (raw.length === 0 && byId.size > 0) {
    return Array.from(byId.values());
  }
  const out = [];
  const seen = new Set();
  for (const item of raw) {
    if (item && typeof item === "object" && item.id) {
      const id = String(item.id);
      if (seen.has(id)) continue;
      seen.add(id);
      out.push(Object.assign({}, byId.get(id) || {}, item));
    } else if (typeof item === "string" && item.trim()) {
      const id = item.trim();
      if (seen.has(id)) continue;
      seen.add(id);
      out.push(byId.get(id) || { id, filename: shortHandle(id) || id, mime_type: "" });
    }
  }
  return out;
}

function normalizeFields(rawFields) {
  if (Array.isArray(rawFields)) {
    return rawFields
      .filter((entry) => Array.isArray(entry) && entry.length >= 2)
      .map((entry) => [String(entry[0] ?? ""), String(entry[1] ?? "")]);
  }
  if (rawFields && typeof rawFields === "object") {
    return Object.entries(rawFields).map(([k, v]) => [String(k), String(v ?? "")]);
  }
  return [];
}

function tierBadgeClass(tier) {
  if (tier === "alert") return "badge bad";
  if (tier === "work_complete") return "badge accent";
  return "badge";
}

function deliveryBadgeClass(status) {
  if (status === "delivered") return "badge ok";
  if (status === "queued_desktop" || status === "queued_messenger") return "badge warn";
  if (status === "failed") return "badge bad";
  return "badge";
}

function renderAttachmentsNode(inf, el) {
  const list = normalizeAttachments(inf);
  if (!list.length) return null;
  const wrap = el("div", { className: "inform-attachments" });
  for (const att of list) {
    const url = safeAttachmentUrl(att.id);
    if (!url) continue;
    const filename = String(att.filename || shortHandle(att.id) || att.id);
    const mime = String(att.mime_type || "").split(";")[0].trim().toLowerCase();
    if (INLINE_IMAGE_MIMES.has(mime)) {
      wrap.appendChild(
        el("a", { href: url, target: "_blank", rel: "noopener", title: filename },
          el("img", { className: "inform-thumb", src: url, alt: filename, loading: "lazy" }),
        ),
      );
    } else if (mime.startsWith("audio/")) {
      wrap.appendChild(
        el("div", { className: "inform-media-item" },
          el("audio", { className: "inform-media", controls: true, preload: "none", src: url }),
          el("a", { className: "muted", href: url, download: filename, text: filename }),
        ),
      );
    } else if (mime.startsWith("video/")) {
      wrap.appendChild(
        el("div", { className: "inform-media-item" },
          el("video", { className: "inform-media", controls: true, preload: "none", src: url }),
          el("a", { className: "muted", href: url, download: filename, text: filename }),
        ),
      );
    } else {
      wrap.appendChild(
        el("a", { className: "btn inform-att-link", href: url, download: filename, text: "📎 " + filename }),
      );
    }
  }
  return wrap.childNodes.length ? wrap : null;
}

export function renderNews({ state, el, fmtTime, postAction, showToast, loadOverview, informsFilter = "unread" }) {
  const toast = typeof showToast === "function" ? showToast : () => {};
  const refresh = typeof loadOverview === "function" ? loadOverview : () => {};
  const canAct = typeof postAction === "function";

  const showUnreadOnly = informsFilter !== "all";
  const unreadFilterBtn = document.getElementById("informs-filter-unread");
  const allFilterBtn = document.getElementById("informs-filter-all");
  if (unreadFilterBtn) {
    unreadFilterBtn.className = "btn" + (showUnreadOnly ? " btn-accent" : "");
    unreadFilterBtn.setAttribute("aria-pressed", showUnreadOnly ? "true" : "false");
  }
  if (allFilterBtn) {
    allFilterBtn.className = "btn" + (!showUnreadOnly ? " btn-accent" : "");
    allFilterBtn.setAttribute("aria-pressed", !showUnreadOnly ? "true" : "false");
  }

  const allInforms = state.informs || [];
  const unreadCount = allInforms.filter((i) => !i.read_at && i.delivery_status !== "suppressed").length;
  const markAllBtn = document.getElementById("mark-all-read-btn");
  if (markAllBtn) {
    markAllBtn.disabled = unreadCount === 0;
  }

  const wcBtn = document.getElementById("work-complete-toggle-btn");
  if (wcBtn) {
    const enabled = state.work_complete_enabled !== false;
    wcBtn.textContent = "Work Complete: " + (enabled ? "ON" : "OFF");
    wcBtn.setAttribute("aria-pressed", enabled ? "true" : "false");
    wcBtn.className = "btn " + (enabled ? "btn-ok" : "");
  }

  const informsBox = document.getElementById("informs-container");
  if (informsBox) {
    informsBox.replaceChildren();
    const visibleInforms = showUnreadOnly
      ? allInforms.filter((i) => !i.read_at && i.delivery_status !== "suppressed")
      : allInforms;
    if (!visibleInforms.length) {
      informsBox.appendChild(
        el("div", {
          className: "empty",
          text: showUnreadOnly && allInforms.length > 0
            ? "No unread informs. Switch to All to view read history."
            : "No informs yet.",
        }),
      );
    } else {
      for (const inf of visibleInforms) {
        const isUnread = !inf.read_at;
        const handle = shortHandle(inf.id) || inf.id;
        const card = el("article", { className: "inform-card" + (isUnread ? " unread" : "") });

        const meta = el("div", { className: "inform-meta" },
          el("span", { className: "badge accent", text: handle, title: inf.id }),
          el("span", { className: tierBadgeClass(inf.tier), text: inf.tier || "info" }),
          inf.delivery_status
            ? el("span", { className: deliveryBadgeClass(inf.delivery_status), text: inf.delivery_status })
            : null,
          inf.routing_target
            ? el("span", {
                className: "badge",
                text: "→ " + inf.routing_target,
                title: inf.routing_reason ? "Reason: " + inf.routing_reason : "",
              })
            : null,
          isUnread
            ? el("span", { className: "badge accent", text: "Unread" })
            : el("span", {
                className: "badge ok",
                text: "✓ Read" + (inf.read_channel ? " · " + inf.read_channel : ""),
                title: fmtTime(inf.read_at),
              }),
          inf.reacted_emoji
            ? el("span", { className: "badge ok", text: "Reacted " + inf.reacted_emoji })
            : null,
          inf.source ? el("span", { className: "muted", text: inf.source }) : null,
          inf.created_at ? el("span", { className: "muted", text: fmtTime(inf.created_at) }) : null,
        );
        card.appendChild(meta);

        if (inf.session_title || inf.session_id) {
          const sText = (inf.session_title || "Session") + (inf.session_id ? " (" + inf.session_id + ")" : "");
          card.appendChild(el("div", { className: "muted", text: "Session: " + sText }));
        }

        if (inf.title) {
          card.appendChild(el("div", { className: "inform-title", text: String(inf.title) }));
        }
        if (inf.body) {
          card.appendChild(el("div", { className: "inform-body", text: String(inf.body) }));
        }

        const fields = normalizeFields(inf.fields);
        if (fields.length) {
          const tbody = el("tbody");
          for (const [k, v] of fields) {
            tbody.appendChild(el("tr", null, el("th", { text: k }), el("td", { text: v })));
          }
          card.appendChild(el("table", { className: "a2ui-kv inform-fields" }, tbody));
        }

        const attNode = renderAttachmentsNode(inf, el);
        if (attNode) card.appendChild(attNode);

        if (inf.ui_surface && typeof inf.ui_surface === "object") {
          const surfNode = renderUiSurface(inf.ui_surface, { el, readOnly: true });
          if (surfNode) card.appendChild(surfNode);
        }

        const actions = el("div", { className: "inform-actions" });
        if (isUnread && canAct) {
          actions.appendChild(el("button", {
            type: "button",
            className: "btn btn-ok",
            text: "✓ Mark Read",
            onClick: async () => {
              const res = await postAction({ action: "mark_inform_read", inform_id: inf.id });
              if (res) {
                toast("Marked " + handle + " read");
                refresh(false);
              }
            },
          }));
        }

        if (canAct && (inf.interaction_mode === "confirm" || inf.interaction_mode === "reactions")) {
          const mapKeys = inf.reaction_actions && typeof inf.reaction_actions === "object"
            ? Object.keys(inf.reaction_actions)
            : [];
          const emojis = inf.interaction_mode === "confirm"
            ? Array.from(new Set(["👍", "👎", ...mapKeys]))
            : mapKeys;
          for (const emoji of emojis) {
            const active = inf.reacted_emoji === emoji;
            actions.appendChild(el("button", {
              type: "button",
              className: "btn" + (active ? " btn-accent" : ""),
              text: emoji,
              title: "React " + emoji,
              onClick: async () => {
                const res = await postAction({ action: "react_inform", inform_id: inf.id, emoji });
                if (res) {
                  toast("Reacted " + emoji + " on " + handle);
                  refresh(false);
                }
              },
            }));
          }
        }

        actions.appendChild(el("button", {
          type: "button",
          className: "btn btn-accent",
          text: "💬 Reply in Chat",
          onClick: () => {
            window.dispatchEvent(new CustomEvent("mypai:reply-inform", {
              detail: {
                inform_id: inf.id,
                title: inf.title || "",
                body: inf.body || "",
              },
            }));
          },
        }));

        card.appendChild(actions);
        informsBox.appendChild(card);
      }
    }
  }

  const allEvents = state.events || [];
  const countEl = document.getElementById("audit-events-count");
  if (countEl) {
    countEl.textContent = String(allEvents.length);
  }

  const eTbody = document.getElementById("events-tbody");
  if (!eTbody) return;
  eTbody.replaceChildren();
  const searchEl = document.getElementById("news-search");
  const q = ((searchEl && searchEl.value) || "").trim().toLowerCase();
  const events = allEvents.filter((ev) => {
    if (!q) return true;
    const hay = [
      ev.event_kind,
      ev.channel,
      ev.source,
      ev.caller_type,
      ev.summary,
      ev.session_title,
      ev.session_id,
    ].join(" ").toLowerCase();
    return hay.includes(q);
  });
  if (!events.length) {
    eTbody.appendChild(el("tr", null, el("td", { colspan: 6, className: "empty", text: "No routing or audit events." })));
  } else {
    for (const ev of events) {
      const sourceCell = el("td", null, el("span", { text: ev.source || "—" }));
      if (ev.caller_type) {
        sourceCell.appendChild(document.createTextNode(" "));
        sourceCell.appendChild(el("span", { className: "badge", text: ev.caller_type }));
      }
      eTbody.appendChild(el("tr", null,
        el("td", { text: fmtTime(ev.created_at) }),
        el("td", null, el("span", { className: "badge", text: ev.event_kind || "event" })),
        el("td", { text: ev.channel || "—" }),
        sourceCell,
        el("td", { text: ev.session_title || ev.session_id || "—" }),
        el("td", { text: ev.summary || "—" }),
      ));
    }
  }
}
