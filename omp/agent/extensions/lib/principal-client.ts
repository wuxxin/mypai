/**
 * Thin HTTP client for mypai-principal-gateway (:22085) shared by PrincipalIoExtension.ts
 * and OmpHooksBridge.ts (headless PreToolUse fail-closed fallback).
 */

export interface PrincipalApprovalRequest {
  title: string;
  summary: string;
  idempotencyKey: string;
  risk?: "normal" | "high";
  source?: string;
  sessionName?: string;
  sessionId?: string;
  sessionTitle?: string;
  approver?: string | null;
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

export interface PrincipalNotifyRequest {
  text: string;
  title?: string;
  mode?: "text" | "markdown" | "structured";
  source?: string;
  sessionId?: string;
  sessionTitle?: string;
  idempotencyKey?: string;
  priority?: "normal" | "high";
  signal?: AbortSignal;
}

export interface PrincipalAskRequest {
  question: string;
  options?: string[];
  allowMultiple?: boolean;
  freeText?: boolean;
  source?: string;
  sessionName?: string;
  sessionId?: string;
  sessionTitle?: string;
  approver?: string | null;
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
  async_follow_up?: boolean;
  routing_target?: string;
}

export function isPrincipalRoutingEnabled(): boolean {
  if (process.env.MYPAI_PRINCIPAL_ROUTING === "0") return false;
  if (process.env.OMP_EPHEMERAL === "1") return false;
  if (process.env.OMP_PRINCIPAL_APPROVALS === "0") return false;
  return Boolean(process.env.PRINCIPAL_GATEWAY_TOKEN?.trim());
}

/**
 * Detect whether the current omp session is an interactive TTY session.
 * Interactive TTY sessions route notifications only to :22085 and keep approvals/ask in TUI.
 * Non-interactive / RPC / background sessions route notifications, approvals, AND ask to :22085.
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
  return (
    process.env.MYPAI_PRINCIPAL_SOURCE?.trim() ||
    process.env.MYPAI_CALLER_SOURCE?.trim() ||
    "omp"
  );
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

function defaultApprover(): string | null {
  const val = process.env.MYPAI_SESSION_APPROVER?.trim();
  return val ? val : null;
}

function resolveSessionFields(
  sessionId?: string,
  sessionTitle?: string,
): { sessionId?: string; sessionTitle?: string } {
  const rawId = sessionId ?? process.env.MYPAI_SESSION_ID;
  const effId = typeof rawId === "string" && rawId.trim() ? rawId.trim().slice(0, 128) : undefined;
  const rawTitle = sessionTitle ?? process.env.MYPAI_SESSION_TITLE;
  const effTitle =
    typeof rawTitle === "string" && rawTitle.trim()
      ? rawTitle.replace(/\s+/g, " ").trim().slice(0, 200)
      : undefined;
  return { sessionId: effId, sessionTitle: effTitle };
}

function asciiHeaderValue(value: string): string {
  return value.replace(/[\r\n]+/g, " ").replace(/[^\x20-\x7e]/g, "").trim();
}

function attachSessionHeaders(
  headers: Record<string, string>,
  session: { sessionId?: string; sessionTitle?: string },
): void {
  if (session.sessionId) {
    const clean = asciiHeaderValue(session.sessionId);
    if (clean) headers["X-MyPAI-Session-Id"] = clean;
  }
  if (session.sessionTitle) {
    const clean = asciiHeaderValue(session.sessionTitle);
    if (clean) headers["X-MyPAI-Session-Title"] = clean;
  }
}

function sessionBodyFields(session: {
  sessionId?: string;
  sessionTitle?: string;
}): Record<string, string> {
  const out: Record<string, string> = {};
  if (session.sessionId) out.session_id = session.sessionId;
  if (session.sessionTitle) out.session_title = session.sessionTitle;
  return out;
}

function buildRequestSignal(timeoutMs: number, userSignal?: AbortSignal): AbortSignal {
  const timeoutSignal = AbortSignal.timeout(timeoutMs);
  return userSignal ? AbortSignal.any([userSignal, timeoutSignal]) : timeoutSignal;
}

export async function postPrincipalNotify(
  opts: PrincipalNotifyRequest,
): Promise<{ ok?: boolean; deferred?: boolean; channel?: string } | null> {
  const token = process.env.PRINCIPAL_GATEWAY_TOKEN?.trim();
  if (!token) return null;
  const session = resolveSessionFields(opts.sessionId, opts.sessionTitle);
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    Authorization: `Bearer ${token}`,
  };
  if (opts.idempotencyKey) {
    headers["Idempotency-Key"] = opts.idempotencyKey;
  }
  attachSessionHeaders(headers, session);
  try {
    const resp = await fetch(`${gatewayBaseUrl()}/v1/notifications`, {
      method: "POST",
      headers,
      body: JSON.stringify({
        source: opts.source ?? defaultSource(),
        mode: opts.mode ?? (opts.title ? "structured" : "markdown"),
        title: opts.title,
        text: opts.text,
        description: opts.title ? opts.text : "",
        idempotency_key: opts.idempotencyKey,
        priority: opts.priority ?? "normal",
        ...callerMetaFields(),
        ...sessionBodyFields(session),
      }),
      signal: buildRequestSignal(10_000, opts.signal),
    });
    if (!resp.ok) return null;
    return (await resp.json()) as { ok?: boolean; deferred?: boolean; channel?: string };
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
  const sessionName = opts.sessionName ?? process.env.MYPAI_PRINCIPAL_SOURCE?.trim();
  if (sessionName && !metadata.session) {
    metadata.session = sessionName;
  }
  const approver = opts.approver !== undefined ? opts.approver : defaultApprover();
  if (approver && !metadata.approver) {
    metadata.approver = approver;
  }
  const session = resolveSessionFields(opts.sessionId, opts.sessionTitle);
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    Authorization: `Bearer ${token}`,
    "Idempotency-Key": opts.idempotencyKey,
  };
  attachSessionHeaders(headers, session);
  try {
    const resp = await fetch(`${gatewayBaseUrl()}/v1/approvals`, {
      method: "POST",
      headers,
      body: JSON.stringify({
        source: opts.source ?? defaultSource(),
        title: opts.title,
        summary: opts.summary,
        risk: opts.risk ?? "normal",
        mode: "wait",
        ttl_seconds: ttl,
        idempotency_key: opts.idempotencyKey,
        metadata,
        ...callerMetaFields(),
        ...sessionBodyFields(session),
      }),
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
  const session = resolveSessionFields(opts.sessionId, opts.sessionTitle);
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
  const sessionName = opts.sessionName ?? process.env.MYPAI_PRINCIPAL_SOURCE?.trim();
  if (sessionName && !metadata.session) {
    metadata.session = sessionName;
  }
  const approver = opts.approver !== undefined ? opts.approver : defaultApprover();
  if (approver && !metadata.approver) {
    metadata.approver = approver;
  }
  try {
    const resp = await fetch(`${gatewayBaseUrl()}/v1/asks`, {
      method: "POST",
      headers,
      body: JSON.stringify({
        source: opts.source ?? defaultSource(),
        question: opts.question,
        options: opts.options ?? [],
        allow_multiple: Boolean(opts.allowMultiple),
        free_text: Boolean(opts.freeText),
        mode: "wait",
        ttl_seconds: ttl,
        idempotency_key: opts.idempotencyKey,
        metadata,
        ...callerMetaFields(),
        ...sessionBodyFields(session),
      }),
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
