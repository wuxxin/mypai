import { apiFetch, type ApiFetchOptions } from './api';
import { fmtCompactNumber } from './format';

export type WeeklyHorizon = 12 | 26 | 52 | 104;

export const WEEKLY_HORIZONS: readonly WeeklyHorizon[] = [12, 26, 52, 104] as const;

export interface WeeklyGatewayMetrics {
  turns: number;
  done_turns: number;
  error_turns: number;
  timeout_turns: number;
  cancelled_turns: number;
  input_tokens: number;
  cached_input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  cache_hit_pct: number;
  cost_usd: number;
  api_equiv_usd: number;
  total_duration_ms: number;
  avg_duration_ms: number | null;
}

export interface WeeklyGatewayBreakdown extends WeeklyGatewayMetrics {
  key: string;
  label: string;
  lane: 'local' | 'cloud' | 'mixed' | string | null;
}

export interface WeeklyGatewayActivity {
  approvals_created: number;
  approvals_resolved: number;
  asks_created: number;
  asks_resolved: number;
  informs_created: number;
  board_cards_created: number;
  board_cards_shipped: number;
  chat_turns_webui: number;
  chat_turns_gnome_webview: number;
  chat_turns_signal: number;
  signal_messages_in: number;
  signal_messages_out: number;
}

export interface WeeklyGatewayBucket {
  iso_week: string;
  week_start: string;
  week_end: string;
  timezone: string;
  totals: WeeklyGatewayMetrics;
  by_lane: WeeklyGatewayBreakdown[];
  by_harness: WeeklyGatewayBreakdown[];
  by_model: WeeklyGatewayBreakdown[];
  by_agent: WeeklyGatewayBreakdown[];
  activity: WeeklyGatewayActivity;
}

export interface WeeklyRouterMetrics {
  calls: number;
  streaming_calls: number;
  calls_post: number;
  prompt_tokens: number;
  uncached_input_tokens: number;
  cached_tokens: number;
  cached_write_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  cache_hit_pct: number;
  total_duration_s: number;
  median_tok_s: number | null;
  p95_tok_s: number | null;
  median_duration_s: number | null;
  p95_duration_s: number | null;
  total_errors: number;
  status_5xx: number;
  status_504: number;
  status_499: number;
  status_4xx: number;
  errors_by_status: Record<string, number>;
}

export interface WeeklyRouterBreakdown extends WeeklyRouterMetrics {
  key: string;
  label: string;
}

export interface WeeklyRouterBucket {
  iso_week: string;
  week_start: string;
  week_end: string;
  timezone: string;
  totals: WeeklyRouterMetrics;
  by_backend: WeeklyRouterBreakdown[];
  by_model: WeeklyRouterBreakdown[];
  by_service: WeeklyRouterBreakdown[];
}

export interface WeeklyRouterResponse {
  available: boolean;
  weeks_requested?: number;
  retention_weeks?: number;
  timezone?: string;
  weeks: WeeklyRouterBucket[];
  error?: string | null;
}

export interface WeeklyAnomalyAlert {
  iso_week: string;
  metric: string;
  severity: 'warn' | 'alert';
  current_value: number;
  baseline_mean: number;
  baseline_std?: number | null;
  z_score?: number | null;
  ratio?: number | null;
  message: string;
}

export interface WeeklyRollupsResponse {
  weeks_requested: number;
  retention_weeks: number;
  timezone: string;
  gateway: WeeklyGatewayBucket[];
  router: WeeklyRouterResponse;
  anomalies?: WeeklyAnomalyAlert[];
}

export interface SessionAbortResponse {
  ok: boolean;
  target: string;
  session?: string | null;
  aborted: boolean;
  state?: string | null;
  lifecycle_state?: string | null;
  error?: string | null;
}

