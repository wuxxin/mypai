import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";
import { z } from "zod";

type AnnotationKind = "rect" | "arrow";
type FeedbackSurface = "webui" | "router-ui" | "gtk4" | "tray" | "desktop" | "other";
type FeedbackTheme = "light" | "dark" | "unknown";
type FeedbackStatus = "open" | "sent" | "promoted";

interface WishAnnotation {
  kind: AnnotationKind;
  x: number;
  y: number;
  w: number;
  h: number;
  label: string;
}

interface WishItem {
  id: string;
  short_id: string;
  created_at: string;
  source: string;
  surface: FeedbackSurface;
  route: string | null;
  theme: FeedbackTheme;
  title: string;
  note: string;
  image_path: string | null;
  has_image: boolean;
  annotations: WishAnnotation[];
  status: FeedbackStatus;
  board_card_id: string | null;
}

interface BrowserTarget {
  id: string;
  label: string;
  url: string;
}

const DEFAULT_TARGETS: BrowserTarget[] = [
  { id: "gateway", label: ":22085/ui", url: "http://127.0.0.1:22085/ui" },
  { id: "router", label: ":21080/ui", url: "http://127.0.0.1:21080/ui" },
  { id: "vite", label: ":5173/ui", url: "http://127.0.0.1:5173/ui" },
];

const ToggleAuxPaneResultSchema = z
  .object({
    isError: z.boolean().optional(),
  })
  .passthrough();

const state = {
  items: [] as WishItem[],
  openCount: 0,
  queueDir: "~/agent-shared/ui-feedback/",
  targets: [...DEFAULT_TARGETS] as BrowserTarget[],
  activeTargetId: "gateway",
  selectedId: null as string | null,
  checkedIds: new Set<string>(),
  drawMode: "rect" as "select" | "rect" | "arrow",
  selectedAnnIndex: -1,
  imageCache: new Map<string, HTMLImageElement>(),
  loadingImageId: null as string | null,
  drawing: false,
  dragStart: { x: 0, y: 0 },
  dragCurrent: { x: 0, y: 0 },
  saveTimer: null as number | null,
  canMessage: false,
  canUpdateContext: false,
  canOpenLinks: false,
};

const app = new App({ name: "MyPAI UI Reviewer", version: "1.0.0" }, {});

function el<T extends HTMLElement>(id: string): T {
  const node = document.getElementById(id);
  if (!node) throw new Error(`Missing DOM element #${id}`);
  return node as T;
}

function setStatus(message: string, tone: "neutral" | "ok" | "error" = "neutral"): void {
  const node = el<HTMLDivElement>("status-toast");
  node.textContent = message;
  node.className = `status-toast${tone === "neutral" ? "" : ` ${tone}`}`;
}

function setSaveBadge(text: string, saving = false): void {
  const node = el<HTMLSpanElement>("save-status");
  node.textContent = text;
  node.className = `save-status${saving ? " saving" : ""}`;
}

function activeItem(): WishItem | null {
  if (!state.selectedId) return null;
  return state.items.find((it) => it.id === state.selectedId) ?? null;
}

function resolveBrowserUrl(): string {
  const target =
    state.targets.find((t) => t.id === state.activeTargetId) ?? state.targets[0] ?? DEFAULT_TARGETS[0];
  const item = activeItem();
  if (target.id === "gateway" && item?.route) {
    const r = item.route.trim();
    if (r.startsWith("#")) return `${target.url}${r}`;
    if (r.startsWith("/ui")) return `http://127.0.0.1:22085${r}`;
  }
  return target.url;
}

function applyThemeContext(ctx: ReturnType<App["getHostContext"]>): void {
  if (!ctx) return;
  if (ctx.theme) {
    applyDocumentTheme(ctx.theme);
    document.documentElement.dataset.theme = ctx.theme;
  }
  if (ctx.styles?.variables) {
    applyHostStyleVariables(ctx.styles.variables);
  }
}

function syncHostCapabilities(): void {
  const caps = app.getHostCapabilities() as Record<string, unknown> | undefined;
  state.canUpdateContext = Boolean(caps?.updateModelContext);
  state.canMessage = Boolean(caps?.message);
  state.canOpenLinks = Boolean(caps?.openLinks);
  el<HTMLButtonElement>("btn-attach-pills").classList.toggle("hidden", !state.canUpdateContext);
  el<HTMLButtonElement>("btn-send-batch").classList.toggle("hidden", !state.canMessage);
}

