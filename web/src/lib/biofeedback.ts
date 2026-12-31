import type {
  BioFeedbackBodyEntry,
  BioFeedbackHistoryEntry,
  BioFeedbackMindDimension,
  BioFeedbackTrendPoint,
} from './types';

export const MIND_SCALE_VALUES = [-3, -2, -1, 1, 2, 3] as const;

export const WELLTRACK_PAIN_LABELS: Readonly<Record<number, string>> = {
  0: 'Pain-Free',
  1: 'Mild',
  2: 'Uncomfortable',
  3: 'Severe',
  4: 'Horrible',
  5: 'Excruciating',
};

export interface PainScaleOption {
  level: number;
  label: string;
  pillText: string;
}

export const WELLTRACK_LEVEL_SCALE: readonly PainScaleOption[] = [0, 1, 2, 3, 4, 5].map(
  (level) => ({
    level,
    label: WELLTRACK_PAIN_LABELS[level],
    pillText: `${level} ${WELLTRACK_PAIN_LABELS[level]}`,
  }),
);

/**
 * Pure-English labels for canonical WellTrack front/back body_part IDs.
 * Keeps lossless WellTrack IDs underneath while enforcing 100% English UI copy.
 */
export const BODY_PART_ENGLISH_LABELS: Readonly<Record<string, string>> = {
  front_head: 'Head (Front)',
  front_face: 'Face',
  front_neck: 'Neck (Front)',
  front_chest: 'Chest',
  front_chest_left: 'Chest (Left)',
  front_chest_right: 'Chest (Right)',
  front_abdomen: 'Abdomen',
  front_abdomen_upper: 'Upper Abdomen',
  front_abdomen_lower: 'Lower Abdomen',
  front_pelvis: 'Pelvis',
  front_shoulder_left: 'Left Shoulder (Front)',
  front_shoulder_right: 'Right Shoulder (Front)',
  front_upper_arm_left: 'Left Upper Arm (Front)',
  front_upper_arm_right: 'Right Upper Arm (Front)',
  front_elbow_left: 'Left Elbow (Front)',
  front_elbow_right: 'Right Elbow (Front)',
  front_forearm_left: 'Left Forearm (Front)',
  front_forearm_right: 'Right Forearm (Front)',
  front_wrist_left: 'Left Wrist',
  front_wrist_right: 'Right Wrist',
  front_hand_left: 'Left Hand',
  front_hand_right: 'Right Hand',
  front_hip_left: 'Left Hip',
  front_hip_right: 'Right Hip',
  front_thigh_left: 'Left Thigh (Front)',
  front_thigh_right: 'Right Thigh (Front)',
  front_knee_left: 'Left Knee',
  front_knee_right: 'Right Knee',
  front_shin_left: 'Left Shin',
  front_shin_right: 'Right Shin',
  front_ankle_left: 'Left Ankle',
  front_ankle_right: 'Right Ankle',
  front_foot_left: 'Left Foot',
  front_foot_right: 'Right Foot',
  back_head: 'Head (Back)',
  back_neck: 'Neck (Back)',
  back_shoulder_left: 'Left Shoulder (Back)',
  back_shoulder_right: 'Right Shoulder (Back)',
  back_upper_back_left: 'Upper Back (Left)',
  back_upper_back_middle: 'Upper Back (Middle)',
  back_upper_back_right: 'Upper Back (Right)',
  back_lower_back_left: 'Lower Back (Left)',
  back_lower_back_middle: 'Lower Back (Middle)',
  back_lower_back_right: 'Lower Back (Right)',
  back_glute_left: 'Left Glute',
  back_glute_right: 'Right Glute',
  back_thigh_left: 'Left Thigh (Back)',
  back_thigh_right: 'Right Thigh (Back)',
  back_knee_left: 'Left Knee (Back)',
  back_knee_right: 'Right Knee (Back)',
  back_calf_left: 'Left Calf',
  back_calf_right: 'Right Calf',
  back_heel_left: 'Left Heel',
  back_heel_right: 'Right Heel',
};

