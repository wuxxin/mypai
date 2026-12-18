#!/usr/bin/env bun
/**
 * @version 1.2.0
 * State.ts — short-form current-state journal (M+2 / MT-1 style entries).
 *
 * The grammar: <Letter(s)><Value> with an optional free-text note.
 * ONE rating scale, one direction: higher is better on every dimension.
 *   signed: -3 -2 -1 +1 +2 +3, zero excluded to force a directed choice — it is a refused value,
 *     never a midpoint (protocol: USER/KNOWLEDGE/mood_tracking.md, kept 2026-12-02). The scale
 *     replaced the classic 1-5 journal on 2026-12-02; legacy entries carry `scale:"signed"` once
 *     converted (see migrateScale) — a bare number in an unmarked entry predates that change.
 *   Rated roster: E energy · MT motivation · UR inner calm · TP temperament · AN fearlessness ·
 *     FK focus · M gluecklichkeit · AU outlook · SE self-worth · ST stability · SZ social drive ·
 *     PR productivity (the 12 mood-tracking questions), plus H overall · S sleep ·
 *     R relationships · F financial · C creativity · CF creative freedom.
 *   W workout · K walk  (W/K are freshness counters — a bare `W` resets them)
 * Freshness is per-dimension, three tiers (fresh/aging/stale) from windows
 * declared in DIMENSIONS; current.json mirrors the windows for jq consumers.
 *
 * Data lives in LIFEOS/USER/STATE/ (principal data, release-excluded):
 *   log.jsonl     — append-only journal, one entry per line
 *   current.json  — derived snapshot (latest value + ts per dimension; windows, labels and scales mirrored)
 *
 * Consumers: LIFEOS_StatusLine.sh (jq read of current.json — never spawns bun),
 * the state-logging skill, the Interview skill, Hermes.
 *
 * Usage:
 *   bun State.ts log "M+2"                  # rate gluecklichkeit +2 (signed scale)
 *   bun State.ts log "MT-2 low drive"       # signed rating + note
 *   bun State.ts log "H-1 slept badly"      # same scale on the core dimensions
 *   bun State.ts log "W"                    # reset workout freshness
 *   bun State.ts log "H+1" --source interview
 *   bun State.ts log "E+1 M+2" --review evening   # journal attribution: an evening review run after
 *                                       # 00:00 lands on the PREVIOUS day (the evening it reviews);
 *                                       # --review morning is today. ts stays true — only mood-md uses `day`.
 *   bun State.ts migrate-scale              # one-time 1-5 → signed conversion of stored data
 *   bun State.ts reset W|K                  # same as bare-letter log
 *   bun State.ts current [--json]           # snapshot, human or JSON
 *   bun State.ts statusline                 # compact plain-text segment
 */

import { appendFileSync, existsSync, mkdirSync, readFileSync, writeFileSync } from "fs";
import { dirname, join } from "path";
import { fileURLToPath } from "url";
import { invariant } from "./Invariant";

const SCRIPT_DIR = dirname(fileURLToPath(import.meta.url));
// Resolved per call, never at import: bun test shares one process across files, so an import-time constant
// would pin whichever LIFEOS_STATE_DIR the first importer saw (2026-09-05, found by bisecting a polluted run).
const stateDir = (): string => process.env.LIFEOS_STATE_DIR || join(SCRIPT_DIR, "..", "USER", "STATE");
const logPath = (): string => join(stateDir(), "log.jsonl");
const currentPath = (): string => join(stateDir(), "current.json");

// Every dimension reads the same direction: higher is better, on the one signed scale (−3…+3, zero
// refused). Nothing on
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
// Freshness model (v2, 2026-08-17): each dimension decays at its own rate, so
// staleness is per-dim, never a global constant. Rating dims carry freshH/staleH
// (hours): age ≤ freshH → fresh · ≤ staleH → aging · beyond → stale. Freshness
// dims carry targetDays (the cadence the counter exists to protect): days ≤
// target → fresh · ≤ 2×target → aging · beyond → stale. These windows are the
// single source of truth — deriveCurrent mirrors them into current.json so the
// statusline can tier in pure jq without spawning bun.
// `label` is the DISPLAY name (statusline and any dashboard) — the input
// grammar stays the single letters, but rendered output always uses words:
// bare letters are not readable at a glance.
export const DIMENSIONS: Record<
  string,
  {
    name: string;
    label: string;
    kind: "rating" | "freshness";
    scale?: "signed"; // -3..-1 +1..+3, zero excluded; the only rating scale since 2026-12-02
    freshH?: number;
    staleH?: number;
    targetDays?: number;
  }