async function callTool<T = Record<string, unknown>>(
  name: string,
  args: Record<string, unknown> = {},
): Promise<T> {
  const res = await app.callServerTool({ name, arguments: args });
  if (res.isError) {
    const firstText = res.content?.find((c) => c.type === "text") as { text?: string } | undefined;
    throw new Error(firstText?.text || `Tool ${name} failed`);
  }
  return (res.structuredContent ?? {}) as T;
}

function ingestListPayload(payload: {
  items?: WishItem[];
  open_count?: number;
  selected_id?: string | null;
  queue_dir?: string;
  targets?: BrowserTarget[];
}): void {
  const prevChecked = new Set(state.checkedIds);
  const hadItems = state.items.length > 0;
  state.items = Array.isArray(payload.items) ? payload.items : [];
  state.openCount =
    typeof payload.open_count === "number"
      ? payload.open_count
      : state.items.filter((i) => i.status === "open").length;
  if (payload.queue_dir) state.queueDir = payload.queue_dir;
  if (Array.isArray(payload.targets) && payload.targets.length > 0) {
    state.targets = payload.targets;
  }

  const validIds = new Set(state.items.map((i) => i.id));
  state.checkedIds = new Set([...prevChecked].filter((id) => validIds.has(id)));
  if (!hadItems) {
    for (const item of state.items) {
      if (item.status === "open") state.checkedIds.add(item.id);
    }
  }

  if (payload.selected_id && validIds.has(payload.selected_id)) {
    state.selectedId = payload.selected_id;
  } else if (!state.selectedId || !validIds.has(state.selectedId)) {
    state.selectedId = state.items[0]?.id ?? null;
  }

  renderAll();
  void ensureActiveImageLoaded();
}

async function refreshWishes(selectId?: string | null): Promise<void> {
  try {
    const data = await callTool<{
      items: WishItem[];
      open_count: number;
      queue_dir: string;
    }>("list_wishes", { status: "all" });
    ingestListPayload({
      items: data.items,
      open_count: data.open_count,
      queue_dir: data.queue_dir,
      selected_id: selectId ?? state.selectedId,
    });
  } catch (err) {
    setStatus(err instanceof Error ? err.message : String(err), "error");
  }
}

async function ensureActiveImageLoaded(): Promise<void> {
  const item = activeItem();
  if (!item || !item.has_image) {
    renderCanvas();
    return;
  }
  if (state.imageCache.has(item.id)) {
    renderCanvas();
    return;
  }
  state.loadingImageId = item.id;
  renderCanvas();
  try {
    const data = await callTool<{ has_image: boolean; data_url?: string }>("get_wish_image", {
      wish_id: item.id,
      annotated: false,
    });
    if (data.has_image && data.data_url) {
      const img = new Image();
      await new Promise<void>((resolve, reject) => {
        img.onload = () => resolve();
        img.onerror = () => reject(new Error("Failed to decode wish PNG"));
        img.src = data.data_url as string;
      });
      state.imageCache.set(item.id, img);
    }
  } catch (err) {
    setStatus(err instanceof Error ? err.message : String(err), "error");
  } finally {
    if (state.loadingImageId === item.id) {
      state.loadingImageId = null;
    }
    renderCanvas();
  }
}

function renderHeaderAndTargets(): void {
  el<HTMLSpanElement>("open-count-pill").textContent = `${state.openCount} open`;
  el<HTMLSpanElement>("queue-dir-label").textContent = `WISH QUEUE (${state.queueDir})`;
  el<HTMLSpanElement>("selected-count-label").textContent = `${state.checkedIds.size} selected`;

  const container = el<HTMLDivElement>("target-pills");
  container.replaceChildren();
  for (const t of state.targets) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `target-pill${t.id === state.activeTargetId ? " active" : ""}`;
    btn.textContent = t.label;
    btn.title = t.url;
    btn.addEventListener("click", () => {
      state.activeTargetId = t.id;
      renderHeaderAndTargets();
    });
    container.appendChild(btn);
  }
}

