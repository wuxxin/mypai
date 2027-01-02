import { beforeEach, describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import { compile, compileModule, preprocess } from 'svelte/compiler';
import { render } from 'svelte/server';
import ts from 'typescript';
import {
  clearCsrfToken,
  fetchChatCommands,
  reorderBoardCards,
  setCsrfToken,
  steerSession,
} from '../src/lib/api';
import { defaultStageRoutesForScope } from '../src/lib/board';
import { buildCallTree } from '../src/lib/telemetry';
import type {
  AgentSession,
  BoardCard,
  ChatTurn,
  NormalizedTurn,
  PimUiSnapshotResponse,
  SlashCommandSpec,
  TelemetrySummaryResponse,
} from '../src/lib/types';

let sveltePluginRegistered = false;
function ensureSvelteTestPlugin(): void {
  if (sveltePluginRegistered) return;
  sveltePluginRegistered = true;

  Bun.plugin({
    name: 'svelte5-ssr-phase20-test-loader',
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

function makeBoardCard(overrides: Partial<BoardCard> = {}): BoardCard {
  const scope = overrides.privacy_scope ?? 'non_private';
  return {
    id: overrides.id ?? 'WK-00000000-0000-7000-8000-000000000001',
    short_id: overrides.short_id ?? 'WK-0425',
    idempotency_key: null,
    title: overrides.title ?? 'Sample board card',
    description: overrides.description ?? 'Sample description for testing',
    source: 'ui',
    privacy_scope: scope,
    stage_routes: overrides.stage_routes ?? defaultStageRoutesForScope(scope),
    status: overrides.status ?? 'backlog',
    park_reason: null,
    resume_status: null,
    priority: overrides.priority ?? 1,
    risk_level: overrides.risk_level ?? 'low',
    repo_path: null,
    plan_id: null,
    plan_short_id: null,
    plan_approved: overrides.plan_approved ?? false,
    needs_plan_approval: overrides.needs_plan_approval ?? false,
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
    created_at: overrides.created_at ?? '2026-12-24T10:00:00Z',
    updated_at: overrides.updated_at ?? '2026-12-24T11:00:00Z',
    ...overrides,
  };
}

function makeCommands(): SlashCommandSpec[] {
  return [
    {
      name: '/status',
      aliases: [],
      usage: '/status',
      summary: 'Show live Gateway, inference, routing, and active session status',
      category: 'System',
      surfaces: ['signal', 'ui', 'tty'],
    },
    {
      name: '/steer',
      aliases: [],
      usage: '/steer <target> <msg>',
      summary: 'Send a live steer or follow-up message to a steerable session:* or omp peer',
      category: 'Sessions',
      surfaces: ['signal', 'ui', 'tty'],
    },
    {
      name: '/system',
      aliases: [],
      usage: '/system [upgrade|restart ...]',
      summary: 'Request approval-gated host upgrade or systemd service restart',
      category: 'Host Ops',
      surfaces: ['signal', 'ui', 'tty'],
    },
    {
      name: '/mode',
      aliases: ['/dnd'],
      usage: '/mode [auto|desktop|mobile|dnd]',
      summary: 'View or switch 4-mode Principal routing policy',
      category: 'Routing',
      surfaces: ['signal', 'ui', 'tty'],
    },
  ];
}

function makeTelemetrySummary(
  overrides: Partial<TelemetrySummaryResponse> = {},
): TelemetrySummaryResponse {
  return {
    range: '7d',
    retention_days: 30,
    since: '2026-12-18T00:00:00Z',
    turns: 728,
    success_turns: 720,
    input_tokens: 4_120_000,
    cached_input_tokens: 1_740_000,
    output_tokens: 618_000,
    total_tokens: 6_478_000,
    cost_usd: 0,
    api_equiv_usd: 14.82,
    avg_duration_ms: 2100,
    local_turn_ratio: 0.86,
    pricing_meta: {
      updated_at: '2026-12-24',
      stale: false,
      stale_after_days: 90,
      unmapped_models: ['legacy-eval-v1'],
    },
    buckets: [
      {
        key: 'agy',
        label: 'agy (Antigravity Cloud)',
        level: 'harness',
        lane: 'cloud',
        turns: 102,
        input_tokens: 1_820_000,
        cached_input_tokens: 1_120_000,
        output_tokens: 214_000,
        total_tokens: 3_154_000,
        cost_usd: 0,
        api_equiv_usd: 11.94,
        avg_duration_ms: 5800,
        children: [
          {
            key: 'gemini-4-neon-high',
            label: 'gemini-4-neon-high',
            level: 'model',
            lane: 'cloud',
            turns: 86,
            input_tokens: 1_540_000,
            cached_input_tokens: 960_000,
            output_tokens: 182_000,
            total_tokens: 2_682_000,
            cost_usd: 0,
            api_equiv_usd: 10.42,
            avg_duration_ms: 6200,
            children: [],
          },
          {
            key: '(unreported)',
            label: '(unreported)',
            level: 'model',
            lane: 'cloud',
            turns: 16,
            input_tokens: 280_000,
            cached_input_tokens: 160_000,
            output_tokens: 32_000,
            total_tokens: 472_000,
            cost_usd: 0,
            api_equiv_usd: 1.52,
            avg_duration_ms: 3400,
            children: [],
          },
        ],
      },
      {
        key: 'omp',
        label: 'omp (Local Inference)',
        level: 'harness',
        lane: 'local',
        turns: 626,
        input_tokens: 2_300_000,
        cached_input_tokens: 620_000,
        output_tokens: 404_000,
        total_tokens: 3_324_000,
        cost_usd: 0,
        api_equiv_usd: 2.88,
        avg_duration_ms: 1500,
        children: [
          {
            key: 'tiny',
            label: 'tiny · nanbeige4.3-3b',
            level: 'model',
            lane: 'local',
            turns: 316,
            input_tokens: 540_000,
            cached_input_tokens: 130_000,
            output_tokens: 92_000,
            total_tokens: 762_000,
            cost_usd: 0,
            api_equiv_usd: 0.34,
            avg_duration_ms: 700,
            children: [
              {
                key: 'hook:PromptProcessing',
                label: 'hook:PromptProcessing',
                level: 'agent',
                lane: 'local',
                turns: 204,
                input_tokens: 340_000,
                cached_input_tokens: 86_000,
                output_tokens: 58_000,
                total_tokens: 484_000,
                cost_usd: 0,
                api_equiv_usd: 0.21,
                avg_duration_ms: 800,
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

function makeAgent(overrides: Partial<AgentSession> = {}): AgentSession {
  return {
    id: overrides.id ?? 'session:lifeos-ops',
    pid: overrides.pid ?? 41892,
    source: overrides.source ?? 'session:lifeos-ops',
    type: overrides.type ?? 'rpc',
    llm: overrides.llm ?? 'chat',
    created_at: '2026-12-24T12:00:00Z',
    title: overrides.title ?? 'session:lifeos-ops',
    session_id: overrides.session_id ?? 'lifeos-ops',
    session_title: overrides.session_title ?? 'session:lifeos-ops',
    status: overrides.status ?? 'running',
    busy: overrides.busy ?? true,
    cwd: '/home/wuxxin/agent-shared/code/mypai',
    owner: 'gateway',
    peers_role: 'coordinator',
    approver: null,
    turn_count: 6,
    idle_remaining_s: null,
    start: '2026-12-24T12:00:00Z',
    ...overrides,
  };
}

describe('Phase 20 API clients & locked types', () => {
  beforeEach(() => {
    clearCsrfToken();
  });

  test('PimUiSnapshotResponse accepts optional degraded boolean', () => {
    const snap: PimUiSnapshotResponse = {
      configured: true,
      stale: false,
      degraded: true,
      generated_at: null,
      in_meeting: false,
      active_event: null,
      next_event: null,
      next_event_in_minutes: null,
      calendar: { today: [], upcoming: [] },
      mail: { unread_count: 0, envelopes: [] },
      contacts: { count: 0 },
      errors: { mail: 'auth failed' },
    };
    expect(snap.degraded).toBe(true);
  });

  test('fetchChatCommands calls GET /ui/chat/commands', async () => {
    let seenUrl = '';
    let seenMethod = '';
    const res = await fetchChatCommands({
      redirectOn401: false,
      fetchImpl: (async (input: RequestInfo | URL, init?: RequestInit) => {
        seenUrl = String(input);
        seenMethod = String(init?.method ?? 'GET');
        return new Response(JSON.stringify({ commands: makeCommands() }), { status: 200 });
      }) as typeof fetch,
    });
    expect(seenUrl).toBe('/ui/chat/commands');
    expect(seenMethod).toBe('GET');
    expect(res.commands).toHaveLength(4);
    expect(res.commands[0].name).toBe('/status');
  });

  test('steerSession sends POST /ui/sessions/steer with CSRF header and mode', async () => {
    setCsrfToken('csrf-test-token');
    let seenUrl = '';
    let seenMethod = '';
    let seenCsrf = '';
    let seenBody = '';
    const res = await steerSession(
      { target: 'session:lifeos-ops', message: 'Check CalDAV warnings', mode: 'follow_up' },
      {
        redirectOn401: false,
        fetchImpl: (async (input: RequestInfo | URL, init?: RequestInit) => {
          seenUrl = String(input);
          seenMethod = String(init?.method);
          seenCsrf = String((init?.headers as Record<string, string>)?.['X-CSRF-Token'] ?? '');
          seenBody = String(init?.body ?? '');
          return new Response(
            JSON.stringify({
              ok: true,
              target: 'session:lifeos-ops',
              mode: 'follow_up',
              detail: 'Queued follow-up',
            }),
            { status: 200 },
          );
        }) as typeof fetch,
      },
    );
    expect(seenUrl).toBe('/ui/sessions/steer');
    expect(seenMethod).toBe('POST');
    expect(seenCsrf).toBe('csrf-test-token');
    expect(JSON.parse(seenBody)).toEqual({
      target: 'session:lifeos-ops',
      message: 'Check CalDAV warnings',
      mode: 'follow_up',
    });
    expect(res.ok).toBe(true);
  });

  test('reorderBoardCards sends POST /ui/board/reorder with CSRF header and ordered_ids', async () => {
    setCsrfToken('csrf-reorder-token');
    let seenUrl = '';
    let seenCsrf = '';
    let seenBody = '';
    const res = await reorderBoardCards(['WK-2', 'WK-1'], {
      redirectOn401: false,
      fetchImpl: (async (input: RequestInfo | URL, init?: RequestInit) => {
        seenUrl = String(input);
        seenCsrf = String((init?.headers as Record<string, string>)?.['X-CSRF-Token'] ?? '');
        seenBody = String(init?.body ?? '');
        return new Response(JSON.stringify({ ok: true, cards: [] }), { status: 200 });
      }) as typeof fetch,
    });
    expect(seenUrl).toBe('/ui/board/reorder');
    expect(seenCsrf).toBe('csrf-reorder-token');
    expect(JSON.parse(seenBody)).toEqual({ ordered_ids: ['WK-2', 'WK-1'] });
    expect(res.ok).toBe(true);
  });
});

describe('Phase 20/21 #/chat zero-top-chrome, / autocomplete & inline slash cards', () => {
  test('renders unified zero-top-chrome chat with fused slash command shelf and active-descendant', async () => {
    ensureSvelteTestPlugin();
    const { default: ChatView } = await import('../src/components/ChatView.svelte');
    const { body } = render(ChatView, {
      props: {
        wide: true,
        initialCommands: makeCommands(),
        initialDraft: '/s',
      },
    });
    expect(body).toContain('data-unified-chat="true"');
    expect(body).toContain('data-layout="wide-5050"');
    // Zero top header chrome: no legacy Principal Chat H1 banner
    expect(body).not.toContain('Principal Chat</h1>');
    // Autocomplete filtered by `/s` matches /status, /steer, /system (not /mode)
    expect(body).toContain('aria-label="Slash commands"');
    expect(body).toContain('aria-activedescendant="slash-opt-0"');
    expect(body).toContain('/status');
    expect(body).toContain('/steer &lt;target> &lt;msg>');
    expect(body).toContain('HIGH-RISK');
    expect(body).not.toContain('/mode [auto|desktop|mobile|dnd]');
  });

  test('renders styled inline slash-command response cards ONLY for system/slash replies (never principal prompts)', async () => {
    ensureSvelteTestPlugin();
    const { default: ChatView } = await import('../src/components/ChatView.svelte');
    const turns: ChatTurn[] = [
      {
        id: 1,
        role: 'principal',
        source_channel: 'webui',
        content: '/status',
        created_at: '2026-12-24T14:18:00Z',
        attachments: [],
        kind: 'slash_command',
      },
      {
        id: 2,
        role: 'system',
        source_channel: 'webui',
        content: 'MyPAI Runtime Status — All Core Services Healthy',
        created_at: '2026-12-24T14:18:01Z',
        attachments: [],
        kind: 'slash_command',
        slash_command: '/status',
        metadata: {
          fields: [{ label: 'Gateway', value: 'healthy :22085', tone: 'ok' }],
          footer: 'Shared slash registry across Signal, WebUI, and TTY.',
        },
      },
      {
        id: 3,
        role: 'principal',
        source_channel: 'webui',
        content: '/ps',
        created_at: '2026-12-24T14:19:00Z',
        attachments: [],
      },
      {
        id: 4,
        role: 'system',
        source_channel: 'webui',
        content: '2 live sessions',
        created_at: '2026-12-24T14:19:01Z',
        attachments: [],
      },
    ];
    const { body } = render(ChatView, {
      props: {
        initialTurns: turns,
        wide: true,
      },
    });
    expect(body).toContain('data-slash-card="true"');
    expect(body).toContain('SLASH · /status');
    expect(body).toContain('0 LLM');
    expect(body).toContain('healthy :22085');
    expect(body).toContain('Shared slash registry across Signal, WebUI, and TTY.');
    // Graceful detection for system reply right after `/ps`
    expect(body).toContain('SLASH · /ps');
    // Principal prompts render as principal bubbles, never as slash response cards
    const principalBubbles = body.match(/data-bubble-role="principal"/g) ?? [];
    expect(principalBubbles).toHaveLength(2);
    const slashCards = body.match(/data-slash-card="true"/g) ?? [];
    expect(slashCards).toHaveLength(2);
  });
});

describe('Phase 20 #/sessions pricing, (unreported), hook call tree & steer popover', () => {
  test('SessionsUsageStrip renders compact Est. API, actual spend, warning pill, and (unreported) badge without internal endpoint noise', async () => {
    ensureSvelteTestPlugin();
    const { default: SessionsUsageStrip } = await import(
      '../src/components/SessionsUsageStrip.svelte'
    );
    const summary = makeTelemetrySummary();
    const { body } = render(SessionsUsageStrip, {
      props: {
        summary,
        range: '7d',
        initialBreakdownMode: 'all',
      },
    });
    expect(body).toContain('$14.82 eq ($0)');
    expect(body).not.toContain('SSOT pricing.yml');
    expect(body).not.toContain('GET /ui/telemetry/summary');
    expect(body).toContain('1 unmapped model: legacy-eval-v1');
    expect(body).toContain('Est. API');
    expect(body).toContain('$10.42');
    expect(body).toContain('(unreported)');
    expect(body).toContain('italic');
    expect(body).toContain('hook:PromptProcessing');
    expect(body).toContain('$0.21');

    // Stale warning renders when pricing_meta.stale is true and unmapped is empty
    const staleBody = render(SessionsUsageStrip, {
      props: {
        summary: makeTelemetrySummary({
          pricing_meta: {
            updated_at: '2026-08-01',
            stale: true,
            stale_after_days: 90,
            unmapped_models: [],
          },
        }),
        range: '7d',
      },
    }).body;
    expect(staleBody).toContain('pricing stale (>90d)');

    // No warning pill when fresh and zero unmapped models
    const cleanBody = render(SessionsUsageStrip, {
      props: {
        summary: makeTelemetrySummary({
          pricing_meta: {
            updated_at: '2026-12-24',
            stale: false,
            stale_after_days: 90,
            unmapped_models: [],
          },
        }),
        range: '7d',
      },
    }).body;
    expect(cleanBody).not.toContain('role="status"');
  });

  test('CallTreeBranch nests hook:<HookName> child turns under parent session turn', async () => {
    ensureSvelteTestPlugin();
    const { default: CallTreeBranch } = await import('../src/components/CallTreeBranch.svelte');
    const turns: NormalizedTurn[] = [
      {
        kind: 'rpc',
        call_id: 'CL-parent',
        short_id: 'CL-par',
        parent_call_id: null,
        runner: 'omp-rpc',
        lane: 'local',
        source: 'session:lifeos-ops',
        caller_type: 'session',
        client_id: null,
        model: 'chat',
        resolved_model: 'qwen3.6-35b-a3b',
        title: 'Morning PIM check',
        harness_call: 'omp-rpc',
        session_id: 'lifeos-ops',
        session_name: 'lifeos-ops',
        status: 'done',
        input_tokens: 12000,
        cached_input_tokens: 2800,
        output_tokens: 600,
        tool_calls: 2,
        duration_ms: 4200,
        cost_usd: 0,
        api_equiv_usd: 0.018,
        error_summary: null,
        started_at: '2026-12-24T14:22:00Z',
      },
      {
        kind: 'oneoff',
        call_id: 'CL-hook-1',
        short_id: 'CL-hk1',
        parent_call_id: 'CL-parent',
        runner: 'claude-shim',
        lane: 'local',
        source: 'hook:PromptProcessing',
        caller_type: 'hook',
        client_id: null,
        model: '(unreported)',
        resolved_model: '(unreported)',
        title: 'PromptProcessing',
        harness_call: 'hook:PromptProcessing',
        session_id: 'lifeos-ops',
        session_name: null,
        status: 'done',
        input_tokens: 1200,
        cached_input_tokens: 0,
        output_tokens: 120,
        tool_calls: null,
        duration_ms: 900,
        cost_usd: 0,
        api_equiv_usd: 0.0002,
        error_summary: null,
        started_at: '2026-12-24T14:22:01Z',
      },
    ];
    const roots = buildCallTree(turns);
    expect(roots).toHaveLength(1);
    expect(roots[0].children).toHaveLength(1);

    const { body } = render(CallTreeBranch, {
      props: {
        node: roots[0],
        nowMs: Date.parse('2026-12-24T14:25:00Z'),
      },
    });
    expect(body).toContain('session:lifeos-ops');
    expect(body).toContain('data-hook-child="true"');
    expect(body).toContain('hook:PromptProcessing');
    expect(body).toContain('(unreported)');
    expect(body).toContain('eq $0.0002');

    // Expanded CallTreeBranch shows turn details and omits empty local-router placeholder
    const { body: expandedEmpty } = render(CallTreeBranch, {
      props: {
        node: roots[0],
        nowMs: Date.parse('2026-12-24T14:25:00Z'),
        expandedCallId: roots[0].turn.call_id,
        requestsByCallId: { [roots[0].turn.call_id]: [] },
      },
    });
    expect(expandedEmpty).not.toContain('No linked local-router requests');
    expect(expandedEmpty).toContain(roots[0].turn.call_id);

    // When local-router sub-requests exist, they are rendered clearly under Local-router calls
    const { body: expandedWithReqs } = render(CallTreeBranch, {
      props: {
        node: roots[0],
        nowMs: Date.parse('2026-12-24T14:25:00Z'),
        expandedCallId: roots[0].turn.call_id,
        requestsByCallId: {
          [roots[0].turn.call_id]: [
            {
              id: 1,
              model: 'llama.cpp/chat',
              resolved_model: 'qwen3.8-flash-next',
              endpoint: 'POST /v1/chat/completions',
              status_code: 200,
              tok_per_sec: 48.2,
              duration_ms: 1400,
            },
          ],
        },
      },
    });
    expect(expandedWithReqs).toContain('Local-router calls (1)');
    expect(expandedWithReqs).toContain('48.2 tok/s');
  });

  test('SessionsView renders formal lifecycle roster + Live/Abort actions and docks inline Steer inside SessionLivePane', async () => {
    ensureSvelteTestPlugin();
    const { default: SessionsView } = await import('../src/components/SessionsView.svelte');
    const agents: AgentSession[] = [
      makeAgent({ id: 'session:lifeos-ops', source: 'session:lifeos-ops', type: 'rpc' }),
      makeAgent({
        id: 'pid:91234',
        pid: 91234,
        source: 'omp',
        type: 'interactive-terminal',
        title: 'omp-terminal',
        status: 'active',
        busy: false,
      }),
      makeAgent({
        id: 'agy:interactive',
        pid: null,
        source: 'agy',
        type: 'cloud',
        title: 'agy:interactive',
        status: 'running',
        busy: true,
      }),
      makeAgent({
        id: 'dagu:build-cloud:run-1',
        pid: null,
        source: 'dagu:build-cloud',
        type: 'workflow',
        title: 'build-cloud',
        status: 'running',
        busy: true,
      }),
      makeAgent({
        id: 'pulse',
        pid: null,
        source: 'pulse',
        type: 'daemon',
        title: 'pulse',
        status: 'active',
        busy: false,
      }),
    ];

    const { body } = render(SessionsView, {
      props: {
        initialAgents: agents,
        initialSummary: makeTelemetrySummary(),
        initialRightTab: 'live',
        initialLiveTarget: { kind: 'rpc', sessionName: 'lifeos-ops', title: 'session:lifeos-ops' },
        initialLiveRpc: {
          session_name: 'lifeos-ops',
          status: 'running',
          tools: [],
          events: [],
          thinking_preview: 'Working…',
          read_only: true,
          steerable: true,
          steer_target: 'session:lifeos-ops',
        } as unknown as import('../src/lib/types').SessionLiveRpcResponse,
      },
    });
    expect(body).toContain('aria-label="Live view session:lifeos-ops"');
    expect(body).toContain('aria-label="Abort session:lifeos-ops"');
    expect(body).not.toContain('aria-label="Abort agy:interactive"');
    expect(body).not.toContain('aria-label="Abort pulse"');
    expect(body).toContain('live-inline-steer-bar');
    expect(body).toContain('Steer');
    expect(body).toContain('Follow-up');
    expect(body).toContain('Send ↵');
  });

  test('SessionLivePane stays strictly Read-Only with zero steer/abort/submit controls when steerable is false', async () => {
    ensureSvelteTestPlugin();
    const { default: SessionLivePane } = await import('../src/components/SessionLivePane.svelte');
    const { body } = render(SessionLivePane, {
      props: {
        target: { kind: 'rpc', sessionName: 'lifeos-ops', title: 'session:lifeos-ops' },
        initialRpc: {
          session_name: 'lifeos-ops',
          status: 'running',
          tools: [],
          events: [],
          thinking_preview: 'Checking calendar…',
          read_only: true,
        },
      },
    });
    expect(body).toContain('READ-ONLY');
    expect(body).not.toContain('live-inline-steer-bar');
    expect(body).not.toContain('<input');
    expect(body).not.toContain('<textarea');
    expect(body).not.toContain('<form');
  });
});

describe('Phase 20 #/board search, sort, whole-header collapse, quick actions & reorder', () => {
  test('renders toolbar, whole-header collapse, quick actions, and backlog reorder controls', async () => {
    ensureSvelteTestPlugin();
    const { default: BoardView } = await import('../src/components/BoardView.svelte');
    const cards: BoardCard[] = [
      makeBoardCard({ id: 'WK-1', short_id: 'WK-0431', status: 'ideas', title: 'Idea card' }),
      makeBoardCard({
        id: 'WK-2',
        short_id: 'WK-0429',
        status: 'backlog',
        priority: 1,
        title: 'First backlog card',
      }),
      makeBoardCard({
        id: 'WK-3',
        short_id: 'WK-0430',
        status: 'backlog',
        priority: 2,
        title: 'Second backlog card',
      }),
      makeBoardCard({
        id: 'WK-4',
        short_id: 'WK-0427',
        status: 'needs_plan_approval',
        needs_plan_approval: true,
        plan_approved: false,
        title: 'Plan waiting card',
      }),
      makeBoardCard({
        id: 'WK-5',
        short_id: 'WK-0425',
        status: 'review',
        plan_approved: true,
        title: 'Review ready card',
      }),
      makeBoardCard({
        id: 'WK-6',
        short_id: 'WK-0420',
        status: 'parked',
        title: 'Parked card',
      }),
    ];

    const { body } = render(BoardView, {
      props: {
        initialCards: cards,
      },
    });

    // Toolbar controls
    expect(body).toContain('aria-label="Search board cards"');
    expect(body).toContain('aria-label="Sort board cards"');
    expect(body).toContain('Priority');
    expect(body).toContain('Newest');
    expect(body).toContain('Updated');
    expect(body).toContain('aria-label="Filter by privacy scope"');
    expect(body).toContain('board-wip-pill');

    // Urgency-ordered pipeline group toggles + collapsed archive footer
    expect(body).toContain('aria-label="Toggle Needs You group"');
    expect(body).toContain('aria-label="Toggle Backlog group"');
    expect(body).toContain('aria-label="Toggle Ideas group"');
    expect(body).toContain('data-testid="board-parked-toggle"');
    expect(body).toContain('data-testid="board-shipped-toggle"');
    expect(body).toContain('aria-label="Toggle Parked group"');
    expect(body).toContain('aria-label="Toggle Shipped group"');

    // Quick-action buttons
    expect(body).toContain('>Promote<');
    expect(body).toContain('>Approve Plan<');
    expect(body).toContain('>Ship<');
    expect(body).toContain('>Park<');

    // Subtle backlog reorder buttons
    expect(body).toContain('aria-label="Move WK-0429 up"');
    expect(body).toContain('aria-label="Move WK-0429 down"');
    expect(body).toContain('aria-label="Move WK-0430 up"');
    expect(body).toContain('aria-label="Move WK-0430 down"');
  });

  test('filters cards by WK- ID or summary text and disables reorder while filtered', async () => {
    ensureSvelteTestPlugin();
    const { default: BoardView } = await import('../src/components/BoardView.svelte');
    const cards: BoardCard[] = [
      makeBoardCard({
        id: 'WK-10',
        short_id: 'WK-0431',
        status: 'backlog',
        title: 'Normalize aliases',
        description: 'Collapse llama.cpp prefixes',
      }),
      makeBoardCard({
        id: 'WK-11',
        short_id: 'WK-0499',
        status: 'backlog',
        title: 'Unrelated task',
        description: 'Something else',
      }),
    ];

    const { body } = render(BoardView, {
      props: {
        initialCards: cards,
        initialSearch: 'WK-0431',
      },
    });

    expect(body).toContain('WK-0431');
    expect(body).not.toContain('WK-0499');
    expect(body).toContain('Clear search/filters &amp; sort by Priority to reorder');
  });

  test('matchesSessionFilter matches dagu:<dag>:<run_id> roster filter to workflow:<dag> turns', async () => {
    const { matchesSessionFilter } = await import('../src/lib/telemetry');
    const base = {
      call_id: 'CL-1',
      parent_call_id: null,
      source: 'workflow:build-local',
      caller_type: 'workflow',
      client_id: 'dagu',
      lane: 'local' as const,
      runner: 'omp-call',
      model: 'llama.cpp/chat',
      resolved_model: 'llama.cpp/chat',
      session_id: null as string | null,
      session_name: null,
      title: 'WK-7d4c · build-local',
      harness_call: 'omp-call --local --lifeos --workflow',
      status: 'running' as const,
      input_tokens: 1200,
      cached_input_tokens: 900,
      output_tokens: 120,
      total_tokens: 1320,
      duration_ms: 4200,
      cost_usd: 0,
      error_summary: null,
      tool_count: 2,
      started_at: '2027-01-01T02:44:48Z',
      finished_at: null,
      kind: 'oneoff' as const,
      root_session_class: 'workflow' as const,
      metadata: {},
    };
    expect(matchesSessionFilter(base, 'dagu:build-local:wb-01a2cf22-1234')).toBe(true);
    expect(matchesSessionFilter(base, 'dagu:plan-local:wb-01a2cf22-1234')).toBe(false);
    expect(
      matchesSessionFilter(
        { ...base, session_id: 'dagu:build-local:wb-01a2cf22-1234' },
        'dagu:build-local:wb-01a2cf22-1234',
      ),
    ).toBe(true);
  });

  test('resolveFinishedLiveTarget exposes Live View targets for completed Dagu and RPC runs', async () => {
    const { resolveFinishedLiveTarget } = await import('../src/lib/telemetry');
    expect(
      resolveFinishedLiveTarget({
        agent_id: 'dagu:build-local:wb-01a2cf22-1234',
        session_id: 'dagu:build-local:wb-01a2cf22-1234',
        source: 'workflow:build-local',
        harness_call: 'omp-call --local --lifeos --workflow',
        title: 'WK-7d4c · build-local',
        session_size_bytes: 1024,
        model: 'llama.cpp/chat',
        resolved_model: 'qwen3.8-flash-next',
        status: 'done',
        duration_ms: 12000,
        finished_at: '2027-01-01T02:56:50Z',
        total_tokens: 15000,
        cost_usd: 0,
        call_id: 'CL-1',
      }),
    ).toEqual({
      kind: 'dagu',
      dagName: 'build-local',
      runId: 'wb-01a2cf22-1234',
      title: 'WK-7d4c · build-local',
    });

    expect(
      resolveFinishedLiveTarget({
        agent_id: 'uuid-1',
        session_id: 'uuid-1',
        source: 'session:principal-chat',
        harness_call: 'lifeos --rpc --name principal-chat',
        title: 'principal-chat',
        session_size_bytes: null,
        model: 'chat',
        resolved_model: 'chat',
        status: 'done',
        duration_ms: 5000,
        finished_at: '2027-01-01T02:35:00Z',
        total_tokens: 8000,
        cost_usd: 0,
        call_id: 'CL-2',
      }),
    ).toEqual({
      kind: 'rpc',
      sessionName: 'principal-chat',
      title: 'session:principal-chat',
    });
  });
});