export function fetchWeeklyRollups(
  weeks: WeeklyHorizon = 12,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<WeeklyRollupsResponse> {
  const clamped = WEEKLY_HORIZONS.includes(weeks) ? weeks : 12;
  return apiFetch<WeeklyRollupsResponse>(`/ui/telemetry/weekly?weeks=${clamped}`, {
    method: 'GET',
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
  });
}

export function abortLiveSession(
  target: string,
  opts?: Pick<ApiFetchOptions, 'fetchImpl' | 'redirectOn401'>,
): Promise<SessionAbortResponse> {
  return apiFetch<SessionAbortResponse>('/ui/sessions/abort', {
    method: 'POST',
    body: { target: target.trim() },
    fetchImpl: opts?.fetchImpl,
    redirectOn401: opts?.redirectOn401,
  });
}

export function parseIsoWeekKey(isoWeek: string): { year: number; week: number } | null {
  const m = /^(\d{4})-W(\d{2})$/.exec(String(isoWeek ?? '').trim());
  if (!m) return null;
  const year = Number(m[1]);
  const week = Number(m[2]);
  if (!Number.isFinite(year) || !Number.isFinite(week) || week < 1 || week > 53) return null;
  return { year, week };
}

export function formatIsoWeekShort(isoWeek: string): string {
  const parsed = parseIsoWeekKey(isoWeek);
  if (!parsed) return isoWeek || '—';
  return `W${String(parsed.week).padStart(2, '0')}`;
}

const SHORT_MONTHS = [
  'Jan',
  'Feb',
  'Mar',
  'Apr',
  'May',
  'Jun',
  'Jul',
  'Aug',
  'Sep',
  'Oct',
  'Nov',
  'Dec',
] as const;

export function formatIsoWeekRange(weekStart: string, weekEnd: string): string {
  const s = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(weekStart ?? '').trim());
  const e = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(weekEnd ?? '').trim());
  if (!s || !e) return `${weekStart}–${weekEnd}`;
  const sMon = SHORT_MONTHS[Number(s[2]) - 1] ?? s[2];
  const eMon = SHORT_MONTHS[Number(e[2]) - 1] ?? e[2];
  const sDay = Number(s[3]);
  const eDay = Number(e[3]);
  if (sMon === eMon) {
    return `${sMon} ${sDay}–${eDay}`;
  }
  return `${sMon} ${sDay}–${eMon} ${eDay}`;
}

export function resolveDefaultComparePair(
  weeks: readonly { iso_week: string }[],
): { weekA: string | null; weekB: string | null } {
  if (weeks.length === 0) return { weekA: null, weekB: null };
  const weekA = weeks[weeks.length - 1].iso_week;
  const weekB = weeks.length >= 2 ? weeks[weeks.length - 2].iso_week : null;
  return { weekA, weekB };
}

/**
 * Find the year-over-year comparison ISO week (W-52 / matching week in prior year)
 * within the loaded weekly buckets.
 */
export function findYoYWeekKey(
  weeks: readonly { iso_week: string }[],
  targetIsoWeek: string | null,
): string | null {
  if (!targetIsoWeek || weeks.length === 0) return null;
  const parsed = parseIsoWeekKey(targetIsoWeek);
  if (parsed) {
    const exactKey = `${parsed.year - 1}-W${String(parsed.week).padStart(2, '0')}`;
    if (weeks.some((w) => w.iso_week === exactKey)) {
      return exactKey;
    }
    // ISO-53 fallback to W52 of prior year
    if (parsed.week === 53) {
      const w52Key = `${parsed.year - 1}-W52`;
      if (weeks.some((w) => w.iso_week === w52Key)) {
        return w52Key;
      }
    }
  }
  const idx = weeks.findIndex((w) => w.iso_week === targetIsoWeek);
  if (idx >= 52) {
    return weeks[idx - 52].iso_week;
  }
  return null;
}

export interface DeltaSummary {
  pct: number | null;
  diff: number;
  label: string;
  direction: 'up' | 'down' | 'flat';
}

export function computeDeltaPct(curr: number, prev: number): DeltaSummary {
  const c = Number.isFinite(curr) ? curr : 0;
  const p = Number.isFinite(prev) ? prev : 0;
  const diff = c - p;
  if (p === 0) {
    if (c === 0) return { pct: 0, diff: 0, label: '0.0%', direction: 'flat' };
    return { pct: null, diff, label: '+new', direction: 'up' };
  }
  const pct = ((c - p) / Math.abs(p)) * 100;
  const rounded = Math.round(pct * 10) / 10;
  if (rounded === 0) {
    return { pct: 0, diff, label: '0.0%', direction: 'flat' };
  }
  const sign = rounded > 0 ? '+' : '';
  return {
    pct: rounded,
    diff,
    label: `${sign}${rounded.toFixed(1)}%`,
    direction: rounded > 0 ? 'up' : 'down',
  };
}

