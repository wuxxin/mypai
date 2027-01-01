import { afterAll, describe, expect, test } from "bun:test";
import { copyFileSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";

// Stage EvalRunner.ts in a self-contained temp tree with minimal stubs for its sibling LifeOS imports
// (matching secret-canary.test.ts so `bun test` stays 100% hermetic offline without `~/.claude`).
const STAGED_ROOT = mkdtempSync(join(tmpdir(), "lifeos-eval-runner-test-"));
const TEST_CLAUDE_DIR = join(STAGED_ROOT, "claude-home");
mkdirSync(join(TEST_CLAUDE_DIR, "LIFEOS", "MEMORY", "STATE", "Evals-Results"), { recursive: true });
mkdirSync(join(STAGED_ROOT, "node_modules", "yaml"), { recursive: true });

function writeStub(rel: string, content: string): void {
  const full = join(STAGED_ROOT, rel);
  mkdirSync(dirname(full), { recursive: true });
  writeFileSync(full, content, "utf8");
}

writeStub("node_modules/yaml/index.js", "export function parse() { return {}; }\n");

writeStub(
  "LIFEOS/TOOLS/Paths.ts",
  `import { join } from "node:path";
export function getClaudeDir() { return ${JSON.stringify(TEST_CLAUDE_DIR)}; }
export function defaultClaudeDir() { return ${JSON.stringify(TEST_CLAUDE_DIR)}; }
export function assayUserDir(lifeosDir: string) { return join(lifeosDir, "USER", "ASSAY"); }
`,
);

writeStub(
  "LIFEOS/TOOLS/Invariant.ts",
  `export function invariant(cond: unknown, msg: string): asserts cond { if (!cond) throw new Error(msg); }\n`,
);

writeStub(
  "LIFEOS/TOOLS/Inference.ts",
  `export type InferenceLevel = "low" | "medium" | "high" | "max";
export async function inference() { return { success: true, output: "", latencyMs: 0, level: "high" as const }; }
`,
);

writeStub(
  "LIFEOS/ROUTER/EvalRoute.ts",
  `export function evalSubject() { return { vendor: "local", model: "local/test", tier: "high" }; }
export function evalJudgeVendor() { return "local"; }
export function servedMatches() { return true; }
`,
);

writeStub(
  "LIFEOS/TOOLS/lib/Calibration.ts",
  `export type Provisional = { provisional: boolean; age_days: number | null; reason: string };
export function attachJudgeAgreement() { return false; }
export function calibrationStatus() { return { level: "high", calibrated: false, reason: "stub", record: null }; }
export function provisionalOf() { return { provisional: false, age_days: null, reason: "" }; }
`,
);

writeStub(
  "LIFEOS/ASSAY/Assay.ts",
  `export type ManyItem = { key: string; state: string; questions?: Record<string, { type: string }> };
export function safeCallerConfig() { return undefined; }
export async function judgeMany() { return []; }
`,
);

writeStub(
  "LIFEOS/TOOLS/lib/CalibrateTaste.ts",
  `export function tasteFor() { return null; }
export function withTasteValue(v: string) { return v; }
`,
);

writeStub(
  "LIFEOS/TOOLS/lib/ProofReceipt.ts",
  `export const ASSAY_RECEIPT_SCHEMA = "assay-receipt/1";
export type IdealStateRef = { kind: string; reason?: string };
export type ProofFinding = Record<string, unknown>;
export type AssayReceipt = Record<string, unknown>;
export function deriveVerdict() { return { verdict: "pass", counts: { pass: 0, fail: 0, flag: 0, unavailable: 0 } }; }
export async function sha256File() { return "0".repeat(64); }
export function writeReceipt() { return "stub-receipt"; }
`,
);

writeStub("LIFEOS/TOOLS/lib/EvaluatorEgress.ts", `export function assertEvaluatorVendor() {}\n`);

writeStub(
  "skills/Assay/Tools/Assertions.ts",
  `export type Assertion = { type: string; value?: string; weight?: number; required?: boolean; derived_from?: string };
export type AssertResult = { type: string; passed: boolean; score: number; weight: number; reason: string; skipped?: boolean; unavailable?: boolean; required?: boolean; derived_from?: string; jev?: unknown };
export function isModelAssert() { return false; }
export function isJudgedAssert() { return false; }
export function evaluateDeterministic(output: string, a: Assertion): AssertResult {
  const passed = a.type === "contains" ? output.includes(a.value ?? "") : true;
  return { type: a.type, passed, score: passed ? 1 : 0, weight: a.weight ?? 1, reason: passed ? "ok" : "miss" };
}
`,
);

writeStub(
  "skills/Assay/Tools/Judge.ts",
  `export type JudgeOptions = Record<string, unknown>;
export function assertionQuestion() { return { type: "rubric" }; }
export async function judgeAssertion() { return { type: "llm-rubric", passed: true, score: 1, weight: 1, reason: "ok" }; }
`,
);

writeStub(
  "skills/Assay/Tools/SuiteManager.ts",
  `export function validateSuite() { return { ok: true, errors: [] }; }\n`,
);

writeStub(
  "skills/Assay/Tools/Stats.ts",
  `export type Summary = { n: number; mean: number; sem: number; ci95_lo: number; ci95_hi: number };
export function summarize(xs: number[]): Summary {
  const mean = xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : 0;
  return { n: xs.length, mean, sem: 0, ci95_lo: mean, ci95_hi: mean };
}
`,
);

writeStub("skills/Assay/Tools/JudgeLevel.ts", `export function judgeLevelForModel() { return "high"; }\n`);
writeStub("skills/Assay/Tools/EvalState.ts", `export type EvidenceBinding = Record<string, unknown>; export function captureEvidence() { return undefined; } export function updateSkillStates() {}\n`);
writeStub("skills/Assay/Tools/IntentRubric.ts", `export function intentNames() { return false; } export function loadIntent() { return {}; } export function intentIdealState() { return { kind: "none" }; }\n`);

const OVERLAY_EVAL_RUNNER = resolve(import.meta.dir, "../../../src/omp-lifeos-overlay", "skills", "Assay", "Tools", "EvalRunner.ts");
const STAGED_EVAL_RUNNER = join(STAGED_ROOT, "skills", "Assay", "Tools", "EvalRunner.ts");
mkdirSync(dirname(STAGED_EVAL_RUNNER), { recursive: true });
copyFileSync(OVERLAY_EVAL_RUNNER, STAGED_EVAL_RUNNER);

const mod = await import(STAGED_EVAL_RUNNER);
const { boundedPool, resolveEvalConcurrency, runSuite } = mod;

afterAll(() => {
  rmSync(STAGED_ROOT, { recursive: true, force: true });
});

describe("EvalRunner resolveEvalConcurrency()", () => {
  test("defaults to 8 when EVAL_CONCURRENCY is unset or empty", () => {
    expect(resolveEvalConcurrency({})).toBe(8);
    expect(resolveEvalConcurrency({ EVAL_CONCURRENCY: undefined })).toBe(8);
    expect(resolveEvalConcurrency({ EVAL_CONCURRENCY: "" })).toBe(8);
    expect(resolveEvalConcurrency({ EVAL_CONCURRENCY: "   " })).toBe(8);
    expect(resolveEvalConcurrency({}, 4)).toBe(4);
  });

  test("parses positive integers >= 1 with optional surrounding whitespace", () => {
    expect(resolveEvalConcurrency({ EVAL_CONCURRENCY: "1" })).toBe(1);
    expect(resolveEvalConcurrency({ EVAL_CONCURRENCY: "4" })).toBe(4);
    expect(resolveEvalConcurrency({ EVAL_CONCURRENCY: " 2 " })).toBe(2);
    expect(resolveEvalConcurrency({ EVAL_CONCURRENCY: "16" })).toBe(16);
  });

  test("rejects zero, negative, fractional, non-numeric, or trailing-junk values cleanly to fallback", () => {
    for (const bad of ["0", "-1", "-8", "abc", "1.5", "2abc", "1e2", "NaN", "999999999999999999999"]) {
      expect(resolveEvalConcurrency({ EVAL_CONCURRENCY: bad })).toBe(8);
    }
  });
});

describe("EvalRunner boundedPool() & EVAL_CONCURRENCY serialization", () => {
  test("boundedPool(..., 1, ...) executes strictly serially in input order", async () => {
    let active = 0;
    let maxActive = 0;
    const events: string[] = [];
    const items = [
      { id: "c0", delayMs: 25 },
      { id: "c1", delayMs: 5 },
      { id: "c2", delayMs: 15 },
      { id: "c3", delayMs: 5 },
    ];

    const out = await boundedPool(items, 1, async (item: { id: string; delayMs: number }) => {
      active += 1;
      maxActive = Math.max(maxActive, active);
      events.push(`start:${item.id}`);
      await Bun.sleep(item.delayMs);
      events.push(`end:${item.id}`);
      active -= 1;
      return item.id.toUpperCase();
    });

    expect(maxActive).toBe(1);
    expect(out).toEqual(["C0", "C1", "C2", "C3"]);
    expect(events).toEqual([
      "start:c0", "end:c0",
      "start:c1", "end:c1",
      "start:c2", "end:c2",
      "start:c3", "end:c3",
    ]);
  });

  test("boundedPool(..., 2, ...) enforces cap and preserves input order regardless of completion order", async () => {
    let active = 0;
    let maxActive = 0;
    const items = [
      { id: "slow", delayMs: 40 },
      { id: "fast1", delayMs: 5 },
      { id: "fast2", delayMs: 5 },
      { id: "fast3", delayMs: 5 },
    ];

    const out = await boundedPool(items, 2, async (item: { id: string; delayMs: number }) => {
      active += 1;
      maxActive = Math.max(maxActive, active);
      await Bun.sleep(item.delayMs);
      active -= 1;
      return item.id;
    });

    expect(maxActive).toBe(2);
    expect(out).toEqual(["slow", "fast1", "fast2", "fast3"]);
  });

  test("runSuite() honors EVAL_CONCURRENCY=1 end-to-end without fanning out parallel invokes", async () => {
    const prev = process.env.EVAL_CONCURRENCY;
    process.env.EVAL_CONCURRENCY = "1";
    const resultsDir = join(STAGED_ROOT, "suite-results");
    let active = 0;
    let maxActive = 0;
    const order: string[] = [];

    try {
      const res = await runSuite(
        "serial-check",
        {
          name: "serial-check",
          type: "regression",
          trials: 1,
          pass_threshold: 1,
          system_prompt: "Test prompt",
          cases: [
            { id: "case-1", prompt: "p1", assert: [{ type: "contains", value: "ok:p1" }] },
            { id: "case-2", prompt: "p2", assert: [{ type: "contains", value: "ok:p2" }] },
            { id: "case-3", prompt: "p3", assert: [{ type: "contains", value: "ok:p3" }] },
          ],
        },
        {
          resultsDir,
          invoke: async (opts: { userPrompt: string }) => {
            active += 1;
            maxActive = Math.max(maxActive, active);
            order.push(`start:${opts.userPrompt}`);
            await Bun.sleep(opts.userPrompt === "p1" ? 25 : 5);
            order.push(`end:${opts.userPrompt}`);
            active -= 1;
            return { success: true, output: `ok:${opts.userPrompt}`, latencyMs: 5, level: "high" as const };
          },
        },
      );

      expect(res.passed).toBe(true);
      expect(maxActive).toBe(1);
      expect(order).toEqual([
        "start:p1", "end:p1",
        "start:p2", "end:p2",
        "start:p3", "end:p3",
      ]);
    } finally {
      if (prev === undefined) delete process.env.EVAL_CONCURRENCY;
      else process.env.EVAL_CONCURRENCY = prev;
    }
  });
});
