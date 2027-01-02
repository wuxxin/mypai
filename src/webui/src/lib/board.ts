import { fmtRelativeTime, truncateAtWordBoundary } from './format';
import type { StorageLike } from './theme';
import type {
  BoardCard,
  BoardErrorClass,
  BoardEvent,
  BoardMergeLane,
  BoardParkReason,
  BoardPrivacyScope,
  BoardRevisionKind,
  BoardStage,
  BoardStageRoutes,
} from './types';

export type BoardColumnKey =
  | 'ideas'
  | 'backlog'
  | 'planning'
  | 'needs_plan_approval'
  | 'planned'
  | 'building'
  | 'verifying'
  | 'review'
  | 'approved_to_ship'
  | 'shipped'
  | 'parked';

export interface BoardColumnDef {
  key: BoardColumnKey;
  label: string;
  accent: string;
  hideWhenEmpty?: boolean;
}

export const BOARD_COLUMNS: readonly BoardColumnDef[] = [
  { key: 'ideas', label: 'Ideas', accent: 'slate', hideWhenEmpty: true },
  { key: 'backlog', label: 'Backlog', accent: 'slate' },
  { key: 'planning', label: 'Planning', accent: 'sky' },
  { key: 'needs_plan_approval', label: 'Needs Plan OK', accent: 'amber' },
  { key: 'planned', label: 'Planned', accent: 'indigo' },
  { key: 'building', label: 'Building', accent: 'cyan' },
  { key: 'verifying', label: 'Verifying', accent: 'violet' },
  { key: 'review', label: 'Review', accent: 'amber' },
  { key: 'approved_to_ship', label: 'Approved to Ship', accent: 'emerald' },
  { key: 'shipped', label: 'Shipped', accent: 'emerald' },
  { key: 'parked', label: 'Parked', accent: 'zinc' },
] as const;

export function resolveCardColumn(card: Pick<BoardCard, 'status' | 'plan_approved' | 'needs_plan_approval'>): BoardColumnKey {
  const st = String(card.status ?? '').toLowerCase();
  if (st === 'ideas') return 'ideas';
  if (st === 'backlog') return 'backlog';
  if (st === 'planning') return 'planning';
  if (st === 'needs_plan_approval') return 'needs_plan_approval';
  if (st === 'planned') {
    return card.needs_plan_approval || !card.plan_approved ? 'needs_plan_approval' : 'planned';
  }
  if (st === 'building') return 'building';
  if (st === 'verifying') return 'verifying';
  if (st === 'review') return 'review';
  if (st === 'approved_to_ship' || st === 'shipping') return 'approved_to_ship';
  if (st === 'done' || st === 'shipped') return 'shipped';
  if (st === 'parked') return 'parked';
  return 'backlog';
}

export function groupCardsByColumn(
  cards: BoardCard[],
  scopeFilter: 'all' | BoardPrivacyScope = 'all',
): Record<BoardColumnKey, BoardCard[]> {
  const grouped: Record<BoardColumnKey, BoardCard[]> = {
    ideas: [],
    backlog: [],
    planning: [],
    needs_plan_approval: [],
    planned: [],
    building: [],
    verifying: [],
    review: [],
    approved_to_ship: [],
    shipped: [],
    parked: [],
  };

  for (const card of cards) {
    if (scopeFilter !== 'all' && card.privacy_scope !== scopeFilter) continue;
    const col = resolveCardColumn(card);
    grouped[col].push(card);
  }

  for (const list of Object.values(grouped)) {
    list.sort((a, b) => {
      if (a.priority !== b.priority) return a.priority - b.priority;
      return String(b.updated_at ?? '').localeCompare(String(a.updated_at ?? ''));
    });
  }
  return grouped;
}

export function defaultStageRoutesForScope(
  scope: BoardPrivacyScope,
  cloudRunner: 'agy' | 'omp-cloud' = 'agy',
): BoardStageRoutes {
  const localSpec = { lane: 'LOCAL' as const, runner: 'lifeos-local' as const };
  if (scope === 'private_required') {
    return {
      intake: { ...localSpec },
      plan: { ...localSpec },
      build: { ...localSpec },
      verify: { ...localSpec },
      ship: { ...localSpec },
    };
  }
  const cloudSpec = { lane: 'CLOUD' as const, runner: cloudRunner };
  return {
    intake: { ...localSpec },
    plan: { ...cloudSpec },
    build: { ...cloudSpec },
    verify: { ...cloudSpec },
    ship: { ...localSpec },
  };
}