const KNOWN_GERMAN_PAIN_TERMS = new Map<string, string>([
  ['schmerz frei', 'Pain-Free'],
  ['schmerzfrei', 'Pain-Free'],
  ['leicht', 'Mild'],
  ['unangenehm', 'Uncomfortable'],
  ['stark', 'Severe'],
  ['fürchterlich', 'Horrible'],
  ['fuerchterlich', 'Horrible'],
  ['vernichtend', 'Excruciating'],
]);

const KNOWN_GERMAN_REGION_TERMS = new Map<string, string>([
  ['hws', 'Neck (Back)'],
  ['bws', 'Upper Back (Middle)'],
  ['lws', 'Lower Back (Middle)'],
  ['nacken', 'Neck (Back)'],
  ['rücken', 'Back'],
  ['ruecken', 'Back'],
  ['kopf', 'Head'],
]);

export function resolvePainLevelLabel(level: number, rawLabel?: string | null): string {
  const clamped = Math.max(0, Math.min(5, Math.round(Number.isFinite(level) ? level : 0)));
  const canonical = WELLTRACK_PAIN_LABELS[clamped];
  if (canonical) return canonical;
  const trimmed = String(rawLabel ?? '').trim();
  const mapped = KNOWN_GERMAN_PAIN_TERMS.get(trimmed.toLowerCase());
  return mapped ?? (trimmed || `Level ${clamped}`);
}

export function resolveBodyPartLabel(entry: Pick<BioFeedbackBodyEntry, 'body_part' | 'label'>): string {
  const id = String(entry.body_part ?? '').trim();
  const canonical = BODY_PART_ENGLISH_LABELS[id];
  if (canonical) return canonical;
  const rawLabel = String(entry.label ?? '').trim();
  if (rawLabel) {
    const mapped = KNOWN_GERMAN_REGION_TERMS.get(rawLabel.toLowerCase());
    if (mapped) return mapped;
    // Strip well-known German spine acronyms if they appear in upstream strings
    const cleaned = rawLabel.replace(/\b(HWS|BWS|LWS)\b/gi, '').replace(/\s+/g, ' ').trim();
    if (cleaned && !KNOWN_GERMAN_REGION_TERMS.has(cleaned.toLowerCase())) {
      return cleaned;
    }
  }
  if (!id) return 'Body Region';
  const parts = id.split('_').filter(Boolean);
  const side = parts[0] === 'front' ? 'Front' : parts[0] === 'back' ? 'Back' : null;
  const rest = side ? parts.slice(1) : parts;
  const titled = rest.map((p) => p.charAt(0).toUpperCase() + p.slice(1)).join(' ');
  return side ? `${titled} (${side})` : titled;
}

export function painLevelBadgeClass(level: number): string {
  if (level <= 0) {
    return 'border-emerald-500/45 bg-emerald-500/15 text-emerald-700 dark:border-emerald-500/50 dark:bg-emerald-500/20 dark:text-emerald-300';
  }
  if (level <= 2) {
    return 'border-amber-500/50 bg-amber-500/15 text-amber-800 dark:border-amber-400/50 dark:bg-amber-500/20 dark:text-amber-300';
  }
  return 'border-rose-500/50 bg-rose-500/15 text-rose-700 dark:border-rose-400/50 dark:bg-rose-500/20 dark:text-rose-300';
}

export function formatMindValue(val: number | null | undefined): string {
  if (val === null || val === undefined || !Number.isFinite(val) || val === 0) return '—';
  return val > 0 ? `+${val}` : String(val);
}

export function isMindDimensionStale(
  dim: Pick<BioFeedbackMindDimension, 'stale' | 'updated_at'>,
  nowMs: number = Date.now(),
): boolean {
  if (dim.stale) return true;
  if (!dim.updated_at) return false;
  const ts = Date.parse(dim.updated_at);
  if (Number.isNaN(ts)) return false;
  return nowMs - ts > 24 * 60 * 60 * 1000;
}

