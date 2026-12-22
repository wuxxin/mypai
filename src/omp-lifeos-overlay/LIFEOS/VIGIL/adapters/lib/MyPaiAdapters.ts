/**
 * MyPaiAdapters.ts — Host-owned Vigil adapters backed by MyPAI Principal Gateway (:22085).
 *
 * Bridges Linux systemd `mypai.target` units (`/v1/mypai`) and Dagu `lifeos-*` DAG runs
 * (`/v1/workflows/dags?prefix=lifeos-`) into stock Vigil `services`, `services_exit`, and
 * `workflows` snapshots so stock adapters keep 3-line surgical hook-ins.
 */

export const DEFAULT_GATEWAY_URL = "http://127.0.0.1:22085";
export const GATEWAY_TIMEOUT_MS = 5_000;

export interface GatewayAdapterOptions {
  env?: Record<string, string | undefined>;
  fetchImpl?: typeof fetch;
  now?: Date;
}

export interface MypaiServiceUnit {
  id: string;
  description?: string;
  load_state?: string;
  active_state?: string;
  sub_state?: string;
  slice?: string | null;
}

export interface VigilServicesSnapshot {
  expected: Array<{
    label: string;
    title: string;
    purpose: string;
    category: string;
    optIn: boolean;
  }>;
  loaded: string[];
  at: string;
}

export interface VigilServiceExitsSnapshot {
  at: string;
  jobs: Record<
    string,
    {
      pid: boolean;
      status: number;
      title?: string;
      purpose?: string;
    }
  >;
}

export type VigilWorkflowStatus =
  | "succeeded"
  | "failed"
  | "running"
  | "abandoned"
  | "timed_out"
  | "stopped"
  | "dropped";

export type VigilWorkflowsSnapshot = Record<
  string,
  {
    status: VigilWorkflowStatus;
    at: string;
    runs: number;
    runId?: string;
    late?: "medium" | "high";
  }
>;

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

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1", "[::1]"]);

export function isLoopbackHttpUrl(rawUrl: string): boolean {
  try {
    const parsed = new URL(rawUrl);
    if (parsed.protocol !== "http:") return false;
    if (parsed.username || parsed.password) return false;
    return LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase());
  } catch {
    return false;
  }
}

export function gatewayBaseUrl(
  env: Record<string, string | undefined> = process.env,
): string {
  const base = (env.PRINCIPAL_GATEWAY_URL?.trim() || DEFAULT_GATEWAY_URL).replace(/\/+$/, "");
  if (!isLoopbackHttpUrl(base)) {
    throw new Error(`Refusing non-loopback PRINCIPAL_GATEWAY_URL: ${base}`);
  }
  return base;
}

export function gatewayToken(
  env: Record<string, string | undefined> = process.env,
): string | null {
  const token = env.PRINCIPAL_GATEWAY_TOKEN?.trim();
  return token && token.length > 0 ? token : null;
}

export function hasGatewayToken(
  env: Record<string, string | undefined> = process.env,
): boolean {
  return gatewayToken(env) !== null;
}

async function fetchGatewayJson<T>(
  path: string,
  opts: GatewayAdapterOptions = {},
): Promise<T> {
  const env = opts.env ?? process.env;
  const token = gatewayToken(env);
  if (!token) {
    throw new Error("PRINCIPAL_GATEWAY_TOKEN is not set");
  }
  const url = `${gatewayBaseUrl(env)}${path}`;
  const fetchFn = opts.fetchImpl ?? fetch;
  const res = await fetchFn(url, {
    method: "GET",
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: "application/json",
    },
    redirect: "manual",
    signal: AbortSignal.timeout(GATEWAY_TIMEOUT_MS),
  });
  if (!res.ok) {
    const detail = (await res.text().catch(() => "")).trim().slice(0, 160);
    throw new Error(`Gateway ${path} returned HTTP ${res.status}${detail ? `: ${detail}` : ""}`);
  }
  return (await res.json()) as T;
}