export const BOARD_STAGES: readonly BoardStage[] = ['intake', 'plan', 'build', 'verify', 'ship'];

export function formatStageRouteSummary(card: Pick<BoardCard, 'stage_routes' | 'privacy_scope'>): string {
  const routes = card.stage_routes ?? defaultStageRoutesForScope(card.privacy_scope);
  const stages: Array<keyof Pick<BoardStageRoutes, 'plan' | 'build' | 'verify'>> = [
    'plan',
    'build',
    'verify',
  ];
  const unique = new Set(stages.map((s) => `${routes[s].lane}/${routes[s].runner}`));
  if (unique.size === 1) {
    return [...unique][0];
  }
  return stages.map((s) => `${s[0].toUpperCase()}:${routes[s].lane}`).join(' · ');
}

export type BoardDecisionActionId =
  | 'promote'
  | 'approve_plan'
  | 'replan'
  | 'ship'
  | 'request_adjust'
  | 'request_extend'
  | 'request_replan'
  | 'resume'
  | 'park_paused_in_review'
  | 'park_blocked'
  | 'park_someday';

export type BoardDecisionTone = 'emerald' | 'amber' | 'sky' | 'slate';

export interface BoardDecisionOption {
  id: BoardDecisionActionId;
  label: string;
  submitLabel: string;
  tone: BoardDecisionTone;
  noteRequired: boolean;
  notePlaceholder: string;
  showSkipReplan: boolean;
  parkReason?: BoardParkReason;
  revisionKind?: BoardRevisionKind;
}

const DECISION_CATALOG: Record<BoardDecisionActionId, BoardDecisionOption> = {
  promote: {
    id: 'promote',
    label: 'Promote to Backlog',
    submitLabel: 'Promote to Backlog',
    tone: 'sky',
    noteRequired: false,
    notePlaceholder: 'Optional note…',
    showSkipReplan: false,
  },
  approve_plan: {
    id: 'approve_plan',
    label: 'Approve Plan',
    submitLabel: 'Approve Plan',
    tone: 'emerald',
    noteRequired: false,
    notePlaceholder: 'Optional note for plan approval…',
    showSkipReplan: false,
  },
  replan: {
    id: 'replan',
    label: 'Replan',
    submitLabel: 'Send Back for Replan',
    tone: 'amber',
    noteRequired: false,
    notePlaceholder: 'Optional note…',
    showSkipReplan: false,
  },
  ship: {
    id: 'ship',
    label: 'Approve & Ship',
    submitLabel: 'Approve & Ship',
    tone: 'emerald',
    noteRequired: false,
    notePlaceholder: 'Optional shipping note…',
    showSkipReplan: false,
  },
  request_adjust: {
    id: 'request_adjust',
    label: 'Request Changes — Adjust',
    submitLabel: 'Request Adjust',
    tone: 'amber',
    noteRequired: true,
    notePlaceholder: 'Required: describe exact adjustments needed…',
    showSkipReplan: true,
    revisionKind: 'adjust',
  },
  request_extend: {
    id: 'request_extend',
    label: 'Request Changes — Extend',
    submitLabel: 'Request Extend',
    tone: 'amber',
    noteRequired: true,
    notePlaceholder: 'Required: describe extensions to add…',
    showSkipReplan: false,
    revisionKind: 'extend',
  },
  request_replan: {
    id: 'request_replan',
    label: 'Request Changes — Replan',
    submitLabel: 'Request Replan',
    tone: 'amber',
    noteRequired: true,
    notePlaceholder: 'Required: describe replan guidance…',
    showSkipReplan: false,
    revisionKind: 'replan',
  },
  resume: {
    id: 'resume',
    label: 'Resume Card',
    submitLabel: 'Resume Card',
    tone: 'sky',
    noteRequired: false,
    notePlaceholder: 'Optional note…',
    showSkipReplan: false,
  },
  park_paused_in_review: {
    id: 'park_paused_in_review',
    label: 'Park — Paused in Review',
    submitLabel: 'Park (Paused in Review)',
    tone: 'slate',
    noteRequired: false,
    notePlaceholder: 'Optional park note…',
    showSkipReplan: false,
    parkReason: 'paused-in-review',
  },
  park_blocked: {
    id: 'park_blocked',
    label: 'Park — Blocked',
    submitLabel: 'Park (Blocked)',
    tone: 'slate',
    noteRequired: false,
    notePlaceholder: 'Optional blocker note…',
    showSkipReplan: false,
    parkReason: 'blocked',
  },
  park_someday: {
    id: 'park_someday',
    label: 'Park — Someday',
    submitLabel: 'Park (Someday)',
    tone: 'slate',
    noteRequired: false,
    notePlaceholder: 'Optional park note…',
    showSkipReplan: false,
    parkReason: 'someday',
  },
};

