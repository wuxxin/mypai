#!/usr/bin/env bun
/**
 * @version 1.2.1-overlay
 * State.ts — short-form current-state journal (M+2 / MT-1 style entries).
 *
 * ONE rating scale, one direction: higher is better on every rated dimension.
 *   signed: -3 -2 -1 +1 +2 +3, zero excluded to force a directed choice — it is a refused value,
 *   never a midpoint (MoodProtocol). Includes the 13 mood-tracking protocol dimensions (E..PR + SC)
 *   plus core H/S/R/F/C/CF, and freshness counters W/K/A. Supports `--review evening|morning`,
 *   `mood-md`, and idempotent `migrate-scale` alongside v10 custom roster & affirmation streak sync.
 * Freshness is per-dimension, three tiers (fresh/aging/stale) from windows
 * declared in DIMENSIONS; current.json mirrors the windows for jq consumers.
 *
 * Data lives in LIFEOS/USER/STATE/ (principal data, release-excluded):
 *   log.jsonl     — append-only journal, one entry per line
 *   current.json  — derived snapshot (latest value + ts per dimension)
 *
 * Consumers: LIFEOS_StatusLine.sh (jq read of current.json — never spawns bun),
 * the state-logging skill, the Interview skill.
 *
 * Usage:
 *   bun State.ts log "M2"                  # rate mood 2
 *   bun State.ts log "M1 slept badly"      # rating + note
 *   bun State.ts log "M+2" --note "M1 MacBook" --source interview
 *   bun State.ts log "W"                   # reset workout freshness
 *   bun State.ts log "H3" --source interview
 *   bun State.ts reset W                   # same as bare-letter log (any freshness letter)
 *   bun State.ts current [--json]          # snapshot, human or JSON
 *   bun State.ts statusline                # compact plain-text segment
 */

import { appendFileSync, existsSync, mkdirSync, readFileSync, realpathSync, writeFileSync } from "fs";
import { dirname, join, relative, resolve, isAbsolute } from "path";
import { fileURLToPath } from "url";
import { invariant, InvariantViolation } from "./Invariant";
import { loadLifeosConfig } from "./LifeosConfig";

const SCRIPT_DIR = dirname(fileURLToPath(import.meta.url));
// Resolved per call, never at import: bun test shares one process across files, so an import-time constant
// would pin whichever LIFEOS_STATE_DIR the first importer saw.
const stateDir = (): string => process.env.LIFEOS_STATE_DIR || join(SCRIPT_DIR, "..", "USER", "STATE");
const logPath = (): string => join(stateDir(), "log.jsonl");
const currentPath = (): string => join(stateDir(), "current.json");

// Every dimension reads the same direction: higher is better, 1-5. Nothing on
// the roster is inverted, so the statusline ramp never flips. Any dimension that
// would rate a pressure's INTENSITY is expressed through CF instead, which reads
// the same axis from the good end. Roster and its history:
// The state-logging skill’s customization Config.md
//
// CF (creative freedom) rates access to inner creativity. C joins it as the
// OUTCOME to CF's condition: freedom describes the conditions for creativity, C
// rates what actually came out. Deliberately independent and hand-rated, never
// derived from CF — high freedom with low output is exactly the signal worth
// catching.
// E (energy) is likewise its own dimension, not a proxy for mood or sleep.
//
// Parser note: the shorthand regex takes letters greedily ({1,2}), so single-letter
// C never shadows CF — "CF2" still parses as CF.
//
// Each dimension decays at its own rate, so
// staleness is per-dim, never a global constant. Rating dims carry freshH/staleH
// (hours): age ≤ freshH → fresh · ≤ staleH → aging · beyond → stale. Freshness
// dims carry targetDays (the cadence the counter exists to protect): days ≤
// target → fresh · ≤ 2×target → aging · beyond → stale. These windows are the
// single source of truth — deriveCurrent mirrors them into current.json so the
// statusline can tier in pure jq without spawning bun.
// `label` is the DISPLAY name (statusline and any dashboard) — the input
// grammar stays the single letters, but rendered output always uses words:
// bare letters are not readable at a glance.
function habitTargets(): Record<string, number> {
  try {
    const { integrations } = loadLifeosConfig();
    const targets = (integrations.state_log as { freshness_days?: unknown } | undefined)?.freshness_days;
    if (!targets || typeof targets !== "object") return {};
    return Object.fromEntries(Object.entries(targets).filter(([, days]) =>
      typeof days === "number" && Number.isFinite(days) && days > 0
    ));
  } catch {
    return {};
  }
}

export interface DimensionSpec {
  name: string;
  label: string;
  kind: "rating" | "freshness";
  scale?: "signed";
  freshH?: number;
  staleH?: number;
  targetDays?: number;
  nudge?: boolean;
}