> = {
  H: { name: "overall", label: "OVR", kind: "rating", scale: "signed", freshH: 24, staleH: 72 },
  // The signed mood-tracking roster (USER/KNOWLEDGE/mood_tracking.md), in the protocol's question order.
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
  W: { name: "workout", label: "WKOUT", kind: "freshness", targetDays: 2 },
  K: { name: "walk", label: "WALK", kind: "freshness", targetDays: 1 },
  A: { name: "affirmation", label: "AFFIRM", kind: "freshness", targetDays: 1 },
};

export type FreshnessTier = "fresh" | "aging" | "stale";

export interface StateEntry {
  ts: string; // ISO 8601
  dim: string; // roster letter
  value: number | null; // signed ±3 (zero refused); null = freshness reset with no rating
  raw?: number; // pre-clamp value when it differed
  scale?: "signed"; // present once migrateScale converted this entry from the retired 1-5 journal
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

/** Parse one shorthand entry: "M+2", "m-1 slept badly", "MT+3", bare "W". A bare positive reads as
 *  positive; a magnitude beyond ±3 clamps with `raw` kept (the retired scale's 4/5 land on +2/+3). */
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
  // Zero is refused by the protocol — a directed choice, never a midpoint (mood_tracking.md).
  if (raw === 0) return { error: `${dim} (${spec.name}): 0 ist ausgeschlossen — waehle -3..-1 oder +1..+3` };
  const value = Math.min(3, Math.max(-3, raw));
  return { dim, value, ...(value !== raw ? { raw } : {}), note };
}

/**
 * Parse a whole message, which may carry several entries: "m-2 e-1 sick", "e2 cf1", "W K".
 * A message made only of shorthand tokens is one entry per token. Otherwise the leading run
 * of letter+digit tokens are the entries and the rest is a note shared by all of them; a bare
 * freshness letter mid-message stays note text ("M2 a rough day" is never an affirmation).
 * Anything else falls through to parseEntry unchanged. Any bad entry fails the whole message.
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
  /** Roster mirror for external renderers: rated dims report "signed", counters "classic". In-tree
   *  consumers read the roster in this file, not this field — since the 2026-12-02 unification it
   *  carries no information the roster doesn't. */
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
    const target = spec.targetDays ?? 2;
    return days <= target ? "fresh" : days <= 2 * target ? "aging" : "stale";
  }
  const age = hoursSince(ts, now);
  return age <= (spec.freshH ?? 24) ? "fresh" : age <= (spec.staleH ?? 72) ? "aging" : "stale";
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
    ...(spec.kind === "rating" ? { scale: "signed" as const } : {}), // the journal's scale, stated per entry
    ...(parsed.raw !== undefined ? { raw: parsed.raw } : {}),
    ...(parsed.note ? { note: parsed.note } : {}),
    ...(day ? { day } : {}), // journal date for an evening review crossing midnight; ts stays true
    source,
  };
  appendFileSync(logPath(), JSON.stringify(entry) + "\n");
  const current = deriveCurrent(readLog());
  writeFileSync(currentPath(), JSON.stringify(current, null, 2) + "\n");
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

/** The principal's mood-tracker table (USER/HEALTH/mood-tracker-log.md format), generated from the journal.
 *  The twelve protocol columns plus SC (subjective sleep quality) — core dims (H/S/R/F/C/CF) are rated on
 *  the same scale but are not part of this table. Newest day last, columns in the protocol's order; a day
 *  with no entry is absent. */
const MOOD_COLUMNS: Record<string, string> = {
  E: "Ene", MT: "Mot", UR: "Unr", TP: "Tem", AN: "Ang", FK: "Fok", M: "Glü", AU: "Aus", SE: "Sel", ST: "Sta", SZ: "Soz", PR: "Pro", SC: "SC",
};

