import type {
  AttentionItem,
  BoardDedupAskMetadata,
  BoardPrivacyScope,
  DecisionAuditEntry,
  GatewayAuditEvent,
  InformItem,
} from './types';

export interface CorrelatedInformEntry {
  inform: InformItem;
  matchKey: 'board_card_id' | 'session_id' | 'call_id' | 'workflow' | 'source';
  matchValue: string;
}

export interface ActionableInboxGroup {
  item: AttentionItem;
  relatedInforms: CorrelatedInformEntry[];
}

export interface GroupedInboxResult {
  actionable: ActionableInboxGroup[];
  standaloneInforms: InformItem[];
  groupedInformIds: Set<string>;
}

const GENERIC_SOURCES = new Set([
  '',
  'principal',
  'system',
  'gateway',
  'unknown',
  'ui',
  'web',
  'webui',
  'mcp',
  'cli',
  'local',
  'cloud',
  'agent',
]);

function nonEmptyString(val: unknown): string | null {
  if (typeof val !== 'string') return null;
  const trimmed = val.trim();
  return trimmed.length > 0 ? trimmed : null;
}

function readMeta(obj: Record<string, unknown> | undefined, key: string): string | null {
  if (!obj) return null;
  return nonEmptyString(obj[key]);
}

export interface CorrelationKeys {
  board_card_id: string | null;
  session_id: string | null;
  call_id: string | null;
  workflow: string | null;
  source: string | null;
}

export function extractActionableCorrelationKeys(item: AttentionItem): CorrelationKeys {
  const meta = (item.metadata ?? {}) as Record<string, unknown>;
  const isBoardKind = item.kind === 'board_plan' || item.kind === 'board_review';
  const boardCardId =
    readMeta(meta, 'board_card_id') ??
    readMeta(meta, 'card_id') ??
    (isBoardKind ? nonEmptyString(item.short_id) ?? nonEmptyString(item.id) : null);
  const sessionId = readMeta(meta, 'session_id');
  const callId =
    readMeta(meta, 'call_id') ??
    nonEmptyString(item.tool_call_id) ??
    nonEmptyString(item.parent_tool_call_id);
  const workflow = readMeta(meta, 'workflow') ?? readMeta(meta, 'dag_name');
  const rawSource = nonEmptyString(item.source);
  const source = rawSource && !GENERIC_SOURCES.has(rawSource.toLowerCase()) ? rawSource : null;
  return {
    board_card_id: boardCardId,
    session_id: sessionId,
    call_id: callId,
    workflow,
    source,
  };
}

export function extractInformCorrelationKeys(inf: InformItem): CorrelationKeys {
  const meta = (inf.metadata ?? {}) as Record<string, unknown>;
  const raw = inf as unknown as Record<string, unknown>;
  const boardCardId =
    nonEmptyString(raw.board_card_id) ??
    readMeta(meta, 'board_card_id') ??
    readMeta(meta, 'card_id');
  const sessionId = nonEmptyString(raw.session_id) ?? readMeta(meta, 'session_id');
  const callId =
    nonEmptyString(raw.call_id) ??
    readMeta(meta, 'call_id') ??
    readMeta(meta, 'tool_call_id') ??
    readMeta(meta, 'parent_tool_call_id');
  const workflow =
    nonEmptyString(raw.workflow) ?? readMeta(meta, 'workflow') ?? readMeta(meta, 'dag_name');
  const rawSource = nonEmptyString(inf.source);
  const source = rawSource && !GENERIC_SOURCES.has(rawSource.toLowerCase()) ? rawSource : null;
  return {
    board_card_id: boardCardId,
    session_id: sessionId,
    call_id: callId,
    workflow,
    source,
  };
}

function normalizeMatchToken(val: string): string {
  return val.trim().toLowerCase();
}

function matchCorrelation(
  a: CorrelationKeys,
  b: CorrelationKeys,
): { key: CorrelatedInformEntry['matchKey']; value: string } | null {
  const order: Array<CorrelatedInformEntry['matchKey']> = [
    'board_card_id',
    'session_id',
    'call_id',
    'workflow',
    'source',
  ];
  for (const key of order) {
    const va = a[key];
    const vb = b[key];
    if (va && vb && normalizeMatchToken(va) === normalizeMatchToken(vb)) {
      return { key, value: va };
    }
  }
  return null;
}

function urgencyRank(urgency: AttentionItem['urgency']): number {
  if (urgency === 'urgent') return 0;
  if (urgency === 'normal') return 1;
  return 2;
}

/**
 * Pin urgent actionable items first and group correlated informs directly onto matching
 * decision cards via `board_card_id`, `session_id`, `call_id`, `workflow`, or non-generic `source`.
 */
