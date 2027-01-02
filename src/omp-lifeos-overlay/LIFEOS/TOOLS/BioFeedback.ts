#!/usr/bin/env bun
/**
 * @version 1.0.0-overlay
 * BioFeedback.ts — WellTrack-compatible Body/Pain journal & unified (Bio)-Feedback check-in CLI.
 *
 * Storage under $LIFEOS_CWD/USER/STATE/ (overrideable via LIFEOS_STATE_DIR):
 *   body.jsonl        — append-only body/pain journal, one JSON object per line
 *   body-current.json — derived snapshot using the 05:00 WellTrack day boundary
 *
 * Mind/Mood invariant:
 *   NEVER reads/writes log.jsonl or current.json directly.
 *   All Mind/Mood queries and writes delegate strictly to State.ts (`State.ts current` / `State.ts log`).
 *
 * Usage:
 *   bun BioFeedback.ts current [--json]
 *   bun BioFeedback.ts log-body --pain-free [--note "..."] [--source manual]
 *   bun BioFeedback.ts log-body --part back_neck --level 2 [--part front_head --level 1] [--note "..."] [--source manual]
 *   bun BioFeedback.ts log-body --entry back_lower_back_middle:3 [--note "..."] [--source manual]
 *   bun BioFeedback.ts checkin [--source manual|ui|hotkey|morning|evening] [--review morning|evening] [--dry-run|--print-surface]
 *   bun BioFeedback.ts export-welltrack [--output path.json]
 *   bun BioFeedback.ts parts [--json]
 */

import {
  appendFileSync,
  existsSync,
  mkdirSync,
  readFileSync,
  renameSync,
  writeFileSync,
} from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const SCRIPT_DIR = dirname(fileURLToPath(import.meta.url));

export const DEFAULT_DAY_START = "05:00";

export type BodySide = "front" | "back";
export type BodyGroup = "head_neck" | "back_spine" | "torso" | "shoulders_arms" | "legs_feet";

export interface BodyPartSpec {
  id: BodyPartId;
  side: BodySide;
  group: BodyGroup;
  label: string;
}

export interface PainLevelSpec {
  level: 0 | 1 | 2 | 3 | 4 | 5;
  label: string;
  display: string;
  welltrack_de: string;
}

export const PAIN_LEVELS: Record<0 | 1 | 2 | 3 | 4 | 5, PainLevelSpec> = {
  0: { level: 0, label: "Pain-Free", display: "0 Pain-Free", welltrack_de: "Schmerz Frei" },
  1: { level: 1, label: "Mild", display: "1 Mild", welltrack_de: "Leicht" },
  2: { level: 2, label: "Uncomfortable", display: "2 Uncomfortable", welltrack_de: "Unangenehm" },
  3: { level: 3, label: "Severe", display: "3 Severe", welltrack_de: "Stark" },
  4: { level: 4, label: "Horrible", display: "4 Horrible", welltrack_de: "Fürchterlich" },
  5: { level: 5, label: "Excruciating", display: "5 Excruciating", welltrack_de: "Vernichtend" },
};

/**
 * All 43 canonical WellTrack front/back body_part IDs (23 front + 20 back),
 * paired with English UI labels matching Gateway BioFeedbackSnapshotReader.
 */
export const CANONICAL_BODY_PARTS = [
  // Front (23)
  { id: "front_head", side: "front", group: "head_neck", label: "Head (Front)" },
  { id: "front_face", side: "front", group: "head_neck", label: "Face" },
  { id: "front_neck", side: "front", group: "head_neck", label: "Neck (Front)" },
  { id: "front_left_shoulder", side: "front", group: "shoulders_arms", label: "Left Shoulder (Front)" },
  { id: "front_right_shoulder", side: "front", group: "shoulders_arms", label: "Right Shoulder (Front)" },
  { id: "front_chest", side: "front", group: "torso", label: "Chest" },
  { id: "front_upper_abdomen", side: "front", group: "torso", label: "Upper Abdomen" },
  { id: "front_lower_abdomen", side: "front", group: "torso", label: "Lower Abdomen" },
  { id: "front_pelvis", side: "front", group: "torso", label: "Pelvis / Groin" },
  { id: "front_left_upper_arm", side: "front", group: "shoulders_arms", label: "Left Upper Arm (Front)" },
  { id: "front_right_upper_arm", side: "front", group: "shoulders_arms", label: "Right Upper Arm (Front)" },
  { id: "front_left_forearm", side: "front", group: "shoulders_arms", label: "Left Forearm (Front)" },
  { id: "front_right_forearm", side: "front", group: "shoulders_arms", label: "Right Forearm (Front)" },
  { id: "front_left_hand", side: "front", group: "shoulders_arms", label: "Left Hand (Front)" },
  { id: "front_right_hand", side: "front", group: "shoulders_arms", label: "Right Hand (Front)" },
  { id: "front_left_thigh", side: "front", group: "legs_feet", label: "Left Thigh (Front)" },
  { id: "front_right_thigh", side: "front", group: "legs_feet", label: "Right Thigh (Front)" },
  { id: "front_left_knee", side: "front", group: "legs_feet", label: "Left Knee" },
  { id: "front_right_knee", side: "front", group: "legs_feet", label: "Right Knee" },
  { id: "front_left_shin", side: "front", group: "legs_feet", label: "Left Shin" },
  { id: "front_right_shin", side: "front", group: "legs_feet", label: "Right Shin" },
  { id: "front_left_foot", side: "front", group: "legs_feet", label: "Left Foot (Front)" },
  { id: "front_right_foot", side: "front", group: "legs_feet", label: "Right Foot (Front)" },
  // Back (20)
  { id: "back_head", side: "back", group: "head_neck", label: "Head (Back)" },
  { id: "back_neck", side: "back", group: "back_spine", label: "Neck (Back / Cervical Spine)" },
  { id: "back_left_shoulder", side: "back", group: "shoulders_arms", label: "Left Shoulder (Back)" },
  { id: "back_right_shoulder", side: "back", group: "shoulders_arms", label: "Right Shoulder (Back)" },
  { id: "back_upper_back_left", side: "back", group: "back_spine", label: "Upper Back (Left)" },
  { id: "back_upper_back_middle", side: "back", group: "back_spine", label: "Upper Back (Middle / Thoracic Spine)" },
  { id: "back_upper_back_right", side: "back", group: "back_spine", label: "Upper Back (Right)" },
  { id: "back_lower_back_left", side: "back", group: "back_spine", label: "Lower Back (Left)" },
  { id: "back_lower_back_middle", side: "back", group: "back_spine", label: "Lower Back (Middle / Lumbar Spine)" },
  { id: "back_lower_back_right", side: "back", group: "back_spine", label: "Lower Back (Right)" },
  { id: "back_left_glute", side: "back", group: "legs_feet", label: "Left Glute / Hip" },
  { id: "back_right_glute", side: "back", group: "legs_feet", label: "Right Glute / Hip" },
  { id: "back_left_upper_arm", side: "back", group: "shoulders_arms", label: "Left Upper Arm (Back)" },
  { id: "back_right_upper_arm", side: "back", group: "shoulders_arms", label: "Right Upper Arm (Back)" },
  { id: "back_left_forearm", side: "back", group: "shoulders_arms", label: "Left Forearm (Back)" },
  { id: "back_right_forearm", side: "back", group: "shoulders_arms", label: "Right Forearm (Back)" },
  { id: "back_left_thigh", side: "back", group: "legs_feet", label: "Left Thigh (Back / Hamstring)" },
  { id: "back_right_thigh", side: "back", group: "legs_feet", label: "Right Thigh (Back / Hamstring)" },
  { id: "back_left_calf", side: "back", group: "legs_feet", label: "Left Calf" },
  { id: "back_right_calf", side: "back", group: "legs_feet", label: "Right Calf" },
] as const;

