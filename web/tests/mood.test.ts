import { afterEach, beforeEach, describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { compile, compileModule, preprocess } from 'svelte/compiler';
import { render } from 'svelte/server';
import ts from 'typescript';
import {
  ApiError,
  cancelMoodReview,
  clearCsrfToken,
  fetchMoodState,
  patchMoodReview,
  setCsrfToken,
  startMoodReview,
  submitMoodReview,
} from '../src/lib/api';
import { ROUTE_VIEWS, buildHashRoute, isRouteView, parseHashRoute } from '../src/lib/router';
import type {
  MoodProtocolSpec,
  MoodReviewKind,
  MoodReviewResponse,
  MoodStateResponse,
  MoodSubmitResponse,
  OverviewResponse,
} from '../src/lib/types';

// Register lightweight Svelte 5 SSR compilation plugin for .svelte and .svelte.ts in bun test
let sveltePluginRegistered = false;
function ensureSvelteTestPlugin(): void {
  if (sveltePluginRegistered) return;
  sveltePluginRegistered = true;

  Bun.plugin({
    name: 'svelte5-ssr-test-loader',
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

ensureSvelteTestPlugin();

function makeProtocol(): MoodProtocolSpec {
  return {
    source: 'protocol_file',
    scale: [-3, -2, -1, 1, 2, 3],
    evening: {
      kind: 'evening',
      title: 'Evening Review',
      blocks: [
        {
          id: 'block_1',
          title: 'Energy & Drive',
          dimensions: [
            { code: 'E', name: 'Energy', label: 'Energy', question: 'Energy level?', neg_anchor: 'Drained', pos_anchor: 'Charged' },
            { code: 'MT', name: 'Motivation', label: 'Motivation', question: 'Drive to act?', neg_anchor: 'Stalled', pos_anchor: 'Driven' },
            { code: 'FK', name: 'Focus', label: 'Focus', question: 'Mental clarity?', neg_anchor: 'Scattered', pos_anchor: 'Sharp' },
            { code: 'PR', name: 'Productivity', label: 'Productivity', question: 'Output today?', neg_anchor: 'Blocked', pos_anchor: 'Flowing' },
          ],
        },
        {
          id: 'block_2',
          title: 'Mood & Calm',
          dimensions: [
            { code: 'M', name: 'Mood', label: 'Mood', question: 'Overall mood?', neg_anchor: 'Heavy', pos_anchor: 'Upbeat' },
            { code: 'UR', name: 'Inner Calm', label: 'Inner Calm', question: 'Inner stillness?', neg_anchor: 'Restless', pos_anchor: 'Calm' },
            { code: 'TP', name: 'Temperament', label: 'Temperament', question: 'Patience today?', neg_anchor: 'Irritable', pos_anchor: 'Even' },
            { code: 'AN', name: 'Fearlessness', label: 'Fearlessness', question: 'Calm under pressure?', neg_anchor: 'Anxious', pos_anchor: 'Grounded' },
          ],
        },
        {
          id: 'block_3',
          title: 'Outlook & Social',
          dimensions: [
            { code: 'AU', name: 'Outlook', label: 'Outlook', question: 'Perspective ahead?', neg_anchor: 'Bleak', pos_anchor: 'Hopeful' },
            { code: 'SE', name: 'Self-Worth', label: 'Self-Worth', question: 'Self-respect?', neg_anchor: 'Self-critical', pos_anchor: 'Steady' },
            { code: 'ST', name: 'Stability', label: 'Stability', question: 'Emotional steadiness?', neg_anchor: 'Volatile', pos_anchor: 'Balanced' },
            { code: 'SZ', name: 'Social Drive', label: 'Social Drive', question: 'Social energy?', neg_anchor: 'Withdrawn', pos_anchor: 'Connected' },
          ],
        },
      ],
      habits: [
        { code: 'K', name: 'Walk', label: 'Walk (K)' },
        { code: 'W', name: 'Workout', label: 'Workout (W)' },
        { code: 'A', name: 'Affirmation', label: 'Affirmation (A)' },
      ],
    },
    morning: {
      kind: 'morning',
      title: 'Morning Review',
      blocks: [
        {
          id: 'morning',
          title: 'Morning Check-In',
          dimensions: [
            { code: 'SC', name: 'Sleep Quality', label: 'Sleep Quality', question: 'How rested?', neg_anchor: 'Rough', pos_anchor: 'Rested' },
            { code: 'E', name: 'Energy', label: 'Energy', question: 'Morning energy?', neg_anchor: 'Sluggish', pos_anchor: 'Alert' },
          ],
        },
      ],
      habits: [{ code: 'A', name: 'Affirmation', label: 'Affirmation (A)' }],
    },
  };
}

function makeReview(overrides: Partial<MoodReviewResponse> = {}): MoodReviewResponse {
  const kind: MoodReviewKind = overrides.kind ?? 'evening';
  return {
    id: 'MR-01950000-0000-7000-8000-00000000a111',
    short_id: 'MR-a111',
    kind,
    status: 'active',
    journal_day: '2026-12-22',
    answers: { E: 2, MT: -1, FK: 1, PR: 3 },
    notes: {},
    session_note: '',
    habits: ['K'],
    answered_count: 4,
    total_dimensions: kind === 'evening' ? 12 : 2,
    signal_poll_ts: 1734820000000,
    signal_header_ts: null,
    signal_step: 'M',
    recap_markdown: '### Calendar\n- Review sync',
    mood_md_row: '',
    source: 'ui',
    created_at: '2026-12-22T21:00:00Z',
    updated_at: '2026-12-22T21:05:00Z',
    completed_at: null,
    expires_at: '2026-12-23T09:00:00Z',
    ...overrides,
  };
}

function makeMoodState(overrides: Partial<MoodStateResponse> = {}): MoodStateResponse {
  return {
    enabled: true,
    state_tool_available: true,
    protocol_loaded: true,
    protocol: makeProtocol(),
    active_reviews: {},
    recent_reviews: [],
    mood_md_header: '| Day | E | MT | FK | PR |',
    mood_md_rule: '| :--- | ---: | ---: | ---: | ---: |',
    recent_history: [
      {
        day: '2026-12-21',
        markdown_row: '| 2026-12-21 | +2 | +1 | +2 | +1 |',
        values: { E: 2, MT: 1, FK: 2, PR: 1 },
      },
    ],
    ...overrides,
  };
}

function makeOverview(activeCount = 0, activeKinds: MoodReviewKind[] = []): OverviewResponse {
  return {
    generated_at: '2026-12-22T21:05:00Z',
    last_event_ts: null,
    include_host: false,
    status_summary: {
      running: 0,
      running_workflows: 0,
      idle: 0,
      unread_informs: 0,
      open_approvals: 0,
      open_asks: 0,
    },
    status_ribbon: 'Nominal',
    counts: {},
    board: {
      cards: [],
      counts: {},
      wip: {},
      attention_count: 0,
      in_flight_count: 0,
      active_count: 0,
    },
    chat: {},
    daemons: {
      gateway: { ok: true, db: true, sse_connected: true, uptime_s: 10, url: '' },
      local_router: { ok: true, url: '' },
      dagu: { ok: true, url: '', proxy_url: '' },
      pulse: { ok: true, url: '' },
      syncthing: { ok: true, url: '' },
    },
    inference: { ok: true, latency_ms: 5, count: 1, models: [], ui_url: '', base_url: '' },
    host: {
      mypai: null,
      local_inference: null,
      procs: null,
      local_inference_procs: null,
      inference_host: null,
      inference_router: null,
      mobile_devices: null,
      mobile_presence: null,
    },
    presence: {},
    mobile_presence: {},
    mood: {
      enabled: true,
      active_count: activeCount,
      active_kinds: activeKinds,
    },
    last_interaction_channel: 'ui',
    work_complete_enabled: false,
    agents: [],
    informs: [],
    asks: [],
    approvals: [],
    open_requests: [],
    recent_history: [],
    events: [],
    telemetry: [],
    oneoffs: [],
  };
}

describe('Mood router & API client', () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    clearCsrfToken();
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
  });

  test('registers mood as 6th top-level route and parses/builds #/mood URLs', () => {
    expect(ROUTE_VIEWS).toEqual(['attention', 'board', 'chat', 'pim', 'activity', 'mood']);
    expect(isRouteView('mood')).toBe(true);
    expect(parseHashRoute('#/mood')).toMatchObject({ view: 'mood' });
    expect(parseHashRoute('#/mood?kind=morning').params.get('kind')).toBe('morning');
    expect(buildHashRoute('mood')).toBe('#/mood');
    expect(buildHashRoute('mood', { kind: 'evening' })).toBe('#/mood?kind=evening');
  });

  test('Mood API helpers send correct paths, CSRF headers, and payloads', async () => {
    setCsrfToken('csrf-mood-123');
    const calls: Array<{ url: string; method: string; headers: Record<string, string>; body?: string }> = [];

    globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
      const url = String(input);
      const method = String(init?.method ?? 'GET');
      calls.push({
        url,
        method,
        headers: (init?.headers as Record<string, string>) ?? {},
        body: typeof init?.body === 'string' ? init.body : undefined,
      });

      if (url === '/ui/mood' && method === 'GET') {
        return new Response(JSON.stringify(makeMoodState()), { status: 200 });
      }
      if (url === '/ui/mood/reviews' && method === 'POST') {
        return new Response(JSON.stringify(makeReview({ answered_count: 0, answers: {} })), {
          status: 200,
        });
      }
      if (url === '/ui/mood/reviews/MR-1' && method === 'PATCH') {
        return new Response(JSON.stringify(makeReview({ id: 'MR-1', answers: { E: 2 } })), {
          status: 200,
        });
      }
      if (url === '/ui/mood/reviews/MR-1/submit' && method === 'POST') {
        const sub: MoodSubmitResponse = {
          ok: true,
          review: makeReview({ id: 'MR-1', status: 'completed' }),
          mood_md_header: '| Day | E |',
          mood_md_rule: '| :--- | ---: |',
          mood_md_row: '| 2026-12-22 | +2 |',
          logged_dims: ['E'],
          skipped_dims: ['MT'],
          reset_habits: ['K'],
          signal_cleaned: true,
        };
        return new Response(JSON.stringify(sub), { status: 200 });
      }
      if (url === '/ui/mood/reviews/MR-1/cancel' && method === 'POST') {
        return new Response(
          JSON.stringify({ ok: true, id: 'MR-1', kind: 'evening', status: 'cancelled', signal_cleaned: true }),
          { status: 200 },
        );
      }
      return new Response(JSON.stringify({ error: 'Not found' }), { status: 404 });
    }) as unknown as typeof fetch;

    const state = await fetchMoodState();
    expect(state.enabled).toBe(true);
    expect(calls[0].url).toBe('/ui/mood');
    expect(calls[0].method).toBe('GET');
    expect(calls[0].headers['X-CSRF-Token']).toBeUndefined();

    const started = await startMoodReview({ kind: 'evening', notify_signal: false, source: 'ui' });
    expect(started.kind).toBe('evening');
    expect(calls[1].url).toBe('/ui/mood/reviews');
    expect(calls[1].method).toBe('POST');
    expect(calls[1].headers['X-CSRF-Token']).toBe('csrf-mood-123');
    expect(JSON.parse(calls[1].body ?? '{}')).toEqual({
      kind: 'evening',
      notify_signal: false,
      source: 'ui',
    });

    const patched = await patchMoodReview('MR-1', {
      answers: { E: 2, MT: null },
      notes: { E: 'Solid' },
      habits: ['K'],
    });
    expect(patched.answers.E).toBe(2);
    expect(calls[2].url).toBe('/ui/mood/reviews/MR-1');
    expect(calls[2].method).toBe('PATCH');
    expect(calls[2].headers['X-CSRF-Token']).toBe('csrf-mood-123');

    const submitted = await submitMoodReview('MR-1');
    expect(submitted.ok).toBe(true);
    expect(submitted.mood_md_row).toBe('| 2026-12-22 | +2 |');
    expect(calls[3].url).toBe('/ui/mood/reviews/MR-1/submit');

    const cancelled = await cancelMoodReview('MR-1');
    expect(cancelled.status).toBe('cancelled');
    expect(calls[4].url).toBe('/ui/mood/reviews/MR-1/cancel');
  });

  test('patchMoodReview propagates 422 ApiError when backend rejects rating 0', async () => {
    setCsrfToken('csrf-ok');
    globalThis.fetch = (async () =>
      new Response(JSON.stringify({ error: 'Rating 0 is forbidden' }), { status: 422 })) as unknown as typeof fetch;

    await expect(
      patchMoodReview('MR-1', { answers: { E: 0 as never } }),
    ).rejects.toBeInstanceOf(ApiError);
  });
});

