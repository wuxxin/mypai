import { describe, expect, test } from 'bun:test';
import {
  canSubmitBoardDecision,
  formatWaitAge,
  getBoardDecisionOptions,
  getCardWaitBadge,
  getColumnWaitSummary,
  resolveBoardDecisionOption,
  shouldCompactBoardColumn,
} from '../src/lib/board';

describe('board decision helpers', () => {
  test('review cards expose Ship, Request Changes (Adjust/Extend/Replan), and Park options in order', () => {
    const opts = getBoardDecisionOptions({
      status: 'review',
      needs_plan_approval: false,
      plan_approved: true,
    });
    expect(opts.map((o) => o.id)).toEqual([
      'ship',
      'request_adjust',
      'request_extend',
      'request_replan',
      'park_paused_in_review',
      'park_blocked',
      'park_someday',
    ]);
    expect(opts.map((o) => o.label)).toEqual([
      'Approve & Ship',
      'Request Changes — Adjust',
      'Request Changes — Extend',
      'Request Changes — Replan',
      'Park — Paused in Review',
      'Park — Blocked',
      'Park — Someday',
    ]);
  });

  test('noteRequired and showSkipReplan flags match each decision type', () => {
    const opts = getBoardDecisionOptions({
      status: 'review',
      needs_plan_approval: false,
      plan_approved: true,
    });
    const byId = Object.fromEntries(opts.map((o) => [o.id, o]));

    expect(byId.ship.noteRequired).toBe(false);
    expect(byId.ship.tone).toBe('emerald');
    expect(byId.ship.showSkipReplan).toBe(false);

    expect(byId.request_adjust.noteRequired).toBe(true);
    expect(byId.request_adjust.tone).toBe('amber');
    expect(byId.request_adjust.showSkipReplan).toBe(true);
    expect(byId.request_adjust.revisionKind).toBe('adjust');

    expect(byId.request_extend.noteRequired).toBe(true);
    expect(byId.request_extend.tone).toBe('amber');
    expect(byId.request_extend.showSkipReplan).toBe(false);
    expect(byId.request_extend.revisionKind).toBe('extend');

    expect(byId.request_replan.noteRequired).toBe(true);
    expect(byId.request_replan.tone).toBe('amber');
    expect(byId.request_replan.showSkipReplan).toBe(false);
    expect(byId.request_replan.revisionKind).toBe('replan');

    expect(byId.park_paused_in_review.noteRequired).toBe(false);
    expect(byId.park_paused_in_review.tone).toBe('slate');
    expect(byId.park_paused_in_review.parkReason).toBe('paused-in-review');

    expect(byId.park_blocked.parkReason).toBe('blocked');
    expect(byId.park_someday.parkReason).toBe('someday');
  });

  test('needs_plan_approval, ideas, backlog, parked, and terminal statuses expose context-aware options', () => {
    const planApprovalOpts = getBoardDecisionOptions({
      status: 'planned',
      needs_plan_approval: true,
      plan_approved: false,
    });
    expect(planApprovalOpts.map((o) => o.id)).toEqual([
      'approve_plan',
      'request_adjust',
      'request_extend',
      'request_replan',
      'replan',
      'park_blocked',
      'park_someday',
    ]);
    expect(planApprovalOpts[0].tone).toBe('emerald');
    expect(planApprovalOpts[0].noteRequired).toBe(false);
    expect(planApprovalOpts[1].noteRequired).toBe(true);
    expect(planApprovalOpts[2].noteRequired).toBe(true);
    expect(planApprovalOpts[3].noteRequired).toBe(true);

    const unapprovedPlannedOpts = getBoardDecisionOptions({
      status: 'planned',
      needs_plan_approval: false,
      plan_approved: false,
    });
    expect(unapprovedPlannedOpts.map((o) => o.id)).toEqual([
      'approve_plan',
      'request_adjust',
      'request_extend',
      'request_replan',
      'replan',
      'park_blocked',
      'park_someday',
    ]);

    const approvedPlannedOpts = getBoardDecisionOptions({
      status: 'planned',
      needs_plan_approval: false,
      plan_approved: true,
    });
    expect(approvedPlannedOpts.map((o) => o.id)).toEqual([
      'request_adjust',
      'request_extend',
      'request_replan',
      'replan',
      'park_someday',
      'park_blocked',
    ]);

    const ideasOpts = getBoardDecisionOptions({
      status: 'ideas',
      needs_plan_approval: false,
      plan_approved: false,
    });
    expect(ideasOpts.map((o) => o.id)).toEqual(['promote', 'park_someday', 'park_blocked']);

    const backlogOpts = getBoardDecisionOptions({
      status: 'backlog',
      needs_plan_approval: false,
      plan_approved: false,
    });
    expect(backlogOpts.map((o) => o.id)).toEqual([
      'park_someday',
      'park_blocked',
      'park_paused_in_review',
    ]);

    const parkedOpts = getBoardDecisionOptions({
      status: 'parked',
      needs_plan_approval: false,
      plan_approved: false,
    });
    expect(parkedOpts.map((o) => o.id)).toEqual(['resume']);

    expect(
      getBoardDecisionOptions({
        status: 'done',
        needs_plan_approval: false,
        plan_approved: true,
      }),
    ).toEqual([]);
    expect(
      getBoardDecisionOptions({
        status: 'shipped',
        needs_plan_approval: false,
        plan_approved: true,
      }),
    ).toEqual([]);
  });

  test('canSubmitBoardDecision enforces mandatory note only when noteRequired is true', () => {
    const opts = getBoardDecisionOptions({
      status: 'review',
      needs_plan_approval: false,
      plan_approved: true,
    });
    const ship = resolveBoardDecisionOption(opts, 'ship');
    const adjust = resolveBoardDecisionOption(opts, 'request_adjust');
    const park = resolveBoardDecisionOption(opts, 'park_someday');

    expect(canSubmitBoardDecision(ship, '')).toBe(true);
    expect(canSubmitBoardDecision(ship, '   ')).toBe(true);
    expect(canSubmitBoardDecision(park, '')).toBe(true);
    expect(canSubmitBoardDecision(adjust, '')).toBe(false);
    expect(canSubmitBoardDecision(adjust, '   \n\t  ')).toBe(false);
    expect(canSubmitBoardDecision(adjust, 'Fix spacing on header')).toBe(true);
    expect(canSubmitBoardDecision(null, 'anything')).toBe(false);
  });

  test('resolveBoardDecisionOption falls back to first available option when selection is invalid', () => {
    const opts = getBoardDecisionOptions({
      status: 'parked',
      needs_plan_approval: false,
      plan_approved: false,
    });
    expect(resolveBoardDecisionOption(opts, 'ship')?.id).toBe('resume');
    expect(resolveBoardDecisionOption([], 'ship')).toBeNull();
  });
});

