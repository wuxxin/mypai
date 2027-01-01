import { describe, expect, test } from 'bun:test';
import {
  defaultStageRoutesForScope,
  formatStageRouteSummary,
  groupCardsByColumn,
  resolveCardColumn,
} from '../src/lib/board';
import {
  balanceMarkdownBackticks,
  fmtCompactNumber,
  fmtDuration,
  fmtMiB,
  renderSafeMarkdown,
  safeAttachmentUrl,
  shortHandle,
  truncateAtWordBoundary,
  truncateSafeMarkdown,
} from '../src/lib/format';
import { buildHashRoute, buildLoginRedirectUrl, parseHashRoute } from '../src/lib/router';
import type { BoardCard } from '../src/lib/types';

function makeCard(overrides: Partial<BoardCard>): BoardCard {
  const scope = overrides.privacy_scope ?? 'private_required';
  return {
    id: 'WK-01950000-0000-7000-8000-00000000abcd',
    short_id: 'WK-abcd',
    idempotency_key: null,
    title: 'Test Card',
    description: 'Description',
    source: 'principal',
    privacy_scope: scope,
    stage_routes: overrides.stage_routes ?? defaultStageRoutesForScope(scope),
    status: 'backlog',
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
    created_at: '2026-12-21T10:00:00Z',
    updated_at: '2026-12-21T10:00:00Z',
    ...overrides,
  };
}

describe('hash router', () => {
  test('defaults empty or unknown routes to chat and redirects legacy #/attention and #/activity', () => {
    expect(parseHashRoute('').view).toBe('chat');
    expect(parseHashRoute('#/unknown').view).toBe('chat');
    expect(parseHashRoute('#/').view).toBe('chat');
    const attRedir = parseHashRoute('#/attention');
    expect(attRedir.view).toBe('chat');
    expect(attRedir.redirectedFrom).toBe('attention');
  });

  test('parses valid views and query parameters', () => {
    const parsed = parseHashRoute('#/board?card=WK-1234&tab=calibration');
    expect(parsed.view).toBe('board');
    expect(parsed.params.get('card')).toBe('WK-1234');
    expect(parsed.params.get('tab')).toBe('calibration');

    expect(parseHashRoute('#/chat').view).toBe('chat');
    expect(parseHashRoute('#/pim').view).toBe('pim');
    expect(parseHashRoute('#/sessions').view).toBe('sessions');
    const redirected = parseHashRoute('#/activity');
    expect(redirected.view).toBe('chat');
    expect(redirected.params.get('section')).toBe('news');
  });

  test('builds canonical hash routes and safe login redirect URLs', () => {
    expect(buildHashRoute('board', { card: 'WK-99', empty: '' })).toBe('#/board?card=WK-99');
    expect(buildHashRoute('pim')).toBe('#/pim');
    expect(buildLoginRedirectUrl('/ui', '#/board')).toBe(
      `/ui/login?next=${encodeURIComponent('/ui#/board')}`,
    );
    expect(buildLoginRedirectUrl('https://evil.example/x', '')).toBe(
      `/ui/login?next=${encodeURIComponent('/ui')}`,
    );
  });
});

