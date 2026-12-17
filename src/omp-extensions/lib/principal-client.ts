/**
 * Thin HTTP client for mypai-principal-gateway (:22085) shared by PrincipalIoExtension.ts
 * and OmpHooksBridge.ts (headless PreToolUse fail-closed fallback).
 */

export type TargetChannel = "auto" | "messenger" | "desktop";
export type InformTier = "work_complete" | "alert" | "info";
export type OnTimeoutPolicy = "park" | "expire";

export interface PrincipalApprovalRequest {
  title: string;
  summary: string;
  idempotencyKey: string;
  risk?: "normal" | "high";
  targetChannel?: TargetChannel;
  onTimeout?: OnTimeoutPolicy;
  maxParkedSeconds?: number;
  uiSurface?: Record<string, unknown>;
  source?: string;
  sessionName?: string;
  sessionId?: string;
  sessionTitle?: string;
  metadata?: Record<string, unknown>;
  signal?: AbortSignal;
  ttlSeconds?: number;
}

export interface PrincipalApprovalResponse {
  id?: string;
  status?: string;
  note?: string;
  routing_target?: string;
  delegated_to?: string | null;
}

export interface PrincipalInformRequest {
  body: string;
  title?: string;
  fields?: Array<[string, string]> | Record<string, string>;
  tier?: InformTier;
  targetChannel?: TargetChannel;
  source?: string;
  sessionId?: string;
  sessionTitle?: string;
  sessionName?: string;
  idempotencyKey?: string;
  signal?: AbortSignal;
}

export interface PrincipalInformResponse {
  ok?: boolean;
  inform_id?: string;
  routing_target?: string;
  routing_reason?: string;
  delivery_status?: string;
  deduplicated?: boolean;
}

export interface PrincipalAskRequest {
  question: string;
  options?: string[];
  allowMultiple?: boolean;
  freeText?: boolean;
  targetChannel?: TargetChannel;
  onTimeout?: OnTimeoutPolicy;
  maxParkedSeconds?: number;
  uiSurface?: Record<string, unknown>;
  source?: string;
  sessionName?: string;
  sessionId?: string;
  sessionTitle?: string;
  idempotencyKey?: string;
  ttlSeconds?: number;
  metadata?: Record<string, unknown>;
  signal?: AbortSignal;
}

export interface PrincipalAskResponse {
  id?: string;
  status?: string;
  selected_options?: string[];
  answer?: string | null;
  form_answers?: Record<string, unknown> | null;
  async_follow_up?: boolean;
  routing_target?: string;
}

export function isPrincipalRoutingEnabled(): boolean {
  if (process.env.MYPAI_PRINCIPAL_ROUTING === "0") return false;
  if (process.env.OMP_EPHEMERAL === "1") return false;
  return Boolean(process.env.PRINCIPAL_GATEWAY_TOKEN?.trim());
}

/**
 * Detect whether the current omp session is an interactive TTY session.
 * Interactive TTY sessions route informs only to :22085 and keep approvals/ask in TUI.
 * Non-interactive / RPC / background sessions route informs, approvals, AND ask to :22085.
 */
export function isInteractiveSession(ctx: unknown): boolean {
  const forcedMode = (process.env.MYPAI_PRINCIPAL_MODE ?? "").trim().toLowerCase();
  if (forcedMode === "headless" || forcedMode === "rpc" || forcedMode === "background") {
    return false;
  }
  if (forcedMode === "interactive" || forcedMode === "tty") {
    return true;
  }
  if (ctx && typeof ctx === "object") {
    const rec = ctx as Record<string, unknown>;
    if (typeof rec.hasUI === "boolean") {
      return rec.hasUI;
    }
    const ui = rec.ui as Record<string, unknown> | undefined;
    if (ui && typeof ui.confirm === "function") {
      return true;
    }
  }
  return Boolean(process.stdout.isTTY);
}

function gatewayBaseUrl(): string {
  return (process.env.PRINCIPAL_GATEWAY_URL || "http://127.0.0.1:22085").replace(/\/+$/, "");
}

function defaultSource(): string {
  return process.env.MYPAI_CALLER_SOURCE?.trim() || "omp";
}

