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
  applySessionLiveSseEvent,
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
  resolveLiveTarget,
} from '../src/lib/telemetry';
import type { StorageLike } from '../src/lib/theme';
import type {
  AgentSession,
  AttentionItem,
  DecisionAuditEntry,
  GatewayAuditEvent,
  InformItem,
  OverviewResponse,
  SessionLiveRpcResponse,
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

describe('Phase 18/21 routing, legacy deletions & SSE topics', () => {
  test('ROUTE_VIEWS has 4 primary views and redirects #/activity & #/attention to chat', () => {
    expect(ROUTE_VIEWS).toEqual(['chat', 'board', 'pim', 'sessions']);
    expect((ROUTE_VIEWS as readonly string[]).includes('activity')).toBe(false);
    expect((ROUTE_VIEWS as readonly string[]).includes('attention')).toBe(false);

    const redir = parseHashRoute('#/activity');
    expect(redir.view).toBe('chat');
    expect(redir.params.get('section')).toBe('news');

    const redirCustom = parseHashRoute('#/activity?section=actionable');
    expect(redirCustom.view).toBe('chat');
    expect(redirCustom.params.get('section')).toBe('actionable');

    expect(parseHashRoute('#/sessions?call=CL-9a4e').view).toBe('sessions');
    expect(parseHashRoute('#/sessions?call=CL-9a4e').params.get('call')).toBe('CL-9a4e');
  });

  test('legacy ActivityView, SystemDrawer, HeaderBar, AttentionView, HostDrawer are deleted', () => {
    const componentsDir = join(import.meta.dir, '..', 'src', 'components');
    expect(existsSync(join(componentsDir, 'ActivityView.svelte'))).toBe(false);
    expect(existsSync(join(componentsDir, 'SystemDrawer.svelte'))).toBe(false);
    expect(existsSync(join(componentsDir, 'HeaderBar.svelte'))).toBe(false);
    expect(existsSync(join(componentsDir, 'AttentionView.svelte'))).toBe(false);
    expect(existsSync(join(componentsDir, 'HostDrawer.svelte'))).toBe(false);
    expect(existsSync(join(componentsDir, 'BottomDock.svelte'))).toBe(true);
    expect(existsSync(join(componentsDir, 'HostPanel.svelte'))).toBe(true);
    expect(existsSync(join(componentsDir, 'SessionsView.svelte'))).toBe(true);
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

  test('BottomDock replaces HeaderBar and renders single Host + 4 primary nav views', async () => {
    ensureSvelteTestPlugin();
    const { default: BottomDock } = await import('../src/components/BottomDock.svelte');

    const { body } = render(BottomDock, {});
    expect(body).toContain('href="#/chat"');
    expect(body).toContain('href="#/board"');
    expect(body).toContain('href="#/pim"');
    expect(body).toContain('href="#/sessions"');
    expect(body).toContain('Host');
    expect(body).not.toContain('>GW<');
    expect(body).not.toContain('>LLM<');
    expect(body).not.toContain('>Sig<');
    expect(body).not.toContain('>Mob<');
  });

  test('HostPanel has 5 tabs (Presence, Inference, Procs, Devices, System) without Sessions', async () => {
    const src = readFileSync(
      join(import.meta.dir, '..', 'src', 'components', 'HostPanel.svelte'),
      'utf8',
    );
    expect(src).toContain("{ key: 'presence', num: 1, label: 'Presence' }");
    expect(src).toContain("{ key: 'inference', num: 2, label: 'Inference' }");
    expect(src).toContain("{ key: 'processes', num: 3, label: 'Procs' }");
    expect(src).toContain("{ key: 'devices', num: 4, label: 'Devices' }");
    expect(src).toContain("{ key: 'system', num: 5, label: 'System' }");
    expect(src).not.toContain("{ key: 'sessions'");
    expect(src).toContain('24h Model → Agent Summary');
  });
});

describe('Phase 18 audit regressions: session_live delta merge & resolveLiveTarget', () => {
  function makeAgent(overrides: Partial<AgentSession>): AgentSession {
    return {
      id: 'session:lifeos-ops',
      pid: 4242,
      source: '4242/omp',
      type: 'headless-harness',
      llm: 'local',
      created_at: '2026-12-24T12:00:00Z',
      title: 'lifeos-ops',
      session_id: null,
      session_title: null,
      status: 'running',
      busy: true,
      cwd: '/tmp',
      owner: 'gateway',
      peers_role: 'peer',
      approver: null,
      turn_count: 1,
      idle_remaining_s: null,
      start: 'on_demand',
      ...overrides,
    };
  }

  test('resolveLiveTarget parses RPC session name from ag.id first (never UUID session_id) and Dagu full run_id from ag.session_id first', () => {
    // RPC session with live omp UUID in session_id -> MUST resolve sessionName from ag.id
    const rpcTarget = resolveLiveTarget(
      makeAgent({
        id: 'session:lifeos-ops',
        session_id: '01945a2b-1111-7222-8333-444455556666',
        type: 'headless-harness',
        source: '4242/omp',
        status: 'running',
        busy: true,
      }),
    );
    expect(rpcTarget).toEqual({
      kind: 'rpc',
      sessionName: 'lifeos-ops',
      title: 'session:lifeos-ops',
    });

    // Idle principal-chat with UUID session_id still resolves cleanly from ag.id
    const chatTarget = resolveLiveTarget(
      makeAgent({
        id: 'session:principal-chat',
        session_id: '99999999-aaaa-7bbb-8ccc-dddddddddddd',
        status: 'idle',
        busy: false,
      }),
    );
    expect(chatTarget).toEqual({
      kind: 'rpc',
      sessionName: 'principal-chat',
      title: 'session:principal-chat',
    });

    // Dagu run with truncated 8-char ag.id and full UUID in ag.session_id -> MUST use full run_id
    const daguTarget = resolveLiveTarget(
      makeAgent({
        id: 'dagu:build-cloud/abcd1234',
        session_id: 'dagu:build-cloud:abcd1234-full-uuid',
        type: 'workflow',
        source: 'abcd1234/dagu',
        owner: 'dagu',
        status: 'running',
        busy: true,
      }),
    );
    expect(daguTarget).toEqual({
      kind: 'dagu',
      dagName: 'build-cloud',
      runId: 'abcd1234-full-uuid',
      title: 'dagu:build-cloud/abcd1234-full-uuid',
    });

    // Dagu fallback when session_id is null
    const daguFallback = resolveLiveTarget(
      makeAgent({
        id: 'dagu:pim-sync-local/run-42',
        session_id: null,
        type: 'workflow',
        source: 'run-42/dagu',
      }),
    );
    expect(daguFallback).toEqual({
      kind: 'dagu',
      dagName: 'pim-sync-local',
      runId: 'run-42',
      title: 'dagu:pim-sync-local/run-42',
    });

    // Interactive terminal pid:* has no live modal target
    expect(
      resolveLiveTarget(
        makeAgent({
          id: 'pid:9999',
          source: '9999/omp',
          type: 'interactive-terminal',
          session_id: 'some-uuid',
        }),
      ),
    ).toBeNull();
  });

  test('applySessionLiveSseEvent merges incremental backend deltas into seeded snapshot without blanking state', () => {
    const seeded: SessionLiveRpcResponse = {
      session_name: 'lifeos-ops',
      status: 'running',
      active_turn_id: 'TN-1',
      started_at: '2026-12-24T12:00:00Z',
      thinking_preview: 'Initial thought. ',
      tools: [
        {
          id: 'tc-1',
          name: 'read_pim',
          status: 'running',
          duration_ms: null,
          preview: 'scope=agenda',
        },
      ],
      events: [
        {
          ts: '2026-12-24T12:00:01Z',
          kind: 'thinking',
          text: 'Initial thought. ',
          tool_name: null,
          status: 'running',
          duration_ms: null,
        },
      ],
      read_only: true,
    };

    // 1. Thinking delta appends to thinking_preview and preserves existing tools & events
    const afterThink = applySessionLiveSseEvent(seeded, {
      session_name: 'lifeos-ops',
      active_turn_id: 'TN-1',
      kind: 'thinking',
      text: 'More thinking.',
      tool_name: null,
      status: 'running',
      duration_ms: null,
      ts: '2026-12-24T12:00:02Z',
    });
    expect(afterThink).not.toBeNull();
    expect(afterThink?.thinking_preview).toBe('Initial thought. More thinking.');
    expect(afterThink?.tools).toHaveLength(1);
    expect(afterThink?.tools[0].name).toBe('read_pim');
    expect(afterThink?.events).toHaveLength(2);

    // 2. tool_update without tool_id still matches running tool by tool_name and preserves thinking
    const afterUpdate = applySessionLiveSseEvent(afterThink ?? undefined, {
      session_name: 'lifeos-ops',
      active_turn_id: 'TN-1',
      kind: 'tool_update',
      text: 'Loaded 3 events',
      tool_name: 'read_pim',
      status: 'running',
      duration_ms: null,
      ts: '2026-12-24T12:00:03Z',
    });
    expect(afterUpdate?.thinking_preview).toBe('Initial thought. More thinking.');
    expect(afterUpdate?.tools).toHaveLength(1);
    expect(afterUpdate?.tools[0].preview).toBe('Loaded 3 events');

    // 3. tool_end updates matching tool status + duration_ms and preserves thinking
    const afterEnd = applySessionLiveSseEvent(afterUpdate ?? undefined, {
      session_name: 'lifeos-ops',
      active_turn_id: 'TN-1',
      kind: 'tool_end',
      text: 'Agenda ready',
      tool_id: 'tc-1',
      tool_name: 'read_pim',
      status: 'done',
      duration_ms: 84,
      ts: '2026-12-24T12:00:04Z',
    });
    expect(afterEnd?.thinking_preview).toBe('Initial thought. More thinking.');
    expect(afterEnd?.tools).toHaveLength(1);
    expect(afterEnd?.tools[0]).toMatchObject({
      id: 'tc-1',
      name: 'read_pim',
      status: 'done',
      duration_ms: 84,
      preview: 'Agenda ready',
    });

    // 4. Second tool_start adds new tool while keeping first
    const afterTool2 = applySessionLiveSseEvent(afterEnd ?? undefined, {
      session_name: 'lifeos-ops',
      active_turn_id: 'TN-1',
      kind: 'tool_start',
      text: 'query=inbox',
      tool_id: 'tc-2',
      tool_name: 'read_mail',
      status: 'running',
      duration_ms: null,
      ts: '2026-12-24T12:00:05Z',
    });
    expect(afterTool2?.tools).toHaveLength(2);
    expect(afterTool2?.tools[1]).toMatchObject({
      id: 'tc-2',
      name: 'read_mail',
      status: 'running',
      preview: 'query=inbox',
    });

    // 5. turn_end finalizes status and clears active_turn_id while preserving thinking & tools
    const afterDone = applySessionLiveSseEvent(afterTool2 ?? undefined, {
      session_name: 'lifeos-ops',
      active_turn_id: 'TN-1',
      kind: 'turn_end',
      text: '',
      tool_name: null,
      status: 'completed',
      duration_ms: 320,
      ts: '2026-12-24T12:00:06Z',
    });
    expect(afterDone?.status).toBe('completed');
    expect(afterDone?.active_turn_id).toBeNull();
    expect(afterDone?.thinking_preview).toBe('Initial thought. More thinking.');
    expect(afterDone?.tools).toHaveLength(2);
    expect(afterDone?.events).toHaveLength(6);

    // 6. turn_start resets per-turn buffers cleanly for the next turn
    const nextTurn = applySessionLiveSseEvent(afterDone ?? undefined, {
      session_name: 'lifeos-ops',
      active_turn_id: 'TN-2',
      kind: 'turn_start',
      text: '',
      tool_name: null,
      status: 'running',
      duration_ms: null,
      ts: '2026-12-24T12:01:00Z',
    });
    expect(nextTurn?.status).toBe('running');
    expect(nextTurn?.active_turn_id).toBe('TN-2');
    expect(nextTurn?.thinking_preview).toBe('');
    expect(nextTurn?.tools).toEqual([]);
    expect(nextTurn?.events).toHaveLength(1);

    // 7. Bounded event ring buffer (cap 120)
    let bounded = nextTurn ?? undefined;
    for (let i = 0; i < 140; i += 1) {
      bounded =
        applySessionLiveSseEvent(bounded, {
          session_name: 'lifeos-ops',
          active_turn_id: 'TN-2',
          kind: 'thinking',
          text: `d${i} `,
          status: 'running',
          ts: '2026-12-24T12:01:01Z',
        }) ?? undefined;
    }
    expect(bounded?.events.length).toBeLessThanOrEqual(120);

    // 8. SessionLiveModal seeds appStore.sessionLiveMap on REST load/refresh
    const modalSrc = readFileSync(
      join(import.meta.dir, '..', 'src', 'components', 'SessionLiveModal.svelte'),
      'utf8',
    );
    expect(modalSrc).toContain('appStore.setSessionLiveSnapshot(t.sessionName, snap)');
    expect(modalSrc).toContain('appStore.setSessionLiveSnapshot(target.sessionName, initialRpc)');
  });
});