function renderWishList(): void {
  const list = el<HTMLDivElement>("wish-list");
  list.replaceChildren();

  if (state.items.length === 0) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent =
      "No UI wishes queued yet. Drop/paste a PNG here or use GTK4 'Wish' / SNI tray.";
    list.appendChild(empty);
    return;
  }

  for (const item of state.items) {
    const row = document.createElement("div");
    row.className = `wish-card${item.id === state.selectedId ? " active" : ""}`;
    row.addEventListener("click", (ev) => {
      if ((ev.target as HTMLElement).closest("input, button")) return;
      state.selectedId = item.id;
      state.selectedAnnIndex = -1;
      renderAll();
      void ensureActiveImageLoaded();
    });

    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.className = "wish-check";
    cb.checked = state.checkedIds.has(item.id);
    cb.title = "Include in batch flush";
    cb.addEventListener("change", () => {
      if (cb.checked) state.checkedIds.add(item.id);
      else state.checkedIds.delete(item.id);
      renderHeaderAndTargets();
      renderFooterButtons();
    });

    const typeBadge = document.createElement("span");
    typeBadge.className = `type-badge ${item.has_image ? "png" : "txt"}`;
    typeBadge.textContent = item.has_image ? "PNG" : "TXT";

    const body = document.createElement("div");
    body.className = "wish-body";

    const top = document.createElement("div");
    top.className = "wish-top";

    const handle = document.createElement("span");
    handle.className = "wish-handle";
    handle.textContent = item.short_id;

    const status = document.createElement("span");
    status.className = `status-badge ${item.status}`;
    status.textContent = item.board_card_id ? `${item.status} · ${item.board_card_id}` : item.status;

    top.append(handle, status);

    const title = document.createElement("div");
    title.className = "wish-title";
    title.textContent = item.title;

    const metaBits = [item.source, item.surface];
    if (item.route) metaBits.push(item.route);
    if (item.has_image) {
      const cnt = item.annotations.length;
      metaBits.push(`${cnt} callout${cnt === 1 ? "" : "s"}`);
    } else {
      metaBits.push("text-only");
    }
    const meta = document.createElement("div");
    meta.className = "wish-meta";
    meta.textContent = metaBits.join(" · ");

    body.append(top, title, meta);

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "icon-btn danger";
    delBtn.title = "Delete wish";
    delBtn.textContent = "×";
    delBtn.addEventListener("click", () => void handleDeleteWish(item.id));

    row.append(cb, typeBadge, body, delBtn);
    list.appendChild(row);
  }
}

function drawAnnotation(
  ctx: CanvasRenderingContext2D,
  ann: WishAnnotation,
  idx: number,
  w: number,
  h: number,
  selected: boolean,
): void {
  ctx.save();
  const isRect = ann.kind === "rect";
  const stroke = isRect ? "#f43f5e" : "#f59e0b";
  const fill = isRect ? "rgba(244, 63, 94, 0.14)" : "#f59e0b";
  const lineW = selected ? 3.5 : 2.5;
  let bx = 0;
  let by = 0;

  if (isRect) {
    const rx = ann.x * w;
    const ry = ann.y * h;
    const rw = ann.w * w;
    const rh = ann.h * h;
    ctx.fillStyle = fill;
    ctx.strokeStyle = stroke;
    ctx.lineWidth = lineW;
    ctx.fillRect(rx, ry, rw, rh);
    ctx.strokeRect(rx, ry, rw, rh);
    bx = rx;
    by = ry;
  } else {
    const x1 = ann.x * w;
    const y1 = ann.y * h;
    const x2 = (ann.x + ann.w) * w;
    const y2 = (ann.y + ann.h) * h;
    ctx.strokeStyle = stroke;
    ctx.fillStyle = stroke;
    ctx.lineWidth = lineW;
    ctx.beginPath();
    ctx.moveTo(x1, y1);
    ctx.lineTo(x2, y2);
    ctx.stroke();

    const angle = Math.atan2(y2 - y1, x2 - x1);
    const headLen = 12;
    const spread = Math.PI / 6.5;
    ctx.beginPath();
    ctx.moveTo(x2, y2);
    ctx.lineTo(x2 - headLen * Math.cos(angle - spread), y2 - headLen * Math.sin(angle - spread));
    ctx.lineTo(x2 - headLen * Math.cos(angle + spread), y2 - headLen * Math.sin(angle + spread));
    ctx.closePath();
    ctx.fill();
    bx = x1;
    by = y1;
  }

  const r = 10;
  const cx = Math.max(r + 2, Math.min(w - r - 2, bx));
  const cy = Math.max(r + 2, Math.min(h - r - 2, by));
  ctx.beginPath();
  ctx.arc(cx, cy, r, 0, Math.PI * 2);
  ctx.fillStyle = stroke;
  ctx.fill();
  ctx.lineWidth = 1.5;
  ctx.strokeStyle = "#ffffff";
  ctx.stroke();
  ctx.fillStyle = "#ffffff";
  ctx.font = "bold 11px system-ui, sans-serif";
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.fillText(String(idx + 1), cx, cy + 0.5);
  ctx.restore();
}

