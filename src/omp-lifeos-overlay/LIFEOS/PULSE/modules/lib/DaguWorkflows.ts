/**
 * DaguWorkflows.ts — Read-only `lifeos-*` Dagu DAG projection for Pulse Workflows v2.
 *
 * Fetches `GET ${PRINCIPAL_GATEWAY_URL}/v1/workflows/dags?prefix=lifeos-` with Bearer auth,
 * projects each DAG into a Pulse `WorkflowRecord`, merges cleanly into `Inventory` + `Activity`
 * + `LiveState`, and enforces strict 403 read-only protection on write routes for Dagu-owned DAGs.
 *
 * Zero non-node dependencies so both live Pulse and hermetic overlay tests can import directly.
 */

export const DEFAULT_GATEWAY_URL = "http://127.0.0.1:22085";
export const DAGU_FETCH_TIMEOUT_MS = 5_000;
export const DAGU_READ_ONLY_REASON = "Managed read-only by Dagu (:22080) / MyPAI WebUI";
export const DAGU_WRITE_REFUSAL_REASON =
  "This workflow is managed read-only by Dagu (:22080) / MyPAI WebUI. Dagu owns schedules and execution.";

export interface DaguScheduleEntry {
  expression?: string;
}

export interface DaguLatestRun {
  statusLabel?: string;
  finishedAt?: string;
  startedAt?: string;
  dagRunId?: string;
}

export interface DaguDagItem {
  fileName?: string;
  suspended?: boolean;
  dag?: {
    name?: string;
    description?: string;
    schedule?: Array<DaguScheduleEntry | string> | DaguScheduleEntry | string | null;
  };
  latestDAGRun?: DaguLatestRun | null;
}

export interface DaguTrigger {
  kind: "schedule" | "daemon" | "on-demand";
  expr: string | null;
  display: string;
  periodMinutes: number | null;
}

export interface DaguEvidence {
  kind: "run-log" | "state-file" | "log-mtime" | "launchd-exit" | "systemd-result" | "none";
  lastRunAt: string | null;
  lastStatus: "ok" | "error" | "unknown";
  source: string | null;
  runs: number | null;
}

type CardSlot = "purpose" | "input" | "steps" | "sop" | "output" | "destination";

export interface DaguCard {
  purpose: string | null;
  input: string | null;
  steps: Array<{ id: string; label: string; executor: "code" | "judgment" | "model" | "human" | "unknown" }>;
  sop: string | null;
  output: string | null;
  destination: string | null;
  inferred: CardSlot[];
  undeclared: CardSlot[];
}

export interface DaguWorkflowRecord {
  id: string;
  runtime: "workflow";
  name: string;
  title: string;
  group: string;
  enabled: boolean;
  declared: boolean;
  installed: "loaded" | "on-disk" | "absent" | "deployed" | "n/a";
  paused: boolean;
  trigger: DaguTrigger;
  evidence: DaguEvidence;
  card: DaguCard;
  definedIn: string;
  linked: string[];
}

export interface DaguActivityRow {
  key: string;
  recordId: string;
  at: string;
  startedAt: string | null;
  endedAt: string | null;
  durationMs: number | null;
  status: "ok" | "error" | "running" | "incomplete" | "skipped" | "unknown";
  origin: "run-log" | "evidence";
  source: string | null;
  detail: string | null;
  events: string[];
  dryRun: boolean;
  runId?: string | null;
  trigger?: string | null;
  timedOut?: boolean;
  steps?: Array<{
    id: string;
    status: string;
    attempts: number;
    startedAt: string | null;
    durationMs: number | null;
    error: string | null;
    timedOut: boolean;
  }>;
  dataClass?: string | null;
}

export interface DaguFetchOptions {
  env?: Record<string, string | undefined>;
  fetchImpl?: typeof fetch;
}

export interface DaguSnapshot {
  items: DaguDagItem[];
  records: DaguWorkflowRecord[];
}

const ACRONYMS: Record<string, string> = {
  lifeos: "LifeOS",
  mypai: "MyPAI",
  ai: "AI",
  api: "API",
  cli: "CLI",
  dag: "DAG",
  dagu: "Dagu",
  llm: "LLM",
  mcp: "MCP",
  omp: "OMP",
  pim: "PIM",
  stt: "STT",
  telos: "TELOS",
  tts: "TTS",
  ui: "UI",
};

