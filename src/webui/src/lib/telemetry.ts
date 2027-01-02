import { shortHandle } from './format';
import type {
  ActiveRunsSummary,
  AgentSession,
  CallTreeApiNode,
  CallTreeApiResponse,
  FinishedAgentSummary,
  HookGuardRoiEntry,
  NormalizedTurn,
  OverviewResponse,
  RootSessionClass,
  RouterHierarchyModel,
  RouterSubRequest,
  SessionLiveTarget,
  SystemdUnit,
  TelemetrySummaryRange,
  TelemetryUsageBucket,
  UnitsGroup,
} from './types';

export interface CallTreeNode {
  turn: NormalizedTurn;
  children: CallTreeNode[];
  depth: number;
}

export function normalizeRpcTurn(raw: Record<string, unknown>): NormalizedTurn {
  const sessionName = String(raw.session ?? raw.name ?? '—');
  const status = String(raw.status ?? (raw.active ? 'running' : 'done')).toLowerCase();
  const inTok =
    typeof raw.input_tokens === 'number'
      ? raw.input_tokens
      : typeof raw.uncached_tokens === 'number'
        ? raw.uncached_tokens
        : null;
  const cachedTok =
    typeof raw.cached_input_tokens === 'number'
      ? raw.cached_input_tokens
      : typeof raw.cached_tokens === 'number'
        ? raw.cached_tokens
        : null;
  const turnId = raw.turn_id !== undefined && raw.turn_id !== null ? String(raw.turn_id) : '';
  return {
    kind: 'rpc',
    call_id: raw.call_id ? String(raw.call_id) : `rpc:${sessionName}:${turnId}`,
    short_id: raw.short_id ? String(raw.short_id) : turnId ? `RPC #${turnId}` : 'RPC',
    parent_call_id: raw.parent_call_id ? String(raw.parent_call_id) : null,
    root_session_class: raw.root_session_class ? String(raw.root_session_class) : null,
    runner: String(raw.runner ?? 'omp-rpc'),
    lane: raw.lane ? String(raw.lane) : null,
    source: String(raw.source ?? sessionName),
    caller_type: raw.caller_type ? String(raw.caller_type) : 'session',
    client_id: raw.client_id ? String(raw.client_id) : null,
    model: String(raw.model ?? '—'),
    resolved_model: raw.resolved_model ? String(raw.resolved_model) : null,
    title: raw.title ? String(raw.title) : raw.session_title ? String(raw.session_title) : null,
    harness_call: raw.harness_call ? String(raw.harness_call) : null,
    session_size_bytes:
      typeof raw.session_size_bytes === 'number' ? raw.session_size_bytes : null,
    session_id: raw.session_id ? String(raw.session_id) : null,
    session_name: sessionName,
    status,
    input_tokens: inTok,
    cached_input_tokens: cachedTok,
    output_tokens: typeof raw.output_tokens === 'number' ? raw.output_tokens : null,
    tool_calls: typeof raw.tool_calls === 'number' ? raw.tool_calls : null,
    duration_ms: typeof raw.duration_ms === 'number' ? raw.duration_ms : null,
    cost_usd: typeof raw.cost_usd === 'number' ? raw.cost_usd : null,
    error_summary: raw.error_summary ? String(raw.error_summary) : null,
    started_at: raw.started_at ? String(raw.started_at) : null,
    finished_at: raw.finished_at ? String(raw.finished_at) : null,
  };
}

export function normalizeOneOffTurn(raw: Record<string, unknown>): NormalizedTurn {
  const callId = String(raw.call_id ?? '');
  return {
    kind: 'oneoff',
    call_id: callId,
    short_id: raw.short_id ? String(raw.short_id) : shortHandle(callId) || 'CL-?',
    parent_call_id: raw.parent_call_id ? String(raw.parent_call_id) : null,
    root_session_class: raw.root_session_class ? String(raw.root_session_class) : null,
    runner: String(raw.runner ?? 'oneoff'),
    lane: raw.lane ? String(raw.lane) : null,
    source: String(raw.source ?? '—'),
    caller_type: raw.caller_type ? String(raw.caller_type) : null,
    client_id: raw.client_id ? String(raw.client_id) : null,
    model: String(raw.model ?? '—'),
    resolved_model: raw.resolved_model ? String(raw.resolved_model) : null,
    title: raw.title ? String(raw.title) : null,
    harness_call: raw.harness_call ? String(raw.harness_call) : null,
    session_size_bytes:
      typeof raw.session_size_bytes === 'number' ? raw.session_size_bytes : null,
    session_id: raw.session_id ? String(raw.session_id) : null,
    session_name: null,
    status: String(raw.status ?? 'running').toLowerCase(),
    input_tokens: typeof raw.input_tokens === 'number' ? raw.input_tokens : null,
    cached_input_tokens:
      typeof raw.cached_input_tokens === 'number' ? raw.cached_input_tokens : null,
    output_tokens: typeof raw.output_tokens === 'number' ? raw.output_tokens : null,
    tool_calls: null,
    duration_ms: typeof raw.duration_ms === 'number' ? raw.duration_ms : null,
    cost_usd: typeof raw.cost_usd === 'number' ? raw.cost_usd : null,
    error_summary: raw.error_summary ? String(raw.error_summary) : null,
    started_at: raw.started_at ? String(raw.started_at) : null,
    finished_at: raw.finished_at ? String(raw.finished_at) : null,
  };
}

