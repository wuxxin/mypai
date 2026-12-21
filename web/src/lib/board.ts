import type {
  BoardCard,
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
      DECISION_CATALOG.replan,
      DECISION_CATALOG.park_blocked,
      DECISION_CATALOG.park_someday,
    ];
  }
  if (st === 'planned') {
    return [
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

export function shouldCompactBoardColumn(
  colKey: BoardColumnKey,
  cardCount: number,
  opts?: {
    showAllEmpty?: boolean;
    expandedEmptyCols?: ReadonlySet<string> | Record<string, boolean>;
  },
): boolean {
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
