import { describe, expect, test } from 'bun:test';
import { summarizeCalibration } from '../src/lib/calibration';
import {
  buildCallTree,
  classifySessionStatus,
  deriveActiveRunsSummary,
  matchesSessionFilter,
  normalizeOneOffTurn,
  normalizeRpcTurn,
} from '../src/lib/telemetry';
import type { OverviewResponse, ValidityCalibrationResponse } from '../src/lib/types';

describe('Validity Gate calibration matrix helpers', () => {
  test('computes matrix row/column totals, precision, and Phase 14 flip readiness', () => {
    const payload: ValidityCalibrationResponse = {
      auto_approve_low_risk: false,
      totals: { evaluated: 25, decided: 24, undecided: 1, auto_approved: 0 },
      matrix: {
        approve: { shipped: 20, adjusted: 1 },
        needs_principal: { shipped: 1, extended: 1 },
        revise: { replanned: 1 },
      },
      low_risk_approve: {
        total: 21,
        shipped: 20,
        overridden: 1,
        precision: 20 / 21,
      },
      recent: [],
    };

    const summary = summarizeCalibration(payload);
    expect(summary.grandTotal).toBe(24);
    expect(summary.maxCell).toBe(20);
    expect(summary.colTotals.shipped).toBe(21);
    expect(summary.colTotals.adjusted).toBe(1);
    expect(summary.colTotals.extended).toBe(1);
    expect(summary.colTotals.replanned).toBe(1);
    expect(summary.colTotals.parked).toBe(0);
    expect(summary.lowRiskPrecisionPct).toBe(95.2);
    expect(summary.flipReady).toBe(true);
  });

  test('marks flipReady false when sample size or precision is below threshold', () => {
    const small: ValidityCalibrationResponse = {
      auto_approve_low_risk: false,
      totals: { evaluated: 5, decided: 5, undecided: 0, auto_approved: 0 },
      matrix: { approve: { shipped: 5 } },
      low_risk_approve: { total: 5, shipped: 5, overridden: 0, precision: 1.0 },
      recent: [],
    };
    expect(summarizeCalibration(small).flipReady).toBe(false);
  });
});

describe('telemetry normalization and call-tree builder', () => {
  test('normalizes RPC and one-off turns and filters by session', () => {
    const rpc = normalizeRpcTurn({
      session: 'principal-chat',
      turn_id: 7,
      model: 'qwen3.8',
      status: 'completed',
      input_tokens: 1200,
      output_tokens: 340,
      duration_ms: 1850,
    });
    expect(rpc.kind).toBe('rpc');
    expect(rpc.short_id).toBe('RPC #7');
    expect(matchesSessionFilter(rpc, 'session:principal-chat')).toBe(true);
    expect(matchesSessionFilter(rpc, 'other-session')).toBe(false);

    const oneoff = normalizeOneOffTurn({
      call_id: 'CL-01950000-0000-7000-8000-00000000beef',
      runner: 'omp-call',
      source: 'dagu:daily',
      status: 'done',
    });
    expect(oneoff.kind).toBe('oneoff');
    expect(oneoff.short_id).toBe('CL-beef');
  });

  test('builds nested call tree and guards against cycles', () => {
    const root = normalizeOneOffTurn({
      call_id: 'CL-root',
      source: 'parent',
      started_at: '2026-12-21T10:00:00Z',
    });
    const child = normalizeOneOffTurn({
      call_id: 'CL-child',
      parent_call_id: 'CL-root',
      source: 'child',
      started_at: '2026-12-21T10:00:01Z',
    });
    const cycA = normalizeOneOffTurn({
      call_id: 'CL-a',
      parent_call_id: 'CL-b',
      source: 'cyc-a',
      started_at: '2026-12-21T09:00:00Z',
    });
    const cycB = normalizeOneOffTurn({
      call_id: 'CL-b',
      parent_call_id: 'CL-a',
      source: 'cyc-b',
      started_at: '2026-12-21T09:00:01Z',
    });

    const tree = buildCallTree([root, child, cycA, cycB]);
    const rootNode = tree.find((n) => n.turn.call_id === 'CL-root');
    expect(rootNode).toBeDefined();
    expect(rootNode?.children).toHaveLength(1);
    expect(rootNode?.children[0].turn.call_id).toBe('CL-child');
    expect(rootNode?.children[0].depth).toBe(1);

    // Cycle nodes must still appear cleanly without infinite recursion
    const allIds = new Set<string>();
    function collect(nodes: typeof tree): void {
      for (const n of nodes) {
        allIds.add(n.turn.call_id);
        collect(n.children);
      }
    }
    collect(tree);
    expect(allIds.has('CL-a')).toBe(true);
    expect(allIds.has('CL-b')).toBe(true);
  });

  test('derives active runs from overview.active_runs and falls back gracefully when missing', () => {
    const empty = deriveActiveRunsSummary(null);
    expect(empty).toEqual({
      active_sessions: 0,
      busy_sessions: 0,
      running_turns: 0,
      active_board_cards: 0,
      total_running: 0,
    });

    const explicit = deriveActiveRunsSummary({
      active_runs: {
        active_sessions: 3,
        busy_sessions: 2,
        running_turns: 1,
        active_board_cards: 2,
        total_running: 4,
      },
    } as unknown as OverviewResponse);
    expect(explicit).toEqual({
      active_sessions: 3,
      busy_sessions: 2,
      running_turns: 1,
      active_board_cards: 2,
      total_running: 4,
    });

    const fallback = deriveActiveRunsSummary({
      agents: [
        { id: 'principal-chat', type: 'rpc', status: 'running', busy: true },
        { id: 'lifeos-ops', type: 'rpc', status: 'idle', busy: false },
        { id: 'old-agent', type: 'rpc', status: 'stopped', busy: false },
      ],
      rpc_turns: [{ call_id: 'rpc:1', status: 'running' }],
      oneoffs: [{ call_id: 'CL-1', status: 'running' }, { call_id: 'CL-2', status: 'done' }],
      board: {
        cards: [{ status: 'building' }, { status: 'review' }],
        in_flight_count: 1,
      },
    } as unknown as OverviewResponse);
    expect(fallback.active_sessions).toBe(2);
    expect(fallback.busy_sessions).toBe(1);
    expect(fallback.running_turns).toBe(2);
    expect(fallback.active_board_cards).toBe(1);
    expect(fallback.total_running).toBe(3);
  });

  test('classifySessionStatus distinguishes running, active, and idle sessions cleanly', () => {
    expect(classifySessionStatus({ busy: true, status: 'idle' })).toBe('running');
    expect(classifySessionStatus({ busy: false, status: 'working' })).toBe('running');
    expect(classifySessionStatus({ busy: false, status: 'active' })).toBe('active');
    expect(classifySessionStatus({ busy: false, status: 'ready' })).toBe('active');
    expect(classifySessionStatus({ busy: false, status: 'idle' })).toBe('idle');
    expect(classifySessionStatus({ busy: false, status: 'stopped' })).toBe('idle');
  });
});