export function normalizeUnifiedTurn(raw: Record<string, unknown>): NormalizedTurn {
  const callerType = String(raw.caller_type ?? '').toLowerCase();
  const kind = String(raw.kind ?? '').toLowerCase();
  if (kind === 'rpc' || callerType === 'session' || (raw.session && !raw.runner)) {
    return normalizeRpcTurn({
      ...raw,
      session: raw.session ?? raw.session_name ?? raw.session_id ?? raw.source,
    });
  }
  return normalizeOneOffTurn(raw);
}

/**
 * Consume unified `overview.turns` when provided by Phase 18 Gateway, falling back gracefully
 * to legacy `rpc_turns` + `oneoffs` payloads if older fixtures are passed.
 */
export function getUnifiedTurns(overview: OverviewResponse | null | undefined): NormalizedTurn[] {
  if (!overview) return [];
  let rawNormalized: NormalizedTurn[];
  if (Array.isArray(overview.turns)) {
    rawNormalized = overview.turns
      .filter((r): r is Record<string, unknown> => Boolean(r) && typeof r === 'object')
      .map(normalizeUnifiedTurn);
  } else {
    const list: NormalizedTurn[] = [];
    const rpcRaw = Array.isArray(overview.rpc_turns) ? overview.rpc_turns : overview.telemetry ?? [];
    for (const r of rpcRaw) {
      if (r && typeof r === 'object') list.push(normalizeRpcTurn(r));
    }
    const oneOffRaw = Array.isArray(overview.oneoffs) ? overview.oneoffs : [];
    for (const r of oneOffRaw) {
      if (r && typeof r === 'object') list.push(normalizeOneOffTurn(r));
    }
    rawNormalized = list;
  }

  // Guarantee unique non-empty call_id keys so keyed Svelte {#each} blocks never throw each_key_duplicate
  const seen = new Set<string>();
  const deduped: NormalizedTurn[] = [];
  for (let i = 0; i < rawNormalized.length; i += 1) {
    const row = rawNormalized[i];
    const baseKey = row.call_id.trim() || `turn:${row.source}:${row.started_at ?? i}`;
    if (seen.has(baseKey)) {
      continue;
    }
    seen.add(baseKey);
    deduped.push(baseKey === row.call_id ? row : { ...row, call_id: baseKey });
  }
  return deduped;
}

export function extractRouterHierarchy(
  overview: OverviewResponse | null | undefined,
): RouterHierarchyModel[] {
  if (!overview) return [];
  const candidates = [
    overview.router_usage?.models_hierarchy,
    overview.host?.inference_router?.models_hierarchy,
    overview.host?.inference_router?.router_usage?.models_hierarchy,
  ];
  for (const list of candidates) {
    if (Array.isArray(list) && list.length > 0) {
      return list;
    }
  }
  return [];
}

export interface HostHealthSummary {
  healthy: boolean;
  failingCount: number;
  issues: string[];
  summaryTooltip: string;
}

function collectFailedUnits(grp: UnitsGroup | null | undefined): SystemdUnit[] {
  if (!grp) return [];
  const all = [
    ...(grp.targets ?? []),
    ...(grp.services ?? []),
    ...(grp.timers ?? []),
    ...(grp.slices ?? []),
  ];
  return all.filter(
    (u) =>
      String(u.active_state ?? '').toLowerCase() === 'failed' ||
      String(u.sub_state ?? '').toLowerCase() === 'failed',
  );
}

/**
 * Compute consolidated `Host` header pill state (retiring separate GW/LLM/Sig/Mob pills).
 * Returns green healthy state when failingCount === 0, or crisp red failing count badge otherwise.
 */