/** Extract the first cron expression string from Dagu's schedule field (stripping CRON_TZ prefix). */
export function extractCronExpression(schedule: unknown): string | null {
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

const DOW_NAMES: Record<string, number> = {
  sun: 0,
  mon: 1,
  tue: 2,
  wed: 3,
  thu: 4,
  fri: 5,
  sat: 6,
};

function parseDowToken(raw: string): number | null {
  const lower = raw.trim().toLowerCase();
  if (lower in DOW_NAMES) return DOW_NAMES[lower]!;
  if (/^\d+$/.test(lower)) {
    const n = Number(lower);
    if (n === 7) return 0;
    if (n >= 0 && n <= 6) return n;
  }
  return null;
}

/** Derive expected interval in minutes from a Dagu cron schedule, or null when unknown/on-demand. */
export function cronPeriodMinutes(schedule: unknown): number | null {
  const expr = extractCronExpression(schedule);
  if (!expr) return null;

  const lower = expr.toLowerCase();
  if (lower === "@hourly") return 60;
  if (lower === "@daily" || lower === "@midnight") return 1440;
  if (lower === "@weekly") return 10080;

  const everyMatch = /^(?:@every|every)\s+(\d+)([mh])$/i.exec(expr);
  if (everyMatch) {
    const value = Number(everyMatch[1]);
    if (Number.isFinite(value) && value > 0) {
      return value * (everyMatch[2]!.toLowerCase() === "h" ? 60 : 1);
    }
  }

  const parts = expr.split(/\s+/);
  if (parts.length !== 5) return null;
  const [m, h, dom, mon, dow] = parts as [string, string, string, string, string];

  if (parts.every((p) => p === "*")) return 1;
  if (/^\*\/\d+$/.test(m) && h === "*" && dom === "*" && mon === "*" && dow === "*") {
    const step = Number(m.slice(2));
    return step > 0 ? step : null;
  }
  if (/^\*\/\d+$/.test(h) && dom === "*" && mon === "*" && dow === "*") {
    const step = Number(h.slice(2));
    return step > 0 ? step * 60 : null;
  }
  if (/^\d+(,\d+)+$/.test(m) && h === "*" && dom === "*" && mon === "*" && dow === "*") {
    const mins = m.split(",").map(Number).filter((n) => n >= 0 && n <= 59).sort((a, b) => a - b);
    if (mins.length >= 2) {
      const gaps = mins.map((x, i) => ((mins[(i + 1) % mins.length]! - x + 60) % 60) || 60);
      return Math.max(...gaps);
    }
  }
  if (/^\d+$/.test(m) && h === "*" && dom === "*" && mon === "*" && dow === "*") {
    return 60;
  }
  if (/^\d+$/.test(m) && /^\d+(,\d+)+$/.test(h) && dom === "*" && mon === "*" && dow === "*") {
    const hours = h.split(",").map(Number).filter((n) => n >= 0 && n <= 23).sort((a, b) => a - b);
    if (hours.length >= 2) {
      const gaps = hours.map((x, i) => ((hours[(i + 1) % hours.length]! - x + 24) % 24) || 24);
      return Math.max(...gaps) * 60;
    }
  }
  if (/^\d+$/.test(m) && /^\d+$/.test(h) && dom === "*" && mon === "*") {
    if (dow === "*") return 1440;
    const selected: number[] = [];
    for (const part of dow.split(",")) {
      const range = part.split("-");
      if (range.length === 2) {
        const start = parseDowToken(range[0]!);
        const end = parseDowToken(range[1]!);
        if (start !== null && end !== null) {
          if (start <= end) {
            for (let d = start; d <= end; d++) selected.push(d);
          } else {
            for (let d = start; d <= 6; d++) selected.push(d);
            for (let d = 0; d <= end; d++) selected.push(d);
          }
        }
      } else {
        const single = parseDowToken(part);
        if (single !== null) selected.push(single);
      }
    }
    const unique = [...new Set(selected)].sort((a, b) => a - b);
    if (unique.length > 0) {
      const gaps = unique.map((n, i) => ((unique[(i + 1) % unique.length]! - n + 7) % 7) || 7);
      return Math.max(...gaps) * 1440;
    }
  }
  return null;
}

/**
 * Matches LIFEOS/WORKFLOWS/sources/shared.ts `lateSeverity`:
 * null while within 2 periods + 15m, "medium" past that, "high" past 6 periods.
 */
export function lateSeverity(
  periodMinutes: number | null | undefined,
  lastRunAt: string | null | undefined,
  now: Date = new Date(),
): "medium" | "high" | null {
  if (!periodMinutes || periodMinutes <= 0 || !lastRunAt) return null;
  const last = Date.parse(lastRunAt);
  if (!Number.isFinite(last)) return null;
  const periods = (now.getTime() - last) / (periodMinutes * 60_000);
  return periods > 2 + 15 / periodMinutes ? (periods > 6 ? "high" : "medium") : null;
}

/** Vigil `services.ts` adapter backed by Gateway `GET /v1/mypai`. */
export async function liveMypaiServices(
  opts: GatewayAdapterOptions = {},
): Promise<VigilServicesSnapshot> {
  const now = opts.now ?? new Date();
  const data = await fetchGatewayJson<{ services?: MypaiServiceUnit[] }>("/v1/mypai", opts);
  const services = Array.isArray(data?.services) ? data.services : [];
  if (services.length === 0) {
    throw new Error("Gateway /v1/mypai returned no services");
  }

  const expected = services
    .filter((s) => typeof s?.id === "string" && s.load_state === "loaded")
    .map((s) => ({
      label: s.id,
      title: s.id.replace(/\.service$/, ""),
      purpose: s.description || s.slice || "mypai service",
      category: s.slice || "mypai",
      optIn: false,
    }));

  const loaded = services
    .filter(
      (s) =>
        typeof s?.id === "string" &&
        (s.active_state === "active" || s.active_state === "activating"),
    )
    .map((s) => s.id);

  return { expected, loaded, at: now.toISOString() };
}

/** Vigil `services_exit.ts` adapter backed by Gateway `GET /v1/mypai`. */
export async function liveMypaiServiceExits(
  opts: GatewayAdapterOptions = {},
): Promise<VigilServiceExitsSnapshot> {
  const now = opts.now ?? new Date();
  const data = await fetchGatewayJson<{ services?: MypaiServiceUnit[] }>("/v1/mypai", opts);
  const services = Array.isArray(data?.services) ? data.services : [];
  if (services.length === 0) {
    throw new Error("Gateway /v1/mypai returned no services");
  }

  const jobs: VigilServiceExitsSnapshot["jobs"] = {};
  for (const s of services) {
    if (typeof s?.id !== "string" || !s.id) continue;
    const label = s.id.replace(/\.service$/, "");
    jobs[label] = {
      pid: s.active_state === "active" || s.active_state === "activating",
      status: s.active_state === "failed" ? 1 : 0,
      title: label,
      ...(s.description ? { purpose: s.description } : {}),
    };
  }

  return { at: now.toISOString(), jobs };
}

export function mapDaguStatusToVigil(
  statusLabel: unknown,
  hasRun: boolean,
): "succeeded" | "failed" | "running" {
  if (!hasRun) return "succeeded";
  const label = typeof statusLabel === "string" ? statusLabel.trim().toLowerCase() : "";
  if (label === "succeeded" || label === "success") return "succeeded";
  if (
    label === "failed" ||
    label === "aborted" ||
    label === "rejected" ||
    label === "error" ||
    label === "canceled" ||
    label === "cancelled"
  ) {
    return "failed";
  }
  if (label === "running" || label === "queued") return "running";
  return "succeeded";
}

/** Vigil `workflows.ts` adapter backed by Gateway `GET /v1/workflows/dags?prefix=lifeos-`. */
export async function liveDaguLifeosWorkflows(
  opts: GatewayAdapterOptions = {},
): Promise<VigilWorkflowsSnapshot> {
  const now = opts.now ?? new Date();
  const data = await fetchGatewayJson<{ dags?: DaguDagItem[] }>(
    "/v1/workflows/dags?prefix=lifeos-",
    opts,
  );
  const dags = Array.isArray(data?.dags) ? data.dags : [];
  const snapshot: VigilWorkflowsSnapshot = {};

  for (const item of dags) {
    const rawName = (item.dag?.name || item.fileName || "").trim();
    const name = rawName.replace(/\.ya?ml$/i, "");
    if (!name) continue;

    const run = item.latestDAGRun ?? null;
    const hasRun = Boolean(
      run && (run.dagRunId || run.finishedAt || run.startedAt || run.statusLabel),
    );
    const status = mapDaguStatusToVigil(run?.statusLabel, hasRun);
    const at = run?.finishedAt || run?.startedAt || "";
    const runs = hasRun ? 1 : 0;
    const runId = typeof run?.dagRunId === "string" && run.dagRunId.trim() ? run.dagRunId.trim() : undefined;
    const late =
      !item.suspended && run?.finishedAt
        ? lateSeverity(cronPeriodMinutes(item.dag?.schedule), run.finishedAt, now)
        : null;

    snapshot[name] = {
      status,
      at,
      runs,
      ...(runId ? { runId } : {}),
      ...(late ? { late } : {}),
    };
  }

  return snapshot;
}

export interface WorkflowRowLike {
  status: string;
  at: string;
  runs: number;
  runId?: string;
}

/** True when a workflow row represents a new or newly-finished run relative to the previous cursor. */
export function hasWorkflowRunTransition(
  was: WorkflowRowLike | undefined,
  row: WorkflowRowLike,
): boolean {
  const added = row.runs - (was?.runs ?? 0);
  return Boolean(
    added > 0 ||
      (row.runId && row.runId !== was?.runId) ||
      (was?.status === "running" && row.status !== "running") ||
      (row.at && row.at !== was?.at && row.runs > 0),
  );
}

/** Stable Vigil occurrence key for a workflow run event (prefers Dagu dagRunId when present). */
export function workflowRunOccurrence(row: WorkflowRowLike): string {
  return row.runId ? `${row.runId}:${row.status}` : `${row.runs}:${row.at}`;
}