/** Human-case a Dagu DAG slug (e.g. `lifeos-morning-brief` -> `LifeOS Morning Brief`). */
export function humanCaseTitle(name: string): string {
  return name
    .trim()
    .split(/[-_\s]+/)
    .filter(Boolean)
    .map((word) => {
      const lower = word.toLowerCase();
      if (lower in ACRONYMS) return ACRONYMS[lower]!;
      return lower.charAt(0).toUpperCase() + lower.slice(1);
    })
    .join(" ");
}

function extractScheduleExpression(schedule: unknown): string | null {
  let raw: string | null = null;
  if (typeof schedule === "string") {
    raw = schedule;
  } else if (Array.isArray(schedule)) {
    for (const item of schedule) {
      if (typeof item === "string" && item.trim()) {
        raw = item;
        break;
      }
      if (item && typeof item === "object" && typeof (item as DaguScheduleEntry).expression === "string") {
        const expr = (item as DaguScheduleEntry).expression!.trim();
        if (expr) {
          raw = expr;
          break;
        }
      }
    }
  } else if (schedule && typeof schedule === "object") {
    const expr = (schedule as DaguScheduleEntry).expression;
    if (typeof expr === "string" && expr.trim()) raw = expr;
  }
  if (!raw) return null;
  const cleaned = raw.trim().replace(/^(?:CRON_TZ|TZ)=\S+\s+/i, "").trim();
  return cleaned.length > 0 ? cleaned : null;
}

function formatEveryMinutes(minutes: number): string {
  if (!Number.isFinite(minutes) || minutes <= 0) return `every ${minutes}m`;
  if (minutes === 1) return "every minute";
  if (minutes === 60) return "hourly";
  if (minutes === 1440) return "daily";
  if (minutes === 10080) return "weekly";
  if (minutes % 1440 === 0) return `every ${minutes / 1440}d`;
  if (minutes % 60 === 0) return `every ${minutes / 60}h`;
  return `every ${Math.round(minutes)}m`;
}

const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"] as const;
const DAY_INDEX: Record<string, number> = {
  sun: 0,
  mon: 1,
  tue: 2,
  wed: 3,
  thu: 4,
  fri: 5,
  sat: 6,
};

function parseDow(raw: string): number | null {
  const lower = raw.trim().toLowerCase();
  if (lower in DAY_INDEX) return DAY_INDEX[lower]!;
  if (/^\d+$/.test(lower)) {
    const n = Number(lower);
    if (n === 7) return 0;
    if (n >= 0 && n <= 6) return n;
  }
  return null;
}