const builtInDimensions = (targets: Record<string, number>): Record<string, DimensionSpec> => ({
  H: { name: "overall", label: "OVR", kind: "rating", scale: "signed", freshH: 24, staleH: 72 },
  // The 13 signed mood-tracking protocol dimensions (MoodProtocol), in question order.
  E: { name: "energy", label: "ENRG", kind: "rating", scale: "signed", freshH: 12, staleH: 36 },
  MT: { name: "motivation", label: "MOTIV", kind: "rating", scale: "signed", freshH: 24, staleH: 72 },
  UR: { name: "inner calm", label: "UNRUH", kind: "rating", scale: "signed", freshH: 24, staleH: 72 },
  TP: { name: "temperament", label: "TEMP", kind: "rating", scale: "signed", freshH: 24, staleH: 72 },
  AN: { name: "fearlessness", label: "ANGST", kind: "rating", scale: "signed", freshH: 24, staleH: 72 },
  FK: { name: "focus", label: "FOKUS", kind: "rating", scale: "signed", freshH: 24, staleH: 72 },
  M: { name: "gluecklichkeit", label: "MOOD", kind: "rating", scale: "signed", freshH: 12, staleH: 36 },
  AU: { name: "outlook", label: "AUSBL", kind: "rating", scale: "signed", freshH: 24, staleH: 72 },
  SE: { name: "self-worth", label: "SELBW", kind: "rating", scale: "signed", freshH: 24, staleH: 72 },
  ST: { name: "stability", label: "STAB", kind: "rating", scale: "signed", freshH: 24, staleH: 72 },
  SZ: { name: "social drive", label: "SOZ", kind: "rating", scale: "signed", freshH: 24, staleH: 72 },
  PR: { name: "productivity", label: "PROD", kind: "rating", scale: "signed", freshH: 24, staleH: 72 },
  S: { name: "sleep", label: "SLEEP", kind: "rating", scale: "signed", freshH: 18, staleH: 36 },
  SC: { name: "sleep quality", label: "SLQAL", kind: "rating", scale: "signed", freshH: 18, staleH: 36 },
  R: { name: "relationships", label: "RELS", kind: "rating", scale: "signed", freshH: 72, staleH: 168 },
  F: { name: "financial", label: "FIN", kind: "rating", scale: "signed", freshH: 72, staleH: 168 },
  C: { name: "overall creativity", label: "CREAT", kind: "rating", scale: "signed", freshH: 24, staleH: 72 },
  CF: { name: "creative freedom", label: "FREE", kind: "rating", scale: "signed", freshH: 24, staleH: 72 },
  W: { name: "workout", label: "WKOUT", kind: "freshness", targetDays: targets.W ?? 2, nudge: (targets.W ?? 2) !== undefined },
  K: { name: "walk", label: "WALK", kind: "freshness", targetDays: targets.K ?? 1, nudge: (targets.K ?? 1) !== undefined },
  A: { name: "affirmation", label: "AFFIRM", kind: "freshness", targetDays: targets.A ?? 1 },
});

/** Where an install keeps its own roster. LIFEOS_STATE_ROSTER points elsewhere (tests). */
export const rosterPath = (): string =>
  process.env.LIFEOS_STATE_ROSTER || join(SCRIPT_DIR, "..", "USER", "CONFIG", "state-dimensions.json");

const positive = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v) && v > 0;

/**
 * Parse a roster file: {"dimensions": {"<letter>": {name, label, kind, freshH, staleH} | {name, label,
 * kind: "freshness", targetDays?, nudge?}}}, in display order. A freshness letter without targetDays takes
 * the configured freshness_days target; nudge needs a target. Public issue #3086 (moved from #2627, @hjbrandt).
 */