export function groupInformsWithActionable(
  items: AttentionItem[],
  informs: InformItem[],
): GroupedInboxResult {
  const actionableItems = items
    .filter((item) => item.kind !== 'inform')
    .slice()
    .sort((a, b) => urgencyRank(a.urgency) - urgencyRank(b.urgency));

  const actionableKeys = actionableItems.map((item) => ({
    item,
    keys: extractActionableCorrelationKeys(item),
    relatedInforms: [] as CorrelatedInformEntry[],
  }));

  const standaloneInforms: InformItem[] = [];
  const groupedInformIds = new Set<string>();

  for (const inf of informs) {
    if (inf.delivery_status === 'suppressed') continue;
    const infKeys = extractInformCorrelationKeys(inf);
    let matched: { groupIdx: number; key: CorrelatedInformEntry['matchKey']; value: string } | null =
      null;

    // Search priority: board_card_id > session_id > call_id > workflow > source across all cards
    const keyPriority: Array<CorrelatedInformEntry['matchKey']> = [
      'board_card_id',
      'session_id',
      'call_id',
      'workflow',
      'source',
    ];
    for (const k of keyPriority) {
      const iv = infKeys[k];
      if (!iv) continue;
      const normIv = normalizeMatchToken(iv);
      const idx = actionableKeys.findIndex((entry) => {
        const av = entry.keys[k];
        return av !== null && normalizeMatchToken(av) === normIv;
      });
      if (idx >= 0) {
        matched = { groupIdx: idx, key: k, value: iv };
        break;
      }
    }

    if (matched) {
      // Secondary guard keeps types consistent with matchCorrelation
      const verified = matchCorrelation(actionableKeys[matched.groupIdx].keys, infKeys);
      actionableKeys[matched.groupIdx].relatedInforms.push({
        inform: inf,
        matchKey: verified?.key ?? matched.key,
        matchValue: verified?.value ?? matched.value,
      });
      groupedInformIds.add(inf.id);
    } else {
      standaloneInforms.push(inf);
    }
  }

  return {
    actionable: actionableKeys.map((entry) => ({
      item: entry.item,
      relatedInforms: entry.relatedInforms,
    })),
    standaloneInforms,
    groupedInformIds,
  };
}

export function extractInformBoardCardId(inf: InformItem): string | null {
  return extractInformCorrelationKeys(inf).board_card_id;
}

export interface AuditFilterState {
  kind: string;
  verdict: string;
  card: string;
}

export function filterDecisionAudit(
  decisions: DecisionAuditEntry[],
  filters: AuditFilterState,
): DecisionAuditEntry[] {
  const kindQ = filters.kind.trim().toLowerCase();
  const verdictQ = filters.verdict.trim().toLowerCase();
  const cardQ = filters.card.trim().toLowerCase();

  return decisions.filter((d) => {
    if (kindQ && kindQ !== 'all') {
      if (kindQ === 'auto') {
        if (!d.auto_resolved) return false;
      } else if (kindQ === 'advisory') {
        if (d.auto_resolved || !d.judge_name) return false;
      } else if (String(d.kind ?? '').toLowerCase() !== kindQ) {
        return false;
      }
    }
    if (verdictQ && verdictQ !== 'all') {
      if (String(d.decision ?? '').toLowerCase() !== verdictQ) return false;
    }
    if (cardQ) {
      const target = String(d.target_entity_id ?? '').toLowerCase();
      const source = String(d.source ?? '').toLowerCase();
      const reason = String(d.reason ?? '').toLowerCase();
      if (!target.includes(cardQ) && !source.includes(cardQ) && !reason.includes(cardQ)) {
        return false;
      }
    }
    return true;
  });
}

export function filterGatewayAuditEvents(
  events: GatewayAuditEvent[],
  filters: AuditFilterState,
): GatewayAuditEvent[] {
  const kindQ = filters.kind.trim().toLowerCase();
  const cardQ = filters.card.trim().toLowerCase();

  return events.filter((ev) => {
    if (kindQ && kindQ !== 'all' && kindQ !== 'auto' && kindQ !== 'advisory') {
      if (!String(ev.event_kind ?? '').toLowerCase().includes(kindQ)) return false;
    }
    if (cardQ) {
      const haystack = `${ev.summary ?? ''} ${ev.source ?? ''} ${ev.session_id ?? ''}`.toLowerCase();
      if (!haystack.includes(cardQ)) return false;
    }
    return true;
  });
}

function parsePrivacyScope(val: unknown): BoardPrivacyScope | null {
  if (val === 'private_required' || val === 'non_private') return val;
  return null;
}

/**
 * Parse structured metadata from an advisory `board:dedup` ask.
 * Returns null for non-dedup items or malformed metadata missing source/target IDs.
 */
export function parseBoardDedupMeta(item: AttentionItem): BoardDedupAskMetadata | null {
  if (String(item.source ?? '').trim() !== 'board:dedup') return null;
  const meta = item.metadata;
  if (!meta || typeof meta !== 'object') return null;
  const sourceId = nonEmptyString(meta.source_id);
  const targetId = nonEmptyString(meta.target_id) ?? nonEmptyString(meta.recommended_target_id);
  if (!sourceId || !targetId || sourceId === targetId) return null;

  const rawSim = meta.similarity;
  const similarity =
    typeof rawSim === 'number' && Number.isFinite(rawSim)
      ? Math.max(0, Math.min(1, rawSim))
      : null;

  return {
    source_id: sourceId,
    target_id: targetId,
    similarity,
    reason: nonEmptyString(meta.reason) ?? item.summary ?? 'Candidate duplicate idea detected.',
    lane: nonEmptyString(meta.lane),
    confidence: nonEmptyString(meta.confidence),
    source_title: nonEmptyString(meta.source_title),
    target_title: nonEmptyString(meta.target_title),
    source_scope: parsePrivacyScope(meta.source_privacy_scope ?? meta.source_scope),
    target_scope: parsePrivacyScope(meta.target_privacy_scope ?? meta.target_scope),
  };
}

export function formatSimilarityPct(similarity: number | null | undefined): string | null {
  if (similarity === null || similarity === undefined || !Number.isFinite(similarity)) return null;
  return `${Math.round(Math.max(0, Math.min(1, similarity)) * 100)}%`;
}