function renderCanvas(): void {
  const item = activeItem();
  el<HTMLSpanElement>("canvas-title").textContent = item ? `CANVAS · ${item.short_id}` : "CANVAS";

  for (const mode of ["select", "rect", "arrow"] as const) {
    el<HTMLButtonElement>(`tool-${mode}`).classList.toggle("active", state.drawMode === mode);
  }

  const canvas = el<HTMLCanvasElement>("annotator-canvas");
  const empty = el<HTMLDivElement>("canvas-empty");
  canvas.classList.toggle("select-mode", state.drawMode === "select");

  if (!item) {
    canvas.classList.add("hidden");
    empty.classList.remove("hidden");
    empty.textContent = "Select a wish to view or annotate.";
    renderCalloutList();
    return;
  }
  if (!item.has_image) {
    canvas.classList.add("hidden");
    empty.classList.remove("hidden");
    empty.textContent = "Text-only wish (no screenshot attached). Drop or paste a PNG to add a visual wish.";
    renderCalloutList();
    return;
  }

  const img = state.imageCache.get(item.id);
  if (!img) {
    canvas.classList.add("hidden");
    empty.classList.remove("hidden");
    empty.textContent = state.loadingImageId === item.id ? "Loading screenshot..." : "Screenshot unavailable.";
    renderCalloutList();
    return;
  }

  empty.classList.add("hidden");
  canvas.classList.remove("hidden");
  const maxW = Math.max(300, Math.min(img.naturalWidth || 640, 880));
  const scale = maxW / Math.max(1, img.naturalWidth);
  const drawW = Math.round(img.naturalWidth * scale);
  const drawH = Math.round(img.naturalHeight * scale);
  if (canvas.width !== drawW || canvas.height !== drawH) {
    canvas.width = drawW;
    canvas.height = drawH;
  }

  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.clearRect(0, 0, drawW, drawH);
  ctx.drawImage(img, 0, 0, drawW, drawH);

  item.annotations.forEach((ann, idx) => {
    drawAnnotation(ctx, ann, idx, drawW, drawH, idx === state.selectedAnnIndex);
  });

  if (state.drawing && (state.drawMode === "rect" || state.drawMode === "arrow")) {
    const preview = buildDraftAnnotation(state.drawMode, state.dragStart, state.dragCurrent);
    if (preview) {
      drawAnnotation(ctx, preview, item.annotations.length, drawW, drawH, true);
    }
  }

  renderCalloutList();
}

function buildDraftAnnotation(
  mode: "rect" | "arrow",
  start: { x: number; y: number },
  end: { x: number; y: number },
): WishAnnotation | null {
  if (mode === "rect") {
    const x = Math.max(0, Math.min(start.x, end.x));
    const y = Math.max(0, Math.min(start.y, end.y));
    const w = Math.min(1 - x, Math.abs(end.x - start.x));
    const h = Math.min(1 - y, Math.abs(end.y - start.y));
    if (w < 0.01 && h < 0.01) return null;
    return { kind: "rect", x, y, w, h, label: "" };
  }
  const dx = end.x - start.x;
  const dy = end.y - start.y;
  if (Math.hypot(dx, dy) < 0.015) return null;
  return { kind: "arrow", x: start.x, y: start.y, w: dx, h: dy, label: "" };
}

