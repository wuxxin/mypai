import { beforeEach, describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { compile, compileModule, preprocess } from 'svelte/compiler';
import { render } from 'svelte/server';
import ts from 'typescript';
import {
  ApiError,
  clearCsrfToken,
  fetchBoardCardArtifact,
  fetchBoardCardArtifacts,
  fetchBoardCardPlan,
  fetchBoardCardRun,
  mergeBoardCard,
  patchBoardCard,
  setCsrfToken,
} from '../src/lib/api';
import {
  defaultStageRoutesForScope,
  formatArtifactSize,
  formatPlanJson,
  formatTimelineRow,
  getCardFailureBadge,
  getEligibleMergeTargets,
  isDiffHtmlArtifact,
  isPlanStageStatus,
  isSafeExternalUrl,
  resolveMergeLane,
} from '../src/lib/board';
import type { BoardCard, BoardCardDetailResponse, BoardRunResponse } from '../src/lib/types';

let sveltePluginRegistered = false;
function ensureSvelteTestPlugin(): void {
  if (sveltePluginRegistered) return;
  sveltePluginRegistered = true;

  Bun.plugin({
    name: 'svelte5-ssr-board-test-loader',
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
  const scope = overrides.privacy_scope ?? 'private_required';
  return {
    id: 'WK-00000000-0000-7000-8000-000000000001',
    short_id: 'WK-0001',
    idempotency_key: null,
    title: 'Sample Board Card',
    description: 'Implement feature cleanly.',
    source: 'principal',
    privacy_scope: scope,
    stage_routes: overrides.stage_routes ?? defaultStageRoutesForScope(scope),
    status: 'ideas',
    park_reason: null,
    resume_status: null,
    priority: 100,
    risk_level: 'low',
    repo_path: '/repo/mypai',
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
    infra_retry_count: 0,
    backoff_until: null,
    stage_started_at: null,
    dagu_pipeline_run_id: null,
    dagu_hitl_step: null,
    dagu_hitl_attempt_id: null,
    merged_from_ids: [],
    revision_count: 0,
    revisions_json: [],
    last_error: null,
    error_class: null,
    error_detail: '',
    metadata: {},
    created_at: '2026-12-24T12:00:00Z',
    updated_at: '2026-12-24T12:05:00Z',
    ...overrides,
  };
}

describe('Phase 17 board API client & route contracts', () => {
  beforeEach(() => {
    clearCsrfToken();
    setCsrfToken('csrf-board-test');
  });

  test('calls canonical plan, artifacts, artifact content, run, patch, and merge endpoints', async () => {
    const calls: Array<{ url: string; method: string; body?: string; csrf?: string }> = [];
    const mockFetch = (async (url: string | URL | Request, init?: RequestInit) => {
      const headers = (init?.headers ?? {}) as Record<string, string>;
      calls.push({
        url: String(url),
        method: String(init?.method ?? 'GET'),
        body: init?.body ? String(init.body) : undefined,
        csrf: headers['X-CSRF-Token'],
      });
      return new Response(
        JSON.stringify({ ok: true, artifacts: [], steps: [], card: makeCard() }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    }) as unknown as typeof fetch;

    await patchBoardCard(
      'WK-1',
      {
        title: 'Updated title',
        description: 'Updated description',
        repo_path: '/repo/x',
        priority: 42,
        risk_level: 'high',
      },
      { fetchImpl: mockFetch, redirectOn401: false },
    );
    await fetchBoardCardPlan('WK-1', { fetchImpl: mockFetch, redirectOn401: false });
    await fetchBoardCardArtifacts('WK-1', { fetchImpl: mockFetch, redirectOn401: false });
    await fetchBoardCardArtifact('WK-1', 'lifeos-review-prove.txt', {
      fetchImpl: mockFetch,
      redirectOn401: false,
    });
    await fetchBoardCardRun('WK-1', { fetchImpl: mockFetch, redirectOn401: false });
    await mergeBoardCard('WK-TARGET', 'WK-SOURCE', {
      fetchImpl: mockFetch,
      redirectOn401: false,
    });

    expect(calls.map((c) => `${c.method} ${c.url}`)).toEqual([
      'PATCH /ui/board/cards/WK-1',
      'GET /ui/board/cards/WK-1/plan',
      'GET /ui/board/cards/WK-1/artifacts',
      'GET /ui/board/cards/WK-1/artifacts/lifeos-review-prove.txt',
      'GET /ui/board/cards/WK-1/run',
      'POST /ui/board/cards/WK-TARGET/merge',
    ]);

    expect(JSON.parse(calls[0].body ?? '{}')).toEqual({
      title: 'Updated title',
      description: 'Updated description',
      repo_path: '/repo/x',
      priority: 42,
      risk_level: 'high',
    });
    expect(calls[0].csrf).toBe('csrf-board-test');
    expect(JSON.parse(calls[5].body ?? '{}')).toEqual({ source_id: 'WK-SOURCE' });
    expect(calls[5].csrf).toBe('csrf-board-test');
    expect(calls[4].csrf).toBeUndefined();
  });

  test('mergeBoardCard surfaces HTTP 409 conflict cleanly as ApiError', async () => {
    const mockFetch = (async () =>
      new Response(
        JSON.stringify({
          ok: false,
          error: 'Cannot merge private_required card into non_private target',
        }),
        { status: 409, headers: { 'Content-Type': 'application/json' } },
      )) as unknown as typeof fetch;

    try {
      await mergeBoardCard('WK-PUBLIC', 'WK-PRIVATE', {
        fetchImpl: mockFetch,
        redirectOn401: false,
      });
      expect.unreachable('Expected 409 ApiError');
    } catch (err) {
      expect(err).toBeInstanceOf(ApiError);
      expect((err as ApiError).status).toBe(409);
      expect((err as ApiError).message).toContain('private_required');
    }
  });

  test('no deprecated board /routing endpoint alias remains in web/src', () => {
    const srcRoot = join(import.meta.dir, '..', 'src');
    const apiSrc = readFileSync(join(srcRoot, 'lib', 'api.ts'), 'utf8');
    const inspectorSrc = readFileSync(
      join(srcRoot, 'components', 'BoardInspectorPane.svelte'),
      'utf8',
    );
    expect(apiSrc).not.toMatch(/\/board\/cards\/[^'"`]*\/routing/);
    expect(inspectorSrc).not.toContain('/routing');
    expect(apiSrc).toContain('/privacy-scope');
    expect(apiSrc).toContain('/ui/presence/routing');
  });
});

describe('Phase 17 board helpers (failure badges, timeline, artifacts, same-lane merge)', () => {
  const nowMs = Date.parse('2026-12-24T12:10:00Z');

  test('getCardFailureBadge handles healthy cards, all error classes, infra retries, and backoff', () => {
    expect(getCardFailureBadge(makeCard(), { nowMs })).toBeNull();

    const infraBadge = getCardFailureBadge(
      makeCard({
        error_class: 'infra_unavailable',
        error_detail: 'runner unavailable: headless-agy probe failed (sandbox socket unreachable)',
        attempt_count: 1,
        infra_retry_count: 2,
        backoff_until: '2026-12-24T12:13:00Z',
      }),
      { nowMs, snippetChars: 48 },
    );
    expect(infraBadge?.label).toBe('infra_unavailable');
    expect(infraBadge?.tone).toBe('amber');
    expect(infraBadge?.attemptText).toBe('1/3');
    expect(infraBadge?.retryText).toBe('infra 2/3');
    expect(infraBadge?.backoffText).toBe('backoff in 3m');
    expect(infraBadge?.snippet).toContain('runner unavailable');

    const verifyBadge = getCardFailureBadge(
      makeCard({ error_class: 'verify_error', attempt_count: 2, error_detail: 'pytest failed' }),
      { nowMs },
    );
    expect(verifyBadge?.tone).toBe('violet');
    expect(verifyBadge?.attemptText).toBe('2/3');

    const policyBadge = getCardFailureBadge(
      makeCard({ error_class: 'policy_violation', error_detail: 'forbidden path' }),
      { nowMs },
    );
    expect(policyBadge?.tone).toBe('rose');
  });

  test('resolveMergeLane and getEligibleMergeTargets enforce same-lane, idle-run, and privacy conflict rules', () => {
    const srcPrivateIdea = makeCard({
      id: 'WK-SRC',
      short_id: 'WK-0001',
      status: 'ideas',
      privacy_scope: 'private_required',
    });
    const okPrivateIdea = makeCard({
      id: 'WK-OK',
      short_id: 'WK-0002',
      status: 'ideas',
      privacy_scope: 'private_required',
      priority: 50,
    });
    const conflictPublicIdea = makeCard({
      id: 'WK-PUB',
      short_id: 'WK-0003',
      status: 'ideas',
      privacy_scope: 'non_private',
      priority: 10,
    });
    const busyIdea = makeCard({
      id: 'WK-BUSY',
      short_id: 'WK-0004',
      status: 'ideas',
      active_dagu_run_id: 'wb-123',
    });
    const otherLane = makeCard({
      id: 'WK-PARK',
      short_id: 'WK-0005',
      status: 'parked',
      park_reason: 'someday',
    });

    expect(resolveMergeLane(srcPrivateIdea)).toBe('ideas');
    expect(resolveMergeLane(otherLane)).toBe('someday');
    expect(resolveMergeLane(makeCard({ status: 'parked', park_reason: 'blocked' }))).toBe('blocked');
    expect(resolveMergeLane(makeCard({ status: 'building' }))).toBeNull();

    const targets = getEligibleMergeTargets(srcPrivateIdea, [
      srcPrivateIdea,
      conflictPublicIdea,
      okPrivateIdea,
      busyIdea,
      otherLane,
    ]);
    expect(targets.map((t) => t.card.id)).toEqual(['WK-OK', 'WK-PUB']);
    expect(targets[0].privacyConflict).toBe(false);
    expect(targets[1].privacyConflict).toBe(true);
    expect(targets[1].conflictReason).toContain('409');

    // Source with active run cannot merge
    expect(
      getEligibleMergeTargets(makeCard({ status: 'ideas', active_dagu_run_id: 'wb-run' }), [
        okPrivateIdea,
      ]),
    ).toEqual([]);
  });

  test('timeline, plan, artifact, and URL helpers format safely', () => {
    const row = formatTimelineRow(
      {
        id: 7,
        actor: 'dispatcher',
        stage: 'verify',
        event_type: 'stage_failed',
        error_class: 'verify_error',
        created_at: '2026-12-24T12:08:00Z',
      },
      nowMs,
    );
    expect(row).toEqual({
      id: 7,
      actor: 'dispatcher',
      stage: 'verify',
      eventType: 'stage_failed',
      errorClass: 'verify_error',
      relativeTime: '2m ago',
    });

    expect(isPlanStageStatus('needs_plan_approval')).toBe(true);
    expect(isPlanStageStatus('planned')).toBe(true);
    expect(isPlanStageStatus('review')).toBe(false);
    expect(formatArtifactSize(512)).toBe('512 B');
    expect(formatArtifactSize(2048)).toBe('2 KiB');
    expect(isDiffHtmlArtifact('diff.html')).toBe(true);
    expect(isDiffHtmlArtifact('pack-1/diff.html')).toBe(true);
    expect(isDiffHtmlArtifact('lifeos-review-prove.txt')).toBe(false);
    expect(formatPlanJson({ goal: 'ship' })).toContain('"goal": "ship"');
    expect(isSafeExternalUrl('http://127.0.0.1:22080/dagu/runs/1')).toBe(true);
    expect(isSafeExternalUrl('/dagu/runs/1')).toBe(true);
    expect(isSafeExternalUrl('javascript:alert(1)')).toBe(false);
  });
});

describe('Phase 17 Svelte 5 SSR component verification', () => {
  test('BoardInspectorPane Run Log tab is strictly read-only for Dagu and renders tails + safe Dagu link', async () => {
    ensureSvelteTestPlugin();
    const { default: BoardInspectorPane } = await import(
      '../src/components/BoardInspectorPane.svelte'
    );

    const card = makeCard({ id: 'WK-1', short_id: 'WK-0001', title: 'Fix pipeline', status: 'shipped' });
    const sampleRun: BoardRunResponse = {
      dag_name: 'work-board-pipeline',
      run_id: 'wb-0194-run',
      status: 'running',
      started_at: '2026-12-24T12:00:00Z',
      finished_at: null,
      dagu_url: 'http://127.0.0.1:22080/dagu/dag-runs/work-board-pipeline/wb-0194-run',
      steps: [
        {
          name: 'build',
          status: 'failed',
          started_at: '2026-12-24T12:01:00Z',
          finished_at: '2026-12-24T12:03:00Z',
          exit_code: 1,
          stdout_tail: 'running tests...',
          stderr_tail: 'AssertionError: expected ok',
        },
      ],
    };

    const { body } = render(BoardInspectorPane, {
      props: {
        card,
        detail: { card, evidence_packs: [], events: [] },
        activeTab: 'run',
        initialRun: sampleRun,
      },
    });

    expect(body).toContain('Pipeline Run Log');
    expect(body).toContain('work-board-pipeline');
    expect(body).toContain('wb-0194-run');
    expect(body).toContain('running tests...');
    expect(body).toContain('AssertionError: expected ok');
    expect(body).toContain('Open in Dagu');

    // Unsafe javascript: URL is suppressed
    const unsafeRender = render(BoardInspectorPane, {
      props: {
        card,
        detail: { card, evidence_packs: [], events: [] },
        activeTab: 'run',
        initialRun: { ...sampleRun, dagu_url: 'javascript:alert(1)' },
      },
    });
    expect(unsafeRender.body).not.toContain('javascript:alert');
    expect(unsafeRender.body).not.toContain('Open in Dagu');
  });

  test('BoardInspectorPane Plan tab renders structured PL-* plan JSON (replacing retired PlanPreviewModal)', async () => {
    ensureSvelteTestPlugin();
    const { default: BoardInspectorPane } = await import(
      '../src/components/BoardInspectorPane.svelte'
    );
    const card = makeCard({
      id: 'WK-1',
      short_id: 'WK-0001',
      title: 'Refactor board reliability',
      status: 'needs_plan_approval',
    });

    const { body } = render(BoardInspectorPane, {
      props: {
        card,
        detail: { card, evidence_packs: [], events: [] },
        activeTab: 'plan',
        initialPlan: {
          plan_id: 'PL-00000000-0000-7000-8000-0000000000aa',
          plan_short_id: 'PL-00aa',
          plan_path: 'plans/PL-00aa.json',
          plan_summary: 'Refactor board reliability cleanly.',
          plan: { steps: ['plan', 'build', 'verify'] },
        },
      },
    });

    expect(body).toContain('PL-00aa');
    expect(body).toContain('Refactor board reliability cleanly.');
    expect(body).toContain('"steps"');
  });

  test('BoardInspectorPane renders failure badge, inline edit form, plan/artifacts, compact timeline, merge picker, and 409 alert across tabs', async () => {
    ensureSvelteTestPlugin();
    const { default: BoardInspectorPane } = await import(
      '../src/components/BoardInspectorPane.svelte'
    );

    const card = makeCard({
      id: 'WK-SRC',
      short_id: 'WK-0001',
      title: 'Blocked private task',
      status: 'parked',
      park_reason: 'blocked',
      privacy_scope: 'private_required',
      error_class: 'infra_unavailable',
      error_detail: 'headless-agy probe failed',
      attempt_count: 1,
      infra_retry_count: 2,
      backoff_until: '2026-12-24T12:15:00Z',
      plan_id: 'PL-1234',
      plan_short_id: 'PL-1234',
      dagu_pipeline_run_id: 'wb-pipeline-99',
      merged_from_ids: ['WK-OLD'],
    });
    const okTarget = makeCard({
      id: 'WK-OK',
      short_id: 'WK-0002',
      title: 'Target blocked private',
      status: 'parked',
      park_reason: 'blocked',
      privacy_scope: 'private_required',
    });
    const conflictTarget = makeCard({
      id: 'WK-PUB',
      short_id: 'WK-0003',
      title: 'Target blocked public',
      status: 'parked',
      park_reason: 'blocked',
      privacy_scope: 'non_private',
    });

    const detail: BoardCardDetailResponse = {
      card,
      evidence_packs: [],
      events: [
        {
          id: 1,
          card_id: card.id,
          actor: 'dispatcher',
          event_type: 'stage_failed',
          stage: 'build',
          error_class: 'infra_unavailable',
          payload: {},
          created_at: '2026-12-24T12:04:00Z',
        },
      ],
    };

    // Tab 1: Overview (failure badge, inline edit, merge picker + 409 alert)
    const overviewBody = render(BoardInspectorPane, {
      props: {
        card,
        detail,
        allCards: [card, okTarget, conflictTarget],
        activeTab: 'overview',
        initialEditingCard: true,
        initialMergeError: 'Merge conflict (HTTP 409): privacy downgrade blocked',
      },
    }).body;
    expect(overviewBody).toContain('infra_unavailable');
    expect(overviewBody).toContain('attempt 1/3');
    expect(overviewBody).toContain('infra 2/3');
    expect(overviewBody).toContain('headless-agy probe failed');
    expect(overviewBody).toContain('merged from: WK-OLD');
    expect(overviewBody).toContain('aria-label="Edit card title"');
    expect(overviewBody).toContain('aria-label="Edit card description"');
    expect(overviewBody).toContain('aria-label="Edit repo path"');
    expect(overviewBody).toContain('aria-label="Edit priority"');
    expect(overviewBody).toContain('aria-label="Edit risk level"');
    expect(overviewBody).toContain('Merge into…');
    expect(overviewBody).toContain('WK-0002');
    expect(overviewBody).toContain('[409 privacy conflict]');
    expect(overviewBody).toContain('Merge conflict (HTTP 409): privacy downgrade blocked');

    // Tab 2: Plan
    const planBody = render(BoardInspectorPane, {
      props: {
        card,
        detail,
        activeTab: 'plan',
        initialPlan: {
          plan_id: 'PL-1234',
          plan_short_id: 'PL-1234',
          plan_path: 'plans/PL-1234.json',
          plan_summary: 'Retry with probe',
          plan: { steps: ['probe', 'build'] },
        },
      },
    }).body;
    expect(planBody).toContain('PL-1234');
    expect(planBody).toContain('Retry with probe');

    // Tab 3: Diff & Proofs (artifacts)
    const diffBody = render(BoardInspectorPane, {
      props: {
        card,
        detail,
        activeTab: 'diff',
        initialArtifacts: [
          { name: 'lifeos-review-prove.txt', kind: 'log', size_bytes: 1200 },
          { name: 'diff.html', kind: 'diff', size_bytes: 4096 },
        ],
        initialArtifactContent: {
          name: 'lifeos-review-prove.txt',
          kind: 'log',
          content: 'prove output ok',
          content_type: 'text/plain',
        },
      },
    }).body;
    expect(diffBody).toContain('lifeos-review-prove.txt');
    expect(diffBody).toContain('prove output ok');

    // Tab 5: Routing & History (stage timeline lives here per §2.4)
    const routingBody = render(BoardInspectorPane, {
      props: {
        card,
        detail,
        activeTab: 'routing',
      },
    }).body;
    expect(routingBody).toContain('dispatcher');
    expect(routingBody).toContain('build');
    expect(routingBody).toContain('stage_failed');
  });

  test('BoardInspectorPane routes diff.html artifacts to boardEvidenceDiffUrl iframe and falls back to pre text when unmatched', async () => {
    ensureSvelteTestPlugin();
    const { default: BoardInspectorPane } = await import(
      '../src/components/BoardInspectorPane.svelte'
    );

    const card = makeCard({ id: 'WK-DIFF', short_id: 'WK-0010', title: 'Diff artifact check' });
    const pack2 = {
      id: 'EP-2',
      short_id: 'EP-0002',
      card_id: card.id,
      card_short_id: card.short_id,
      attempt_no: 2,
      dagu_run_id: 'run-2',
      plan_id: 'PL-1',
      plan_short_id: 'PL-0001',
      build_commit_sha: 'abc1234',
      goal_status: 'pass' as const,
      test_status: 'pass' as const,
      artifact_dir: '/work/WK-DIFF/evidence/2',
      summary_json: {},
      ui_surface: null,
      validity_json: null,
      principal_outcome: null,
      principal_decided_at: null,
      created_at: '2026-12-24T12:00:00Z',
    };

    const matched = render(BoardInspectorPane, {
      props: {
        card,
        detail: { card, evidence_packs: [pack2], events: [] },
        allCards: [card],
        activeTab: 'diff',
        initialArtifacts: [{ name: 'evidence/2/diff.html', kind: 'diff', size_bytes: 2048 }],
        initialSelectedArtifactName: 'evidence/2/diff.html',
      },
    });
    expect(matched.body).toContain('sandbox="allow-scripts"');
    expect(matched.body).toContain('src="/ui/board/cards/WK-DIFF/evidence/EP-2/diff.html"');
    expect(matched.body).toContain('href="/ui/board/cards/WK-DIFF/evidence/EP-2/diff.html"');
    expect(matched.body).not.toContain('/artifacts/evidence%2F2%2Fdiff.html');

    const bareMatched = render(BoardInspectorPane, {
      props: {
        card,
        detail: { card, evidence_packs: [pack2], events: [] },
        allCards: [card],
        activeTab: 'diff',
        initialArtifacts: [{ name: 'diff.html', kind: 'diff', size_bytes: 2048 }],
        initialSelectedArtifactName: 'diff.html',
      },
    });
    expect(bareMatched.body).toContain('src="/ui/board/cards/WK-DIFF/evidence/EP-2/diff.html"');
    expect(bareMatched.body).not.toContain('src="/ui/board/cards/WK-DIFF/artifacts/diff.html"');

    // Unmatched evidence/99/diff.html -> NO artifact iframe, safely renders fetched text in <pre>
    const unmatched = render(BoardInspectorPane, {
      props: {
        card,
        detail: { card, evidence_packs: [], events: [] },
        allCards: [card],
        activeTab: 'diff',
        initialArtifacts: [{ name: 'evidence/99/diff.html', kind: 'diff', size_bytes: 512 }],
        initialSelectedArtifactName: 'evidence/99/diff.html',
        initialArtifactContent: {
          name: 'evidence/99/diff.html',
          kind: 'diff',
          content: '<html>unmatched diff preview</html>',
          content_type: 'text/html',
        },
      },
    });
    expect(unmatched.body).not.toContain('<iframe');
    expect(unmatched.body).toContain('<pre');
    expect(unmatched.body).toContain('&lt;html>unmatched diff preview&lt;/html>');

    // Guardrail: source must never pass boardCardArtifactUrl into an iframe src
    const inspectorSrc = readFileSync(
      join(import.meta.dir, '..', 'src', 'components', 'BoardInspectorPane.svelte'),
      'utf8',
    );
    expect(inspectorSrc).not.toMatch(/<iframe[^>]*boardCardArtifactUrl/);
  });

  test('BoardInspectorPane removes flat Decision note input and uses clustered modal action triggers', async () => {
    ensureSvelteTestPlugin();
    const { default: BoardInspectorPane } = await import(
      '../src/components/BoardInspectorPane.svelte'
    );

    const card = makeCard({
      status: 'planned',
      plan_approved: false,
      needs_plan_approval: true,
    });
    const { body } = render(BoardInspectorPane, {
      props: {
        card,
        detail: { card, evidence_packs: [], events: [] },
        allCards: [card],
      },
    });

    // Mandatory M22 legacy deletion: zero flat Decision note text input
    expect(body).not.toContain('aria-label="Decision note"');
    expect(body).not.toContain('Skip replan (go straight to Build)');
    // Clustered modal trigger buttons
    expect(body).toContain('Edit (e)');
    expect(body).toContain('Verify (v)');
    expect(body).toContain('Merge (m)');
    expect(body).toContain('Park (p)');
    expect(body).toContain('Replan (r)');
    expect(body).toContain('Approve Plan (a)');
  });
});
