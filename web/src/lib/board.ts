import type { BoardCard, BoardPrivacyScope, BoardStage, BoardStageRoutes } from './types';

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