export type BodyPartId = (typeof CANONICAL_BODY_PARTS)[number]["id"];

export const BODY_PART_MAP: Record<string, BodyPartSpec> = Object.fromEntries(
  CANONICAL_BODY_PARTS.map((p) => [p.id, p as BodyPartSpec]),
);

/** Quick-pick anatomical regions offered in the compact A2UI check-in form. */
export const QUICK_PICK_BODY_PARTS: BodyPartId[] = [
  "front_head",
  "front_face",
  "back_head",
  "back_neck",
  "back_upper_back_middle",
  "back_lower_back_middle",
  "back_left_shoulder",
  "back_right_shoulder",
  "front_chest",
  "front_upper_abdomen",
  "front_lower_abdomen",
  "front_left_hand",
  "front_right_hand",
  "back_left_glute",
  "back_right_glute",
  "front_left_knee",
  "front_right_knee",
  "back_left_calf",
  "back_right_calf",
  "front_left_foot",
  "front_right_foot",
];

export interface BodyPartReading {
  body_part: BodyPartId;
  label: string;
  level: 0 | 1 | 2 | 3 | 4 | 5;
}

export interface BodyLogRecord {
  ts: string;
  day: string;
  kind: "pain_free" | "pain";
  entries: BodyPartReading[];
  note: string;
  source: string;
}

export interface ActiveBodyRegion {
  body_part: BodyPartId;
  label: string;
  level: 1 | 2 | 3 | 4 | 5;
  level_label: string;
  updated_at: string;
}

export interface BodyCurrentSnapshot {
  updated: string;
  day_start: string;
  current_day: string;
  last_body_at: string | null;
  last_kind: "pain_free" | "pain" | null;
  pain_free_today: boolean | null;
  active_regions: ActiveBodyRegion[];
  pain_free_days_14d: number;
  logged_days_14d: number;
  latest_note: string;
  total_entries: number;
}

export interface WellTrackExport {
  schema: "welltrack/1.0";
  exported_at: string;
  day_start: string;
  scale: Record<string, { en: string; de: string }>;
  body_parts_catalog: ReadonlyArray<BodyPartSpec>;
  days: Array<{
    day: string;
    pain_free: boolean;
    max_level: number;
    records: Array<{
      ts: string;
      day: string;
      kind: "pain_free" | "pain";
      pain_free: boolean;
      max_level: number;
      entries: Array<{
        body_part: BodyPartId;
        label: string;
        level: number;
        level_label: string;
        welltrack_de: string;
      }>;
      note: string;
      source: string;
    }>;
  }>;
  records: BodyLogRecord[];
}

// Resolved per call (never pinned at import time) so hermetic tests can swap LIFEOS_STATE_DIR / LIFEOS_CWD.
export function stateDir(): string {
  if (process.env.LIFEOS_STATE_DIR) return process.env.LIFEOS_STATE_DIR;
  if (process.env.LIFEOS_CWD) return join(process.env.LIFEOS_CWD, "USER", "STATE");
  return join(SCRIPT_DIR, "..", "USER", "STATE");
}

export const bodyLogPath = (): string => join(stateDir(), "body.jsonl");
export const bodyCurrentPath = (): string => join(stateDir(), "body-current.json");
export const stateToolPath = (): string => process.env.LIFEOS_STATE_TOOL || join(SCRIPT_DIR, "State.ts");

function ensureStateDir(): void {
  const dir = stateDir();
  if (!existsSync(dir)) mkdirSync(dir, { recursive: true, mode: 0o700 });
}

