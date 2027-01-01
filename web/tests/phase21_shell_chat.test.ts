import { beforeEach, describe, expect, test } from 'bun:test';
import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { compile, compileModule, preprocess } from 'svelte/compiler';
import { render } from 'svelte/server';
import ts from 'typescript';
import {
  abortSession,
  clearCsrfToken,
  fetchWeeklyRollups,
  hostMediaControl,
  setCsrfToken,
  updateChatSettings,
} from '../src/lib/api';
import { applyChatSseEvent, patchPresenceFromSse } from '../src/lib/reconcile';
import {
  DEFAULT_VIEW,
  ROUTE_VIEWS,
  detectDropdownSurface,
  isWideViewport,
  parseHashRoute,
} from '../src/lib/router';
import type { ChatTurn, OverviewResponse, SlashCommandSpec } from '../src/lib/types';

let sveltePluginRegistered = false;
function ensureSvelteTestPlugin(): void {
  if (sveltePluginRegistered) return;
  sveltePluginRegistered = true;
  Bun.plugin({
    name: 'svelte5-ssr-phase21-test-loader',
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

function makeSampleCommands(): SlashCommandSpec[] {
  return [
    {
      name: '/status',
      aliases: ['/st'],
      usage: '/status',
      summary: 'System & daemon health',
      category: 'Status',
      surfaces: ['webui', 'signal'],
    },
    {
      name: '/steer',
      aliases: [],
      usage: '/steer <target> <msg>',
      summary: 'Steer a live session',
      category: 'Sessions',
      surfaces: ['webui', 'signal'],
    },
    {
      name: '/wish',
      aliases: [],
      usage: '/wish [note]',
      summary: 'Capture UI wish (FB-)',
      category: 'Board',
      surfaces: ['webui', 'signal'],
    },
    {
      name: '/friction',
      aliases: [],
      usage: '/friction [on|off]',
      summary: 'Toggle friction capture',
      category: 'Status',
      surfaces: ['webui', 'signal'],
    },
  ];
}

function makeOverviewForHostPanel(overrides?: Partial<OverviewResponse>): OverviewResponse {
  return {
    generated_at: '2026-12-28T01:00:00Z',
    last_event_ts: '2026-12-28T01:00:00Z',
    include_host: true,
    status_summary: {
      running: 1,
      running_workflows: 0,
      idle: 2,
      unread_informs: 0,
      open_approvals: 0,
      open_asks: 0,
    },
    status_ribbon: '',
    counts: {},
    board: {
      cards: [],
      counts: {},
      wip: {},
      attention_count: 0,
      in_flight_count: 0,
      active_count: 0,
    },
    chat: { friction_capture_enabled: false },
    daemons: {
      gateway: { ok: true, db: true, sse_connected: true, uptime_s: 3600, url: 'http://127.0.0.1:22085' },
      local_router: { ok: true, models: 6, latency_ms: 4, url: 'http://127.0.0.1:21080/ui' },
      dagu: { ok: true, active_runs: 0, latency_ms: 8, url: 'http://127.0.0.1:20890', proxy_url: '/dagu/' },
      pulse: { ok: true, latency_ms: 5, url: '/pulse/' },
      syncthing: { ok: true, latency_ms: 10, url: 'http://127.0.0.1:8384' },
    },
    inference: {
      ok: true,
      latency_ms: 4,
      count: 6,
      models: [],
      ui_url: 'http://127.0.0.1:21080/ui',
      base_url: 'http://127.0.0.1:21080/v1',
    },
    host: {
      mypai: null,
      local_inference: null,
      procs: null,
      local_inference_procs: null,
      inference_host: {
        gpus: [
          {
            card: 'card1',
            name: 'RX 7900 XTX',
            vram_used_mib: 18432,
            vram_total_mib: 24576,
            temp_edge_c: 54,
            gpu_busy_percent: 32,
          },
        ],
      },
      inference_router: null,
      mobile_devices: null,
      mobile_presence: null,
    },
    presence: {
      routing_mode: 'auto',
      preferred_channel: 'desktop',
      interactive_target: 'desktop',
      last_interaction_surface: 'gnome-webview',
      last_interaction_at: '2026-12-28T00:55:00Z',
      desktop_bridge_connected: true,
      desktop_active: true,
      desktop_locked: false,
      desktop_dnd: false,
      manual_dnd: false,
      burst_dnd: false,
      in_meeting: true,
      in_silent_hours: true,
      high_risk_bypass_silent_hours: true,
      messenger_silent_hours: {
        enabled: true,
        start: '23:00',
        end: '07:30',
        timezone: 'Europe/Berlin',
        active: true,
        next_change_at: '2026-12-28T06:30:00Z',
      },
      mobile_available: true,
      mobile_connected_count: 1,
      device_name: 'Pixel 9 Pro',
      battery_level: 84,
      battery_charging: true,
      phone_call_active: true,
      call_state: 'talking',
      desktop_music: {
        status: 'playing',
        player: 'spotify',
        title: 'Midnight Echo',
        artist: 'Synth Wave',
      },
      mic_recording: {
        active: true,
        mode: 'live_voice',
      },
    },
    mobile_presence: {
      device_name: 'Pixel 9 Pro',
      phone_call_active: true,
      call_state: 'talking',
    },
    last_interaction_channel: 'desktop',
    work_complete_enabled: true,
    agents: [],
    informs: [],
    asks: [],
    approvals: [],
    open_requests: [],
    recent_history: [],
    decision_audit: [],
    events: [],
    telemetry: [],
    oneoffs: [],
    ...overrides,
  };
}

describe('Phase 21 Router, Viewport & Legacy Deletion Gates', () => {
  test('defaults to chat, redirects #/attention -> #/chat, supports #/bio and ?surface=dropdown', () => {
    expect(DEFAULT_VIEW).toBe('chat');
    expect(ROUTE_VIEWS).toEqual(['sessions', 'chat', 'board', 'pim', 'host']);

    const att = parseHashRoute('#/attention');
    expect(att.view).toBe('chat');
    expect(att.redirectedFrom).toBe('attention');
    expect(att.params.get('pane')).toBe('inbox');

    const bio = parseHashRoute('#/bio');
    expect(bio.view).toBe('pim');
    expect(bio.params.get('tab')).toBe('bio');

    expect(detectDropdownSurface('?surface=dropdown', '#/chat')).toBe(true);
    expect(detectDropdownSurface('', '#/chat?surface=dropdown')).toBe(true);
    expect(detectDropdownSurface('', '#/chat')).toBe(false);

    expect(isWideViewport(1280, 800)).toBe(true);
    expect(isWideViewport(1180, 1000)).toBe(true);
    expect(isWideViewport(1179, 800)).toBe(false);
    expect(isWideViewport(1200, 1100)).toBe(false);
  });

  test('all 5 Track 3 legacy components are deleted on disk', () => {
    const dir = join(import.meta.dir, '..', 'src', 'components');
    expect(existsSync(join(dir, 'HeaderBar.svelte'))).toBe(false);
    expect(existsSync(join(dir, 'AttentionView.svelte'))).toBe(false);
    expect(existsSync(join(dir, 'HostDrawer.svelte'))).toBe(false);
    expect(existsSync(join(dir, 'ChatLiveTraceOverlay.svelte'))).toBe(false);
    expect(existsSync(join(dir, 'VoiceModePanel.svelte'))).toBe(false);
  });
});

describe('Phase 21 BottomDock zero-value suppression, status priority & dropdown Full link', () => {
  test('hides all zero-value badges and omits permanent shortcut walls', async () => {
    ensureSvelteTestPlugin();
    const { default: BottomDock } = await import('../src/components/BottomDock.svelte');
    const { body } = render(BottomDock, {
      props: {
        activeView: 'chat',
        isDropdown: false,
        openApprovalsCount: 0,
        openAsksCount: 0,
        unreadInformsCount: 0,
        boardAttentionCount: 0,
        pimUnreadCount: 0,
        runningSessionsCount: 0,
        stalledSessionsCount: 0,
        urgentCount: 0,
        streamTone: 'idle',
      },
    });
    expect(body).not.toContain('data-counter="ap"');
    expect(body).not.toContain('data-counter="ak"');
    expect(body).not.toContain('data-counter="in"');
    expect(body).not.toContain('data-badge="board"');
    expect(body).not.toContain('data-badge="pim"');
    expect(body).not.toContain('data-badge="sessions-running"');
    expect(body).not.toContain('data-dropdown-full="true"');
    expect(body).toContain('data-status-pill="dim"');
    expect(body).toContain('Idle');
    expect(body).not.toContain('Alt+Shift+1..4');
  });

  test('renders non-zero badges, Rose > Amber > Emerald priority, and ↗ Full in dropdown mode', async () => {
    ensureSvelteTestPlugin();
    const { default: BottomDock } = await import('../src/components/BottomDock.svelte');

    const stalledRes = render(BottomDock, {
      props: {
        activeView: 'chat',
        isDropdown: true,
        openApprovalsCount: 2,
        openAsksCount: 1,
        unreadInformsCount: 3,
        boardAttentionCount: 2,
        pimUnreadCount: 4,
        stalledSessionsCount: 1,
        runningSessionsCount: 2,
      },
    });
    expect(stalledRes.body).toContain('data-counter="ap"');
    expect(stalledRes.body).toContain('data-counter="ak"');
    expect(stalledRes.body).toContain('data-counter="in"');
    expect(stalledRes.body).toContain('data-badge="board"');
    expect(stalledRes.body).toContain('data-badge="pim"');
    expect(stalledRes.body).toContain('data-badge="sessions-stalled"');
    expect(stalledRes.body).toContain('data-status-pill="rose"');
    expect(stalledRes.body).toContain('1 stalled');
    expect(stalledRes.body).toContain('data-dropdown-full="true"');
    expect(stalledRes.body).toContain('↗ Full');

    const waitingRes = render(BottomDock, {
      props: {
        openApprovalsCount: 1,
        openAsksCount: 2,
        stalledSessionsCount: 0,
        urgentCount: 0,
        runningSessionsCount: 1,
      },
    });
    expect(waitingRes.body).toContain('data-status-pill="amber"');
    expect(waitingRes.body).toContain('Waiting on you (3)');

    const runningRes = render(BottomDock, {
      props: {
        openApprovalsCount: 0,
        openAsksCount: 0,
        stalledSessionsCount: 0,
        urgentCount: 0,
        runningSessionsCount: 2,
      },
    });
    expect(runningRes.body).toContain('data-status-pill="emerald"');
    expect(runningRes.body).toContain('2 running');
  });
});

describe('Phase 21 HostPanel 7 presence signals, MPRIS controls & zero VRAM duplication', () => {
  test('Tab 1 Presence renders all 4 ordered domains + 7 signals and omits GPU VRAM bars', async () => {
    ensureSvelteTestPlugin();
    const { default: HostPanel } = await import('../src/components/HostPanel.svelte');
    const overview = makeOverviewForHostPanel();
    const { body } = render(HostPanel, {
      props: {
        initialOpen: true,
        initialTab: 'presence',
        initialOverview: overview,
        wide: true,
      },
    });
    expect(body).toContain('Host &amp; Presence');
    expect(body).toContain('data-host-tab="presence"');
    // Domain 1: Routing + Last Chat Interaction + Silent Hours
    expect(body).toContain('Console');
    expect(body).toContain('23:00–07:30');
    expect(body).toContain('High-risk bypass: ON');
    // Domain 2: Desktop DND & Session + Mobile & Call
    expect(body).toContain('Active (Unlocked)');
    expect(body).toContain('In Meeting');
    expect(body).toContain('Pixel 9 Pro');
    expect(body).toContain('data-call-active="true"');
    expect(body).toContain('IN CALL · talking');
    // Domain 3: Desktop Music MPRIS + Mic Recording Indigo
    expect(body).toContain('data-music-status="playing"');
    expect(body).toContain('Midnight Echo');
    expect(body).toContain('data-mpris-action="play_pause"');
    expect(body).toContain('data-mpris-action="next"');
    expect(body).toContain('data-mic-recording="active"');
    expect(body).toContain('Recording: Live Voice');
    // Domain 4: 5 Daemon LEDs + Sign Out
    expect(body).toContain('Gateway');
    expect(body).toContain('Router');
    expect(body).toContain('/dagu/ ↗');
    expect(body).toContain('/pulse/ ↗');
    expect(body).toContain('Syncthing');
    expect(body).toContain('Sign Out');
    // §2.4 Zero Cross-Tab Duplication: GPU VRAM stays strictly in Tab 2 Inference
    expect(body).not.toContain('RX 7900 XTX');
    expect(body).not.toContain('VRAM');

    // Tab 2 Inference renders the GPU VRAM telemetry
    const infRes = render(HostPanel, {
      props: {
        initialOpen: true,
        initialTab: 'inference',
        initialOverview: overview,
        wide: true,
      },
    });
    expect(infRes.body).toContain('data-host-tab="inference"');
    expect(infRes.body).toContain('RX 7900 XTX');
    expect(infRes.body).toContain('VRAM');

    // Tab 3 System & Processes does NOT duplicate Sign Out
    const sysRes = render(HostPanel, {
      props: {
        initialOpen: true,
        initialTab: 'system',
        initialOverview: overview,
        wide: true,
      },
    });
    expect(sysRes.body).not.toContain('Sign Out');

    // Integrated Console (dropdown surface) hides Sign Out completely (ephemeral auto-ticket session)
    const { appStore } = await import('../src/lib/store.svelte');
    const prevDropdown = appStore.isDropdownSurface;
    appStore.isDropdownSurface = true;
    try {
      const ddRes = render(HostPanel, {
        props: {
          initialOpen: true,
          initialTab: 'routing',
          initialOverview: overview,
          wide: true,
        },
      });
      expect(ddRes.body).not.toContain('Sign Out');
    } finally {
      appStore.isDropdownSurface = prevDropdown;
    }
  });
});

describe('Phase 21 API clients (MPRIS media, session abort, chat settings, weekly rollups)', () => {
  beforeEach(() => {
    clearCsrfToken();
    setCsrfToken('csrf-phase21-token');
  });

  test('sends CSRF-protected POSTs to /ui/host/media, /ui/sessions/abort, /ui/chat/settings and GET /ui/telemetry/weekly', async () => {
    const seen: Array<{ url: string; method: string; csrf?: string; body?: unknown }> = [];
    const mockFetch = (async (url: string | URL | Request, init?: RequestInit) => {
      const headers = (init?.headers ?? {}) as Record<string, string>;
      seen.push({
        url: String(url),
        method: String(init?.method ?? 'GET'),
        csrf: headers['X-CSRF-Token'],
        body: init?.body ? JSON.parse(String(init.body)) : undefined,
      });
      return new Response(JSON.stringify({ ok: true, friction_capture_enabled: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as unknown as typeof fetch;

    await hostMediaControl('play_pause', 'spotify', { fetchImpl: mockFetch, redirectOn401: false });
    await abortSession('session:principal-chat', { fetchImpl: mockFetch, redirectOn401: false });
    await updateChatSettings({ friction_capture_enabled: true }, { fetchImpl: mockFetch, redirectOn401: false });
    await fetchWeeklyRollups(52, { fetchImpl: mockFetch, redirectOn401: false });

    expect(seen).toEqual([
      {
        url: '/ui/host/media',
        method: 'POST',
        csrf: 'csrf-phase21-token',
        body: { action: 'play_pause', player: 'spotify' },
      },
      {
        url: '/ui/sessions/abort',
        method: 'POST',
        csrf: 'csrf-phase21-token',
        body: { target: 'session:principal-chat' },
      },
      {
        url: '/ui/chat/settings',
        method: 'POST',
        csrf: 'csrf-phase21-token',
        body: { friction_capture_enabled: true },
      },
      {
        url: '/ui/telemetry/weekly?weeks=52',
        method: 'GET',
        csrf: undefined,
        body: undefined,
      },
    ]);
  });
});

describe('Phase 21 Unified Chat: FB-01a2aad5 slash popover, folded turns, starters & SSE reducers', () => {
  test('FB-01a2aad5: capture-phase Tab/Enter/Arrow/Esc handling, whitespace tolerance, and aria-activedescendant', async () => {
    ensureSvelteTestPlugin();
    const chatSrc = readFileSync(
      join(import.meta.dir, '..', 'src', 'components', 'ChatView.svelte'),
      'utf8',
    );
    expect(chatSrc).toContain('onkeydowncapture={handleComposerKeydownCapture}');
    expect(chatSrc).toContain('aria-activedescendant={activeSlashOptionId}');
    expect(chatSrc).toContain("ev.key === 'Tab'");
    expect(chatSrc).toContain('ev.stopPropagation()');
    expect(chatSrc).toContain("function commandRequiresArgs(cmd: SlashCommandSpec): boolean {\n    return cmd.usage.includes('<');");
    expect(chatSrc).toContain("ev.code === 'NumpadEnter'");
    expect(chatSrc).toContain('ev.keyCode === 13');
    expect(chatSrc).toContain('onbeforeinput={handleComposerBeforeInput}');
    expect(chatSrc).toContain('matchesCommandOrAlias(draft, cmd)');
    expect(chatSrc).toContain('void handleSubmit(undefined, cmd.name)');
    expect(chatSrc).toContain("scrollIntoView({ block: 'nearest' })");
    expect(chatSrc).toContain('lastContainerHeight');

    const appSrc = readFileSync(join(import.meta.dir, '..', 'src', 'App.svelte'), 'utf8');
    expect(appSrc).toContain('handleDropdownExternalLinkClick');
    expect(appSrc).toContain("action: 'open_external'");

    const dockSrc = readFileSync(
      join(import.meta.dir, '..', 'src', 'components', 'BottomDock.svelte'),
      'utf8',
    );
    expect(dockSrc).toContain("action: 'open_full'");

    const storeSrc = readFileSync(
      join(import.meta.dir, '..', 'src', 'lib', 'store.svelte.ts'),
      'utf8',
    );
    expect(storeSrc).toContain("lowerTrimmed === '/hotkeys' || lowerTrimmed === '/keys'");

    const { default: ChatView } = await import('../src/components/ChatView.svelte');
    // Leading whitespace before `/st` still opens slash shelf cleanly
    const { body } = render(ChatView, {
      props: {
        wide: true,
        initialCommands: makeSampleCommands(),
        initialDraft: '  /st',
      },
    });
    expect(body).toContain('id="slash-command-listbox"');
    expect(body).toContain('aria-activedescendant="slash-opt-0"');
    expect(body).toContain('/status');
    expect(body).not.toContain('GET /ui/chat/commands');
  });

  test('renders folded action_resolution & inform_ack 1-line pills, STARTER badge, and 0px idle trace', async () => {
    ensureSvelteTestPlugin();
    const { default: ChatView } = await import('../src/components/ChatView.svelte');
    const turns: ChatTurn[] = [
      {
        id: 10,
        role: 'assistant',
        source_channel: 'webui',
        content: 'Good morning! Here is your brief.',
        created_at: '2026-12-28T07:00:00Z',
        attachments: [],
        kind: 'starter',
        metadata: { topic: 'morning-brief' },
      },
      {
        id: 11,
        role: 'system',
        source_channel: 'webui',
        content: 'Approved AP-4f12 (Deploy local-inference)',
        created_at: '2026-12-28T07:05:00Z',
        attachments: [],
        kind: 'action_resolution',
        ref_entity_id: 'AP-01950000-0000-7000-8000-000000004f12',
      },
      {
        id: 12,
        role: 'system',
        source_channel: 'webui',
        content: 'PIM sync completed (0 errors)',
        created_at: '2026-12-28T07:06:00Z',
        attachments: [],
        kind: 'inform_ack',
        ref_entity_id: 'IN-01950000-0000-7000-8000-000000009a1b',
      },
    ];
    const { body } = render(ChatView, {
      props: {
        wide: true,
        initialTurns: turns,
        initialTraceOpen: false,
      },
    });
    expect(body).toContain('STARTER');
    expect(body).toContain('morning-brief');
    expect(body).toContain('data-folded-turn="action_resolution"');
    expect(body).toContain('AP-4f12');
    expect(body).toContain('data-folded-turn="inform_ack"');
    expect(body).toContain('IN-9a1b');
    expect(body).toContain('0 LLM');
    expect(body).toContain('Discuss');
    // Idle trace collapses cleanly to 0px (not rendered when idle)
    expect(body).not.toContain('data-live-trace-pane="true"');
  });

  test('ChatAudioDock renders Talk + Listen & Coach tabs', async () => {
    ensureSvelteTestPlugin();
    const { default: ChatAudioDock } = await import('../src/components/ChatAudioDock.svelte');
    const { body } = render(ChatAudioDock, {
      props: {
        onContinueInChat: async () => {},
        onClose: () => {},
      },
    });
    expect(body).toContain('data-audio-dock="true"');
    expect(body).toContain('Talk');
    expect(body).toContain('Listen &amp; Coach');
    expect(body).toContain('Start Talk');
  });

  test('Half-Screen mode renders swappable lower dual-slot (actionable vs zen) and keybindings', async () => {
    ensureSvelteTestPlugin();
    const { default: ChatView } = await import('../src/components/ChatView.svelte');
    const actRes = render(ChatView, {
      props: {
        wide: false,
        initialHalfSlot: 'actionable',
      },
    });
    expect(actRes.body).toContain('data-layout="half-screen"');
    expect(actRes.body).toContain('data-half-slot="actionable"');
    expect(actRes.body).toContain('data-chat-right-pane="true"');

    const zenRes = render(ChatView, {
      props: {
        wide: false,
        initialHalfSlot: 'zen',
      },
    });
    expect(zenRes.body).toContain('data-layout="half-screen"');
    expect(zenRes.body).not.toContain('data-half-slot="actionable"');
    expect(zenRes.body).not.toContain('data-live-trace-pane="true"');
  });

  test('reconcile.ts patches Phase 21 presence signals and folds action_resolution SSE turns', () => {
    const overview = makeOverviewForHostPanel();
    const patched = patchPresenceFromSse(overview, {
      last_interaction_surface: 'signal',
      last_interaction_at: '2026-12-28T01:15:00Z',
      desktop_music: { status: 'paused', player: 'spotify', title: 'Track 2', artist: 'Artist' },
      mic_recording: { active: false, mode: 'idle' },
    });
    expect(patched?.presence.last_interaction_surface).toBe('signal');
    expect(patched?.presence.desktop_music?.status).toBe('paused');
    expect(patched?.presence.mic_recording?.active).toBe(false);

    const nextChat = applyChatSseEvent(
      { turns: [], streamingText: '', streamStatus: 'Idle', streamTone: 'idle', unreadCount: 0 },
      {
        type: 'action_resolution',
        turn_id: 99,
        kind: 'action_resolution',
        ref_entity_id: 'AP-9999',
        text: 'Approved AP-9999',
        source_channel: 'webui',
        ts: '2026-12-28T01:20:00Z',
      },
      { isChatActive: true },
    );
    expect(nextChat.turns).toHaveLength(1);
    expect(nextChat.turns[0].kind).toBe('action_resolution');
    expect(nextChat.turns[0].ref_entity_id).toBe('AP-9999');
  });

  test('ChatOverlays diff iframe enforces opaque sandbox="allow-scripts" matching BoardInspectorPane', () => {
    const overlaySrc = readFileSync(
      join(import.meta.dir, '..', 'src', 'components', 'ChatOverlays.svelte'),
      'utf8',
    );
    expect(overlaySrc).toContain('sandbox="allow-scripts"');
    expect(overlaySrc).not.toContain('sandbox="allow-same-origin"');
  });

  test('ChatView renders /new slash reply followed by normal principal turn without duplicate-key errors', async () => {
    ensureSvelteTestPlugin();
    const { default: ChatView } = await import('../src/components/ChatView.svelte');
    const turns: ChatTurn[] = [
      {
        id: 669,
        role: 'principal',
        source_channel: 'gnome-webview',
        content: '/new',
        created_at: '2027-01-01T02:25:35Z',
        attachments: [],
        kind: 'slash_command',
      },
      {
        id: 670,
        role: 'assistant',
        source_channel: 'gnome-webview',
        content: '💎 **Ready** for a fresh LifeOS session.',
        created_at: '2027-01-01T02:25:35Z',
        attachments: [],
        kind: 'slash_command',
        slash_command: '/new',
      },
      // Defensive: even if a duplicate ID were ever supplied, turnRows deduplicates keys cleanly
      {
        id: 670,
        role: 'system',
        source_channel: 'gnome-webview',
        content: '💎 **Ready** for a fresh LifeOS session.',
        created_at: '2027-01-01T02:25:35Z',
        attachments: [],
        kind: 'slash_command',
        slash_command: '/new',
      },
      {
        id: 671,
        role: 'principal',
        source_channel: 'gnome-webview',
        content: 'hallo was geht',
        created_at: '2027-01-01T02:25:41Z',
        attachments: [],
        kind: 'chat',
      },
    ];
    const { body } = render(ChatView, {
      props: { wide: true, initialTurns: turns },
    });
    expect(body).toContain('/new');
    expect(body).toContain('hallo was geht');

    // Verify store.svelte.ts never appends a duplicate persisted slash reply when SSE already delivered assistant_turn_id
    const storeSrc = readFileSync(
      join(import.meta.dir, '..', 'src', 'lib', 'store.svelte.ts'),
      'utf8',
    );
    expect(storeSrc).toContain("if (typeof res.assistant_turn_id === 'number') {");
    expect(storeSrc).toContain('next.chat?.busy === false');
  });
});