export function moodTableMarkdown(entries: StateEntry[]): string {
  const byDay = new Map<string, Record<string, number>>();
  for (const e of entries) {
    if (e.value === null || !(e.dim in MOOD_COLUMNS)) continue; // the twelve protocol columns only
    const day = e.day ?? new Date(e.ts).toLocaleDateString("sv"); // explicit attribution wins (evening review past midnight)
    const row = byDay.get(day) ?? {};
    row[e.dim] = e.value; // chronological log — last write per day wins
    byDay.set(day, row);
  }
  const cols = Object.keys(MOOD_COLUMNS).filter((d) => DIMENSIONS[d]); // keep protocol order, skip retired codes
  const header = `| Datum | ${cols.map((d) => MOOD_COLUMNS[d]).join(" | ")} |`;
  const rule = `| :--- |${" :-: |".repeat(cols.length)}`;
  const fmt = (v: number | undefined) => (v === undefined ? "" : v > 0 ? `+${v}` : `${v}`);
  const rows = [...byDay.entries()]
    .sort((a, b) => a[0].localeCompare(b[0]))
    .map(([day, row]) => `| ${day} | ${cols.map((d) => fmt(row[d])).join(" | ")} |`);
  return [header, rule, ...rows].join("\n");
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

// ── scale migration (one-time, 2026-12-02) ──────────────────────────────────

/** The ratified conversion table: the classic 1–5 journal became the signed scale. Monotone and
 *  zero-free — old "3 fine" lands on +1, old 5 is +3; nothing maps to the refused 0. */
export const CLASSIC_TO_SIGNED: Record<number, number> = { 1: -2, 2: -1, 3: 1, 4: 2, 5: 3 };

/** The twelve mood-tracking dimensions are signed from this date on (protocol adoption); their
 *  earlier entries were recorded on 1–5 and convert too. Core dims (H/S/R/F/C/CF) stayed classic
 *  until the unification itself, so every core entry converts regardless of date. */
const SIGNED_PROTOCOL_SINCE = "2026-11-30";

/** The stable definition of "protocol dimension" is the mood-tracker column set. */
const isProtocolDim = (dim: string) => dim in MOOD_COLUMNS;

export interface ScaleMigrationReport {
  converted: number;
  kept: number; // already signed, or outside the classic range — left byte-identical
  counters: number; // freshness entries carry no rating
  by_dim: Record<string, number>;
}

/** Convert stored journal entries to the signed scale in place. Each converted entry is marked
 *  `scale:"signed"`, and that marker is what makes this idempotent — a converted +1 is textually an
 *  old 1, so values alone cannot tell the two apart. Untouched lines are rewritten byte-for-byte;
 *  timestamps never change. current.json is derived: run `rebuild` after migrating. */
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
      return line; // unparseable: not ours to rewrite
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
  const srcIdx = rest.indexOf("--source");
  const source = srcIdx >= 0 ? rest[srcIdx + 1] : "manual";
  let args = srcIdx >= 0 ? [...rest.slice(0, srcIdx), ...rest.slice(srcIdx + 2)] : rest;
  // --review evening|morning: which calendar day the entry belongs to in mood-md. An evening review
  // run after midnight reviews yesterday's evening, so it attributes to the previous local date
  // (principal rule 2026-12-18); ts stays the true timestamp for freshness and statusline.
  const revIdx = args.indexOf("--review");
  let journalDay: string | undefined;
  if (revIdx >= 0) {
    const kind = args[revIdx + 1];
    if (kind !== "evening" && kind !== "morning") {
      console.error(`--review takes evening|morning, got "${kind ?? ""}"`);
      process.exit(1);
    }
    if (kind === "evening" && new Date().getHours() < 6) journalDay = new Date(Date.now() - 86_400_000).toLocaleDateString("sv");
    args = [...args.slice(0, revIdx), ...args.slice(revIdx + 2)];
  }

  switch (cmd) {
    case "log": {
      const input = args.join(" ");
      const parsed = parseEntries(input);
      if ("error" in parsed) {
        console.error(parsed.error);
        process.exit(1);
      }
      for (const p of parsed) {
        const entry = logEntry(p, source, journalDay);
        const spec = DIMENSIONS[entry.dim];
        if (spec.kind === "freshness" && entry.value === null) {
          console.log(`${entry.dim} (${spec.name}) reset`);
        } else {
          const shown = entry.value !== null && entry.value > 0 ? `+${entry.value}` : `${entry.value}`; // signed echo: a bare number reads as the retired scale
          console.log(`${entry.dim}${shown} logged (${spec.name})`);
        }
      }
      break;
    }
    case "reset": {
      const dim = (args[0] || "").toUpperCase();
      const spec = DIMENSIONS[dim];
      if (!spec || spec.kind !== "freshness") {
        console.error(`reset takes a freshness dimension (W or K), got "${args[0] ?? ""}"`);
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
      console.log("usage: State.ts log <entry> [--source s] | reset W|K | current [--json] | statusline | mood-md | rebuild | migrate-scale");
      process.exit(cmd ? 1 : 0);
  }
}