function renderCalloutList(): void {
  const container = el<HTMLDivElement>("callout-list");
  container.replaceChildren();
  const item = activeItem();
  if (!item || item.annotations.length === 0) return;

  item.annotations.forEach((ann, idx) => {
    const row = document.createElement("div");
    row.className = "callout-row";

    const chip = document.createElement("span");
    chip.className = `callout-chip ${ann.kind}`;
    chip.textContent = `${idx + 1} · ${ann.kind}`;

    const input = document.createElement("input");
    input.type = "text";
    input.className = "callout-input";
    input.value = ann.label;
    input.placeholder = "Describe this callout...";
    input.addEventListener("input", () => {
      ann.label = input.value;
      scheduleSaveCurrentItem();
    });

    const del = document.createElement("button");
    del.type = "button";
    del.className = "icon-btn danger";
    del.textContent = "×";
    del.title = "Remove callout";
    del.addEventListener("click", () => {
      item.annotations.splice(idx, 1);
      state.selectedAnnIndex = -1;
      renderCanvas();
      void persistCurrentItem();
    });

    row.append(chip, input, del);
    container.appendChild(row);
  });
}

function renderMetaEditor(): void {
  const item = activeItem();
  const titleEl = el<HTMLInputElement>("edit-title");
  const surfaceEl = el<HTMLSelectElement>("edit-surface");
  const routeEl = el<HTMLInputElement>("edit-route");
  const themeEl = el<HTMLSelectElement>("edit-theme");
  const noteEl = el<HTMLTextAreaElement>("edit-note");

  const disabled = !item;
  titleEl.disabled = disabled;
  surfaceEl.disabled = disabled;
  routeEl.disabled = disabled;
  themeEl.disabled = disabled;
  noteEl.disabled = disabled;

  if (!item) {
    titleEl.value = "";
    surfaceEl.value = "webui";
    routeEl.value = "";
    themeEl.value = "unknown";
    noteEl.value = "";
    return;
  }

  titleEl.value = item.title;
  surfaceEl.value = item.surface;
  routeEl.value = item.route ?? "";
  themeEl.value = item.theme;
  noteEl.value = item.note;
}

function renderFooterButtons(): void {
  const count = state.checkedIds.size;
  const attachBtn = el<HTMLButtonElement>("btn-attach-pills");
  const sendBtn = el<HTMLButtonElement>("btn-send-batch");
  const promoteBtn = el<HTMLButtonElement>("btn-promote-board");
  const clearBtn = el<HTMLButtonElement>("btn-clear-resolved");

  attachBtn.textContent = `Attach Context Pills (${count})`;
  attachBtn.disabled = count === 0;
  sendBtn.disabled = count === 0;

  const current = activeItem();
  promoteBtn.disabled = !current || current.status === "promoted";
  const resolvedCount = state.items.filter((i) => i.status !== "open").length;
  clearBtn.disabled = resolvedCount === 0;
}

function renderAll(): void {
  renderHeaderAndTargets();
  renderWishList();
  renderCanvas();
  renderMetaEditor();
  renderFooterButtons();
}

function scheduleSaveCurrentItem(): void {
  setSaveBadge("Saving...", true);
  if (state.saveTimer !== null) {
    window.clearTimeout(state.saveTimer);
  }
  state.saveTimer = window.setTimeout(() => {
    state.saveTimer = null;
    void persistCurrentItem();
  }, 320);
}

async function persistCurrentItem(): Promise<void> {
  const item = activeItem();
  if (!item) return;
  setSaveBadge("Saving...", true);
  try {
    const res = await callTool<{ item: WishItem }>("save_annotations", {
      wish_id: item.id,
      annotations: item.annotations,
      title: item.title,
      note: item.note,
      route: item.route ?? "",
      surface: item.surface,
      theme: item.theme,
    });
    if (res.item) {
      const idx = state.items.findIndex((x) => x.id === res.item.id);
      if (idx >= 0) state.items[idx] = res.item;
    }
    setSaveBadge("Saved · normalized 0..1 coords", false);
    renderWishList();
  } catch (err) {
    setSaveBadge("Save failed", true);
    setStatus(err instanceof Error ? err.message : String(err), "error");
  }
}