describe('AppStore Mood live sync, auto-draft, zero exclusion & SSE', () => {
  const originalFetch = globalThis.fetch;

  afterEach(() => {
    globalThis.fetch = originalFetch;
  });

  test('auto-starts draft on first rating tap, toggles/clears pills, rejects 0, and submits/cancels', async () => {
    const { appStore } = await import('../src/lib/store.svelte');
    appStore.dispose();
    appStore.moodState = makeMoodState({ active_reviews: {} });
    appStore.overview = makeOverview(0, []);
    appStore.moodLastSubmit = null;

    let currentReview: MoodReviewResponse | null = null;
    const reqLog: Array<{ method: string; url: string; body?: Record<string, unknown> }> = [];

    globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
      const url = String(input);
      const method = String(init?.method ?? 'GET');
      const body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined;
      reqLog.push({ method, url, body });

      if (url === '/ui/mood/reviews' && method === 'POST') {
        currentReview = makeReview({
          id: 'MR-draft-1',
          answers: {},
          notes: {},
          habits: [],
          answered_count: 0,
        });
        return new Response(JSON.stringify(currentReview), { status: 200 });
      }
      if (url === '/ui/mood/reviews/MR-draft-1' && method === 'PATCH') {
        const nextAnswers = { ...(currentReview?.answers ?? {}) };
        for (const [k, v] of Object.entries((body?.answers ?? {}) as Record<string, unknown>)) {
          if (v === null) delete nextAnswers[k];
          else nextAnswers[k] = v as MoodReviewResponse['answers'][string];
        }
        currentReview = makeReview({
          ...(currentReview ?? {}),
          id: 'MR-draft-1',
          answers: nextAnswers,
          notes: (body?.notes as Record<string, string>) ?? currentReview?.notes ?? {},
          session_note:
            typeof body?.session_note === 'string'
              ? body.session_note
              : (currentReview?.session_note ?? ''),
          habits: (body?.habits as MoodReviewResponse['habits']) ?? currentReview?.habits ?? [],
          answered_count: Object.keys(nextAnswers).length,
        });
        return new Response(JSON.stringify(currentReview), { status: 200 });
      }
      if (url === '/ui/mood/reviews/MR-draft-1/cancel' && method === 'POST') {
        currentReview = null;
        return new Response(
          JSON.stringify({
            ok: true,
            id: 'MR-draft-1',
            kind: 'evening',
            status: 'cancelled',
            signal_cleaned: false,
          }),
          { status: 200 },
        );
      }
      if (url === '/ui/mood/reviews/MR-draft-1/submit' && method === 'POST') {
        const completed = makeReview({ ...currentReview, status: 'completed' });
        currentReview = null;
        return new Response(
          JSON.stringify({
            ok: true,
            review: completed,
            mood_md_header: '| Day | E |',
            mood_md_rule: '| :--- | ---: |',
            mood_md_row: '| 2026-12-22 | +2 |',
            logged_dims: ['E'],
            skipped_dims: ['MT'],
            reset_habits: ['K'],
            signal_cleaned: false,
          }),
          { status: 200 },
        );
      }
      if (url === '/ui/mood' && method === 'GET') {
        return new Response(
          JSON.stringify(
            makeMoodState({
              active_reviews: currentReview ? { [currentReview.kind]: currentReview } : {},
            }),
          ),
          { status: 200 },
        );
      }
      if (url.startsWith('/ui/overview')) {
        return new Response(
          JSON.stringify(makeOverview(currentReview ? 1 : 0, currentReview ? ['evening'] : [])),
          { status: 200 },
        );
      }
      return new Response('{}', { status: 200 });
    }) as unknown as typeof fetch;

    expect(appStore.moodActiveCount).toBe(0);

    // Zero is strictly rejected client-side and never triggers a network call
    await appStore.toggleMoodRating('evening', 'E', 0 as never);
    expect(reqLog).toHaveLength(0);

    // First interaction auto-starts draft then patches E = +2
    await appStore.toggleMoodRating('evening', 'E', 2);
    expect(reqLog.map((r) => `${r.method} ${r.url}`)).toEqual([
      'POST /ui/mood/reviews',
      'PATCH /ui/mood/reviews/MR-draft-1',
    ]);
    expect(appStore.moodActiveCount).toBe(1);
    expect(appStore.moodState?.active_reviews?.evening?.answers?.E).toBe(2);

    // Clicking active +2 pill again clears/unselects it (sends null)
    await appStore.toggleMoodRating('evening', 'E', 2);
    expect(reqLog[2].body).toEqual({ answers: { E: null } });
    expect(appStore.moodState?.active_reviews?.evening?.answers?.E).toBeUndefined();

    // Select +2 again and toggle habit K
    await appStore.toggleMoodRating('evening', 'E', 2);
    await appStore.toggleMoodHabit('evening', 'K');
    expect(appStore.moodState?.active_reviews?.evening?.habits).toEqual(['K']);

    // Submit clears active review, stores moodLastSubmit, and resets moodActiveCount to 0
    const sub = await appStore.submitMood('evening');
    expect(sub?.ok).toBe(true);
    expect(appStore.moodLastSubmit?.mood_md_row).toBe('| 2026-12-22 | +2 |');
    expect(appStore.moodActiveCount).toBe(0);

    // Note, session note, and cancel lifecycle
    await appStore.saveMoodNote('evening', 'E', '  felt steady  ');
    await appStore.saveMoodSessionNote('evening', '  good evening  ');
    expect(appStore.moodActiveCount).toBe(1);
    const patchNoteBody = reqLog[reqLog.length - 2].body;
    const patchSessionBody = reqLog[reqLog.length - 1].body;
    expect(patchNoteBody).toEqual({ notes: { E: 'felt steady' } });
    expect(patchSessionBody).toEqual({ session_note: 'good evening' });

    const cancelled = await appStore.cancelMood('evening');
    expect(cancelled).toBe(true);
    expect(appStore.moodActiveCount).toBe(0);
    appStore.dispose();
  });

  test('SSE mood event triggers overview and mood state reconciliation', async () => {
    const { appStore } = await import('../src/lib/store.svelte');
    appStore.dispose();
    appStore.moodState = makeMoodState({ active_reviews: {} });
    appStore.overview = makeOverview(0, []);

    const refreshedUrls: string[] = [];
    globalThis.fetch = (async (input: string | URL | Request) => {
      const url = String(input);
      refreshedUrls.push(url);
      if (url === '/ui/mood') {
        return new Response(
          JSON.stringify(makeMoodState({ active_reviews: { evening: makeReview() } })),
          { status: 200 },
        );
      }
      if (url.startsWith('/ui/overview')) {
        return new Response(JSON.stringify(makeOverview(1, ['evening'])), { status: 200 });
      }
      return new Response('{}', { status: 200 });
    }) as unknown as typeof fetch;

    appStore.handleMoodSsePayload({ kind: 'evening', ts: '2026-12-22T21:10:00Z' });
    expect(appStore.lastEventTs).toBe('2026-12-22T21:10:00Z');
    expect(appStore.sseStatus).toBe('live');

    await new Promise((r) => setTimeout(r, 200));
    expect(refreshedUrls).toContain('/ui/mood');
    expect(refreshedUrls.some((u) => u.startsWith('/ui/overview'))).toBe(true);
    expect(appStore.moodActiveCount).toBe(1);
    appStore.dispose();
  });
});