function callerMetaFields(): Record<string, string> {
  const out: Record<string, string> = {};
  const callerType = process.env.MYPAI_CALLER_TYPE?.trim();
  if (
    callerType === "workflow" ||
    callerType === "interactive-terminal" ||
    callerType === "headless-harness" ||
    callerType === "interactive-gui"
  ) {
    out.caller_type = callerType;
  }
  const llm = process.env.MYPAI_CALLER_LLM?.trim();
  if (llm === "cloud" || llm === "local") {
    out.llm = llm;
  }
  return out;
}

export function terminalIdleEscalateSeconds(): number {
  const raw = process.env.MYPAI_TERMINAL_IDLE_ESCALATE_SECONDS;
  if (raw === undefined || raw.trim() === "") return 90;
  const parsed = Number(raw.trim());
  if (!Number.isFinite(parsed) || parsed <= 0) return 0;
  return parsed;
}

export function parkedWatchIntervalMs(): number {
  const raw = process.env.MYPAI_PARKED_WATCH_INTERVAL_MS;
  if (raw === undefined || raw.trim() === "") return 2500;
  const parsed = Number(raw.trim());
  if (!Number.isFinite(parsed) || parsed <= 0) return 2500;
  return Math.max(10, Math.round(parsed));
}

function sleepWithSignal(ms: number, signal?: AbortSignal): Promise<boolean> {
  if (signal?.aborted) return Promise.resolve(false);
  return new Promise<boolean>((resolve) => {
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve(true);
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      resolve(false);
    };
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

function resolveSessionFields(
  sessionId?: string,
  sessionTitle?: string,
  sessionName?: string,
): { sessionId?: string; sessionTitle?: string; sessionName?: string } {
  const rawId = sessionId ?? process.env.MYPAI_SESSION_ID;
  const effId = typeof rawId === "string" && rawId.trim() ? rawId.trim().slice(0, 128) : undefined;
  const rawTitle = sessionTitle ?? process.env.MYPAI_SESSION_TITLE;
  const effTitle =
    typeof rawTitle === "string" && rawTitle.trim()
      ? rawTitle.replace(/\s+/g, " ").trim().slice(0, 200)
      : undefined;
  const rawName = sessionName ?? process.env.MYPAI_SESSION_NAME;
  const effName =
    typeof rawName === "string" && rawName.trim() ? rawName.trim().slice(0, 128) : undefined;
  return { sessionId: effId, sessionTitle: effTitle, sessionName: effName };
}

function asciiHeaderValue(value: string): string {
  return value.replace(/[\r\n]+/g, " ").replace(/[^\x20-\x7e]/g, "").trim();
}

function attachSessionHeaders(
  headers: Record<string, string>,
  session: { sessionId?: string; sessionTitle?: string; sessionName?: string },
): void {
  if (session.sessionId) {
    const clean = asciiHeaderValue(session.sessionId);
    if (clean) headers["X-MyPAI-Session-Id"] = clean;
  }
  if (session.sessionTitle) {
    const clean = asciiHeaderValue(session.sessionTitle);
    if (clean) headers["X-MyPAI-Session-Title"] = clean;
  }
  if (session.sessionName) {
    const clean = asciiHeaderValue(session.sessionName);
    if (clean) headers["X-MyPAI-Session-Name"] = clean;
  }
}

function sessionBodyFields(session: {
  sessionId?: string;
  sessionTitle?: string;
  sessionName?: string;
}): Record<string, string> {
  const out: Record<string, string> = {};
  if (session.sessionId) out.session_id = session.sessionId;
  if (session.sessionTitle) out.session_title = session.sessionTitle;
  if (session.sessionName) out.session_name = session.sessionName;
  return out;
}

function buildRequestSignal(timeoutMs: number, userSignal?: AbortSignal): AbortSignal {
  const timeoutSignal = AbortSignal.timeout(timeoutMs);
  return userSignal ? AbortSignal.any([userSignal, timeoutSignal]) : timeoutSignal;
}

function normalizeInformFields(
  fields?: Array<[string, string]> | Record<string, string>,
): Array<[string, string]> | undefined {
  if (!fields) return undefined;
  if (Array.isArray(fields)) return fields;
  return Object.entries(fields).map(([k, v]) => [String(k), String(v)]);
}

export async function postPrincipalInform(
  opts: PrincipalInformRequest,
): Promise<PrincipalInformResponse | null> {
  const token = process.env.PRINCIPAL_GATEWAY_TOKEN?.trim();
  if (!token) return null;
  const session = resolveSessionFields(opts.sessionId, opts.sessionTitle, opts.sessionName);
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    Authorization: `Bearer ${token}`,
  };
  if (opts.idempotencyKey) {
    headers["Idempotency-Key"] = opts.idempotencyKey;
  }
  attachSessionHeaders(headers, session);
  const payload: Record<string, unknown> = {
    source: opts.source ?? defaultSource(),
    tier: opts.tier ?? "info",
    body: opts.body,
    target_channel: opts.targetChannel ?? "auto",
    ...callerMetaFields(),
    ...sessionBodyFields(session),
  };
  if (opts.title !== undefined) payload.title = opts.title;
  const normFields = normalizeInformFields(opts.fields);
  if (normFields && normFields.length > 0) payload.fields = normFields;
  if (opts.idempotencyKey !== undefined) payload.idempotency_key = opts.idempotencyKey;
  try {
    const resp = await fetch(`${gatewayBaseUrl()}/v1/informs`, {
      method: "POST",
      headers,
      body: JSON.stringify(payload),
      signal: buildRequestSignal(10_000, opts.signal),
    });
    if (!resp.ok) return null;
    return (await resp.json()) as PrincipalInformResponse;
  } catch {
    return null;
  }
}

export async function requestPrincipalApproval(
  opts: PrincipalApprovalRequest,
): Promise<PrincipalApprovalResponse | null> {
  const token = process.env.PRINCIPAL_GATEWAY_TOKEN?.trim();
  if (!token) return null;
  const ttl = opts.ttlSeconds ?? 300;
  const metadata: Record<string, unknown> = { ...(opts.metadata ?? {}) };
  if (metadata.caller_pid === undefined && typeof process.pid === "number" && process.pid > 0) {
    metadata.caller_pid = process.pid;
  }
  const session = resolveSessionFields(opts.sessionId, opts.sessionTitle, opts.sessionName);
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    Authorization: `Bearer ${token}`,
    "Idempotency-Key": opts.idempotencyKey,
  };
  attachSessionHeaders(headers, session);
  const payload: Record<string, unknown> = {
    source: opts.source ?? defaultSource(),
    title: opts.title,
    summary: opts.summary,
    risk: opts.risk ?? "normal",
    mode: "wait",
    ttl_seconds: ttl,
    target_channel: opts.targetChannel ?? "auto",
    idempotency_key: opts.idempotencyKey,
    metadata,
    ...callerMetaFields(),
    ...sessionBodyFields(session),
  };
  if (opts.onTimeout !== undefined) payload.on_timeout = opts.onTimeout;
  if (opts.maxParkedSeconds !== undefined) payload.max_parked_seconds = opts.maxParkedSeconds;
  if (opts.uiSurface !== undefined) payload.ui_surface = opts.uiSurface;
  try {
    const resp = await fetch(`${gatewayBaseUrl()}/v1/approvals`, {
      method: "POST",
      headers,
      body: JSON.stringify(payload),
      signal: buildRequestSignal((ttl + 15) * 1000, opts.signal),
    });
    if (!resp.ok) return null;
    return (await resp.json()) as PrincipalApprovalResponse;
  } catch {
    return null;
  }
}