export function parseRoster(text: string, targets: Record<string, number>): Record<string, DimensionSpec> | { error: string } {
  let doc: unknown;
  try { doc = JSON.parse(text); } catch (e) { return { error: `not JSON: ${(e as Error).message}` }; }
  const dims = (doc as { dimensions?: unknown } | null)?.dimensions;
  if (!dims || typeof dims !== "object" || Array.isArray(dims)) return { error: 'needs a "dimensions" object keyed by letter' };
  const out: Record<string, DimensionSpec> = {};
  for (const [letter, raw] of Object.entries(dims as Record<string, unknown>)) {
    if (!/^[A-Z]{1,2}$/.test(letter)) return { error: `"${letter}" is not one or two capital letters` };
    const s = raw as Partial<DimensionSpec> | null;
    if (!s || typeof s.name !== "string" || !s.name || typeof s.label !== "string" || !s.label) return { error: `${letter} needs a name and a label` };
    if (s.kind === "rating") {
      if (!positive(s.freshH) || !positive(s.staleH) || s.freshH > s.staleH) return { error: `${letter} needs freshH ≤ staleH, both positive hours` };
      out[letter] = { name: s.name, label: s.label, kind: "rating", scale: "signed", freshH: s.freshH, staleH: s.staleH };
    } else if (s.kind === "freshness") {
      if (s.targetDays !== undefined && !positive(s.targetDays)) return { error: `${letter} targetDays must be a positive number` };
      if (s.nudge !== undefined && typeof s.nudge !== "boolean") return { error: `${letter} nudge must be true or false` };
      const targetDays = s.targetDays ?? targets[letter];
      out[letter] = { name: s.name, label: s.label, kind: "freshness", targetDays, ...(s.nudge ? { nudge: targetDays !== undefined } : {}) };
    } else {
      return { error: `${letter} kind must be "rating" or "freshness"` };
    }
  }
  if (Object.keys(out).length === 0) return { error: "lists no dimensions" };
  return out;
}

export interface ParsedLogArgs {
  entries: ParsedEntry[];
  source: string;
  journalDay?: string;
  note?: string;
}

/**
 * Attach an explicit verbatim note (trimmed, non-empty) to parsed entries without
 * running the note text through `parseEntries()`.
 */
export function attachExplicitNote(entries: ParsedEntry[], note: string | undefined): ParsedEntry[] {
  const trimmed = note?.trim();
  if (!trimmed) return entries;
  return entries.map((entry) => ({ ...entry, note: trimmed }));
}

/**
 * Parse CLI arguments for `State.ts log`, extracting `--source`, `--review`, and `--note`
 * before parsing positional tokens so explicit `--note` text is preserved verbatim.
 */
export function parseLogArgs(
  argv: string[],
  now: Date = new Date(),
): ParsedLogArgs | { error: string } {
  let source = "manual";
  let journalDay: string | undefined;
  let explicitNote: string | undefined;
  const positional: string[] = [];

  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--source") {
      if (i + 1 >= argv.length) return { error: "--source requires a value" };
      source = argv[++i];
    } else if (arg === "--review") {
      const kind = argv[++i];
      if (kind !== "evening" && kind !== "morning") {
        return { error: `--review takes evening|morning, got "${kind ?? ""}"` };
      }
      if (kind === "evening" && now.getHours() < 6) {
        journalDay = new Date(now.getTime() - 86_400_000).toLocaleDateString("sv");
      }
    } else if (arg === "--note") {
      if (i + 1 >= argv.length) return { error: "--note requires a text argument" };
      explicitNote = argv[++i];
    } else {
      positional.push(arg);
    }
  }

  const input = positional.join(" ").trim();
  if (!input) return { error: "log requires an entry (e.g. M+2)" };

  const parsed = parseEntries(input);
  if ("error" in parsed) return parsed;

  const trimmedNote = explicitNote?.trim() || undefined;
  const entries = attachExplicitNote(parsed, trimmedNote);
  return {
    entries,
    source,
    ...(journalDay ? { journalDay } : {}),
    ...(trimmedNote ? { note: trimmedNote } : {}),
  };
}

/** The install's roster when the file exists and parses, the built-in roster otherwise. A bad file warns and falls back. */
export function loadRoster(path: string, targets: Record<string, number>): Record<string, DimensionSpec> {
  if (!existsSync(path)) return builtInDimensions(targets);
  const parsed = parseRoster(readFileSync(path, "utf8"), targets);
  if ("error" in parsed && typeof parsed.error === "string") {
    console.error(`State: ignoring ${path} (${parsed.error}); using the built-in dimensions`);
    return builtInDimensions(targets);
  }
  return parsed as Record<string, DimensionSpec>;
}

export const DIMENSIONS: Record<string, DimensionSpec> = loadRoster(rosterPath(), habitTargets());

// The statusline, Pulse and Socrates read the roster from here instead of keeping their own letter lists, so a
// letter changed above reaches all of them. `nudge` marks a freshness habit the statusline names when due
// when it has a configured target, which Socrates also uses. Affirmation is tracked without a nudge.
// public issue #2627, @hjbrandt
export const dimsOfKind = (kind: "rating" | "freshness"): string[] => Object.keys(DIMENSIONS).filter((d) => DIMENSIONS[d].kind === kind);
export const nudgedDims = (): string[] => dimsOfKind("freshness").filter((d) => DIMENSIONS[d].nudge === true);

export type FreshnessTier = "fresh" | "aging" | "stale";