describe('Svelte 5 component rendering: HeaderBar, AttentionView, MoodView', () => {
  test('HeaderBar renders 6th Mood tab with active badge matching appStore.moodActiveCount', async () => {
    const { appStore } = await import('../src/lib/store.svelte');
    const HeaderBar = (await import('../src/components/HeaderBar.svelte')).default;

    appStore.overview = makeOverview(2, ['evening', 'morning']);
    appStore.moodState = makeMoodState({
      active_reviews: {
        evening: makeReview({ kind: 'evening' }),
        morning: makeReview({ id: 'MR-2', kind: 'morning', answered_count: 1, total_dimensions: 2 }),
      },
    });

    const rendered = render(HeaderBar);
    expect(rendered.body).toContain('href="#/mood"');
    expect(rendered.body).toContain('<span>Mood</span>');
    expect(rendered.body).toContain('>2<');

    appStore.moodState = makeMoodState({ active_reviews: {} });
    appStore.overview = makeOverview(0, []);
    const emptyBadge = render(HeaderBar);
    expect(emptyBadge.body).toContain('href="#/mood"');
    expect(emptyBadge.body).not.toContain('>2<');
  });

  test('AttentionView displays active-review callout banner with progress and 1-click Open Mood Form', async () => {
    const { appStore } = await import('../src/lib/store.svelte');
    const AttentionView = (await import('../src/components/AttentionView.svelte')).default;

    appStore.attention = { count: 0, urgent_count: 0, normal_count: 0, low_count: 0, items: [] };
    appStore.overview = makeOverview(1, ['evening']);
    appStore.moodState = makeMoodState({
      active_reviews: {
        evening: makeReview({ kind: 'evening', answered_count: 4, total_dimensions: 12 }),
      },
    });

    const withActive = render(AttentionView);
    expect(withActive.body).toContain('data-testid="mood-active-banner"');
    expect(withActive.body).toContain('Evening Review active');
    expect(withActive.body).toContain('4/12 answered');
    expect(withActive.body).toContain('Open Mood Form');

    // Also verifies overview fallback when moodState hasn't loaded yet
    appStore.moodState = null;
    appStore.overview = makeOverview(1, ['morning']);
    const fallbackBanner = render(AttentionView);
    expect(fallbackBanner.body).toContain('Morning Review active');
    expect(fallbackBanner.body).toContain('Open Mood Form');

    // Hidden when no active review
    appStore.overview = makeOverview(0, []);
    const noBanner = render(AttentionView);
    expect(noBanner.body).not.toContain('data-testid="mood-active-banner"');
  });

  test('MoodView renders 3x4 Evening blocks, 2-dim Morning card, signed ±3 pills without 0, recap, habits, submit block & history', async () => {
    const { appStore } = await import('../src/lib/store.svelte');
    const MoodView = (await import('../src/components/MoodView.svelte')).default;

    const submitPayload: MoodSubmitResponse = {
      ok: true,
      review: makeReview({ status: 'completed' }),
      mood_md_header: '| Day | E | MT | FK | PR |',
      mood_md_rule: '| :--- | ---: | ---: | ---: | ---: |',
      mood_md_row: '| 2026-12-22 | +2 | -1 | +1 | +3 |',
      logged_dims: ['E', 'MT', 'FK', 'PR'],
      skipped_dims: ['M'],
      reset_habits: ['K'],
      signal_cleaned: true,
    };

    appStore.moodState = makeMoodState({
      active_reviews: {
        evening: makeReview({ kind: 'evening', answers: { E: 2, MT: -1 }, habits: ['K'] }),
      },
    });
    appStore.selectMoodKind('evening');
    appStore.moodLastSubmit = submitPayload;

    const eveningHtml = render(MoodView).body;
    expect(eveningHtml).toContain('Evening Review');
    expect(eveningHtml).toContain('Morning Review');
    expect(eveningHtml).toContain('Energy &amp; Drive');
    expect(eveningHtml).toContain('Mood &amp; Calm');
    expect(eveningHtml).toContain('Outlook &amp; Social');
    expect(eveningHtml).toContain('Day Recap (PIM Snapshot)');
    expect(eveningHtml).toContain('Walk (K)');
    expect(eveningHtml).toContain('Workout (W)');
    expect(eveningHtml).toContain('Affirmation (A)');
    expect(eveningHtml).toContain('Save Review');
    expect(eveningHtml).toContain('Cancel');
    expect(eveningHtml).toContain('data-testid="mood-submit-result"');
    expect(eveningHtml).toContain('| 2026-12-22 | +2 | -1 | +1 | +3 |');
    expect(eveningHtml).toContain('Recent Journal History (mood-md)');
    expect(eveningHtml).toContain('2026-12-21');

    // Zero exclusion check across all rendered dimension rating pills
    expect(eveningHtml).toContain('aria-label="E -3"');
    expect(eveningHtml).toContain('aria-label="E +3"');
    expect(eveningHtml).toContain('aria-label="E Skip"');
    expect(eveningHtml).not.toContain('aria-label="E 0"');
    expect(eveningHtml).not.toContain('aria-label="MT 0"');

    // Morning view renders 1 compact card (SC, E) and Affirmation (A) only
    appStore.selectMoodKind('morning');
    const morningHtml = render(MoodView).body;
    expect(morningHtml).toContain('Morning Check-In');
    expect(morningHtml).toContain('data-dim-code="SC"');
    expect(morningHtml).toContain('data-dim-code="E"');
    expect(morningHtml).not.toContain('data-dim-code="MT"');
    expect(morningHtml).toContain('Start Review');
  });

  test('MoodView preserves non-clobbering focus/dirty guards for inbound SSE updates', () => {
    const moodViewSrc = readFileSync(
      join(import.meta.dir, '..', 'src', 'components', 'MoodView.svelte'),
      'utf8',
    );
    expect(moodViewSrc).toContain("focusedField !== 'session_note' && !dirtySessionNote");
    expect(moodViewSrc).toContain('focusedField !== fieldKey && !dirtyNotes[code]');
    expect(moodViewSrc).toContain('const SIGNED_SCALE: readonly MoodSignedRating[] = [-3, -2, -1, 1, 2, 3]');
  });
});