export function computeDeltaPp(currPct: number, prevPct: number): {
  diff: number;
  label: string;
  direction: 'up' | 'down' | 'flat';
} {
  const c = Number.isFinite(currPct) ? currPct : 0;
  const p = Number.isFinite(prevPct) ? prevPct : 0;
  const diff = Math.round((c - p) * 10) / 10;
  if (diff === 0) return { diff: 0, label: '0.0pp', direction: 'flat' };
  return {
    diff,
    label: `${diff > 0 ? '+' : ''}${diff.toFixed(1)}pp`,
    direction: diff > 0 ? 'up' : 'down',
  };
}

export type GatewayGroupBy = 'harness' | 'model' | 'agent';
export type RouterGroupBy = 'service' | 'model' | 'backend';

export interface GatewayDiffRow {
  key: string;
  label: string;
  lane: string | null;
  turns: number;
  totalTokens: number;
  cacheHitPct: number;
  costUsd: number;
  apiEquivUsd: number;
  delta: DeltaSummary;
}

export function buildGatewayDiffRows(
  weekA: WeeklyGatewayBucket | null,
  weekB: WeeklyGatewayBucket | null,
  groupBy: GatewayGroupBy = 'model',
): GatewayDiffRow[] {
  if (!weekA) return [];
  const pickList = (b: WeeklyGatewayBucket | null): WeeklyGatewayBreakdown[] => {
    if (!b) return [];
    if (groupBy === 'harness') return b.by_harness ?? [];
    if (groupBy === 'agent') return b.by_agent ?? [];
    return b.by_model ?? [];
  };
  const listA = pickList(weekA);
  const mapB = new Map(pickList(weekB).map((item) => [item.key, item]));

  return listA.map((item) => {
    const prev = mapB.get(item.key);
    const delta = computeDeltaPct(item.total_tokens, prev?.total_tokens ?? 0);
    return {
      key: item.key,
      label: item.label || item.key,
      lane: item.lane,
      turns: item.turns,
      totalTokens: item.total_tokens,
      cacheHitPct: item.cache_hit_pct,
      costUsd: item.cost_usd,
      apiEquivUsd: item.api_equiv_usd,
      delta,
    };
  });
}

export interface RouterDiffRow {
  key: string;
  label: string;
  calls: number;
  totalTokens: number;
  cacheHitPct: number;
  medianTokS: number | null;
  p95TokS: number | null;
  medianDurationS: number | null;
  p95DurationS: number | null;
  status5xx: number;
  status499: number;
  delta: DeltaSummary;
}

export function buildRouterDiffRows(
  weekA: WeeklyRouterBucket | null,
  weekB: WeeklyRouterBucket | null,
  groupBy: RouterGroupBy = 'service',
): RouterDiffRow[] {
  if (!weekA) return [];
  const pickList = (b: WeeklyRouterBucket | null): WeeklyRouterBreakdown[] => {
    if (!b) return [];
    if (groupBy === 'model') return b.by_model ?? [];
    if (groupBy === 'backend') return b.by_backend ?? [];
    return b.by_service ?? [];
  };
  const listA = pickList(weekA);
  const mapB = new Map(pickList(weekB).map((item) => [item.key, item]));

  return listA.map((item) => {
    const prev = mapB.get(item.key);
    const delta = computeDeltaPct(item.calls, prev?.calls ?? 0);
    return {
      key: item.key,
      label: item.label || item.key,
      calls: item.calls,
      totalTokens: item.total_tokens,
      cacheHitPct: item.cache_hit_pct,
      medianTokS: item.median_tok_s,
      p95TokS: item.p95_tok_s,
      medianDurationS: item.median_duration_s,
      p95DurationS: item.p95_duration_s,
      status5xx: item.status_5xx,
      status499: item.status_499,
      delta,
    };
  });
}

export type GatewayChartMetric = 'tokens' | 'cost' | 'turns' | 'activity';
export type RouterChartMetric = 'calls' | 'tokens' | 'speed';

export interface SvgStackedBarInput {
  isoWeek: string;
  primaryValue: number;
  secondaryValue: number;
  tooltip: string;
}