export function getBoardDecisionOptions(
  card: Pick<BoardCard, 'status' | 'needs_plan_approval' | 'plan_approved'>,
): BoardDecisionOption[] {
  const st = String(card.status ?? '').toLowerCase();
  if (st === 'done' || st === 'shipped') {
    return [];
  }
  if (st === 'parked') {
    return [DECISION_CATALOG.resume];
  }
  if (st === 'ideas') {
    return [
      DECISION_CATALOG.promote,
      DECISION_CATALOG.park_someday,
      DECISION_CATALOG.park_blocked,
    ];
  }
  if (st === 'needs_plan_approval' || (st === 'planned' && (card.needs_plan_approval || !card.plan_approved))) {
    return [
      DECISION_CATALOG.approve_plan,
      DECISION_CATALOG.request_adjust,
      DECISION_CATALOG.request_extend,
      DECISION_CATALOG.request_replan,
      DECISION_CATALOG.replan,
      DECISION_CATALOG.park_blocked,
      DECISION_CATALOG.park_someday,
    ];
  }
  if (st === 'planned') {
    return [
      DECISION_CATALOG.request_adjust,
      DECISION_CATALOG.request_extend,
      DECISION_CATALOG.request_replan,
      DECISION_CATALOG.replan,
      DECISION_CATALOG.park_someday,
      DECISION_CATALOG.park_blocked,
    ];
  }
  if (st === 'review') {
    return [
      DECISION_CATALOG.ship,
      DECISION_CATALOG.request_adjust,
      DECISION_CATALOG.request_extend,
      DECISION_CATALOG.request_replan,
      DECISION_CATALOG.park_paused_in_review,
      DECISION_CATALOG.park_blocked,
      DECISION_CATALOG.park_someday,
    ];
  }
  return [
    DECISION_CATALOG.park_someday,
    DECISION_CATALOG.park_blocked,
    DECISION_CATALOG.park_paused_in_review,
  ];
}

export function resolveBoardDecisionOption(
  options: readonly BoardDecisionOption[],
  selectedId: BoardDecisionActionId | null | undefined,
): BoardDecisionOption | null {
  if (options.length === 0) return null;
  if (selectedId) {
    const match = options.find((opt) => opt.id === selectedId);
    if (match) return match;
  }
  return options[0];
}

export function canSubmitBoardDecision(
  option: BoardDecisionOption | null | undefined,
  note: string,
): boolean {
  if (!option) return false;
  if (option.noteRequired) {
    return note.trim().length > 0;
  }
  return true;
}

export type BoardWaitSeverity = 'amber' | 'rose';

export interface BoardCardWaitBadge {
  severity: BoardWaitSeverity;
  label: string;
  waitMs: number;
  hasError: boolean;
}

export interface BoardColumnWaitSummary {
  count: number;
  severity: BoardWaitSeverity;
  label: string;
}

export function formatWaitAge(elapsedMs: number): string {
  const mins = Math.floor(Math.max(0, elapsedMs) / 60_000);
  if (mins < 1) return '<1m';
  if (mins < 60) return `${mins}m`;
  const hours = Math.floor(mins / 60);
  if (hours < 24) return `${hours}h`;
  return `${Math.floor(hours / 24)}d`;
}

function cardWaitMetrics(
  card: Pick<BoardCard, 'updated_at' | 'last_error'>,
  nowMs: number,
): { waitMs: number; waitMins: number; hasError: boolean } {
  const hasError = Boolean(card.last_error && String(card.last_error).trim().length > 0);
  const ts = card.updated_at ? Date.parse(card.updated_at) : NaN;
  const waitMs = Number.isNaN(ts) ? 0 : Math.max(0, nowMs - ts);
  return { waitMs, waitMins: waitMs / 60_000, hasError };
}

