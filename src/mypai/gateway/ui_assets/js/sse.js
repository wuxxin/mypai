let sseSource = null;
let reconnectTimer = null;
let hasConnectedOnce = false;
let hadDisconnect = false;

export const SSE_TOPICS = [
  "approvals",
  "asks",
  "informs",
  "presence",
  "events",
  "telemetry",
  "board",
  "inference",
];

export function resetSseStateForTest() {
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  if (sseSource) {
    sseSource.close();
    sseSource = null;
  }
  hasConnectedOnce = false;
  hadDisconnect = false;
}

export function connectSse({ onActivity, onRefresh, onChatEvent, onReconnect }) {
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  if (sseSource) {
    sseSource.close();
    sseSource = null;
  }
  const dot = document.getElementById("sse-dot");
  const label = document.getElementById("sse-label");
  sseSource = new EventSource("/ui/events");

  sseSource.addEventListener("connected", (ev) => {
    if (dot) dot.className = "dot ok";
    if (label) label.textContent = "Live";
    try {
      const d = JSON.parse(ev.data);
      if (d.ts && onActivity) onActivity(d.ts, null, true);
    } catch (e) {}
    const isReconnect = hasConnectedOnce || hadDisconnect;
    hasConnectedOnce = true;
    hadDisconnect = false;
    if (isReconnect && onReconnect) onReconnect();
  });

  const onTopic = (ev) => {
    if (dot) dot.className = "dot ok";
    if (label) label.textContent = "Live";
    hasConnectedOnce = true;
    hadDisconnect = false;
    try {
      const d = JSON.parse(ev.data);
      if (d.ts && onActivity) onActivity(d.ts, ev.type, false);
    } catch (e) {}
    if (onRefresh) onRefresh(ev.type);
  };

  for (const topic of SSE_TOPICS) {
    sseSource.addEventListener(topic, onTopic);
  }

  sseSource.addEventListener("chat", (ev) => {
    if (dot) dot.className = "dot ok";
    if (label) label.textContent = "Live";
    hasConnectedOnce = true;
    hadDisconnect = false;
    let parsed = null;
    try {
      parsed = JSON.parse(ev.data);
    } catch (e) {
      return;
    }
    if (parsed && typeof parsed === "object") {
      if (parsed.ts && onActivity) onActivity(parsed.ts, "chat", false);
      if (onChatEvent) onChatEvent(parsed);
    }
  });

  sseSource.onerror = () => {
    hadDisconnect = true;
    if (dot) dot.className = "dot warn";
    if (label) label.textContent = "Reconnecting…";
    if (sseSource && sseSource.readyState === 2 && !reconnectTimer) {
      reconnectTimer = setTimeout(() => {
        reconnectTimer = null;
        connectSse({ onActivity, onRefresh, onChatEvent, onReconnect });
      }, 3000);
    }
  };

  return {
    close: () => {
      if (reconnectTimer) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
      if (sseSource) {
        sseSource.close();
        sseSource = null;
      }
    },
    ensureConnected: () => {
      if (!sseSource || sseSource.readyState === 2) {
        connectSse({ onActivity, onRefresh, onChatEvent, onReconnect });
      }
    },
    isClosed: () => !sseSource || sseSource.readyState === 2,
  };
}
