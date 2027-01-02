#!/usr/bin/env bun
/**
 * @version 2.0.0.0-mypai
 * ============================================================================
 * INFERENCE (MyPAI Slim Local-Router Overlay)
 * ============================================================================
 *
 * Replaces stock `claude` CLI spawning with direct HTTP calls to MyPAI's
 * loopback `local-router` (`http://127.0.0.1:21080/v1/chat/completions`):
 * - Zero `claude` / `claude-shim` subprocess spawning.
 * - Preserves single-slot machine-wide admission via `ModelSlots.withModelSlot`.
 * - Preserves role aliasing and `haiku` / `low` -> `tiny` local offload.
 * - Always sends an explicit bounded `max_tokens` budget (never omitting it).
 * - Enforces loopback-only endpoint resolution fail-closed so private LifeOS
 *   context never leaks to external networks.
 */

import { appendFileSync, existsSync, mkdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import {
  EFFORT_MODEL,
  CROSS_VENDOR,
  GOOGLE_LANE_LEVEL,
  type EffortLevel,
  type HarnessEffort,
} from "./models";
import { recordModelUse } from "./lib/ModelUse";
import { withModelSlot } from "./ModelSlots";
import { lifeosPath } from "./Paths";

export type InferenceVendor = "openai" | "anthropic" | "anthropic-api" | "google" | "local";
export type InferenceLevel = EffortLevel;

export const DEFAULT_LOCAL_ROUTER_BASE_URL = "http://127.0.0.1:21080/v1";
export const INFERENCE_DISABLED_FLAG = "LIFEOS_INFERENCE_DISABLED";
export const INLINE_IMAGE_MAX_BYTES = 3_750_000;
export const CODEX_DEFAULT_FLOOR_MS = 60_000;
export const CODEX_KILL_GRACE_MS = 3_000;
export const STREAM_FRESH_MS = 60_000;
export const DEADLINE_STREAMING = "(streaming:";
export const DEADLINE_STALLED = "(stalled:";
export const SUBSCRIPTION_ONLY_LEVELS: ReadonlySet<EffortLevel> = new Set<EffortLevel>([
  "low",
  "medium",
  "high",
  "max",
]);
export const CODEX_TEXT_ONLY_FEATURES_OFF = [
  "apps",
  "plugins",
  "remote_plugin",
  "browser_use",
  "browser_use_external",
  "in_app_browser",
  "computer_use",
  "code_mode_host",
  "image_generation",
  "multi_agent",
  "multi_agent_v2",
  "view_image",
] as const;

const LEVEL_ORDER: readonly InferenceLevel[] = ["low", "medium", "high", "max"];
const VALID_LEVELS: readonly InferenceLevel[] = (Object.keys(EFFORT_MODEL) as InferenceLevel[])
  .slice()
  .sort((a, b) => LEVEL_ORDER.indexOf(a) - LEVEL_ORDER.indexOf(b));

export const LEVEL_MAX_TOKENS: Record<InferenceLevel, number> = {
  low: 1024,
  medium: 2048,
  high: 4096,
  max: 8192,
};

const LEVEL_TIMEOUT_MS: Record<InferenceLevel, number> = {
  low: 30_000,
  medium: 90_000,
  high: 180_000,
  max: 300_000,
};

const ABORTED = "aborted";
const CLOUD_PREFIX_RE = /^(?:anthropic|openai|google|deepseek|xai|openrouter|bedrock|vertex)\//i;
const CLOUD_MODEL_RE = /^(?:claude-|gpt-|o[1-9]\b|gemini-|grok-|deepseek-)/i;
const LOOPBACK_URL_RE = /^https?:\/\/(?:127\.0\.0\.1|localhost|\[::1\])(?::\d+)?(?:\/.*)?$/i;

export interface InferenceOptions {
  systemPrompt: string;
  userPrompt: string;
  level?: InferenceLevel;
  expectJson?: boolean;
  timeout?: number;
  maxTokens?: number;
  temperature?: number;
  imagePaths?: string[];
  fallbackTimeoutMs?: number;
  effort?: HarnessEffort;
  vendor?: InferenceVendor;
  model?: string;
  allowVendorFallback?: boolean;
  maxAttempts?: number;
  jsonSchema?: Record<string, unknown>;
  serviceTier?: "flex";
  persistSession?: boolean;
  streamEvidence?: boolean;
  streamTap?: (chunk: string) => void;
  stopAt?: (text: string) => number | null;
  signal?: AbortSignal;
}

export interface InferenceUsage {
  input_tokens: number;
  output_tokens: number;
  reasoning_tokens?: number;
}

export interface InferenceResult {
  success: boolean;
  output: string;
  parsed?: unknown;
  error?: string;
  latencyMs: number;
  level: InferenceLevel;
  vendor?: InferenceVendor;
  requestedModel?: string;
  executedModel?: string;
  modelDowngraded?: boolean;
  usage?: InferenceUsage;
}

export interface InferenceDeps {
  fetchImpl?: typeof fetch;
  env?: Record<string, string | undefined>;
  withSlot?: <T>(label: string, fn: () => Promise<T>) => Promise<T>;
}

export type InlineImageMediaType = "image/png" | "image/jpeg" | "image/gif" | "image/webp";
export interface InlineImage {
  path: string;
  media_type: InlineImageMediaType;
  data: string;
}
export interface ImageInputPlan {
  inline: InlineImage[];
  viaRead: string[];
}
export type ImageInputFailure = "no-converter" | "convert-failed" | "too-large";
export class ImageInputError extends Error {
  constructor(
    readonly kind: ImageInputFailure,
    readonly path: string,
    detail: string,
  ) {
    super(`${path}: ${detail}`);
    this.name = "ImageInputError";
  }
}

export function normalizeLevel(level: string | undefined): InferenceLevel {
  if (!level) return "medium";
  if ((VALID_LEVELS as readonly string[]).includes(level)) return level as InferenceLevel;
  throw new Error(
    `[Inference] unknown level '${level}' — use ${VALID_LEVELS.join(" | ")} (legacy fast/standard/smart names were removed 2026-06-10)`,
  );
}

export function inferenceDisabledBy(env: Record<string, string | undefined> = process.env): string | null {
  const v = env[INFERENCE_DISABLED_FLAG];
  return v && v !== "0" && v.toLowerCase() !== "false" ? v : null;
}

export function loadVendorConfig(): {
  default: InferenceVendor;
  fallback?: InferenceVendor;
  byLevel?: Partial<Record<EffortLevel, InferenceVendor>>;
} {
  return { default: "local" };
}

export function resolveVendor(explicit?: string, _level?: EffortLevel): InferenceVendor {
  if (explicit && ["local", "anthropic", "openai", "anthropic-api", "google"].includes(explicit)) {
    return explicit as InferenceVendor;
  }
  return "local";
}

export function openAiModelForLevel(level: EffortLevel): string {
  const key = { low: "openaiLow", medium: "openaiMedium", high: "openaiHigh", max: "openaiMax" }[level] as keyof typeof CROSS_VENDOR;
  return String(CROSS_VENDOR[key] ?? (level === "low" ? "tiny" : "chat"));
}

export function openAiModelFor(model: string | undefined, level: EffortLevel): string {
  return model && /^(?:gpt|o\d|codex|chatgpt)/i.test(model) ? model : openAiModelForLevel(level);
}

export function googleModelForLevel(level: EffortLevel): string {
  return GOOGLE_LANE_LEVEL[level] ?? "chat";
}

/** Resolve and validate loopback local-router base URL (always ending in `/v1`). */
export function resolveLocalRouterBaseUrl(env: Record<string, string | undefined> = process.env): string {
  const raw = (
    env.LOCAL_ROUTER_BASE_URL ||
    env.OPENAI_BASE_URL ||
    DEFAULT_LOCAL_ROUTER_BASE_URL
  )
    .trim()
    .replace(/\/+$/, "");
  if (!LOOPBACK_URL_RE.test(raw)) {
    throw new Error(`[Inference] Refusing non-loopback local-router URL: ${raw}`);
  }
  return raw.endsWith("/v1") ? raw : `${raw}/v1`;
}

function stripLocalProviderPrefix(model: string): string {
  const trimmed = model.trim();
  if (/^llama\.cpp\//i.test(trimmed)) return trimmed.slice("llama.cpp/".length);
  if (/^local\//i.test(trimmed)) return trimmed.slice("local/".length);
  return trimmed;
}

/**
 * Resolve the local-router logical model alias for this call:
 * - `haiku` / `claude-haiku-*` / `level === "low"` -> `LIFEOS_TOOLS_HAIKU_MODEL` or `"tiny"`
 * - explicit local pin (e.g. `chat`, `tiny`, `llama.cpp/foo`) -> honored directly
 * - cloud prefixes/models -> mapped safely to local logical aliases (`tiny` for low/haiku, else `chat`)
 */
export function resolveLocalModel(
  level: InferenceLevel,
  explicitModel?: string,
  env: Record<string, string | undefined> = process.env,
): string {
  const haikuOverride = stripLocalProviderPrefix(env.LIFEOS_TOOLS_HAIKU_MODEL ?? "");
  const defaultOverride = stripLocalProviderPrefix(env.LIFEOS_TOOLS_MODEL_NAME ?? "");
  const tinyAlias = haikuOverride && !CLOUD_PREFIX_RE.test(haikuOverride) ? haikuOverride : "tiny";
  const chatAlias = defaultOverride && !CLOUD_PREFIX_RE.test(defaultOverride) ? defaultOverride : "chat";

  const rawExplicit = (explicitModel ?? "").trim();
  if (rawExplicit) {
    const low = rawExplicit.toLowerCase();
    if (low === "haiku" || low.includes("haiku") || low === "tiny" || low === "llama.cpp/tiny") {
      return tinyAlias;
    }
    if (low === "sonnet" || low === "opus" || low === "fable" || low === "chat" || low === "llama.cpp/chat") {
      return chatAlias;
    }
    if (CLOUD_PREFIX_RE.test(rawExplicit) || CLOUD_MODEL_RE.test(rawExplicit)) {
      return level === "low" ? tinyAlias : chatAlias;
    }
    return stripLocalProviderPrefix(rawExplicit) || chatAlias;
  }

  return level === "low" ? tinyAlias : chatAlias;
}

/** Resolve an explicit bounded `max_tokens` budget (never omitted). */
export function resolveMaxTokens(
  level: InferenceLevel,
  explicitMaxTokens?: number,
  env: Record<string, string | undefined> = process.env,
): number {
  const clamp = (n: number) => Math.max(1, Math.min(32_768, Math.floor(n)));
  if (typeof explicitMaxTokens === "number" && Number.isFinite(explicitMaxTokens) && explicitMaxTokens > 0) {
    return clamp(explicitMaxTokens);
  }
  const envVal = Number(env.LIFEOS_INFERENCE_MAX_TOKENS ?? "");
  if (Number.isFinite(envVal) && envVal > 0) {
    return clamp(envVal);
  }
  return LEVEL_MAX_TOKENS[level];
}

function jsonCandidates(output: string): string[] {
  const span = (open: string, close: string): { index: number; text: string } | null => {
    const a = output.indexOf(open);
    const b = output.lastIndexOf(close);
    return a >= 0 && b > a ? { index: a, text: output.slice(a, b + 1) } : null;
  };
  return [span("{", "}"), span("[", "]")]
    .filter((m): m is { index: number; text: string } => m !== null)
    .sort((x, y) => x.index - y.index)
    .map((m) => m.text);
}

/** Extract the JSON object/array a model wrapped in prose; null when neither parses. */
export function parseLooseJson(output: string): unknown {
  const trimmed = output.trim();
  if (!trimmed) return null;
  try {
    return JSON.parse(trimmed);
  } catch {
    // Fall through to outermost span scan.
  }
  for (const candidate of jsonCandidates(trimmed)) {
    if (!candidate) continue;
    try {
      return JSON.parse(candidate);
    } catch {
      // Try next candidate.
    }
  }
  return null;
}

export function verifyExecutedModel(
  modelUsage: unknown,
  expectedTier: string,
): { executed?: string; downgraded?: boolean } {
  if (!modelUsage || typeof modelUsage !== "object") return {};
  const keys = Object.keys(modelUsage as Record<string, unknown>);
  if (keys.length === 0) return {};
  const executed = keys[0];
  return { executed, downgraded: executed ? !executed.includes(expectedTier) : undefined };
}

export function expectedTierFor(pinnedModel: string | undefined, level: InferenceLevel): string {
  return pinnedModel ? stripLocalProviderPrefix(pinnedModel) : resolveLocalModel(level);
}

export function sniffImageMediaType(bytes: Uint8Array): InlineImageMediaType | null {
  const at = (i: number, ...sig: number[]) => sig.every((b, k) => bytes[i + k] === b);
  if (at(0, 0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a)) return "image/png";
  if (at(0, 0xff, 0xd8, 0xff)) return "image/jpeg";
  if (at(0, 0x47, 0x49, 0x46, 0x38)) return "image/gif";
  if (at(0, 0x52, 0x49, 0x46, 0x46) && at(8, 0x57, 0x45, 0x42, 0x50)) return "image/webp";
  return null;
}

export function planImageInput(
  paths: string[],
  read: (p: string) => Uint8Array = (p) => readFileSync(p),
): ImageInputPlan {
  const plan: ImageInputPlan = { inline: [], viaRead: [] };
  for (const p of paths) {
    const bytes = read(p);
    const media = sniffImageMediaType(bytes);
    if (media && bytes.length > 0 && bytes.length <= INLINE_IMAGE_MAX_BYTES) {
      plan.inline.push({ path: p, media_type: media, data: Buffer.from(bytes).toString("base64") });
    } else {
      plan.viaRead.push(p);
    }
  }
  return plan;
}

export function inlineImages(
  paths: string[],
  read: (p: string) => Uint8Array = (p) => readFileSync(p),
): InlineImage[] {
  const plan = planImageInput(paths, read);
  if (plan.viaRead.length > 0) {
    throw new ImageInputError("too-large", plan.viaRead[0]!, "image unsupported or exceeds inline byte cap");
  }
  return plan.inline;
}

/** Retired `claude` CLI helper kept only for import-compatibility with unused stock modules. */
export function resolveClaudeBin(): string {
  throw new Error("[Inference] claude CLI / claude-shim is retired on MyPAI; use local-router inference() directly");
}

export function codexTimeoutMs(explicitMs: number | undefined, level: EffortLevel): number {
  if (explicitMs && explicitMs > 0) return explicitMs;
  return Math.max(LEVEL_TIMEOUT_MS[level], CODEX_DEFAULT_FLOOR_MS);
}

export function codexInferenceArgv(
  codex: string,
  model: string,
  finalFile: string,
  cwd: string,
  images: string[] = [],
  effort?: string,
): string[] {
  return [
    codex,
    "exec",
    "--model",
    model,
    ...(effort ? ["-c", `model_reasoning_effort=${effort}`] : []),
    "--sandbox",
    "read-only",
    "--json",
    "--cd",
    cwd,
    "-o",
    finalFile,
    ...images.flatMap((i) => ["-i", i]),
    "-",
  ];
}

export function codexSubscriptionAuth(text: string): { ok: true } | { ok: false; error: string } {
  try {
    const j = JSON.parse(text) as { tokens?: { access_token?: string } };
    if (typeof j?.tokens?.access_token === "string" && j.tokens.access_token.length > 0) return { ok: true };
  } catch {
    // Fall through.
  }
  return { ok: false, error: "invalid codex auth payload" };
}

export function codexStreamOutputTokens(text: string): number {
  let total = 0;
  for (const line of text.split("\n")) {
    if (!line.includes("turn.completed")) continue;
    try {
      const e = JSON.parse(line) as { type?: string; usage?: { output_tokens?: number } };
      if (e.type === "turn.completed") total += Number(e.usage?.output_tokens ?? 0) || 0;
    } catch {
      // Ignore partial line.
    }
  }
  return total;
}

export async function runCodexOnSubscription(
  prompt: string,
  model: string,
  timeoutMs: number,
  images: string[] = [],
  _effort?: string,
  signal?: AbortSignal,
): Promise<{ ok: true; output: string; observedModel?: string } | { ok: false; error: string }> {
  const res = await inference({
    systemPrompt: "You are a concise, accurate assistant.",
    userPrompt: prompt,
    model,
    timeout: timeoutMs,
    imagePaths: images,
    signal,
  });
  return res.success
    ? { ok: true, output: res.output, ...(res.executedModel ? { observedModel: res.executedModel } : {}) }
    : { ok: false, error: res.error ?? "local-router inference failed" };
}

function logModelVerification(entry: Record<string, unknown>): void {
  try {
    const dir = lifeosPath("MEMORY", "OBSERVABILITY");
    mkdirSync(dir, { recursive: true });
    appendFileSync(join(dir, "model-verification.jsonl"), JSON.stringify({ ts: new Date().toISOString(), ...entry }) + "\n");
  } catch {
    // Observability must never break inference.
  }
}

function buildUserMessageContent(userPrompt: string, images: InlineImage[]): string | Array<Record<string, unknown>> {
  if (images.length === 0) return userPrompt;
  return [
    ...images.map((img) => ({
      type: "image_url",
      image_url: { url: `data:${img.media_type};base64,${img.data}` },
    })),
    { type: "text", text: userPrompt },
  ];
}

function extractUsage(rawUsage: unknown): InferenceUsage | undefined {
  if (!rawUsage || typeof rawUsage !== "object") return undefined;
  const u = rawUsage as Record<string, unknown>;
  const input = Number(u.prompt_tokens ?? u.input_tokens ?? 0);
  const output = Number(u.completion_tokens ?? u.output_tokens ?? 0);
  if (!Number.isFinite(input) && !Number.isFinite(output)) return undefined;
  const details = (u.completion_tokens_details ?? u.output_tokens_details) as Record<string, unknown> | undefined;
  const reasoning = Number(details?.reasoning_tokens ?? details?.thinking_tokens);
  return {
    input_tokens: Number.isFinite(input) && input >= 0 ? input : 0,
    output_tokens: Number.isFinite(output) && output >= 0 ? output : 0,
    ...(Number.isFinite(reasoning) && reasoning >= 0 ? { reasoning_tokens: reasoning } : {}),
  };
}

/**
 * Execute one inference call directly against local-router `/v1/chat/completions`,
 * serialized through `ModelSlots.withModelSlot` with zero `claude` CLI spawning.
 */
export async function inference(
  options: InferenceOptions,
  deps: InferenceDeps = {},
): Promise<InferenceResult> {
  const env = deps.env ?? process.env;
  const level = normalizeLevel(options.level);
  const vendor = resolveVendor(options.vendor, level);
  const disabled = inferenceDisabledBy(env);
  if (disabled) {
    return {
      success: false,
      output: "",
      latencyMs: 0,
      level,
      vendor,
      error: `inference disabled in this context (${INFERENCE_DISABLED_FLAG}=${disabled})`,
    };
  }
  if (options.signal?.aborted) {
    return { success: false, output: "", latencyMs: 0, level, vendor, error: ABORTED };
  }

  let baseUrl: string;
  try {
    baseUrl = resolveLocalRouterBaseUrl(env);
  } catch (err) {
    return {
      success: false,
      output: "",
      latencyMs: 0,
      level,
      vendor,
      error: err instanceof Error ? err.message : String(err),
    };
  }

  const requestedModel = resolveLocalModel(level, options.model, env);
  const maxTokens = resolveMaxTokens(level, options.maxTokens, env);
  const timeoutMs = options.timeout && options.timeout > 0 ? options.timeout : LEVEL_TIMEOUT_MS[level];
  const fetchFn = deps.fetchImpl ?? fetch;
  const runWithSlot =
    deps.withSlot ??
    (<T>(label: string, fn: () => Promise<T>) => withModelSlot(label, fn, env as NodeJS.ProcessEnv));

  let images: InlineImage[] = [];
  if (options.imagePaths && options.imagePaths.length > 0) {
    try {
      images = inlineImages(options.imagePaths);
    } catch (err) {
      return {
        success: false,
        output: "",
        latencyMs: 0,
        level,
        vendor,
        requestedModel,
        error: `image input error: ${err instanceof Error ? err.message : String(err)}`,
      };
    }
  }

  const startTime = Date.now();
  return runWithSlot(`local-router ${requestedModel}`, async () => {
    if (options.signal?.aborted) {
      return { success: false, output: "", latencyMs: Date.now() - startTime, level, vendor, requestedModel, error: ABORTED };
    }

    const systemContent =
      options.expectJson && !options.jsonSchema
        ? `${options.systemPrompt}\n\nRespond with valid JSON only — no prose, no code fences.`
        : options.systemPrompt;

    const body: Record<string, unknown> = {
      model: requestedModel,
      messages: [
        ...(systemContent ? [{ role: "system", content: systemContent }] : []),
        { role: "user", content: buildUserMessageContent(options.userPrompt, images) },
      ],
      max_tokens: maxTokens,
      ...(typeof options.temperature === "number" && Number.isFinite(options.temperature)
        ? { temperature: options.temperature }
        : {}),
      ...(options.expectJson && options.jsonSchema
        ? {
            response_format: {
              type: "json_schema",
              json_schema: {
                name: "LifeosInferenceOutput",
                strict: false,
                schema: options.jsonSchema,
              },
            },
          }
        : {}),
    };

    const headers: Record<string, string> = {
      "Content-Type": "application/json",
      "X-Client-Id": env.MYPAI_ROUTER_CLIENT_ID || "lifeos",
    };
    if (env.MYPAI_PARENT_CALL_ID) {
      headers["X-MyPAI-Parent-Call-Id"] = env.MYPAI_PARENT_CALL_ID;
    }

    const timeoutSignal = AbortSignal.timeout(timeoutMs);
    const combinedSignal = options.signal
      ? AbortSignal.any([options.signal, timeoutSignal])
      : timeoutSignal;

    let res: Response;
    try {
      res = await fetchFn(`${baseUrl}/chat/completions`, {
        method: "POST",
        headers,
        body: JSON.stringify(body),
        signal: combinedSignal,
      });
    } catch (err) {
      const latencyMs = Date.now() - startTime;
      const errMsg = options.signal?.aborted
        ? ABORTED
        : err instanceof Error
          ? err.message
          : String(err);
      return { success: false, output: "", latencyMs, level, vendor, requestedModel, error: errMsg };
    }

    const latencyMs = Date.now() - startTime;
    const rawJson = (await res.json().catch(() => null)) as Record<string, unknown> | null;
    if (!res.ok || !rawJson) {
      const apiErr = (rawJson?.error as { message?: string } | undefined)?.message;
      return {
        success: false,
        output: "",
        latencyMs,
        level,
        vendor,
        requestedModel,
        error: apiErr ? `local-router HTTP ${res.status}: ${apiErr}` : `local-router HTTP ${res.status}`,
      };
    }

    const choices = Array.isArray(rawJson.choices) ? (rawJson.choices as Array<Record<string, unknown>>) : [];
    const first = choices[0];
    const message = (first?.message ?? null) as Record<string, unknown> | null;
    const content = typeof message?.content === "string" ? message.content.trim() : "";
    const executedModel = typeof rawJson.model === "string" && rawJson.model ? rawJson.model : requestedModel;
    const usage = extractUsage(rawJson.usage);
    const finishReason = typeof first?.finish_reason === "string" ? first.finish_reason : undefined;

    try {
      recordModelUse(executedModel, usage?.output_tokens ?? 0, env as NodeJS.ProcessEnv, options.effort ?? "high");
    } catch {
      // Usage tracking must never break inference.
    }
    if (level === "max") {
      logModelVerification({
        level,
        requested: requestedModel,
        executed: executedModel,
        max_tokens: maxTokens,
        latency_ms: latencyMs,
      });
    }

    if (!content) {
      return {
        success: false,
        output: "",
        latencyMs,
        level,
        vendor,
        requestedModel,
        executedModel,
        ...(usage ? { usage } : {}),
        error: finishReason === "length" ? `max_tokens (${maxTokens}) exhausted with empty content` : "empty response content",
      };
    }

    if (options.expectJson) {
      const parsed = parseLooseJson(content);
      if (parsed === null) {
        return {
          success: false,
          output: content,
          latencyMs,
          level,
          vendor,
          requestedModel,
          executedModel,
          ...(usage ? { usage } : {}),
          error: "Failed to parse JSON response",
        };
      }
      return {
        success: true,
        output: content,
        parsed,
        latencyMs,
        level,
        vendor,
        requestedModel,
        executedModel,
        modelDowngraded: false,
        ...(usage ? { usage } : {}),
      };
    }

    return {
      success: true,
      output: content,
      latencyMs,
      level,
      vendor,
      requestedModel,
      executedModel,
      modelDowngraded: false,
      ...(usage ? { usage } : {}),
    };
  });
}

async function main(): Promise<void> {
  const args = process.argv.slice(2);
  let expectJson = false;
  let timeout: number | undefined;
  let maxTokens: number | undefined;
  let level: InferenceLevel = "medium";
  let model: string | undefined;
  const imagePaths: string[] = [];
  const positional: string[] = [];

  for (let i = 0; i < args.length; i++) {
    const arg = args[i]!;
    if (arg === "--json") expectJson = true;
    else if (arg === "--level" && args[i + 1]) level = normalizeLevel(args[++i]!.toLowerCase());
    else if (arg === "--model" && args[i + 1]) model = args[++i];
    else if (arg === "--timeout" && args[i + 1]) timeout = Number.parseInt(args[++i]!, 10);
    else if (arg === "--max-tokens" && args[i + 1]) maxTokens = Number.parseInt(args[++i]!, 10);
    else if (arg === "--image" && args[i + 1]) imagePaths.push(args[++i]!);
    else if (arg === "--vendor" && args[i + 1]) i++;
    else if (arg === "--no-fallback") continue;
    else positional.push(arg);
  }

  if (positional.length < 2) {
    console.error("Usage: bun Inference.ts [--level low|medium|high|max] [--model <alias>] [--max-tokens <n>] [--json] [--timeout <ms>] <system_prompt> <user_prompt>");
    process.exit(1);
  }

  const [systemPrompt, userPrompt] = positional;
  const result = await inference({
    systemPrompt: systemPrompt!,
    userPrompt: userPrompt!,
    level,
    model,
    expectJson,
    timeout,
    maxTokens,
    ...(imagePaths.length ? { imagePaths } : {}),
  });

  if (result.success) {
    console.log(expectJson && result.parsed !== undefined ? JSON.stringify(result.parsed) : result.output);
  } else {
    if (result.output) console.log(result.output);
    console.error(`Error: ${result.error}`);
    process.exit(1);
  }
}

if (import.meta.main) {
  main().catch((err) => {
    console.error(`Error: ${err instanceof Error ? err.message : String(err)}`);
    process.exitCode = 1;
  });
}