export interface StateEntry {
  ts: string; // ISO 8601
  dim: string; // roster letter
  value: number | null; // signed ±3 (zero refused); null = freshness reset with no rating
  raw?: number; // pre-clamp value when it differed
  scale?: "signed"; // present on signed entries and migrated legacy entries
  note?: string;
  day?: string; // journal date (YYYY-MM-DD) for an evening review run past midnight; ts stays true
  source: string; // manual | interview | signal | import
}

export interface ParsedEntry {
  dim: string;
  value: number | null;
  raw?: number;
  note?: string;
}

/** Parse one shorthand entry: "M+2", "m-1 slept badly", "MT+3", bare "W". */
export function parseEntry(input: string): ParsedEntry | { error: string } {
  const trimmed = input.trim();
  const m = trimmed.match(/^([A-Za-z]{1,2})\s*([+-]?\d{1,2})?\s*(.*)$/s);
  if (!m) return { error: `unparseable entry: "${input}"` };
  const dim = m[1].toUpperCase();
  const spec = DIMENSIONS[dim];
  if (!spec) {
    const roster = Object.keys(DIMENSIONS).join(" ");
    return { error: `unknown dimension "${dim}" — roster: ${roster}` };
  }
  const note = m[3]?.trim() || undefined;
  if (m[2] === undefined) {
    if (spec.kind === "freshness") return { dim, value: null, note };
    return { error: `${dim} (${spec.name}) needs a value -3..-1 or +1..+3, e.g. ${dim}-2` };
  }
  const raw = parseInt(m[2], 10);
  // Zero is refused by the protocol — a directed choice, never a midpoint.
  if (raw === 0) return { error: `${dim} (${spec.name}): 0 ist ausgeschlossen — waehle -3..-1 oder +1..+3` };
  const value = Math.min(3, Math.max(-3, raw));
  return { dim, value, ...(value !== raw ? { raw } : {}), note };
}

/**
 * Parse a whole message, which may carry several entries: "m-2 e-1 sick", "e2 cf1", "W K".
 */
export function parseEntries(input: string): ParsedEntry[] | { error: string } {
  const tokens = input.trim().split(/\s+/).filter(Boolean);
  const isRating = (t: string) => {
    const d = t.match(/^([A-Za-z]{1,2})[+-]?\d$/)?.[1]?.toUpperCase();
    return d ? DIMENSIONS[d]?.kind === "rating" : false;
  };
  const isReset = (t: string) => DIMENSIONS[t.toUpperCase()]?.kind === "freshness";

  let shorthand: string[] = [];
  let note: string | undefined;
  if (tokens.length > 1 && tokens.every((t) => isRating(t) || isReset(t))) {
    shorthand = tokens;
  } else {
    let run = 0;
    while (run < tokens.length && isRating(tokens[run])) run++;
    if (run > 1) {
      shorthand = tokens.slice(0, run);
      note = tokens.slice(run).join(" ") || undefined;
    }
  }
  if (shorthand.length === 0) {
    const one = parseEntry(input);
    return "error" in one ? one : [one];
  }

  const out: ParsedEntry[] = [];
  for (const t of shorthand) {
    const parsed = parseEntry(t);
    if ("error" in parsed) return parsed;
    out.push(note ? { ...parsed, note } : parsed);
  }
  return out;
}

export interface ParsedLogArgs {
  entries: ParsedEntry[];
  source: string;
  journalDay?: string;
  note?: string;
}

/**
 * Attach an explicit verbatim note (trimmed, non-empty) to parsed entries without
 * running the note text through `parseEntries()`.
 */
export function attachExplicitNote(entries: ParsedEntry[], note: string | undefined): ParsedEntry[] {
  const trimmed = note?.trim();
  if (!trimmed) return entries;
  return entries.map((entry) => ({ ...entry, note: trimmed }));
}

/**
 * Parse CLI arguments for `State.ts log`, extracting `--source`, `--review`, and `--note`
 * before parsing positional tokens so explicit `--note` text is preserved verbatim.
 */
export function parseLogArgs(
  argv: string[],
  now: Date = new Date(),
): ParsedLogArgs | { error: string } {
  let source = "manual";
  let journalDay: string | undefined;
  let explicitNote: string | undefined;
  const positional: string[] = [];

  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--source") {
      if (i + 1 >= argv.length) return { error: "--source requires a value" };
      source = argv[++i];
    } else if (arg === "--review") {
      const kind = argv[++i];
      if (kind !== "evening" && kind !== "morning") {
        return { error: `--review takes evening|morning, got "${kind ?? ""}"` };
      }
      if (kind === "evening" && now.getHours() < 6) {
        journalDay = new Date(now.getTime() - 86_400_000).toLocaleDateString("sv");
      }
    } else if (arg === "--note") {
      if (i + 1 >= argv.length) return { error: "--note requires a text argument" };
      explicitNote = argv[++i];
    } else {
      positional.push(arg);
    }
  }

  const input = positional.join(" ").trim();
  if (!input) return { error: "log requires an entry (e.g. M+2)" };

  const parsed = parseEntries(input);
  if ("error" in parsed) return parsed;

  const trimmedNote = explicitNote?.trim() || undefined;
  const entries = attachExplicitNote(parsed, trimmedNote);
  return {
    entries,
    source,
    ...(journalDay ? { journalDay } : {}),
    ...(trimmedNote ? { note: trimmedNote } : {}),
  };
}

