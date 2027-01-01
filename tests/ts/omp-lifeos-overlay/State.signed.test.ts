// Overlay behavior suite for the rating scale in LIFEOS/TOOLS/State.ts — the signed mood-tracking roster (P10,
// 2026-11-30) and its unification to one scale on 2026-12-02 (-3 -2 -1 +1 +2 +3, zero refused; the classic
// 1–5 journal retired). Covers parser and multi-entry grammar safety, the single scale on every rating dimension,
// journal round-trip with a per-entry scale marker, the mood-tracker table generator, and migrateScale's
// conversion + idempotency. Hermetic: a temp LIFEOS_STATE_DIR only.
// Run from the mypai root:  bun test tests/ts/omp-lifeos-overlay/State.signed.test.ts   (make overlay-test)

import { afterAll, describe, expect, test } from "bun:test";
import { copyFileSync, existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "fs";
import { tmpdir } from "os";
import { join, resolve } from "path";

const STATE = mkdtempSync(join(tmpdir(), "lifeos-state-overlay-test-"));
process.env.LIFEOS_STATE_DIR = STATE; // State.ts resolves stateDir() per call — this isolates the journal.

// Hermetic default: stage the repo's overlay State.ts next to a minimal Invariant stub in tmpdir.
// Opt-in live-tree check: set LIFEOS_OVERLAY_TEST_LIVE=1 (uses LIFEOS_DIR or ~/.claude/LIFEOS).
let stagedDir: string | null = null;
let stateModulePath: string;
if (process.env.LIFEOS_OVERLAY_TEST_LIVE === "1") {
  const lifeos = process.env.LIFEOS_DIR || join(process.env.HOME || "", ".claude", "LIFEOS");
  stateModulePath = join(lifeos, "TOOLS", "State.ts");
} else {
  stagedDir = mkdtempSync(join(tmpdir(), "lifeos-state-mod-"));
  const overlayState = resolve(import.meta.dir, "../../../src/omp-lifeos-overlay", "LIFEOS", "TOOLS", "State.ts");
  copyFileSync(overlayState, join(stagedDir, "State.ts"));
  writeFileSync(
    join(stagedDir, "Invariant.ts"),
    `export class InvariantViolation extends Error {}\nexport function invariant(cond: unknown, msg: string): asserts cond { if (!cond) throw new InvariantViolation(msg); }\n`,
  );
  writeFileSync(
    join(stagedDir, "LifeosConfig.ts"),
    `export function loadLifeosConfig() { return { integrations: {} }; }\n`,
  );
  stateModulePath = join(stagedDir, "State.ts");
}

const { CLASSIC_TO_SIGNED, DIMENSIONS, attachExplicitNote, deriveCurrent, logEntry, migrateScale, moodTableMarkdown, parseEntries, parseEntry, parseLogArgs, readLog } =
  await import(stateModulePath);

afterAll(() => {
  rmSync(STATE, { recursive: true, force: true });
  if (stagedDir) rmSync(stagedDir, { recursive: true, force: true });
});

const SIGNED_PROTOCOL = ["E", "MT", "UR", "TP", "AN", "FK", "M", "AU", "SE", "ST", "SZ", "PR", "SC"];
const CORE = ["H", "R", "F", "C", "CF"];

describe("roster", () => {
  test("the thirteen mood-tracking dimensions (incl. SC sleep quality) are present and rated", () => {
    for (const d of SIGNED_PROTOCOL) expect(DIMENSIONS[d]?.kind).toBe("rating");
    expect(DIMENSIONS.SC?.name).toBe("sleep quality");
    // S stays in the roster for the sleep-tracker feed; it is never merged with SC
    expect(DIMENSIONS.S?.name).toBe("sleep");
    expect(DIMENSIONS.S?.label).not.toBe(DIMENSIONS.SC?.label);
  });
  test("one scale: every rating dimension declares signed; counters stay counters", () => {
    for (const d of [...SIGNED_PROTOCOL, ...CORE]) expect(DIMENSIONS[d]?.scale).toBe("signed");
    for (const d of ["W", "K", "A"]) expect(DIMENSIONS[d]?.kind).toBe("freshness");
  });
});

describe("parseEntry", () => {
  test("signed values parse with sign; unsigned positives stay positive", () => {
    expect(parseEntry("MT-2")).toEqual({ dim: "MT", value: -2 });
    expect(parseEntry("M+3")).toEqual({ dim: "M", value: 3 });
    expect(parseEntry("PR2")).toEqual({ dim: "PR", value: 2 });
    expect(parseEntry("SC+2")).toEqual({ dim: "SC", value: 2 });
  });
  test("signed entry with a note keeps the note out of the value", () => {
    expect(parseEntry("E -1 tired after the night")).toEqual({ dim: "E", value: -1, note: "tired after the night" });
  });
  test("zero is refused on every rating dimension (protocol: a directed choice)", () => {
    for (const d of ["FK", "H", "SC"]) {
      const r = parseEntry(`${d}0`);
      expect("error" in r && r.error).toContain("ausgeschlossen");
    }
  });
  test("values clamp beyond ±3 and preserve raw — on core dims too (the retired scale's 4/5 land on +3)", () => {
    expect(parseEntry("PR9")).toEqual({ dim: "PR", value: 3, raw: 9 });
    expect(parseEntry("UR-5")).toEqual({ dim: "UR", value: -3, raw: -5 });
    expect(parseEntry("CF4")).toEqual({ dim: "CF", value: 3, raw: 4 });
  });
  test("bare freshness letters stay resets; bare ratings are refused with the scale in the hint", () => {
    expect(parseEntry("W")).toEqual({ dim: "W", value: null });
    for (const d of ["MT", "H"]) {
      const r = parseEntry(d);
      expect("error" in r && r.error).toContain("-3..-1 or +1..+3");
    }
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
    const r = parseEntries("H+2 so produktiv");
    expect(r).toEqual([{ dim: "H", value: 2, note: "so produktiv" }]);
  });
});

describe("journal round-trip", () => {
  test("a signed entry lands in the log carrying its scale; the derived snapshot mirrors it", () => {
    const e = logEntry(parseEntry("MT-2") as never, "manual");
    expect(e.value).toBe(-2);
    expect(e.scale).toBe("signed"); // every stored rating states the scale it was written on
    const entries = readLog();
    expect(entries.some((x) => x.dim === "MT" && x.value === -2)).toBe(true);
    const cur = deriveCurrent(entries);
    expect(cur.scales?.MT).toBe("signed");
    expect(cur.dims.MT?.value).toBe(-2);
  });
  test("a freshness reset carries no scale and no value", () => {
    const e = logEntry(parseEntry("W") as never, "manual");
    expect(e.value).toBeNull();
    expect(e.scale).toBeUndefined();
  });
  test("logEntry refuses out-of-scale values on any dimension (0 refused, ±4+ clamped upstream)", () => {
    expect(() => logEntry({ dim: "M", value: 0 }, "manual")).toThrow();
    expect(() => logEntry({ dim: "H", value: 6 }, "manual")).toThrow();
    expect(() => logEntry({ dim: "H", value: -4 }, "manual")).toThrow();
  });
});

describe("moodTableMarkdown (the principal's table format)", () => {
  const day = (d: string, t: string) => `2026-11-${d}T${t}:00:00.000Z`;
  test("groups by local date in order, protocol column layout, signed formatting; core dims excluded", () => {
    const md = moodTableMarkdown([
      { ts: day("02", "18"), dim: "E", value: -1, source: "manual" },
      { ts: day("01", "19"), dim: "M", value: 3, source: "manual" },
      { ts: day("01", "20"), dim: "PR", value: -2, source: "manual" },
      { ts: day("01", "20"), dim: "SC", value: 2, source: "manual" },
      { ts: day("01", "21"), dim: "H", value: 4, source: "manual" }, // same scale, not a protocol column
    ]);
    const lines = md.split("\n");
    expect(lines[0].split("|").map((c) => c.trim())).toEqual([
      "", "Datum", "Ene", "Mot", "Unr", "Tem", "Ang", "Fok", "Glü", "Aus", "Sel", "Sta", "Soz", "Pro", "SC", "",
    ]);
    expect(lines[1]).toContain(":-:"); // chronological, last-write-wins per day+dim
    expect(lines[2].split("|").map((c) => c.trim())).toEqual([
      "", "2026-11-01", "", "", "", "", "", "", "+3", "", "", "", "", "-2", "+2", "",
    ]);
    expect(lines[3]).toContain("-1");
    expect(md).not.toContain("| 4 |"); // the core H value never enters the table
  });
  test("day attribution (2026-12-18): an evening review run past midnight lands on the day it reviews; ts stays true", () => {
    const e = logEntry(parseEntry("PR+3") as never, "interview", "2026-11-30"); // --review evening before 06:00 → previous date
    expect(e.day).toBe("2026-11-30");
    expect(new Date(e.ts).toISOString().slice(0, 10)).not.toBe("2026-11-30"); // the true timestamp is untouched (freshness keeps reading it)
    const md = moodTableMarkdown(readLog());
    const row = md.split("\n").find((l) => l.startsWith("| 2026-11-30"));
    expect(row).toBeDefined();
    expect(row!.split("|").map((c) => c.trim())).toEqual([
      "", "2026-11-30", "", "", "", "", "", "", "", "", "", "", "", "+3", "", "",
    ]);
  });
});

describe("migrateScale (the retired 1–5 journal)", () => {
  const LOG = join(STATE, "log.jsonl");
  const line = (o: Record<string, unknown>) => JSON.stringify(o);
  const legacy = [
    line({ ts: "2026-10-05T20:00:00.000Z", dim: "H", value: 3, note: "fine", source: "manual" }), // core → +1
    line({ ts: "2026-10-06T20:00:00.000Z", dim: "R", value: 5, source: "import" }), // core → +3
    line({ ts: "2026-11-25T21:00:00.000Z", dim: "E", value: 3, source: "manual" }), // protocol before adoption → +1
    line({ ts: "2026-11-30T21:00:00.000Z", dim: "M", value: -2, scale: "signed", source: "interview" }), // already signed
    line({ ts: "2026-12-01T21:00:00.000Z", dim: "PR", value: 2, source: "manual" }), // protocol after adoption: left alone
    line({ ts: "2026-12-01T21:30:00.000Z", dim: "W", value: null, source: "manual" }), // freshness
  ];

  test("converts the ratified table, marks each converted entry, leaves the rest byte-identical", () => {
    writeFileSync(LOG, legacy.join("\n") + "\n");
    const report = migrateScale();
    expect(report.converted).toBe(3);
    expect(report.by_dim).toEqual({ H: 1, R: 1, E: 1 });
    expect(report.counters).toBe(1);

    const after = readFileSync(LOG, "utf8").split("\n");
    expect(JSON.parse(after[0])).toMatchObject({ ts: "2026-10-05T20:00:00.000Z", dim: "H", value: 1, scale: "signed", note: "fine" });
    expect(JSON.parse(after[1]).value).toBe(3);
    expect(JSON.parse(after[2])).toMatchObject({ dim: "E", value: 1, scale: "signed" });
    expect(after[3]).toBe(legacy[3]); // untouched lines are byte-for-byte the same, timestamps included
    expect(after[4]).toBe(legacy[4]);
    expect(after[5]).toBe(legacy[5]);

    const migrated = readLog().filter((e) => e.value !== null);
    for (const e of migrated) {
      // every stored rating, converted or left alone, sits inside the signed domain — never 0, never beyond ±3
      expect((e.value >= 1 && e.value <= 3) || (e.value >= -3 && e.value <= -1)).toBe(true);
    }
    expect(migrated.some((e) => e.value === 0)).toBe(false);
    expect(existsSync(join(STATE, "scale-migration.json"))).toBe(true);
  });

  test("idempotent: a second run converts nothing and leaves the file unchanged (the marker is what makes it safe)", () => {
    const first = readFileSync(LOG, "utf8");
    const second = migrateScale();
    expect(second.converted).toBe(0);
    expect(readFileSync(LOG, "utf8")).toBe(first);
    expect(readLog().filter((e) => e.scale === "signed").length).toBeGreaterThanOrEqual(4);
  });

  test("the table is monotone and zero-free", () => {
    const mapped = [1, 2, 3, 4, 5].map((v) => CLASSIC_TO_SIGNED[v]);
    expect(mapped).toEqual([-2, -1, 1, 2, 3]);
    expect(mapped.includes(0)).toBe(false);
  });

  test("a migrated entry renders in the protocol table with signed formatting", () => {
    const md = moodTableMarkdown(readLog());
    expect(md).toContain("+1"); // the old "3 fine" reads as +1, never as a bare 3
    expect(md).not.toContain("| 5 |");
  });

  test("an empty journal migrates cleanly", () => {
    rmSync(LOG, { force: true });
    expect(migrateScale().converted).toBe(0);
  });
});

describe("explicit --note flag (parseLogArgs / attachExplicitNote / CLI)", () => {
  test("attachExplicitNote preserves verbatim notes starting with dimension or habit codes", () => {
    const base = parseEntries("E+2");
    expect(Array.isArray(base)).toBe(true);
    for (const note of ["M1 MacBook", "A good day", "SC+2", "E-3 test", "A", "-2 rough start"]) {
      const out = attachExplicitNote(base as never, note);
      expect(out).toEqual([{ dim: "E", value: 2, note }]);
    }
    // Empty or whitespace-only note leaves entries untouched
    expect(attachExplicitNote(base as never, "   ")).toEqual([{ dim: "E", value: 2 }]);
    expect(attachExplicitNote(base as never, undefined)).toEqual([{ dim: "E", value: 2 }]);
  });

  test("parseLogArgs extracts --note, --source, --review without re-tokenizing note text", () => {
    for (const verbatim of ["M1 MacBook", "A good day", "SC+2", "E-3 test"]) {
      const res = parseLogArgs(["M+2", "--note", verbatim, "--source", "interview", "--review", "evening"]);
      expect("error" in res).toBe(false);
      if (!("error" in res)) {
        expect(res.source).toBe("interview");
        expect(res.note).toBe(verbatim);
        expect(res.entries).toEqual([{ dim: "M", value: 2, note: verbatim }]);
      }
    }

    // Multiple positional entries receive the verbatim note; flag order does not matter
    const multi = parseLogArgs(["--note", "SC+2 after travel", "E+1", "MT-1", "--source", "manual"]);
    expect("error" in multi).toBe(false);
    if (!("error" in multi)) {
      expect(multi.entries).toEqual([
        { dim: "E", value: 1, note: "SC+2 after travel" },
        { dim: "MT", value: -1, note: "SC+2 after travel" },
      ]);
    }

    // Before 06:00 local time, --review evening attributes journalDay to previous day
    const lateNight = parseLogArgs(
      ["E+2", "--note", "M1 MacBook", "--review", "evening"],
      new Date(2026, 11, 22, 2, 30),
    );
    expect("error" in lateNight).toBe(false);
    if (!("error" in lateNight)) {
      expect(lateNight.journalDay).toBe("2026-12-21");
      expect(lateNight.entries).toEqual([{ dim: "E", value: 2, note: "M1 MacBook" }]);
    }
  });

  test("parseLogArgs fails cleanly when --note or --source is missing its argument", () => {
    const missingNote = parseLogArgs(["E+2", "--note"]);
    expect("error" in missingNote && missingNote.error).toContain("--note");
    const missingSrc = parseLogArgs(["E+2", "--source"]);
    expect("error" in missingSrc && missingSrc.error).toContain("--source");
    const badRev = parseLogArgs(["E+2", "--review", "noon"]);
    expect("error" in badRev && badRev.error).toContain("--review");
  });

  test("CLI `log` persists --note verbatim without creating phantom entries and exits 1 if missing arg", () => {
    const cliDir = mkdtempSync(join(tmpdir(), "lifeos-state-cli-note-"));
    try {
      const env = { ...process.env, LIFEOS_STATE_DIR: cliDir };
      const ok = Bun.spawnSync(
        ["bun", stateModulePath, "log", "E+2", "--note", "M1 MacBook", "--source", "interview", "--review", "evening"],
        { env },
      );
      expect(ok.exitCode).toBe(0);

      const ok2 = Bun.spawnSync(
        ["bun", stateModulePath, "log", "SC+1", "--note", "A good day", "--source", "interview", "--review", "morning"],
        { env },
      );
      expect(ok2.exitCode).toBe(0);

      const ok3 = Bun.spawnSync(
        ["bun", stateModulePath, "log", "M+1", "--note", "--source evil --review evening", "--source", "interview"],
        { env },
      );
      expect(ok3.exitCode).toBe(0);

      const lines = readFileSync(join(cliDir, "log.jsonl"), "utf8").trim().split("\n").map((l) => JSON.parse(l));
      expect(lines).toHaveLength(3);
      expect(lines[0]).toMatchObject({ dim: "E", value: 2, note: "M1 MacBook", source: "interview" });
      expect(lines[1]).toMatchObject({ dim: "SC", value: 1, note: "A good day", source: "interview" });
      expect(lines[2]).toMatchObject({ dim: "M", value: 1, note: "--source evil --review evening", source: "interview" });

      const fail = Bun.spawnSync(["bun", stateModulePath, "log", "E+2", "--note"], { env });
      expect(fail.exitCode).toBe(1);
      expect(fail.stderr.toString()).toContain("--note");
    } finally {
      rmSync(cliDir, { recursive: true, force: true });
    }
  });
});
