import { beforeEach, describe, expect, test } from 'bun:test';
import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { compile, compileModule, preprocess } from 'svelte/compiler';
import { render } from 'svelte/server';
import ts from 'typescript';
import { clearCsrfToken, setCsrfToken } from '../src/lib/api';
import { shouldShowPainScaleLegend } from '../src/lib/biofeedback';
import {
  defaultInspectorTabForCard,
  defaultStageRoutesForScope,
  formatCompactWip,
  groupCardsForPipeline,
} from '../src/lib/board';
import {
  extractSessionContextMeta,
  resolveFormalLifecycleState,
  resolveLivePayloadSteerability,
  resolveSessionAbortTarget,
  resolveSessionSteerability,
} from '../src/lib/telemetry';
import type {
  AgentSession,
  BioFeedbackUiSnapshotResponse,
  BoardCard,
  PimUiSnapshotResponse,
  SessionLiveRpcResponse,
} from '../src/lib/types';
import {
  abortLiveSession,
  buildGatewayChartInputs,
  buildGatewayDiffRows,
  buildRouterChartInputs,
  buildRouterDiffRows,
  computeDeltaPct,
  computeDeltaPp,
  computeStackedBarLayout,
  fetchWeeklyRollups,
  findYoYWeekKey,
  formatIsoWeekRange,
  formatIsoWeekShort,
  parseIsoWeekKey,
  resolveDefaultComparePair,
  type WeeklyGatewayBucket,
  type WeeklyRollupsResponse,
  type WeeklyRouterBucket,
} from '../src/lib/weekly';