function writeJsonAtomic(targetPath: string, payload: unknown): void {
  ensureStateDir();
  const tmpPath = `${targetPath}.tmp.${process.pid}.${Date.now()}`;
  writeFileSync(tmpPath, JSON.stringify(payload, null, 2) + "\n", { encoding: "utf8", mode: 0o600 });
  renameSync(tmpPath, targetPath);
}

/**
 * Compute WellTrack logical day (YYYY-MM-DD) using a configurable local day-start boundary (default 05:00).
 * Timestamps before dayStart belong to the previous calendar day.
 */
export function welltrackDay(date: Date = new Date(), dayStart: string = DEFAULT_DAY_START): string {
  const match = dayStart.trim().match(/^(\d{1,2}):(\d{2})$/);
  const startH = match ? parseInt(match[1], 10) : 5;
  const startM = match ? parseInt(match[2], 10) : 0;
  const boundaryMinutes = startH * 60 + startM;
  const localMinutes = date.getHours() * 60 + date.getMinutes();

  const d = new Date(date.getFullYear(), date.getMonth(), date.getDate());
  if (localMinutes < boundaryMinutes) {
    d.setDate(d.getDate() - 1);
  }
  const yyyy = d.getFullYear();
  const mm = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  return `${yyyy}-${mm}-${dd}`;
}

export function isValidBodyPart(id: string): id is BodyPartId {
  return Object.prototype.hasOwnProperty.call(BODY_PART_MAP, id);
}

export function parsePainLevel(raw: string | number): (0 | 1 | 2 | 3 | 4 | 5) | null {
  const n = typeof raw === "number" ? raw : Number(String(raw).trim());
  if (!Number.isInteger(n) || n < 0 || n > 5) return null;
  return n as 0 | 1 | 2 | 3 | 4 | 5;
}

export function readBodyLog(): BodyLogRecord[] {
  const file = bodyLogPath();
  if (!existsSync(file)) return [];
  const raw = readFileSync(file, "utf8");
  const out: BodyLogRecord[] = [];
  for (const line of raw.split("\n")) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    try {
      const parsed = JSON.parse(trimmed) as BodyLogRecord;
      if (parsed && typeof parsed.ts === "string" && typeof parsed.day === "string") {
        out.push(parsed);
      }
    } catch {
      // Skip malformed line gracefully to preserve append-only resilience.
    }
  }
  return out;
}

function dayOffset(baseDay: string, deltaDays: number): string {
  const [y, m, d] = baseDay.split("-").map((v) => parseInt(v, 10));
  const dt = new Date(Date.UTC(y, (m || 1) - 1, d || 1));
  dt.setUTCDate(dt.getUTCDate() + deltaDays);
  const yy = dt.getUTCFullYear();
  const mm = String(dt.getUTCMonth() + 1).padStart(2, "0");
  const dd = String(dt.getUTCDate()).padStart(2, "0");
  return `${yy}-${mm}-${dd}`;
}

export function deriveBodyCurrent(
  records: BodyLogRecord[],
  now: Date = new Date(),
  dayStart: string = DEFAULT_DAY_START,
): BodyCurrentSnapshot {
  const currentDay = welltrackDay(now, dayStart);
  const windowStartDay = dayOffset(currentDay, -13);

  const sorted = [...records].sort((a, b) => a.ts.localeCompare(b.ts));
  const lastRecord = sorted.length > 0 ? sorted[sorted.length - 1] : null;

  const todayRecords = sorted.filter((r) => r.day === currentDay);
  let painFreeToday: boolean | null = null;
  const activeMap = new Map<BodyPartId, ActiveBodyRegion>();

  for (const rec of todayRecords) {
    if (rec.kind === "pain_free") {
      painFreeToday = true;
      activeMap.clear();
    } else {
      let hasPositive = false;
      for (const entry of rec.entries || []) {
        const spec = BODY_PART_MAP[entry.body_part];
        const label = spec ? spec.label : entry.label || entry.body_part;
        if (entry.level === 0) {
          activeMap.delete(entry.body_part);
        } else if (entry.level >= 1 && entry.level <= 5) {
          hasPositive = true;
          activeMap.set(entry.body_part, {
            body_part: entry.body_part,
            label,
            level: entry.level as 1 | 2 | 3 | 4 | 5,
            level_label: PAIN_LEVELS[entry.level].label,
            updated_at: rec.ts,
          });
        }
      }
      if (hasPositive) {
        painFreeToday = false;
      } else if (activeMap.size === 0) {
        painFreeToday = true;
      }
    }
  }

  const activeRegions = [...activeMap.values()].sort(
    (a, b) => b.level - a.level || a.body_part.localeCompare(b.body_part),
  );

  // 14-day window stats (inclusive of currentDay and previous 13 days).
  const byDay14 = new Map<string, { hasPain: boolean; hasPainFree: boolean }>();
  for (const rec of sorted) {
    if (rec.day < windowStartDay || rec.day > currentDay) continue;
    const agg = byDay14.get(rec.day) ?? { hasPain: false, hasPainFree: false };
    if (rec.kind === "pain_free") {
      agg.hasPainFree = true;
    } else if ((rec.entries || []).some((e) => e.level > 0)) {
      agg.hasPain = true;
    } else {
      agg.hasPainFree = true;
    }
    byDay14.set(rec.day, agg);
  }

  let painFreeDays14d = 0;
  for (const agg of byDay14.values()) {
    if (agg.hasPainFree && !agg.hasPain) {
      painFreeDays14d++;
    }
  }

  return {
    updated: now.toISOString(),
    day_start: dayStart,
    current_day: currentDay,
    last_body_at: lastRecord ? lastRecord.ts : null,
    last_kind: lastRecord ? lastRecord.kind : null,
    pain_free_today: painFreeToday,
    active_regions: activeRegions,
    pain_free_days_14d: painFreeDays14d,
    logged_days_14d: byDay14.size,
    latest_note: lastRecord?.note ?? "",
    total_entries: sorted.length,
  };
}

