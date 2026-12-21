import { shortHandle } from './format';
import type { ActiveRunsSummary, NormalizedTurn, OverviewResponse } from './types';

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
    runner: String(raw.runner ?? 'omp-rpc'),
    lane: raw.lane ? String(raw.lane) : null,
    source: String(raw.source ?? sessionName),
    caller_type: raw.caller_type ? String(raw.caller_type) : null,
    client_id: raw.client_id ? String(raw.client_id) : null,
    model: String(raw.model ?? '—'),
    session_id: raw.session_id ? String(raw.session_id) : null,
    session_name: sessionName,
    status,
    input_tokens: inTok,
    cached_input_tokens: cachedTok,
    output_tokens: typeof raw.output_tokens === 'number' ? raw.output_tokens : null,
    tool_calls: typeof raw.tool_calls === 'number' ? raw.tool_calls : null,
    duration_ms: typeof raw.duration_ms === 'number' ? raw.duration_ms : null,
    error_summary: raw.error_summary ? String(raw.error_summary) : null,
    started_at: raw.started_at ? String(raw.started_at) : null,
  };
}

export function normalizeOneOffTurn(raw: Record<string, unknown>): NormalizedTurn {
  const callId = String(raw.call_id ?? '');
  return {
    kind: 'oneoff',
    call_id: callId,
    short_id: raw.short_id ? String(raw.short_id) : shortHandle(callId) || 'CL-?',
    parent_call_id: raw.parent_call_id ? String(raw.parent_call_id) : null,
    runner: String(raw.runner ?? 'oneoff'),
    lane: raw.lane ? String(raw.lane) : null,
    source: String(raw.source ?? '—'),
    caller_type: raw.caller_type ? String(raw.caller_type) : null,
    client_id: raw.client_id ? String(raw.client_id) : null,
    model: String(raw.model ?? '—'),
    session_id: raw.session_id ? String(raw.session_id) : null,
    session_name: null,
    status: String(raw.status ?? 'running').toLowerCase(),
    input_tokens: typeof raw.input_tokens === 'number' ? raw.input_tokens : null,
    cached_input_tokens:
      typeof raw.cached_input_tokens === 'number' ? raw.cached_input_tokens : null,
    output_tokens: typeof raw.output_tokens === 'number' ? raw.output_tokens : null,
    tool_calls: null,
    duration_ms: typeof raw.duration_ms === 'number' ? raw.duration_ms : null,
    error_summary: raw.error_summary ? String(raw.error_summary) : null,
    started_at: raw.started_at ? String(raw.started_at) : null,
  };
}

export function matchesSessionFilter(row: NormalizedTurn, filter: string | null): boolean {
  if (!filter) return true;
  return (
    row.session_id === filter ||
    row.session_name === filter ||
    row.source === filter ||
    (row.session_name !== null && `session:${row.session_name}` === filter) ||
    `session:${row.source}` === filter
  );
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

  const rpcRows = Array.isArray(overview.rpc_turns)
    ? overview.rpc_turns
    : Array.isArray(overview.telemetry)
      ? overview.telemetry
      : [];
  const oneOffRows = Array.isArray(overview.oneoffs) ? overview.oneoffs : [];
  let runningTurns = 0;
  for (const row of [...rpcRows, ...oneOffRows]) {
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