function ensureDir(): void {
  if (!existsSync(stateDir())) mkdirSync(stateDir(), { recursive: true });
}

export function readLog(): StateEntry[] {
  if (!existsSync(logPath())) return [];
  return readFileSync(logPath(), "utf8")
    .split("\n")
    .filter((l) => l.trim())
    .map((l) => JSON.parse(l) as StateEntry);
}

export interface CurrentState {
  updated: string;
  dims: Record<string, { value: number | null; ts: string; note?: string; source: string }>;
  /** Per-dim freshness windows mirrored from DIMENSIONS so render paths tier in jq. */
  windows?: Record<string, { fresh?: number; stale?: number; target?: number }>;
  /** Display labels mirrored from DIMENSIONS so render paths never show bare letters. */
  labels?: Record<string, string>;
  /** Per-dim rating scales mirrored from DIMENSIONS for external renderers. */
  scales?: Record<string, "signed" | "classic">;
}

function scalesSnapshot(): NonNullable<CurrentState["scales"]> {
  return Object.fromEntries(
    Object.entries(DIMENSIONS)
      .filter(([, s]) => s.kind === "rating")
      .map(([l, s]) => [l, s.scale ?? "classic"]),
  );
}

function windowsSnapshot(): NonNullable<CurrentState["windows"]> {
  const w: NonNullable<CurrentState["windows"]> = {};
  for (const [letter, spec] of Object.entries(DIMENSIONS)) {
    w[letter] =
      spec.kind === "freshness"
        ? { target: spec.targetDays }
        : { fresh: spec.freshH, stale: spec.staleH };
  }
  return w;
}

function labelsSnapshot(): NonNullable<CurrentState["labels"]> {
  return Object.fromEntries(Object.entries(DIMENSIONS).map(([l, s]) => [l, s.label]));
}

/** Derive the snapshot from the full log (latest entry per dimension). */
export function deriveCurrent(entries: StateEntry[]): CurrentState {
  const dims: CurrentState["dims"] = {};
  for (const e of entries) {
    // Retired dims stay in the append-only log but must never resurface in the
    // snapshot — the roster is the sole authority on what renders.
    if (!DIMENSIONS[e.dim]) continue;
    // entries are chronological (append-only) — last write per dim wins
    dims[e.dim] = { value: e.value, ts: e.ts, ...(e.note ? { note: e.note } : {}), source: e.source };
  }
  return { updated: new Date().toISOString(), dims, windows: windowsSnapshot(), labels: labelsSnapshot(), scales: scalesSnapshot() };
}

/** Freshness tier for a dimension's latest timestamp, from its declared windows. */
export function freshnessTier(dim: string, ts: string, now: Date = new Date()): FreshnessTier {
  const spec = DIMENSIONS[dim];
  invariant(spec, `dim ${dim} not in roster`);
  if (spec.kind === "freshness") {
    const days = daysSince(ts, now);
    const target = spec.targetDays;
    if (target === undefined) return "fresh";
    return days <= target ? "fresh" : days <= 2 * target ? "aging" : "stale";
  }
  const age = hoursSince(ts, now);
  return age <= (spec.freshH ?? 24) ? "fresh" : age <= (spec.staleH ?? 72) ? "aging" : "stale";
}

// ── Affirmation streak (public issue #2548, @hjbrandt) ───────────────────────
// The streak line in the practice file is a view of the log: consecutive local calendar days with an A entry,
// ending at the latest one. State.ts keeps it, so the Pulse check-in path (which never reads SKILL.md) bumps it too.

const localDay = (d: Date): string => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;

/** Consecutive local days with an A entry ending at the latest one; 0 when the latest is older than yesterday (the run is broken). */
export function affirmationStreak(entries: StateEntry[], now: Date = new Date()): number {
  const days = new Set<string>();
  let latest: Date | null = null;
  for (const e of entries) {
    if (e.dim !== "A") continue;
    const t = new Date(e.ts);
    if (Number.isNaN(t.getTime())) continue;
    days.add(localDay(t));
    if (!latest || t > latest) latest = t;
  }
  if (!latest) return 0;
  const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
  if (localDay(latest) < localDay(yesterday)) return 0;
  let n = 0;
  const cursor = new Date(latest.getFullYear(), latest.getMonth(), latest.getDate());
  while (days.has(localDay(cursor))) {
    n++;
    cursor.setDate(cursor.getDate() - 1);
  }
  return n;
}