export interface LogBodyInput {
  painFree?: boolean;
  entries?: Array<{ body_part: string; level: number }>;
  note?: string;
  source?: string;
  day?: string;
  ts?: string;
  dayStart?: string;
}

export interface GatewayBioLogOptions {
  gatewayUrl?: string;
  gatewayToken?: string;
  fetchImpl?: typeof fetch;
}

const DEFAULT_GATEWAY_URL = "http://127.0.0.1:22085";

/**
 * Return true when live Principal Gateway writes should be used for `body.jsonl`
 * (Gateway `biofeedback.py` is sole writer SSOT whenever `MYPAI_GATEWAY_TOKEN` is set,
 * except when explicitly opted out or running inside hermetic `/tmp` / `LIFEOS_STATE_DIR` tests).
 */
export function shouldUseGatewayBioWriter(opts: {
  gatewayToken?: string;
  explicitDayOrTs?: boolean;
} = {}): boolean {
  if (process.env.BIOFEEDBACK_LOCAL_ONLY === "1") return false;
  if (opts.explicitDayOrTs) return false;
  const token = (opts.gatewayToken ?? process.env.MYPAI_GATEWAY_TOKEN ?? "").trim();
  if (!token) return false;
  const lifeosCwd = (process.env.LIFEOS_CWD || "").trim();
  const isHermeticTmp = lifeosCwd.startsWith("/tmp/") || lifeosCwd.startsWith("/var/tmp/");
  if (process.env.LIFEOS_STATE_DIR || isHermeticTmp) return false;
  return true;
}

/**
 * Thin Gateway writer delegating canonical `body.jsonl` writes to `POST /v1/biofeedback/log`
 * (making Gateway `biofeedback.py` the sole schema & writer SSOT when a Gateway token is present).
 */