describe('formatters & markdown sanitization', () => {
  test('shortHandle extracts 4-char UUID suffix and preserves short handles', () => {
    expect(shortHandle('AP-01950000-0000-7000-8000-00000000a1b2')).toBe('AP-a1b2');
    expect(shortHandle('WK-04')).toBe('WK-04');
    expect(shortHandle('')).toBe('');
  });

  test('safeAttachmentUrl rejects path traversal and invalid characters', () => {
    expect(safeAttachmentUrl('AT-0195abcd')).toBe('/ui/attachments/AT-0195abcd');
    expect(safeAttachmentUrl('../etc/passwd')).toBeNull();
    expect(safeAttachmentUrl('AT/bad')).toBeNull();
    expect(safeAttachmentUrl('')).toBeNull();
  });

  test('renderSafeMarkdown strips script tags and inline handlers', () => {
    const html = renderSafeMarkdown(
      '# Plan\n\nHello **world** <script>alert(1)</script><img src=x onerror="alert(2)">',
    );
    expect(html).toContain('<h1>Plan</h1>');
    expect(html).toContain('<strong>world</strong>');
    expect(html).not.toContain('<script');
    expect(html).not.toContain('onerror');
  });

  test('balanceMarkdownBackticks and truncateSafeMarkdown prevent mid-backtick leakage', () => {
    expect(balanceMarkdownBackticks('3. Run `python3 -m u')).toBe('3. Run `python3 -m u`');
    expect(balanceMarkdownBackticks('```bash\nls -la')).toBe('```bash\nls -la\n```');

    const html = renderSafeMarkdown('3. Run `python3 -m u');
    expect(html).toContain('<code>python3 -m u</code>');
    expect(html).not.toContain('`');

    const sample = 'Check status then run `python3 -m unittest discover tests` and report back.';
    const sliced = truncateSafeMarkdown(sample, 34);
    expect(sliced.truncated).toBe(true);
    expect(sliced.text).toBe('Check status then run…');
    expect(sliced.text).not.toContain('`');

    const wordClip = truncateAtWordBoundary('Alpha beta gamma delta epsilon', 18);
    expect(wordClip.truncated).toBe(true);
    expect(wordClip.text).toBe('Alpha beta gamma…');
  });

  test('compact numbers, MiB, and durations format cleanly', () => {
    expect(fmtCompactNumber(1_250_000)).toBe('1.25M');
    expect(fmtCompactNumber(14_500)).toBe('14.5k');
    expect(fmtMiB(2048)).toBe('2 GiB');
    expect(fmtMiB(512)).toBe('512 MiB');
    expect(fmtDuration(125)).toBe('2m 5s');
  });
});

describe('board column and routing helpers', () => {
  test('resolveCardColumn maps all lifecycle states including needs_plan_approval and done', () => {
    expect(resolveCardColumn(makeCard({ status: 'backlog' }))).toBe('backlog');
    expect(resolveCardColumn(makeCard({ status: 'planning' }))).toBe('planning');
    expect(resolveCardColumn(makeCard({ status: 'planned', plan_approved: false }))).toBe(
      'needs_plan_approval',
    );
    expect(resolveCardColumn(makeCard({ status: 'planned', plan_approved: true }))).toBe('planned');
    expect(resolveCardColumn(makeCard({ status: 'building' }))).toBe('building');
    expect(resolveCardColumn(makeCard({ status: 'verifying' }))).toBe('verifying');
    expect(resolveCardColumn(makeCard({ status: 'review' }))).toBe('review');
    expect(resolveCardColumn(makeCard({ status: 'approved_to_ship' }))).toBe('approved_to_ship');
    expect(resolveCardColumn(makeCard({ status: 'shipping' }))).toBe('approved_to_ship');
    expect(resolveCardColumn(makeCard({ status: 'done' }))).toBe('shipped');
    expect(resolveCardColumn(makeCard({ status: 'parked' }))).toBe('parked');
  });

  test('groupCardsByColumn filters by privacy_scope and sorts by priority', () => {
    const c1 = makeCard({ id: 'WK-1', status: 'backlog', priority: 200, privacy_scope: 'private_required' });
    const c2 = makeCard({ id: 'WK-2', status: 'backlog', priority: 50, privacy_scope: 'non_private' });
    const all = groupCardsByColumn([c1, c2], 'all');
    expect(all.backlog.map((c) => c.id)).toEqual(['WK-2', 'WK-1']);

    const priv = groupCardsByColumn([c1, c2], 'private_required');
    expect(priv.backlog.map((c) => c.id)).toEqual(['WK-1']);
  });

  test('formatStageRouteSummary summarizes uniform and mixed stage lanes', () => {
    const localCard = makeCard({ privacy_scope: 'private_required' });
    expect(formatStageRouteSummary(localCard)).toBe('LOCAL/lifeos-local');

    const hybridCard = makeCard({ privacy_scope: 'non_private' });
    expect(formatStageRouteSummary(hybridCard)).toBe('CLOUD/agy');
  });
});