export function computeHostHealth(overview: OverviewResponse | null | undefined): HostHealthSummary {
  if (!overview) {
    return {
      healthy: true,
      failingCount: 0,
      issues: [],
      summaryTooltip: 'Host telemetry loading…',
    };
  }

  const issues: string[] = [];
  const daemons = overview.daemons;

  if (daemons?.gateway && !daemons.gateway.ok) {
    issues.push('Gateway offline');
  }
  if (daemons?.gateway && !daemons.gateway.sse_connected) {
    issues.push('Signal SSE disconnected');
  }

  const router = overview.host?.inference_router;
  const routerOk = Boolean(daemons?.local_router?.ok || overview.inference?.ok || router?.ok);
  const routerSkipped = Boolean(daemons?.local_router?.skipped || overview.inference?.skipped);
  if (!routerSkipped) {
    if (!routerOk) {
      issues.push('local-router offline');
    } else if (router?.degraded) {
      issues.push('local-router degraded');
    }
  }

  if (daemons?.dagu && !daemons.dagu.skipped && !daemons.dagu.ok) {
    issues.push('Dagu offline');
  }
  if (daemons?.pulse && !daemons.pulse.skipped && !daemons.pulse.ok) {
    issues.push('Pulse offline');
  }
  if (daemons?.syncthing && !daemons.syncthing.skipped && !daemons.syncthing.ok) {
    issues.push('Syncthing offline');
  }

  const mobileAvailExplicit =
    overview.host?.mobile_devices?.available ?? overview.mobile_presence?.available;
  if (mobileAvailExplicit === false) {
    issues.push('GSConnect unavailable');
  }

  const failedUnits = [
    ...collectFailedUnits(overview.host?.mypai),
    ...collectFailedUnits(overview.host?.local_inference),
  ];
  for (const unit of failedUnits) {
    issues.push(`${unit.id || unit.name || 'unit'} failed`);
  }

  const failingCount = issues.length;
  const summaryTooltip =
    failingCount === 0
      ? 'All services healthy (GW, local-router, Signal SSE, GSConnect)'
      : `${failingCount} degraded/failed: ${issues.join(' · ')}`;

  return {
    healthy: failingCount === 0,
    failingCount,
    issues,
    summaryTooltip,
  };
}

export function matchesSessionFilter(row: NormalizedTurn, filter: string | null): boolean {
  if (!filter) return true;
  if (
    row.session_id === filter ||
    row.session_name === filter ||
    row.source === filter ||
    (row.session_name !== null && `session:${row.session_name}` === filter) ||
    `session:${row.source}` === filter
  ) {
    return true;
  }
  // Match active Dagu roster entries (`dagu:<dag>:<run_id>` or `dagu:<dag>/<short>`)
  // against workflow turns emitted before session_id tagging (e.g. `workflow:build-local`).
  if (filter.startsWith('dagu:')) {
    const rest = filter.slice('dagu:'.length);
    const dagName = rest.split(/[:/]/, 1)[0]?.trim();
    if (dagName && row.session_id === null && row.source === `workflow:${dagName}`) {
      return true;
    }
  }
  return false;
}

function compareDescTime(a: NormalizedTurn, b: NormalizedTurn): number {
  const ta = a.started_at ? Date.parse(a.started_at) : 0;
  const tb = b.started_at ? Date.parse(b.started_at) : 0;
  if (!Number.isNaN(tb) && !Number.isNaN(ta) && tb !== ta) return tb - ta;
  return b.call_id.localeCompare(a.call_id);
}

function compareAscTime(a: NormalizedTurn, b: NormalizedTurn): number {
  const ta = a.started_at ? Date.parse(a.started_at) : 0;
  const tb = b.started_at ? Date.parse(b.started_at) : 0;
  if (!Number.isNaN(ta) && !Number.isNaN(tb) && ta !== tb) return ta - tb;
  return a.call_id.localeCompare(b.call_id);
}

export function buildCallTree(rows: NormalizedTurn[]): CallTreeNode[] {
  const byId = new Map<string, NormalizedTurn>();
  for (const r of rows) {
    if (r.call_id) byId.set(r.call_id, r);
  }
  const childrenMap = new Map<string, NormalizedTurn[]>();
  const roots: NormalizedTurn[] = [];
  for (const r of rows) {
    const pid = r.parent_call_id;
    if (pid && pid !== r.call_id && byId.has(pid)) {
      const list = childrenMap.get(pid) ?? [];
      list.push(r);
      childrenMap.set(pid, list);
    } else {
      roots.push(r);
    }
  }
  roots.sort(compareDescTime);
  for (const list of childrenMap.values()) {
    list.sort(compareAscTime);
  }

  const visited = new Set<string>();
  function toNode(turn: NormalizedTurn, depth: number): CallTreeNode {
    visited.add(turn.call_id);
    const kids = (childrenMap.get(turn.call_id) ?? [])
      .filter((c) => !visited.has(c.call_id))
      .map((c) => toNode(c, depth + 1));
    return { turn, children: kids, depth };
  }

  const out: CallTreeNode[] = [];
  for (const root of roots) {
    if (!visited.has(root.call_id)) {
      out.push(toNode(root, 0));
    }
  }
  // Guard against disconnected cycles
  for (const r of rows) {
    if (!visited.has(r.call_id)) {
      out.push(toNode(r, 0));
    }
  }
  return out;
}

export function turnElapsedSeconds(turn: NormalizedTurn, nowMs: number = Date.now()): number | null {
  if (turn.duration_ms !== null && turn.duration_ms !== undefined) {
    return turn.duration_ms / 1000;
  }
  if (turn.status === 'running' && turn.started_at) {
    const started = Date.parse(turn.started_at);
    if (!Number.isNaN(started)) {
      return Math.max(0, (nowMs - started) / 1000);
    }
  }
  return null;
}

const INACTIVE_AGENT_STATUSES = new Set([
  'stopped',
  'offline',
  'dead',
  'error',
  'disabled',
  'asleep',
]);