/** Pure cron parser deriving Pulse `Trigger` (`display` + `periodMinutes`) from Dagu's schedule field. */
export function parseDaguSchedule(schedule: unknown): DaguTrigger {
  const expr = extractScheduleExpression(schedule);
  if (!expr) {
    return { kind: "on-demand", expr: null, display: "on demand", periodMinutes: null };
  }

  const lower = expr.toLowerCase();
  if (lower === "@hourly") return { kind: "schedule", expr, display: "hourly", periodMinutes: 60 };
  if (lower === "@daily" || lower === "@midnight") {
    return { kind: "schedule", expr, display: "daily 00:00", periodMinutes: 1440 };
  }
  if (lower === "@weekly") {
    return { kind: "schedule", expr, display: "weekly Sun 00:00", periodMinutes: 10080 };
  }

  const everyMatch = /^(?:@every|every)\s+(\d+)([mh])$/i.exec(expr);
  if (everyMatch) {
    const minutes = Number(everyMatch[1]) * (everyMatch[2]!.toLowerCase() === "h" ? 60 : 1);
    return { kind: "schedule", expr, display: formatEveryMinutes(minutes), periodMinutes: minutes };
  }

  const parts = expr.split(/\s+/);
  if (parts.length !== 5) {
    return { kind: "schedule", expr, display: expr.slice(0, 200), periodMinutes: null };
  }
  const [m, h, dom, mon, dow] = parts as [string, string, string, string, string];

  if (parts.every((p) => p === "*")) {
    return { kind: "schedule", expr, display: "every minute", periodMinutes: 1 };
  }
  if (/^\*\/\d+$/.test(m) && h === "*" && dom === "*" && mon === "*" && dow === "*") {
    const minutes = Number(m.slice(2));
    if (minutes > 0) {
      return { kind: "schedule", expr, display: formatEveryMinutes(minutes), periodMinutes: minutes };
    }
  }
  if (/^\*\/\d+$/.test(h) && dom === "*" && mon === "*" && dow === "*") {
    const step = Number(h.slice(2));
    if (step > 0) {
      const minutes = step * 60;
      return { kind: "schedule", expr, display: formatEveryMinutes(minutes), periodMinutes: minutes };
    }
  }
  if (/^\d+(,\d+)+$/.test(m) && h === "*" && dom === "*" && mon === "*" && dow === "*") {
    const mins = m.split(",").map(Number).sort((a, b) => a - b);
    const gaps = mins.map((x, i) => ((mins[(i + 1) % mins.length]! - x + 60) % 60) || 60);
    if (gaps.every((g) => g === gaps[0])) {
      return { kind: "schedule", expr, display: formatEveryMinutes(gaps[0]!), periodMinutes: gaps[0]! };
    }
    return {
      kind: "schedule",
      expr,
      display: `hourly at ${mins.map((x) => `:${String(x).padStart(2, "0")}`).join(", ")}`,
      periodMinutes: Math.max(...gaps),
    };
  }
  if (/^\d+$/.test(m) && h === "*" && dom === "*" && mon === "*" && dow === "*") {
    return {
      kind: "schedule",
      expr,
      display: m === "0" ? "hourly" : `hourly at :${m.padStart(2, "0")}`,
      periodMinutes: 60,
    };
  }
  if (/^\d+$/.test(m) && /^\d+(,\d+)+$/.test(h) && dom === "*" && mon === "*" && dow === "*") {
    const hours = h.split(",").map(Number).sort((a, b) => a - b);
    const gaps = hours.map((x, i) => ((hours[(i + 1) % hours.length]! - x + 24) % 24) || 24);
    const mm = m.padStart(2, "0");
    return {
      kind: "schedule",
      expr,
      display: `daily ${hours.map((x) => `${String(x).padStart(2, "0")}:${mm}`).join(", ")}`,
      periodMinutes: Math.max(...gaps) * 60,
    };
  }
  if (/^\d+$/.test(m) && /^\d+$/.test(h) && dom === "*" && mon === "*") {
    const time = `${h.padStart(2, "0")}:${m.padStart(2, "0")}`;
    if (dow === "*") {
      return { kind: "schedule", expr, display: `daily ${time}`, periodMinutes: 1440 };
    }
    const selected: number[] = [];
    for (const part of dow.split(",")) {
      const range = part.split("-");
      if (range.length === 2) {
        const start = parseDow(range[0]!);
        const end = parseDow(range[1]!);
        if (start !== null && end !== null) {
          if (start <= end) {
            for (let d = start; d <= end; d++) selected.push(d);
          } else {
            for (let d = start; d <= 6; d++) selected.push(d);
            for (let d = 0; d <= end; d++) selected.push(d);
          }
        }
      } else {
        const single = parseDow(part);
        if (single !== null) selected.push(single);
      }
    }
    const unique = [...new Set(selected)].sort((a, b) => a - b);
    if (unique.length > 0) {
      const gaps = unique.map((n, i) => ((unique[(i + 1) % unique.length]! - n + 7) % 7) || 7);
      const label =
        unique.length === 1
          ? `weekly ${DAYS[unique[0]!]}`
          : unique.map((n) => DAYS[n]).join(", ");
      return {
        kind: "schedule",
        expr,
        display: `${label} ${time}`,
        periodMinutes: Math.max(...gaps) * 1440,
      };
    }
  }

  return { kind: "schedule", expr, display: expr.slice(0, 200), periodMinutes: null };
}

