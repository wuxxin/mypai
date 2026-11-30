// Overlay behavior suite for the signed mood-tracking roster in LIFEOS/TOOLS/State.ts (P10, 2026-11-30):
// the principal's -3..+3 protocol (zero refused), parser and multi-entry grammar safety, journal round-trip,
// scale mirroring into current.json, and the mood-tracker table generator. Hermetic: a temp LIFEOS_STATE_DIR only.
// Run from the mypai root:  bun test src/omp-lifeos-overlay/tests/State.signed.test.ts   (make overlay-test)

import { describe, expect, test } from "bun:test";
import { mkdtempSync, rmSync } from "fs";
import { homedir, tmpdir } from "os";
import { join } from "path";

// The live tree is the unit under test (the overlay keeps shadow copies; the suite runs against what ships) —
// a static import cannot work: the specifier is host-selected via LIFEOS_DIR at runtime.
const lifeos = process.env.LIFEOS_DIR || join(homedir(), ".claude", "LIFEOS");
const STATE = mkdtempSync(join(tmpdir(), "lifeos-state-overlay-test-"));
process.env.LIFEOS_STATE_DIR = STATE; // State.ts resolves stateDir() per call — this isolates the journal.

const { DIMENSIONS, deriveCurrent, logEntry, moodTableMarkdown, parseEntries, parseEntry, readLog } =
  await import(join(lifeos, "TOOLS", "State.ts"));

const SIGNED_PROTOCOL = ["E", "MT", "UR", "TP", "AN", "FK", "M", "AU", "SE", "ST", "SZ", "PR"];

describe("roster", () => {
  test("the twelve mood-tracking dimensions are present and signed", () => {
    for (const d of SIGNED_PROTOCOL) {
      expect(DIMENSIONS[d]?.kind).toBe("rating");
      expect(DIMENSIONS[d]?.scale).toBe("signed");
    }
  });
  test("classic dimensions keep their scale (absent = classic); counters stay counters", () => {
    for (const d of ["H", "S", "R", "F", "C", "CF"]) expect(DIMENSIONS[d]?.scale).toBeUndefined();
    for (const d of ["W", "K", "A"]) expect(DIMENSIONS[d]?.kind).toBe("freshness");
  });
});

describe("parseEntry", () => {
  test("signed values parse with sign; unsigned positives stay positive", () => {
    expect(parseEntry("MT-2")).toEqual({ dim: "MT", value: -2 });
    expect(parseEntry("M+3")).toEqual({ dim: "M", value: 3 });
    expect(parseEntry("PR2")).toEqual({ dim: "PR", value: 2 });
  });
  test("signed entry with a note keeps the note out of the value", () => {
    expect(parseEntry("E -1 tired after the night")).toEqual({ dim: "E", value: -1, note: "tired after the night" });
  });
  test("zero is refused on signed dimensions (protocol: a directed choice)", () => {
    const r = parseEntry("FK0");
    expect("error" in r && r.error).toContain("ausgeschlossen");
  });
  test("signed values clamp beyond ±3 and preserve raw", () => {
    expect(parseEntry("PR9")).toEqual({ dim: "PR", value: 3, raw: 9 });
    expect(parseEntry("UR-5")).toEqual({ dim: "UR", value: -3, raw: -5 });
  });
  test("classic scale is unchanged: parse and clamp-to-1..5 with raw preserved", () => {
    expect(parseEntry("CF4")).toEqual({ dim: "CF", value: 4 });
    expect(parseEntry("H0")).toEqual({ dim: "H", value: 1, raw: 0 });
  });
  test("bare freshness letters stay resets; bare signed ratings are refused with the scale in the hint", () => {
    expect(parseEntry("W")).toEqual({ dim: "W", value: null });
    const r = parseEntry("MT");
    expect("error" in r && r.error).toContain("-3..-1 or +1..+3");
  });
});

describe("parseEntries (multi-entry messages)", () => {
  test("several signed tokens share the trailing note", () => {
    const r = parseEntries("MT-2 FK+1 a flat day");
    expect(r).toEqual([
      { dim: "MT", value: -2, note: "a flat day" },
      { dim: "FK", value: 1, note: "a flat day" },
    ]);
  });
  test("note words never become dimensions (SZ/PR word safety)", () => {
    const r = parseEntries("H2 so produktiv");
    expect(r).toEqual([{ dim: "H", value: 2, note: "so produktiv" }]);
  });
});

describe("journal round-trip", () => {
  test("a signed entry lands in the log; the derived snapshot mirrors scales per dimension", () => {
    const e = logEntry(parseEntry("MT-2") as never, "manual");
    expect(e.value).toBe(-2);
    const entries = readLog();
    expect(entries.some((x) => x.dim === "MT" && x.value === -2)).toBe(true);
    const cur = deriveCurrent(entries);
    expect(cur.scales?.MT).toBe("signed");
    expect(cur.scales?.CF).toBe("classic");
    expect(cur.dims.MT?.value).toBe(-2);
  });
  test("logEntry refuses out-of-scale values (0 on signed, 6 on classic)", () => {
    expect(() => logEntry({ dim: "M", value: 0 }, "manual")).toThrow();
    expect(() => logEntry({ dim: "H", value: 6 }, "manual")).toThrow();
  });
});

describe("moodTableMarkdown (the principal's table format)", () => {
  const day = (d: string, t: string) => `2026-11-${d}T${t}:00:00.000Z`;
  test("groups by local date in order, protocol column layout, signed formatting; classic excluded", () => {
    const md = moodTableMarkdown([
      { ts: day("02", "18"), dim: "E", value: -1, source: "manual" },
      { ts: day("01", "19"), dim: "M", value: 3, source: "manual" },
      { ts: day("01", "20"), dim: "PR", value: -2, source: "manual" },
      { ts: day("01", "21"), dim: "H", value: 4, source: "manual" }, // classic — must not appear
    ]);
    const lines = md.split("\n");
    expect(lines[0].split("|").map((c) => c.trim())).toEqual([
      "", "Datum", "Ene", "Mot", "Unr", "Tem", "Ang", "Fok", "Glü", "Aus", "Sel", "Sta", "Soz", "Pro", "",
    ]);
    expect(lines[1]).toContain(":-:"); // chronological, last-write-wins per day+dim
    expect(lines[2].split("|").map((c) => c.trim())).toEqual([
      "", "2026-11-01", "", "", "", "", "", "", "+3", "", "", "", "", "-2", "",
    ]);
    expect(lines[3]).toContain("-1");
    expect(md).not.toContain("| 4 |"); // the classic H value never enters the table
  });
});

rmSync(STATE, { recursive: true, force: true });