const BUSY_AGENT_STATUSES = new Set(['running', 'busy', 'working']);
const ACTIVE_AGENT_STATUSES = new Set(['active', 'ready', 'awake']);
const IN_FLIGHT_BOARD_STATUSES = new Set(['planning', 'building', 'verifying', 'shipping']);

export type SessionStatusTone = 'running' | 'active' | 'idle';

export function classifySessionStatus(ag: {
  busy?: boolean;
  status?: string | null;
}): SessionStatusTone {
  const st = String(ag.status ?? '').toLowerCase();
  if (Boolean(ag.busy) || BUSY_AGENT_STATUSES.has(st)) return 'running';
  if (ACTIVE_AGENT_STATUSES.has(st)) return 'active';
  return 'idle';
}

function parseDaguTarget(raw: string): SessionLiveTarget | null {
  const cleaned = raw.trim().replace(/^dagu:/, '');
  if (!cleaned) return null;
  // Prefer `dagu:{dagName}:{full_run_id}` (session_id format), then `dagu:{dagName}/{run_id}`
  const colonIdx = cleaned.indexOf(':');
  if (colonIdx > 0) {
    const dagName = cleaned.slice(0, colonIdx).trim();
    const runId = cleaned.slice(colonIdx + 1).trim();
    if (dagName && runId) {
      return { kind: 'dagu', dagName, runId, title: `dagu:${dagName}/${runId}` };
    }
  }
  const slashIdx = cleaned.indexOf('/');
  if (slashIdx > 0) {
    const dagName = cleaned.slice(0, slashIdx).trim();
    const runId = cleaned.slice(slashIdx + 1).trim();
    if (dagName && runId) {
      return { kind: 'dagu', dagName, runId, title: `dagu:${dagName}/${runId}` };
    }
  }
  return null;
}

/**
 * Resolve the cookie-only read-only live target for an active agent/run row.
 * - RPC sessions (`session:<name>`): always parse session name from `ag.id` first
 *   (never preferring `ag.session_id` UUID over `ag.id`).
 * - Dagu runs: always parse `dag_name` and full `run_id` from `ag.session_id`
 *   (`dagu:{wf}:{full_run_id}`) first (never preferring truncated 8-char `ag.id`).
 */
export function resolveLiveTarget(ag: AgentSession): SessionLiveTarget | null {
  const st = classifySessionStatus(ag);
  const rawId = typeof ag.id === 'string' ? ag.id.trim() : '';
  const rawSource = typeof ag.source === 'string' ? ag.source.trim() : '';
  const rawSid = typeof ag.session_id === 'string' ? ag.session_id.trim() : '';

  if (rawId === 'mypai-gateway' || rawSource === 'mypai-gateway' || ag.kind === 'gateway') {
    return { kind: 'gateway', title: 'mypai-gateway' };
  }

  if (
    rawId.startsWith('session:') ||
    ag.type === 'rpc' ||
    rawSource.startsWith('session:') ||
    rawSource.startsWith('session/')
  ) {
    let name = '';
    if (rawId.startsWith('session:')) {
      name = rawId.slice('session:'.length).trim();
    } else if (rawSource.startsWith('session:')) {
      name = rawSource.slice('session:'.length).trim();
    } else if (rawSource.startsWith('session/')) {
      name = rawSource.slice('session/'.length).trim();
    } else if (rawId) {
      name = rawId.replace(/^session:/, '').trim();
    } else if (rawSid) {
      name = rawSid.replace(/^session:/, '').trim();
    }
    if (name === 'lifeos-ops' || name === 'principal-chat') {
      return { kind: 'rpc', sessionName: name, title: `session:${name}` };
    }
    if (st === 'running' && name) {
      return { kind: 'rpc', sessionName: name, title: `session:${name}` };
    }
  }

  if (
    ag.type === 'workflow' ||
    rawSid.startsWith('dagu:') ||
    rawId.startsWith('dagu:') ||
    rawSource.startsWith('dagu:') ||
    rawSource.endsWith('/dagu')
  ) {
    if (rawSid.startsWith('dagu:')) {
      const fromSid = parseDaguTarget(rawSid);
      if (fromSid) return fromSid;
    }
    if (rawId.startsWith('dagu:')) {
      const fromId = parseDaguTarget(rawId);
      if (fromId) return fromId;
    }
    if (rawSid) {
      const fromSidFallback = parseDaguTarget(rawSid);
      if (fromSidFallback) return fromSidFallback;
    }
    if (rawId) {
      const fromIdFallback = parseDaguTarget(rawId);
      if (fromIdFallback) return fromIdFallback;
    }
  }

  return null;
}

/**
 * Resolve a Live View target for a `Recent Finished` entry (e.g., completed Dagu workflow
 * step logs via `/ui/sessions/live/dagu/{dag}/{run_id}`, or named RPC session).
 */