function daguLastStatus(statusLabel: unknown): "ok" | "error" | "unknown" {
  const label = typeof statusLabel === "string" ? statusLabel.trim().toLowerCase() : "";
  if (label === "succeeded" || label === "success") return "ok";
  if (
    label === "failed" ||
    label === "aborted" ||
    label === "rejected" ||
    label === "error" ||
    label === "canceled" ||
    label === "cancelled"
  ) {
    return "error";
  }
  return "unknown";
}

function daguActivityStatus(statusLabel: unknown): DaguActivityRow["status"] {
  const label = typeof statusLabel === "string" ? statusLabel.trim().toLowerCase() : "";
  if (label === "succeeded" || label === "success") return "ok";
  if (
    label === "failed" ||
    label === "aborted" ||
    label === "rejected" ||
    label === "error" ||
    label === "canceled" ||
    label === "cancelled"
  ) {
    return "error";
  }
  if (label === "running" || label === "queued") return "running";
  return "unknown";
}

function dagNameOf(item: DaguDagItem): string {
  return (item.dag?.name || item.fileName || "").trim().replace(/\.ya?ml$/i, "");
}

/** Project one Dagu `/api/v1/dags` item into a Pulse `WorkflowRecord`. */
export function projectDaguDagToRecord(item: DaguDagItem): DaguWorkflowRecord | null {
  const name = dagNameOf(item);
  if (!name) return null;

  const suspended = Boolean(item.suspended);
  const run = item.latestDAGRun ?? null;
  const hasRun = Boolean(
    run && (run.dagRunId || run.finishedAt || run.startedAt || run.statusLabel),
  );
  const definedIn = `~/.config/dagu/dags/${name}.yaml`;
  const purpose =
    typeof item.dag?.description === "string" && item.dag.description.trim()
      ? item.dag.description.trim().slice(0, 200)
      : null;

  const undeclared: CardSlot[] = [
    ...(purpose ? [] : (["purpose"] as CardSlot[])),
    "input",
    "steps",
    "sop",
    "output",
    "destination",
  ];

  return {
    id: `dagu:${name}`,
    runtime: "workflow",
    name,
    title: humanCaseTitle(name),
    group: "dagu-lifeos",
    enabled: !suspended,
    declared: true,
    installed: suspended ? "on-disk" : "loaded",
    paused: suspended,
    trigger: parseDaguSchedule(item.dag?.schedule),
    evidence: {
      kind: "run-log",
      lastRunAt: run?.finishedAt || run?.startedAt || null,
      lastStatus: hasRun ? daguLastStatus(run?.statusLabel) : "unknown",
      source: definedIn,
      runs: hasRun ? 1 : 0,
    },
    card: {
      purpose,
      input: null,
      steps: [],
      sop: null,
      output: null,
      destination: null,
      inferred: [],
      undeclared,
    },
    definedIn,
    linked: [],
  };
}

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1", "[::1]"]);

export function isLoopbackGatewayUrl(rawUrl: string): boolean {
  try {
    const parsed = new URL(rawUrl);
    if (parsed.protocol !== "http:") return false;
    if (parsed.username || parsed.password) return false;
    return LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase());
  } catch {
    return false;
  }
}

/** Fetch `lifeos-*` DAGs from Principal Gateway with graceful empty fallback if unreachable. */
export async function fetchDaguLifeosSnapshot(
  opts: DaguFetchOptions = {},
): Promise<DaguSnapshot> {
  const env = opts.env ?? process.env;
  const token = env.PRINCIPAL_GATEWAY_TOKEN?.trim();
  if (!token) return { items: [], records: [] };

  const gw = (env.PRINCIPAL_GATEWAY_URL?.trim() || DEFAULT_GATEWAY_URL).replace(/\/+$/, "");
  if (!isLoopbackGatewayUrl(gw)) return { items: [], records: [] };
  const fetchFn = opts.fetchImpl ?? fetch;

  try {
    const res = await fetchFn(`${gw}/v1/workflows/dags?prefix=lifeos-`, {
      method: "GET",
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: "application/json",
      },
      redirect: "manual",
      signal: AbortSignal.timeout(DAGU_FETCH_TIMEOUT_MS),
    });
    if (!res.ok) return { items: [], records: [] };
    const data = (await res.json()) as { dags?: DaguDagItem[] };
    const items = Array.isArray(data?.dags) ? data.dags : [];
    const records: DaguWorkflowRecord[] = [];
    for (const item of items) {
      const rec = projectDaguDagToRecord(item);
      if (rec) records.push(rec);
    }
    records.sort((a, b) => a.id.localeCompare(b.id));
    return { items, records };
  } catch {
    return { items: [], records: [] };
  }
}

