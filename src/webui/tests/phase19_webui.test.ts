import { beforeEach, describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { compile, compileModule, preprocess } from 'svelte/compiler';
import { render } from 'svelte/server';
import ts from 'typescript';
import {
  clearCsrfToken,
  fetchBioFeedback,
  fetchTelemetrySummary,
  setCsrfToken,
  triggerBioFeedbackCheckin,
} from '../src/lib/api';
import {
  MIND_SCALE_VALUES,
  WELLTRACK_LEVEL_SCALE,
  filterBioHistory,
  findPeakActiveRegion,
  formatHistoryChips,
  formatMindValue,
  isMindDimensionStale,
  resolveBodyPartLabel,
  resolvePainLevelLabel,
} from '../src/lib/biofeedback';
import {
  BOARD_COLLAPSED_COLS_STORAGE_KEY,
  defaultStageRoutesForScope,
  readCollapsedBoardColumns,
  shouldCompactBoardColumn,
  toggleCollapsedBoardColumn,
  writeCollapsedBoardColumns,
} from '../src/lib/board';
import { fmtCostUsd } from '../src/lib/format';
import { formatSimilarityPct, parseBoardDedupMeta } from '../src/lib/inbox';
import { ROUTE_VIEWS, buildPimTabHash, parseHashRoute } from '../src/lib/router';
import {
  deriveSessionsPillState,
  flattenTelemetryBuckets,
  formatCacheHitRate,
  formatLocalRatioPct,
  formatSuccessRatePct,
  getUnifiedTurns,
} from '../src/lib/telemetry';
import type { StorageLike } from '../src/lib/theme';
import type {
  AttentionItem,
  BioFeedbackUiSnapshotResponse,
  BoardCard,
  TelemetrySummaryResponse,
} from '../src/lib/types';

let sveltePluginRegistered = false;
function ensureSvelteTestPlugin(): void {
  if (sveltePluginRegistered) return;
  sveltePluginRegistered = true;

  Bun.plugin({
    name: 'svelte5-ssr-phase19-test-loader',
    setup(build) {
      build.onLoad({ filter: /\.svelte\.ts$/ }, async (args) => {
        const source = readFileSync(args.path, 'utf8');
        const stripped = ts.transpileModule(source, {
          compilerOptions: {
            target: ts.ScriptTarget.ESNext,
            module: ts.ModuleKind.ESNext,
            verbatimModuleSyntax: true,
          },
        }).outputText;
        const compiled = compileModule(stripped, {
          filename: args.path,
          generate: 'server',
        });
        return { contents: compiled.js.code, loader: 'js' };
      });

      build.onLoad({ filter: /\.svelte$/ }, async (args) => {
        const source = readFileSync(args.path, 'utf8');
        const pre = await preprocess(
          source,
          {
            script: ({ content, attributes }) => {
              if (attributes.lang === 'ts') {
                return {
                  code: ts.transpileModule(content, {
                    compilerOptions: {
                      target: ts.ScriptTarget.ESNext,
                      module: ts.ModuleKind.ESNext,
                      verbatimModuleSyntax: true,
                    },
                  }).outputText,
                };
              }
              return { code: content };
            },
          },
          { filename: args.path },
        );
        const compiled = compile(pre.code, {
          filename: args.path,
          generate: 'server',
        });
        return { contents: compiled.js.code, loader: 'js' };
      });
    },
  });
}

class MemoryStorage implements StorageLike {
  private map = new Map<string, string>();
  getItem(key: string): string | null {
    return this.map.get(key) ?? null;
  }
  setItem(key: string, value: string): void {
    this.map.set(key, value);
  }
}

function makeBoardCard(overrides: Partial<BoardCard> = {}): BoardCard {
  const scope = overrides.privacy_scope ?? 'private_required';
  return {
    id: 'WK-00000000-0000-7000-8000-000000000001',
    short_id: 'WK-0001',
    idempotency_key: null,
    title: 'Sample card',
    description: 'Card description',
    source: 'principal',
    privacy_scope: scope,
    stage_routes: overrides.stage_routes ?? defaultStageRoutesForScope(scope),
    status: 'ideas',
    park_reason: null,
    resume_status: null,
    priority: 100,
    risk_level: 'low',
    repo_path: null,
    plan_id: null,
    plan_short_id: null,
    plan_approved: false,
    needs_plan_approval: false,
    worktree_path: null,
    branch_name: null,
    base_commit_sha: null,
    build_commit_sha: null,
    latest_evidence_id: null,
    latest_evidence_short_id: null,
    approval_id: null,
    approval_short_id: null,
    active_dagu_run_id: null,
    active_dagu_dag: null,
    attempt_count: 0,
    revision_count: 0,
    revisions_json: [],
    last_error: null,
    metadata: {},
    created_at: '2026-12-24T12:00:00Z',
    updated_at: '2026-12-24T12:05:00Z',
    ...overrides,
  };
}

function makeBioSnapshot(
  overrides: Partial<BioFeedbackUiSnapshotResponse> = {},
): BioFeedbackUiSnapshotResponse {
  return {
    configured: true,
    available: true,
    day_start: '05:00',
    current_day: '2026-12-24',
    generated_at: '2026-12-24T18:10:00Z',
    last_mind_at: '2026-12-24T18:10:00Z',
    last_body_at: '2026-12-24T16:15:00Z',
    stale_dimensions_count: 1,
    mind_dimensions: [
      {
        key: 'self_care',
        label: 'Self-Care',
        code: 'SC',
        value: 2,
        updated_at: '2026-12-24T17:28:00Z',
        stale: false,
      },
      {
        key: 'energy',
        label: 'Energy',
        code: 'E',
        value: 1,
        updated_at: '2026-12-24T17:28:00Z',
        stale: false,
      },
      {
        key: 'focus',
        label: 'Focus',
        code: 'FO',
        value: -1,
        updated_at: '2026-12-24T14:00:00Z',
        stale: false,
      },
      {
        key: 'sleep_quality',
        label: 'Sleep Quality',
        code: 'SL',
        value: 1,
        updated_at: '2026-12-23T15:00:00Z',
        stale: true,
      },
    ],
    latest_mind_note: 'Solid focus after afternoon walk; neck slightly tight from deep coding.',
    body_active_regions: [
      {
        body_part: 'back_neck',
        label: 'HWS',
        level: 2,
        level_label: 'Unangenehm',
        updated_at: '2026-12-24T16:15:00Z',
      },
      {
        body_part: 'back_lower_back_middle',
        label: 'LWS',
        level: 1,
        level_label: 'Leicht',
        updated_at: '2026-12-24T16:15:00Z',
      },
      {
        body_part: '',
        label: 'Morning Baseline Check-In',
        level: 0,
        level_label: 'Schmerz Frei',
        updated_at: '2026-12-24T08:42:00Z',
      },
    ],
    body_pain_free_today: false,
    body_pain_free_days_14d: 9,
    body_logged_days_14d: 12,
    history_14d: [
      {
        ts: '2026-12-24T18:10:00Z',
        day: '2026-12-24',
        kind: 'mind',
        summary: { SC: 2, E: 1, AU: 2 },
        entries: [],
        note: 'Solid focus after afternoon walk.',
        source: 'a2ui-hotkey',
      },
      {
        ts: '2026-12-24T16:15:00Z',
        day: '2026-12-24',
        kind: 'pain',
        summary: {},
        entries: [
          {
            body_part: 'back_neck',
            label: 'Neck (Back)',
            level: 2,
            level_label: 'Uncomfortable',
            updated_at: '2026-12-24T16:15:00Z',
          },
        ],
        note: 'Mild upper-back tension after desk block.',
        source: 'a2ui-hotkey',
      },
      {
        ts: '2026-12-24T08:42:00Z',
        day: '2026-12-24',
        kind: 'pain_free',
        summary: {},
        entries: [],
        note: 'Woke up rested, zero stiffness.',
        source: 'morning-brief',
      },
    ],
    errors: {},
    ...overrides,
  };
}

function makeTelemetrySummary(
  overrides: Partial<TelemetrySummaryResponse> = {},
): TelemetrySummaryResponse {
  return {
    range: '7d',
    retention_days: 30,
    since: '2026-12-17T20:00:00Z',
    turns: 614,
    success_turns: 609,
    input_tokens: 3_120_000,
    cached_input_tokens: 1_290_000,
    output_tokens: 412_000,
    total_tokens: 4_822_000,
    cost_usd: 1.42,
    avg_duration_ms: 2800,
    local_turn_ratio: 0.84,
    buckets: [
      {
        key: 'agy',
        label: 'agy (Antigravity Cloud)',
        level: 'harness',
        lane: 'cloud',
        turns: 132,
        input_tokens: 1_460_000,
        cached_input_tokens: 940_000,
        output_tokens: 178_000,
        total_tokens: 2_578_000,
        cost_usd: 1.42,
        avg_duration_ms: 6100,
        children: [
          {
            key: 'gemini-pro',
            label: 'pro · gemini-pro',
            level: 'model',
            lane: 'cloud',
            turns: 118,
            input_tokens: 1_240_000,
            cached_input_tokens: 810_000,
            output_tokens: 142_000,
            total_tokens: 2_192_000,
            cost_usd: 1.18,
            avg_duration_ms: 6400,
            children: [
              {
                key: 'agy:interactive',
                label: 'agy:interactive (bin/agy-hook)',
                level: 'agent',
                lane: 'cloud',
                turns: 104,
                input_tokens: 1_080_000,
                cached_input_tokens: 720_000,
                output_tokens: 118_000,
                total_tokens: 1_918_000,
                cost_usd: 1.02,
                avg_duration_ms: 5800,
                children: [],
              },
            ],
          },
        ],
      },
      {
        key: 'omp',
        label: 'omp (Local Inference)',
        level: 'harness',
        lane: 'local',
        turns: 482,
        input_tokens: 1_660_000,
        cached_input_tokens: 350_000,
        output_tokens: 234_000,
        total_tokens: 2_244_000,
        cost_usd: 0,
        avg_duration_ms: 1900,
        children: [
          {
            key: 'chat',
            label: 'chat · qwen3.6-35b-a3b',
            level: 'model',
            lane: 'local',
            turns: 282,
            input_tokens: 1_340_000,
            cached_input_tokens: 290_000,
            output_tokens: 196_000,
            total_tokens: 1_826_000,
            cost_usd: 0,
            avg_duration_ms: 2900,
            children: [
              {
                key: 'session:principal-chat',
                label: 'session:principal-chat',
                level: 'agent',
                lane: 'local',
                turns: 194,
                input_tokens: 920_000,
                cached_input_tokens: 210_000,
                output_tokens: 134_000,
                total_tokens: 1_264_000,
                cost_usd: 0,
                avg_duration_ms: 2600,
                children: [],
              },
            ],
          },
        ],
      },
    ],
    ...overrides,
  };
}

function makeDedupAsk(overrides: Partial<AttentionItem> = {}): AttentionItem {
  return {
    id: 'AK-01950000-0000-7000-8000-00000000dedu',
    short_id: 'AK-dedu',
    kind: 'ask',
    urgency: 'normal',
    title: 'Possible duplicate idea detected',
    summary: 'Two open ideas describe the same feature.',
    source: 'board:dedup',
    status: 'open',
    risk: 'normal',
    created_at: '2026-12-24T12:00:00Z',
    expires_at: null,
    tool_call_id: null,
    parent_tool_call_id: null,
    plan_file_path: null,
    options: ['Approve Merge', 'Dismiss'],
    allow_multiple: false,
    free_text: false,
    metadata: {
      source_id: 'WK-00000000-0000-7000-8000-00000000aaa1',
      target_id: 'WK-00000000-0000-7000-8000-00000000bbb2',
      similarity: 0.91,
      reason: 'Both proposals request collapsible Work Board columns persisted in localStorage.',
      lane: 'ideas',
      confidence: 'high',
    },
    ...overrides,
  };
}

describe('Phase 19/21 routing & BottomDock 4-view constraint', () => {
  test('#/bio deep-links cleanly to PIM Bio-Feedback half without adding top-level nav views', () => {
    expect(ROUTE_VIEWS).toEqual(['chat', 'board', 'pim', 'sessions', 'host']);
    const bioRoute = parseHashRoute('#/bio');
    expect(bioRoute.view).toBe('pim');
    expect(bioRoute.params.get('tab')).toBe('bio');

    const pimBioParam = parseHashRoute('#/pim?tab=bio');
    expect(pimBioParam.view).toBe('pim');
    expect(pimBioParam.params.get('tab')).toBe('bio');

    expect(buildPimTabHash('agenda')).toBe('#/pim');
    expect(buildPimTabHash('bio')).toBe('#/bio');
  });

  test('BottomDock keeps exactly 5 M22 spatial rows (Sess, Chat, Board, PIM, Host)', async () => {
    ensureSvelteTestPlugin();
    const { default: BottomDock } = await import('../src/components/BottomDock.svelte');
    const { body } = render(BottomDock, {});
    const navMatch = body.match(/<nav[^>]*aria-label="Primary spatial rows"[^>]*>([\s\S]*?)<\/nav>/i);
    expect(navMatch).not.toBeNull();
    const navHtml = navMatch?.[1] ?? '';
    expect(navHtml).toContain('Sess');
    expect(navHtml).toContain('Chat');
    expect(navHtml).toContain('Board');
    expect(navHtml).toContain('PIM');
    expect(navHtml).toContain('Host');
    expect(navHtml).not.toContain('Attention');
    expect(navHtml).not.toContain('Bio-Feedback');
    expect(navHtml).not.toContain('href="#/bio"');
  });
});

describe('Phase 19 API client contracts', () => {
  beforeEach(() => {
    clearCsrfToken();
    setCsrfToken('csrf-phase19');
  });

  test('calls /ui/biofeedback, CSRF-protected POST /ui/biofeedback/checkin, and /ui/telemetry/summary', async () => {
    const calls: Array<{ method: string; url: string; csrf?: string }> = [];
    const mockFetch = (async (url: string | URL | Request, init?: RequestInit) => {
      const headers = (init?.headers ?? {}) as Record<string, string>;
      calls.push({
        method: String(init?.method ?? 'GET'),
        url: String(url),
        csrf: headers['X-CSRF-Token'],
      });
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as unknown as typeof fetch;

    await fetchBioFeedback({ fetchImpl: mockFetch, redirectOn401: false });
    await triggerBioFeedbackCheckin({ fetchImpl: mockFetch, redirectOn401: false });
    await fetchTelemetrySummary('24h', { fetchImpl: mockFetch, redirectOn401: false });
    await fetchTelemetrySummary('7d', { fetchImpl: mockFetch, redirectOn401: false });
    await fetchTelemetrySummary('30d', { fetchImpl: mockFetch, redirectOn401: false });

    expect(calls.map((c) => `${c.method} ${c.url}`)).toEqual([
      'GET /ui/biofeedback',
      'POST /ui/biofeedback/checkin',
      'GET /ui/telemetry/summary?range=24h',
      'GET /ui/telemetry/summary?range=7d',
      'GET /ui/telemetry/summary?range=30d',
    ]);
    expect(calls[0].csrf).toBeUndefined();
    expect(calls[1].csrf).toBe('csrf-phase19');
    expect(calls[2].csrf).toBeUndefined();
  });
});

describe('Phase 19 Bio-Feedback helpers & pure-English SSR rendering', () => {
  test('enforces English WellTrack 0-5 labels and canonical body_part titles', () => {
    expect(WELLTRACK_LEVEL_SCALE.map((o) => o.pillText)).toEqual([
      '0 Pain-Free',
      '1 Mild',
      '2 Uncomfortable',
      '3 Severe',
      '4 Horrible',
      '5 Excruciating',
    ]);
    expect(MIND_SCALE_VALUES).toEqual([-3, -2, -1, 1, 2, 3]);
    expect(resolvePainLevelLabel(0, 'Schmerz Frei')).toBe('Pain-Free');
    expect(resolvePainLevelLabel(1, 'Leicht')).toBe('Mild');
    expect(resolvePainLevelLabel(2, 'Unangenehm')).toBe('Uncomfortable');
    expect(resolvePainLevelLabel(3, 'Stark')).toBe('Severe');
    expect(resolvePainLevelLabel(4, 'Fürchterlich')).toBe('Horrible');
    expect(resolvePainLevelLabel(5, 'Vernichtend')).toBe('Excruciating');

    expect(resolveBodyPartLabel({ body_part: 'back_neck', label: 'HWS' })).toBe(
      'Neck (Back / Cervical Spine)',
    );
    expect(resolveBodyPartLabel({ body_part: 'back_lower_back_middle', label: 'LWS' })).toBe(
      'Lower Back (Middle / Lumbar Spine)',
    );
    expect(resolveBodyPartLabel({ body_part: 'front_left_shoulder', label: '' })).toBe(
      'Left Shoulder (Front)',
    );
    expect(
      resolveBodyPartLabel(
        { body_part: 'back_neck', label: 'HWS' },
        { back_neck: 'Gateway Cervical Neck Label' },
      ),
    ).toBe('Gateway Cervical Neck Label');
    expect(formatMindValue(2)).toBe('+2');
    expect(formatMindValue(-1)).toBe('-1');
    expect(formatMindValue(0)).toBe('—');
    expect(isMindDimensionStale({ stale: true, updated_at: null })).toBe(true);
    expect(
      isMindDimensionStale(
        { stale: false, updated_at: '2026-12-20T00:00:00Z' },
        Date.parse('2026-12-24T00:00:00Z'),
      ),
    ).toBe(true);
  });

  test('filters chronological history and computes peak region + summary chips', () => {
    const snap = makeBioSnapshot();
    expect(filterBioHistory(snap.history_14d, 'all')).toHaveLength(3);
    expect(filterBioHistory(snap.history_14d, 'mind')).toHaveLength(1);
    expect(filterBioHistory(snap.history_14d, 'body')).toHaveLength(1);
    expect(filterBioHistory(snap.history_14d, 'pain_free')).toHaveLength(1);

    expect(findPeakActiveRegion(snap.body_active_regions)?.body_part).toBe('back_neck');
    expect(formatHistoryChips(snap.history_14d[0]).map((c) => c.text)).toEqual([
      'SC +2',
      'E +1',
      'AU +2',
    ]);
    expect(formatHistoryChips(snap.history_14d[2]).map((c) => c.text)).toEqual(['0 · Pain-Free']);
  });

  test('PimView (#/bio) & BioFeedbackPanel render pure-English copy with zero German leakage and zero internal filenames', async () => {
    ensureSvelteTestPlugin();
    const { default: PimView } = await import('../src/components/PimView.svelte');
    const { body } = render(PimView, {
      props: {
        bioFocused: true,
        initialBioFeedback: makeBioSnapshot(),
      },
    });

    // Unified 50/50 Bio-Feedback with updated M22 14-day trend, 0-LLM ramp, and zero plumbing badges
    expect(body).toContain('14-Day Mind / Body / Weight Trend');
    expect(body).toContain('14-Day History');
    expect(body).toContain('+ Start Check-In (/bio)');
    expect(body).not.toContain('Super+Shift+Y');
    expect(body).not.toContain('Read-Only · Cookie-Only');
    expect(body).not.toContain('State.ts');
    expect(body).not.toContain('body-current.json');
    expect(body).not.toContain('log.jsonl');
    expect(body).not.toContain('body.jsonl');

    // Mind & Body content
    expect(body).toContain('1 · Mind State — ±3 Visual Ramp (Zero Excluded)');
    expect(body).toContain('2 · Body &amp; Pain Quick Selector (0–5)');
    expect(body).toContain('1 stale (>24h)');
    expect(body).toContain('9 / 14 Pain-Free');
    expect(body).toContain('2 Active Regions');
    expect(body).toContain('Neck (Back / Cervical Spine)');
    expect(body).toContain('Lower Back (Middle / Lumbar Spine)');

    // Active regions > 0 -> English 0-5 pain scale legend is visible
    for (const label of [
      '0 Pain-Free',
      '1 Mild',
      '2 Uncomfortable',
      '3 Severe',
      '4 Horrible',
      '5 Excruciating',
    ]) {
      expect(body).toContain(label);
    }

    // Strictly zero German pain/spine words leaked
    for (const forbidden of [
      'Schmerz Frei',
      'Schmerzfrei',
      'Leicht',
      'Unangenehm',
      'Stark',
      'Fürchterlich',
      'Vernichtend',
      'HWS',
      'BWS',
      'LWS',
    ]) {
      expect(body).not.toContain(forbidden);
    }
  });
});

describe('Phase 19 Sessions Total MyPAI Usage strip', () => {
  test('computes KPI percentages (incl. separate uncached+cached hit rate) and flattens collapsible hierarchy', () => {
    expect(formatCacheHitRate(3_120_000, 1_290_000)).toBe('41.3%');
    // Antigravity reports uncached input separately from cached_input_tokens -> never bogus 100%
    expect(formatCacheHitRate(23_638_030, 460_732_066)).toBe('95.1%');
    expect(formatCacheHitRate(0, 0)).toBe('0%');
    expect(formatSuccessRatePct(614, 609)).toBe('99.2%');
    expect(formatLocalRatioPct(0.84)).toBe('84%');
    expect(fmtCostUsd(0, 'gemini-4-neon-high', 'cloud')).toBe('plan');
    expect(fmtCostUsd(0, 'gemini-4-neon-high')).toBe('plan');
    expect(fmtCostUsd(0, 'llama.cpp/chat', 'local')).toBe('local');

    const summary = makeTelemetrySummary();
    const expanded = flattenTelemetryBuckets(summary.buckets, new Set());
    expect(expanded.map((r) => `${r.depth}:${r.bucket.key}`)).toEqual([
      '0:agy',
      '1:gemini-pro',
      '2:agy:interactive',
      '0:omp',
      '1:chat',
      '2:session:principal-chat',
    ]);

    const collapsedAgy = flattenTelemetryBuckets(summary.buckets, new Set(['agy']));
    expect(collapsedAgy.map((r) => `${r.depth}:${r.bucket.key}`)).toEqual([
      '0:agy',
      '0:omp',
      '1:chat',
      '2:session:principal-chat',
    ]);
  });

  test('deriveSessionsPillState maps 4-state status ball (green, orange, red, grey)', () => {
    const mk = (running: number, waiting: number) =>
      deriveSessionsPillState({
        agents: [
          { id: 'session:principal-chat', status: running > 0 ? 'running' : 'idle', busy: running > 0 },
          { id: 'session:lifeos-ops', status: 'idle', busy: false },
          { id: 'agy:2bfbcc6a', status: 'idle', busy: false },
          { id: 'pid:123', status: 'idle', busy: false },
        ],
        active_runs: {
          active_sessions: 4,
          busy_sessions: running,
          running_turns: running,
          active_board_cards: 0,
          total_running: running,
        },
        status_summary: {
          open_approvals: waiting,
          open_asks: 0,
        },
      } as unknown as Parameters<typeof deriveSessionsPillState>[0]);

    expect(mk(1, 0)).toEqual({ total: 4, running: 1, waiting: 0, tone: 'green', detail: '(1 running)' });
    expect(mk(1, 2)).toEqual({
      total: 4,
      running: 1,
      waiting: 2,
      tone: 'orange',
      detail: '(1 running, 2 waiting)',
    });
    expect(mk(0, 2)).toEqual({ total: 4, running: 0, waiting: 2, tone: 'red', detail: '(2 waiting)' });
    expect(mk(0, 0)).toEqual({ total: 4, running: 0, waiting: 0, tone: 'grey', detail: 'idle' });
  });

  test('SessionsUsageStrip defaults to closed and supports tri-state closed / top / all modes with cloud plan label', async () => {
    ensureSvelteTestPlugin();
    const { default: SessionsUsageStrip } = await import(
      '../src/components/SessionsUsageStrip.svelte'
    );
    const summary = makeTelemetrySummary();
    // Simulate cloud $0 Abo quota bucket -> must render 'plan', never 'local'
    summary.buckets[0] = { ...summary.buckets[0], cost_usd: 0 };

    // 1. Default mode = closed (table omitted, compact 1-line KPI strip)
    const closed = render(SessionsUsageStrip, {
      props: { summary, range: '7d' },
    }).body;
    expect(closed).toContain('Breakdown ▸');
    expect(closed).not.toContain('agy:interactive (bin/agy-hook)');
    expect(closed).toContain('41.3% cache');
    expect(closed).not.toContain('GET /ui/telemetry/summary');

    // 2. Top mode = harnesses open, subgroups closed
    const top = render(SessionsUsageStrip, {
      props: { summary, range: '7d', initialBreakdownMode: 'top' },
    }).body;
    expect(top).toContain('Harnesses ▾');
    expect(top).toContain('agy (Antigravity Cloud)');
    expect(top).toContain('omp (Local Inference)');
    expect(top).toContain('>plan<');
    expect(top).not.toContain('agy:interactive (bin/agy-hook)');

    // 3. All mode = all subgroups expanded
    const all = render(SessionsUsageStrip, {
      props: { summary, range: '7d', initialBreakdownMode: 'all' },
    }).body;
    expect(all).toContain('All ▾');
    expect(all).toContain('agy:interactive (bin/agy-hook)');
    expect(all).toContain('session:principal-chat');
    expect(all).toContain('>local<');
  });

  test('getUnifiedTurns deduplicates colliding call_ids so SessionsView never throws each_key_duplicate', () => {
    const turns = getUnifiedTurns({
      turns: [
        {
          call_id: 'rpc:principal-chat:1',
          source: 'session:principal-chat',
          caller_type: 'session',
          status: 'done',
          started_at: '2026-12-24T21:26:13.019643Z',
        },
        {
          call_id: 'rpc:principal-chat:1',
          source: 'session:principal-chat',
          caller_type: 'session',
          status: 'done',
          started_at: '2026-12-24T21:14:15.421216Z',
        },
        {
          call_id: 'CL-01a2a9f2-8516-77ef-adcb-bcf705bd36ee',
          source: 'session:principal-chat',
          caller_type: 'session',
          status: 'done',
          started_at: '2026-12-24T21:26:13.014819Z',
        },
      ],
    } as unknown as Parameters<typeof getUnifiedTurns>[0]);

    expect(turns.map((t) => t.call_id)).toEqual([
      'rpc:principal-chat:1',
      'CL-01a2a9f2-8516-77ef-adcb-bcf705bd36ee',
    ]);
  });
});

describe('Phase 19 advisory board:dedup merge UX', () => {
  test('parseBoardDedupMeta parses valid dedup asks and rejects invalid entries', () => {
    const parsed = parseBoardDedupMeta(makeDedupAsk());
    expect(parsed).toEqual({
      source_id: 'WK-00000000-0000-7000-8000-00000000aaa1',
      target_id: 'WK-00000000-0000-7000-8000-00000000bbb2',
      similarity: 0.91,
      reason: 'Both proposals request collapsible Work Board columns persisted in localStorage.',
      lane: 'ideas',
      confidence: 'high',
      source_title: null,
      target_title: null,
      source_scope: null,
      target_scope: null,
    });
    expect(formatSimilarityPct(0.91)).toBe('91%');

    expect(parseBoardDedupMeta(makeDedupAsk({ source: 'principal' }))).toBeNull();
    expect(parseBoardDedupMeta(makeDedupAsk({ metadata: { source_id: 'WK-1' } }))).toBeNull();
    expect(
      parseBoardDedupMeta(makeDedupAsk({ metadata: { source_id: 'WK-1', target_id: 'WK-1' } })),
    ).toBeNull();
  });

  test('BoardDedupCard SSR renders side-by-side comparison, Approve Merge, Dismiss, and 409 error', async () => {
    ensureSvelteTestPlugin();
    const { default: BoardDedupCard } = await import('../src/components/BoardDedupCard.svelte');
    const item = makeDedupAsk();
    const dedup = parseBoardDedupMeta(item)!;
    const srcCard = makeBoardCard({
      id: dedup.source_id,
      short_id: 'WK-aaa1',
      title: 'Collapse Kanban queues',
      privacy_scope: 'private_required',
    });
    const tgtCard = makeBoardCard({
      id: dedup.target_id,
      short_id: 'WK-bbb2',
      title: 'Independent column collapse/expand',
      privacy_scope: 'non_private',
    });

    const { body } = render(BoardDedupCard, {
      props: {
        item,
        dedup,
        sourceCard: srcCard,
        targetCard: tgtCard,
        errorMessage: 'HTTP 409: Cannot merge private_required card into non_private target',
      },
    });

    expect(body).toContain('Duplicate Merge Proposal');
    expect(body).toContain('91% match');
    expect(body).toContain('lane: ideas');
    expect(body).toContain('WK-aaa1');
    expect(body).toContain('WK-bbb2');
    expect(body).toContain('Collapse Kanban queues');
    expect(body).toContain('Independent column collapse/expand');
    expect(body).toContain('Privacy conflict detected');
    expect(body).toContain('HTTP 409: Cannot merge private_required card into non_private target');
    expect(body).toContain('Approve Merge');
    expect(body).toContain('Dismiss / Keep Both');
  });
});

describe('Phase 19 Work Board independent column collapse & persistence', () => {
  test('persists collapsed column IDs cleanly in storage and overrides non-empty & review columns', () => {
    const storage = new MemoryStorage();
    expect([...readCollapsedBoardColumns(storage)]).toEqual([]);

    let collapsed = toggleCollapsedBoardColumn(readCollapsedBoardColumns(storage), 'building');
    collapsed = toggleCollapsedBoardColumn(collapsed, 'review');
    writeCollapsedBoardColumns(collapsed, storage);

    expect(storage.getItem(BOARD_COLLAPSED_COLS_STORAGE_KEY)).toBe('["building","review"]');
    const reloaded = readCollapsedBoardColumns(storage);
    expect(reloaded.has('building')).toBe(true);
    expect(reloaded.has('review')).toBe(true);

    // Non-empty column and review column BOTH honor explicit user collapse
    expect(shouldCompactBoardColumn('building', 4, { collapsedCols: reloaded })).toBe(true);
    expect(shouldCompactBoardColumn('review', 2, { collapsedCols: reloaded })).toBe(true);
    expect(shouldCompactBoardColumn('backlog', 3, { collapsedCols: reloaded })).toBe(false);

    // Malformed storage fails closed to empty set
    storage.setItem(BOARD_COLLAPSED_COLS_STORAGE_KEY, '{broken-json');
    expect([...readCollapsedBoardColumns(storage)]).toEqual([]);
    storage.setItem(BOARD_COLLAPSED_COLS_STORAGE_KEY, '["nonexistent","shipped"]');
    expect([...readCollapsedBoardColumns(storage)]).toEqual(['shipped']);
  });

  test('BoardView SSR renders collapsible vertical pipeline groups and collapsed archive footer', async () => {
    ensureSvelteTestPlugin();
    const { default: BoardView } = await import('../src/components/BoardView.svelte');
    const cards = [
      makeBoardCard({ id: 'WK-1', short_id: 'WK-0001', status: 'backlog' }),
      makeBoardCard({ id: 'WK-2', short_id: 'WK-0002', status: 'building' }),
      makeBoardCard({ id: 'WK-3', short_id: 'WK-0003', status: 'building' }),
    ];

    const { body } = render(BoardView, {
      props: {
        initialCards: cards,
        initialCollapsedCols: ['in_flight'],
      },
    });

    expect(body).toContain('aria-label="Toggle In Flight group"');
    expect(body).toContain('aria-expanded="false"');
    expect(body).toContain('IN FLIGHT');
    expect(body).toContain('aria-label="Toggle Backlog group"');
    expect(body).toContain('aria-label="Toggle Needs You group"');
    expect(body).toContain('aria-expanded="true"');
    expect(body).toContain('data-testid="board-parked-toggle"');
    expect(body).toContain('data-testid="board-shipped-toggle"');
    expect(body).toContain('PARKED');
    expect(body).toContain('SHIPPED');
  });
});