export function resolveFinishedLiveTarget(fa: FinishedAgentSummary): SessionLiveTarget | null {
  const rawSid = typeof fa.session_id === 'string' ? fa.session_id.trim() : '';
  const rawAid = typeof fa.agent_id === 'string' ? fa.agent_id.trim() : '';
  const rawSrc = typeof fa.source === 'string' ? fa.source.trim() : '';
  const displayTitle = typeof fa.title === 'string' && fa.title.trim() ? fa.title.trim() : null;

  if (rawSid.startsWith('dagu:')) {
    const parsed = parseDaguTarget(rawSid);
    if (parsed) return { ...parsed, title: displayTitle || parsed.title };
  }
  if (rawAid.startsWith('dagu:')) {
    const parsed = parseDaguTarget(rawAid);
    if (parsed) return { ...parsed, title: displayTitle || parsed.title };
  }
  if (rawSrc.startsWith('session:')) {
    const name = rawSrc.slice('session:'.length).trim();
    if (name === 'principal-chat' || name === 'lifeos-ops' || name === 'agy-ops') {
      return { kind: 'rpc', sessionName: name, title: `session:${name}` };
    }
  }
  return null;
}

function clampNonNegInt(val: unknown): number {
  const num = Number(val);
  if (!Number.isFinite(num) || num < 0) return 0;
  return Math.floor(num);
}

/**
 * Consume `overview.active_runs` when provided by the Gateway, or derive an equivalent
 * summary gracefully from `agents`, `rpc_turns`/`oneoffs`, and `board` when absent.
 */
export function deriveActiveRunsSummary(
  overview: OverviewResponse | null | undefined,
): ActiveRunsSummary {
  if (!overview) {
    return {
      active_sessions: 0,
      busy_sessions: 0,
      running_turns: 0,
      active_board_cards: 0,
      total_running: 0,
    };
  }

  const raw = overview.active_runs;
  if (raw && typeof raw === 'object') {
    const active_sessions = clampNonNegInt(raw.active_sessions);
    const busy_sessions = clampNonNegInt(raw.busy_sessions);
    const running_turns = clampNonNegInt(raw.running_turns);
    const active_board_cards = clampNonNegInt(raw.active_board_cards);
    const total_running =
      raw.total_running !== undefined && raw.total_running !== null
        ? clampNonNegInt(raw.total_running)
        : Math.max(busy_sessions, running_turns) + active_board_cards;
    return {
      active_sessions,
      busy_sessions,
      running_turns,
      active_board_cards,
      total_running,
    };
  }

  const agents = Array.isArray(overview.agents) ? overview.agents : [];
  let activeSessions = 0;
  let busySessions = 0;
  for (const agent of agents) {
    if (!agent || typeof agent !== 'object') continue;
    if (String(agent.type ?? '') === 'workflow') continue;
    const status = String(agent.status ?? '').toLowerCase();
    const isBusy = Boolean(agent.busy) || BUSY_AGENT_STATUSES.has(status);
    if (isBusy) {
      busySessions += 1;
      activeSessions += 1;
    } else if (!INACTIVE_AGENT_STATUSES.has(status)) {
      activeSessions += 1;
    }
  }

  const turnRows = Array.isArray(overview.turns)
    ? overview.turns
    : [
        ...(Array.isArray(overview.rpc_turns)
          ? overview.rpc_turns
          : Array.isArray(overview.telemetry)
            ? overview.telemetry
            : []),
        ...(Array.isArray(overview.oneoffs) ? overview.oneoffs : []),
      ];
  let runningTurns = 0;
  for (const row of turnRows) {
    if (!row || typeof row !== 'object') continue;
    const st = String((row as Record<string, unknown>).status ?? '').toLowerCase();
    const activeFlag = Boolean((row as Record<string, unknown>).active);
    if (st === 'running' || activeFlag) {
      runningTurns += 1;
    }
  }

  const boardCards = Array.isArray(overview.board?.cards) ? overview.board.cards : [];
  const countedBoard = boardCards.filter((c) =>
    IN_FLIGHT_BOARD_STATUSES.has(String(c.status ?? '').toLowerCase()),
  ).length;
  const activeBoardCards =
    typeof overview.board?.in_flight_count === 'number'
      ? clampNonNegInt(overview.board.in_flight_count)
      : countedBoard;

  const totalRunning = Math.max(busySessions, runningTurns) + activeBoardCards;
  return {
    active_sessions: activeSessions,
    busy_sessions: busySessions,
    running_turns: runningTurns,
    active_board_cards: activeBoardCards,
    total_running: totalRunning,
  };
}

export type SessionsPillTone = 'green' | 'orange' | 'red' | 'grey';

export interface SessionsPillState {
  total: number;
  running: number;
  waiting: number;
  tone: SessionsPillTone;
  detail: string;
}

/**
 * Derive compact HeaderBar Sessions pill state:
 * - green:  running > 0 && waiting === 0 (some working)
 * - orange: running > 0 && waiting > 0  (some working, some needing info)
 * - red:    running === 0 && waiting > 0 (none working, some needing info)
 * - grey:   running === 0 && waiting === 0 (all idle)
 */