/** The practice file Config.md names, as an absolute path inside the install root, or null (not configured, not a .md, or escapes the root). */
export function practiceFileFromConfig(configText: string, root: string): string | null {
  const m = configText.match(/\*\*Affirmation practice file:\*\*\s*`?([^\s`]+?\.md)/);
  if (!m) return null;
  const abs = resolve(root, m[1]);
  const rel = relative(resolve(root), abs);
  if (rel === "" || rel.startsWith("..") || isAbsolute(rel)) return null;
  return abs;
}

/** Rewrite the first `Streak: N days` line (a list marker before it is kept). Returns the new text, or null when nothing changes. */
export function withStreakLine(text: string, streak: number): string | null {
  const re = /^(\s*(?:[-*]\s+)?)Streak: .*$/m;
  if (!re.test(text)) return null;
  const next = text.replace(re, `$1Streak: ${streak} ${streak === 1 ? "day" : "days"}`);
  return next === text ? null : next;
}

/**
 * Sync the practice file's streak line from the log. Never throws: the practice file can't break a log write.
 * Skipped when LIFEOS_STATE_DIR is set, so tests never touch the real file. `opts` is the test seam.
 */
export function syncAffirmationStreak(
  entries: StateEntry[],
  opts: { configPath?: string; root?: string; now?: Date } = {},
): boolean {
  try {
    if (!opts.configPath && process.env.LIFEOS_STATE_DIR) return false;
    const root = opts.root ?? join(SCRIPT_DIR, "..", "..");
    const configPath = opts.configPath ?? join(SCRIPT_DIR, "..", "USER", "CUSTOMIZATIONS", "SKILLS", "StateLog", "Config.md");
    if (!existsSync(configPath)) return false;
    const file = practiceFileFromConfig(readFileSync(configPath, "utf8"), root);
    if (!file || !existsSync(file)) return false;
    const target = realpathSync(file);
    const streak = affirmationStreak(entries, opts.now);
    invariant(Number.isInteger(streak) && streak >= 0, `streak ${streak} is not a count of days`);
    const next = withStreakLine(readFileSync(target, "utf8"), streak);
    if (next === null) return false;
    writeFileSync(target, next);
    return true;
  } catch (e) {
    if (e instanceof InvariantViolation) throw e; // an impossible state fails loud; only I/O trouble is swallowed
    return false;
  }
}

export function logEntry(parsed: ParsedEntry, source: string, day?: string): StateEntry {
  const spec = DIMENSIONS[parsed.dim];
  invariant(spec, `dim ${parsed.dim} not in roster`);
  invariant(
    parsed.value === null ||
      (parsed.value >= -3 && parsed.value <= -1) ||
      (parsed.value >= 1 && parsed.value <= 3),
    `value ${parsed.value} outside the signed scale for ${parsed.dim}`,
  );
  invariant(source.length > 0, "source must be non-empty");
  ensureDir();
  const entry: StateEntry = {
    ts: new Date().toISOString(),
    dim: parsed.dim,
    value: parsed.value,
    ...(spec.kind === "rating" ? { scale: "signed" as const } : {}),
    ...(parsed.raw !== undefined ? { raw: parsed.raw } : {}),
    ...(parsed.note ? { note: parsed.note } : {}),
    ...(day ? { day } : {}),
    source,
  };
  appendFileSync(logPath(), JSON.stringify(entry) + "\n");
  const all = readLog();
  const current = deriveCurrent(all);
  writeFileSync(currentPath(), JSON.stringify(current, null, 2) + "\n");
  if (entry.dim === "A") syncAffirmationStreak(all);
  return entry;
}

export function hoursSince(iso: string, now: Date = new Date()): number {
  return (now.getTime() - new Date(iso).getTime()) / 3_600_000;
}

export function daysSince(iso: string, now: Date = new Date()): number {
  return Math.floor(hoursSince(iso, now) / 24);
}

/** Human-scale age: `Nh` under 48h, else `Nd`. */
export function ageLabel(iso: string, now: Date = new Date()): string {
  const h = hoursSince(iso, now);
  return h < 48 ? `${Math.round(h)}h` : `${daysSince(iso, now)}d`;
}

/**
 * Compact plain-text segment for the statusline (no ANSI — bash colors it).
 * Word labels, never bare letters. Fresh dims show just the value; aging and
 * stale append the explicit age: `MOOD4` · `ENRG2(20h)` · `SLEEP1(3d)`;
 * unrated: `MOOD-`. Freshness dims: days since last reset — `WKOUT0d`.
 */
