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

const _perCardExpandOverrides = new Map();

export function resetInformExpandOverrides() {
  _perCardExpandOverrides.clear();
}

function buildSubtleMetaText(inf, handle, isUnread, fmtTime) {
  const parts = [handle];
  if (inf.tier && inf.tier !== "info") parts.push(String(inf.tier));
  if (inf.delivery_status) {
    parts.push(
      String(inf.delivery_status) + (inf.routing_target ? " → " + String(inf.routing_target) : ""),
    );
  } else if (inf.routing_target) {
    parts.push("→ " + String(inf.routing_target));
  }
  if (!isUnread) {
    parts.push("✓ Read" + (inf.read_channel ? " (" + inf.read_channel + ")" : ""));
  }
  if (inf.reacted_emoji) parts.push("Reacted " + String(inf.reacted_emoji));
  if (inf.source) parts.push(String(inf.source));
  if (inf.created_at) parts.push(fmtTime(inf.created_at));
  return parts.join(" · ");
}

function primaryInformTitle(inf, handle) {
  const rawTitle = String(inf.title || "").trim();
  if (rawTitle) return rawTitle;
  const firstLine = String(inf.body || "")
    .split(/\r?\n/)
    .map((l) => l.trim())
    .find(Boolean);
  if (firstLine) return firstLine.length > 120 ? firstLine.slice(0, 120) + "…" : firstLine;
  return handle;
}

function extractInformMetadata(inf) {
  if (!inf || !inf.metadata) return {};
  if (typeof inf.metadata === "object") return inf.metadata;
  if (typeof inf.metadata === "string" && inf.metadata.trim().startsWith("{")) {
    try {
      const parsed = JSON.parse(inf.metadata);
      return parsed && typeof parsed === "object" ? parsed : {};
    } catch (e) {}
  }
  return {};
}

export function renderNews({
  state,
  el,
  fmtTime,
  postAction,
  showToast,
  loadOverview,
  informsFilter = "unread",
  informsCollapsed = false,
  onReviewBoardCard = null,
}) {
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

  const collapseBtn = document.getElementById("informs-collapse-toggle-btn");
  if (collapseBtn) {
    collapseBtn.textContent = informsCollapsed ? "⊞ Expand Details" : "⊟ Collapse Details";
    collapseBtn.setAttribute("aria-pressed", informsCollapsed ? "true" : "false");
    collapseBtn.className = "btn" + (informsCollapsed ? " btn-accent" : "");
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
            ? "No unread information items. Switch to All to view read history."
            : "No information items yet.",
        }),
      );
    } else {
      for (const inf of visibleInforms) {
        const isUnread = !inf.read_at;
        const handle = shortHandle(inf.id) || inf.id;
        const isCollapsed = _perCardExpandOverrides.has(inf.id)
          ? !_perCardExpandOverrides.get(inf.id)
          : Boolean(informsCollapsed);

        const card = el("article", {
          className:
            "inform-card" +
            (isUnread ? " unread" : "") +
            (isCollapsed ? " collapsed" : ""),
          "data-inform-id": inf.id,
        });

        const titleText = primaryInformTitle(inf, handle);
        const subtleMeta = buildSubtleMetaText(inf, handle, isUnread, fmtTime);

        const actions = el("div", { className: "inform-actions-inline" });
        if (isUnread && canAct) {
          actions.appendChild(el("button", {
            type: "button",
            className: "btn btn-ok btn-compact",
            text: "✓ Read",
            title: "Mark as read",
            onClick: async (ev) => {
              ev.stopPropagation();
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
              className: "btn btn-compact" + (active ? " btn-accent" : ""),
              text: emoji,
              title: "React " + emoji,
              onClick: async (ev) => {
                ev.stopPropagation();
                const res = await postAction({ action: "react_inform", inform_id: inf.id, emoji });
                if (res) {
                  toast("Reacted " + emoji + " on " + handle);
                  refresh(false);
                }
              },
            }));
          }
        }

        const metaObj = extractInformMetadata(inf);
        const boardCardId = metaObj.board_card_id ? String(metaObj.board_card_id).trim() : "";
        if (boardCardId) {
          actions.appendChild(el("button", {
            type: "button",
            className: "btn btn-accent btn-compact",
            text: "Review",
            title: "Open card in Work Items",
            "data-board-card-id": boardCardId,
            onClick: (ev) => {
              ev.stopPropagation();
              if (typeof onReviewBoardCard === "function") {
                onReviewBoardCard(boardCardId, inf);
              } else {
                window.dispatchEvent(new CustomEvent("mypai:review-board-card", {
                  detail: {
                    card_id: boardCardId,
                    inform_id: inf.id || null,
                    board_gate: metaObj.board_gate || null,
                  },
                }));
              }
            },
          }));
        }

        actions.appendChild(el("button", {
          type: "button",
          className: "btn btn-accent btn-compact",
          text: "💬 Reply in Chat",
          onClick: (ev) => {
            ev.stopPropagation();
            window.dispatchEvent(new CustomEvent("mypai:reply-inform", {
              detail: {
                inform_id: inf.id,
                title: inf.title || "",
                body: inf.body || "",
              },
            }));
          },
        }));

        const headerMain = el(
          "button",
          {
            type: "button",
            className: "inform-header-toggle",
            "aria-expanded": isCollapsed ? "false" : "true",
            title: isCollapsed ? "Expand details" : "Collapse details",
            onClick: () => {
              _perCardExpandOverrides.set(inf.id, isCollapsed);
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
            },
          },
          el("span", { className: "inform-chevron", "aria-hidden": "true", text: isCollapsed ? "▸" : "▾" }),
          inf.tier === "alert"
            ? el("span", { className: "badge bad inform-tier-dot", text: "alert" })
            : null,
          el("span", { className: "inform-title", text: titleText }),
          isCollapsed && inf.created_at
            ? el("span", { className: "inform-meta-inline", text: fmtTime(inf.created_at) })
            : null,
        );

        const headerRow = el("div", { className: "inform-header-row" }, headerMain, actions);
        card.appendChild(headerRow);

        if (!isCollapsed) {
          const details = el("div", { className: "inform-details" });

          if (inf.body) {
            details.appendChild(el("div", { className: "inform-body", text: String(inf.body) }));
          }

          const fields = normalizeFields(inf.fields);
          if (fields.length) {
            const tbody = el("tbody");
            for (const [k, v] of fields) {
              tbody.appendChild(el("tr", null, el("th", { text: k }), el("td", { text: v })));
            }
            details.appendChild(el("table", { className: "a2ui-kv inform-fields" }, tbody));
          }

          const attNode = renderAttachmentsNode(inf, el);
          if (attNode) details.appendChild(attNode);

          if (inf.ui_surface && typeof inf.ui_surface === "object") {
            const surfNode = renderUiSurface(inf.ui_surface, { el, readOnly: true });
            if (surfNode) details.appendChild(surfNode);
          }

          const footerParts = [subtleMeta];
          if (inf.session_title || inf.session_id) {
            const sText = (inf.session_title || "Session") + (inf.session_id ? " (" + inf.session_id + ")" : "");
            footerParts.push("Session: " + sText);
          }
          details.appendChild(
            el("div", {
              className: "inform-meta-subtle",
              text: footerParts.join(" · "),
              title: inf.routing_reason ? "Routing: " + inf.routing_reason : inf.id,
            }),
          );

          card.appendChild(details);
        }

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
