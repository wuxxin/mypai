import { afterAll, describe, expect, test } from "bun:test";
import { copyFileSync, mkdirSync, mkdtempSync, readFileSync, rmSync, utimesSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import {
  detectTranscriptFormat,
  discoverTranscripts,
  parseTranscriptFile,
  toPatternSynthesisSessions,
  toSessionHarvesterEntries,
  toVelocityTranscriptSources,
} from "../../../src/omp-lifeos-overlay/LIFEOS/TOOLS/lib/TranscriptSource.ts";

// Stage Inference.ts in a self-contained temp tree with minimal sibling stubs so `make overlay-test`
// remains 100% hermetic without requiring ~/.claude or external network access.
const STAGED_ROOT = mkdtempSync(join(tmpdir(), "lifeos-inference-overlay-test-"));
const TEST_CLAUDE_DIR = join(STAGED_ROOT, "claude-home");
mkdirSync(join(TEST_CLAUDE_DIR, "LIFEOS", "MEMORY", "OBSERVABILITY"), { recursive: true });

function writeRel(root: string, rel: string, content: string): string {
  const full = join(root, rel);
  mkdirSync(dirname(full), { recursive: true });
  writeFileSync(full, content, "utf8");
  return full;
}

writeRel(
  STAGED_ROOT,
  "LIFEOS/TOOLS/models.ts",
  `export type EffortLevel = "low" | "medium" | "high" | "max";
export type HarnessEffort = "low" | "medium" | "high";
export const EFFORT_MODEL: Record<EffortLevel, string> = { low: "haiku", medium: "sonnet", high: "opus", max: "fable" };
export const CROSS_VENDOR = { openaiLow: "tiny", openaiMedium: "chat", openaiHigh: "chat", openaiMax: "chat" };
export const GOOGLE_LANE_LEVEL: Record<EffortLevel, string> = { low: "tiny", medium: "chat", high: "chat", max: "chat" };
`,
);

writeRel(
  STAGED_ROOT,
  "LIFEOS/TOOLS/lib/ModelUse.ts",
  `export const recordedUses: Array<{ model: string; out: number }> = [];
export function recordModelUse(model: string, out: number) { recordedUses.push({ model, out }); }
`,
);

writeRel(
  STAGED_ROOT,
  "LIFEOS/TOOLS/ModelSlots.ts",
  `export const slotCalls: string[] = [];
export async function withModelSlot<T>(label: string, fn: () => Promise<T>): Promise<T> {
  slotCalls.push(label);
  return await fn();
}
`,
);

writeRel(
  STAGED_ROOT,
  "LIFEOS/TOOLS/Paths.ts",
  `import { join } from "node:path";
export function lifeosPath(...parts: string[]) { return join(${JSON.stringify(TEST_CLAUDE_DIR)}, "LIFEOS", ...parts); }
`,
);

const INFERENCE_SRC = resolve(import.meta.dir, "../../../src/omp-lifeos-overlay/LIFEOS/TOOLS/Inference.ts");
const STAGED_INFERENCE = join(STAGED_ROOT, "LIFEOS/TOOLS/Inference.ts");
copyFileSync(INFERENCE_SRC, STAGED_INFERENCE);

const infMod = (await import(STAGED_INFERENCE)) as typeof import("../../../src/omp-lifeos-overlay/LIFEOS/TOOLS/Inference.ts");
const slotsMod = (await import(join(STAGED_ROOT, "LIFEOS/TOOLS/ModelSlots.ts"))) as { slotCalls: string[] };

afterAll(() => {
  rmSync(STAGED_ROOT, { recursive: true, force: true });
});

describe("TranscriptSource 3-format adapter (omp primary, claude/agy fallback)", () => {
  test("prefers omp native JSONL over claude mirror with same sessionId and includes unique claude/agy fallbacks", () => {
    const tmp = mkdtempSync(join(tmpdir(), "lifeos-transcript-source-test-"));
    try {
      const ompDir = join(tmp, "omp-sessions");
      const claudeDir = join(tmp, "claude-projects");
      const agyDir = join(tmp, "agy-brain");

      const sharedId = "11111111-2222-3333-4444-555555555555";
      const claudeOnlyId = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee";
      const agyId = "99999999-8888-7777-6666-555555555555";

      const ompFile = writeRel(
        ompDir,
        `proj-a/${sharedId}.jsonl`,
        [
          JSON.stringify({ type: "session", id: sharedId }),
          JSON.stringify({
            type: "message_end",
            timestamp: "2026-12-28T01:00:00Z",
            message: { role: "user", content: [{ type: "text", text: "Check build status" }] },
          }),
          JSON.stringify({
            type: "message_end",
            timestamp: "2026-12-28T01:00:05Z",
            message: { role: "assistant", model: "llama.cpp/chat", content: [{ type: "text", text: "All green." }] },
          }),
        ].join("\n") + "\n",
      );

      // Claude mirror of the same sessionId (even with newer mtime, omp native must win!)
      const mirrorFile = writeRel(
        claudeDir,
        `proj-a/${sharedId}.jsonl`,
        [
          JSON.stringify({
            type: "user",
            sessionId: sharedId,
            timestamp: "2026-12-28T01:00:00Z",
            message: { role: "user", content: "Mirrored prompt" },
          }),
        ].join("\n") + "\n",
      );
      const newer = new Date(Date.now() + 10_000);
      utimesSync(mirrorFile, newer, newer);

      // Claude-only fallback session
      writeRel(
        claudeDir,
        `proj-b/${claudeOnlyId}.jsonl`,
        [
          JSON.stringify({
            type: "user",
            sessionId: claudeOnlyId,
            isMeta: true,
            message: { role: "user", content: "Synthetic meta" },
          }),
          JSON.stringify({
            type: "user",
            sessionId: claudeOnlyId,
            timestamp: "2026-12-28T00:10:00Z",
            message: { role: "user", content: "Clarify architecture" },
          }),
          JSON.stringify({
            type: "assistant",
            sessionId: claudeOnlyId,
            timestamp: "2026-12-28T00:10:08Z",
            message: { role: "assistant", model: "chat", content: [{ type: "text", text: "Done." }] },
          }),
        ].join("\n") + "\n",
      );

      // Antigravity fallback session
      writeRel(
        agyDir,
        `${agyId}/.system_generated/logs/transcript.jsonl`,
        [
          JSON.stringify({ event: "USER_INPUT", timestamp: "2026-12-28T00:05:00Z", text: "Run verification" }),
          JSON.stringify({
            event: "PLANNER_RESPONSE",
            timestamp: "2026-12-28T00:05:10Z",
            model: "gemini-pro",
            text: "Verification complete",
          }),
          JSON.stringify({ event: "TOOL_CALL", tool: "run_command", error: true, summary: "exit 1" }),
        ].join("\n") + "\n",
      );

      const discovered = discoverTranscripts({
        ompSessionsDir: ompDir,
        claudeProjectsDir: claudeDir,
        agySessionsDir: agyDir,
      });
      expect(discovered.length).toBe(3);

      const byId = new Map(discovered.map((d) => [d.sessionId, d]));
      expect(byId.get(sharedId)?.format).toBe("omp");
      expect(byId.get(sharedId)?.path).toBe(ompFile);
      expect(byId.get(claudeOnlyId)?.format).toBe("claude");
      expect(byId.get(agyId)?.format).toBe("agy");

      // Parse & project for SessionHarvester, VelocityAgents, LearningPatternSynthesis
      const parsedOmp = parseTranscriptFile(ompFile);
      expect(parsedOmp.format).toBe("omp");
      expect(parsedOmp.messages.map((m) => m.role)).toEqual(["user", "assistant"]);
      const harvesterEntries = toSessionHarvesterEntries(parsedOmp);
      expect(harvesterEntries.length).toBe(2);
      expect(harvesterEntries[0]?.sessionId).toBe(sharedId);

      const velocitySources = toVelocityTranscriptSources({
        ompSessionsDir: ompDir,
        claudeProjectsDir: claudeDir,
        agySessionsDir: agyDir,
      });
      expect(velocitySources.map((v) => v.format).sort()).toEqual(["agy", "claude", "omp"]);

      const synth = toPatternSynthesisSessions({
        ompSessionsDir: ompDir,
        claudeProjectsDir: claudeDir,
        agySessionsDir: agyDir,
      });
      const agySummary = synth.find((s) => s.sessionId === agyId);
      expect(agySummary).toEqual({
        sessionId: agyId,
        format: "agy",
        userTurns: 1,
        assistantTurns: 1,
        errorCount: 1,
      });

      // Default homeDir discovery picks up both ~/.gemini/antigravity/brain and ~/.gemini/antigravity-cli/brain
      const homeRoot = join(tmp, "fake-home");
      const guiId = "11111111-1111-4111-8111-111111111111";
      const cliId = "22222222-2222-4222-8222-222222222222";
      writeRel(
        join(homeRoot, ".gemini", "antigravity", "brain"),
        `${guiId}/.system_generated/logs/transcript.jsonl`,
        JSON.stringify({ type: "USER_INPUT", content: "GUI turn" }) + "\n",
      );
      writeRel(
        join(homeRoot, ".gemini", "antigravity-cli", "brain"),
        `${cliId}/.system_generated/logs/transcript.jsonl`,
        JSON.stringify({ type: "USER_INPUT", content: "CLI turn" }) + "\n",
      );
      const bothAgy = discoverTranscripts({ homeDir: homeRoot, env: {} });
      expect(bothAgy.map((d) => d.sessionId).sort()).toEqual([guiId, cliId]);

      expect(detectTranscriptFormat(['{"type":"session","id":"x"}'])).toBe("omp");
      expect(detectTranscriptFormat(['{"event":"PLANNER_RESPONSE","text":"hi"}'])).toBe("agy");
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});

describe("Slim Inference.ts direct local-router overlay (zero claude CLI spawning)", () => {
  test("source has zero claude CLI / claude-shim subprocess spawning", () => {
    const src = readFileSync(INFERENCE_SRC, "utf8");
    expect(src).not.toContain("child_process");
    expect(src).not.toContain("Bun.spawn");
    expect(src).not.toContain("claudeChildEnv");
    expect(() => infMod.resolveClaudeBin()).toThrow("retired");
  });

  test("resolves haiku/low -> tiny, chat default, explicit max_tokens, and loopback-only URL", () => {
    expect(infMod.resolveLocalModel("low", undefined, {})).toBe("tiny");
    expect(infMod.resolveLocalModel("medium", "haiku", {})).toBe("tiny");
    expect(infMod.resolveLocalModel("high", "claude-haiku-4-5", {})).toBe("tiny");
    expect(infMod.resolveLocalModel("medium", undefined, {})).toBe("chat");
    expect(infMod.resolveLocalModel("high", "opus", {})).toBe("chat");
    expect(infMod.resolveLocalModel("high", "llama.cpp/custom-local", {})).toBe("custom-local");
    expect(infMod.resolveLocalModel("high", "anthropic/claude-opus-4", {})).toBe("chat");
    expect(infMod.resolveLocalModel("low", "openai/gpt-5", {})).toBe("tiny");

    expect(infMod.resolveMaxTokens("low", undefined, {})).toBe(1024);
    expect(infMod.resolveMaxTokens("medium", undefined, {})).toBe(2048);
    expect(infMod.resolveMaxTokens("high", undefined, {})).toBe(4096);
    expect(infMod.resolveMaxTokens("max", undefined, {})).toBe(8192);
    expect(infMod.resolveMaxTokens("low", 512, {})).toBe(512);
    expect(infMod.resolveMaxTokens("low", undefined, { LIFEOS_INFERENCE_MAX_TOKENS: "1536" })).toBe(1536);

    expect(infMod.resolveLocalRouterBaseUrl({})).toBe("http://127.0.0.1:21080/v1");
    expect(infMod.resolveLocalRouterBaseUrl({ LOCAL_ROUTER_BASE_URL: "http://localhost:21080" })).toBe(
      "http://localhost:21080/v1",
    );
    expect(() =>
      infMod.resolveLocalRouterBaseUrl({ LOCAL_ROUTER_BASE_URL: "https://api.example.com/v1" }),
    ).toThrow("Refusing non-loopback");
  });

  test("posts directly to local-router /v1/chat/completions through ModelSlots with explicit max_tokens", async () => {
    slotsMod.slotCalls.length = 0;
    let capturedUrl = "";
    let capturedBody: Record<string, unknown> | null = null;
    let capturedHeaders: Record<string, string> | null = null;

    const result = await infMod.inference(
      {
        systemPrompt: "Classify item",
        userPrompt: "Hello world",
        level: "low",
        expectJson: true,
        jsonSchema: { type: "object", properties: { ok: { type: "boolean" } }, required: ["ok"] },
      },
      {
        env: {
          LOCAL_ROUTER_BASE_URL: "http://127.0.0.1:21080/v1",
          MYPAI_PARENT_CALL_ID: "CL-test-parent",
        },
        fetchImpl: (async (url: string | URL | Request, init?: RequestInit) => {
          capturedUrl = String(url);
          capturedBody = JSON.parse(String(init?.body)) as Record<string, unknown>;
          capturedHeaders = (init?.headers ?? null) as Record<string, string> | null;
          return Response.json({
            model: "tiny",
            choices: [{ message: { content: '{"ok":true}' }, finish_reason: "stop" }],
            usage: {
              prompt_tokens: 42,
              completion_tokens: 12,
              completion_tokens_details: { reasoning_tokens: 4 },
            },
          });
        }) as unknown as typeof fetch,
      },
    );

    expect(result.success).toBe(true);
    expect(result.parsed).toEqual({ ok: true });
    expect(result.requestedModel).toBe("tiny");
    expect(result.executedModel).toBe("tiny");
    expect(result.usage).toEqual({ input_tokens: 42, output_tokens: 12, reasoning_tokens: 4 });
    expect(capturedUrl).toBe("http://127.0.0.1:21080/v1/chat/completions");
    expect(capturedBody?.model).toBe("tiny");
    expect(capturedBody?.max_tokens).toBe(1024);
    expect((capturedBody?.response_format as Record<string, unknown>)?.type).toBe("json_schema");
    expect(capturedHeaders?.["X-Client-Id"]).toBe("lifeos");
    expect(capturedHeaders?.["X-MyPAI-Parent-Call-Id"]).toBe("CL-test-parent");
    expect(slotsMod.slotCalls).toEqual(["local-router tiny"]);
  });

  test("honors LIFEOS_INFERENCE_DISABLED kill switch and AbortSignal without network calls", async () => {
    let fetchCalled = false;
    const fakeFetch = (async () => {
      fetchCalled = true;
      return Response.json({});
    }) as unknown as typeof fetch;

    const disabled = await infMod.inference(
      { systemPrompt: "s", userPrompt: "u", level: "low" },
      { env: { LIFEOS_INFERENCE_DISABLED: "liveness" }, fetchImpl: fakeFetch },
    );
    expect(disabled.success).toBe(false);
    expect(disabled.error).toContain("LIFEOS_INFERENCE_DISABLED=liveness");
    expect(fetchCalled).toBe(false);

    const ac = new AbortController();
    ac.abort();
    const aborted = await infMod.inference(
      { systemPrompt: "s", userPrompt: "u", level: "medium", signal: ac.signal },
      { env: {}, fetchImpl: fakeFetch },
    );
    expect(aborted.success).toBe(false);
    expect(aborted.error).toBe("aborted");
    expect(fetchCalled).toBe(false);
  });
});