export async function requestPrincipalAsk(
  opts: PrincipalAskRequest,
): Promise<PrincipalAskResponse | null> {
  const token = process.env.PRINCIPAL_GATEWAY_TOKEN?.trim();
  if (!token) return null;
  const ttl = opts.ttlSeconds ?? 300;
  const session = resolveSessionFields(opts.sessionId, opts.sessionTitle, opts.sessionName);
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    Authorization: `Bearer ${token}`,
  };
  if (opts.idempotencyKey) {
    headers["Idempotency-Key"] = opts.idempotencyKey;
  }
  attachSessionHeaders(headers, session);
  const metadata: Record<string, unknown> = { ...(opts.metadata ?? {}) };
  if (metadata.caller_pid === undefined && typeof process.pid === "number" && process.pid > 0) {
    metadata.caller_pid = process.pid;
  }
  const payload: Record<string, unknown> = {
    source: opts.source ?? defaultSource(),
    question: opts.question,
    options: opts.options ?? [],
    allow_multiple: Boolean(opts.allowMultiple),
    free_text: Boolean(opts.freeText),
    mode: "wait",
    ttl_seconds: ttl,
    target_channel: opts.targetChannel ?? "auto",
    on_timeout: opts.onTimeout ?? "park",
    idempotency_key: opts.idempotencyKey,
    metadata,
    ...callerMetaFields(),
    ...sessionBodyFields(session),
  };
  if (opts.maxParkedSeconds !== undefined) payload.max_parked_seconds = opts.maxParkedSeconds;
  if (opts.uiSurface !== undefined) payload.ui_surface = opts.uiSurface;
  try {
    const resp = await fetch(`${gatewayBaseUrl()}/v1/asks`, {
      method: "POST",
      headers,
      body: JSON.stringify(payload),
      signal: buildRequestSignal((ttl + 15) * 1000, opts.signal),
    });
    if (!resp.ok) return null;
    return (await resp.json()) as PrincipalAskResponse;
  } catch {
    return null;
  }
}