export function deriveSessionsPillState(
  overview: OverviewResponse | null | undefined,
): SessionsPillState {
  const agents = Array.isArray(overview?.agents) ? overview.agents : [];
  const total = agents.length;
  const activeRuns = deriveActiveRunsSummary(overview);
  const runningAgents = agents.filter((ag) => classifySessionStatus(ag) === 'running').length;
  const running = Math.max(activeRuns.total_running, runningAgents);
  const waiting =
    clampNonNegInt(overview?.status_summary?.open_approvals) +
    clampNonNegInt(overview?.status_summary?.open_asks);

  let tone: SessionsPillTone;
  if (running > 0 && waiting > 0) {
    tone = 'orange';
  } else if (running > 0) {
    tone = 'green';
  } else if (waiting > 0) {
    tone = 'red';
  } else {
    tone = 'grey';
  }

  let detail: string;
  if (running > 0 && waiting > 0) {
    detail = `(${running} running, ${waiting} waiting)`;
  } else if (running > 0) {
    detail = `(${running} running)`;
  } else if (waiting > 0) {
    detail = `(${waiting} waiting)`;
  } else {
    detail = 'idle';
  }

  return { total, running, waiting, tone, detail };
}

export const TELEMETRY_SUMMARY_RANGES: readonly TelemetrySummaryRange[] = [
  '24h',
  '7d',
  '30d',
] as const;

export function formatCacheHitRate(inputTokens: number, cachedInputTokens: number): string {
  const inp = Math.max(0, inputTokens);
  const cached = Math.max(0, cachedInputTokens);
  if (cached <= 0) return '0%';
  if (inp <= 0) return '—';
  // Harnesses like Antigravity report uncached input_tokens separately from cached_input_tokens
  // (so cached > inputTokens); inclusive runners (omp-rpc) include cached inside input_tokens.
  const totalInput = cached > inp ? inp + cached : inp;
  const pct = Math.min(99.9, (cached / totalInput) * 100);
  return `${pct.toFixed(1).replace(/\.0$/, '')}%`;
}

export function formatSuccessRatePct(turns: number, successTurns: number): string {
  if (turns <= 0) return '—';
  const pct = Math.min(100, Math.max(0, (successTurns / turns) * 100));
  return `${pct.toFixed(1).replace(/\.0$/, '')}%`;
}

export function formatLocalRatioPct(ratio: number): string {
  const pct = Math.min(100, Math.max(0, Math.round(ratio * 100)));
  return `${pct}%`;
}

export interface FlattenedTelemetryBucketRow {
  rowKey: string;
  bucket: TelemetryUsageBucket;
  depth: 0 | 1 | 2;
  hasChildren: boolean;
  isExpanded: boolean;
  isLastChild: boolean;
}

/**
 * Flatten hierarchical `Harness -> Model -> Agent` telemetry buckets into renderable rows,
 * honoring per-node expansion state. Roots default to expanded unless explicitly collapsed.
 */
export function flattenTelemetryBuckets(
  buckets: readonly TelemetryUsageBucket[],
  collapsedKeys: ReadonlySet<string> | Record<string, boolean>,
): FlattenedTelemetryBucketRow[] {
  const isCollapsed = (key: string): boolean => {
    if ('has' in collapsedKeys && typeof collapsedKeys.has === 'function') {
      return collapsedKeys.has(key);
    }
    return Boolean((collapsedKeys as Record<string, boolean>)[key]);
  };

  const out: FlattenedTelemetryBucketRow[] = [];

  function walk(
    nodes: readonly TelemetryUsageBucket[],
    depth: 0 | 1 | 2,
    parentKey: string,
  ): void {
    nodes.forEach((bucket, idx) => {
      const rowKey = parentKey ? `${parentKey}::${bucket.key}` : bucket.key;
      const children = Array.isArray(bucket.children) ? bucket.children : [];
      const hasChildren = children.length > 0;
      const isExpanded = hasChildren && !isCollapsed(rowKey);
      out.push({
        rowKey,
        bucket,
        depth,
        hasChildren,
        isExpanded,
        isLastChild: idx === nodes.length - 1,
      });
      if (isExpanded && depth < 2) {
        walk(children, (depth + 1) as 1 | 2, rowKey);
      }
    });
  }

  walk(buckets, 0, '');
  return out;
}

export type FormalLifecycleState =
  | 'running'
  | 'idle'
  | 'waiting'
  | 'standby'
  | 'stalled'
  | 'aborted'
  | 'finished';

const FORMAL_LIFECYCLE_SET = new Set<string>([
  'running',
  'idle',
  'waiting',
  'standby',
  'stalled',
  'aborted',
  'finished',
]);