let sveltePluginRegistered = false;
function ensureSvelteTestPlugin(): void {
  if (sveltePluginRegistered) return;
  sveltePluginRegistered = true;

  Bun.plugin({
    name: 'svelte5-ssr-phase21-views-loader',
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

function makeCard(overrides: Partial<BoardCard> = {}): BoardCard {
  const scope = overrides.privacy_scope ?? 'non_private';
  return {
    id: overrides.id ?? 'WK-00000000-0000-7000-8000-000000000001',
    short_id: overrides.short_id ?? 'WK-5081',
    idempotency_key: null,
    title: overrides.title ?? 'Automated post-upgrade smoke-test gate',
    description: overrides.description ?? 'Verify all services after upgrade.',
    source: overrides.source ?? 'principal',
    privacy_scope: scope,
    stage_routes: overrides.stage_routes ?? defaultStageRoutesForScope(scope),
    status: overrides.status ?? 'review',
    park_reason: null,
    resume_status: null,
    priority: overrides.priority ?? 10,
    risk_level: overrides.risk_level ?? 'low',
    repo_path: '/repo/mypai',
    plan_id: null,
    plan_short_id: null,
    plan_approved: true,
    needs_plan_approval: false,
    worktree_path: null,
    branch_name: null,
    base_commit_sha: 'fbc7944',
    build_commit_sha: '9a21e0c',
    latest_evidence_id: null,
    latest_evidence_short_id: null,
    approval_id: null,
    approval_short_id: null,
    active_dagu_run_id: null,
    active_dagu_dag: null,
    attempt_count: 1,
    revision_count: 0,
    revisions_json: [],
    last_error: null,
    metadata: {},
    created_at: '2026-12-27T08:00:00Z',
    updated_at: '2026-12-27T08:26:00Z',
    ...overrides,
  };
}

function makeGatewayWeek(
  iso_week: string,
  week_start: string,
  week_end: string,
  tokens: number,
  turns: number,
  apiEquiv: number,
  shipped = 4,
): WeeklyGatewayBucket {
  const localTok = Math.round(tokens * 0.65);
  const cloudTok = tokens - localTok;
  return {
    iso_week,
    week_start,
    week_end,
    timezone: 'Europe/Berlin',
    totals: {
      turns,
      done_turns: turns - 2,
      error_turns: 1,
      timeout_turns: 1,
      cancelled_turns: 0,
      input_tokens: Math.round(tokens * 0.85),
      cached_input_tokens: Math.round(tokens * 0.6),
      output_tokens: Math.round(tokens * 0.15),
      total_tokens: tokens,
      cache_hit_pct: 70.5,
      cost_usd: 0,
      api_equiv_usd: apiEquiv,
      total_duration_ms: turns * 2000,
      avg_duration_ms: 2000,
    },
    by_lane: [
      {
        key: 'local',
        label: 'local',
        lane: 'local',
        turns: Math.round(turns * 0.7),
        done_turns: Math.round(turns * 0.7),
        error_turns: 0,
        timeout_turns: 0,
        cancelled_turns: 0,
        input_tokens: Math.round(localTok * 0.85),
        cached_input_tokens: Math.round(localTok * 0.6),
        output_tokens: Math.round(localTok * 0.15),
        total_tokens: localTok,
        cache_hit_pct: 80,
        cost_usd: 0,
        api_equiv_usd: 0,
        total_duration_ms: 1000,
        avg_duration_ms: 1200,
      },
      {
        key: 'cloud',
        label: 'cloud',
        lane: 'cloud',
        turns: turns - Math.round(turns * 0.7),
        done_turns: turns - Math.round(turns * 0.7) - 2,
        error_turns: 1,
        timeout_turns: 1,
        cancelled_turns: 0,
        input_tokens: Math.round(cloudTok * 0.85),
        cached_input_tokens: Math.round(cloudTok * 0.55),
        output_tokens: Math.round(cloudTok * 0.15),
        total_tokens: cloudTok,
        cache_hit_pct: 74,
        cost_usd: 0,
        api_equiv_usd: apiEquiv,
        total_duration_ms: 2000,
        avg_duration_ms: 3500,
      },
    ],
    by_harness: [],
    by_model: [
      {
        key: 'qwen3.8-flash',
        label: 'qwen3.8-flash',
        lane: 'local',
        turns: Math.round(turns * 0.6),
        done_turns: Math.round(turns * 0.6),
        error_turns: 0,
        timeout_turns: 0,
        cancelled_turns: 0,
        input_tokens: Math.round(localTok * 0.85),
        cached_input_tokens: Math.round(localTok * 0.65),
        output_tokens: Math.round(localTok * 0.15),
        total_tokens: localTok,
        cache_hit_pct: 83.4,
        cost_usd: 0,
        api_equiv_usd: 0,
        total_duration_ms: 1000,
        avg_duration_ms: 1400,
      },
      {
        key: 'gemini-neon-high',
        label: 'gemini-neon-high',
        lane: 'cloud',
        turns: Math.round(turns * 0.4),
        done_turns: Math.round(turns * 0.4) - 2,
        error_turns: 1,
        timeout_turns: 1,
        cancelled_turns: 0,
        input_tokens: Math.round(cloudTok * 0.85),
        cached_input_tokens: Math.round(cloudTok * 0.55),
        output_tokens: Math.round(cloudTok * 0.15),
        total_tokens: cloudTok,
        cache_hit_pct: 74.2,
        cost_usd: 0,
        api_equiv_usd: apiEquiv,
        total_duration_ms: 2000,
        avg_duration_ms: 4200,
      },
    ],
    by_agent: [],
    activity: {
      approvals_created: 14,
      approvals_resolved: 14,
      asks_created: 28,
      asks_resolved: 28,
      informs_created: 19,
      board_cards_created: 7,
      board_cards_shipped: shipped,
      chat_turns_webui: 90,
      chat_turns_gnome_webview: 40,
      chat_turns_signal: 35,
      signal_messages_in: 30,
      signal_messages_out: 44,
    },
  };
}

function makeRouterWeek(
  iso_week: string,
  week_start: string,
  week_end: string,
  calls: number,
  tokens: number,
  status5xx: number,
  status499: number,
): WeeklyRouterBucket {
  return {
    iso_week,
    week_start,
    week_end,
    timezone: 'Europe/Berlin',
    totals: {
      calls,
      streaming_calls: Math.round(calls * 0.7),
      calls_post: calls,
      prompt_tokens: Math.round(tokens * 0.9),
      uncached_input_tokens: Math.round(tokens * 0.14),
      cached_tokens: Math.round(tokens * 0.76),
      cached_write_tokens: 0,
      completion_tokens: Math.round(tokens * 0.1),
      total_tokens: tokens,
      cache_hit_pct: 84.6,
      total_duration_s: 3600,
      median_tok_s: 68,
      p95_tok_s: 41,
      median_duration_s: 1.4,
      p95_duration_s: 6.2,
      total_errors: status5xx + status499,
      status_5xx: status5xx,
      status_504: status5xx,
      status_499: status499,
      status_4xx: status499,
      errors_by_status: { '504': status5xx, '499': status499 },
    },
    by_backend: [],
    by_model: [],
    by_service: [
      {
        key: 'chat',
        label: 'chat · qwen3.8-flash',
        calls,
        streaming_calls: calls,
        calls_post: calls,
        prompt_tokens: Math.round(tokens * 0.9),
        uncached_input_tokens: Math.round(tokens * 0.14),
        cached_tokens: Math.round(tokens * 0.76),
        cached_write_tokens: 0,
        completion_tokens: Math.round(tokens * 0.1),
        total_tokens: tokens,
        cache_hit_pct: 86,
        total_duration_s: 2100,
        median_tok_s: 68,
        p95_tok_s: 41,
        median_duration_s: 1.2,
        p95_duration_s: 4.5,
        total_errors: status5xx + status499,
        status_5xx: status5xx,
        status_504: status5xx,
        status_499: status499,
        status_4xx: status499,
        errors_by_status: { '504': status5xx, '499': status499 },
      },
    ],
  };
}

function makeWeeklyPayload(): WeeklyRollupsResponse {
  return {
    weeks_requested: 12,
    retention_weeks: 104,
    timezone: 'Europe/Berlin',
    gateway: [
      makeGatewayWeek('2025-W52', '2025-12-22', '2025-12-28', 12_000_000, 480, 18.0, 3),
      makeGatewayWeek('2026-W51', '2026-12-14', '2026-12-20', 16_100_000, 592, 20.5, 5),
      makeGatewayWeek('2026-W52', '2026-12-21', '2026-12-27', 18_400_000, 642, 24.1, 6),
    ],
    router: {
      available: true,
      weeks_requested: 12,
      retention_weeks: 104,
      timezone: 'Europe/Berlin',
      weeks: [
        makeRouterWeek('2025-W52', '2025-12-22', '2025-12-28', 3900, 9_800_000, 5, 10),
        makeRouterWeek('2026-W51', '2026-12-14', '2026-12-20', 5130, 12_100_000, 8, 22),
        makeRouterWeek('2026-W52', '2026-12-21', '2026-12-27', 4820, 11_200_000, 3, 16),
      ],
    },
  };
}

describe('Phase 21 weekly.ts ISO-week API, diff math & native SVG bar layout', () => {
  beforeEach(() => {
    clearCsrfToken();
    setCsrfToken('csrf-phase21');
  });

  test('fetchWeeklyRollups and abortLiveSession call canonical endpoints with CSRF on abort', async () => {
    const seen: Array<{ method: string; url: string; csrf?: string; body?: string }> = [];
    const mockFetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      const headers = (init?.headers ?? {}) as Record<string, string>;
      seen.push({
        method: String(init?.method ?? 'GET'),
        url: String(input),
        csrf: headers['X-CSRF-Token'],
        body: init?.body ? String(init.body) : undefined,
      });
      return new Response(JSON.stringify({ ok: true, target: 'session:lifeos-ops', aborted: true }), {
        status: 200,
      });
    }) as typeof fetch;

    await fetchWeeklyRollups(104, { fetchImpl: mockFetch, redirectOn401: false });
    const abortRes = await abortLiveSession('session:lifeos-ops', {
      fetchImpl: mockFetch,
      redirectOn401: false,
    });

    expect(seen[0]).toEqual({
      method: 'GET',
      url: '/ui/telemetry/weekly?weeks=104',
      csrf: undefined,
      body: undefined,
    });
    expect(seen[1].method).toBe('POST');
    expect(seen[1].url).toBe('/ui/sessions/abort');
    expect(seen[1].csrf).toBe('csrf-phase21');
    expect(JSON.parse(seen[1].body ?? '{}')).toEqual({ target: 'session:lifeos-ops' });
    expect(abortRes.aborted).toBe(true);
  });

  test('computes ISO-week parsing, YoY W-52 lookup, WoW deltas, and diff rows cleanly', () => {
    expect(parseIsoWeekKey('2026-W52')).toEqual({ year: 2026, week: 52 });
    expect(parseIsoWeekKey('invalid')).toBeNull();
    expect(formatIsoWeekShort('2026-W04')).toBe('W04');
    expect(formatIsoWeekRange('2026-12-21', '2026-12-27')).toBe('Dec 21–27');
    expect(formatIsoWeekRange('2026-11-30', '2026-12-06')).toBe('Nov 30–Dec 6');

    const payload = makeWeeklyPayload();
    expect(resolveDefaultComparePair(payload.gateway)).toEqual({
      weekA: '2026-W52',
      weekB: '2026-W51',
    });
    expect(findYoYWeekKey(payload.gateway, '2026-W52')).toBe('2025-W52');
    expect(findYoYWeekKey(payload.gateway, '2026-W51')).toBeNull();

    expect(computeDeltaPct(184, 161).label).toBe('+14.3%');
    expect(computeDeltaPct(100, 100).direction).toBe('flat');
    expect(computeDeltaPct(10, 0).label).toBe('+new');
    expect(computeDeltaPp(84.6, 82.5).label).toBe('+2.1pp');

    const gwRows = buildGatewayDiffRows(payload.gateway[2], payload.gateway[1], 'model');
    expect(gwRows).toHaveLength(2);
    expect(gwRows[0].label).toBe('qwen3.8-flash');
    expect(gwRows[0].delta.direction).toBe('up');

    const rtRows = buildRouterDiffRows(payload.router.weeks[2], payload.router.weeks[1], 'service');
    expect(rtRows).toHaveLength(1);
    expect(rtRows[0].status5xx).toBe(3);
    expect(rtRows[0].status499).toBe(16);
    expect(rtRows[0].delta.direction).toBe('down');
  });

  test('computeStackedBarLayout handles up to 104 ISO weeks cleanly with zero NaN and exact highlights', () => {
    const payload = makeWeeklyPayload();
    const gwLayout = computeStackedBarLayout(buildGatewayChartInputs(payload.gateway, 'tokens'), {
      weekA: '2026-W52',
      weekB: '2026-W51',
    });
    expect(gwLayout.bars).toHaveLength(3);
    expect(gwLayout.bars[2].isWeekA).toBe(true);
    expect(gwLayout.bars[1].isWeekB).toBe(true);
    for (const bar of gwLayout.bars) {
      expect(Number.isFinite(bar.x)).toBe(true);
      expect(bar.primaryHeight).toBeGreaterThanOrEqual(0);
      expect(bar.secondaryHeight).toBeGreaterThanOrEqual(0);
    }

    const rt104 = Array.from({ length: 104 }, (_, i) => ({
      isoWeek: `${2025 + Math.floor(i / 52)}-W${String((i % 52) + 1).padStart(2, '0')}`,
      primaryValue: 1000 + i * 25,
      secondaryValue: 5 + (i % 7),
      tooltip: `week ${i}`,
    }));
    const layout104 = computeStackedBarLayout(rt104, {
      weekA: rt104[103].isoWeek,
      weekB: rt104[51].isoWeek,
    });
    expect(layout104.bars).toHaveLength(104);
    expect(layout104.bars[103].isWeekA).toBe(true);
    expect(layout104.bars[51].isWeekB).toBe(true);
    expect(layout104.bars.every((b) => b.width >= 2 && Number.isFinite(b.totalY))).toBe(true);

    const rtInputs = buildRouterChartInputs(payload.router.weeks, 'speed');
    expect(rtInputs[2].primaryValue).toBe(68);
  });
});

describe('Phase 21 Work Board 50/50 grouping, inspector tabs & legacy deletions', () => {
  test('groups cards by urgency order and selects state-appropriate default inspector tabs', () => {
    const review = makeCard({ id: 'WK-1', status: 'review' });
    const plan = makeCard({
      id: 'WK-2',
      status: 'planned',
      plan_approved: false,
      needs_plan_approval: true,
    });
    const building = makeCard({ id: 'WK-3', status: 'building' });
    const backlog = makeCard({ id: 'WK-4', status: 'backlog' });
    const idea = makeCard({ id: 'WK-5', status: 'ideas' });
    const shipped = makeCard({ id: 'WK-6', status: 'shipped' });
    const parked = makeCard({ id: 'WK-7', status: 'parked', park_reason: 'someday' });

    const groups = groupCardsForPipeline([review, plan, building, backlog, idea, shipped, parked]);
    expect(groups.needs_you.map((c) => c.id)).toEqual(['WK-1', 'WK-2']);
    expect(groups.in_flight.map((c) => c.id)).toEqual(['WK-3']);
    expect(groups.backlog.map((c) => c.id)).toEqual(['WK-4']);
    expect(groups.ideas.map((c) => c.id)).toEqual(['WK-5']);
    expect(groups.shipped.map((c) => c.id)).toEqual(['WK-6']);
    expect(groups.parked.map((c) => c.id)).toEqual(['WK-7']);

    expect(defaultInspectorTabForCard(review)).toBe('diff');
    expect(defaultInspectorTabForCard(plan)).toBe('plan');
    expect(defaultInspectorTabForCard(building)).toBe('run');
    expect(defaultInspectorTabForCard(backlog)).toBe('overview');
    expect(
      formatCompactWip({
        local_planning: 1,
        local_planning_cap: 1,
        local_building: 0,
        local_building_cap: 1,
        cloud_planning: 1,
        cloud_planning_cap: 2,
        cloud_building: 1,
        cloud_building_cap: 2,
      }),
    ).toBe('L 1/2 · C 2/4');
  });

  test('BoardInspectorPane keeps Stage Timeline strictly in Tab 5 (never duplicated in Tab 3 Diff & Proofs) and hides rev 0 / shadow=off', async () => {
    ensureSvelteTestPlugin();
    const { default: BoardInspectorPane } = await import(
      '../src/components/BoardInspectorPane.svelte'
    );

    const card = makeCard({ revision_count: 0 });
    const detail = {
      card,
      evidence_packs: [
        {
          id: 'EP-1',
          short_id: 'EP-291a',
          card_id: card.id,
          card_short_id: card.short_id,
          attempt_no: 1,
          dagu_run_id: 'run-1',
          plan_id: 'PL-1',
          plan_short_id: 'PL-90a2',
          build_commit_sha: '9a21e0c',
          goal_status: 'pass' as const,
          test_status: 'pass' as const,
          artifact_dir: '/tmp/ep1',
          summary_json: {},
          ui_surface: null,
          validity_json: {
            verdict: 'approve' as const,
            confidence: 'high' as const,
            reasoning: 'All 14 smoke assertions pass cleanly.',
            checks: ['make all (0 err)'],
            model: 'review-judge',
            duration_ms: 3100,
            shadow_mode: false,
            auto_approved: false,
          },
          principal_outcome: null,
          principal_decided_at: null,
          created_at: '2026-12-27T08:26:00Z',
        },
      ],
      events: [
        {
          id: 10,
          card_id: card.id,
          actor: 'Principal',
          event_type: 'plan_approved',
          stage: 'plan',
          payload: {},
          created_at: '2026-12-27T08:12:00Z',
        },
      ],
    };

    const diffBody = render(BoardInspectorPane, {
      props: { card, detail, activeTab: 'diff' },
    }).body;
    expect(diffBody).toContain('AI ADVISORY · approve (high)');
    expect(diffBody).toContain('Open Full diff.html ↗');
    expect(diffBody).not.toContain('board-stage-timeline');
    expect(diffBody).not.toContain('rev 0');
    expect(diffBody).not.toContain('shadow=off');
    expect(diffBody).not.toContain('SHADOW');

    const routingBody = render(BoardInspectorPane, {
      props: { card, detail, activeTab: 'routing' },
    }).body;
    expect(routingBody).toContain('board-stage-timeline');
    expect(routingBody).toContain('plan_approved');
  });

  test('legacy BoardCardDetailModal, BoardRunLogModal, and SessionLiveModal are deleted', () => {
    const componentsDir = join(import.meta.dir, '..', 'src', 'components');
    expect(existsSync(join(componentsDir, 'BoardCardDetailModal.svelte'))).toBe(false);
    expect(existsSync(join(componentsDir, 'BoardRunLogModal.svelte'))).toBe(false);
    expect(existsSync(join(componentsDir, 'SessionLiveModal.svelte'))).toBe(false);
    expect(existsSync(join(componentsDir, 'BoardInspectorPane.svelte'))).toBe(true);
    expect(existsSync(join(componentsDir, 'SessionLivePane.svelte'))).toBe(true);
    expect(existsSync(join(componentsDir, 'WeeklyRollupsPanel.svelte'))).toBe(true);
  });
});

describe('Phase 21 Unified PIM & Bio-Feedback 50/50 Display Justification', () => {
  test('hides 0-5 pain legend when Today = 0 Pain-Free unless hovered/active, strips all internal filenames and zero-value clutter', async () => {
    ensureSvelteTestPlugin();
    expect(
      shouldShowPainScaleLegend({ activeRegions: [], painFreeToday: true, hoveredOrFocused: false }),
    ).toBe(false);
    expect(
      shouldShowPainScaleLegend({ activeRegions: [], painFreeToday: true, hoveredOrFocused: true }),
    ).toBe(true);
    expect(
      shouldShowPainScaleLegend({
        activeRegions: [
          { body_part: 'back_neck', label: 'Neck', level: 2, level_label: 'Uncomfortable', updated_at: null },
        ],
        painFreeToday: false,
      }),
    ).toBe(true);

    const { default: PimView } = await import('../src/components/PimView.svelte');
    const pim: PimUiSnapshotResponse = {
      configured: true,
      stale: false,
      generated_at: '2026-12-28T08:00:00Z',
      in_meeting: false,
      active_event: null,
      next_event: {
        title: 'Arch Sync',
        start: '2026-12-28T10:30:00Z',
        end: '2026-12-28T11:15:00Z',
        calendar: 'Work',
      },
      next_event_in_minutes: 18,
      calendar: {
        configured: true,
        today: [
          {
            title: 'Arch Sync',
            start: '2026-12-28T10:30:00Z',
            end: '2026-12-28T11:15:00Z',
            calendar: 'Work',
          },
        ],
        upcoming: [],
      },
      mail: {
        configured: true,
        unread_count: 0,
        envelopes: [
          { id: '1', subject: 'Read newsletter', from: 'news@example.com', date: '2026-12-28T07:00:00Z', unread: false },
        ],
      },
      contacts: { configured: true, count: 142 },
      errors: {},
    };
    const bio: BioFeedbackUiSnapshotResponse = {
      configured: true,
      available: true,
      day_start: '05:00',
      current_day: '2026-12-28',
      generated_at: '2026-12-28T08:30:00Z',
      last_mind_at: '2026-12-28T08:30:00Z',
      last_body_at: '2026-12-28T08:30:00Z',
      stale_dimensions_count: 0,
      mind_dimensions: [
        { key: 'energy', label: 'Energy', code: 'ENG', value: 2, updated_at: '2026-12-28T08:30:00Z', stale: false },
      ],
      latest_mind_note: null,
      body_active_regions: [],
      body_pain_free_today: true,
      body_pain_free_days_14d: 12,
      body_logged_days_14d: 13,
      history_14d: [
        {
          ts: '2026-12-28T08:30:00Z',
          day: '2026-12-28',
          kind: 'pain_free',
          summary: {},
          entries: [],
          note: 'Good sleep, zero stiffness.',
          source: 'morning-brief',
        },
      ],
      errors: {},
    };

    const { body } = render(PimView, {
      props: {
        wide: true,
        bioFocused: true,
        initialPim: pim,
        initialBioFeedback: bio,
      },
    });

    // Both halves render simultaneously on Wide
    expect(body).toContain('pim-left-pane');
    expect(body).toContain('bio-feedback-pane');
    expect(body).toContain('data-bio-focused="true"');
    expect(body).toContain('Discuss in Chat');
    expect(body).toContain('+ Start Check-In (/bio)');

    // Zero-value & §2.4 suppression checks
    expect(body).not.toContain('0 unread');
    expect(body).not.toContain('0 stale');
    expect(body).not.toContain('142 contacts');
    expect(body).not.toContain('welltrack-pain-legend');
    expect(body).not.toContain('State.ts');
    expect(body).not.toContain('body-current.json');
    expect(body).not.toContain('log.jsonl');
    expect(body).not.toContain('body.jsonl');
    expect(body).not.toContain('Read-Only · Cookie-Only');
    expect(body).not.toContain('Super+Shift+Y');
  });
});

describe('Phase 21 Sessions formal lifecycle, Watchdog, Live/Steer gating & Weekly 2y SSR', () => {
  test('honors server-computed lifecycle_state, steerable, steer_target, and abort gating', () => {
    const stalledAgent = {
      id: 'session:lifeos-ops',
      type: 'rpc',
      status: 'running',
      busy: true,
      lifecycle_state: 'stalled',
      stall_reason: 'turn_inactivity_timeout',
      steerable: true,
      steer_target: 'session:lifeos-ops',
      context_tokens: 14200,
      max_context_tokens: 32000,
    };
    expect(resolveFormalLifecycleState(stalledAgent)).toBe('stalled');
    expect(resolveSessionSteerability(stalledAgent)).toEqual({
      steerable: true,
      steerTarget: 'session:lifeos-ops',
    });
    expect(resolveSessionAbortTarget(stalledAgent)).toBe('session:lifeos-ops');
    expect(extractSessionContextMeta(stalledAgent)).toEqual({
      contextTokens: 14200,
      maxContextTokens: 32000,
    });

    const nonSteerableServer = {
      id: 'session:agy-ops',
      type: 'rpc',
      status: 'standby',
      lifecycle_state: 'standby',
      steerable: false,
      steer_target: null,
    };
    expect(resolveFormalLifecycleState(nonSteerableServer)).toBe('standby');
    expect(resolveSessionSteerability(nonSteerableServer)).toEqual({
      steerable: false,
      steerTarget: null,
    });
    expect(resolveSessionAbortTarget(nonSteerableServer)).toBeNull();

    expect(
      resolveLivePayloadSteerability('dagu', { steerable: true, steer_target: 'dagu:x' }),
    ).toEqual({ steerable: false, steerTarget: null });
    expect(
      resolveLivePayloadSteerability('rpc', { steerable: true, steer_target: 'session:lifeos-ops' }),
    ).toEqual({ steerable: true, steerTarget: 'session:lifeos-ops' });
    expect(
      resolveLivePayloadSteerability('rpc', { steerable: false, steer_target: null }),
    ).toEqual({ steerable: false, steerTarget: null });
  });

  test('SessionLivePane renders inline Steer+Abort bar ONLY for steerable RPC targets and Fullscreen 50/50 split', async () => {
    ensureSvelteTestPlugin();
    const { default: SessionLivePane } = await import('../src/components/SessionLivePane.svelte');

    const steerableRpc = {
      session_name: 'lifeos-ops',
      status: 'running',
      lifecycle_state: 'running',
      steerable: true,
      steer_target: 'session:lifeos-ops',
      tools: [{ id: 't1', name: 'local_pim.sync', status: 'done', duration_ms: 412 }],
      events: [],
      thinking_preview: 'Checking PIM sync.',
      read_only: true,
    } as unknown as SessionLiveRpcResponse;

    const steerableBody = render(SessionLivePane, {
      props: {
        target: { kind: 'rpc', sessionName: 'lifeos-ops', title: 'session:lifeos-ops' },
        fullscreen: true,
        initialRpc: steerableRpc,
      },
    }).body;
    expect(steerableBody).toContain('live-inline-steer-bar');
    expect(steerableBody).toContain('■ Abort');
    expect(steerableBody).toContain('Send ↵');
    expect(steerableBody).toContain('local_pim.sync');
    expect(steerableBody).not.toContain('live-readonly-badge');
    expect(steerableBody).not.toContain('POST /ui/sessions/steer');

    const daguBody = render(SessionLivePane, {
      props: {
        target: { kind: 'dagu', dagName: 'board-verify-cloud', runId: 'run-9a2' },
        initialDagu: {
          dag_name: 'board-verify-cloud',
          run_id: 'run-9a2',
          status: 'running',
          steps: [{ name: 'pytest', status: 'running', log_tail: 'running...' }],
          read_only: true,
        },
      },
    }).body;
    expect(daguBody).toContain('live-readonly-badge');
    expect(daguBody).not.toContain('live-inline-steer-bar');
    expect(daguBody).not.toContain('<input');
  });

  test('WeeklyRollupsPanel renders side-by-side Gateway & Local Router SVG charts and strictly real columns in Fullscreen', async () => {
    ensureSvelteTestPlugin();
    const { default: WeeklyRollupsPanel } = await import(
      '../src/components/WeeklyRollupsPanel.svelte'
    );
    const { body } = render(WeeklyRollupsPanel, {
      props: {
        fullscreen: true,
        initialData: makeWeeklyPayload(),
      },
    });

    expect(body).toContain('weekly-gateway-section');
    expect(body).toContain('weekly-router-section');
    expect(body).toContain('<svg');
    expect(body).toContain('YoY (W-52)');
    expect(body).toContain('104W (2y)');
    expect(body).toContain('Harness / Model');
    expect(body).toContain('Est. API $');
    expect(body).toContain('Service / Model');
    expect(body).toContain('5xx / 499');
    expect(body).toContain('Board / Asks');
    expect(body).toContain('qwen3.8-flash');
    expect(body).toContain('chat · qwen3.8-flash');
  });

  test('SessionsView renders STALLED Watchdog highlight with Live/Abort buttons and zero 960px overflow', async () => {
    ensureSvelteTestPlugin();
    const { default: SessionsView } = await import('../src/components/SessionsView.svelte');
    const stalled: AgentSession = {
      id: 'session:lifeos-ops',
      pid: 1234,
      source: 'session:lifeos-ops',
      type: 'rpc',
      llm: 'chat',
      created_at: '2026-12-28T08:00:00Z',
      title: 'session:lifeos-ops',
      session_id: 'lifeos-ops',
      session_title: 'session:lifeos-ops',
      status: 'running',
      busy: true,
      cwd: null,
      owner: 'gateway',
      peers_role: 'peer',
      approver: null,
      turn_count: 12,
      idle_remaining_s: null,
      start: '2026-12-28T08:00:00Z',
      ...({
        lifecycle_state: 'stalled',
        stall_reason: 'turn_inactivity_timeout',
        steerable: true,
        steer_target: 'session:lifeos-ops',
        context_tokens: 14200,
        max_context_tokens: 32000,
      } as Record<string, unknown>),
    };

    const { body } = render(SessionsView, {
      props: {
        initialAgents: [stalled],
        initialTurns: [],
      },
    });
    expect(body).toContain('data-lifecycle-state="stalled"');
    expect(body).toContain('1 stalled');
    expect(body).toContain('turn_inactivity_timeout');
    expect(body).toContain('14.2k/32k');
    expect(body).toContain('aria-label="Live view session:lifeos-ops"');
    expect(body).toContain('aria-label="Abort session:lifeos-ops"');
    expect(body).not.toContain('min-w-[960px]');
    expect(body).not.toContain('Hook Parentage Linked');
    expect(body).not.toContain('Durable PG');
  });
});