export async function postBioLogToGateway(
  input: LogBodyInput,
  opts: GatewayBioLogOptions = {},
): Promise<{ ok: boolean; record?: Record<string, unknown>; error?: string }> {
  const token = (opts.gatewayToken ?? process.env.MYPAI_GATEWAY_TOKEN ?? "").trim();
  if (!token) {
    return { ok: false, error: "MYPAI_GATEWAY_TOKEN not configured" };
  }
  const baseUrl = (opts.gatewayUrl ?? process.env.PRINCIPAL_GATEWAY_URL ?? DEFAULT_GATEWAY_URL)
    .trim()
    .replace(/\/+$/, "");
  const entries = input.entries ?? [];
  const maxLevel = input.painFree
    ? 0
    : entries.reduce((acc, e) => Math.max(acc, Number(e.level) || 0), 0);
  const regions = input.painFree ? [] : entries.map((e) => String(e.body_part).trim()).filter(Boolean);
  const bodyPayload = {
    body: maxLevel,
    regions,
    note: (input.note || "").trim(),
    source: (input.source || "biofeedback").trim() || "biofeedback",
  };
  const fetchFn = opts.fetchImpl ?? fetch;
  try {
    const resp = await fetchFn(`${baseUrl}/v1/biofeedback/log`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${token}`,
      },
      body: JSON.stringify(bodyPayload),
    });
    if (!resp.ok) {
      return { ok: false, error: `Gateway returned HTTP ${resp.status}` };
    }
    const parsed = (await resp.json()) as Record<string, unknown>;
    return { ok: true, record: (parsed.entry as Record<string, unknown>) ?? parsed };
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : String(err) };
  }
}

export function logBody(input: LogBodyInput): { record: BodyLogRecord; current: BodyCurrentSnapshot } {
  const source = (input.source || "manual").trim() || "manual";
  const note = (input.note || "").trim();
  const dayStart = input.dayStart || DEFAULT_DAY_START;
  const now = input.ts ? new Date(input.ts) : new Date();
  if (Number.isNaN(now.getTime())) {
    throw new Error(`Invalid timestamp: ${input.ts}`);
  }
  const day = input.day?.trim() || welltrackDay(now, dayStart);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) {
    throw new Error(`Invalid day format (expected YYYY-MM-DD): ${day}`);
  }

  const rawEntries = input.entries ?? [];
  const validatedEntries: BodyPartReading[] = [];

  for (const item of rawEntries) {
    const partId = String(item.body_part || "").trim();
    if (!isValidBodyPart(partId)) {
      throw new Error(
        `Unknown body_part "${partId}". Run "BioFeedback.ts parts" for the 43 canonical WellTrack IDs.`,
      );
    }
    const level = parsePainLevel(item.level);
    if (level === null) {
      throw new Error(`Invalid pain level "${item.level}" for ${partId}: expected integer 0..5.`);
    }
    validatedEntries.push({
      body_part: partId,
      label: BODY_PART_MAP[partId].label,
      level,
    });
  }

  const hasNonZeroPain = validatedEntries.some((e) => e.level > 0);
  if (input.painFree && hasNonZeroPain) {
    throw new Error("Cannot combine --pain-free with pain intensity > 0.");
  }
  if (!input.painFree && validatedEntries.length === 0) {
    throw new Error("Provide either --pain-free or at least one --part/--level (or --entry part:level).");
  }

  const kind: "pain_free" | "pain" = input.painFree || !hasNonZeroPain ? "pain_free" : "pain";
  const finalEntries = kind === "pain_free" ? validatedEntries.filter((e) => e.level === 0) : validatedEntries;

  const record: BodyLogRecord = {
    ts: now.toISOString(),
    day,
    kind,
    entries: finalEntries,
    note,
    source,
  };

  ensureStateDir();
  appendFileSync(bodyLogPath(), JSON.stringify(record) + "\n", { encoding: "utf8", mode: 0o600 });
  const all = readBodyLog();
  const current = deriveBodyCurrent(all, now, dayStart);
  writeJsonAtomic(bodyCurrentPath(), current);
  return { record, current };
}

export function exportWellTrack(
  records: BodyLogRecord[] = readBodyLog(),
  now: Date = new Date(),
  dayStart: string = DEFAULT_DAY_START,
): WellTrackExport {
  const sorted = [...records].sort((a, b) => a.ts.localeCompare(b.ts));
  const grouped = new Map<string, BodyLogRecord[]>();
  for (const rec of sorted) {
    const arr = grouped.get(rec.day) ?? [];
    arr.push(rec);
    grouped.set(rec.day, arr);
  }

  const scale: Record<string, { en: string; de: string }> = {};
  for (const [k, spec] of Object.entries(PAIN_LEVELS)) {
    scale[k] = { en: spec.label, de: spec.welltrack_de };
  }

  const days = [...grouped.entries()]
    .sort((a, b) => a[0].localeCompare(b[0]))
    .map(([day, dayRecords]) => {
      const enriched = dayRecords.map((rec) => {
        const entries = (rec.entries || []).map((e) => {
          const lvl = (parsePainLevel(e.level) ?? 0) as 0 | 1 | 2 | 3 | 4 | 5;
          const partSpec = BODY_PART_MAP[e.body_part];
          return {
            body_part: e.body_part,
            label: partSpec ? partSpec.label : e.label,
            level: lvl,
            level_label: PAIN_LEVELS[lvl].label,
            welltrack_de: PAIN_LEVELS[lvl].welltrack_de,
          };
        });
        const maxLevel = entries.reduce((acc, e) => Math.max(acc, e.level), 0);
        return {
          ts: rec.ts,
          day: rec.day,
          kind: rec.kind,
          pain_free: rec.kind === "pain_free" && maxLevel === 0,
          max_level: maxLevel,
          entries,
          note: rec.note || "",
          source: rec.source || "manual",
        };
      });
      const dayMax = enriched.reduce((acc, r) => Math.max(acc, r.max_level), 0);
      return {
        day,
        pain_free: dayMax === 0 && enriched.some((r) => r.pain_free),
        max_level: dayMax,
        records: enriched,
      };
    });

  return {
    schema: "welltrack/1.0",
    exported_at: now.toISOString(),
    day_start: dayStart,
    scale,
    body_parts_catalog: CANONICAL_BODY_PARTS,
    days,
    records: sorted,
  };
}

/**
 * Build a canonical A2UI v0.8 (`a2ui/0.8`) UiSurface for the (Bio)-Feedback check-in.
 * Strictly uses the 11-component allowlist validated by `mypai.gateway.ui_surface.parse_ui_surface`.
 */
export function buildCheckinSurface(opts: { review?: "morning" | "evening" } = {}): Record<string, unknown> {
  const signedOptions = [
    { value: "-3", label: "-3" },
    { value: "-2", label: "-2" },
    { value: "-1", label: "-1" },
    { value: "+1", label: "+1" },
    { value: "+2", label: "+2" },
    { value: "+3", label: "+3" },
  ];

  const mindControls: Array<Record<string, unknown>> = [
    {
      type: "choice_group",
      id: "mind_e",
      label: "Energy (E)",
      options: signedOptions,
      multiple: false,
      required: false,
    },
    {
      type: "choice_group",
      id: "mind_m",
      label: "Mood (M)",
      options: signedOptions,
      multiple: false,
      required: false,
    },
  ];

  if (opts.review === "morning" || !opts.review) {
    mindControls.unshift({
      type: "choice_group",
      id: "mind_sc",
      label: "Sleep Quality (SC)",
      options: signedOptions,
      multiple: false,
      required: false,
    });
  }

  mindControls.push(
    {
      type: "choice_group",
      id: "mind_au",
      label: "Outlook (AU)",
      options: signedOptions,
      multiple: false,
      required: false,
    },
    {
      type: "choice_group",
      id: "mind_se",
      label: "Self-Worth (SE)",
      options: signedOptions,
      multiple: false,
      required: false,
    },
  );

  const regionOptions = QUICK_PICK_BODY_PARTS.map((id) => {
    const spec = BODY_PART_MAP[id];
    return { value: spec.id, label: `${spec.label} (${spec.id})` };
  });

  const levelOptions = ([1, 2, 3, 4, 5] as const).map((lvl) => ({
    value: String(lvl),
    label: PAIN_LEVELS[lvl].display,
  }));

  return {
    version: "a2ui/0.8",
    surface_id: opts.review ? `biofeedback-checkin-${opts.review}` : "biofeedback-checkin",
    title: "(Bio)-Feedback Check-In",
    components: [
      {
        type: "text",
        text: "Log Mind/Mood (-3 to +3, zero excluded) and Body/Pain (0 Pain-Free or localized 1–5). Leave any field blank to skip.",
        tone: "muted",
        monospace: false,
      },
      {
        type: "section",
        title: "Mind & Mood (-3..+3, no zero)",
        children: mindControls,
      },
      { type: "divider" },
      {
        type: "section",
        title: "Body & Pain (WellTrack 0–5)",
        children: [
          {
            type: "toggle",
            id: "body_pain_free",
            label: "0 Pain-Free",
            description: "Log an explicit pain-free state (distinct from no entry today).",
            default: false,
          },
          {
            type: "choice_group",
            id: "body_parts",
            label: "Body Regions (if experiencing pain)",
            options: regionOptions,
            multiple: true,
            required: false,
          },
          {
            type: "choice_group",
            id: "body_level",
            label: "Pain Intensity (1–5)",
            options: levelOptions,
            multiple: false,
            required: false,
          },
        ],
      },
      { type: "divider" },
      {
        type: "text_input",
        id: "note",
        label: "Note (optional)",
        placeholder: "Short verbatim context note...",
        multiline: false,
        required: false,
        default: "",
      },
    ],
    actions: [
      { id: "submit", label: "Save Check-In", style: "primary" },
      { id: "cancel", label: "Skip", style: "default" },
    ],
  };
}

const VALID_MIND_CONTROL_TO_DIM: Record<string, string> = {
  mind_sc: "SC",
  mind_e: "E",
  mind_m: "M",
  mind_au: "AU",
  mind_se: "SE",
};

const VALID_SIGNED_VALUES = new Set(["-3", "-2", "-1", "+1", "+2", "+3", "1", "2", "3"]);

export interface CheckinCommitResult {
  ok: boolean;
  skipped: boolean;
  mind_logged: string[];
  body_logged: BodyLogRecord | null;
  errors: string[];
}

/**
 * Commit structured A2UI form_answers.
 * Mind ratings ALWAYS delegate to `State.ts log` (never touching log.jsonl or current.json directly).
 * Body entries route through `POST /v1/biofeedback/log` when `MYPAI_GATEWAY_TOKEN` is configured
 * (sole writer SSOT), falling back to local `logBody()` only when offline or in hermetic tests.
 */
export async function commitCheckinAnswers(
  answers: Record<string, unknown>,
  opts: {
    source?: string;
    review?: "morning" | "evening";
    stateTool?: string;
    bunBin?: string;
    gatewayUrl?: string;
    gatewayToken?: string;
    fetchImpl?: typeof fetch;
  } = {},
): Promise<CheckinCommitResult> {
  const source = (opts.source || "biofeedback").trim() || "biofeedback";
  const note = typeof answers.note === "string" ? answers.note.trim() : "";
  const mindLogged: string[] = [];
  const errors: string[] = [];

  // 1. Mind/Mood — strict delegation to State.ts log
  const mindTokens: string[] = [];
  for (const [ctrlId, dimCode] of Object.entries(VALID_MIND_CONTROL_TO_DIM)) {
    const rawVal = answers[ctrlId];
    if (rawVal === undefined || rawVal === null || rawVal === "") continue;
    const strVal = String(rawVal).trim();
    if (!VALID_SIGNED_VALUES.has(strVal)) {
      errors.push(`Rejected invalid Mind value "${strVal}" for ${dimCode} (zero excluded; use -3..+3).`);
      continue;
    }
    const normalized = strVal.startsWith("+") || strVal.startsWith("-") ? strVal : `+${strVal}`;
    mindTokens.push(`${dimCode}${normalized}`);
  }

  if (mindTokens.length > 0) {
    const toolPath = opts.stateTool || stateToolPath();
    const bunBin = opts.bunBin || process.execPath || "bun";
    const argv = [bunBin, toolPath, "log", ...mindTokens, "--source", source];
    if (note) argv.push("--note", note);
    if (opts.review) argv.push("--review", opts.review);

    const proc = Bun.spawnSync(argv, {
      env: { ...process.env, LIFEOS_STATE_DIR: stateDir() },
      stdout: "pipe",
      stderr: "pipe",
    });
    if (proc.exitCode !== 0) {
      const stderr = proc.stderr.toString("utf8").trim();
      errors.push(`State.ts log failed (exit ${proc.exitCode}): ${stderr || "unknown error"}`);
    } else {
      mindLogged.push(...mindTokens);
    }
  }

  // 2. Body/Pain — delegate to POST /v1/biofeedback/log when MYPAI_GATEWAY_TOKEN is configured
  let bodyLogged: BodyLogRecord | null = null;
  const painFree = answers.body_pain_free === true || answers.body_pain_free === "true";
  const rawParts = Array.isArray(answers.body_parts)
    ? answers.body_parts.map((p) => String(p).trim()).filter(Boolean)
    : typeof answers.body_parts === "string" && answers.body_parts.trim()
      ? [answers.body_parts.trim()]
      : [];
  const rawLevel = answers.body_level;
  const useGateway = shouldUseGatewayBioWriter({ gatewayToken: opts.gatewayToken });

  async function writeBodyEntry(input: LogBodyInput): Promise<BodyLogRecord> {
    if (useGateway) {
      const gwRes = await postBioLogToGateway(input, {
        gatewayUrl: opts.gatewayUrl,
        gatewayToken: opts.gatewayToken,
        fetchImpl: opts.fetchImpl,
      });
      if (gwRes.ok && gwRes.record) {
        return gwRes.record as unknown as BodyLogRecord;
      }
    }
    return logBody(input).record;
  }

  if (painFree) {
    try {
      bodyLogged = await writeBodyEntry({ painFree: true, entries: [], note, source });
    } catch (err) {
      errors.push((err as Error).message);
    }
  } else if (rawParts.length > 0) {
    const parsedLevel = parsePainLevel(rawLevel as string | number);
    if (parsedLevel === null || parsedLevel === 0) {
      errors.push("Body regions selected without a valid pain intensity (1–5).");
    } else {
      try {
        bodyLogged = await writeBodyEntry({
          painFree: false,
          entries: rawParts.map((body_part) => ({ body_part, level: parsedLevel })),
          note,
          source,
        });
      } catch (err) {
        errors.push((err as Error).message);
      }
    }
  } else if (rawLevel !== undefined && rawLevel !== null && String(rawLevel).trim() !== "") {
    errors.push("Pain intensity selected without any affected body region.");
  }

  const skipped = mindLogged.length === 0 && bodyLogged === null && errors.length === 0;
  return {
    ok: errors.length === 0,
    skipped,
    mind_logged: mindLogged,
    body_logged: bodyLogged,
    errors,
  };
}

function extractFormAnswers(response: Record<string, unknown>): {
  status: string;
  actionId: string;
  answers: Record<string, unknown>;
} {
  const status = String(response.status || "").trim().toLowerCase();
  const meta =
    response.metadata && typeof response.metadata === "object"
      ? (response.metadata as Record<string, unknown>)
      : {};
  const candidates = [response.form_answers, meta.form_answers, response.values];
  let answers: Record<string, unknown> = {};
  let actionId = "";

  for (const cand of candidates) {
    if (cand && typeof cand === "object" && !Array.isArray(cand)) {
      const obj = cand as Record<string, unknown>;
      if (typeof obj.action_id === "string") actionId = obj.action_id.trim().toLowerCase();
      if (obj.values && typeof obj.values === "object" && !Array.isArray(obj.values)) {
        answers = obj.values as Record<string, unknown>;
      } else {
        answers = obj;
      }
      break;
    }
  }

  return { status, actionId, answers };
}

function formatHumanCurrent(snap: BodyCurrentSnapshot): string {
  const lines: string[] = [
    `Body/Pain (${snap.current_day}, day boundary ${snap.day_start})`,
  ];
  if (snap.pain_free_today === true) {
    lines.push("Today: 0 Pain-Free");
  } else if (snap.pain_free_today === false) {
    lines.push(`Today: Active pain (${snap.active_regions.length} region(s))`);
    for (const r of snap.active_regions) {
      lines.push(`  - ${r.label} (${r.body_part}): ${r.level} ${r.level_label}`);
    }
  } else {
    lines.push("Today: No body check-in logged yet");
  }
  lines.push(
    `14d summary: ${snap.pain_free_days_14d} pain-free day(s) / ${snap.logged_days_14d} logged day(s)`,
  );
  if (snap.last_body_at) {
    lines.push(`Last logged: ${snap.last_body_at}`);
  }
  if (snap.latest_note) {
    lines.push(`Latest note: ${snap.latest_note}`);
  }
  return lines.join("\n");
}

function parseLogBodyCliArgs(argv: string[]): LogBodyInput {
  let painFree = false;
  const entries: Array<{ body_part: string; level: number }> = [];
  let pendingPart: string | null = null;
  let note = "";
  let source = "manual";
  let day: string | undefined;
  let ts: string | undefined;

  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--pain-free") {
      painFree = true;
    } else if (arg === "--part" || arg === "--body-part") {
      const val = argv[++i];
      if (!val) throw new Error(`${arg} requires a body_part ID`);
      if (pendingPart !== null) {
        throw new Error(`--part "${pendingPart}" was not followed by --level`);
      }
      pendingPart = val;
    } else if (arg === "--level") {
      const val = argv[++i];
      if (val === undefined) throw new Error("--level requires an integer 0..5");
      if (pendingPart === null) {
        throw new Error("--level must follow --part <body_part>");
      }
      const lvl = parsePainLevel(val);
      if (lvl === null) throw new Error(`Invalid --level "${val}": expected integer 0..5`);
      entries.push({ body_part: pendingPart, level: lvl });
      pendingPart = null;
    } else if (arg === "--entry") {
      const val = argv[++i];
      if (!val || !val.includes(":")) {
        throw new Error("--entry requires <body_part>:<level> (e.g. back_neck:2)");
      }
      const [part, lvlRaw] = val.split(":", 2);
      const lvl = parsePainLevel(lvlRaw);
      if (lvl === null) throw new Error(`Invalid level in --entry "${val}": expected integer 0..5`);
      entries.push({ body_part: part, level: lvl });
    } else if (arg === "--note") {
      const val = argv[++i];
      if (val === undefined) throw new Error("--note requires a text argument");
      note = val;
    } else if (arg === "--source") {
      const val = argv[++i];
      if (!val) throw new Error("--source requires a value");
      source = val;
    } else if (arg === "--day") {
      const val = argv[++i];
      if (!val) throw new Error("--day requires YYYY-MM-DD");
      day = val;
    } else if (arg === "--ts") {
      const val = argv[++i];
      if (!val) throw new Error("--ts requires an ISO-8601 timestamp");
      ts = val;
    } else if (arg === "--json") {
      // handled by caller
    } else {
      throw new Error(`Unknown log-body argument: ${arg}`);
    }
  }
  if (pendingPart !== null) {
    throw new Error(`--part "${pendingPart}" is missing its matching --level <0..5>`);
  }
  return { painFree, entries, note, source, day, ts };
}

async function runCheckinCli(argv: string[]): Promise<number> {
  let source = "biofeedback";
  let review: "morning" | "evening" | undefined;
  let dryRun = false;
  let ttl = 600;
  let gatewayUrl: string | undefined;
  let askCmd = process.env.BIOFEEDBACK_ASK_BIN || "mypai";

  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--source") {
      const val = argv[++i];
      if (!val) {
        console.error("--source requires a value");
        return 1;
      }
      source = val;
    } else if (arg === "--review") {
      const val = argv[++i];
      if (val !== "morning" && val !== "evening") {
        console.error(`--review takes morning|evening, got "${val ?? ""}"`);
        return 1;
      }
      review = val;
    } else if (arg === "--dry-run" || arg === "--print-surface") {
      dryRun = true;
    } else if (arg === "--ttl" || arg === "--ttl-seconds") {
      const val = parseInt(argv[++i] || "", 10);
      if (!Number.isFinite(val) || val < 5) {
        console.error("--ttl requires a positive integer >= 5");
        return 1;
      }
      ttl = val;
    } else if (arg === "--gateway-url") {
      gatewayUrl = argv[++i];
    } else if (arg === "--ask-cmd") {
      askCmd = argv[++i] || askCmd;
    } else {
      console.error(`Unknown checkin argument: ${arg}`);
      return 1;
    }
  }

  const surface = buildCheckinSurface({ review });
  if (dryRun) {
    console.log(JSON.stringify(surface, null, 2));
    return 0;
  }

  const askBase = askCmd === "mypai" || askCmd.endsWith("/mypai") ? [askCmd, "ask"] : [askCmd];
  const askArgs = [
    ...askBase,
    "--question",
    "(Bio)-Feedback Check-In (Mind & Body)",
    "--ui-surface",
    JSON.stringify(surface),
    "--source",
    `biofeedback:${source}`,
    "--mode",
    "wait",
    "--urgency",
    "normal",
    "--ttl-seconds",
    String(ttl),
    "--free-text",
  ];
  if (gatewayUrl) {
    askArgs.push("--gateway-url", gatewayUrl);
  }

  const proc = Bun.spawnSync(askArgs, {
    env: process.env,
    stdout: "pipe",
    stderr: "pipe",
  });
  if (proc.exitCode !== 0) {
    const err = proc.stderr.toString("utf8").trim();
    console.error(`mypai ask failed (exit ${proc.exitCode}): ${err || "unknown error"}`);
    return 1;
  }

  const rawStdout = proc.stdout.toString("utf8").trim();
  let parsed: Record<string, unknown>;
  try {
    parsed = JSON.parse(rawStdout) as Record<string, unknown>;
  } catch (err) {
    console.error(`Failed to parse mypai ask JSON response: ${(err as Error).message}`);
    return 1;
  }

  const { status, actionId, answers } = extractFormAnswers(parsed);
  if (status !== "answered" || actionId === "cancel") {
    console.log(
      JSON.stringify({
        ok: true,
        skipped: true,
        status: status || "cancelled",
        mind_logged: [],
        body_logged: null,
      }),
    );
    return 0;
  }

  const committed = await commitCheckinAnswers(answers, { source, review, gatewayUrl });
  console.log(JSON.stringify(committed, null, 2));
  return committed.ok ? 0 : 1;
}

if (import.meta.main) {
  const [cmd, ...rest] = process.argv.slice(2);

  try {
    switch (cmd) {
      case "current": {
        const snap = deriveBodyCurrent(readBodyLog());
        if (rest.includes("--json")) {
          console.log(JSON.stringify(snap, null, 2));
        } else {
          console.log(formatHumanCurrent(snap));
        }
        break;
      }
      case "log-body": {
        const parsed = parseLogBodyCliArgs(rest);
        const useGateway = shouldUseGatewayBioWriter({
          explicitDayOrTs: Boolean(parsed.day || parsed.ts),
        });
        if (useGateway) {
          const gwRes = await postBioLogToGateway(parsed);
          if (gwRes.ok) {
            if (rest.includes("--json")) {
              console.log(JSON.stringify({ ok: true, via: "gateway", record: gwRes.record }, null, 2));
            } else {
              console.log(`Logged via Principal Gateway (${parsed.source || "manual"})`);
            }
            break;
          }
        }
        const { record, current } = logBody(parsed);
        if (rest.includes("--json")) {
          console.log(JSON.stringify({ ok: true, record, current }, null, 2));
        } else if (record.kind === "pain_free") {
          console.log(`Logged 0 Pain-Free (${record.day})${record.note ? ` — ${record.note}` : ""}`);
        } else {
          const summary = record.entries
            .map((e) => `${e.label} (${e.body_part}): ${e.level} ${PAIN_LEVELS[e.level].label}`)
            .join(", ");
          console.log(`Logged body pain (${record.day}): ${summary}${record.note ? ` — ${record.note}` : ""}`);
        }
        break;
      }
      case "checkin": {
        process.exit(await runCheckinCli(rest));
      }
      case "export-welltrack": {
        const outIdx = rest.indexOf("--output");
        const exported = exportWellTrack(readBodyLog());
        const serialized = JSON.stringify(exported, null, 2) + "\n";
        if (outIdx >= 0) {
          const outPath = rest[outIdx + 1];
          if (!outPath) {
            console.error("--output requires a file path");
            process.exit(1);
          }
          writeFileSync(outPath, serialized, "utf8");
          console.log(`Exported ${exported.records.length} record(s) to ${outPath}`);
        } else {
          process.stdout.write(serialized);
        }
        break;
      }
      case "parts": {
        if (rest.includes("--json")) {
          console.log(JSON.stringify(CANONICAL_BODY_PARTS, null, 2));
        } else {
          for (const p of CANONICAL_BODY_PARTS) {
            console.log(`${p.id.padEnd(26)} ${p.side.padEnd(6)} ${p.group.padEnd(15)} ${p.label}`);
          }
        }
        break;
      }
      default: {
        console.log(
          [
            "usage: BioFeedback.ts <command> [options]",
            "  current [--json]",
            "  log-body --pain-free | (--part <id> --level <0..5> | --entry <id>:<0..5>) [--note text] [--source s] [--day YYYY-MM-DD] [--json]",
            "  checkin [--source s] [--review morning|evening] [--dry-run|--print-surface] [--ttl sec]",
            "  export-welltrack [--output file.json]",
            "  parts [--json]",
          ].join("\n"),
        );
        process.exit(cmd ? 1 : 0);
      }
    }
  } catch (err) {
    console.error((err as Error).message);
    process.exit(1);
  }
}
