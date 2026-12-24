import { beforeEach, describe, expect, test } from 'bun:test';
import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { compile, compileModule, preprocess } from 'svelte/compiler';
import { render } from 'svelte/server';
import ts from 'typescript';
import {
  clearCsrfToken,
  fetchSessionLiveDagu,
  fetchSessionLiveRpc,
  fetchTurnRouterRequests,
  setCsrfToken,
  setRoutingMode,
} from '../src/lib/api';
import {
  createSharedClockController,
  type VisibilityDocumentLike,
} from '../src/lib/clock';
import { fmtBytes, fmtCostUsd } from '../src/lib/format';
import {
  extractInformBoardCardId,
  filterDecisionAudit,
  filterGatewayAuditEvents,
  groupInformsWithActionable,
} from '../src/lib/inbox';
import {
  CHAT_TRACE_MODE_STORAGE_KEY,
  applyLiveTraceSseEvent,
  createInitialLiveTraceState,
  planRefreshForTopic,
  readChatTraceModePreference,
  writeChatTraceModePreference,
} from '../src/lib/reconcile';
import { ROUTE_VIEWS, parseHashRoute } from '../src/lib/router';
import { SSE_TOPICS } from '../src/lib/sse';
import {
  computeHostHealth,
  deriveActiveRunsSummary,
  extractRouterHierarchy,
  getUnifiedTurns,
} from '../src/lib/telemetry';
import type { StorageLike } from '../src/lib/theme';
import type {
  AttentionItem,
  DecisionAuditEntry,
  GatewayAuditEvent,
  InformItem,
  OverviewResponse,
} from '../src/lib/types';