export function getCardWaitBadge(
  card: Pick<BoardCard, 'status' | 'plan_approved' | 'needs_plan_approval' | 'updated_at' | 'last_error'>,
  nowMs: number = Date.now(),
): BoardCardWaitBadge | null {
  const col = resolveCardColumn(card);
  if (col !== 'review' && col !== 'needs_plan_approval') {
    return null;
  }
  const { waitMs, waitMins, hasError } = cardWaitMetrics(card, nowMs);
  const escalated = hasError || waitMins >= 30;
  const severity: BoardWaitSeverity = escalated ? 'rose' : 'amber';
  const age = formatWaitAge(waitMs);

  let label: string;
  if (col === 'review') {
    if (hasError) {
      label = 'Ship failed — needs attention';
    } else if (waitMins >= 30) {
      label = `Hanging in Review · ${age}`;
    } else {
      label = `In Review · ${age}`;
    }
  } else {
    if (hasError) {
      label = 'Plan error — needs attention';
    } else if (waitMins >= 30) {
      label = `Plan Waiting · ${age}`;
    } else {
      label = `Plan OK Needed · ${age}`;
    }
  }

  return { severity, label, waitMs, hasError };
}

export function getColumnWaitSummary(
  colKey: BoardColumnKey,
  cards: readonly Pick<BoardCard, 'updated_at' | 'last_error'>[],
  nowMs: number = Date.now(),
): BoardColumnWaitSummary | null {
  if ((colKey !== 'review' && colKey !== 'needs_plan_approval') || cards.length === 0) {
    return null;
  }
  let anyError = false;
  let anyEscalated = false;
  for (const card of cards) {
    const { waitMins, hasError } = cardWaitMetrics(card, nowMs);
    if (hasError) anyError = true;
    if (hasError || waitMins > 15) anyEscalated = true;
  }
  const severity: BoardWaitSeverity = anyEscalated ? 'rose' : 'amber';
  const label = anyError ? 'Needs Attention' : anyEscalated ? 'Hanging' : 'Waiting';
  return { count: cards.length, severity, label };
}

export const BOARD_COLLAPSED_COLS_STORAGE_KEY = 'mypai-board-collapsed-cols';

export function readCollapsedBoardColumns(storage?: StorageLike | null): Set<string> {
  const target =
    storage !== undefined
      ? storage
      : typeof window !== 'undefined'
        ? window.localStorage
        : null;
  if (!target) return new Set();
  try {
    const raw = target.getItem(BOARD_COLLAPSED_COLS_STORAGE_KEY);
    if (!raw) return new Set();
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return new Set();
    const validKeys = new Set<string>(BOARD_COLUMNS.map((c) => c.key));
    return new Set(
      parsed.filter((k): k is string => typeof k === 'string' && validKeys.has(k)),
    );
  } catch {
    return new Set();
  }
}

export function writeCollapsedBoardColumns(
  collapsed: ReadonlySet<string> | readonly string[],
  storage?: StorageLike | null,
): void {
  const target =
    storage !== undefined
      ? storage
      : typeof window !== 'undefined'
        ? window.localStorage
        : null;
  if (!target) return;
  try {
    const arr = [...new Set(collapsed)].sort();
    target.setItem(BOARD_COLLAPSED_COLS_STORAGE_KEY, JSON.stringify(arr));
  } catch {
    // Ignore storage quota / privacy mode errors.
  }
}

export function toggleCollapsedBoardColumn(
  collapsed: ReadonlySet<string>,
  colKey: string,
): Set<string> {
  const next = new Set(collapsed);
  if (next.has(colKey)) {
    next.delete(colKey);
  } else {
    next.add(colKey);
  }
  return next;
}

