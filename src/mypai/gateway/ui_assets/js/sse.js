let sseSource = null;

export function connectSse({ onActivity, onRefresh, onChatEvent }) {
  if (sseSource) {
    sseSource.close();
    sseSource = null;
  }
  const dot = document.getElementById("sse-dot");
  const label = document.getElementById("sse-label");
  sseSource = new EventSource("/ui/events");
  sseSource.addEventListener("connected", (ev) => {
    dot.className = "dot ok";
    label.textContent = "Live";
    try {
      const d = JSON.parse(ev.data);
      if (d.ts && onActivity) onActivity(d.ts, null, true);
    } catch (e) {}
  });
  const onTopic = (ev) => {
    dot.className = "dot ok";
    label.textContent = "Live";
    try {
      const d = JSON.parse(ev.data);
      if (d.ts && onActivity) onActivity(d.ts, ev.type, false);
    } catch (e) {}
    if (onRefresh) onRefresh();
  };
  for (const topic of ["approvals", "asks", "informs", "presence", "events", "telemetry", "board"]) {
    sseSource.addEventListener(topic, onTopic);
  }
  sseSource.addEventListener("chat", (ev) => {
    dot.className = "dot ok";
    label.textContent = "Live";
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
    dot.className = "dot warn";
    label.textContent = "Reconnecting…";
  };
}