export type BioHistoryFilter = 'all' | 'mind' | 'body' | 'pain_free';

export function filterBioHistory(
  entries: readonly BioFeedbackHistoryEntry[],
  filter: BioHistoryFilter,
): BioFeedbackHistoryEntry[] {
  if (filter === 'all') return [...entries];
  if (filter === 'mind') return entries.filter((e) => e.kind === 'mind');
  if (filter === 'body') return entries.filter((e) => e.kind === 'pain');
  return entries.filter((e) => e.kind === 'pain_free');
}

export interface BioHistoryChip {
  text: string;
  tone: 'emerald' | 'amber' | 'rose' | 'sky';
}

export function formatHistoryChips(entry: BioFeedbackHistoryEntry): BioHistoryChip[] {
  if (entry.kind === 'pain_free') {
    return [{ text: '0 · Pain-Free', tone: 'emerald' }];
  }
  if (entry.kind === 'pain') {
    if (entry.entries.length > 0) {
      return entry.entries.map((item) => {
        const label = resolveBodyPartLabel(item).replace(/\s*\((Front|Back|Middle)\)\s*$/i, '');
        return {
          text: `${label} · ${item.level}`,
          tone: item.level <= 0 ? 'emerald' : item.level <= 2 ? 'amber' : 'rose',
        };
      });
    }
    return [{ text: 'Pain logged', tone: 'amber' }];
  }
  // Mind entry: display compact SC +2, E +1, AU +2 chips from summary map
  const chips: BioHistoryChip[] = [];
  for (const [k, v] of Object.entries(entry.summary ?? {})) {
    if (typeof v === 'number' && Number.isFinite(v) && v !== 0) {
      chips.push({
        text: `${k.toUpperCase()} ${formatMindValue(v)}`,
        tone: v > 0 ? 'emerald' : 'rose',
      });
    }
  }
  return chips;
}

export function findPeakActiveRegion(
  regions: readonly BioFeedbackBodyEntry[],
): BioFeedbackBodyEntry | null {
  let peak: BioFeedbackBodyEntry | null = null;
  for (const item of regions) {
    if (item.level <= 0) continue;
    if (!peak || item.level > peak.level) {
      peak = item;
    }
  }
  return peak;
}

/**
 * Per Phase 21 §2.4 Display Justification Contract:
 * Hide the 0-5 WellTrack pain scale legend when Today = 0 · Pain-Free
 * (zero active regions with level > 0), revealing it only on hover/active focus
 * or whenever any body region has level > 0.
 */
export function shouldShowPainScaleLegend(
  opts: {
    activeRegions: readonly BioFeedbackBodyEntry[];
    painFreeToday: boolean | null | undefined;
    hoveredOrFocused?: boolean;
  },
): boolean {
  if (opts.hoveredOrFocused) return true;
  if (opts.activeRegions.some((r) => r.level > 0)) return true;
  if (opts.painFreeToday === true) return false;
  return false;
}

export type BioTrendFilter = 'all' | 'mind' | 'body' | 'scale';

export interface QuickBodyRegionChip {
  key: string;
  label: string;
  painFree?: boolean;
}

export const QUICK_BODY_REGIONS: readonly QuickBodyRegionChip[] = [
  { key: 'neck', label: 'Neck' },
  { key: 'back', label: 'Back' },
  { key: 'shoulders', label: 'Shoulders' },
  { key: 'head', label: 'Head' },
  { key: 'knee', label: 'Knee' },
  { key: 'pain_free', label: 'Pain-Free', painFree: true },
] as const;

export interface BioTrendSummary {
  mindAvg: number | null;
  bodyAvg: number | null;
  latestWeightKg: number | null;
  weightDelta14d: number | null;
  latestFatPct: number | null;
  latestMuscleKg: number | null;
}