function lateSeverity(
  periodMinutes: number | null | undefined,
  lastRunAt: string | null | undefined,
  now: Date,
): "medium" | "high" | null {
  if (!periodMinutes || periodMinutes <= 0 || !lastRunAt) return null;
  const last = Date.parse(lastRunAt);
  if (!Number.isFinite(last)) return null;
  const periods = (now.getTime() - last) / (periodMinutes * 60_000);
  return periods > 2 + 15 / periodMinutes ? (periods > 6 ? "high" : "medium") : null;
}

export interface InventoryLike {
  generatedAt: string;
  records: Array<{
    id: string;
    runtime: string;
    name: string;
    title: string;
    enabled: boolean;
    trigger: { kind: string; periodMinutes: number | null };
    evidence: { lastRunAt: string | null; lastStatus: string };
    [k: string]: unknown;
  }>;
  findings: Array<{
    kind: string;
    severity: "high" | "medium" | "low";
    ids: string[];
    sentence: string;
    acknowledged: boolean;
  }>;
  sops: unknown[];
  errors: Array<{ source: string; message: string }>;
  summary: {
    total: number;
    byRuntime: Record<string, number>;
    scheduled: number;
    onDemand: number;
    healthy: number;
    attention: number;
    [k: string]: unknown;
  };
}

/**
 * Merge projected Dagu records into a Pulse `Inventory`, recomputing summary counts
 * and stripping the stale macOS-only `launchd` error on Linux when Dagu records are active.
 */
export function mergeDaguInventory<T extends InventoryLike>(
  inv: T,
  daguRecords: DaguWorkflowRecord[],
  opts: { platform?: string; now?: Date } = {},
): T {
  if (daguRecords.length === 0) return inv;

  const platform = opts.platform ?? process.platform;
  const now = opts.now ?? new Date();
  const daguIds = new Set(daguRecords.map((r) => r.id));

  const records = [
    ...inv.records.filter((r) => !daguIds.has(r.id)),
    ...daguRecords,
  ].sort((a, b) => a.id.localeCompare(b.id));

  const findings = inv.findings.filter((f) => !f.ids.some((id) => daguIds.has(id)));
  for (const r of daguRecords) {
    if (!r.enabled) continue;
    const late =
      r.trigger.kind === "schedule"
        ? lateSeverity(r.trigger.periodMinutes, r.evidence.lastRunAt, now)
        : null;
    if (late) {
      findings.push({
        kind: "late",
        severity: late,
        ids: [r.id],
        sentence: `${r.title} has not run on time.`,
        acknowledged: false,
      });
    }
    if (r.evidence.lastStatus === "error") {
      findings.push({
        kind: "failing",
        severity: "high",
        ids: [r.id],
        sentence: `${r.title} last reported a failure.`,
        acknowledged: false,
      });
    }
  }

  const byRuntime: Record<string, number> = { ...inv.summary.byRuntime };
  for (const key of Object.keys(byRuntime)) byRuntime[key] = 0;
  for (const r of records) {
    byRuntime[r.runtime] = (byRuntime[r.runtime] ?? 0) + 1;
  }

  const scheduledRecords = records.filter((r) => r.trigger.kind === "schedule" && r.enabled);
  const afflicted = new Set(
    findings
      .filter((f) => !f.acknowledged && f.severity !== "low")
      .flatMap((f) => f.ids),
  );

  const errors =
    platform === "linux"
      ? inv.errors.filter((e) => e.source !== "launchd")
      : inv.errors;

  const slots = scheduledRecords.reduce((n, r) => {
    const undeclared = (r as { card?: { undeclared?: unknown[] } }).card?.undeclared;
    return n + Math.max(0, 6 - (Array.isArray(undeclared) ? undeclared.length : 6));
  }, 0);

  return {
    ...inv,
    records,
    findings,
    errors,
    summary: {
      ...inv.summary,
      total: records.length,
      byRuntime,
      scheduled: scheduledRecords.length,
      onDemand: records.filter((r) => r.trigger.kind === "on-demand").length,
      healthy: scheduledRecords.filter((r) => !afflicted.has(r.id)).length,
      attention: findings.filter((f) => !f.acknowledged).length,
      cardCoverage: scheduledRecords.length ? slots / (6 * scheduledRecords.length) : 0,
    },
  };
}

