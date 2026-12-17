const SAFE_INLINE_IMAGE_MIMES = new Set([
  "image/png",
  "image/jpeg",
  "image/gif",
  "image/webp",
  "image/avif",
  "image/bmp",
  "image/tiff",
]);

function channelBadgeText(ch) {
  const c = String(ch || "ui").toLowerCase();
  if (c === "messenger" || c === "signal") return "📱 messenger";
  if (c === "terminal") return "⌨️ terminal";
  return "🖥️ ui";
}

function shortInformHandle(id) {
  const s = String(id || "");
  if (s.startsWith("IN-") && s.length > 10) {
    return "IN-" + s.slice(-4);
  }
  return s;
}

function safeAttachmentUrl(attId) {
  const id = String(attId || "").trim();
  if (!id || id.includes("/") || id.includes("\\") || id.includes("..")) {
    return null;
  }
  return "/ui/attachments/" + encodeURIComponent(id);
}

function isInlineImage(att) {
  const mime = String(att.mime_type || "").split(";")[0].trim().toLowerCase();
  return Boolean(att.is_image) || SAFE_INLINE_IMAGE_MIMES.has(mime);
}

function basename(p) {
  const parts = String(p || "").split(/[\\/]/);
  return parts[parts.length - 1] || String(p || "");
}