export function resolveFormalLifecycleState(
  ag: Partial<AgentSession> & Record<string, unknown>,
): FormalLifecycleState {
  const rawLc = String(ag.lifecycle_state ?? '').trim().toLowerCase();
  if (FORMAL_LIFECYCLE_SET.has(rawLc)) {
    return rawLc as FormalLifecycleState;
  }
  if (typeof ag.stall_reason === 'string' && ag.stall_reason.trim().length > 0) {
    return 'stalled';
  }
  const st = String(ag.status ?? '').trim().toLowerCase();
  if (st === 'stalled') return 'stalled';
  if (st === 'aborted' || st === 'cancelled') return 'aborted';
  if (st === 'finished' || st === 'done' || st === 'completed' || st === 'succeeded') {
    return 'finished';
  }
  if (st === 'waiting' || st === 'blocked') return 'waiting';
  if (st === 'standby' || st === 'asleep' || st === 'stopped' || st === 'offline') {
    return 'standby';
  }
  if (Boolean(ag.busy) || st === 'running' || st === 'busy' || st === 'working') {
    return 'running';
  }
  return 'idle';
}

export interface SessionSteerability {
  steerable: boolean;
  steerTarget: string | null;
}

/**
 * Strictly honor server-computed `steerable` & `steer_target` when provided by Wave 1 Gateway;
 * fall back conservatively only for legacy test fixtures that omit those fields.
 */
export function resolveSessionSteerability(
  ag: Partial<AgentSession> & Record<string, unknown>,
): SessionSteerability {
  if (typeof ag.steerable === 'boolean') {
    const rawTarget = typeof ag.steer_target === 'string' ? ag.steer_target.trim() : '';
    if (ag.steerable && rawTarget) {
      return { steerable: true, steerTarget: rawTarget };
    }
    return { steerable: false, steerTarget: null };
  }

  const lc = resolveFormalLifecycleState(ag);
  if (lc === 'standby' || lc === 'finished' || lc === 'aborted') {
    return { steerable: false, steerTarget: null };
  }
  const status = String(ag.status ?? '').toLowerCase();
  if (['stopped', 'offline', 'dead', 'disabled'].includes(status)) {
    return { steerable: false, steerTarget: null };
  }

  const id = String(ag.id ?? '').trim();
  const source = String(ag.source ?? '').trim();
  const type = String(ag.type ?? '').trim().toLowerCase();
  const title = String(ag.title ?? '').trim().toLowerCase();
  const combined = `${id} ${source} ${type} ${title}`.toLowerCase();

  if (
    id.startsWith('agy:') ||
    id.startsWith('dagu:') ||
    type === 'workflow' ||
    source.startsWith('dagu:') ||
    source.toLowerCase() === 'pulse' ||
    id.toLowerCase() === 'pulse' ||
    type === 'cloud' ||
    combined.includes('non-steerable')
  ) {
    return { steerable: false, steerTarget: null };
  }

  if (id.startsWith('session:')) {
    return { steerable: true, steerTarget: id };
  }
  if (type === 'rpc') {
    const name = source.startsWith('session:')
      ? source.slice('session:'.length).trim()
      : id.replace(/^session:/, '').trim();
    return name ? { steerable: true, steerTarget: `session:${name}` } : { steerable: false, steerTarget: null };
  }
  if (id.startsWith('pid:') && !combined.includes('agy')) {
    return { steerable: true, steerTarget: id };
  }
  if (
    typeof ag.pid === 'number' &&
    ag.pid > 0 &&
    (type === 'interactive-terminal' || source.toLowerCase().includes('omp') || title.includes('omp'))
  ) {
    return { steerable: true, steerTarget: `pid:${ag.pid}` };
  }
  return { steerable: false, steerTarget: null };
}

/**
 * Strictly enforce server-computed steerability on Live View payloads (`/ui/sessions/live/*`).
 * Dagu workflow runs are ALWAYS non-steerable; RPC payloads must explicitly set
 * `steerable === true` and a non-empty `steer_target` to enable the inline Steer Bar.
 */
export function resolveLivePayloadSteerability(
  kind: 'dagu' | 'rpc' | 'gateway',
  payload: Record<string, unknown> | null | undefined,
): SessionSteerability {
  if (kind === 'dagu' || kind === 'gateway' || !payload) {
    return { steerable: false, steerTarget: null };
  }
  const steerable = payload.steerable === true;
  const target = typeof payload.steer_target === 'string' ? payload.steer_target.trim() : '';
  if (steerable && target) {
    return { steerable: true, steerTarget: target };
  }
  return { steerable: false, steerTarget: null };
}

/**
 * Resolve managed `session:<name>` abort target for `POST /ui/sessions/abort`.
 */
export function resolveSessionAbortTarget(
  ag: Partial<AgentSession> & Record<string, unknown>,
): string | null {
  const lc = resolveFormalLifecycleState(ag);
  if (lc !== 'running' && lc !== 'stalled' && lc !== 'waiting') {
    return null;
  }
  const id = String(ag.id ?? '').trim();
  const source = String(ag.source ?? '').trim();
  const type = String(ag.type ?? '').trim().toLowerCase();
  if (
    id.startsWith('agy:') ||
    id.startsWith('dagu:') ||
    type === 'workflow' ||
    id.toLowerCase() === 'pulse'
  ) {
    return null;
  }
  if (id.startsWith('session:')) return id;
  if (type === 'rpc') {
    const name = source.startsWith('session:')
      ? source.slice('session:'.length).trim()
      : id.replace(/^session:/, '').trim();
    return name ? `session:${name}` : null;
  }
  return null;
}