export function shouldCompactBoardColumn(
  colKey: BoardColumnKey,
  cardCount: number,
  opts?: {
    showAllEmpty?: boolean;
    expandedEmptyCols?: ReadonlySet<string> | Record<string, boolean>;
    collapsedCols?: ReadonlySet<string> | Record<string, boolean>;
  },
): boolean {
  const collapsed = opts?.collapsedCols;
  if (collapsed) {
    const isUserCollapsed =
      'has' in collapsed && typeof collapsed.has === 'function'
        ? collapsed.has(colKey)
        : Boolean((collapsed as Record<string, boolean>)[colKey]);
    if (isUserCollapsed) {
      return true;
    }
  }
  if (colKey === 'review' || cardCount > 0 || opts?.showAllEmpty) {
    return false;
  }
  const expanded = opts?.expandedEmptyCols;
  if (expanded && 'has' in expanded && typeof expanded.has === 'function') {
    return !expanded.has(colKey);
  }
  if (expanded && typeof expanded === 'object') {
    return !(expanded as Record<string, boolean>)[colKey];
  }
  return true;
}

export function isPlanStageStatus(status: string | null | undefined): boolean {
  const st = String(status ?? '').toLowerCase();
  return st === 'needs_plan_approval' || st === 'planned';
}

export const BOARD_DEFAULT_MAX_ATTEMPTS = 3;
export const BOARD_DEFAULT_MAX_INFRA_RETRIES = 3;

export const BOARD_ERROR_CLASS_META: Record<
  BoardErrorClass,
  { label: string; tone: 'rose' | 'amber' | 'violet' }
> = {
  infra_unavailable: { label: 'infra_unavailable', tone: 'amber' },
  timeout: { label: 'timeout', tone: 'amber' },
  build_error: { label: 'build_error', tone: 'rose' },
  verify_error: { label: 'verify_error', tone: 'violet' },
  policy_violation: { label: 'policy_violation', tone: 'rose' },
  unknown: { label: 'unknown', tone: 'rose' },
};

export interface BoardFailureBadge {
  errorClass: BoardErrorClass | null;
  label: string;
  tone: 'rose' | 'amber' | 'violet';
  attemptText: string;
  infraRetryCount: number;
  retryText: string | null;
  backoffText: string | null;
  snippet: string | null;
}

export function getCardFailureBadge(
  card: Pick<
    BoardCard,
    | 'error_class'
    | 'error_detail'
    | 'last_error'
    | 'attempt_count'
    | 'infra_retry_count'
    | 'backoff_until'
  >,
  opts?: { maxAttempts?: number; maxInfraRetries?: number; nowMs?: number; snippetChars?: number },
): BoardFailureBadge | null {
  const errorClass = card.error_class ?? null;
  const rawDetail = String(card.error_detail ?? '').trim() || String(card.last_error ?? '').trim();
  const infraRetryCount = Number(card.infra_retry_count ?? 0);
  const backoffUntil = card.backoff_until ?? null;
  const hasFailureSignal = Boolean(errorClass || rawDetail || infraRetryCount > 0 || backoffUntil);
  if (!hasFailureSignal) return null;

  const maxAttempts = opts?.maxAttempts ?? BOARD_DEFAULT_MAX_ATTEMPTS;
  const maxInfraRetries = opts?.maxInfraRetries ?? BOARD_DEFAULT_MAX_INFRA_RETRIES;
  const nowMs = opts?.nowMs ?? Date.now();
  const snippetChars = opts?.snippetChars ?? 96;

  const meta = errorClass ? BOARD_ERROR_CLASS_META[errorClass] : null;
  const label = meta ? meta.label : rawDetail ? 'error' : 'retrying';
  const tone = meta ? meta.tone : infraRetryCount > 0 || backoffUntil ? 'amber' : 'rose';
  const attemptText = `${Number(card.attempt_count ?? 0)}/${maxAttempts}`;
  const retryText = infraRetryCount > 0 ? `infra ${infraRetryCount}/${maxInfraRetries}` : null;

  let backoffText: string | null = null;
  if (backoffUntil) {
    const ts = Date.parse(backoffUntil);
    backoffText = Number.isNaN(ts)
      ? `backoff ${backoffUntil}`
      : `backoff ${fmtRelativeTime(backoffUntil, nowMs)}`;
  }

  const singleLine = rawDetail.replace(/\s+/g, ' ').trim();
  const snippet = singleLine ? truncateAtWordBoundary(singleLine, snippetChars).text : null;

  return {
    errorClass,
    label,
    tone,
    attemptText,
    infraRetryCount,
    retryText,
    backoffText,
    snippet,
  };
}

export interface BoardMergeCandidate {
  card: BoardCard;
  lane: BoardMergeLane;
  privacyConflict: boolean;
  conflictReason: string | null;
}