let sveltePluginRegistered = false;
function ensureSvelteTestPlugin(): void {
  if (sveltePluginRegistered) return;
  sveltePluginRegistered = true;

  Bun.plugin({
    name: 'svelte5-ssr-phase18-test-loader',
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

class FakeVisibilityDoc implements VisibilityDocumentLike {
  visibilityState = 'visible';
  private listeners = new Set<() => void>();
  addEventListener(type: string, listener: () => void): void {
    if (type === 'visibilitychange') this.listeners.add(listener);
  }
  removeEventListener(type: string, listener: () => void): void {
    if (type === 'visibilitychange') this.listeners.delete(listener);
  }
  emit(state: string): void {
    this.visibilityState = state;
    for (const fn of this.listeners) fn();
  }
  get listenerCount(): number {
    return this.listeners.size;
  }
}

describe('Phase 18 routing, legacy deletions & SSE topics', () => {
  test('ROUTE_VIEWS replaces activity with sessions and redirects #/activity alias to attention', () => {
    expect(ROUTE_VIEWS).toEqual(['attention', 'board', 'chat', 'pim', 'sessions']);
    expect((ROUTE_VIEWS as readonly string[]).includes('activity')).toBe(false);

    const redir = parseHashRoute('#/activity');
    expect(redir.view).toBe('attention');
    expect(redir.params.get('section')).toBe('news');

    const redirCustom = parseHashRoute('#/activity?section=actionable');
    expect(redirCustom.view).toBe('attention');
    expect(redirCustom.params.get('section')).toBe('actionable');

    expect(parseHashRoute('#/sessions?call=CL-9a4e').view).toBe('sessions');
    expect(parseHashRoute('#/sessions?call=CL-9a4e').params.get('call')).toBe('CL-9a4e');
  });

  test('legacy ActivityView.svelte and SystemDrawer.svelte are deleted', () => {
    const componentsDir = join(import.meta.dir, '..', 'src', 'components');
    expect(existsSync(join(componentsDir, 'ActivityView.svelte'))).toBe(false);
    expect(existsSync(join(componentsDir, 'SystemDrawer.svelte'))).toBe(false);
    expect(existsSync(join(componentsDir, 'HostDrawer.svelte'))).toBe(true);
    expect(existsSync(join(componentsDir, 'SessionsView.svelte'))).toBe(true);
    expect(existsSync(join(componentsDir, 'SessionLiveModal.svelte'))).toBe(true);
    expect(existsSync(join(componentsDir, 'Modal.svelte'))).toBe(true);
  });

  test('SSE_TOPICS includes session_live and planRefreshForTopic skips overview reload for it', () => {
    expect((SSE_TOPICS as readonly string[]).includes('session_live')).toBe(true);
    const plan = planRefreshForTopic('session_live', {
      activeView: 'sessions',
      drawerOpen: false,
      includeInformsInAttention: false,
    });
    expect(plan.refreshOverview).toBe(false);
    expect(plan.refreshAttention).toBe(false);
    expect(plan.refreshCalibration).toBe(false);
    expect(plan.refreshPim).toBe(false);
  });
});

describe('Phase 18 API client contracts', () => {
  beforeEach(() => {
    clearCsrfToken();
    setCsrfToken('csrf-p18');
  });

  test('calls 4-mode routing, turn sub-requests, and cookie-only live session endpoints', async () => {
    const calls: Array<{ method: string; url: string; body?: string; csrf?: string }> = [];
    const mockFetch = (async (url: string | URL | Request, init?: RequestInit) => {
      const headers = (init?.headers ?? {}) as Record<string, string>;
      calls.push({
        method: String(init?.method ?? 'GET'),
        url: String(url),
        body: init?.body ? String(init.body) : undefined,
        csrf: headers['X-CSRF-Token'],
      });
      return new Response(JSON.stringify({ ok: true, requests: [], steps: [], tools: [], events: [] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as unknown as typeof fetch;

    await setRoutingMode('mobile', 3600, { fetchImpl: mockFetch, redirectOn401: false });
    await fetchTurnRouterRequests('CL-9a4e', 25, { fetchImpl: mockFetch, redirectOn401: false });
    await fetchSessionLiveDagu('build-cloud', 'run-123', {
      fetchImpl: mockFetch,
      redirectOn401: false,
    });
    await fetchSessionLiveRpc('lifeos-ops', { fetchImpl: mockFetch, redirectOn401: false });

    expect(calls.map((c) => `${c.method} ${c.url}`)).toEqual([
      'POST /ui/presence/routing',
      'GET /ui/telemetry/turns/CL-9a4e/requests?limit=25',
      'GET /ui/sessions/live/dagu/build-cloud/run-123',
      'GET /ui/sessions/live/rpc/lifeos-ops',
    ]);
    expect(JSON.parse(calls[0].body ?? '{}')).toEqual({ mode: 'mobile', duration_seconds: 3600 });
    expect(calls[0].csrf).toBe('csrf-p18');
    expect(calls[1].csrf).toBeUndefined();
    expect(calls[2].csrf).toBeUndefined();
    expect(calls[3].csrf).toBeUndefined();
  });
});

describe('Phase 18 Unified Inbox correlated grouping & audit filters', () => {
  function makeAttention(overrides: Partial<AttentionItem>): AttentionItem {
    return {
      id: 'AP-1',
      short_id: 'AP-1',
      kind: 'approval',
      urgency: 'normal',
      title: 'Test',
      summary: '',
      source: 'principal',
      status: 'open',
      risk: 'normal',
      created_at: '2026-12-24T12:00:00Z',
      expires_at: null,
      tool_call_id: null,
      parent_tool_call_id: null,
      plan_file_path: null,
      options: [],
      allow_multiple: false,
      free_text: false,
      metadata: {},
      ...overrides,
    };
  }

  function makeInform(overrides: Partial<InformItem>): InformItem {
    return {
      id: 'IN-1',
      title: 'Inform',
      body: 'Body',
      tier: 'info',
      source: 'system',
      created_at: '2026-12-24T12:01:00Z',
      ...overrides,
    };
  }

  test('pins urgent actionable items first and groups informs by card/session/call/workflow/source', () => {
    const normalBoard = makeAttention({
      id: 'WK-0412',
      short_id: 'WK-0412',
      kind: 'board_plan',
      urgency: 'normal',
      source: 'board-planner',
    });
    const urgentApproval = makeAttention({
      id: 'AP-3b7e',
      short_id: 'AP-3b7e',
      kind: 'approval',
      urgency: 'urgent',
      risk: 'high',
      source: 'antigravity-bridge',
      tool_call_id: 'CL-9a4e',
      metadata: { session_id: 'CL-90a2', workflow: 'upgrade-mypai' },
    });

    const infSession = makeInform({
      id: 'IN-sess',
      title: 'CI green',
      metadata: { session_id: 'CL-90a2' },
    });
    const infCall = makeInform({
      id: 'IN-call',
      title: 'PG replay green',
      metadata: { call_id: 'CL-9a4e' },
    });
    const infBoard = makeInform({
      id: 'IN-board',
      title: 'Plan check ready',
      metadata: { board_card_id: 'WK-0412' },
    });
    const infGeneric = makeInform({
      id: 'IN-digest',
      title: 'Daily digest',
      source: 'system',
    });
    const infSuppressed = makeInform({
      id: 'IN-suppressed',
      title: 'Hidden',
      delivery_status: 'suppressed',
    });

    const grouped = groupInformsWithActionable(
      [normalBoard, urgentApproval],
      [infSession, infCall, infBoard, infGeneric, infSuppressed],
    );

    // Urgent pinned above normal
    expect(grouped.actionable.map((g) => g.item.id)).toEqual(['AP-3b7e', 'WK-0412']);
    expect(grouped.actionable[0].relatedInforms.map((r) => r.inform.id)).toEqual([
      'IN-sess',
      'IN-call',
    ]);
    expect(grouped.actionable[1].relatedInforms.map((r) => r.inform.id)).toEqual(['IN-board']);
    expect(grouped.standaloneInforms.map((i) => i.id)).toEqual(['IN-digest']);
    expect(extractInformBoardCardId(infBoard)).toBe('WK-0412');
    expect(extractInformBoardCardId(infGeneric)).toBeNull();
  });

  test('filters Decision Engine and Gateway Audit events by kind, verdict, and card', () => {
    const decisions: DecisionAuditEntry[] = [
      {
        id: 'D1',
        kind: 'plan_review',
        origin_type: 'board',
        source: 'board-planner',
        risk_level: 'low',
        policy_mode: 'advisory',
        judge_name: 'review-judge',
        decision: 'approve',
        reason: 'Clean plan',
        auto_resolved: false,
        target_entity_id: 'WK-0412',
      },
      {
        id: 'D2',
        kind: 'approval',
        origin_type: 'mcp',
        source: 'lifeos-ops',
        risk_level: 'low',
        policy_mode: 'delegate',
        judge_name: 'policy-judge',
        decision: 'approve',
        reason: 'Read-only PIM',
        auto_resolved: true,
        target_entity_id: 'AP-99',
      },
    ];
    expect(filterDecisionAudit(decisions, { kind: 'auto', verdict: 'all', card: '' })).toHaveLength(1);
    expect(filterDecisionAudit(decisions, { kind: 'plan_review', verdict: 'approve', card: 'wk-0412' })).toHaveLength(1);
    expect(filterDecisionAudit(decisions, { kind: 'all', verdict: 'deny', card: '' })).toHaveLength(0);

    const events: GatewayAuditEvent[] = [
      { id: 1, event_kind: 'board_ship', summary: 'Shipped WK-0412', source: 'ui' },
      { id: 2, event_kind: 'presence', summary: 'Routing mode mobile', source: 'bridge' },
    ];
    expect(filterGatewayAuditEvents(events, { kind: 'board', verdict: 'all', card: '0412' })).toHaveLength(1);
    expect(filterGatewayAuditEvents(events, { kind: 'all', verdict: 'all', card: 'mobile' })).toHaveLength(1);
  });
});

describe('Phase 18 unified telemetry, formatters & Host health', () => {
  test('fmtBytes and fmtCostUsd format cleanly', () => {
    expect(fmtBytes(512)).toBe('512 B');
    expect(fmtBytes(148 * 1024)).toBe('148 KB');
    expect(fmtBytes(2.4 * 1024 * 1024)).toBe('2.4 MB');
    expect(fmtBytes(null)).toBe('—');
    expect(fmtCostUsd(0, 'qwen3.6-35b')).toBe('local');
    expect(fmtCostUsd(0.041, 'neon-high')).toBe('$0.041');
    expect(fmtCostUsd(1.256, 'pro')).toBe('$1.26');
    expect(fmtCostUsd(0.0002, 'flash')).toBe('<$0.001');
  });

  test('getUnifiedTurns prefers overview.turns and falls back to legacy rpc_turns + oneoffs', () => {
    const unified = getUnifiedTurns({
      turns: [
        {
          call_id: 'CL-1',
          caller_type: 'session',
          source: 'principal-chat',
          title: 'Plan Phase 18',
          harness_call: 'omp rpc',
          model: 'qwen3.6-35b',
          status: 'done',
          input_tokens: 4820,
          cached_input_tokens: 3900,
          output_tokens: 612,
        },
        {
          call_id: 'CL-2',
          caller_type: 'oneoff',
          runner: 'agy-call',
          source: 'dagu:build-cloud',
          model: 'neon-high',
          cost_usd: 0.024,
          status: 'running',
        },
      ],
      oneoffs: [],
    } as unknown as OverviewResponse);

    expect(unified).toHaveLength(2);
    expect(unified[0].kind).toBe('rpc');
    expect(unified[0].title).toBe('Plan Phase 18');
    expect(unified[1].kind).toBe('oneoff');
    expect(unified[1].cost_usd).toBe(0.024);

    const active = deriveActiveRunsSummary({
      agents: [],
      turns: [{ call_id: 'CL-2', status: 'running' }],
      board: { cards: [], in_flight_count: 1 },
    } as unknown as OverviewResponse);
    expect(active.running_turns).toBe(1);
    expect(active.total_running).toBe(2);
  });

  test('extractRouterHierarchy supports overview.router_usage and host.inference_router shapes', () => {
    const sample = [
      {
        model: 'chat',
        calls: 10,
        stream_calls: 8,
        input_tokens: 1000,
        cached_tokens: 500,
        output_tokens: 200,
        avg_tok_per_sec: 68.2,
        avg_duration_ms: 1400,
        error_calls: 0,
        agents: [],
      },
    ];
    expect(
      extractRouterHierarchy({
        router_usage: { models_hierarchy: sample },
      } as unknown as OverviewResponse),
    ).toEqual(sample);
    expect(
      extractRouterHierarchy({
        host: { inference_router: { models_hierarchy: sample } },
      } as unknown as OverviewResponse),
    ).toEqual(sample);
    expect(extractRouterHierarchy(null)).toEqual([]);
  });

  test('computeHostHealth reports healthy dot or exact failing count', () => {
    const healthy = computeHostHealth({
      daemons: {
        gateway: { ok: true, db: true, sse_connected: true, uptime_s: 10, url: '' },
        local_router: { ok: true, url: '' },
        dagu: { ok: true, url: '', proxy_url: '' },
        pulse: { ok: true, url: '' },
        syncthing: { ok: true, url: '' },
      },
      host: {
        inference_router: { ok: true, degraded: false },
        mobile_devices: { available: true, connected_count: 0 },
        mypai: { services: [{ id: 'mypai-gateway.service', active_state: 'active', sub_state: 'running' }] },
        local_inference: { services: [] },
      },
    } as unknown as OverviewResponse);
    expect(healthy.healthy).toBe(true);
    expect(healthy.failingCount).toBe(0);

    const degraded = computeHostHealth({
      daemons: {
        gateway: { ok: true, db: true, sse_connected: false, uptime_s: 10, url: '' },
        local_router: { ok: true, url: '' },
        dagu: { ok: false, url: '', proxy_url: '' },
        pulse: { ok: true, url: '' },
        syncthing: { ok: true, url: '' },
      },
      host: {
        inference_router: { ok: true, degraded: true },
        mobile_devices: { available: false, connected_count: 0 },
        mypai: { services: [{ id: 'mypai-dagu.service', active_state: 'failed', sub_state: 'failed' }] },
        local_inference: { services: [] },
      },
    } as unknown as OverviewResponse);
    expect(degraded.healthy).toBe(false);
    expect(degraded.failingCount).toBe(5);
  });
});

describe('Phase 18 shared clock controller & chat trace Split/Merged mode', () => {
  test('clock controller pauses interval on hidden tab and resumes with immediate tick', () => {
    const doc = new FakeVisibilityDoc();
    let ticks = 0;
    let fakeNow = 1000;
    let intervalCb: (() => void) | null = null;
    let cleared = 0;

    const clock = createSharedClockController({
      intervalMs: 30_000,
      doc,
      nowFn: () => fakeNow,
      setIntervalFn: (fn) => {
        intervalCb = fn;
        return 42 as unknown as ReturnType<typeof setInterval>;
      },
      clearIntervalFn: () => {
        cleared += 1;
        intervalCb = null;
      },
      onTick: () => {
        ticks += 1;
      },
    });

    const stop = clock.start();
    expect(ticks).toBe(1);
    expect(clock.isRunning).toBe(true);
    expect(clock.isPaused).toBe(false);

    fakeNow = 31_000;
    if (intervalCb) (intervalCb as () => void)();
    expect(ticks).toBe(2);

    // Hide tab -> pauses interval
    doc.emit('hidden');
    expect(clock.isRunning).toBe(false);
    expect(clock.isPaused).toBe(true);
    expect(cleared).toBe(1);

    // Show tab -> immediate tick & restarts interval
    fakeNow = 90_000;
    doc.emit('visible');
    expect(clock.isRunning).toBe(true);
    expect(clock.isPaused).toBe(false);
    expect(ticks).toBe(3);

    stop();
    expect(clock.isRunning).toBe(false);
    expect(doc.listenerCount).toBe(0);
  });

  test('chat trace Split | Merged mode persists and builds interleaved chronological timeline', () => {
    const storage = new MemoryStorage();
    expect(readChatTraceModePreference(storage)).toBe('split');
    writeChatTraceModePreference('merged', storage);
    expect(storage.getItem(CHAT_TRACE_MODE_STORAGE_KEY)).toBe('merged');
    expect(readChatTraceModePreference(storage)).toBe('merged');

    let trace = createInitialLiveTraceState();
    trace = applyLiveTraceSseEvent(trace, { type: 'chat_turn_start', turn_id: 1 });
    trace = applyLiveTraceSseEvent(trace, { type: 'chat_thinking_delta', delta: 'Step 1. ' });
    trace = applyLiveTraceSseEvent(trace, {
      type: 'chat_tool_status',
      tool_call_id: 't1',
      tool: 'local-pim',
      status: 'running',
    });
    trace = applyLiveTraceSseEvent(trace, { type: 'chat_thinking_delta', delta: 'Step 2.' });
    trace = applyLiveTraceSseEvent(trace, {
      type: 'chat_tool_status',
      tool_call_id: 't1',
      tool: 'local-pim',
      status: 'done',
      duration_ms: 84,
    });
    trace = applyLiveTraceSseEvent(trace, { type: 'chat_turn_done', turn_id: 2 });

    const tl = trace.timeline ?? [];
    expect(tl.map((e) => e.kind)).toEqual(['thinking', 'tool', 'thinking']);
    expect(tl[0].text).toBe('Step 1. ');
    expect(tl[1].tool).toBe('local-pim');
    expect(tl[1].status).toBe('done');
    expect(tl[1].durationMs).toBe(84);
    expect(tl[2].text).toBe('Step 2.');
  });
});

describe('Phase 18 Svelte 5 SSR verification', () => {
  test('SessionLiveModal is strictly read-only for both RPC and Dagu targets', async () => {
    ensureSvelteTestPlugin();
    const { default: SessionLiveModal } = await import(
      '../src/components/SessionLiveModal.svelte'
    );

    const rpcRender = render(SessionLiveModal, {
      props: {
        open: true,
        target: { kind: 'rpc', sessionName: 'lifeos-ops', title: 'session:lifeos-ops' },
        initialRpc: {
          session_name: 'lifeos-ops',
          status: 'running',
          active_turn_id: 7,
          started_at: '2026-12-24T12:00:00Z',
          thinking_preview: '[private path redacted by redact_trace_preview()]',
          tools: [{ id: 't1', name: 'local-pim', status: 'done', duration_ms: 84, preview: 'ok' }],
          events: [],
          read_only: true,
        },
        onClose: () => {},
      },
    });

    expect(rpcRender.body).toContain('READ-ONLY LIVE VIEW');
    expect(rpcRender.body).toContain('/ui/sessions/live/rpc/lifeos-ops');
    expect(rpcRender.body).toContain('local-pim');
    expect(rpcRender.body).toContain('redact_trace_preview()');
    expect(rpcRender.body).not.toContain('<input');
    expect(rpcRender.body).not.toContain('<textarea');
    expect(rpcRender.body).not.toContain('<form');

    const rpcButtons = [...rpcRender.body.matchAll(/<button[^>]*>([\s\S]*?)<\/button>/gi)].map((m) =>
      m[1].replace(/<[^>]+>/g, '').trim().toLowerCase(),
    );
    expect(rpcButtons).toEqual(['refresh', 'close', 'auto-scroll: on', 'close']);

    const daguRender = render(SessionLiveModal, {
      props: {
        open: true,
        target: { kind: 'dagu', dagName: 'build-cloud', runId: 'run-99' },
        initialDagu: {
          dag_name: 'build-cloud',
          run_id: 'run-99',
          status: 'running',
          steps: [{ name: 'run_worker', status: 'running', log_tail: 'working...' }],
          read_only: true,
        },
        onClose: () => {},
      },
    });
    expect(daguRender.body).toContain('/ui/sessions/live/dagu/build-cloud/run-99');
    expect(daguRender.body).toContain('run_worker');
    expect(daguRender.body).toContain('working...');
    expect(daguRender.body).not.toContain('<textarea');
  });

  test('Modal.svelte renders calm dismissible status banner and dialog semantics', async () => {
    ensureSvelteTestPlugin();
    const { default: Modal } = await import('../src/components/Modal.svelte');

    const { body } = render(Modal, {
      props: {
        open: true,
        ariaLabel: 'Test Modal',
        banner: { tone: 'running', message: 'Submitting…', dismissible: true },
        onClose: () => {},
        onDismissBanner: () => {},
      },
    });
    expect(body).toContain('role="dialog"');
    expect(body).toContain('aria-modal="true"');
    expect(body).toContain('Submitting…');
    expect(body).toContain('Dismiss');
  });

  test('HeaderBar retires separate GW/LLM/Sig/Mob pills and renders single Host + Sessions link', async () => {
    ensureSvelteTestPlugin();
    const { default: HeaderBar } = await import('../src/components/HeaderBar.svelte');

    const { body } = render(HeaderBar, {});
    expect(body).toContain('href="#/sessions"');
    expect(body).toContain('Attention');
    expect(body).toContain('News');
    expect(body).toContain('Work Board');
    expect(body).toContain('Host');
    expect(body).not.toContain('>GW<');
    expect(body).not.toContain('>LLM<');
    expect(body).not.toContain('>Sig<');
    expect(body).not.toContain('>Mob<');
  });

  test('HostDrawer has exactly 4 tabs (Inference, Processes, Devices, System Ops) without Sessions', async () => {
    const src = readFileSync(
      join(import.meta.dir, '..', 'src', 'components', 'HostDrawer.svelte'),
      'utf8',
    );
    expect(src).toContain("{ key: 'inference', label: 'Inference' }");
    expect(src).toContain("{ key: 'processes', label: 'Processes' }");
    expect(src).toContain("{ key: 'devices', label: 'Devices' }");
    expect(src).toContain("{ key: 'ops', label: 'System Ops' }");
    expect(src).not.toContain("{ key: 'sessions'");
    expect(src).toContain('24h Model → Agent Summary');
  });
});