/** Convert Dagu `latestDAGRun` entries into Pulse Activity rows. */
export function daguActivityRows(items: DaguDagItem[]): DaguActivityRow[] {
  const rows: DaguActivityRow[] = [];
  for (const item of items) {
    const name = dagNameOf(item);
    const run = item.latestDAGRun;
    if (!name || !run) continue;

    const startedAt =
      typeof run.startedAt === "string" && Number.isFinite(Date.parse(run.startedAt))
        ? run.startedAt
        : null;
    const endedAt =
      typeof run.finishedAt === "string" && Number.isFinite(Date.parse(run.finishedAt))
        ? run.finishedAt
        : null;
    const at = startedAt ?? endedAt;
    if (!at) continue;

    const durationMs =
      startedAt && endedAt
        ? Math.max(0, Date.parse(endedAt) - Date.parse(startedAt))
        : null;
    const recordId = `dagu:${name}`;
    const trigger = parseDaguSchedule(item.dag?.schedule).kind;
    const runId = typeof run.dagRunId === "string" && run.dagRunId.trim() ? run.dagRunId.trim() : null;

    rows.push({
      key: `${recordId}@${runId ?? at}`,
      recordId,
      at,
      startedAt,
      endedAt,
      durationMs,
      status: daguActivityStatus(run.statusLabel),
      origin: "run-log",
      source: `~/.config/dagu/dags/${name}.yaml`,
      detail: run.statusLabel ? `Dagu run (${run.statusLabel})` : "Dagu latest run",
      events: [],
      dryRun: false,
      runId,
      trigger,
    });
  }
  return rows;
}

export interface LiveStateLike {
  runnable: Record<string, { allowed: true; label: string } | { allowed: false; reason: string }>;
  [k: string]: unknown;
}

/** Mark every Dagu `dagu:*` record non-runnable from Pulse with the read-only Dagu reason. */
export function applyDaguLiveState<T extends LiveStateLike>(
  live: T,
  records: ReadonlyArray<{ id: string }>,
): T {
  const runnable = { ...live.runnable };
  for (const r of records) {
    if (r.id.startsWith("dagu:")) {
      runnable[r.id] = { allowed: false, reason: DAGU_READ_ONLY_REASON };
    }
  }
  return { ...live, runnable };
}

function isDaguTargetName(value: unknown): boolean {
  if (typeof value !== "string") return false;
  const trimmed = value.trim().toLowerCase();
  return (
    trimmed.startsWith("dagu:") ||
    trimmed.startsWith("lifeos-") ||
    trimmed.startsWith("workflow:lifeos-")
  );
}

/** True when a write payload targets a Dagu-owned `lifeos-*` / `dagu:*` workflow. */
export function isDaguReadOnlyTarget(body: unknown): boolean {
  if (!body || typeof body !== "object" || Array.isArray(body)) return false;
  const obj = body as Record<string, unknown>;
  return (
    isDaguTargetName(obj.id) ||
    isDaguTargetName(obj.name) ||
    isDaguTargetName(obj.workflow) ||
    isDaguTargetName(obj.upstream) ||
    isDaguTargetName(obj.downstream) ||
    isDaguTargetName(obj.after)
  );
}

/** Returns HTTP 403 JSON when a Pulse Workflows write route targets a Dagu-owned DAG, else null. */
export function daguReadOnlyRefusal(body: unknown): Response | null {
  if (!isDaguReadOnlyTarget(body)) return null;
  return Response.json(
    { ok: false, reason: DAGU_WRITE_REFUSAL_REASON },
    { status: 403 },
  );
}