export function deriveTrendPoints(
  trend14d: readonly BioFeedbackTrendPoint[] | undefined,
  history14d: readonly BioFeedbackHistoryEntry[],
): BioFeedbackTrendPoint[] {
  if (Array.isArray(trend14d) && trend14d.length > 0) {
    return trend14d.slice(-14);
  }
  const byDay = new Map<string, { mind: number[]; bodyMax: number | null; painFree: boolean | null }>();
  for (const entry of history14d) {
    const day = String(entry.day ?? '').trim() || String(entry.ts ?? '').slice(0, 10);
    if (!day) continue;
    const bucket = byDay.get(day) ?? { mind: [], bodyMax: null, painFree: null };
    if (entry.kind === 'mind') {
      const vals = Object.values(entry.summary ?? {}).filter(
        (v): v is number => typeof v === 'number' && Number.isFinite(v) && v !== 0,
      );
      if (vals.length > 0) {
        bucket.mind.push(vals.reduce((a, b) => a + b, 0) / vals.length);
      }
    } else if (entry.kind === 'pain_free') {
      bucket.painFree = true;
      if (bucket.bodyMax === null) bucket.bodyMax = 0;
    } else if (entry.kind === 'pain') {
      const maxLvl = entry.entries.reduce((m, e) => Math.max(m, e.level), 0);
      bucket.bodyMax = Math.max(bucket.bodyMax ?? 0, maxLvl);
      bucket.painFree = false;
    }
    byDay.set(day, bucket);
  }
  const days = [...byDay.keys()].sort().slice(-14);
  return days.map((day) => {
    const b = byDay.get(day)!;
    const mindAvg = b.mind.length > 0 ? Math.round((b.mind.reduce((a, x) => a + x, 0) / b.mind.length) * 10) / 10 : null;
    return {
      day,
      mind_avg: mindAvg,
      body_max: b.bodyMax,
      body_level: b.bodyMax,
      pain_free: b.painFree,
    };
  });
}

export function computeBioTrendSummary(points: readonly BioFeedbackTrendPoint[]): BioTrendSummary {
  const mindVals = points
    .map((p) => p.mind_avg ?? p.mind_latest ?? null)
    .filter((v): v is number => typeof v === 'number' && Number.isFinite(v) && v !== 0);
  const bodyVals = points
    .map((p) => p.body_max ?? p.body_level ?? null)
    .filter((v): v is number => typeof v === 'number' && Number.isFinite(v));
  const weights = points
    .map((p) => p.weight_kg ?? null)
    .filter((v): v is number => typeof v === 'number' && Number.isFinite(v));
  const fats = points
    .map((p) => p.body_fat_pct ?? null)
    .filter((v): v is number => typeof v === 'number' && Number.isFinite(v));
  const muscles = points
    .map((p) => p.muscle_mass_kg ?? null)
    .filter((v): v is number => typeof v === 'number' && Number.isFinite(v));

  return {
    mindAvg:
      mindVals.length > 0
        ? Math.round((mindVals.reduce((a, b) => a + b, 0) / mindVals.length) * 10) / 10
        : null,
    bodyAvg:
      bodyVals.length > 0
        ? Math.round((bodyVals.reduce((a, b) => a + b, 0) / bodyVals.length) * 10) / 10
        : null,
    latestWeightKg: weights.length > 0 ? weights[weights.length - 1] : null,
    weightDelta14d:
      weights.length >= 2
        ? Math.round((weights[weights.length - 1] - weights[0]) * 10) / 10
        : null,
    latestFatPct: fats.length > 0 ? fats[fats.length - 1] : null,
    latestMuscleKg: muscles.length > 0 ? muscles[muscles.length - 1] : null,
  };
}

export function parseOptionalMetric(raw: string): number | null {
  const cleaned = raw.trim().replace(',', '.');
  if (!cleaned) return null;
  const num = Number(cleaned);
  if (!Number.isFinite(num) || num <= 0) return null;
  return Math.round(num * 100) / 100;
}
