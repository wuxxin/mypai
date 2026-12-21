import { describe, expect, test } from 'bun:test';
import { summarizeCalibration } from '../src/lib/calibration';
import {
  buildCallTree,
  matchesSessionFilter,
  normalizeOneOffTurn,
  normalizeRpcTurn,
} from '../src/lib/telemetry';
import type { ValidityCalibrationResponse } from '../src/lib/types';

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
});