export interface SvgStackedBarRect {
  isoWeek: string;
  shortLabel: string;
  showLabel: boolean;
  x: number;
  width: number;
  primaryY: number;
  primaryHeight: number;
  secondaryY: number;
  secondaryHeight: number;
  totalY: number;
  totalHeight: number;
  totalValue: number;
  isWeekA: boolean;
  isWeekB: boolean;
  tooltip: string;
}

export interface SvgBarChartGeometry {
  width: number;
  height: number;
  plotHeight: number;
  maxValue: number;
  bars: SvgStackedBarRect[];
}

export function computeStackedBarLayout(
  items: readonly SvgStackedBarInput[],
  opts: {
    weekA: string | null;
    weekB: string | null;
    width?: number;
    height?: number;
    labelHeight?: number;
    topPad?: number;
  },
): SvgBarChartGeometry {
  const width = opts.width ?? 520;
  const height = opts.height ?? 132;
  const labelHeight = opts.labelHeight ?? 18;
  const topPad = opts.topPad ?? 8;
  const plotHeight = Math.max(24, height - labelHeight - topPad);

  if (items.length === 0) {
    return { width, height, plotHeight, maxValue: 0, bars: [] };
  }

  let maxValue = 0;
  for (const item of items) {
    const p = Math.max(0, Number.isFinite(item.primaryValue) ? item.primaryValue : 0);
    const s = Math.max(0, Number.isFinite(item.secondaryValue) ? item.secondaryValue : 0);
    if (p + s > maxValue) maxValue = p + s;
  }

  const slotWidth = width / items.length;
  const gap = items.length > 52 ? 1 : items.length > 26 ? 2 : 6;
  const barWidth = Math.max(2, Math.min(34, slotWidth - gap));
  const labelStride = items.length <= 14 ? 1 : items.length <= 28 ? 2 : items.length <= 56 ? 4 : 8;

  const bars: SvgStackedBarRect[] = items.map((item, idx) => {
    const primary = Math.max(0, Number.isFinite(item.primaryValue) ? item.primaryValue : 0);
    const secondary = Math.max(0, Number.isFinite(item.secondaryValue) ? item.secondaryValue : 0);
    const total = primary + secondary;
    const scale = maxValue > 0 ? plotHeight / maxValue : 0;

    const rawPrimaryH = primary * scale;
    const rawSecondaryH = secondary * scale;
    const primaryHeight = primary > 0 ? Math.max(2, rawPrimaryH) : 0;
    const secondaryHeight = secondary > 0 ? Math.max(2, rawSecondaryH) : 0;
    const totalHeight = Math.min(plotHeight, primaryHeight + secondaryHeight);
    const clampedSecondaryH = Math.min(secondaryHeight, totalHeight);
    const clampedPrimaryH = Math.max(0, totalHeight - clampedSecondaryH);

    const baseline = topPad + plotHeight;
    const primaryY = baseline - clampedPrimaryH;
    const secondaryY = primaryY - clampedSecondaryH;
    const x = idx * slotWidth + (slotWidth - barWidth) / 2;

    const isLast = idx === items.length - 1;
    const isWeekA = item.isoWeek === opts.weekA;
    const isWeekB = item.isoWeek === opts.weekB;
    const showLabel =
      isLast || isWeekA || isWeekB || idx % labelStride === 0;

    return {
      isoWeek: item.isoWeek,
      shortLabel: formatIsoWeekShort(item.isoWeek),
      showLabel,
      x: Math.round(x * 100) / 100,
      width: Math.round(barWidth * 100) / 100,
      primaryY: Math.round(primaryY * 100) / 100,
      primaryHeight: Math.round(clampedPrimaryH * 100) / 100,
      secondaryY: Math.round(secondaryY * 100) / 100,
      secondaryHeight: Math.round(clampedSecondaryH * 100) / 100,
      totalY: Math.round(secondaryY * 100) / 100,
      totalHeight: Math.round(totalHeight * 100) / 100,
      totalValue: total,
      isWeekA,
      isWeekB,
      tooltip: item.tooltip,
    };
  });

  return { width, height, plotHeight, maxValue, bars };
}