export function statuslineSegment(current: CurrentState | null, now: Date = new Date()): string {
  const parts: string[] = [];
  for (const [letter, spec] of Object.entries(DIMENSIONS)) {
    const d = current?.dims[letter];
    if (!d) {
      parts.push(`${spec.label}-`);
      continue;
    }
    if (spec.kind === "freshness") {
      parts.push(`${spec.label}${daysSince(d.ts, now)}d`);
    } else if (d.value === null) {
      parts.push(`${spec.label}-`);
    } else {
      const tier = freshnessTier(letter, d.ts, now);
      const suffix = tier === "fresh" ? "" : `(${ageLabel(d.ts, now)})`;
      parts.push(`${spec.label}${d.value}${suffix}`);
    }
  }
  return parts.join(" ");
}

function readCurrent(): CurrentState | null {
  if (!existsSync(currentPath())) return null;
  try {
    return JSON.parse(readFileSync(currentPath(), "utf8")) as CurrentState;
  } catch {
    return null;
  }
}

function humanCurrent(current: CurrentState | null): string {
  if (!current) return "no state logged yet";
  const now = new Date();
  const lines: string[] = [];
  for (const [letter, spec] of Object.entries(DIMENSIONS)) {
    const d = current.dims[letter];
    if (!d) {
      lines.push(`${letter}  ${spec.name.padEnd(13)} —`);
      continue;
    }
    const age = hoursSince(d.ts, now);
    const ageStr = age < 48 ? `${Math.round(age)}h ago` : `${daysSince(d.ts, now)}d ago`;
    const tier = freshnessTier(letter, d.ts, now);
    const val = spec.kind === "freshness" ? `last ${ageStr}` : `${d.value ?? "—"} (${ageStr})`;
    lines.push(
      `${letter}  ${spec.name.padEnd(13)} ${val}  [${tier}]${d.note ? `  — ${d.note}` : ""}`,
    );
  }
  return lines.join("\n");
}

/** The principal's mood-tracker table (12 protocol columns + SC), generated from the journal. */
const MOOD_COLUMNS: Record<string, string> = {
  E: "Ene", MT: "Mot", UR: "Unr", TP: "Tem", AN: "Ang", FK: "Fok", M: "Glü", AU: "Aus", SE: "Sel", ST: "Sta", SZ: "Soz", PR: "Pro", SC: "SC",
};

export function moodTableMarkdown(entries: StateEntry[]): string {
  const byDay = new Map<string, Record<string, number>>();
  for (const e of entries) {
    if (e.value === null || !(e.dim in MOOD_COLUMNS)) continue;
    const day = e.day ?? new Date(e.ts).toLocaleDateString("sv");
    const row = byDay.get(day) ?? {};
    row[e.dim] = e.value;
    byDay.set(day, row);
  }
  const cols = Object.keys(MOOD_COLUMNS).filter((d) => DIMENSIONS[d]);
  const header = `| Datum | ${cols.map((d) => MOOD_COLUMNS[d]).join(" | ")} |`;
  const rule = `| :--- |${" :-: |".repeat(cols.length)}`;
  const fmt = (v: number | undefined) => (v === undefined ? "" : v > 0 ? `+${v}` : `${v}`);
  const rows = [...byDay.entries()]
    .sort((a, b) => a[0].localeCompare(b[0]))
    .map(([day, row]) => `| ${day} | ${cols.map((d) => fmt(row[d])).join(" | ")} |`);
  return [header, rule, ...rows].join("\n");
}

// ── scale migration (one-time, 1–5 → signed ±3) ──────────────────────────────

export const CLASSIC_TO_SIGNED: Record<number, number> = { 1: -2, 2: -1, 3: 1, 4: 2, 5: 3 };
const SIGNED_PROTOCOL_SINCE = "2026-11-30";
const isProtocolDim = (dim: string) => dim in MOOD_COLUMNS;

export interface ScaleMigrationReport {
  converted: number;
  kept: number;
  counters: number;
  by_dim: Record<string, number>;
}