export function initChat({ el, fmtTime, csrfToken, showToast, activateChatTab }) {
  const messagesEl = document.getElementById("chat-messages");
  const loadMoreBtn = document.getElementById("chat-load-more-btn");
  const streamStatusEl = document.getElementById("chat-stream-status");
  const replyBannerEl = document.getElementById("chat-reply-banner");
  const pendingAttachmentsEl = document.getElementById("chat-pending-attachments");
  const formEl = document.getElementById("chat-form");
  const fileInputEl = document.getElementById("chat-file-input");
  const inputEl = document.getElementById("chat-input");
  const modeSelectEl = document.getElementById("chat-mode-select");
  const sendBtnEl = document.getElementById("chat-send-btn");

  let earliestTurnId = null;
  let hasMore = false;
  let turnsLoaded = false;
  let loadingTurns = false;
  let unreadWhileHidden = 0;

  let pendingAttachments = [];
  let replyInform = null;
  let replyInformInjected = false;

  const renderedTurnIds = new Set();
  const pendingOptimistic = [];
  let streamingAssistantEl = null;
  let streamingBodyEl = null;
  let streamingText = "";

  function updateStreamStatus(text, tone) {
    if (!streamStatusEl) return;
    const dotCls =
      tone === "active" ? "dot ok" : tone === "warn" ? "dot warn" : tone === "bad" ? "dot bad" : "dot";
    streamStatusEl.replaceChildren(
      el("span", { className: dotCls }),
      el("span", { text: text || "Idle" }),
    );
  }

  function updateLoadMoreBtn() {
    if (!loadMoreBtn) return;
    loadMoreBtn.disabled = loadingTurns || !hasMore;
    if (loadingTurns) {
      loadMoreBtn.textContent = "Loading…";
    } else if (!turnsLoaded || hasMore) {
      loadMoreBtn.textContent = "Load earlier";
    } else {
      loadMoreBtn.textContent = "Start of history";
    }
  }

  function scrollToBottom(force) {
    if (!messagesEl) return;
    const distFromBottom = messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight;
    if (force || distFromBottom < 140) {
      messagesEl.scrollTop = messagesEl.scrollHeight;
    }
  }

  function clearEmptyPlaceholder() {
    if (!messagesEl) return;
    const empty = messagesEl.querySelector(".chat-empty-state");
    if (empty) empty.remove();
  }

  function ensureEmptyPlaceholder() {
    if (!messagesEl || messagesEl.children.length > 0) return;
    messagesEl.appendChild(
      el("div", { className: "empty chat-empty-state", text: "No chat messages yet." }),
    );
  }

  function renderAttachments(attachments) {
    if (!Array.isArray(attachments) || !attachments.length) return null;
    const wrap = el("div", { className: "inform-attachments" });
    for (const raw of attachments) {
      if (typeof raw === "string") {
        const url = safeAttachmentUrl(raw);
        if (!url) continue;
        wrap.appendChild(
          el("a", { className: "badge", href: url, download: raw, text: "📎 " + raw }),
        );
        continue;
      }
      if (!raw || typeof raw !== "object") continue;
      if (raw.id) {
        const url = safeAttachmentUrl(raw.id);
        if (!url) continue;
        const name = String(raw.filename || raw.id);
        const mime = String(raw.mime_type || "").split(";")[0].trim().toLowerCase();
        if (isInlineImage(raw)) {
          wrap.appendChild(
            el(
              "a",
              { href: url, target: "_blank", rel: "noopener", title: name },
              el("img", { className: "inform-thumb", src: url, alt: name, loading: "lazy" }),
            ),
          );
        } else if (mime.startsWith("audio/")) {
          wrap.appendChild(
            el(
              "div",
              { className: "chat-attachment-media" },
              el("audio", { controls: true, preload: "none", src: url }),
              el("a", { className: "muted", href: url, download: name, text: name }),
            ),
          );
        } else if (mime.startsWith("video/")) {
          wrap.appendChild(
            el(
              "div",
              { className: "chat-attachment-media" },
              el("video", { className: "inform-thumb", controls: true, preload: "none", src: url }),
              el("a", { className: "muted", href: url, download: name, text: name }),
            ),
          );
        } else {
          wrap.appendChild(
            el("a", { className: "badge", href: url, download: name, text: "📎 " + name }),
          );
        }
      } else if (raw.file_path) {
        wrap.appendChild(
          el("span", { className: "badge", text: "📎 " + basename(raw.file_path) }),
        );
      }
    }
    return wrap.children.length ? wrap : null;
  }

  function buildTurnNode({ id, role, source_channel, content, created_at, attachments, streaming }) {
    const isPrincipal = String(role || "").toLowerCase() === "principal";
    const cls =
      "chat-msg " + (isPrincipal ? "role-principal" : "role-assistant") + (streaming ? " streaming" : "");
    const meta = el(
      "div",
      { className: "chat-msg-meta" },
      el("strong", { text: isPrincipal ? "Principal" : "Assistant" }),
      el("span", { className: "badge", text: channelBadgeText(source_channel) }),
      el("span", { className: "muted", text: streaming && !created_at ? "streaming…" : fmtTime(created_at) }),
    );
    const body = el("div", { className: "chat-msg-body", text: content || "" });
    const attNode = renderAttachments(attachments);
    const node = el("article", { className: cls }, meta, body, attNode);
    if (id !== null && id !== undefined) {
      node.dataset.turnId = String(id);
    }
    return { node, meta, body };
  }

  function renderPendingAttachments() {
    if (!pendingAttachmentsEl) return;
    pendingAttachmentsEl.replaceChildren();
    for (let i = 0; i < pendingAttachments.length; i++) {
      const att = pendingAttachments[i];
      const idx = i;
      const chip = el(
        "span",
        { className: "badge accent" },
        el("span", { text: (att.filename || att.id) + " (" + att.id + ")" }),
        el("button", {
          type: "button",
          className: "btn",
          text: "✕",
          "aria-label": "Remove attachment " + (att.filename || att.id),
          onClick: () => {
            pendingAttachments.splice(idx, 1);
            renderPendingAttachments();
          },
        }),
      );
      pendingAttachmentsEl.appendChild(chip);
    }
  }

  function clearReplyInform() {
    replyInform = null;
    replyInformInjected = false;
    if (!replyBannerEl) return;
    replyBannerEl.replaceChildren();
    replyBannerEl.hidden = true;
    replyBannerEl.style.display = "none";
  }

  function setReplyInform(detail) {
    if (!detail || !detail.inform_id) {
      clearReplyInform();
      return;
    }
    replyInform = {
      inform_id: String(detail.inform_id),
      title: String(detail.title || ""),
      body: String(detail.body || ""),
    };
    replyInformInjected = false;
    if (replyBannerEl) {
      const snippetRaw = replyInform.body.replace(/\s+/g, " ").trim();
      const snippet = snippetRaw.length > 140 ? snippetRaw.slice(0, 140) + "…" : snippetRaw;
      const labelText =
        "Replying to " +
        shortInformHandle(replyInform.inform_id) +
        (replyInform.title ? " · " + replyInform.title : "") +
        (snippet ? " — " + snippet : "");
      replyBannerEl.replaceChildren(
        el("span", { className: "badge accent", text: shortInformHandle(replyInform.inform_id), title: replyInform.inform_id }),
        el("span", { className: "muted", text: labelText }),
        el("button", {
          type: "button",
          className: "btn",
          text: "✕ Dismiss",
          onClick: clearReplyInform,
        }),
      );
      replyBannerEl.hidden = false;
      replyBannerEl.style.display = "";
    }
    if (activateChatTab) activateChatTab();
    if (inputEl) inputEl.focus();
  }

  async function loadTurns({ beforeId = null, append = false } = {}) {
    if (loadingTurns) return;
    const effBeforeId =
      beforeId !== null && beforeId !== undefined ? beforeId : append ? earliestTurnId : null;
    loadingTurns = true;
    updateLoadMoreBtn();
    try {
      let url = "/ui/chat/turns?limit=50";
      if (effBeforeId !== null && effBeforeId !== undefined) {
        url += "&before_id=" + encodeURIComponent(String(effBeforeId));
      }
      const resp = await fetch(url, { credentials: "same-origin", cache: "no-store" });
      if (resp.status === 401) {
        window.location.href = "/ui/login";
        return;
      }
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        if (showToast) showToast(err.error || "Failed to load chat turns (HTTP " + resp.status + ")", true);
        return;
      }
      const data = await resp.json();
      const turns = Array.isArray(data.turns) ? data.turns : [];
      hasMore = Boolean(data.has_more);
      turnsLoaded = true;

      if (!append && (beforeId === null || beforeId === undefined)) {
        renderedTurnIds.clear();
        pendingOptimistic.length = 0;
        earliestTurnId = null;
        const frag = document.createDocumentFragment();
        for (const t of turns) {
          if (t.id !== null && t.id !== undefined) {
            renderedTurnIds.add(t.id);
            if (earliestTurnId === null || t.id < earliestTurnId) earliestTurnId = t.id;
          }
          frag.appendChild(buildTurnNode(t).node);
        }
        messagesEl.replaceChildren(frag);
        if (streamingAssistantEl) {
          messagesEl.appendChild(streamingAssistantEl);
        }
        ensureEmptyPlaceholder();
        scrollToBottom(true);
      } else {
        clearEmptyPlaceholder();
        const prevHeight = messagesEl.scrollHeight;
        const prevTop = messagesEl.scrollTop;
        const frag = document.createDocumentFragment();
        for (const t of turns) {
          if (t.id !== null && t.id !== undefined) {
            if (renderedTurnIds.has(t.id)) continue;
            renderedTurnIds.add(t.id);
            if (earliestTurnId === null || t.id < earliestTurnId) earliestTurnId = t.id;
          }
          frag.appendChild(buildTurnNode(t).node);
        }
        messagesEl.insertBefore(frag, messagesEl.firstChild);
        ensureEmptyPlaceholder();
        messagesEl.scrollTop = prevTop + (messagesEl.scrollHeight - prevHeight);
      }
      if (data.next_before_id !== null && data.next_before_id !== undefined) {
        if (earliestTurnId === null || data.next_before_id < earliestTurnId) {
          earliestTurnId = data.next_before_id;
        }
      }
    } catch (err) {
      if (showToast) showToast("Error loading chat: " + err.message, true);
    } finally {
      loadingTurns = false;
      updateLoadMoreBtn();
    }
  }

  function appendOrUpdateAssistantTurn({ turnId, sourceChannel, reply, attachments, ts }) {
    if (turnId !== null && turnId !== undefined && renderedTurnIds.has(turnId)) {
      if (streamingAssistantEl && !streamingText) {
        streamingAssistantEl.remove();
      }
      streamingAssistantEl = null;
      streamingBodyEl = null;
      streamingText = "";
      return;
    }
    clearEmptyPlaceholder();
    const finalText = reply !== undefined && reply !== null && reply !== "" ? String(reply) : streamingText;
    if (streamingAssistantEl) {
      streamingAssistantEl.classList.remove("streaming");
      const metaEl = streamingAssistantEl.querySelector(".chat-msg-meta");
      if (metaEl) {
        metaEl.replaceChildren(
          el("strong", { text: "Assistant" }),
          el("span", { className: "badge", text: channelBadgeText(sourceChannel || "ui") }),
          el("span", { className: "muted", text: fmtTime(ts || new Date().toISOString()) }),
        );
      }
      if (streamingBodyEl) {
        streamingBodyEl.textContent = finalText;
      }
      const attNode = renderAttachments(attachments);
      if (attNode) {
        streamingAssistantEl.appendChild(attNode);
      }
      if (turnId !== null && turnId !== undefined) {
        streamingAssistantEl.dataset.turnId = String(turnId);
        renderedTurnIds.add(turnId);
      }
    } else {
      const built = buildTurnNode({
        id: turnId,
        role: "assistant",
        source_channel: sourceChannel || "ui",
        content: finalText,
        created_at: ts || new Date().toISOString(),
        attachments: attachments || [],
      });
      messagesEl.appendChild(built.node);
      if (turnId !== null && turnId !== undefined) {
        renderedTurnIds.add(turnId);
      }
    }
    streamingAssistantEl = null;
    streamingBodyEl = null;
    streamingText = "";
    scrollToBottom(false);
  }

  function handleChatEvent(payload) {
    if (!payload || typeof payload !== "object") return;
    const type = String(payload.type || "");
    if (type === "chat_turn_start") {
      const turnId = payload.turn_id;
      if (turnId !== null && turnId !== undefined && renderedTurnIds.has(turnId)) {
        updateStreamStatus("Thinking…", "active");
        return;
      }
      clearEmptyPlaceholder();
      const ch = payload.source_channel || "messenger";
      if (ch === "ui" && pendingOptimistic.length > 0) {
        const opt = pendingOptimistic.shift();
        if (turnId !== null && turnId !== undefined) {
          opt.node.dataset.turnId = String(turnId);
          renderedTurnIds.add(turnId);
        }
        if (payload.ts) {
          const metaEl = opt.node.querySelector(".chat-msg-meta");
          if (metaEl) {
            metaEl.replaceChildren(
              el("strong", { text: "Principal" }),
              el("span", { className: "badge", text: channelBadgeText(ch) }),
              el("span", { className: "muted", text: fmtTime(payload.ts) }),
            );
          }
        }
      } else {
        const built = buildTurnNode({
          id: turnId,
          role: "principal",
          source_channel: ch,
          content: payload.text || "",
          created_at: payload.ts,
          attachments: payload.attachments || [],
        });
        messagesEl.appendChild(built.node);
        if (turnId !== null && turnId !== undefined) {
          renderedTurnIds.add(turnId);
        }
        scrollToBottom(false);
      }
      updateStreamStatus("Thinking…", "active");
      return;
    }

    if (type === "chat_delta") {
      clearEmptyPlaceholder();
      if (!streamingAssistantEl) {
        streamingText = "";
        const built = buildTurnNode({
          id: null,
          role: "assistant",
          source_channel: payload.source_channel || "ui",
          content: "",
          created_at: payload.ts || null,
          streaming: true,
        });
        streamingAssistantEl = built.node;
        streamingBodyEl = built.body;
        messagesEl.appendChild(streamingAssistantEl);
      }
      streamingText += String(payload.delta || "");
      if (streamingBodyEl) {
        streamingBodyEl.textContent = streamingText;
      }
      updateStreamStatus("Streaming…", "active");
      scrollToBottom(false);
      return;
    }

    if (type === "chat_tool_status") {
      const toolName = String(payload.tool || "tool");
      const status = String(payload.status || "");
      updateStreamStatus("Tool: " + toolName + (status ? " (" + status + ")" : ""), "warn");
      return;
    }

    if (type === "chat_turn_done") {
      appendOrUpdateAssistantTurn({
        turnId: payload.turn_id,
        sourceChannel: payload.source_channel || "ui",
        reply: payload.reply,
        attachments: payload.attachments || [],
        ts: payload.ts,
      });
      updateStreamStatus("Idle", "idle");
      const tabChat = document.getElementById("tab-chat");
      const badgeChat = document.getElementById("badge-chat");
      if (tabChat && badgeChat && tabChat.getAttribute("aria-selected") !== "true") {
        unreadWhileHidden += 1;
        const curTurns = Number.parseInt(badgeChat.textContent || "", 10);
        if (Number.isFinite(curTurns) && badgeChat.dataset.unreadOnly !== "1") {
          badgeChat.textContent = String(curTurns + 1);
        } else {
          badgeChat.textContent = String(unreadWhileHidden);
          badgeChat.dataset.unreadOnly = "1";
        }
        badgeChat.className = "tab-badge alert";
      }
      return;
    }

    if (type === "chat_error") {
      if (streamingAssistantEl) {
        if (!streamingText) {
          streamingAssistantEl.remove();
        } else {
          streamingAssistantEl.classList.remove("streaming");
        }
      }
      streamingAssistantEl = null;
      streamingBodyEl = null;
      streamingText = "";
      updateStreamStatus("Error", "bad");
      if (showToast) showToast(String(payload.error || "Chat turn failed"), true);
    }
  }

  async function handleFileUpload(files) {
    if (!files || !files.length) return;
    for (const file of Array.from(files)) {
      const fd = new FormData();
      fd.append("file", file);
      try {
        const resp = await fetch("/ui/chat/attachments", {
          method: "POST",
          credentials: "same-origin",
          headers: { "X-UI-CSRF": csrfToken },
          body: fd,
        });
        if (resp.status === 401) {
          window.location.href = "/ui/login";
          return;
        }
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          if (showToast) showToast(data.error || "Attachment upload failed (HTTP " + resp.status + ")", true);
          continue;
        }
        const att = data.attachment || data;
        if (att && att.id && !pendingAttachments.some((x) => x.id === att.id)) {
          pendingAttachments.push(att);
          renderPendingAttachments();
        }
      } catch (err) {
        if (showToast) showToast("Attachment upload failed: " + err.message, true);
      }
    }
    if (fileInputEl) fileInputEl.value = "";
  }

  async function handleSubmit(ev) {
    if (ev) ev.preventDefault();
    const text = inputEl ? inputEl.value.trim() : "";
    const attachmentIds = pendingAttachments.map((a) => a.id);
    const savedAttachments = pendingAttachments.slice();
    const savedInform = replyInform ? Object.assign({}, replyInform) : null;
    const informId = savedInform && !replyInformInjected ? savedInform.inform_id : null;
    const mode = modeSelectEl ? modeSelectEl.value || "prompt" : "prompt";

    if (!text && !attachmentIds.length && !informId) return;

    if (inputEl) inputEl.value = "";
    pendingAttachments = [];
    renderPendingAttachments();
    if (informId) {
      replyInformInjected = true;
    }

    clearEmptyPlaceholder();
    const previewText = text || (informId ? "[Reply to " + shortInformHandle(informId) + "]" : "");
    const optBuilt = buildTurnNode({
      id: null,
      role: "principal",
      source_channel: "ui",
      content: previewText,
      created_at: new Date().toISOString(),
      attachments: savedAttachments,
    });
    const optEntry = { node: optBuilt.node };
    pendingOptimistic.push(optEntry);
    messagesEl.appendChild(optBuilt.node);
    scrollToBottom(true);
    updateStreamStatus("Sending…", "active");

    try {
      const resp = await fetch("/ui/chat/turns", {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-UI-CSRF": csrfToken,
        },
        body: JSON.stringify({
          text,
          attachment_ids: attachmentIds,
          source_channel: "ui",
          inform_id: informId,
          mode,
        }),
      });
      if (resp.status === 401) {
        window.location.href = "/ui/login";
        return;
      }
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        const idx = pendingOptimistic.indexOf(optEntry);
        if (idx !== -1) pendingOptimistic.splice(idx, 1);
        optBuilt.node.remove();
        ensureEmptyPlaceholder();
        if (inputEl && !inputEl.value) inputEl.value = text;
        if (!pendingAttachments.length && savedAttachments.length) {
          pendingAttachments = savedAttachments;
          renderPendingAttachments();
        }
        if (informId && savedInform) {
          replyInformInjected = false;
        }
        updateStreamStatus("Idle", "idle");
        if (showToast) showToast(data.error || "Chat send failed (HTTP " + resp.status + ")", true);
        return;
      }

      if (data.turn_id !== null && data.turn_id !== undefined) {
        const idx = pendingOptimistic.indexOf(optEntry);
        if (idx !== -1) pendingOptimistic.splice(idx, 1);
        optBuilt.node.dataset.turnId = String(data.turn_id);
        renderedTurnIds.add(data.turn_id);
      }
      if (data.assistant_turn_id !== null && data.assistant_turn_id !== undefined) {
        if (!renderedTurnIds.has(data.assistant_turn_id)) {
          appendOrUpdateAssistantTurn({
            turnId: data.assistant_turn_id,
            sourceChannel: data.source_channel || "ui",
            reply: data.reply,
            attachments: data.attachments || [],
            ts: new Date().toISOString(),
          });
        }
      }
      if (!streamingAssistantEl) {
        updateStreamStatus("Idle", "idle");
      }
    } catch (err) {
      const idx = pendingOptimistic.indexOf(optEntry);
      if (idx !== -1) pendingOptimistic.splice(idx, 1);
      optBuilt.node.remove();
      ensureEmptyPlaceholder();
      updateStreamStatus("Error", "bad");
      if (showToast) showToast("Chat send failed: " + err.message, true);
    }
  }

  clearReplyInform();
  updateStreamStatus("Idle", "idle");
  updateLoadMoreBtn();

  if (loadMoreBtn) {
    loadMoreBtn.addEventListener("click", () => {
      if (earliestTurnId !== null) {
        loadTurns({ beforeId: earliestTurnId, append: true });
      }
    });
  }
  if (fileInputEl) {
    fileInputEl.addEventListener("change", () => {
      handleFileUpload(fileInputEl.files);
    });
  }
  if (formEl) {
    formEl.addEventListener("submit", handleSubmit);
  }
  if (inputEl) {
    inputEl.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) {
        ev.preventDefault();
        handleSubmit(ev);
      } else if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) {
        ev.preventDefault();
        handleSubmit(ev);
      }
    });
  }
  if (sendBtnEl) {
    sendBtnEl.disabled = false;
  }

  window.addEventListener("mypai:reply-inform", (ev) => {
    if (ev && ev.detail) setReplyInform(ev.detail);
  });

  const tabChat = document.getElementById("tab-chat");
  if (tabChat) {
    const clearUnreadIfSelected = () => {
      if (tabChat.getAttribute("aria-selected") === "true") {
        unreadWhileHidden = 0;
        const badgeChat = document.getElementById("badge-chat");
        if (badgeChat) {
          if (badgeChat.dataset.unreadOnly === "1") {
            badgeChat.textContent = "";
            delete badgeChat.dataset.unreadOnly;
          }
          badgeChat.className = "tab-badge";
        }
      }
    };
    const obs = new MutationObserver(clearUnreadIfSelected);
    obs.observe(tabChat, { attributes: true, attributeFilter: ["aria-selected"] });
  }

  return {
    loadTurns,
    handleChatEvent,
    setReplyInform,
  };
}