describe('board review & plan approval waiting badges', () => {
  const nowMs = Date.parse('2026-12-21T12:00:00Z');
  const minsAgo = (m: number): string => new Date(nowMs - m * 60_000).toISOString();

  test('formatWaitAge formats sub-minute, minutes, hours, and days concisely', () => {
    expect(formatWaitAge(10_000)).toBe('<1m');
    expect(formatWaitAge(12 * 60_000)).toBe('12m');
    expect(formatWaitAge(120 * 60_000)).toBe('2h');
    expect(formatWaitAge(48 * 60 * 60_000)).toBe('2d');
  });

  test('getCardWaitBadge returns amber then escalates to rose at 30m or on last_error', () => {
    const freshReview = getCardWaitBadge(
      {
        status: 'review',
        plan_approved: true,
        needs_plan_approval: false,
        updated_at: minsAgo(12),
        last_error: null,
      },
      nowMs,
    );
    expect(freshReview?.severity).toBe('amber');
    expect(freshReview?.label).toBe('In Review · 12m');
    expect(freshReview?.hasError).toBe(false);

    const hangingReview = getCardWaitBadge(
      {
        status: 'review',
        plan_approved: true,
        needs_plan_approval: false,
        updated_at: minsAgo(120),
        last_error: null,
      },
      nowMs,
    );
    expect(hangingReview?.severity).toBe('rose');
    expect(hangingReview?.label).toBe('Hanging in Review · 2h');

    const failedReview = getCardWaitBadge(
      {
        status: 'review',
        plan_approved: true,
        needs_plan_approval: false,
        updated_at: minsAgo(2),
        last_error: 'Merge conflict during ship',
      },
      nowMs,
    );
    expect(failedReview?.severity).toBe('rose');
    expect(failedReview?.label).toBe('Ship failed — needs attention');
    expect(failedReview?.hasError).toBe(true);

    const planWait = getCardWaitBadge(
      {
        status: 'planned',
        plan_approved: false,
        needs_plan_approval: true,
        updated_at: minsAgo(8),
        last_error: null,
      },
      nowMs,
    );
    expect(planWait?.severity).toBe('amber');
    expect(planWait?.label).toBe('Plan OK Needed · 8m');

    const planHanging = getCardWaitBadge(
      {
        status: 'needs_plan_approval',
        plan_approved: false,
        needs_plan_approval: true,
        updated_at: minsAgo(45),
        last_error: null,
      },
      nowMs,
    );
    expect(planHanging?.severity).toBe('rose');
    expect(planHanging?.label).toBe('Plan Waiting · 45m');

    expect(
      getCardWaitBadge(
        {
          status: 'building',
          plan_approved: true,
          needs_plan_approval: false,
          updated_at: minsAgo(60),
          last_error: null,
        },
        nowMs,
      ),
    ).toBeNull();
  });

  test('getColumnWaitSummary highlights review and needs_plan_approval headers and escalates past 15m or error', () => {
    expect(getColumnWaitSummary('review', [], nowMs)).toBeNull();
    expect(
      getColumnWaitSummary('backlog', [{ updated_at: minsAgo(60), last_error: null }], nowMs),
    ).toBeNull();

    const waiting = getColumnWaitSummary(
      'review',
      [{ updated_at: minsAgo(10), last_error: null }],
      nowMs,
    );
    expect(waiting).toEqual({ count: 1, severity: 'amber', label: 'Waiting' });

    const hanging = getColumnWaitSummary(
      'review',
      [{ updated_at: minsAgo(16), last_error: null }],
      nowMs,
    );
    expect(hanging).toEqual({ count: 1, severity: 'rose', label: 'Hanging' });

    const errored = getColumnWaitSummary(
      'review',
      [
        { updated_at: minsAgo(5), last_error: null },
        { updated_at: minsAgo(2), last_error: 'ship failed' },
      ],
      nowMs,
    );
    expect(errored).toEqual({ count: 2, severity: 'rose', label: 'Needs Attention' });

    const planSummary = getColumnWaitSummary(
      'needs_plan_approval',
      [{ updated_at: minsAgo(5), last_error: null }],
      nowMs,
    );
    expect(planSummary).toEqual({ count: 1, severity: 'amber', label: 'Waiting' });
  });

  test('shouldCompactBoardColumn compacts empty non-review columns unless expanded or showAllEmpty', () => {
    expect(shouldCompactBoardColumn('backlog', 0)).toBe(true);
    expect(shouldCompactBoardColumn('verifying', 0)).toBe(true);
    expect(shouldCompactBoardColumn('review', 0)).toBe(false);
    expect(shouldCompactBoardColumn('backlog', 2)).toBe(false);
    expect(shouldCompactBoardColumn('backlog', 0, { showAllEmpty: true })).toBe(false);
    expect(
      shouldCompactBoardColumn('backlog', 0, { expandedEmptyCols: { backlog: true } }),
    ).toBe(false);
    expect(
      shouldCompactBoardColumn('backlog', 0, { expandedEmptyCols: new Set(['backlog']) }),
    ).toBe(false);
  });
});