export function migrateScale(): ScaleMigrationReport {
  const report: ScaleMigrationReport = { converted: 0, kept: 0, counters: 0, by_dim: {} };
  if (!existsSync(logPath())) return report;

  const lines = readFileSync(logPath(), "utf8").split("\n");
  const out = lines.map((line) => {
    if (!line.trim()) return line;
    let entry: StateEntry;
    try {
      entry = JSON.parse(line) as StateEntry;
    } catch {
      report.kept++;
      return line;
    }
    if (DIMENSIONS[entry.dim]?.kind !== "rating" || entry.value === null) {
      report.counters++;
      return line;
    }
    if (entry.scale === "signed") {
      report.kept++;
      return line;
    }
    const legacy = CLASSIC_TO_SIGNED[entry.value];
    const inScope = isProtocolDim(entry.dim) ? entry.ts.slice(0, 10) < SIGNED_PROTOCOL_SINCE : true;
    if (legacy === undefined || !inScope) {
      report.kept++;
      return line;
    }
    const migrated: StateEntry = { ...entry, value: legacy, scale: "signed" };
    report.converted++;
    report.by_dim[entry.dim] = (report.by_dim[entry.dim] ?? 0) + 1;
    return JSON.stringify(migrated);
  });

  writeFileSync(logPath(), out.join("\n"));
  const stamp = new Date().toISOString();
  writeFileSync(
    join(stateDir(), "scale-migration.json"),
    JSON.stringify({ stamped: stamp, scale: "-3 -2 -1 +1 +2 +3 (zero refused)", table: CLASSIC_TO_SIGNED, signed_protocol_since: SIGNED_PROTOCOL_SINCE, report }, null, 2) + "\n",
  );
  return report;
}

// ── CLI ──────────────────────────────────────────────────────────────────────

if (import.meta.main) {
  const [cmd, ...rest] = process.argv.slice(2);

  if (cmd === "log") {
    const parsedArgs = parseLogArgs(rest);
    if ("error" in parsedArgs) {
      console.error(parsedArgs.error);
      process.exit(1);
    }
    for (const p of parsedArgs.entries) {
      const entry = logEntry(p, parsedArgs.source, parsedArgs.journalDay);
      const spec = DIMENSIONS[entry.dim];
      if (spec.kind === "freshness" && entry.value === null) {
        console.log(`${entry.dim} (${spec.name}) reset`);
      } else {
        const shown = entry.value !== null && entry.value > 0 ? `+${entry.value}` : `${entry.value}`;
        console.log(`${entry.dim}${shown} logged (${spec.name})`);
      }
    }
  } else {
    const srcIdx = rest.indexOf("--source");
    const source = srcIdx >= 0 ? rest[srcIdx + 1] : "manual";
    let args = srcIdx >= 0 ? [...rest.slice(0, srcIdx), ...rest.slice(srcIdx + 2)] : rest;
    const revIdx = args.indexOf("--review");
    if (revIdx >= 0) {
      const kind = args[revIdx + 1];
      if (kind !== "evening" && kind !== "morning") {
        console.error(`--review takes evening|morning, got "${kind ?? ""}"`);
        process.exit(1);
      }
      args = [...args.slice(0, revIdx), ...args.slice(revIdx + 2)];
    }

    switch (cmd) {
      case "reset": {
        const dim = (args[0] || "").toUpperCase();
        const spec = DIMENSIONS[dim];
        if (!spec || spec.kind !== "freshness") {
          console.error(`reset takes a freshness dimension (${dimsOfKind("freshness").join(", ")}), got "${args[0] ?? ""}"`);
          process.exit(1);
        }
        logEntry({ dim, value: null }, source === "manual" ? "signal" : source);
        console.log(`${dim} (${spec.name}) reset`);
        break;
      }
      case "current": {
        const current = readCurrent();
        if (args.includes("--json")) console.log(JSON.stringify(current, null, 2));
        else console.log(humanCurrent(current));
        break;
      }
      case "statusline": {
        console.log(statuslineSegment(readCurrent()));
        break;
      }
      case "mood-md": {
        console.log(moodTableMarkdown(readLog()));
        break;
      }
      case "rebuild": {
        // Re-derive current.json from the full log — picks up window/schema changes.
        ensureDir();
        writeFileSync(currentPath(), JSON.stringify(deriveCurrent(readLog()), null, 2) + "\n");
        syncAffirmationStreak(readLog());
        console.log(`current.json rebuilt (${Object.keys(readLog().reduce((a, e) => ({ ...a, [e.dim]: 1 }), {})).length} dims)`);
        break;
      }
      case "migrate-scale": {
        const report = migrateScale();
        const perDim = Object.entries(report.by_dim).map(([d, n]) => `${d}:${n}`).join(" ") || "none";
        console.log(`converted ${report.converted} entries (${perDim}); left as-is ${report.kept}; freshness ${report.counters}`);
        if (report.converted) console.log("next: `bun State.ts rebuild` re-derives current.json from the migrated log");
        break;
      }
      default:
        console.log(`usage: State.ts log <entry> [--note text] [--source s] [--review evening|morning] | reset ${dimsOfKind("freshness").join("|")} | current [--json] | statusline | mood-md | rebuild | migrate-scale`);
        process.exit(cmd ? 1 : 0);
    }
  }
}