async function handleOpenBrowserPane(): Promise<void> {
  const url = resolveBrowserUrl();
  try {
    const res = await app.request(
      {
        method: "com.google.antigravity/toggle-aux-pane",
        params: { tabType: "browserView", uri: url },
      },
      ToggleAuxPaneResultSchema,
    );
    if (res?.isError) {
      if (state.canOpenLinks) {
        await app.openLink({ url });
        setStatus(`Opened ${url} externally`, "ok");
      } else {
        setStatus(`Unable to open ${url} in browserView`, "error");
      }
      return;
    }
    setStatus(`Opened ${url} in native browserView`, "ok");
  } catch {
    if (state.canOpenLinks) {
      await app.openLink({ url });
      setStatus(`Opened ${url} via openLink fallback`, "ok");
    } else {
      setStatus(`Open ${url} in your browser tab`, "neutral");
    }
  }
}

async function addPngFile(file: File): Promise<void> {
  if (file.type && file.type !== "image/png") {
    setStatus("Only PNG images are supported for UI wishes.", "error");
    return;
  }
  const dataUrl = await new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(new Error("Failed to read PNG file"));
    reader.readAsDataURL(file);
  });
  const baseName = file.name.replace(/\.png$/i, "").trim() || "Dropped screenshot wish";
  const surface: FeedbackSurface =
    state.activeTargetId === "router" ? "router-ui" : "webui";
  const theme: FeedbackTheme =
    document.documentElement.dataset.theme === "light" ? "light" : "dark";
  try {
    const res = await callTool<{ item: WishItem }>("add_wish_from_drop", {
      title: baseName,
      note: "",
      surface,
      theme,
      image_base64: dataUrl,
    });
    if (res.item) {
      state.checkedIds.add(res.item.id);
      await refreshWishes(res.item.id);
      setStatus(`Added ${res.item.short_id}`, "ok");
    }
  } catch (err) {
    setStatus(err instanceof Error ? err.message : String(err), "error");
  }
}

async function handleDeleteWish(wishId: string): Promise<void> {
  try {
    await callTool("delete_wish", { wish_id: wishId });
    state.imageCache.delete(wishId);
    state.checkedIds.delete(wishId);
    await refreshWishes();
    setStatus("Wish deleted", "ok");
  } catch (err) {
    setStatus(err instanceof Error ? err.message : String(err), "error");
  }
}

async function handleAttachContextPills(): Promise<void> {
  const ids = [...state.checkedIds];
  if (ids.length === 0) return;
  try {
    setStatus("Rendering annotated PNGs...", "neutral");
    const res = await callTool<{
      markdown: string;
      pills: Array<Record<string, unknown>>;
    }>("mark_wishes_sent", {
      wish_ids: ids,
      mark_sent: false,
      render_annotated: true,
    });
    await app.updateModelContext({
      content: res.pills as Parameters<App["updateModelContext"]>[0]["content"],
    });
    setStatus(`Attached ${ids.length} wish(es) as context pills`, "ok");
  } catch (err) {
    setStatus(err instanceof Error ? err.message : String(err), "error");
  }
}

async function handleSendBatchToChat(): Promise<void> {
  const ids = [...state.checkedIds];
  if (ids.length === 0) return;
  try {
    setStatus("Flattening annotations & sending batch...", "neutral");
    const res = await callTool<{
      markdown: string;
      pills: Array<Record<string, unknown>>;
    }>("mark_wishes_sent", {
      wish_ids: ids,
      mark_sent: true,
      render_annotated: true,
    });
    if (state.canUpdateContext && Array.isArray(res.pills)) {
      const resourceLinks = res.pills.filter((p) => p.type === "resource_link");
      if (resourceLinks.length > 0) {
        await app.updateModelContext({
          content: resourceLinks as Parameters<App["updateModelContext"]>[0]["content"],
        });
      }
    }
    await app.sendMessage({
      role: "user",
      content: [{ type: "text", text: res.markdown }],
    });
    for (const id of ids) state.checkedIds.delete(id);
    await refreshWishes();
    setStatus(`Sent ${ids.length} wish(es) to chat`, "ok");
  } catch (err) {
    setStatus(err instanceof Error ? err.message : String(err), "error");
  }
}