export function buildGatewayChartInputs(
  buckets: readonly WeeklyGatewayBucket[],
  metric: GatewayChartMetric,
): SvgStackedBarInput[] {
  return buckets.map((b) => {
    const localLane = b.by_lane.find((l) => String(l.lane ?? l.key).toLowerCase() === 'local');
    const cloudLane = b.by_lane.find((l) => String(l.lane ?? l.key).toLowerCase() === 'cloud');
    const range = formatIsoWeekRange(b.week_start, b.week_end);

    if (metric === 'tokens') {
      const localTok = localLane?.total_tokens ?? 0;
      const cloudTok = cloudLane?.total_tokens ?? Math.max(0, b.totals.total_tokens - localTok);
      return {
        isoWeek: b.iso_week,
        primaryValue: localTok,
        secondaryValue: cloudTok,
        tooltip: `${b.iso_week} (${range}): ${fmtCompactNumber(localTok)} local + ${fmtCompactNumber(cloudTok)} cloud tokens`,
      };
    }
    if (metric === 'cost') {
      const actual = b.totals.cost_usd;
      const equivExtra = Math.max(0, b.totals.api_equiv_usd - actual);
      return {
        isoWeek: b.iso_week,
        primaryValue: actual,
        secondaryValue: equivExtra,
        tooltip: `${b.iso_week} (${range}): $${b.totals.api_equiv_usd.toFixed(2)} est. API ($${actual.toFixed(2)} actual)`,
      };
    }
    if (metric === 'turns') {
      const okTurns = b.totals.done_turns;
      const badTurns = b.totals.error_turns + b.totals.timeout_turns + b.totals.cancelled_turns;
      return {
        isoWeek: b.iso_week,
        primaryValue: okTurns,
        secondaryValue: badTurns,
        tooltip: `${b.iso_week} (${range}): ${okTurns} ok · ${badTurns} err/timeout turns`,
      };
    }
    const boardSig =
      (b.activity?.board_cards_shipped ?? 0) +
      (b.activity?.approvals_resolved ?? 0) +
      (b.activity?.asks_resolved ?? 0);
    const sigMsgs = (b.activity?.signal_messages_in ?? 0) + (b.activity?.signal_messages_out ?? 0);
    return {
      isoWeek: b.iso_week,
      primaryValue: boardSig,
      secondaryValue: sigMsgs,
      tooltip: `${b.iso_week} (${range}): ${b.activity?.board_cards_shipped ?? 0} shipped · ${b.activity?.asks_resolved ?? 0} asks · ${sigMsgs} Signal msgs`,
    };
  });
}

export function buildRouterChartInputs(
  buckets: readonly WeeklyRouterBucket[],
  metric: RouterChartMetric,
): SvgStackedBarInput[] {
  return buckets.map((b) => {
    const range = formatIsoWeekRange(b.week_start, b.week_end);
    if (metric === 'calls') {
      const errCalls = b.totals.status_5xx + b.totals.status_499;
      const okCalls = Math.max(0, b.totals.calls - errCalls);
      return {
        isoWeek: b.iso_week,
        primaryValue: okCalls,
        secondaryValue: errCalls,
        tooltip: `${b.iso_week} (${range}): ${b.totals.calls.toLocaleString()} calls · ${b.totals.status_5xx} 5xx · ${b.totals.status_499} 499`,
      };
    }
    if (metric === 'tokens') {
      const cached = b.totals.cached_tokens;
      const uncached = Math.max(0, b.totals.total_tokens - cached);
      return {
        isoWeek: b.iso_week,
        primaryValue: cached,
        secondaryValue: uncached,
        tooltip: `${b.iso_week} (${range}): ${fmtCompactNumber(b.totals.total_tokens)} tok (${b.totals.cache_hit_pct.toFixed(1)}% cache)`,
      };
    }
    const med = b.totals.median_tok_s ?? 0;
    const p95Extra = Math.max(0, (b.totals.p95_tok_s ?? 0) - med);
    return {
      isoWeek: b.iso_week,
      primaryValue: med,
      secondaryValue: p95Extra,
      tooltip: `${b.iso_week} (${range}): median ${med.toFixed(1)} tok/s · p95 ${(b.totals.p95_tok_s ?? 0).toFixed(1)} tok/s`,
    };
  });
}
