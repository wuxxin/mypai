import { beforeEach, describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { compile, compileModule, preprocess } from 'svelte/compiler';
import { render } from 'svelte/server';
import ts from 'typescript';
import {
  clearCsrfToken,
  fetchCallTree,
  fetchTelemetryRoi,
  logBioFeedback,
  mergeBoardCard,
  replanBoardCard,
  setCsrfToken,
  verifyAllBoardCards,
  verifyBoardCardApplicable,
} from '../src/lib/api';
import {
  computeBioTrendSummary,
  deriveTrendPoints,
  parseOptionalMetric,
} from '../src/lib/biofeedback';
import {
  canReplanCard,
  defaultStageRoutesForScope,
  getCardApplicabilityBadge,
  isObsoleteParkedCard,
} from '../src/lib/board';
import {
  ALL_HOTKEYS,
  GLOBAL_DESKTOP_HOTKEYS,
  filterHotkeys,
  groupHotkeysByCategory,
  resolveAltShiftHorizontalDelta,
  resolveAltShiftRowJump,
  resolveAltShiftVerticalDelta,
} from '../src/lib/hotkeys';
import {
  SPATIAL_HOME_ROW,
  SPATIAL_ROWS,
  horizontalSlideTransform,
  readConsoleModePref,
  readFocusHaloPref,
  readRememberedBoardTab,
  rowTrackTransform,
  stepSpatialDepth,
  stepSpatialRow,
  writeConsoleModePref,
  writeFocusHaloPref,
  writeRememberedBoardTab,
} from '../src/lib/spatial';
import {
  inferTurnRootClass,
  matchesRootSessionClass,
  normalizeApiCallTree,
  roiGradeMeta,
} from '../src/lib/telemetry';
import type {
  AttentionItem,
  BioFeedbackUiSnapshotResponse,
  BoardCard,
  BoardDedupAskMetadata,
  CallTreeApiResponse,
  NormalizedTurn,
  TelemetryRoiResponse,
} from '../src/lib/types';
import type { WeeklyRollupsResponse } from '../src/lib/weekly';

let sveltePluginRegistered = false;
function ensureSvelteTestPlugin(): void {
  if (sveltePluginRegistered) return;
  sveltePluginRegistered = true;

  Bun.plugin({
    name: 'svelte5-ssr-phase22-console-loader',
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

function makeMemoryStorage() {
  const map = new Map<string, string>();
  return {
    getItem: (k: string) => map.get(k) ?? null,
    setItem: (k: string, v: string) => {
      map.set(k, v);
    },
    removeItem: (k: string) => {
      map.delete(k);
    },
  };
}

function makeCard(overrides: Partial<BoardCard> = {}): BoardCard {
  const scope = overrides.privacy_scope ?? 'non_private';
  return {
    id: overrides.id ?? 'WK-00000000-0000-7000-8000-000000000022',
    short_id: overrides.short_id ?? 'WK-5e6c',
    idempotency_key: null,
    title: overrides.title ?? 'Unify GNOME 51 top-bar & 2D spatial dock',
    description: overrides.description ?? 'Unify mypai@mypai and 2D console grid.',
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
    branch_name: 'board/WK-5e6c',
    base_commit_sha: '055b983',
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
    metadata: {},
    created_at: '2026-12-31T08:00:00Z',
    updated_at: '2026-12-31T09:00:00Z',
    ...overrides,
  };
}

describe('M22 Seam 5: 2D Spatial Slide Matrix, Half/Full Mode & Focus Halo', () => {
  test('enforces exact 5-row vertical stack (Chat home ↓ Board ↓ PIM ↓ Sessions ↓ Host)', () => {
    expect(SPATIAL_ROWS).toEqual(['chat', 'board', 'pim', 'sessions', 'host']);
    expect(SPATIAL_HOME_ROW).toBe('chat');

    expect(stepSpatialRow('chat', -1)).toBe('chat');
    expect(stepSpatialRow('chat', 1)).toBe('board');
    expect(stepSpatialRow('board', 1)).toBe('pim');
    expect(stepSpatialRow('pim', 1)).toBe('sessions');
    expect(stepSpatialRow('sessions', 1)).toBe('host');
    expect(stepSpatialRow('host', 1)).toBe('host');

    expect(rowTrackTransform('chat')).toBe('translate3d(0, 0%, 0)');
    expect(rowTrackTransform('board')).toBe('translate3d(0, -100%, 0)');
    expect(rowTrackTransform('pim')).toBe('translate3d(0, -200%, 0)');
    expect(rowTrackTransform('sessions')).toBe('translate3d(0, -300%, 0)');
    expect(rowTrackTransform('host')).toBe('translate3d(0, -400%, 0)');

    expect(stepSpatialDepth(0, 1)).toBe(1);
    expect(stepSpatialDepth(1, 1)).toBe(2);
    expect(stepSpatialDepth(2, 1)).toBe(2);
    expect(stepSpatialDepth(0, -1)).toBe(0);

    expect(horizontalSlideTransform(0, 'half')).toBe('translate3d(0%, 0, 0)');
    expect(horizontalSlideTransform(1, 'half')).toBe('translate3d(-100%, 0, 0)');
    expect(horizontalSlideTransform(2, 'half')).toBe('translate3d(-200%, 0, 0)');
    expect(horizontalSlideTransform(1, 'full')).toBe('translate3d(0, 0, 0)');
    expect(horizontalSlideTransform(2, 'full')).toBe('translate3d(-100%, 0, 0)');
  });

  test('persists console mode, Focus Halo, and remembered Board sub-tab in storage', () => {
    const store = makeMemoryStorage();
    expect(readConsoleModePref('full', store)).toBe('full');
    writeConsoleModePref('half', store);
    expect(readConsoleModePref('full', store)).toBe('half');

    expect(readFocusHaloPref(true, store)).toBe(true);
    writeFocusHaloPref(false, store);
    expect(readFocusHaloPref(true, store)).toBe(false);

    expect(readRememberedBoardTab(null, store)).toBeNull();
    writeRememberedBoardTab('diff', store);
    expect(readRememberedBoardTab(null, store)).toBe('diff');
  });

  test('BottomDock renders MyPAI logo, 5-view order, Half/Full toggle, and ? Hotkeys button without duplicate Halo toggle', async () => {
    ensureSvelteTestPlugin();
    const { default: BottomDock } = await import('../src/components/BottomDock.svelte');
    const { body } = render(BottomDock, {
      props: { activeView: 'board', consoleMode: 'half', focusHaloEnabled: true },
    });
    expect(body).toContain('data-testid="dock-mode-toggle"');
    expect(body).toContain('Half');
    expect(body).not.toContain('data-testid="dock-halo-toggle"');
    expect(body).toContain('data-testid="dock-hotkeys-btn"');
    expect(body.indexOf('href="#/chat"')).toBeLessThan(body.indexOf('href="#/board"'));
    expect(body.indexOf('href="#/board"')).toBeLessThan(body.indexOf('href="#/pim"'));
    expect(body.indexOf('href="#/pim"')).toBeLessThan(body.indexOf('href="#/sessions"'));
    expect(body.indexOf('href="#/sessions"')).toBeLessThan(body.indexOf('href="#/host"'));
  });
});

describe('M22 Seam 5: Conflict-Free German ISO QWERTZ Keymap & Searchable /hotkeys Modal', () => {
  test('includes all 7 global desktop hotkeys incl. Super+Shift+< and maps QWERTZ Alt+Shift+1..5 cleanly', () => {
    expect(GLOBAL_DESKTOP_HOTKEYS).toHaveLength(7);
    expect(GLOBAL_DESKTOP_HOTKEYS.some((h) => h.chords.includes('Super+Shift+<'))).toBe(true);

    // German ISO QWERTZ shifted 1..5 produce !"§$% -> Chat(1), Board(2), PIM(3), Sessions(4), Host(5)
    expect(
      resolveAltShiftRowJump({ altKey: true, shiftKey: true, ctrlKey: false, metaKey: false, code: 'Digit1', key: '!' }),
    ).toBe('chat');
    expect(
      resolveAltShiftRowJump({ altKey: true, shiftKey: true, ctrlKey: false, metaKey: false, code: 'Digit2', key: '"' }),
    ).toBe('board');
    expect(
      resolveAltShiftRowJump({ altKey: true, shiftKey: true, ctrlKey: false, metaKey: false, code: 'Digit3', key: '§' }),
    ).toBe('pim');
    expect(
      resolveAltShiftRowJump({ altKey: true, shiftKey: true, ctrlKey: false, metaKey: false, code: 'Digit4', key: '$' }),
    ).toBe('sessions');
    expect(
      resolveAltShiftRowJump({ altKey: true, shiftKey: true, ctrlKey: false, metaKey: false, code: 'Digit5', key: '%' }),
    ).toBe('host');

    expect(
      resolveAltShiftVerticalDelta({ altKey: true, shiftKey: true, ctrlKey: false, metaKey: false, code: 'KeyW', key: 'W' }),
    ).toBe(-1);
    expect(
      resolveAltShiftVerticalDelta({ altKey: true, shiftKey: true, ctrlKey: false, metaKey: false, code: 'KeyS', key: 'S' }),
    ).toBe(1);
    expect(
      resolveAltShiftHorizontalDelta({ altKey: true, shiftKey: true, ctrlKey: false, metaKey: false, code: 'KeyA', key: 'A' }),
    ).toBe(-1);
    expect(
      resolveAltShiftHorizontalDelta({ altKey: true, shiftKey: true, ctrlKey: false, metaKey: false, code: 'KeyD', key: 'D' }),
    ).toBe(1);

    // Plain Alt+D (LibreWolf address bar) must NOT match
    expect(
      resolveAltShiftHorizontalDelta({ altKey: true, shiftKey: false, ctrlKey: false, metaKey: false, code: 'KeyD', key: 'd' }),
    ).toBeNull();
  });

  test('filterHotkeys filters chords, labels, categories, and usage descriptions and HotkeysModal renders cleanly', async () => {
    const replanMatches = filterHotkeys('replan');
    expect(replanMatches.some((h) => h.id === 'act-replan')).toBe(true);
    expect(filterHotkeys('Super+Shift+<').length).toBeGreaterThanOrEqual(1);
    expect(filterHotkeys('zzznomatch999')).toEqual([]);
    expect(groupHotkeysByCategory(ALL_HOTKEYS).length).toBe(5);

    ensureSvelteTestPlugin();
    const { default: HotkeysModal } = await import('../src/components/HotkeysModal.svelte');
    const { body } = render(HotkeysModal, {
      props: { open: true, onClose: () => {}, initialQuery: '' },
    });
    expect(body).toContain('data-testid="hotkeys-search-input"');
    expect(body).toContain('Super+Shift+&lt;');
    expect(body).toContain('Alt+Shift+W/S');
    expect(body).toContain('Alt+Shift+H');
    expect(body).toContain('Verify Applicable');
  });
});

describe('M22 Seam 3: Work Board Zero-Flat-Input Modals, Verify-Applicable, Replan Fresh/Extend & Merge Swap', () => {
  beforeEach(() => {
    clearCsrfToken();
    setCsrfToken('csrf-m22');
  });

  test('wires verify-applicable, verify-all, replan {mode, note}, and merge {source_id, swap} with CSRF', async () => {
    const calls: Array<{ method: string; url: string; csrf?: string; body?: unknown }> = [];
    const mockFetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      const headers = (init?.headers ?? {}) as Record<string, string>;
      calls.push({
        method: String(init?.method ?? 'GET'),
        url: String(input),
        csrf: headers['X-CSRF-Token'],
        body: init?.body ? JSON.parse(String(init.body)) : undefined,
      });
      return new Response(JSON.stringify({ ok: true, checked: 2, card: makeCard(), verdict: { status: 'valid', confidence: 'high' } }), {
        status: 200,
      });
    }) as unknown as typeof fetch;

    await verifyBoardCardApplicable('WK-1', { force_llm: true }, { fetchImpl: mockFetch, redirectOn401: false });
    await verifyAllBoardCards({ statuses: ['ideas', 'backlog'] }, { fetchImpl: mockFetch, redirectOn401: false });
    await replanBoardCard('WK-2', { mode: 'extend', note: 'keep diff' }, { fetchImpl: mockFetch, redirectOn401: false });
    await mergeBoardCard('WK-T', 'WK-S', { swap: true, fetchImpl: mockFetch, redirectOn401: false });

    expect(calls[0]).toEqual({
      method: 'POST',
      url: '/ui/board/cards/WK-1/verify-applicable',
      csrf: 'csrf-m22',
      body: { force_llm: true, dry_run: false },
    });
    expect(calls[1]).toEqual({
      method: 'POST',
      url: '/ui/board/verify-all',
      csrf: 'csrf-m22',
      body: { statuses: ['ideas', 'backlog'], limit: 100, force_llm: false, dry_run: false },
    });
    expect(calls[2]).toEqual({
      method: 'POST',
      url: '/ui/board/cards/WK-2/replan',
      csrf: 'csrf-m22',
      body: { mode: 'extend', note: 'keep diff' },
    });
    expect(calls[3]).toEqual({
      method: 'POST',
      url: '/ui/board/cards/WK-T/merge',
      csrf: 'csrf-m22',
      body: { source_id: 'WK-S', swap: true },
    });
  });

  test('renders Replan Fresh/Extend modal, Merge Target↔Source swap modal, applicability badge & obsolete Restore', async () => {
    expect(canReplanCard({ status: 'approved_to_ship' })).toBe(true);
    expect(canReplanCard({ status: 'review' })).toBe(true);
    expect(canReplanCard({ status: 'planned' })).toBe(true);
    expect(canReplanCard({ status: 'ideas' })).toBe(false);
    expect(isObsoleteParkedCard({ status: 'parked', park_reason: 'obsolete' })).toBe(true);

    ensureSvelteTestPlugin();
    const { default: BoardActionModal } = await import('../src/components/BoardActionModal.svelte');
    const { default: BoardInspectorPane } = await import('../src/components/BoardInspectorPane.svelte');
    const { default: BoardDedupCard } = await import('../src/components/BoardDedupCard.svelte');

    const cardA = makeCard({
      id: 'WK-A',
      short_id: 'WK-a111',
      status: 'ideas',
      applicability_json: {
        status: 'obsolete',
        confidence: 'high',
        still_valid_summary: 'Already landed in 055b983',
        evidence_refs: ['055b983'],
      },
    });
    const cardB = makeCard({
      id: 'WK-B',
      short_id: 'WK-b222',
      status: 'ideas',
      title: 'Duplicate dock item',
    });

    const badge = getCardApplicabilityBadge(cardA);
    expect(badge?.label).toBe('Obsolete (high)');
    expect(badge?.tone).toBe('rose');

    const replanHtml = render(BoardActionModal, {
      props: { open: true, kind: 'replan', card: makeCard({ status: 'approved_to_ship' }), onClose: () => {} },
    }).body;
    expect(replanHtml).toContain('data-testid="board-replan-modal"');
    expect(replanHtml).toContain('1 · Replan Fresh');
    expect(replanHtml).toContain('2 · Extend on Branch');
    expect(replanHtml).toContain('Enter = Confirm (note optional)');

    const mergeHtml = render(BoardActionModal, {
      props: { open: true, kind: 'merge', card: cardA, allCards: [cardA, cardB], onClose: () => {} },
    }).body;
    expect(mergeHtml).toContain('data-testid="board-merge-modal"');
    expect(mergeHtml).toContain('data-testid="merge-swap-btn"');
    expect(mergeHtml).toContain('Swap Target ↔ Source');

    const obsoleteCard = makeCard({
      status: 'parked',
      park_reason: 'obsolete',
      applicability_json: cardA.applicability_json,
    });
    const inspectorHtml = render(BoardInspectorPane, {
      props: { card: obsoleteCard, detail: { card: obsoleteCard, evidence_packs: [], events: [] }, allCards: [obsoleteCard] },
    }).body;
    expect(inspectorHtml).toContain('data-testid="board-applicability-banner"');
    expect(inspectorHtml).toContain('data-testid="board-restore-obsolete-btn"');
    expect(inspectorHtml).toContain('↺ Restore');
    expect(inspectorHtml).toContain('data-action-btn="delete"');
    expect(inspectorHtml).toContain('Delete (Del)');
    expect(inspectorHtml).not.toContain('aria-label="Decision note"');

    const deleteHtml = render(BoardActionModal, {
      props: { open: true, kind: 'delete', card: cardA, onClose: () => {} },
    }).body;
    expect(deleteHtml).toContain('data-testid="board-delete-modal"');
    expect(deleteHtml).toContain('Confirm Delete (Enter)');

    const runningCard = makeCard({ status: 'building', active_dagu_run_id: 'wb-run-99' });
    const blockedDeleteHtml = render(BoardActionModal, {
      props: { open: true, kind: 'delete', card: runningCard, onClose: () => {} },
    }).body;
    expect(blockedDeleteHtml).toContain('Park this card first');
    expect(blockedDeleteHtml).toContain('disabled');

    const shippedCard = makeCard({ status: 'done' });
    const shippedInspectorHtml = render(BoardInspectorPane, {
      props: { card: shippedCard, detail: { card: shippedCard, evidence_packs: [], events: [] }, allCards: [shippedCard] },
    }).body;
    expect(shippedInspectorHtml).toContain('data-action-btn="delete"');
    expect(shippedInspectorHtml).not.toContain('data-action-btn="edit"');

    const dedupItem: AttentionItem = {
      id: 'AK-1',
      short_id: 'AK-1',
      kind: 'ask',
      urgency: 'normal',
      title: 'Merge duplicate?',
      summary: 'Similar cards',
      source: 'board-dedup',
      status: 'open',
      risk: null,
      created_at: null,
      expires_at: null,
      tool_call_id: null,
      parent_tool_call_id: null,
      plan_file_path: null,
      options: [],
      allow_multiple: false,
      free_text: false,
      metadata: {},
    };
    const dedupMeta: BoardDedupAskMetadata = {
      source_id: 'WK-A',
      target_id: 'WK-B',
      similarity: 0.91,
      reason: 'Same objective',
      lane: 'ideas',
      confidence: 'high',
      source_title: 'Source Card',
      target_title: 'Target Card',
      source_scope: 'non_private',
      target_scope: 'non_private',
    };
    const dedupHtml = render(BoardDedupCard, {
      props: { item: dedupItem, dedup: dedupMeta },
    }).body;
    expect(dedupHtml).toContain('data-testid="dedup-swap-btn"');
  });
});

describe('M22 Seam 6: #/bio 14-Day SVG Trend, 1-Keystroke ±3 Ramp & Bodyscale Quick-Log', () => {
  beforeEach(() => {
    clearCsrfToken();
    setCsrfToken('csrf-bio');
  });

  test('logBioFeedback sends CSRF-protected POST /ui/biofeedback/log with bodyscale & mind/body fields', async () => {
    let captured: { url: string; method: string; csrf?: string; body?: unknown } | null = null;
    const mockFetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      const headers = (init?.headers ?? {}) as Record<string, string>;
      captured = {
        url: String(input),
        method: String(init?.method ?? 'GET'),
        csrf: headers['X-CSRF-Token'],
        body: init?.body ? JSON.parse(String(init.body)) : undefined,
      };
      return new Response(JSON.stringify({ ok: true, entry: { mind: 2, weight_kg: 78.4 } }), { status: 200 });
    }) as unknown as typeof fetch;

    await logBioFeedback(
      { mind: 2, body: 1, regions: ['neck'], weight_kg: 78.4, body_fat_pct: 14.2, muscle_mass_kg: 61.5 },
      { fetchImpl: mockFetch, redirectOn401: false },
    );

    expect(captured).toEqual({
      url: '/ui/biofeedback/log',
      method: 'POST',
      csrf: 'csrf-bio',
      body: {
        mind: 2,
        body: 1,
        regions: ['neck'],
        weight_kg: 78.4,
        body_fat_pct: 14.2,
        muscle_mass_kg: 61.5,
      },
    });
  });

  test('renders native inline SVG 14-day trend, ±3 Mind ramp (zero excluded), region chips, and Bodyscale form', async () => {
    const pts = deriveTrendPoints(
      [
        { day: '2026-12-30', mind_avg: 1, body_max: 1, weight_kg: 78.8, body_fat_pct: 14.4, muscle_mass_kg: 61.2 },
        { day: '2026-12-31', mind_avg: 2, body_max: 0, weight_kg: 78.4, body_fat_pct: 14.2, muscle_mass_kg: 61.5 },
      ],
      [],
    );
    const summary = computeBioTrendSummary(pts);
    expect(summary.mindAvg).toBe(1.5);
    expect(summary.latestWeightKg).toBe(78.4);
    expect(summary.weightDelta14d).toBe(-0.4);
    expect(parseOptionalMetric('78,4')).toBe(78.4);
    expect(parseOptionalMetric('')).toBeNull();

    ensureSvelteTestPlugin();
    const { default: BioFeedbackPanel } = await import('../src/components/BioFeedbackPanel.svelte');
    const snap: BioFeedbackUiSnapshotResponse = {
      configured: true,
      available: true,
      day_start: '05:00',
      current_day: '2026-12-31',
      generated_at: '2026-12-31T08:00:00Z',
      last_mind_at: '2026-12-31T08:00:00Z',
      last_body_at: '2026-12-31T08:00:00Z',
      stale_dimensions_count: 0,
      mind_dimensions: [],
      latest_mind_note: null,
      body_active_regions: [],
      body_pain_free_today: true,
      body_pain_free_days_14d: 10,
      body_logged_days_14d: 12,
      history_14d: [],
      trend_14d: pts,
      errors: {},
    };
    const { body } = render(BioFeedbackPanel, { props: { data: snap, focused: true } });
    expect(body).toContain('data-testid="bio-trend-svg"');
    expect(body).toContain('data-trend-filter="scale"');
    expect(body).toContain('data-mind-value="-3"');
    expect(body).toContain('data-mind-value="3"');
    expect(body).not.toContain('data-mind-value="0"');
    expect(body).toContain('data-body-level="0"');
    expect(body).toContain('data-body-level="5"');
    expect(body).toContain('data-region-chip="neck"');
    expect(body).toContain('data-testid="bio-scale-form"');
    expect(body).toContain('0-LLM Direct Write');
  });
});