async function handlePromoteToBoard(): Promise<void> {
  const item = activeItem();
  if (!item) return;
  try {
    setStatus(`Promoting ${item.short_id} to Work Board...`, "neutral");
    const res = await callTool<{ board_card_id: string }>("promote_to_board", {
      wish_id: item.id,
      priority: 100,
    });
    await refreshWishes(item.id);
    setStatus(`Promoted ${item.short_id} -> ${res.board_card_id}`, "ok");
  } catch (err) {
    setStatus(err instanceof Error ? err.message : String(err), "error");
  }
}

async function handleClearResolved(): Promise<void> {
  try {
    const res = await callTool<{ count: number; removed_ids: string[] }>(
      "clear_resolved_wishes",
      {},
    );
    for (const rid of res.removed_ids ?? []) {
      state.imageCache.delete(rid);
      state.checkedIds.delete(rid);
    }
    await refreshWishes();
    setStatus(`Cleared ${res.count} resolved wish(es)`, "ok");
  } catch (err) {
    setStatus(err instanceof Error ? err.message : String(err), "error");
  }
}

function canvasNormPoint(canvas: HTMLCanvasElement, ev: PointerEvent): { x: number; y: number } {
  const rect = canvas.getBoundingClientRect();
  const x = Math.max(0, Math.min(1, (ev.clientX - rect.left) / Math.max(1, rect.width)));
  const y = Math.max(0, Math.min(1, (ev.clientY - rect.top) / Math.max(1, rect.height)));
  return { x, y };
}