export async function fetchPrincipalApproval(
  approvalId: string,
  signal?: AbortSignal,
): Promise<{ status: number; data: PrincipalApprovalResponse | null }> {
  const token = process.env.PRINCIPAL_GATEWAY_TOKEN?.trim();
  if (!token) return { status: 0, data: null };
  try {
    const resp = await fetch(
      `${gatewayBaseUrl()}/v1/approvals/${encodeURIComponent(approvalId)}`,
      {
        method: "GET",
        headers: { Authorization: `Bearer ${token}` },
        signal: buildRequestSignal(10_000, signal),
      },
    );
    if (!resp.ok) return { status: resp.status, data: null };
    return { status: resp.status, data: (await resp.json()) as PrincipalApprovalResponse };
  } catch {
    return { status: 0, data: null };
  }
}

export async function fetchPrincipalAsk(
  askId: string,
  signal?: AbortSignal,
): Promise<{ status: number; data: PrincipalAskResponse | null }> {
  const token = process.env.PRINCIPAL_GATEWAY_TOKEN?.trim();
  if (!token) return { status: 0, data: null };
  try {
    const resp = await fetch(`${gatewayBaseUrl()}/v1/asks/${encodeURIComponent(askId)}`, {
      method: "GET",
      headers: { Authorization: `Bearer ${token}` },
      signal: buildRequestSignal(10_000, signal),
    });
    if (!resp.ok) return { status: resp.status, data: null };
    return { status: resp.status, data: (await resp.json()) as PrincipalAskResponse };
  } catch {
    return { status: 0, data: null };
  }
}

export async function waitForParkedApproval(
  approvalId: string,
  signal?: AbortSignal,
): Promise<PrincipalApprovalResponse | null> {
  const baseMs = parkedWatchIntervalMs();
  const maxMs = Math.max(baseMs, 5000);
  let delayMs = baseMs;
  let consecutiveErrors = 0;

  while (!signal?.aborted) {
    const ok = await sleepWithSignal(delayMs, signal);
    if (!ok || signal?.aborted) return null;
    const { status, data } = await fetchPrincipalApproval(approvalId, signal);
    if (status === 404 || status === 401 || status === 403) return null;
    if (!data) {
      consecutiveErrors += 1;
      if (consecutiveErrors >= 60) return null;
      delayMs = Math.min(maxMs, Math.round(delayMs * 1.5));
      continue;
    }
    consecutiveErrors = 0;
    if (data.status !== "parked" && data.status !== "pending") {
      return data;
    }
    delayMs = Math.min(maxMs, Math.round(delayMs * 1.25));
  }
  return null;
}

export async function waitForParkedAsk(
  askId: string,
  signal?: AbortSignal,
): Promise<PrincipalAskResponse | null> {
  const baseMs = parkedWatchIntervalMs();
  const maxMs = Math.max(baseMs, 5000);
  let delayMs = baseMs;
  let consecutiveErrors = 0;

  while (!signal?.aborted) {
    const ok = await sleepWithSignal(delayMs, signal);
    if (!ok || signal?.aborted) return null;
    const { status, data } = await fetchPrincipalAsk(askId, signal);
    if (status === 404 || status === 401 || status === 403) return null;
    if (!data) {
      consecutiveErrors += 1;
      if (consecutiveErrors >= 60) return null;
      delayMs = Math.min(maxMs, Math.round(delayMs * 1.5));
      continue;
    }
    consecutiveErrors = 0;
    if (data.status !== "parked" && data.status !== "pending") {
      return data;
    }
    delayMs = Math.min(maxMs, Math.round(delayMs * 1.25));
  }
  return null;
}