export function resolveMergeLane(
  card: Pick<BoardCard, 'status' | 'park_reason'>,
): BoardMergeLane | null {
  const st = String(card.status ?? '').toLowerCase();
  if (st === 'ideas') return 'ideas';
  if (st === 'blocked') return 'blocked';
  if (st === 'someday') return 'someday';
  if (st === 'parked') {
    const reason = String(card.park_reason ?? '').toLowerCase();
    if (reason === 'blocked') return 'blocked';
    if (reason === 'someday') return 'someday';
  }
  return null;
}

export function getEligibleMergeTargets(
  source: Pick<BoardCard, 'id' | 'status' | 'park_reason' | 'active_dagu_run_id' | 'privacy_scope'>,
  allCards: readonly BoardCard[],
): BoardMergeCandidate[] {
  const sourceLane = resolveMergeLane(source);
  if (!sourceLane || source.active_dagu_run_id) {
    return [];
  }

  const candidates: BoardMergeCandidate[] = [];
  for (const target of allCards) {
    if (target.id === source.id) continue;
    if (target.active_dagu_run_id) continue;
    const targetLane = resolveMergeLane(target);
    if (targetLane !== sourceLane) continue;

    const privacyConflict =
      source.privacy_scope === 'private_required' && target.privacy_scope === 'non_private';
    candidates.push({
      card: target,
      lane: targetLane,
      privacyConflict,
      conflictReason: privacyConflict
        ? 'Cannot merge private_required card into non_private target (HTTP 409)'
        : null,
    });
  }

  candidates.sort((a, b) => {
    if (a.privacyConflict !== b.privacyConflict) {
      return a.privacyConflict ? 1 : -1;
    }
    if (a.card.priority !== b.card.priority) {
      return a.card.priority - b.card.priority;
    }
    return a.card.short_id.localeCompare(b.card.short_id);
  });

  return candidates;
}

export interface CompactTimelineRow {
  id: number;
  actor: string;
  stage: string | null;
  eventType: string;
  errorClass: BoardErrorClass | null;
  relativeTime: string;
}

export function formatTimelineRow(
  ev: Pick<BoardEvent, 'id' | 'actor' | 'stage' | 'event_type' | 'error_class' | 'created_at'>,
  nowMs: number = Date.now(),
): CompactTimelineRow {
  return {
    id: ev.id,
    actor: String(ev.actor ?? '').trim() || 'system',
    stage: ev.stage ? String(ev.stage).trim() : null,
    eventType: String(ev.event_type ?? '').trim() || 'event',
    errorClass: ev.error_class ?? null,
    relativeTime: fmtRelativeTime(ev.created_at, nowMs),
  };
}

