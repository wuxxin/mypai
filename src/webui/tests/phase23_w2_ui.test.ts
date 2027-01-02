import { describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import { compile, compileModule, preprocess } from 'svelte/compiler';
import { render } from 'svelte/server';
import ts from 'typescript';
import {
  abortGatewayCall,
  clearCsrfToken,
  fetchBoardCardDetail,
  fetchSessionLiveGateway,
  fetchUiPreferences,
  patchUiPreferences,
  setCsrfToken,
} from '../src/lib/api';
import {
  BOARD_INSPECTOR_TABS,
  defaultStageRoutesForScope,
  getCardLifecycleSummary,
} from '../src/lib/board';
import {
  resolveAltRowJump,
  resolveFunctionKeyRowJump,
} from '../src/lib/hotkeys';
import {
  inferTurnRootClass,
  matchesRootSessionClass,
  resolveLiveTarget,
} from '../src/lib/telemetry';
import type {
  AgentSession,
  BoardCard,
  GatewayLiveRosterResponse,
  NormalizedTurn,
  SessionLiveDaguResponse,
} from '../src/lib/types';

let sveltePluginRegistered = false;
function ensureSvelteTestPlugin(): void {
  if (sveltePluginRegistered) return;
  sveltePluginRegistered = true;

  Bun.plugin({
    name: 'svelte5-ssr-phase23-w2-ui',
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
    id: overrides.id ?? 'WK-m23-1',
    short_id: overrides.short_id ?? 'WK-0201',
    idempotency_key: null,
    title: overrides.title ?? 'Consolidate preferences facade',
    description: overrides.description ?? 'Unify Host and Config preferences.',
    source: overrides.source ?? 'principal',
    privacy_scope: scope,
    stage_routes: overrides.stage_routes ?? defaultStageRoutesForScope(scope),
    status: overrides.status ?? 'review',
    park_reason: overrides.park_reason ?? null,
    resume_status: null,
    priority: overrides.priority ?? 10,
    risk_level: overrides.risk_level ?? 'low',
    repo_path: '/repo/mypai',
    plan_id: null,
    plan_short_id: null,
    plan_approved: true,
    needs_plan_approval: false,
    worktree_path: null,
    branch_name: 'board/WK-0201',
    base_commit_sha: 'db66ec6',
    build_commit_sha: 'abc1234',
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
    stage_started_at: '2027-01-02T13:30:00Z',
    metadata: {},
    created_at: '2027-01-02T12:00:00Z',
    updated_at: '2027-01-02T13:30:00Z',
    ...overrides,
  };
}

describe('M23 W2-A: View-Switch Shortcuts (F1–F5 & Console Alt+1..5)', () => {
  test('maps F1–F5 everywhere to Chat, Board, PIM, Sessions, Host', () => {
    const base = { altKey: false, shiftKey: false, ctrlKey: false, metaKey: false };
    expect(resolveFunctionKeyRowJump({ ...base, key: 'F1', code: 'F1' })).toBe('chat');
    expect(resolveFunctionKeyRowJump({ ...base, key: 'F2', code: 'F2' })).toBe('board');
    expect(resolveFunctionKeyRowJump({ ...base, key: 'F3', code: 'F3' })).toBe('pim');
    expect(resolveFunctionKeyRowJump({ ...base, key: 'F4', code: 'F4' })).toBe('sessions');
    expect(resolveFunctionKeyRowJump({ ...base, key: 'F5', code: 'F5' })).toBe('host');
    expect(resolveFunctionKeyRowJump({ ...base, shiftKey: true, key: 'F1', code: 'F1' })).toBeNull();
  });

  test('maps Alt+1..5 strictly inside standalone Console surface', () => {
    const base = { altKey: true, shiftKey: false, ctrlKey: false, metaKey: false };
    expect(resolveAltRowJump({ ...base, code: 'Digit1', key: '1' }, true)).toBe('chat');
    expect(resolveAltRowJump({ ...base, code: 'Digit2', key: '2' }, true)).toBe('board');
    expect(resolveAltRowJump({ ...base, code: 'Digit3', key: '3' }, true)).toBe('pim');
    expect(resolveAltRowJump({ ...base, code: 'Digit4', key: '4' }, true)).toBe('sessions');
    expect(resolveAltRowJump({ ...base, code: 'Digit5', key: '5' }, true)).toBe('host');
    // Disabled in regular browser tabs so browser tab shortcuts remain untouched
    expect(resolveAltRowJump({ ...base, code: 'Digit1', key: '1' }, false)).toBeNull();
  });
});

describe('M23 W2-A: 4-Subtab Work Board Card Detail, Lifecycle Header & API Abort Signal', () => {
  test('defines exactly 4 remembered subtabs: Overview, Plan, Evidence & Diff, Activity', () => {
    expect(BOARD_INSPECTOR_TABS.map((t) => [t.hotkey, t.key, t.label])).toEqual([
      ['1', 'overview', 'Overview'],
      ['2', 'plan', 'Plan'],
      ['3', 'diff', 'Evidence & Diff'],
      ['4', 'activity', 'Activity'],
    ]);
  });

  test('getCardLifecycleSummary formats Current Step -> Next Step and duration', () => {
    const nowMs = Date.parse('2027-01-02T14:45:00Z');
    const summary = getCardLifecycleSummary(makeCard({ status: 'review' }), nowMs);
    expect(summary.currentLabel).toBe('Verify Review');
    expect(summary.nextLabel).toBe('Approve & Ship');
    expect(summary.inStatusText).toBe('1h 15m');
    expect(summary.privacyLabel).toBe('HYBRID');
  });

  test('BoardInspectorPane renders pinned Lifecycle Header and 4 tabs using $state.snapshot safe cloning', async () => {
    ensureSvelteTestPlugin();
    const { default: BoardInspectorPane } = await import('../src/components/BoardInspectorPane.svelte');
    const card = makeCard({ status: 'review' });
    const { body } = render(BoardInspectorPane, {
      props: {
        card,
        detail: { card, evidence_packs: [], events: [] },
        allCards: [card],
        activeTab: 'activity',
      },
    });
    expect(body).toContain('data-testid="board-lifecycle-header"');
    expect(body).toContain('Verify Review');
    expect(body).toContain('Approve &amp; Ship');
    expect(body).toContain('In status:');
    expect(body).toContain('data-testid="board-activity-tab"');
    expect(body).toContain('data-testid="board-stage-timeline"');
  });

  test('fetchBoardCardDetail forwards AbortSignal cleanly for card-delete race fix', async () => {
    const controller = new AbortController();
    let receivedSignal: AbortSignal | undefined;
    const mockFetch = (async (_input: RequestInfo | URL, init?: RequestInit) => {
      receivedSignal = init?.signal ?? undefined;
      return new Response(JSON.stringify({ card: makeCard(), evidence_packs: [], events: [] }), {
        status: 200,
      });
    }) as unknown as typeof fetch;

    await fetchBoardCardDetail('WK-m23-1', {
      fetchImpl: mockFetch,
      redirectOn401: false,
      signal: controller.signal,
    });
    expect(receivedSignal).toBe(controller.signal);
  });
});

describe('M23 W2-A: /ui/preferences Facade & Unified Live Visibility (mypai-gateway + Dagu)', () => {
  test('calls GET/PATCH /ui/preferences and gateway live/abort endpoints with CSRF', async () => {
    clearCsrfToken();
    setCsrfToken('csrf-m23-w2');
    const seen: Array<{ method: string; url: string; csrf?: string }> = [];
    const mockFetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      const headers = (init?.headers ?? {}) as Record<string, string>;
      seen.push({
        method: String(init?.method ?? 'GET'),
        url: String(input),
        csrf: headers['X-CSRF-Token'],
      });
      return new Response(JSON.stringify({ ok: true, preferences: {} }), { status: 200 });
    }) as unknown as typeof fetch;

    await fetchUiPreferences({ fetchImpl: mockFetch, redirectOn401: false });
    await patchUiPreferences(
      { focus_halo: false, bauchbinde_enabled: true },
      { fetchImpl: mockFetch, redirectOn401: false },
    );
    await fetchSessionLiveGateway({ fetchImpl: mockFetch, redirectOn401: false });
    await abortGatewayCall('CL-gw-1', { fetchImpl: mockFetch, redirectOn401: false });

    expect(seen).toEqual([
      { method: 'GET', url: '/ui/preferences', csrf: undefined },
      { method: 'PATCH', url: '/ui/preferences', csrf: 'csrf-m23-w2' },
      { method: 'GET', url: '/ui/sessions/live/gateway', csrf: undefined },
      { method: 'POST', url: '/ui/sessions/gateway/abort/CL-gw-1', csrf: 'csrf-m23-w2' },
    ]);
  });

  test('telemetry helpers classify gateway root class and resolve mypai-gateway live target', () => {
    const turn: NormalizedTurn = {
      kind: 'oneoff',
      call_id: 'CL-gw-9',
      short_id: 'CL-gw-9',
      parent_call_id: null,
      root_session_class: 'gateway',
      runner: 'gateway-llm',
      lane: 'local',
      source: 'review-judge',
      caller_type: 'gateway',
      client_id: null,
      model: 'chat',
      session_id: null,
      session_name: null,
      status: 'running',
      input_tokens: 120,
      cached_input_tokens: 0,
      output_tokens: 40,
      tool_calls: null,
      duration_ms: null,
      error_summary: null,
      started_at: '2027-01-02T14:00:00Z',
    };
    expect(inferTurnRootClass(turn)).toBe('gateway');
    expect(matchesRootSessionClass(turn, 'gateway')).toBe(true);
    expect(
      resolveLiveTarget({
        id: 'mypai-gateway',
        source: 'mypai-gateway',
        kind: 'gateway',
        type: 'gateway',
        status: 'running',
        busy: true,
      } as unknown as AgentSession),
    ).toEqual({ kind: 'gateway', title: 'mypai-gateway' });
  });

  test('SessionsView renders mypai-gateway roster row and SessionLivePane renders gateway + enriched Dagu parity', async () => {
    ensureSvelteTestPlugin();
    const { default: SessionsView } = await import('../src/components/SessionsView.svelte');
    const { default: SessionLivePane } = await import('../src/components/SessionLivePane.svelte');

    const gatewaySnap: GatewayLiveRosterResponse = {
      id: 'mypai-gateway',
      name: 'mypai-gateway',
      state: 'running',
      status: 'running',
      busy: true,
      in_flight_count: 1,
      active_model: 'strata:chat',
      active_tokens: { input: 300, cached_input: 100, output: 80, total: 380 },
      active_calls: [
        {
          call_id: 'CL-gw-101',
          actor: 'review-judge',
          model: 'strata:chat',
          status: 'running',
          tools: [{ id: 't1', name: 'diff_read', status: 'done' }],
          thinking: 'Verifying changed files',
          text_preview: 'Checking assertions',
          tokens: { input: 300, cached_input: 100, output: 80, total: 380 },
        },
      ],
      recent_calls: [],
      read_only: true,
    };

    const sessHtml = render(SessionsView, {
      props: {
        initialAgents: [],
        initialGatewayLive: gatewaySnap,
        initialRightTab: 'live',
        initialLiveTarget: { kind: 'gateway', title: 'mypai-gateway' },
      },
    }).body;
    expect(sessHtml).toContain('data-testid="roster-mypai-gateway"');
    expect(sessHtml).toContain('1 in-flight');
    expect(sessHtml).toContain('data-testid="gateway-live-pane"');
    expect(sessHtml).toContain('CL-gw-101');
    expect(sessHtml).toContain('Abort call CL-gw-101');

    const daguLive: SessionLiveDaguResponse = {
      dag_name: 'build-local',
      run_id: 'run-42',
      status: 'running',
      read_only: true,
      steps: [{ name: 'build', status: 'running', log_tail: 'compiling...' }],
      active_calls: [
        {
          call_id: 'CL-dagu-1',
          actor: 'omp-call',
          model: 'strata:chat',
          status: 'running',
          tools: [{ id: 't-d1', name: 'edit_file', status: 'running' }],
          thinking: 'Applying patch cleanly',
          text_preview: 'Updating component',
          tokens: { input: 500, cached_input: 0, output: 120, total: 620 },
        },
      ],
      call_trees: [
        {
          root_call_id: 'CL-dagu-1',
          node_count: 2,
          max_depth: 1,
          totals: { total_tokens: 620 },
          router: { available: true, requests_total: 1, error: null },
          root: { call_id: 'CL-dagu-1', status: 'running', depth: 0, children: [] },
          nodes: [],
        },
      ],
      router_requests: [
        { id: 9, model: 'strata:chat', status_code: 200, tok_per_sec: 84.2, duration_ms: 920 },
      ],
    };
    const daguHtml = render(SessionLivePane, {
      props: {
        target: { kind: 'dagu', dagName: 'build-local', runId: 'run-42' },
        initialDagu: daguLive,
      },
    }).body;
    expect(daguHtml).toContain('data-testid="dagu-active-calls"');
    expect(daguHtml).toContain('CL-dagu-1');
    expect(daguHtml).toContain('edit_file');
    expect(daguHtml).toContain('data-testid="dagu-call-trees"');
    expect(daguHtml).toContain('data-testid="dagu-router-requests"');
    expect(daguHtml).toContain('84.2 t/s');
  });
});