export function extractSessionContextMeta(
  ag: Partial<AgentSession> & Record<string, unknown>,
): { contextTokens: number | null; maxContextTokens: number | null } {
  const ctx = typeof ag.context_tokens === 'number' && Number.isFinite(ag.context_tokens)
    ? ag.context_tokens
    : null;
  const maxCtx =
    typeof ag.max_context_tokens === 'number' && Number.isFinite(ag.max_context_tokens)
      ? ag.max_context_tokens
      : null;
  return { contextTokens: ctx, maxContextTokens: maxCtx };
}

export type RootSessionClassFilter = 'all' | RootSessionClass;

export const ROOT_SESSION_CLASS_FILTERS: ReadonlyArray<{
  key: RootSessionClassFilter;
  label: string;
}> = [
  { key: 'all', label: 'All' },
  { key: 'interactive-terminal', label: 'Terminal' },
  { key: 'workflow', label: 'Workflow' },
  { key: 'chat', label: 'Chat' },
  { key: 'gateway', label: 'Gateway' },
  { key: 'realtime-audio', label: 'Audio' },
] as const;

export function inferTurnRootClass(turn: NormalizedTurn): RootSessionClass {
  const explicit = String(turn.root_session_class ?? '').trim().toLowerCase();
  if (
    explicit === 'interactive-terminal' ||
    explicit === 'workflow' ||
    explicit === 'chat' ||
    explicit === 'gateway' ||
    explicit === 'realtime-audio'
  ) {
    return explicit;
  }
  const src = `${turn.source} ${turn.harness_call ?? ''} ${turn.runner}`.toLowerCase();
  if (src.includes('gateway') || src.includes('review-judge') || src.includes('policy-judge')) {
    return 'gateway';
  }
  if (src.includes('dagu') || src.includes('workflow') || src.includes('board-')) return 'workflow';
  if (src.includes('voice') || src.includes('audio') || src.includes('stt') || src.includes('tts')) {
    return 'realtime-audio';
  }
  if (src.includes('principal-chat') || src.includes('chat')) return 'chat';
  return 'interactive-terminal';
}

export function matchesRootSessionClass(
  turn: NormalizedTurn,
  filter: RootSessionClassFilter,
): boolean {
  if (filter === 'all') return true;
  return inferTurnRootClass(turn) === filter;
}

export interface NormalizedApiCallTree {
  root: CallTreeNode;
  requestsByCallId: Record<string, RouterSubRequest[]>;
  nodeCount: number;
  maxDepth: number;
  routerAvailable: boolean;
  routerRequestsTotal: number;
  routerError: string | null;
}

export function normalizeApiCallTree(payload: CallTreeApiResponse): NormalizedApiCallTree {
  const requestsByCallId: Record<string, RouterSubRequest[]> = {};

  function convert(apiNode: CallTreeApiNode, depth: number): CallTreeNode {
    const turn = normalizeUnifiedTurn(apiNode);
    if (Array.isArray(apiNode.router_requests) && turn.call_id) {
      requestsByCallId[turn.call_id] = apiNode.router_requests;
    }
    const kids = Array.isArray(apiNode.children)
      ? apiNode.children.map((c) => convert(c, depth + 1))
      : [];
    return {
      turn: {
        ...turn,
        api_equiv_usd:
          typeof apiNode.api_equiv_usd === 'number' ? apiNode.api_equiv_usd : turn.api_equiv_usd,
      },
      children: kids,
      depth: typeof apiNode.depth === 'number' ? apiNode.depth : depth,
    };
  }

  return {
    root: convert(payload.root, 0),
    requestsByCallId,
    nodeCount: payload.node_count,
    maxDepth: payload.max_depth,
    routerAvailable: Boolean(payload.router?.available ?? true),
    routerRequestsTotal: payload.router?.requests_total ?? 0,
    routerError: payload.router?.error ?? null,
  };
}

export function roiGradeMeta(grade: HookGuardRoiEntry['roi_grade']): {
  label: string;
  badgeClass: string;
} {
  switch (grade) {
    case 'high':
      return {
        label: 'High ROI',
        badgeClass:
          'border-emerald-500/45 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200',
      };
    case 'medium':
      return {
        label: 'Med ROI',
        badgeClass: 'border-sky-500/45 bg-sky-500/15 text-sky-700 dark:text-sky-200',
      };
    case 'zero_catch_costly':
      return {
        label: '0-Catch Cost',
        badgeClass: 'border-rose-500/45 bg-rose-500/15 text-rose-700 dark:text-rose-200',
      };
    case 'idle':
    default:
      return {
        label: 'Idle',
        badgeClass:
          'border-slate-300 bg-slate-100 text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-400',
      };
  }
}