export function formatArtifactSize(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || Number.isNaN(Number(bytes))) return '—';
  const n = Math.max(0, Number(bytes));
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1).replace(/\.0$/, '')} KiB`;
  return `${(n / (1024 * 1024)).toFixed(1).replace(/\.0$/, '')} MiB`;
}

export function isDiffHtmlArtifact(name: string | null | undefined): boolean {
  const clean = String(name ?? '').trim().toLowerCase();
  return clean === 'diff.html' || clean.endsWith('/diff.html');
}

export function formatPlanJson(plan: Record<string, unknown> | null | undefined): string {
  if (!plan || typeof plan !== 'object') return '';
  try {
    return JSON.stringify(plan, null, 2);
  } catch {
    return String(plan);
  }
}

export function isSafeExternalUrl(url: string | null | undefined): boolean {
  const raw = String(url ?? '').trim();
  if (!raw) return false;
  if (raw.startsWith('/') && !raw.startsWith('//')) return true;
  try {
    const parsed = new URL(raw);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:';
  } catch {
    return false;
  }
}

export type BoardPipelineGroupKey =
  | 'needs_you'
  | 'in_flight'
  | 'backlog'
  | 'ideas'
  | 'shipped'
  | 'parked';

export type BoardInspectorTab = 'overview' | 'plan' | 'diff' | 'activity';

export interface BoardInspectorTabDef {
  key: BoardInspectorTab;
  hotkey: string;
  label: string;
}

export const BOARD_INSPECTOR_TABS: readonly BoardInspectorTabDef[] = [
  { key: 'overview', hotkey: '1', label: 'Overview' },
  { key: 'plan', hotkey: '2', label: 'Plan' },
  { key: 'diff', hotkey: '3', label: 'Evidence & Diff' },
  { key: 'activity', hotkey: '4', label: 'Activity' },
] as const;

export interface CardLifecycleSummary {
  currentLabel: string;
  nextLabel: string;
  inStatusText: string;
  privacyLabel: 'PRIVATE' | 'HYBRID';
  laneLabel: string;
}

function formatCompactElapsed(ms: number): string {
  const totalSec = Math.max(0, Math.floor(ms / 1000));
  if (totalSec < 60) return `${totalSec}s`;
  const mins = Math.floor(totalSec / 60);
  if (mins < 60) return `${mins}m`;
  const hours = Math.floor(mins / 60);
  const remMins = mins % 60;
  if (hours < 24) return remMins > 0 ? `${hours}h ${remMins}m` : `${hours}h`;
  const days = Math.floor(hours / 24);
  const remHours = hours % 24;
  return remHours > 0 ? `${days}d ${remHours}h` : `${days}d`;
}

/**
 * Derive the pinned Lifecycle Header metadata (`[Current Step] -> Next: [Expected Next Step]`)
 * and duration in status for the Work Board Card Detail view.
 */
export function getCardLifecycleSummary(
  card: Pick<
    BoardCard,
    | 'status'
    | 'park_reason'
    | 'plan_approved'
    | 'needs_plan_approval'
    | 'privacy_scope'
    | 'stage_routes'
    | 'stage_started_at'
    | 'updated_at'
    | 'created_at'
  >,
  nowMs: number = Date.now(),
): CardLifecycleSummary {
  const col = resolveCardColumn(card);
  const statusMap: Record<BoardColumnKey, { current: string; next: string }> = {
    ideas: { current: 'Idea', next: 'Promote to Backlog' },
    backlog: { current: 'Backlog', next: 'Plan' },
    planning: { current: 'Planning', next: 'Plan Review' },
    needs_plan_approval: { current: 'Plan Review', next: 'Approve Plan → Build' },
    planned: { current: 'Planned', next: 'Build' },
    building: { current: 'Building', next: 'Verify' },
    verifying: { current: 'Verifying', next: 'Verify Review' },
    review: { current: 'Verify Review', next: 'Approve & Ship' },
    approved_to_ship: { current: 'Approved to Ship', next: 'Merge & Close' },
    shipped: { current: 'Shipped', next: 'Done' },
    parked: {
      current: card.park_reason ? `Parked (${card.park_reason})` : 'Parked',
      next: 'Resume',
    },
  };
  const pair = statusMap[col] ?? { current: String(card.status || 'Backlog'), next: 'Plan' };
  const refIso = card.stage_started_at ?? card.updated_at ?? card.created_at;
  const refMs = refIso ? Date.parse(refIso) : NaN;
  const inStatusText = Number.isNaN(refMs) ? '—' : formatCompactElapsed(nowMs - refMs);
  const privacyLabel = card.privacy_scope === 'private_required' ? 'PRIVATE' : 'HYBRID';
  return {
    currentLabel: pair.current,
    nextLabel: pair.next,
    inStatusText,
    privacyLabel,
    laneLabel: formatStageRouteSummary(card),
  };
}

export function resolvePipelineGroup(
  card: Pick<BoardCard, 'status' | 'plan_approved' | 'needs_plan_approval'>,
): BoardPipelineGroupKey {
  const col = resolveCardColumn(card);
  if (col === 'review' || col === 'needs_plan_approval') return 'needs_you';
  if (
    col === 'planning' ||
    col === 'planned' ||
    col === 'building' ||
    col === 'verifying' ||
    col === 'approved_to_ship'
  ) {
    return 'in_flight';
  }
  if (col === 'backlog') return 'backlog';
  if (col === 'ideas') return 'ideas';
  if (col === 'shipped') return 'shipped';
  return 'parked';
}

export function defaultInspectorTabForCard(
  card: Pick<BoardCard, 'status' | 'plan_approved' | 'needs_plan_approval'>,
): BoardInspectorTab {
  const col = resolveCardColumn(card);
  if (col === 'review') return 'diff';
  if (col === 'needs_plan_approval' || col === 'planned') return 'plan';
  if (col === 'planning' || col === 'building' || col === 'verifying' || col === 'approved_to_ship') {
    return 'activity';
  }
  return 'overview';
}

export function groupCardsForPipeline(
  cards: readonly BoardCard[],
  opts?: {
    scopeFilter?: 'all' | BoardPrivacyScope;
    searchQuery?: string;
    sortMode?: 'priority' | 'newest' | 'updated';
  },
): Record<BoardPipelineGroupKey, BoardCard[]> {
  const scopeFilter = opts?.scopeFilter ?? 'all';
  const normalizedQuery = String(opts?.searchQuery ?? '').trim().toLowerCase();
  const sortMode = opts?.sortMode ?? 'priority';

  const groups: Record<BoardPipelineGroupKey, BoardCard[]> = {
    needs_you: [],
    in_flight: [],
    backlog: [],
    ideas: [],
    shipped: [],
    parked: [],
  };

  for (const card of cards) {
    if (scopeFilter !== 'all' && card.privacy_scope !== scopeFilter) continue;
    if (normalizedQuery) {
      const hay = `${card.short_id ?? ''} ${card.id ?? ''} ${card.title ?? ''} ${card.description ?? ''}`.toLowerCase();
      if (!hay.includes(normalizedQuery)) continue;
    }
    groups[resolvePipelineGroup(card)].push(card);
  }

  for (const list of Object.values(groups)) {
    list.sort((a, b) => {
      if (sortMode === 'newest') {
        return String(b.created_at ?? '').localeCompare(String(a.created_at ?? ''));
      }
      if (sortMode === 'updated') {
        return String(b.updated_at ?? '').localeCompare(String(a.updated_at ?? ''));
      }
      if (a.priority !== b.priority) return a.priority - b.priority;
      return String(b.updated_at ?? '').localeCompare(String(a.updated_at ?? ''));
    });
  }

  return groups;
}

export function formatCompactWip(wip: Record<string, number> | null | undefined): string {
  const w = wip ?? {};
  const localActive = (w.local_planning ?? 0) + (w.local_building ?? 0) + (w.local_verifying ?? 0);
  const localCap = Math.max(
    1,
    (w.local_planning_cap ?? 1) + (w.local_building_cap ?? 0),
  );
  const cloudActive = (w.cloud_planning ?? 0) + (w.cloud_building ?? 0) + (w.cloud_verifying ?? 0);
  const cloudCap = Math.max(
    1,
    (w.cloud_planning_cap ?? 2) + (w.cloud_building_cap ?? 0),
  );
  return `L ${localActive}/${localCap} · C ${cloudActive}/${cloudCap}`;
}

export interface BoardApplicabilityBadge {
  status: 'valid' | 'partially_valid' | 'obsolete';
  confidence: 'high' | 'medium' | 'low';
  label: string;
  tone: 'emerald' | 'amber' | 'rose';
  summary: string;
  evidenceRefs: string[];
  checkedAt: string | null;
}

export function getCardApplicabilityBadge(
  card: Pick<BoardCard, 'applicability_json' | 'applicability_checked_at'>,
): BoardApplicabilityBadge | null {
  const app = card.applicability_json;
  if (!app || !app.status) return null;
  const st = app.status;
  const conf = app.confidence ?? 'medium';
  const label =
    st === 'valid'
      ? `Valid (${conf})`
      : st === 'partially_valid'
        ? `Partial (${conf})`
        : `Obsolete (${conf})`;
  const tone = st === 'valid' ? 'emerald' : st === 'partially_valid' ? 'amber' : 'rose';
  return {
    status: st,
    confidence: conf,
    label,
    tone,
    summary: String(app.still_valid_summary ?? app.reasoning ?? '').trim(),
    evidenceRefs: Array.isArray(app.evidence_refs) ? app.evidence_refs.map(String) : [],
    checkedAt: app.checked_at ?? card.applicability_checked_at ?? null,
  };
}

export function canReplanCard(card: Pick<BoardCard, 'status'>): boolean {
  const st = String(card.status ?? '').toLowerCase();
  return st === 'planned' || st === 'needs_plan_approval' || st === 'review' || st === 'approved_to_ship';
}

export function isObsoleteParkedCard(card: Pick<BoardCard, 'status' | 'park_reason'>): boolean {
  return (
    String(card.status ?? '').toLowerCase() === 'parked' &&
    String(card.park_reason ?? '').toLowerCase() === 'obsolete'
  );
}