function wireEvents(): void {
  el<HTMLButtonElement>("btn-open-browser").addEventListener("click", () => {
    void handleOpenBrowserPane();
  });
  el<HTMLButtonElement>("btn-refresh").addEventListener("click", () => {
    void refreshWishes();
  });

  const fileInput = el<HTMLInputElement>("png-file-input");
  el<HTMLButtonElement>("btn-drop-png").addEventListener("click", () => fileInput.click());
  fileInput.addEventListener("change", () => {
    const f = fileInput.files?.[0];
    fileInput.value = "";
    if (f) void addPngFile(f);
  });

  // Drag & drop + Ctrl+V paste support
  const shell = el<HTMLDivElement>("app-shell");
  shell.addEventListener("dragover", (ev) => {
    ev.preventDefault();
    shell.classList.add("drag-over");
  });
  shell.addEventListener("dragleave", (ev) => {
    if (ev.target === shell) shell.classList.remove("drag-over");
  });
  shell.addEventListener("drop", (ev) => {
    ev.preventDefault();
    shell.classList.remove("drag-over");
    const file = ev.dataTransfer?.files?.[0];
    if (file) void addPngFile(file);
  });
  window.addEventListener("paste", (ev) => {
    const items = ev.clipboardData?.items;
    if (!items) return;
    for (const ci of items) {
      if (ci.type === "image/png") {
        const f = ci.getAsFile();
        if (f) {
          ev.preventDefault();
          void addPngFile(f);
          return;
        }
      }
    }
  });

  // Canvas tool buttons
  el<HTMLButtonElement>("tool-select").addEventListener("click", () => {
    state.drawMode = "select";
    renderCanvas();
  });
  el<HTMLButtonElement>("tool-rect").addEventListener("click", () => {
    state.drawMode = "rect";
    renderCanvas();
  });
  el<HTMLButtonElement>("tool-arrow").addEventListener("click", () => {
    state.drawMode = "arrow";
    renderCanvas();
  });
  el<HTMLButtonElement>("tool-clear").addEventListener("click", () => {
    const item = activeItem();
    if (!item || item.annotations.length === 0) return;
    item.annotations = [];
    state.selectedAnnIndex = -1;
    renderCanvas();
    void persistCurrentItem();
  });

  // Canvas pointer drawing
  const canvas = el<HTMLCanvasElement>("annotator-canvas");
  canvas.addEventListener("pointerdown", (ev) => {
    const item = activeItem();
    if (!item || !item.has_image) return;
    const pt = canvasNormPoint(canvas, ev);
    if (state.drawMode === "select") {
      const hit = item.annotations.findIndex((ann) => {
        if (ann.kind === "rect") {
          return pt.x >= ann.x && pt.x <= ann.x + ann.w && pt.y >= ann.y && pt.y <= ann.y + ann.h;
        }
        return Math.hypot(pt.x - ann.x, pt.y - ann.y) < 0.05;
      });
      state.selectedAnnIndex = hit;
      renderCanvas();
      return;
    }
    canvas.setPointerCapture(ev.pointerId);
    state.drawing = true;
    state.dragStart = pt;
    state.dragCurrent = pt;
    renderCanvas();
  });

  canvas.addEventListener("pointermove", (ev) => {
    if (!state.drawing) return;
    state.dragCurrent = canvasNormPoint(canvas, ev);
    renderCanvas();
  });

  canvas.addEventListener("pointerup", (ev) => {
    if (!state.drawing) return;
    state.drawing = false;
    if (canvas.hasPointerCapture(ev.pointerId)) {
      canvas.releasePointerCapture(ev.pointerId);
    }
    const item = activeItem();
    if (!item || (state.drawMode !== "rect" && state.drawMode !== "arrow")) return;
    const created = buildDraftAnnotation(state.drawMode, state.dragStart, canvasNormPoint(canvas, ev));
    if (created) {
      item.annotations.push(created);
      state.selectedAnnIndex = item.annotations.length - 1;
      renderCanvas();
      void persistCurrentItem();
    } else {
      renderCanvas();
    }
  });

  // Metadata inputs
  el<HTMLInputElement>("edit-title").addEventListener("input", (ev) => {
    const item = activeItem();
    if (!item) return;
    item.title = (ev.target as HTMLInputElement).value;
    scheduleSaveCurrentItem();
  });
  el<HTMLSelectElement>("edit-surface").addEventListener("change", (ev) => {
    const item = activeItem();
    if (!item) return;
    item.surface = (ev.target as HTMLSelectElement).value as FeedbackSurface;
    scheduleSaveCurrentItem();
  });
  el<HTMLInputElement>("edit-route").addEventListener("input", (ev) => {
    const item = activeItem();
    if (!item) return;
    item.route = (ev.target as HTMLInputElement).value.trim() || null;
    scheduleSaveCurrentItem();
  });
  el<HTMLSelectElement>("edit-theme").addEventListener("change", (ev) => {
    const item = activeItem();
    if (!item) return;
    item.theme = (ev.target as HTMLSelectElement).value as FeedbackTheme;
    scheduleSaveCurrentItem();
  });
  el<HTMLTextAreaElement>("edit-note").addEventListener("input", (ev) => {
    const item = activeItem();
    if (!item) return;
    item.note = (ev.target as HTMLTextAreaElement).value;
    scheduleSaveCurrentItem();
  });

  // Batch action buttons
  el<HTMLButtonElement>("btn-attach-pills").addEventListener("click", () => {
    void handleAttachContextPills();
  });
  el<HTMLButtonElement>("btn-send-batch").addEventListener("click", () => {
    void handleSendBatchToChat();
  });
  el<HTMLButtonElement>("btn-promote-board").addEventListener("click", () => {
    void handlePromoteToBoard();
  });
  el<HTMLButtonElement>("btn-clear-resolved").addEventListener("click", () => {
    void handleClearResolved();
  });
}

async function boot(): Promise<void> {
  wireEvents();

  // Register MCP App handlers BEFORE connect() so no initial notification is missed.
  app.ontoolinput = () => {
    setStatus("Loading UI wishes...", "neutral");
  };
  app.ontoolresult = (result) => {
    if (result.structuredContent) {
      ingestListPayload(result.structuredContent as Parameters<typeof ingestListPayload>[0]);
      setStatus("Ready", "ok");
    }
  };
  app.onhostcontextchanged = (ctx) => {
    applyThemeContext(ctx);
  };

  await app.connect();
  applyThemeContext(app.getHostContext());
  syncHostCapabilities();

  // If opened without an initial tool result yet, fetch wishes directly.
  if (state.items.length === 0) {
    await refreshWishes();
  }
}

void boot().catch((err) => {
  setStatus(err instanceof Error ? err.message : String(err), "error");
});
