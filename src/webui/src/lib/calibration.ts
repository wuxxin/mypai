import type {
  BoardPrincipalOutcome,
  ValidityCalibrationResponse,
  ValidityVerdict,
} from './types';

export const CALIBRATION_VERDICTS: readonly ValidityVerdict[] = [
  'approve',
  'needs_principal',
  'revise',
] as const;

export const CALIBRATION_OUTCOMES: readonly BoardPrincipalOutcome[] = [
  'shipped',
  'adjusted',
  'extended',
  'replanned',
  'parked',
] as const;

export const VERDICT_LABELS: Record<ValidityVerdict, string> = {
  approve: 'Approve',
  needs_principal: 'Needs Principal',
  revise: 'Revise',
};

export const OUTCOME_LABELS: Record<BoardPrincipalOutcome, string> = {
  shipped: 'Shipped',
  adjusted: 'Adjusted',
  extended: 'Extended',
  replanned: 'Replanned',
  parked: 'Parked',
};

export interface CalibrationMatrixSummary {
  rows: Array<{
    verdict: ValidityVerdict;
    label: string;
    counts: Record<BoardPrincipalOutcome, number>;
    total: number;
  }>;
  colTotals: Record<BoardPrincipalOutcome, number>;
  grandTotal: number;
  maxCell: number;
  lowRiskPrecisionPct: number | null;
  flipReady: boolean;
}

export const PHASE14_FLIP_MIN_SAMPLES = 20;
export const PHASE14_FLIP_MIN_PRECISION = 0.95;

export function summarizeCalibration(
  data: ValidityCalibrationResponse | null | undefined,
): CalibrationMatrixSummary {
  const rawMatrix = data?.matrix ?? {};
  const colTotals: Record<BoardPrincipalOutcome, number> = {
    shipped: 0,
    adjusted: 0,
    extended: 0,
    replanned: 0,
    parked: 0,
  };
  let grandTotal = 0;
  let maxCell = 0;

  const rows = CALIBRATION_VERDICTS.map((verdict) => {
    const rawRow = rawMatrix[verdict] ?? {};
    const counts: Record<BoardPrincipalOutcome, number> = {
      shipped: 0,
      adjusted: 0,
      extended: 0,
      replanned: 0,
      parked: 0,
    };
    let total = 0;
    for (const outcome of CALIBRATION_OUTCOMES) {
      const val = Math.max(0, Math.floor(Number(rawRow[outcome] ?? 0)));
      counts[outcome] = val;
      total += val;
      colTotals[outcome] += val;
      if (val > maxCell) maxCell = val;
    }
    grandTotal += total;
    return {
      verdict,
      label: VERDICT_LABELS[verdict],
      counts,
      total,
    };
  });

  const lr = data?.low_risk_approve;
  let precision: number | null = null;
  if (lr) {
    if (typeof lr.precision === 'number' && !Number.isNaN(lr.precision)) {
      precision = lr.precision;
    } else if (lr.shipped + lr.overridden > 0) {
      precision = lr.shipped / (lr.shipped + lr.overridden);
    }
  }
  const lowRiskPrecisionPct = precision !== null ? Math.round(precision * 1000) / 10 : null;
  const decidedLowRisk = lr ? lr.shipped + lr.overridden : 0;
  const flipReady =
    precision !== null &&
    decidedLowRisk >= PHASE14_FLIP_MIN_SAMPLES &&
    precision >= PHASE14_FLIP_MIN_PRECISION;

  return {
    rows,
    colTotals,
    grandTotal,
    maxCell,
    lowRiskPrecisionPct,
    flipReady,
  };
}