describe('M22 Seam 2: #/sessions Recursive Call-Tree, ROI Strip, Class Filters & Weekly Anomalies', () => {
  test('calls GET /ui/telemetry/tree/{call_id} and GET /ui/telemetry/roi', async () => {
    const urls: string[] = [];
    const mockFetch = (async (input: RequestInfo | URL) => {
      urls.push(String(input));
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    }) as unknown as typeof fetch;

    await fetchCallTree('CL-root-1', { maxDepth: 8, fetchImpl: mockFetch, redirectOn401: false });
    await fetchTelemetryRoi('30d', { fetchImpl: mockFetch, redirectOn401: false });

    expect(urls).toEqual([
      '/ui/telemetry/tree/CL-root-1?max_depth=8',
      '/ui/telemetry/roi?range=30d',
    ]);
  });

  test('renders Call-Tree drill-down, ROI breakdown strip, root_session_class chips & weekly anomalies', async () => {
    const sampleTurn: NormalizedTurn = {
      kind: 'oneoff',
      call_id: 'CL-w1',
      short_id: 'CL-w1',
      parent_call_id: null,
      root_session_class: 'workflow',
      runner: 'dagu',
      lane: 'cloud',
      source: 'board-verify-cloud',
      caller_type: 'workflow',
      client_id: null,
      model: 'gemini-neon',
      session_id: null,
      session_name: null,
      status: 'done',
      input_tokens: 1000,
      cached_input_tokens: 500,
      output_tokens: 200,
      tool_calls: 2,
      duration_ms: 1500,
      error_summary: null,
      started_at: '2026-12-31T08:00:00Z',
    };
    expect(inferTurnRootClass(sampleTurn)).toBe('workflow');
    expect(matchesRootSessionClass(sampleTurn, 'workflow')).toBe(true);
    expect(matchesRootSessionClass(sampleTurn, 'chat')).toBe(false);
    expect(roiGradeMeta('zero_catch_costly').label).toBe('0-Catch Cost');

    const treePayload: CallTreeApiResponse = {
      root_call_id: 'CL-root',
      root_session_class: 'chat',
      node_count: 2,
      max_depth: 1,
      totals: { total_tokens: 1400 },
      router: { available: true, requests_total: 1, error: null },
      root: {
        call_id: 'CL-root',
        source: 'session:principal-chat',
        model: 'strata-chat',
        status: 'done',
        depth: 0,
        router_requests: [{ id: 1, model: 'strata-chat', status_code: 200, tok_per_sec: 92.4, duration_ms: 400 }],
        children: [
          {
            call_id: 'CL-child-hook',
            source: 'hook:LoopGuard',
            caller_type: 'hook',
            model: 'local-tiny',
            status: 'done',
            depth: 1,
            is_hook: true,
            catches: 1,
            children: [],
          },
        ],
      },
      nodes: [],
    };
    const normalized = normalizeApiCallTree(treePayload);
    expect(normalized.nodeCount).toBe(2);
    expect(normalized.requestsByCallId['CL-root']).toHaveLength(1);

    const roi: TelemetryRoiResponse = {
      range: '7d',
      retention_days: 90,
      since: '2026-12-24T00:00:00Z',
      total_turns: 42,
      hook_turns: 12,
      subcall_turns: 8,
      total_catches: 3,
      total_duration_ms: 50000,
      hook_duration_ms: 2500,
      subcall_duration_ms: 12000,
      hook_overhead_pct: 5.0,
      total_tokens: 100000,
      hook_tokens: 4000,
      subcall_tokens: 20000,
      hook_token_share_pct: 4.0,
      total_api_equiv_usd: 1.5,
      hook_api_equiv_usd: 0.04,
      hooks: [
        {
          key: 'loop-guard',
          label: 'LoopGuard',
          invocations: 12,
          catches: 3,
          catch_rate_pct: 25,
          total_duration_ms: 2500,
          avg_duration_ms: 208,
          p95_duration_ms: 450,
          input_tokens: 3500,
          cached_input_tokens: 1000,
          output_tokens: 500,
          total_tokens: 4000,
          cost_usd: 0,
          api_equiv_usd: 0.04,
          ms_per_catch: 833,
          tokens_per_catch: 1333,
          api_equiv_usd_per_catch: 0.013,
          roi_grade: 'high',
        },
      ],
      context_breakdown: {
        samples: 10,
        avg_context_window: 131072,
        avg_used_tokens: 42000,
        avg_free_tokens: 89072,
        avg_occupancy_pct: 32,
        categories: [],
      },
    };

    ensureSvelteTestPlugin();
    const { default: SessionsView } = await import('../src/components/SessionsView.svelte');
    const { body } = render(SessionsView, {
      props: {
        initialAgents: [],
        initialTurns: [sampleTurn],
        initialTelemetryView: 'tree',
        initialRoi: roi,
        initialCallTree: treePayload,
      },
    });
    expect(body).toContain('data-testid="sessions-roi-strip"');
    expect(body).toContain('LoopGuard');
    expect(body).toContain('3/12');
    expect(body).toContain('High ROI');
    expect(body).toContain('data-testid="sessions-class-filters"');
    expect(body).toContain('data-class-filter="realtime-audio"');
    expect(body).toContain('data-testid="sessions-api-call-tree"');
    expect(body).toContain('hook:LoopGuard');

    const { default: WeeklyRollupsPanel } = await import('../src/components/WeeklyRollupsPanel.svelte');
    const weeklyData: WeeklyRollupsResponse = {
      weeks_requested: 12,
      retention_weeks: 104,
      timezone: 'Europe/Berlin',
      gateway: [],
      router: { available: true, weeks: [] },
      anomalies: [
        {
          iso_week: '2026-W53',
          metric: 'total_tokens',
          severity: 'alert',
          current_value: 2500000,
          baseline_mean: 800000,
          message: 'Weekly tokens 3.1x above baseline',
        },
      ],
    };
    const weeklyHtml = render(WeeklyRollupsPanel, { props: { initialData: weeklyData } }).body;
    expect(weeklyHtml).toContain('data-testid="weekly-anomalies-strip"');
    expect(weeklyHtml).toContain('2026-W53');
    expect(weeklyHtml).toContain('Weekly tokens 3.1x above baseline');
  });

  test('Board search Return unfocuses & restores selection, and Focus Halo is wired across all views', async () => {
    const { readFileSync } = await import('node:fs');
    const { join } = await import('node:path');
    const compDir = join(import.meta.dir, '..', 'src', 'components');
    const boardSrc = readFileSync(join(compDir, 'BoardView.svelte'), 'utf8');
    expect(boardSrc).toContain('handleSearchKeydown');
    expect(boardSrc).toContain('exitBoardSearch(true)');
    expect(boardSrc).toContain('preSearchSelectedId');
    expect((boardSrc.match(/mypai-focus-halo/g) ?? []).length).toBeGreaterThanOrEqual(4);

    const chatSrc = readFileSync(join(compDir, 'ChatView.svelte'), 'utf8');
    expect(chatSrc).toContain('mypai-focus-halo');

    const rightSrc = readFileSync(join(compDir, 'ChatRightPane.svelte'), 'utf8');
    expect((rightSrc.match(/mypai-focus-halo/g) ?? []).length).toBeGreaterThanOrEqual(4);

    const sessSrc = readFileSync(join(compDir, 'SessionsView.svelte'), 'utf8');
    expect(sessSrc).toContain('mypai-focus-halo');

    const pimSrc = readFileSync(join(compDir, 'PimView.svelte'), 'utf8');
    expect(pimSrc).toContain('mypai-focus-halo');

    const appSrc = readFileSync(join(import.meta.dir, '..', 'src', 'App.svelte'), 'utf8');
    expect(appSrc).toContain('overflow-clip');
    expect((appSrc.match(/inert=\{appStore\.activeView !== '/g) ?? []).length).toBe(5);

    // Modal.svelte must portal to document.body so transformed spatial rows never clip fixed overlays
    const modalSrc = readFileSync(join(compDir, 'Modal.svelte'), 'utf8');
    expect(modalSrc).toContain('{@attach portalToBody}');
    expect(modalSrc).toContain('document.body.appendChild(node)');

    // BoardActionModal and ChatOverlays must key reset effects by primitive ID (never object identity)
    const actionModalSrc = readFileSync(join(compDir, 'BoardActionModal.svelte'), 'utf8');
    expect(actionModalSrc).toContain('modalSessionKey');
    expect(actionModalSrc).toContain('untrack(');
    const overlaysSrc = readFileSync(join(compDir, 'ChatOverlays.svelte'), 'utf8');
    expect(overlaysSrc).toContain('reviewItemKey');
    expect(overlaysSrc).toContain('formItemKey');
  });
});
