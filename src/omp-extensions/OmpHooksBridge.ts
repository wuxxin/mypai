/**
 * lifeos-hooks-bridge.ts — runs LifeOS Claude-Code hooks inside omp (Oh My Pi).
 *
 * omp does not execute the merged hook registry in <configRoot>/settings.json
 * (Claude Code contract: JSON on stdin, JSON on stdout). This extension shims
 * that contract onto the omp event bus:
 *
 *   omp event              → Claude Code event
 *   ---------------------    -------------------
 *   session_start          → SessionStart
 *   message_start (user)   → UserPromptSubmit  (turn_start carries no payload, so the real
 *                                              prompt is read from the user message)
 *   tool_call              → PreToolUse         (permissionDecision → block/allow)
 *   tool_result            → PostToolUse        (isError → PostToolUseFailure)
 *   session_stop           → Stop               (honors decision:"block" / continue:true to
 *                                              request a continuation turn; passes real
 *                                              stop_hook_active from omp)
 *   session_shutdown       → SessionEnd
 *   tool_approval_requested→ PermissionRequest  (TabState stamps ⏳; Notification suppressed since
 *                                              omp TUI dialogs natively report blocked state)
 *   tool_approval_resolved → (on approved=false) PostToolUseFailure + BlockerText PostToolUse clear
 *                                              (immediately clears TabState ⏳ and BlockerText
 *                                              permission keys on deny/Esc without waiting for a
 *                                              later tool call or Stop)
 *   (synthesized)          → StopFailure        (emitted when a mapped Stop hook exits non-zero;
 *                                              omp has no such event, and the v8 registry's
 *                                              consumers — EventLogger, TabState ❌ stamp — want
 *                                              exactly this signal)
 *   session_clear          → (bridge hygiene) resets the UserPromptSubmit dedup guard;
 *                                              Claude Code has no /clear hook, this is omp-native.
 *   —                      ✗ ConfigChange      (no source: the extension event union in
 *                                              agent/src/extensibility/extensions/types.ts has no
 *                                              settings-change event; `mode_changed` is a harness
 *                                              mode switch, not a config edit. Left unmapped.)
 *   —                      ✗ SubagentStart     (v10 `SubagentRules.hook.ts`: omp has no subagent_start
 *                                              extension event; subagent constraints ride omp agent
 *                                              definitions + LIFEOS_OMP_APPEND_SYSTEM.md. Accepted gap.)
 *   PreToolUse updatedInput (v10 `BashRewrite.hook.ts`: `permissionDecision: "deny"` is enforced;
 *                           `updatedInput` command rewriting is not supported by omp `tool_call`.)
 *
 * Hook output contract (shared across `type: "command"` and loopback-only `type: "http"` hooks):
 *   { "hookSpecificOutput": { "permissionDecision": "allow|deny|ask",
 *                             "permissionDecisionReason": "...",
 *                             "shouldBlockFurtherMessages": bool,
 *                             "additionalContext": "..." } }
 *   - deny  → tool call blocked (fail-closed in headless for "ask")
 *   - additionalContext → queued and injected as a system message before the
 *     next LLM call via the `context` event (replaces Claude Code's implicit
 *     injection). This is what carries memory/rule deltas to the model.
 *   - type: "http" hooks enforce a strict loopback-only URL allowlist (`http:` +
 *     127.0.0.1 / localhost / ::1 / [::1]) at registry load, POST the JSON
 *     payload with AbortSignal.timeout(timeoutMs), and fail open on non-2xx/errors.
 *
 * Config:
 *   - LIFEOS_CONFIG_ROOT is the harness settings root holding the merged hook
 *     registry (default ~/.claude). v8 merges its slim registry into
 *     <configRoot>/settings.json, so that is where this bridge reads it.
 *   - LIFEOS_DIR is the payload dir (~/.claude/LIFEOS) — used as a legacy
 *     settings location and never as the config root. The `lifeos` alias exports
 *     it, which is why reading settings.json next to it silently found nothing.
 *   - OMP_BRIDGE_SETTINGS pins the registry file explicitly.
 *   - Audit log: silent by default — in the interactive TUI stderr lines pollute
 *     the terminal (2026-11-09). Opt in per surface: OMP_BRIDGE_STDERR=1 writes
 *     every line to stderr prefixed with `lifeos-bridge` for the sandbox-ctl
 *     sidecar's journal (`journalctl --user -u omp.service | grep lifeos-bridge`);
 *     OMP_BRIDGE_LOG=<path> appends JSON lines to a file for probes and tailing.
 *     stdout is never touched (in `omp -p` print mode it carries the model's answer).
 *   - In-session stats rows: one compact row per turn + a registry-load row, sent via
 *     pi.sendMessage with excludeFromContext:true (zero context cost on runtimes carrying
 *     #19550, i.e. omp ≥ 19.0.0; older runtimes ignore the flag — run this bridge there only
 *     if one short context line per turn is acceptable).
 *
 * Every invocation is logged to the audit log. Hook failures are logged and
 * never crash the session. Per-hook timeout comes from the registry's `timeout` field (seconds);
 * 30s is only the fallback for registrations without one.
 *
 * Docs: implementation & configuration — references/omp-lifeos-OmpHooksBridge.md;
 * per-version mechanics & incident history — references/omp-lifeos-OmpHooksBridge-changelog.md.
 */

import { appendFileSync, existsSync, mkdirSync, readFileSync, unlinkSync, writeFileSync } from "fs";
import { homedir } from "os";
import { join } from "path";
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import {
  type OmpApprovalMode,
  resolveApprovalMode,
  toClaudePermissionMode,
  VALID_APPROVAL_MODES,
} from "./lib/approval-mode.ts";
import { isInteractiveSession, isPrincipalRoutingEnabled, requestPrincipalApproval } from "./lib/principal-client.ts";
import { extractToolPaths, redactSecretText } from "./PrincipalIoExtension.ts";

export { type OmpApprovalMode, resolveApprovalMode, toClaudePermissionMode, VALID_APPROVAL_MODES };

const HOME = homedir();
// The payload dir (LIFEOS/) and the harness settings root are two different places.
// v8 installs its registry into <configRoot>/settings.json; LIFEOS_DIR is exported by
// the `lifeos` alias as the payload path, so it must never be treated as the config root.
const PAYLOAD_DIR = process.env.LIFEOS_DIR ?? join(HOME, ".claude", "LIFEOS");
const CONFIG_ROOT = process.env.LIFEOS_CONFIG_ROOT ?? join(HOME, ".claude");
const RAW_SETTINGS_PIN = process.env.OMP_BRIDGE_SETTINGS?.trim();
const RAW_BRIDGE_DISABLE = process.env.OMP_BRIDGE_DISABLE?.trim().toLowerCase();
const BRIDGE_DISABLE_ENV =
  RAW_BRIDGE_DISABLE === "1" ||
  RAW_BRIDGE_DISABLE === "true" ||
  RAW_BRIDGE_DISABLE === "yes" ||
  RAW_BRIDGE_DISABLE === "on";
const BRIDGE_DISABLED =
  BRIDGE_DISABLE_ENV ||
  RAW_SETTINGS_PIN === "/dev/null" ||
  RAW_SETTINGS_PIN === "none" ||
  RAW_SETTINGS_PIN === "off" ||
  RAW_SETTINGS_PIN === "0" ||
  RAW_SETTINGS_PIN === "disabled";
// Resolution order: explicit pin (authoritative when set) → v8 layout (configRoot/settings.json) → pre-v8 layout.
const SETTINGS_CANDIDATES = BRIDGE_DISABLED
  ? []
  : RAW_SETTINGS_PIN
    ? [RAW_SETTINGS_PIN]
    : [join(CONFIG_ROOT, "settings.json"), join(PAYLOAD_DIR, "settings.json")];
// Audit log: off by default (interactive TUIs must stay clean). OMP_BRIDGE_STDERR=1
// enables the stderr sink for journal capture under the sidecar unit; OMP_BRIDGE_LOG
// adds a file sink. stdout is left alone — in `omp -p` print mode it carries the answer.
const LOG_PREFIX = "lifeos-bridge";
const LOG_STDERR = process.env.OMP_BRIDGE_STDERR === "1";
const LOG_PATH = process.env.OMP_BRIDGE_LOG;
// The Stop-hook that carries voice, by registered command name. Voice lives in the stock chain
// (VoiceCompletion.hook.ts reads the transcript mirror this bridge dispatches); OMP_VOICE=0 keeps
// its per-launch meaning by dropping this hook from the session's Stop set. (2026-11-20)
const VOICE_HOOK = "VoiceCompletion.hook.ts";
// PromptProcessing and MicroIntegrity run lightweight classification / naming / integrity
// checks that belong on logical alias `tiny` (iGPU Vulkan0) with reasoning disabled,
// reserving `chat` (dGPU Strata) for synthesis hooks.
const PROMPT_PROCESSING_HOOK = "PromptProcessing.hook.ts";
const MICRO_INTEGRITY_HOOK = "MicroIntegrity.hook.ts";
const LIGHTWEIGHT_TINY_HOOKS = new Set([
  PROMPT_PROCESSING_HOOK,
  MICRO_INTEGRITY_HOOK,
  "PromptProcessing",
  "MicroIntegrity",
]);
const LIGHTWEIGHT_HOOK_MODEL = "tiny";
const LIGHTWEIGHT_TOOLS_MODEL_NAME = "llama.cpp/tiny";
const CALL_ID_RE = /^[A-Za-z0-9._:-]{1,128}$/;
const MAX_CALL_TITLE_LEN = 128;
const MAX_HOOK_NAME_LEN = 96;
const MAX_TOOL_FAILURE_ERROR_CHARS = 500;
const HOOK_SUFFIX_RE = /(?:\.hook)?\.(?:ts|tsx|js|mjs|cjs|sh|py)$/i;
const FAST_SCAN_REFUSAL_RE = /refused:\s*a\s+recursive\s+grep\s+or\s+a\s+find\s+that\s+walks\s+a\s+tree/i;
const FAST_SCAN_TOOL_HINT =
  "Use native grep(pattern=..., path=...) or glob(pattern=..., path=...) instead of recursive grep/find.";
// Fallback cap for hooks with no settings.json `timeout` field; registered hooks carry their own.
const HOOK_TIMEOUT_MS = 30_000;
// Claude Code gives every run a session id, and LifeOS hooks key their state files on it
// (STATE/isa-nudge/<id>.json, memory-inject/<id>.queue.json …). The shim exports
// OMP_SESSION_ID per child so headless runs are attributable; interactive omp sessions
// resolve their live omp session id from ctx.sessionManager.getSessionId() (isolating
// parallel terminals while keeping --resume continuity), falling back to "omp" only when
// neither is available.
const EXPLICIT_SESSION_ID = process.env.OMP_SESSION_ID?.trim() || "";

// In-session stats rows via pi.sendMessage (drawn + persisted in the transcript). The payload is
// flagged excludeFromContext:true — on runtimes with #19550 payload support (upstream tip ≥ 19.0.0)
// rows never enter model context; older runtimes ignore the field and the row lands in context.

type HookReg =
  | {
      type: "command";
      event: string;
      matcher: string;
      command: string;
      /** Per-hook wall-clock cap in ms, from the settings.json `timeout` field (seconds). */
      timeoutMs: number;
      /** Claude Code `async: true`: run non-blocking in the background without stalling the turn. */
      async?: boolean;
    }
  | {
      type: "http";
      event: string;
      matcher: string;
      url: string;
      /** Per-hook wall-clock cap in ms, from the settings.json `timeout` field (seconds). */
      timeoutMs: number;
      /** Claude Code `async: true`: run non-blocking in the background without stalling the turn. */
      async?: boolean;
    };

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1", "[::1]"]);
const PULSE_AUTH_TOKEN_REL = ["USER", "MEMORY", "STATE", "pulse-auth.token"] as const;
const POLICY_REFUSAL_PREFIX = "[policy-refusal]";
const POLICY_REFUSAL_PATTERNS: readonly RegExp[] = [
  /^\[policy-refusal\](?:\s|$)/i,
  /\buse the [a-z0-9_-]+ tool instead\b/i,
  /\b(?:bash|tool)Interceptor\b/i,
  /^(?:blocked|refused|permission denied) by (?:LifeOS|hook|policy|SecurityValidator|bashInterceptor|toolInterceptor|PreToolUse|user|principal)\b/i,
  /\bblocked by LifeOS hook\b/i,
  /\bpolicy[- ]refusal\b/i,
  /^denied by user\b/i,
  /^ask denied\b/i,
];

function isHookSkipped(reg: HookReg): boolean {
  const raw = process.env.OMP_BRIDGE_SKIP_HOOKS?.trim();
  if (!raw) return false;
  const skipped = new Set(
    raw
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean),
  );
  if (skipped.size === 0) return false;
  const rawName = hookName(reg);
  return skipped.has(rawName) || skipped.has(normalizeHookLabel(rawName));
}

export type ToolFailureKind = "policy_refusal" | "tool_error";

export interface ClassifiedToolFailure {
  error: string;
  failureKind: ToolFailureKind;
}

/** Scrub secrets/credentials and bound length before logging tool failure text. */
export function redactAndTruncateToolError(raw: string, maxChars = MAX_TOOL_FAILURE_ERROR_CHARS): string {
  const out = redactSecretText(raw);
  if (!out) return "";
  if (out.length <= maxChars) return out;
  if (maxChars <= 1) return "…";
  return `${out.slice(0, maxChars - 1).trimEnd()}…`;
}

/** Normalize omp v19.9.1 tool inputs for Claude Code hooks (preserving real `edit` `path`/`paths`). */
export function normalizeToolInputForHook(toolName: string, rawInput: unknown): Record<string, unknown> {
  if (!rawInput || typeof rawInput !== "object" || Array.isArray(rawInput)) return {};
  const rec = rawInput as Record<string, unknown>;
  const lowName = toolName.trim().toLowerCase();
  if (lowName === "edit") {
    const paths = extractToolPaths(rec);
    if (paths.length > 0) {
      const out: Record<string, unknown> = { ...rec };
      if (!Array.isArray(out.paths) || out.paths.length === 0) out.paths = paths;
      if (typeof out.path !== "string" || !out.path.trim()) out.path = paths[0];
      if (typeof out.file_path !== "string" || !out.file_path.trim()) out.file_path = paths[0];
      return out;
    }
  }
  return rec;
}

/** Validate an ASCII call/parent call ID (<= 128 chars, `^[A-Za-z0-9._:-]+$`). */
export function sanitizeCallId(raw: unknown): string | undefined {
  if (typeof raw !== "string") return undefined;
  const trimmed = raw.trim();
  if (!trimmed || !CALL_ID_RE.test(trimmed)) return undefined;
  return trimmed;
}

/** Sanitize a call title to printable ASCII (<= 128 chars). */
export function sanitizeCallTitle(raw: unknown): string | undefined {
  if (typeof raw !== "string") return undefined;
  const ascii = raw.replace(/[^\x20-\x7e]+/g, " ").replace(/\s+/g, " ").trim();
  if (!ascii) return undefined;
  return ascii.slice(0, MAX_CALL_TITLE_LEN);
}

/** Normalize a hook filename or URL leaf into a stable non-secret ASCII hook label. */
export function normalizeHookLabel(raw: string): string {
  const leaf = raw.trim().split("/").pop() ?? raw.trim();
  const stripped = leaf.replace(HOOK_SUFFIX_RE, "").trim();
  const safe = stripped.replace(/[^A-Za-z0-9._:-]+/g, "-").replace(/^-+|-+$/g, "");
  return (safe || "hook").slice(0, MAX_HOOK_NAME_LEN);
}

export interface TurnAttribution {
  parentCallId?: string;
  callTitle?: string;
}

/** Resolve active turn attribution from `MYPAI_TURN_CONTEXT_FILE` (RPC turns) or process env. */
export function resolveTurnAttribution(env: Record<string, string | undefined> = process.env): TurnAttribution {
  let parentCallId: string | undefined;
  let callTitle: string | undefined;

  const ctxFile = env.MYPAI_TURN_CONTEXT_FILE?.trim();
  if (ctxFile) {
    try {
      const parsed = JSON.parse(readFileSync(ctxFile, "utf8")) as Record<string, unknown>;
      if (parsed && typeof parsed === "object") {
        parentCallId = sanitizeCallId(parsed.parent_call_id);
        callTitle = sanitizeCallTitle(parsed.call_title);
      }
    } catch {
      /* fail open when context file is missing or mid-rotation */
    }
  }

  parentCallId ??= sanitizeCallId(env.MYPAI_PARENT_CALL_ID) ?? sanitizeCallId(env.MYPAI_CALL_ID);
  callTitle ??= sanitizeCallTitle(env.MYPAI_CALL_TITLE) ?? sanitizeCallTitle(env.MYPAI_SESSION_TITLE);
  return { parentCallId, callTitle };
}

/** Build sanitized hook subprocess env with parentage, hook source, and lightweight tiny routing. */
export function buildHookSubprocessEnv(
  reg: HookReg,
  baseEnv: Record<string, string | undefined> = process.env,
): Record<string, string | undefined> {
  const hookEnv: Record<string, string | undefined> = { ...baseEnv };
  delete hookEnv.LIFEOS_BRIDGE;
  delete hookEnv.LIFEOS_BRIDGE_EXTENSION;
  delete hookEnv.MYPAI_CALLER_TYPE;
  hookEnv.OMP_BRIDGE_DISABLE = "1";

  const rawHook = hookName(reg);
  const label = normalizeHookLabel(rawHook);
  const attr = resolveTurnAttribution(baseEnv);

  hookEnv.LIFEOS_HOOK_NAME = label;
  hookEnv.MYPAI_CALLER_TYPE = "hook";
  hookEnv.MYPAI_CALL_SOURCE = `hook:${label}`;
  hookEnv.MYPAI_CALLER_SOURCE = `hook:${label}`;
  if (attr.parentCallId) {
    hookEnv.MYPAI_PARENT_CALL_ID = attr.parentCallId;
  } else {
    delete hookEnv.MYPAI_PARENT_CALL_ID;
  }
  if (attr.callTitle) {
    hookEnv.MYPAI_CALL_TITLE = attr.callTitle;
  } else {
    delete hookEnv.MYPAI_CALL_TITLE;
  }

  if (LIGHTWEIGHT_TINY_HOOKS.has(rawHook) || LIGHTWEIGHT_TINY_HOOKS.has(label)) {
    hookEnv.LIFEOS_HOOK_MODEL = LIGHTWEIGHT_HOOK_MODEL;
    hookEnv.LIFEOS_TOOLS_MODEL_NAME = LIGHTWEIGHT_TOOLS_MODEL_NAME;
    hookEnv.LIFEOS_TOOLS_MODEL_EFFORT = "off";
  }
  if (rawHook === PROMPT_PROCESSING_HOOK || label === "PromptProcessing") {
    // Trim noisy follow-up inference on interactive turns unless caller explicitly opted in.
    if (!hookEnv.LIFEOS_FOLLOWUP_MODEL?.trim()) {
      hookEnv.LIFEOS_FOLLOWUP_MODEL = "off";
    }
  }
  return hookEnv;
}

/** Build sanitized loopback HTTP hook headers carrying hook parentage and identity. */
export function buildHttpHookHeaders(
  reg: Extract<HookReg, { type: "http" }>,
  baseEnv: Record<string, string | undefined> = process.env,
): Record<string, string> {
  const label = normalizeHookLabel(hookName(reg));
  const attr = resolveTurnAttribution(baseEnv);
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    "X-MyPAI-Hook-Name": label,
    "X-MyPAI-Caller-Type": "hook",
    "X-MyPAI-Call-Source": `hook:${label}`,
  };
  if (attr.parentCallId) {
    headers["X-MyPAI-Parent-Call-Id"] = attr.parentCallId;
  }
  if (attr.callTitle) {
    headers["X-MyPAI-Call-Title"] = attr.callTitle;
  }
  if (isPulseHookUrl(reg.url)) {
    const token = resolvePulseHttpAuthToken();
    if (token) {
      headers.Authorization = `Bearer ${token}`;
    }
  }
  return headers;
}

/** Classify a failed tool result as either a policy/interceptor refusal or a real tool error. */
export function classifyToolFailure(rawContent: string, wasPolicyBlocked: boolean): ClassifiedToolFailure {
  const trimmed = redactAndTruncateToolError(rawContent);
  const isPolicyRefusal = wasPolicyBlocked || POLICY_REFUSAL_PATTERNS.some((re) => re.test(trimmed));
  if (isPolicyRefusal) {
    const stripped = trimmed.replace(/^(?:\[policy-refusal\]\s*)+/i, "").trim();
    const detail = stripped || "blocked by policy";
    return {
      error: `${POLICY_REFUSAL_PREFIX} ${detail}`,
      failureKind: "policy_refusal",
    };
  }
  return {
    error: trimmed || "tool execution failed (no error detail)",
    failureKind: "tool_error",
  };
}

/** Resolve the local Pulse Bearer token from PULSE_AUTH_TOKEN or $LIFEOS_DIR/USER/MEMORY/STATE/pulse-auth.token. */
export function resolvePulseHttpAuthToken(): string | null {
  if ((process.env.PULSE_AUTH_DISABLED ?? "").trim() === "1") return null;
  const envToken = process.env.PULSE_AUTH_TOKEN?.trim();
  if (envToken) return envToken;
  const payloadDir = process.env.CLAUDE_PLUGIN_ROOT?.trim()
    ? join(process.env.CLAUDE_PLUGIN_ROOT.trim(), "LIFEOS")
    : process.env.CLAUDE_CONFIG_DIR?.trim()
      ? join(process.env.CLAUDE_CONFIG_DIR.trim(), "LIFEOS")
      : process.env.LIFEOS_DIR?.trim() || PAYLOAD_DIR;
  try {
    const token = readFileSync(join(payloadDir, ...PULSE_AUTH_TOKEN_REL), "utf8").trim();
    return token || null;
  } catch {
    return null;
  }
}

function isPulseHookUrl(rawUrl: string): boolean {
  if (!isAllowedLoopbackHookUrl(rawUrl)) return false;
  try {
    const parsed = new URL(rawUrl);
    const pulsePort = process.env.PULSE_PORT?.trim() || "31337";
    const effectivePort = parsed.port || (parsed.protocol === "http:" ? "80" : "");
    return effectivePort === pulsePort;
  } catch {
    return false;
  }
}

/** Strict loopback-only URL guard for `type: "http"` hooks (eliminates SSRF). */
export function isAllowedLoopbackHookUrl(rawUrl: string): boolean {
  try {
    const parsed = new URL(rawUrl);
    if (parsed.protocol !== "http:") return false;
    if (parsed.username || parsed.password) return false;
    return LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase());
  } catch {
    return false;
  }
}

interface HookResult {
  ok: boolean;
  out: string;
  err: string;
  ms: number;
  /** The hook process's exit code, null on timeout. Claude Code reads non-zero as failure —
   *  `ok` used to be "not a timeout", so every failing hook logged success (2026-11-11). */
  exit: number | null;
}

interface HookOutput {
  decision?: string;
  reason?: string;
  context?: string;
  block?: boolean;
  stopDecision?: "block";
  stopReason?: string;
  cont?: boolean;
  catches?: number;
}

/** omp tool name → Claude Code tool name (known map; unknown pass through). */
const TOOL_UP: Record<string, string> = {
  bash: "Bash", read: "Read", write: "Write", edit: "Edit", glob: "Glob",
  grep: "Grep", task: "Task", todo: "Todo", ask: "AskUserQuestion",
  fetch: "WebFetch", web_search: "WebSearch", hub: "Hub", eval: "Eval", lsp: "Lsp",
  debug: "Debug", browser: "Browser", inspect_image: "InspectImage",
};

function log(line: Record<string, unknown>): void {
  const json = JSON.stringify({ ts: new Date().toISOString(), ...line });
  if (LOG_STDERR) {
    try {
      process.stderr.write(`${LOG_PREFIX} ${json}\n`);
    } catch { /* never crash on logging */ }
  }
  if (LOG_PATH) {
    try {
      appendFileSync(LOG_PATH, json + "\n");
    } catch { /* never crash on logging */ }
  }
}

function expand(s: string): string {
  return s.replaceAll("$HOME", HOME).replaceAll("${HOME}", HOME);
}

/** Claude Code matcher: `*` wildcard + `|` alternation (e.g. "Bash|Write|Edit|MultiEdit", "mcp__.*"). */
function matcherToRegex(matcher: string): RegExp {
  if (!matcher || matcher === "*") return /^.*$/;
  const parts = matcher.split("|").map((p) => p.trim()).filter(Boolean);
  const body = parts
    .map((p) => p.split("*").map((seg) => seg.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join(".*"))
    .join("|");
  return new RegExp(`^(?:${body})$`);
}

function hookName(reg: HookReg): string {
  if (reg.type === "command") {
    return reg.command.split("/").pop() ?? reg.command;
  }
  try {
    const seg = new URL(reg.url).pathname.split("/").filter(Boolean).pop();
    return seg || reg.url;
  } catch {
    return reg.url;
  }
}

/** Load the hook registry from the first settings file that carries a `hooks` map. */
let registrySource = "";
function parseRegistry(raw: unknown): HookReg[] {
  if (!raw || typeof raw !== "object" || !("hooks" in raw)) return [];
  const hooksMap = raw.hooks;
  if (!hooksMap || typeof hooksMap !== "object") return [];
  const out: HookReg[] = [];
  for (const [ev, entries] of Object.entries(hooksMap)) {
    if (!Array.isArray(entries)) continue;
    for (const entry of entries) {
      if (!entry || typeof entry !== "object") continue;
      // v8 writes `"matcher": ""` for non-tool events; Claude Code treats an empty
      // matcher as match-all. Normalize it to "*" so forEvent() sees these registrations
      // (empty matcher silently dropped every SessionStart/UserPromptSubmit/Stop hook).
      const rawMatcher = "matcher" in entry && typeof entry.matcher === "string" ? entry.matcher.trim() : "";
      const matcher = rawMatcher === "" ? "*" : rawMatcher;
      if (!("hooks" in entry) || !Array.isArray(entry.hooks)) continue;
      for (const hk of entry.hooks) {
        if (!hk || typeof hk !== "object" || !("type" in hk)) continue;
        // Claude Code honors a per-hook `timeout` (seconds); MicroIntegrity runs 180, MemoryIndexRefresh 60.
        // The bridge capped everything at HOOK_TIMEOUT_MS, so long-but-legal hooks died with err:"timeout".
        const timeoutS = "timeout" in hk && typeof hk.timeout === "number" && hk.timeout > 0 ? hk.timeout : null;
        const timeoutMs = (timeoutS ?? HOOK_TIMEOUT_MS / 1000) * 1000;
        const isAsync = "async" in hk && hk.async === true;
        if (hk.type === "command") {
          if (!("command" in hk) || typeof hk.command !== "string" || !hk.command) continue;
          out.push({
            type: "command",
            event: ev,
            matcher,
            command: expand(hk.command),
            timeoutMs,
            ...(isAsync ? { async: true } : {}),
          });
        } else if (hk.type === "http") {
          const rawUrl = "url" in hk && typeof hk.url === "string" ? hk.url.trim() : "";
          if (!rawUrl || !isAllowedLoopbackHookUrl(rawUrl)) {
            log({
              event: "http_hook_rejected",
              level: "warn",
              cc: ev,
              matcher,
              url: rawUrl || null,
              reason: "non_loopback_or_invalid_url",
            });
            continue;
          }
          out.push({
            type: "http",
            event: ev,
            matcher,
            url: rawUrl,
            timeoutMs,
            ...(isAsync ? { async: true } : {}),
          });
        }
      }
    }
  }
  return out;
}

function loadRegistry(): HookReg[] {
  for (const path of SETTINGS_CANDIDATES) {
    try {
      if (!existsSync(path)) continue;
      const regs = parseRegistry(JSON.parse(readFileSync(path, "utf8")));
      if (regs.length > 0) {
        registrySource = path;
        return regs;
      }
    } catch (e) {
      log({ err: "registry_load_failed", detail: String(e), path });
    }
  }
  log({ err: "registry_not_found", candidates: SETTINGS_CANDIDATES });
  return [];
}

const registry: HookReg[] = loadRegistry();

/** Run one loopback-only HTTP hook: POST CC JSON payload, fail open on non-2xx/timeout/unreachable. */
async function runHttpHook(reg: Extract<HookReg, { type: "http" }>, payload: Record<string, unknown>): Promise<HookResult> {
  const t0 = Date.now();
  if (!isAllowedLoopbackHookUrl(reg.url)) {
    return { ok: false, out: "", err: "rejected non-loopback url", ms: 0, exit: null };
  }
  const headers = buildHttpHookHeaders(reg);
  try {
    const resp = await fetch(reg.url, {
      method: "POST",
      headers,
      body: JSON.stringify(payload),
      redirect: "manual",
      signal: AbortSignal.timeout(reg.timeoutMs),
    });
    if (!resp.ok) {
      return { ok: false, out: "", err: `http ${resp.status}`, ms: Date.now() - t0, exit: null };
    }
    const out = await resp.text();
    return { ok: true, out, err: "", ms: Date.now() - t0, exit: 0 };
  } catch (e) {
    const isTimeout = e instanceof Error && (e.name === "TimeoutError" || e.name === "AbortError");
    return {
      ok: false,
      out: "",
      err: isTimeout ? "timeout" : String(e).slice(0, 300),
      ms: Date.now() - t0,
      exit: null,
    };
  }
}

/** Run one hook: `sh -c <command>` (stdin JSON) or loopback-only HTTP POST with the CC JSON payload. */
async function runHook(reg: HookReg, payload: Record<string, unknown>): Promise<HookResult> {
  if (reg.type === "http") return runHttpHook(reg, payload);
  const t0 = Date.now();
  try {
    const hookEnv = buildHookSubprocessEnv(reg);
    const proc = Bun.spawn(["sh", "-c", reg.command], {
      cwd: CONFIG_ROOT,
      env: hookEnv,
      stdin: "pipe",
      stdout: "pipe",
      stderr: "pipe",
    });
    proc.stdin.write(JSON.stringify(payload));
    proc.stdin.end();
    const outP = new Response(proc.stdout).text();
    const errP = new Response(proc.stderr).text();
    const exited = await Promise.race([proc.exited, Bun.sleep(reg.timeoutMs).then(() => "timeout" as const)]);
    let out = "";
    let err = "";
    if (exited === "timeout") {
      try {
        proc.kill("SIGKILL");
      } catch { /* already exited */ }
      [out, err] = await Promise.race([
        Promise.all([outP, errP]).catch(() => ["", ""] as [string, string]),
        Bun.sleep(250).then(() => ["", ""] as [string, string]),
      ]);
    } else {
      [out, err] = await Promise.all([outP, errP]);
    }
    // Claude Code's contract: a non-zero exit is a failed hook (exit 2 blocks). `ok` reported
    // success for any process that exited at all, so a stop hook crashing on a missing file
    // logged ok:true and StopFailure never fired. (2026-11-11)
    const code = typeof exited === "number" ? exited : null;
    return {
      ok: code === 0,
      out,
      err: code === null ? "timeout" : code !== 0 && !err.trim() ? `exit ${code}` : err.slice(0, 300),
      ms: Date.now() - t0,
      exit: code,
    };
  } catch (e) {
    return { ok: false, out: "", err: String(e).slice(0, 300), ms: Date.now() - t0, exit: null };
  }
}

function extractHookOutput(parsed: unknown): HookOutput | null {
  if (!parsed || typeof parsed !== "object") return null;
  const top = parsed as Record<string, unknown>;
  const maybe = "hookSpecificOutput" in parsed ? parsed.hookSpecificOutput : parsed;
  if (!maybe || typeof maybe !== "object") return null;
  const out = maybe as Record<string, unknown>;
  const context = "additionalContext" in out && typeof out.additionalContext === "string" ? out.additionalContext : undefined;
  const rawCatches =
    typeof out.catches === "number" && Number.isFinite(out.catches) && out.catches >= 0
      ? Math.floor(out.catches)
      : typeof top.catches === "number" && Number.isFinite(top.catches) && top.catches >= 0
        ? Math.floor(top.catches)
        : undefined;
  return {
    decision: "permissionDecision" in out && typeof out.permissionDecision === "string" ? out.permissionDecision : undefined,
    reason: "permissionDecisionReason" in out && typeof out.permissionDecisionReason === "string" ? out.permissionDecisionReason : undefined,
    context,
    block: "shouldBlockFurtherMessages" in out && out.shouldBlockFurtherMessages === true,
    stopDecision: "decision" in out && out.decision === "block" ? "block" : undefined,
    stopReason: "reason" in out && typeof out.reason === "string" ? out.reason : undefined,
    cont: "continue" in out && out.continue === true,
    ...(rawCatches !== undefined ? { catches: rawCatches } : {}),
  };
}

/**
 * Derive a structured non-negative catch counter for hook ROI telemetry.
 *
 * Honors explicit `catches` JSON output first, then counts policy denials/blocks,
 * MemoryReviewFire applied/promoted memory writes, and PromptProcessing
 * title/correction/context injections so ROI distinguishes productive hooks from no-ops.
 */
export function extractHookCatchCount(hookLabel: string, parsed: HookOutput, rawStdout: string): number {
  if (typeof parsed.catches === "number" && Number.isFinite(parsed.catches) && parsed.catches >= 0) {
    return Math.floor(parsed.catches);
  }
  if (parsed.decision === "deny" || parsed.stopDecision === "block" || parsed.block) {
    return 1;
  }
  const norm = normalizeHookLabel(hookLabel);
  if (norm === "MemoryReviewFire" || norm === "MemoryReviewer") {
    for (const line of rawStdout.split("\n").reverse()) {
      const t = line.trim();
      if (!t.startsWith("{")) continue;
      try {
        const obj = JSON.parse(t) as Record<string, unknown>;
        if (typeof obj.catches === "number" && obj.catches >= 0) return Math.floor(obj.catches);
        const applied = obj.applied as Record<string, unknown> | undefined;
        if (applied && typeof applied === "object") {
          const sum = ["added", "updated", "promoted", "removed", "consolidated"]
            .map((k) => (typeof applied[k] === "number" && applied[k] > 0 ? Math.floor(applied[k] as number) : 0))
            .reduce((a, b) => a + b, 0);
          if (sum > 0) return sum;
        }
        if (typeof obj.fired === "boolean" && obj.fired) return 1;
      } catch {
        /* ignore non-JSON lines */
      }
    }
    return 0;
  }
  if (norm === "PromptProcessing") {
    if (parsed.context && parsed.context.trim().length > 0) return 1;
    for (const line of rawStdout.split("\n").reverse()) {
      const t = line.trim();
      if (!t.startsWith("{")) continue;
      try {
        const obj = JSON.parse(t) as Record<string, unknown>;
        if (typeof obj.catches === "number" && obj.catches >= 0) return Math.floor(obj.catches);
        if (obj.named === true || obj.corrected === true || obj.title_updated === true) return 1;
      } catch {
        /* ignore non-JSON lines */
      }
    }
    return 0;
  }
  return 0;
}

/** Parse CC hook output (command stdout or HTTP 2xx JSON body) → { permissionDecision, reason, additionalContext, block }. */
function parseOutput(raw: string): HookOutput {
  const trimmed = raw.trim();
  if (trimmed.startsWith("{") && trimmed.endsWith("}")) {
    try {
      const extracted = extractHookOutput(JSON.parse(trimmed));
      if (extracted) return extracted;
    } catch { /* fall through to line scan */ }
  }
  for (const line of raw.split("\n").reverse()) {
    const t = line.trim();
    if (!t.startsWith("{")) continue;
    try {
      const extracted = extractHookOutput(JSON.parse(t));
      if (extracted) return extracted;
    } catch { /* keep scanning */ }
  }
  return {};
}

interface ToolCallInfo {
  name: string;
  input: unknown;
  toolCallId: string;
  parentToolCallId?: string;
  planFilePath?: string;
}

function readToolCall(v: unknown): ToolCallInfo | null {
  if (!v || typeof v !== "object") return null;
  const rec = v as Record<string, unknown>;
  const name = rec.toolName;
  if (typeof name !== "string") return null;
  const inputRec = rec.input && typeof rec.input === "object" ? (rec.input as Record<string, unknown>) : undefined;
  const parentToolCallId =
    typeof rec.parentToolCallId === "string" && rec.parentToolCallId.trim()
      ? rec.parentToolCallId.trim()
      : undefined;
  const planFilePath =
    (typeof rec.planFilePath === "string" && rec.planFilePath.trim() ? rec.planFilePath.trim() : undefined) ??
    (typeof inputRec?.planFilePath === "string" && inputRec.planFilePath.trim()
      ? inputRec.planFilePath.trim()
      : undefined);
  return {
    name,
    input: "input" in v ? v.input : undefined,
    toolCallId: typeof rec.toolCallId === "string" ? rec.toolCallId : "",
    parentToolCallId,
    planFilePath,
  };
}

interface ToolResultInfo {
  name: string;
  input: unknown;
  toolCallId: string;
  isError: boolean;
  content: string;
}

function extractTextFromContent(raw: unknown): string {
  if (Array.isArray(raw)) {
    return raw
      .map((c: unknown) => {
        if (typeof c === "string") return c;
        if (c && typeof c === "object" && "text" in c && typeof (c as Record<string, unknown>).text === "string") {
          return (c as Record<string, unknown>).text as string;
        }
        return JSON.stringify(c);
      })
      .filter((s) => s.length > 0)
      .join("\n");
  }
  if (typeof raw === "string") return raw;
  if (raw == null) return "";
  if (typeof raw === "object") {
    const rec = raw as Record<string, unknown>;
    if (typeof rec.text === "string") return rec.text;
    if (typeof rec.message === "string") return rec.message;
  }
  return JSON.stringify(raw);
}

const GENERIC_ERROR_SENTINELS = new Set(["unknown error", "error", "tool failed", "failed"]);

/** Extract the real tool error message/code from an omp `tool_result` event before fallback. */
export function extractToolFailureDetail(v: unknown, contentText: string): string {
  const base = contentText.trim();
  const baseIsGeneric = !base || GENERIC_ERROR_SENTINELS.has(base.toLowerCase());
  if (!v || typeof v !== "object") return redactAndTruncateToolError(base);

  const rec = v as Record<string, unknown>;
  const candidates: string[] = [];
  let exitCode: number | null = null;
  let errorCode: string | null = null;

  const inspectObj = (obj: unknown): void => {
    if (!obj || typeof obj !== "object") return;
    const m = obj as Record<string, unknown>;
    if (exitCode === null && typeof m.exitCode === "number" && Number.isFinite(m.exitCode)) {
      exitCode = m.exitCode;
    } else if (exitCode === null && typeof m.exit_code === "number" && Number.isFinite(m.exit_code)) {
      exitCode = m.exit_code;
    }
    if (!errorCode && typeof m.code === "string" && m.code.trim()) {
      errorCode = m.code.trim();
    }
    if (typeof m.error === "string" && m.error.trim()) {
      candidates.push(m.error.trim());
    } else if (m.error && typeof m.error === "object") {
      const eObj = m.error as Record<string, unknown>;
      if (!errorCode && typeof eObj.code === "string" && eObj.code.trim()) {
        errorCode = eObj.code.trim();
      }
      if (typeof eObj.message === "string" && eObj.message.trim()) {
        candidates.push(eObj.message.trim());
      }
    }
    for (const key of ["errorMessage", "error_message", "stderr", "reason", "message", "output", "stdout"]) {
      const val = m[key];
      if (typeof val === "string" && val.trim()) {
        candidates.push(val.trim());
      }
    }
    if ("content" in m && m.content !== undefined) {
      const nested = extractTextFromContent(m.content).trim();
      if (nested) candidates.push(nested);
    }
  };

  if (!baseIsGeneric) {
    candidates.push(base);
  }
  inspectObj(rec);
  inspectObj(rec.details);
  inspectObj(rec.result);

  let chosen =
    candidates.find((c) => c && !GENERIC_ERROR_SENTINELS.has(c.toLowerCase())) ??
    (base || candidates[0] || "");

  if (errorCode && chosen && !chosen.includes(errorCode)) {
    chosen = `${errorCode}: ${chosen}`;
  } else if (errorCode && !chosen) {
    chosen = errorCode;
  }
  if (exitCode !== null && exitCode !== 0) {
    if (!chosen) {
      chosen = `exit code ${exitCode}`;
    } else if (!new RegExp(`\\bexit(?:\\s+code)?\\s*[:=]?\\s*${exitCode}\\b`, "i").test(chosen)) {
      chosen = `exit ${exitCode}: ${chosen}`;
    }
  }
  return redactAndTruncateToolError(chosen);
}

function readToolResult(v: unknown): ToolResultInfo | null {
  if (!v || typeof v !== "object") return null;
  const name = "tool_name" in v && typeof v.tool_name === "string"
    ? v.tool_name
    : "toolName" in v && typeof v.toolName === "string" ? v.toolName : "";
  const isErr = "isError" in v ? v.isError === true : false;
  const contentRaw = "content" in v ? v.content : undefined;
  const contentText = extractTextFromContent(contentRaw);
  return {
    name,
    input: "input" in v ? v.input : undefined,
    toolCallId: "toolCallId" in v && typeof v.toolCallId === "string" ? v.toolCallId : "",
    isError: isErr,
    content: contentText,
  };
}

interface CtxWithUI {
  ui?: { confirm?: (title: string, message: string) => Promise<boolean> };
}

function readCtxUI(v: unknown): CtxWithUI | null {
  return v && typeof v === "object" ? (v as CtxWithUI) : null;
}

// ── transcript mirror ───────────────────────────────────────────────────────
/**
 * Claude Code hands every hook a `transcript_path` — the session's JSONL in CC format.
 * omp has no such file, and its own session JSONL is a different entry model (toolCall
 * blocks inside assistant messages; toolResult entries as siblings). The Stop gates
 * (StopGates → IsaDeployMarkerGate, ISAFoldGate, DeployRegistrationGate) judge deploy
 * and edit evidence from that transcript: with an empty path every one of them fails
 * open, and Vigil fills with "failed open" events.
 *
 * This converts the live branch (`ctx.sessionManager.getBranch()`) into CC-format JSONL
 * under tmpdir and hands its path to Stop/SessionEnd dispatches. The mapping follows
 * the reader contract in hooks/lib (ISAFoldGate.transcriptToolCalls): toolCall →
 * tool_use block on an assistant line; toolResult → user line with a tool_result
 * block; entry-level ISO timestamps (`entryMs` parses `e.timestamp`).
 *
 * Best-effort: returns "" on any failure and the dispatch proceeds as before.
 */
interface BridgeSessionManager {
  getSessionId?: () => string;
  getBranch?: () => unknown[];
}

export function branchToTranscriptLines(branch: unknown[], cwd: string): string[] {
  const lines: string[] = [];
  for (const raw of branch) {
    if (!raw || typeof raw !== "object") continue;
    const e = raw as Record<string, any>;
    if (e.type !== "message" || !e.message || typeof e.message !== "object") continue;
    const role = e.message.role;
    // The entry carries the ISO timestamp the readers parse; fall back to the message's ms.
    const ts = typeof e.timestamp === "string" ? e.timestamp
      : typeof e.message.timestamp === "number" ? new Date(e.message.timestamp).toISOString() : null;
    if (role === "assistant" && Array.isArray(e.message.content)) {
      // toolCall is a content-block type: rename to CC's tool_use, keep id/arguments, and
      // map the tool name through TOOL_UP — the gate readers match on Claude tool names.
      const content = e.message.content.map((b: Record<string, any>) =>
        b && b.type === "toolCall"
          ? { type: "tool_use", id: b.id, name: TOOL_UP[b.name] ?? b.name, input: b.arguments && typeof b.arguments === "object" ? b.arguments : {} }
          : b);
      lines.push(JSON.stringify({ type: "assistant", timestamp: ts, cwd, message: { role: "assistant", content } }));
    } else if (role === "user") {
      const content = e.message.content;
      if (typeof content !== "string" && !Array.isArray(content)) continue;
      lines.push(JSON.stringify({ type: "user", timestamp: ts, cwd, message: { role: "user", content } }));
    } else if (role === "toolResult") {
      // Claude carries results on user entries; the reader pairs them by tool_use_id.
      const id = typeof e.message.toolCallId === "string" ? e.message.toolCallId : "";
      if (!id) continue;
      const content = Array.isArray(e.message.content) ? e.message.content
        : typeof e.message.content === "string" ? e.message.content : [];
      lines.push(JSON.stringify({
        type: "user", timestamp: ts, cwd,
        message: { role: "user", content: [{ type: "tool_result", tool_use_id: id, content, is_error: e.message.isError === true }] },
      }));
    }
    // developer / bashExecution / compaction / custom entries have no CC transcript
    // counterpart the readers consume; they are skipped.
  }
  return lines;
}

interface MirrorState {
  file: string | null;
  branchLen: number;
}

const TRANSCRIPT_DIR = process.env.OMP_BRIDGE_TRANSCRIPT_DIR?.trim() || join(CONFIG_ROOT, "lifeos-bridge-transcripts");

function unlinkTranscriptMirror(state: MirrorState): void {
  const file = state.file;
  state.file = null;
  state.branchLen = 0;
  if (!file) return;
  try {
    if (existsSync(file)) unlinkSync(file);
  } catch {
    /* best-effort cleanup */
  }
}

function syncTranscriptMirror(ctx: unknown, state: MirrorState, fallbackSid?: string): string {
  try {
    const sm = (ctx as { sessionManager?: BridgeSessionManager } | null | undefined)?.sessionManager;
    if (!sm || typeof sm.getBranch !== "function") return state.file ?? "";
    const branch = sm.getBranch();
    const dir = TRANSCRIPT_DIR;
    mkdirSync(dir, { recursive: true });
    const sid = (typeof sm.getSessionId === "function" ? String(sm.getSessionId() || "") : "") || fallbackSid || "session";
    const file = join(dir, `${sid.replace(/[^A-Za-z0-9._-]/g, "_")}.jsonl`);

    if (state.file === file && branch.length >= state.branchLen && existsSync(file)) {
      if (branch.length === state.branchLen) return file;
      const delta = branchToTranscriptLines(branch.slice(state.branchLen), process.cwd());
      if (delta.length > 0) appendFileSync(file, delta.join("\n") + "\n", "utf8");
      state.branchLen = branch.length;
      return file;
    }

    const lines = branchToTranscriptLines(branch, process.cwd());
    writeFileSync(file, lines.length ? lines.join("\n") + "\n" : "");
    state.file = file;
    state.branchLen = branch.length;
    return file;
  } catch {
    return state.file ?? "";
  }
}

function forEvent(event: string): HookReg[] {
  // "*" and ".*" are both match-all; an empty matcher is normalized to "*" at parse time.
  return registry.filter(
    (r) => r.event === event && (r.matcher === "*" || r.matcher === ".*") && !isHookSkipped(r),
  );
}

function forTool(event: string, ccName: string): HookReg[] {
  return registry.filter(
    (r) => r.event === event && matcherToRegex(r.matcher).test(ccName) && !isHookSkipped(r),
  );
}

function toolCcName(name: string): string {
  return TOOL_UP[name] ?? name;
}

let pendingContext: string[] = [];

interface Dispatched { reg: HookReg; res: HookResult; parsed: HookOutput }

/** Run every hook registered for one event concurrently — Claude Code's dispatch semantics.
 *  The per-event serial loop made each caller pay the SUM of its hooks' latencies: one prompt
 *  queued 11 UserPromptSubmit children back-to-back (PromptProcessing's naming inference alone
 *  measures 9-12s on a loaded router), and turn_end serialized 12 Stop hooks, multiplied by the
 *  per-subagent session fan-out. Logs land in registration order as calls complete; queued
 *  additionalContext is drained in registration order after all calls finish. */
async function dispatch(cc: string, regs: HookReg[], payload: Record<string, unknown>, extra?: Record<string, unknown>): Promise<Dispatched[]> {
  // Honor Claude Code's `async: true` flag on non-shutdown events so slow background hooks
  // (e.g. PromptProcessing, SatisfactionCapture, TurnRecord) never stall interactive turns
  // past omp's 30 s extension handler timeout.
  const syncRegs: HookReg[] = [];
  const asyncRegs: HookReg[] = [];
  for (const reg of regs) {
    if (reg.async && cc !== "SessionEnd") {
      asyncRegs.push(reg);
    } else {
      syncRegs.push(reg);
    }
  }

  for (const reg of asyncRegs) {
    void runHook(reg, payload)
      .then((res) => {
        const parsed = parseOutput(res.out);
        const catches = extractHookCatchCount(hookName(reg), parsed, res.out);
        log({ hook: hookName(reg), transport: reg.type, async: true, cc, ...extra, ok: res.ok, ms: res.ms, err: res.err || null, decision: parsed.decision ?? null, catches, context: !!parsed.context });
        if (parsed.context) pendingContext.push(parsed.context);
      })
      .catch((err) => {
        log({ hook: hookName(reg), transport: reg.type, async: true, cc, ...extra, ok: false, err: String(err) });
      });
  }

  const out = await Promise.all(syncRegs.map(async (reg): Promise<Dispatched> => {
    const res = await runHook(reg, payload);
    const parsed = parseOutput(res.out);
    const catches = extractHookCatchCount(hookName(reg), parsed, res.out);
    log({ hook: hookName(reg), transport: reg.type, cc, ...extra, ok: res.ok, ms: res.ms, err: res.err || null, decision: parsed.decision ?? null, catches, context: !!parsed.context });
    return { reg, res, parsed };
  }));
  for (const d of out) if (d.parsed.context) pendingContext.push(d.parsed.context);
  return out;
}

// Last dispatched UserPromptSubmit text, so omp's per-turn re-emission of the same user
// message fires Claude Code's contract once per submission, not once per model call.
let lastUserPrompt = "";

// Per-prompt counters for the in-session stats row; reset on every flush (agent_end).
let turnSeq = 0;
let tTools = 0, tBlocked = 0, tCtxChars = 0, tVoice = "-";

/** Extracts plain text from any AgentMessage content shape (string, or blocks with .text).
 *  Role-agnostic: the assistant voice line and a submitted user prompt read the same way. */
function messageText(msg: unknown): string {
  if (!msg || typeof msg !== "object") return "";
  if (!("content" in msg)) return "";
  const content = msg.content;
  if (Array.isArray(content)) {
    return content
      .filter((c: unknown): c is { text?: string } => !!c && typeof c === "object" && "text" in c)
      .map((c) => c.text ?? "")
      .join("\n");
  }
  return typeof content === "string" ? content : "";
}

export default function lifeosBridge(pi: ExtensionAPI): void {
  if (BRIDGE_DISABLED) {
    log({
      event: "bridge_disabled",
      reason: BRIDGE_DISABLE_ENV
        ? `OMP_BRIDGE_DISABLE=${process.env.OMP_BRIDGE_DISABLE}`
        : `OMP_BRIDGE_SETTINGS=${RAW_SETTINGS_PIN}`,
    });
    return;
  }
  log({ event: "bridge_init", hooks: registry.length, settings: registrySource || null, configRoot: CONFIG_ROOT });

  // One compact stats row per turn + a registry-load row. The excludeFromContext flag is honored
  // by runtimes with #19550 payload support (upstream tip ≥ 19.0.0); older ones ignore it and the
  // row enters context. Never throws into a hook path.
  type SendPayload = Parameters<typeof pi.sendMessage>[0];
  const sendRow = (text: string, details?: Record<string, unknown>): void => {
    if (typeof pi.sendMessage !== "function") return;
    try {
      pi.sendMessage({
        customType: "lifeos-bridge-stats",
        content: text,
        display: true,
        details: details ?? { text },
        excludeFromContext: true,
      } as SendPayload);
    } catch { /* stats rows must never break a session */ }
  };
  const flushTurnRow = (): void => {
    turnSeq += 1;
    sendRow(
      `lifeos-bridge · turn ${turnSeq} · tools=${tTools} blocked=${tBlocked} ctx=+${tCtxChars}c voice=${tVoice}`,
      { turn: turnSeq, tools: tTools, blocked: tBlocked, ctxChars: tCtxChars, voice: tVoice },
    );
    tTools = 0; tBlocked = 0; tCtxChars = 0; tVoice = "-";
  };

  // Transcript visibility for stats rows. The default frame is noisy, so the bridge draws its own
  // single line and hides it by default: rows stay in the transcript data (and the audit log),
  // `/bridge-stats` toggles drawing, `OMP_BRIDGE_STATS=1` starts shown. A renderer returning a
  // zero-line component draws nothing; returning undefined would fall back to the framed box.
  let statsVisible = process.env.OMP_BRIDGE_STATS === "1";
  if (typeof pi.registerMessageRenderer === "function") {
    pi.registerMessageRenderer("lifeos-bridge-stats", (message: unknown) => ({
      render: (width: number): string[] => {
        if (!statsVisible) return [];
        const content = message && typeof message === "object" && "content" in message ? String(message.content) : "";
        const text = content.trim();
        return [text.length > width ? `${text.slice(0, Math.max(0, width - 1))}…` : text];
      },
    }));
  }
  if (typeof pi.registerCommand === "function") {
    pi.registerCommand("bridge-stats", {
      description: "Show or hide lifeos-bridge stats rows in the transcript (/bridge-stats on|off)",
      handler: async (args: string, ctx) => {
        const a = args.trim().toLowerCase();
        if (a === "on" || a === "show" || a === "1") statsVisible = true;
        else if (a === "off" || a === "hide" || a === "0") statsVisible = false;
        else statsVisible = !statsVisible;
        ctx.ui.notify(`lifeos-bridge stats rows: ${statsVisible ? "shown" : "hidden"} (transcript data and audit log unaffected)`, "info");
      },
    });
  }

  // Event-driven SessionTree reaper (zero steady-state polling): runs on session_start,
  // turn_end, session_switch, and session_shutdown with single-flight serialization so
  // orphaned work processes are reaped cleanly without a 120s setInterval loop.
  const SESSION_TREE_CLI = join(process.env.LIFEOS_DIR || join(homedir(), ".claude", "LIFEOS"), "TOOLS", "SessionTree.ts");

  interface JobItem { type?: string; status?: string; agentId?: string; ownerId?: string; command?: string; endTime?: number }
  let lastCtx: unknown = null;
  let sweepSid = "";
  let sweepInFlight: Promise<void> | null = null;
  const captureCtx = (ctx: unknown): void => { if (ctx && typeof ctx === "object") lastCtx = ctx; };

  const readSessionId = (ctx: unknown): string | undefined => {
    if (!ctx || typeof ctx !== "object" || !("sessionManager" in ctx)) return undefined;
    const sm = ctx.sessionManager;
    if (!sm || typeof sm !== "object" || !("getSessionId" in sm) || typeof sm.getSessionId !== "function") return undefined;
    try { return (sm.getSessionId as () => string)(); } catch { return undefined; }
  };

  const captureSweepSid = (ctx: unknown): void => {
    captureCtx(ctx);
    const sid = readSessionId(ctx);
    if (typeof sid === "string" && /^[A-Za-z0-9_-]+$/.test(sid)) {
      sweepSid = sid;
    }
  };

  async function sweepSessionTree(ctx?: unknown): Promise<void> {
    if (ctx) captureSweepSid(ctx);
    if (!sweepSid || !existsSync(SESSION_TREE_CLI)) return;
    if (sweepInFlight) return sweepInFlight;
    const activeSid = sweepSid;
    const run = (async () => {
      try {
        const getter = ((ctx ?? lastCtx) as { getAsyncJobSnapshot?: () => { running?: JobItem[]; recent?: JobItem[] } } | null)?.getAsyncJobSnapshot;
        const snap = typeof getter === "function" ? getter() : null;
        const jobs = [...(snap?.running ?? []), ...(snap?.recent ?? [])];
        const agents = jobs.filter((j) => j.agentId).map((j) => ({ id: String(j.agentId), status: String(j.status ?? ""), stopMs: typeof j.endTime === "number" ? j.endTime : undefined }));
        const commands = jobs.filter((j) => j.type === "bash" && j.command && j.ownerId && j.ownerId !== "Main").map((j) => ({ agentId: String(j.ownerId), command: String(j.command) }));
        const proc = Bun.spawn(["bun", SESSION_TREE_CLI, "snapshot"], { stdin: "pipe", stdout: "ignore", stderr: "ignore" });
        proc.stdin.write(JSON.stringify({ session_id: activeSid, agents, commands, apply: true }));
        proc.stdin.end();
        await proc.exited;
      } catch (e) { log({ event: "session_tree_sweep_failed", error: String(e) }); }
    })();
    sweepInFlight = run.finally(() => {
      if (sweepInFlight === run) sweepInFlight = null;
    });
    return sweepInFlight;
  }

  let liveSessionId = "";
  const resolveSessionId = (ctx?: unknown): string => {
    const candidate = readSessionId(ctx) ?? readSessionId(lastCtx);
    if (typeof candidate === "string" && /^[A-Za-z0-9._-]+$/.test(candidate)) {
      liveSessionId = candidate;
    }
    return EXPLICIT_SESSION_ID || liveSessionId || "omp";
  };
  const mirrorState: MirrorState = { file: null, branchLen: 0 };
  const MAX_BLOCKED_TOOL_IDS = 512;
  const policyBlockedToolCallIds = new Set<string>();
  const seenToolCallInputFingerprints = new Map<string, string>();
  const recordToolCallFingerprint = (toolCallId: string, normalizedInput: Record<string, unknown>): void => {
    if (!toolCallId) return;
    if (seenToolCallInputFingerprints.size >= MAX_BLOCKED_TOOL_IDS) {
      const oldest = seenToolCallInputFingerprints.keys().next().value;
      if (oldest !== undefined) seenToolCallInputFingerprints.delete(oldest);
    }
    try {
      seenToolCallInputFingerprints.set(toolCallId, JSON.stringify(normalizedInput));
    } catch {
      seenToolCallInputFingerprints.set(toolCallId, "");
    }
  };
  const markPolicyBlocked = (toolCallId: string): void => {
    if (!toolCallId || policyBlockedToolCallIds.has(toolCallId)) return;
    if (policyBlockedToolCallIds.size >= MAX_BLOCKED_TOOL_IDS) {
      const oldest = policyBlockedToolCallIds.values().next().value;
      if (oldest !== undefined) policyBlockedToolCallIds.delete(oldest);
    }
    policyBlockedToolCallIds.add(toolCallId);
  };
  const consumePolicyBlocked = (toolCallId: string): boolean => {
    if (!toolCallId) return false;
    return policyBlockedToolCallIds.delete(toolCallId);
  };
  const transcriptPathFor = (ctx?: unknown): string =>
    syncTranscriptMirror(ctx ?? lastCtx, mirrorState, resolveSessionId(ctx));

  pi.on("session_start", async (_event: unknown, ctx: unknown) => {
    captureSweepSid(ctx);
    void sweepSessionTree(ctx);
    const sid = resolveSessionId(ctx);
    log({ event: "session_start", session_id: sid });
    sendRow(`lifeos-bridge · registry loaded · hooks=${registry.length} · settings=${registrySource ?? "(none)"}`,
      { hooks: registry.length, settings: registrySource ?? null });
    await dispatch("SessionStart", forEvent("SessionStart"), {
      session_id: sid,
      source: "startup",
      cwd: process.cwd(),
      hook_event_name: "SessionStart",
    });
  });

  // turn_start carries no payload (agent/src/types.ts declares `{ type: "turn_start" }`), so
  // the prompt text is not available there — it was a placeholder for two months and every
  // UserPromptSubmit consumer judged a constant. The user message that follows carries the
  // real text, so dispatch on message_start(role=user): one Claude-shaped submission per
  // submitted prompt, assistant/toolResult messages ignored. (2026-11-10)
  pi.on("turn_start", async () => {
    log({ event: "turn_start" });
  });

  pi.on("message_start", async (event: unknown, ctx?: unknown) => {
    captureCtx(ctx);
    const msg = (event && typeof event === "object" ? (event as Record<string, unknown>).message : null) as Record<string, unknown> | undefined;
    if (!msg || msg.role !== "user") return;
    const prompt = messageText(msg);
    // omp re-emits the pending user messages on every turn of a tool loop, so an
    // unguarded handler fires once per model call (measured: 16 dispatches for one
    // 53-char prompt, which starved PromptProcessing into its 30s timeout). Claude Code
    // fires UserPromptSubmit once per submitted prompt, so repeats of the same text are
    // skipped; a genuinely new submission always differs. (2026-11-10)
    if (!prompt || prompt === lastUserPrompt) return;
    lastUserPrompt = prompt;
    log({ event: "user_message", chars: prompt.length });
    await dispatch("UserPromptSubmit", forEvent("UserPromptSubmit"), {
      prompt,
      session_id: resolveSessionId(ctx),
      transcript_path: transcriptPathFor(ctx),
      cwd: process.cwd(),
      hook_event_name: "UserPromptSubmit",
    });
  });

  pi.on("tool_call", async (event: unknown, ctx: unknown) => {
    captureCtx(ctx);
    const info = readToolCall(event);
    if (!info) return;
    const approvalMode = resolveApprovalMode(ctx, event);
    const normalizedInput = normalizeToolInputForHook(info.name, info.input);
    recordToolCallFingerprint(info.toolCallId, normalizedInput);
    log({ event: "tool_call", tool: info.name, ...(approvalMode ? { approval_mode: approvalMode } : {}) });
    tTools += 1;
    const ccName = toolCcName(info.name);
    const regs = forTool("PreToolUse", ccName);
    if (regs.length === 0) return;
    // All PreToolUse hooks run concurrently (Claude Code semantics); a deny from any of them
    // wins, an ask is honored only when nothing denied. The serial loop blocked every tool call
    // on the sum of its guards' latencies for no added safety — none of them sees shared state.
    const results = await dispatch("PreToolUse", regs, {
      tool_name: ccName,
      tool_input: normalizedInput,
      session_id: resolveSessionId(ctx),
      transcript_path: transcriptPathFor(ctx),
      cwd: process.cwd(),
      hook_event_name: "PreToolUse",
      permission_mode: toClaudePermissionMode(approvalMode),
      ...(approvalMode ? { approval_mode: approvalMode } : {}),
      source: "omp",
      tool_use_id: info.toolCallId,
    }, { tool: info.name });
    const denied = results.find((d) => d.parsed.decision === "deny");
    if (denied) {
      tBlocked += 1;
      markPolicyBlocked(info.toolCallId);
      let denyReason = denied.parsed.reason || `blocked by LifeOS hook ${hookName(denied.reg)}`;
      if (FAST_SCAN_REFUSAL_RE.test(denyReason) && !denyReason.includes("grep(pattern=")) {
        denyReason = `${denyReason.trimEnd()} ${FAST_SCAN_TOOL_HINT}`;
      }
      return { block: true, reason: denyReason };
    }
    const ask = results.find((d) => d.parsed.decision === "ask");
    if (!ask) return;
    const ui = readCtxUI(ctx);
    if (isInteractiveSession(ctx) && ui?.ui?.confirm) {
      const allow = await ui.ui.confirm("LifeOS hook", ask.parsed.reason ?? "allow this tool call?");
      if (!allow) {
        tBlocked += 1;
        markPolicyBlocked(info.toolCallId);
        return { block: true, reason: ask.parsed.reason ?? "denied by user" };
      }
    } else if (isPrincipalRoutingEnabled()) {
      const remote = await requestPrincipalApproval({
        title: `Headless tool approval: ${ccName}`,
        summary: ask.parsed.reason ?? `Allow headless tool call ${ccName}?`,
        idempotencyKey: `omp-pretool:${info.toolCallId || Date.now()}`,
        toolCallId: info.toolCallId || undefined,
        parentToolCallId: info.parentToolCallId,
        planFilePath: info.planFilePath,
        sessionId: resolveSessionId(ctx),
        metadata: { tool: ccName, mode: "headless" },
      });
      if (remote?.status === "approved") {
        log({ hook: hookName(ask.reg), cc: "PreToolUse", tool: info.name, note: "ask→approved (principal)" });
        return;
      }
      log({
        hook: hookName(ask.reg),
        cc: "PreToolUse",
        tool: info.name,
        note: `ask→deny (principal:${remote?.status ?? "unreachable"})`,
      });
      tBlocked += 1;
      markPolicyBlocked(info.toolCallId);
      return { block: true, reason: ask.parsed.reason ?? "ask denied (principal)" };
    } else {
      // Claude Code headless behavior: ask → deny (fail closed)
      log({ hook: hookName(ask.reg), cc: "PreToolUse", tool: info.name, note: "ask→deny (headless)" });
      tBlocked += 1;
      markPolicyBlocked(info.toolCallId);
      return { block: true, reason: ask.parsed.reason ?? "ask denied (headless)" };
    }
  });

  // omp v19.9.1 `tool_call_final`: fires after rewrites and approval, supporting veto-only enforcement.
  pi.on("tool_call_final", async (event: unknown, ctx: unknown) => {
    captureCtx(ctx);
    const info = readToolCall(event);
    if (!info) return;
    const e = event as Record<string, unknown> | undefined;
    const masked = e?.masked === true;
    const ccName = toolCcName(info.name);
    const normalizedInput = normalizeToolInputForHook(info.name, info.input);
    const approvalMode = resolveApprovalMode(ctx, event);
    const prevFp = info.toolCallId ? seenToolCallInputFingerprints.get(info.toolCallId) : undefined;
    if (info.toolCallId) seenToolCallInputFingerprints.delete(info.toolCallId);
    let nextFp = "";
    try {
      nextFp = JSON.stringify(normalizedInput);
    } catch {
      nextFp = "";
    }
    const inputChanged = prevFp === undefined || prevFp !== nextFp;

    const finalRegs = forTool("PreToolUseFinal", ccName);
    const recheckRegs = inputChanged ? forTool("PreToolUse", ccName) : [];
    const combinedRegs = [...finalRegs, ...recheckRegs];
    if (combinedRegs.length === 0) return;

    const results = await dispatch("PreToolUse", combinedRegs, {
      tool_name: ccName,
      tool_input: normalizedInput,
      session_id: resolveSessionId(ctx),
      transcript_path: transcriptPathFor(ctx),
      cwd: process.cwd(),
      hook_event_name: "PreToolUse",
      permission_mode: toClaudePermissionMode(approvalMode),
      ...(approvalMode ? { approval_mode: approvalMode } : {}),
      final_check: true,
      ...(masked ? { masked: true } : {}),
      source: "omp",
      tool_use_id: info.toolCallId,
    }, { tool: info.name, phase: "tool_call_final" });

    const veto = results.find((d) => d.parsed.decision === "deny" || d.parsed.decision === "ask");
    if (veto) {
      tBlocked += 1;
      markPolicyBlocked(info.toolCallId);
      let vetoReason = veto.parsed.reason || `vetoed at tool_call_final by ${hookName(veto.reg)}`;
      if (FAST_SCAN_REFUSAL_RE.test(vetoReason) && !vetoReason.includes("grep(pattern=")) {
        vetoReason = `${vetoReason.trimEnd()} ${FAST_SCAN_TOOL_HINT}`;
      }
      log({ event: "tool_call_final_veto", tool: info.name, hook: hookName(veto.reg), reason: vetoReason });
      return { block: true, reason: vetoReason };
    }
  });

  pi.on("tool_result", async (event: unknown, ctx?: unknown) => {
    captureCtx(ctx);
    const info = readToolResult(event);
    if (!info) return;
    if (info.toolCallId) seenToolCallInputFingerprints.delete(info.toolCallId);
    const normalizedInput = normalizeToolInputForHook(info.name, info.input);
    const wasPolicyBlocked = consumePolicyBlocked(info.toolCallId);
    const ccEvent = info.isError ? "PostToolUseFailure" : "PostToolUse";
    const failureDetail = info.isError ? extractToolFailureDetail(event, info.content) : "";
    const classified = info.isError ? classifyToolFailure(failureDetail, wasPolicyBlocked) : null;
    log(
      classified
        ? { event: "tool_result", tool: info.name, isError: true, failure_kind: classified.failureKind }
        : { event: "tool_result", tool: info.name, isError: false },
    );
    const sid = resolveSessionId(ctx);
    const mirror = transcriptPathFor(ctx);
    const approvalMode = resolveApprovalMode(ctx, event);
    await dispatch(ccEvent, forTool(ccEvent, toolCcName(info.name)), classified
      ? {
          tool_name: toolCcName(info.name),
          tool_input: normalizedInput,
          error: classified.error,
          failure_kind: classified.failureKind,
          tool_response_error: failureDetail,
          session_id: sid,
          transcript_path: mirror,
          cwd: process.cwd(),
          hook_event_name: "PostToolUseFailure",
          ...(approvalMode ? { approval_mode: approvalMode } : {}),
          tool_use_id: info.toolCallId,
        }
      : {
          tool_name: toolCcName(info.name),
          tool_input: normalizedInput,
          tool_response: info.content,
          tool_response_error: null,
          session_id: sid,
          transcript_path: mirror,
          cwd: process.cwd(),
          hook_event_name: "PostToolUse",
          permission_mode: toClaudePermissionMode(approvalMode),
          ...(approvalMode ? { approval_mode: approvalMode } : {}),
          source: "omp",
          tool_use_id: info.toolCallId,
        }, { tool: info.name });
  });

  pi.on("turn_end", async (_event: unknown, ctx?: unknown) => {
    log({ event: "turn_end" });
    void sweepSessionTree(ctx);
  });

  pi.on("agent_end", async () => {
    log({ event: "agent_end" });
  });

  // Stop maps to session_stop (omp >= 19.4.x), fired once when a main-agent turn is about to
  // settle (after wakeSources/todo-reminders/compaction) and supporting Claude Code's blocking
  // continuation contract ({ decision: "block", reason } / { continue: true, additionalContext })
  // plus real stop_hook_active propagation. Replaces the earlier agent_end mapping which could
  // not block turns and hardcoded stop_hook_active: true.
  const lastAssistantMessage = (event: Record<string, unknown> | undefined, ctx?: unknown): string | undefined => {
    const msgs = Array.isArray(event?.messages) ? event.messages : null;
    if (msgs) {
      for (let i = msgs.length - 1; i >= 0; i--) {
        const m = msgs[i] as Record<string, unknown> | undefined;
        if (m && m.role === "assistant") {
          const text = messageText(m).trim();
          if (text) return text;
        }
      }
    }
    const sm = ((ctx ?? lastCtx) as { sessionManager?: BridgeSessionManager } | null | undefined)?.sessionManager;
    const branch = typeof sm?.getBranch === "function" ? sm.getBranch() : null;
    if (Array.isArray(branch)) {
      for (let i = branch.length - 1; i >= 0; i--) {
        const raw = branch[i] as Record<string, unknown> | undefined;
        const m = raw?.type === "message" && raw.message && typeof raw.message === "object"
          ? (raw.message as Record<string, unknown>)
          : null;
        if (m && m.role === "assistant") {
          const text = messageText(m).trim();
          if (text) return text;
        }
      }
    }
    return undefined;
  };

  pi.on("session_stop", async (event: unknown, ctx: unknown) => {
    captureCtx(ctx);
    const e = event as Record<string, unknown> | undefined;
    const stopHookActive = e?.stop_hook_active === true;
    log({ event: "session_stop", stop_hook_active: stopHookActive });
    const sid = resolveSessionId(ctx);
    const mirror = transcriptPathFor(ctx);
    const lastAssistant = lastAssistantMessage(e, ctx);
    // Voice is owned by the stock chain: this Stop dispatch hands the session's transcript mirror
    // to VoiceCompletion.hook.ts, which speaks the closer. OMP_VOICE=0 keeps its per-launch
    // opt-out, and OMP_EPHEMERAL=1 automatically silences unattended ephemeral/Dagu/Pulse runs.
    const voiceOn = process.env.OMP_VOICE !== "0" && process.env.OMP_EPHEMERAL !== "1";
    const stopRegs = forEvent("Stop").filter((r) => voiceOn || r.type !== "command" || hookName(r) !== VOICE_HOOK);
    const results = await dispatch("Stop", stopRegs, {
      stop_hook_active: stopHookActive,
      transcript_path: mirror,
      ...(lastAssistant ? { last_assistant_message: lastAssistant } : {}),
      cwd: process.cwd(),
      hook_event_name: "Stop",
      session_id: sid,
    });
    // Claude Code's StopFailure = a stop hook failed. omp emits no such event, so synthesize it
    // from the failure this bridge observed; the v8 consumers (EventLogger, TabState's ❌ stamp)
    // read `error` as a string and `session_id`. Guarded on res.ok so a clean Stop never fires.
    for (const d of results) {
      if (d.res.ok) continue;
      for (const failReg of forEvent("StopFailure")) {
        const fres = await runHook(failReg, {
          session_id: sid,
          cwd: process.cwd(),
          hook_event_name: "StopFailure",
          error: `${hookName(d.reg)} (exit ${d.res.exit ?? "?"}): ${d.res.err.trim().split("\n")[0] || "no stderr"}`,
        });
        log({ hook: hookName(failReg), transport: failReg.type, cc: "StopFailure", ok: fres.ok, ms: fres.ms, err: fres.err || null, cause: hookName(d.reg) });
      }
    }
    // Report the voice outcome from what actually ran, keeping the stats row honest.
    for (const d of results) {
      if (d.reg.type === "command" && hookName(d.reg) === VOICE_HOOK) tVoice = d.res.ok ? "sent" : "failed";
    }
    // Honor Claude Code Stop block/continue decisions so Stop gates can trigger a continuation turn.
    const blocker = results.find((d) => d.parsed.stopDecision === "block");
    if (blocker) {
      const reason = blocker.parsed.stopReason ?? blocker.parsed.context ?? "Blocked by Stop hook";
      log({ event: "session_stop_block", hook: hookName(blocker.reg), reason });
      tBlocked += 1;
      flushTurnRow();
      return { decision: "block" as const, reason };
    }
    const continuer = results.find((d) => d.parsed.cont && (d.parsed.context || d.parsed.stopReason));
    if (continuer) {
      const additionalContext = continuer.parsed.context ?? continuer.parsed.stopReason;
      log({ event: "session_stop_continue", hook: hookName(continuer.reg) });
      flushTurnRow();
      return { continue: true, additionalContext };
    }
    flushTurnRow();
  });

  pi.on("session_shutdown", async (_event: unknown, ctx: unknown) => {
    captureCtx(ctx);
    log({ event: "session_shutdown" });
    const mirror = transcriptPathFor(ctx);
    await dispatch("SessionEnd", forEvent("SessionEnd"), {
      session_id: resolveSessionId(ctx),
      transcript_path: mirror,
      cwd: process.cwd(),
      hook_event_name: "SessionEnd",
    });
    await sweepSessionTree(ctx);
    unlinkTranscriptMirror(mirrorState);
    seenToolCallInputFingerprints.clear();
  });

  // v18.20.2 added session_clear (in-place /clear reset). The dedup guard must forget the last
  // prompt on a clear: post-clear, resubmitting identical text is a genuine new submission and
  // must dispatch UserPromptSubmit exactly like any first prompt. pendingContext intentionally
  // survives — queued memory/rule deltas belong in the fresh context. (2026-11-16)
  pi.on("session_clear", async () => {
    log({ event: "session_clear" });
    lastUserPrompt = "";
    unlinkTranscriptMirror(mirrorState);
    policyBlockedToolCallIds.clear();
    seenToolCallInputFingerprints.clear();
  });

  // omp >= 19.4.10 emits session_switch on /new, /resume, and /fork. Unlike session_clear
  // (in-place /clear on the same session), switching sessions moves to a distinct session
  // identity and transcript, so all per-session bridge state resets cleanly.
  pi.on("session_switch", async (event: unknown, ctx?: unknown) => {
    const e = event as Record<string, unknown> | undefined;
    const reason = typeof e?.reason === "string" ? e.reason : undefined;
    await sweepSessionTree();
    lastUserPrompt = "";
    pendingContext = [];
    unlinkTranscriptMirror(mirrorState);
    policyBlockedToolCallIds.clear();
    seenToolCallInputFingerprints.clear();
    turnSeq = 0;
    tTools = 0;
    tBlocked = 0;
    tCtxChars = 0;
    tVoice = "-";
    liveSessionId = "";
    sweepSid = "";
    lastCtx = null;
    if (ctx) captureSweepSid(ctx);
    log({ event: "session_switch", reason: reason ?? null, session_id: resolveSessionId(ctx) });
  });

  // Principal approval/notification/ask routing lives in PrincipalIoExtension.ts.
  // OmpHooksBridge.ts handles LifeOS PermissionRequest & PostToolUseFailure hooks, forwarding
  // omp v19.9.1 `input` (real `edit` `path`/`paths`), `source` trigger, and `masked` metadata.
  pi.on("tool_approval_requested", async (event: unknown, ctx?: unknown) => {
    captureCtx(ctx);
    const e = event as Record<string, unknown> | undefined;
    const rawToolName = typeof e?.toolName === "string" ? e.toolName : "tool";
    const toolName = toolCcName(rawToolName);
    const approvalMode = resolveApprovalMode(ctx, e);
    const toolInput = normalizeToolInputForHook(rawToolName, e?.input ?? e?.tool_input);
    const approvalTrigger = typeof e?.source === "string" && e.source.trim() ? e.source.trim() : undefined;
    const masked = e?.masked === true;

    log({
      event: "tool_approval_requested",
      tool: toolName,
      ...(approvalMode ? { approval_mode: approvalMode } : {}),
      ...(approvalTrigger ? { approval_trigger: approvalTrigger } : {}),
      ...(masked ? { masked: true } : {}),
    });
    await dispatch("PermissionRequest", forEvent("PermissionRequest"), {
      session_id: resolveSessionId(ctx),
      cwd: process.cwd(),
      hook_event_name: "PermissionRequest",
      permission_mode: toClaudePermissionMode(approvalMode),
      ...(approvalMode ? { approval_mode: approvalMode } : {}),
      ...(approvalTrigger ? { approval_trigger: approvalTrigger } : {}),
      ...(masked ? { masked: true } : {}),
      tool_name: toolName,
      tool_input: toolInput,
      tool_use_id: typeof e?.toolCallId === "string" ? e.toolCallId : undefined,
    }, { tool: toolName });
  });

  // Immediate clear-on-resolve for denied/cancelled (Esc) approvals (omp >= 19.1.1):
  // Approved calls proceed to execute and fire tool_result → PostToolUse normally, so we only
  // log those to avoid double-dispatch. Denied/cancelled calls never emit tool_result, which
  // would leave TabState's ⏳ stamp and BlockerText's permission seen-keys stuck until a later
  // tool call or Stop. Dispatch PostToolUseFailure (clears TabState, logs refusal) and fire
  // BlockerText.hook.ts's PostToolUse clear path without triggering other PostToolUse hooks.
  pi.on("tool_approval_resolved", async (event: unknown, ctx?: unknown) => {
    captureCtx(ctx);
    const e = event as Record<string, unknown> | undefined;
    const toolName = typeof e?.toolName === "string" ? toolCcName(e.toolName) : "tool";
    const approved = e?.approved === true;
    const reason = typeof e?.reason === "string" && e.reason.trim() ? e.reason.trim() : "approval denied";
    const toolUseId = typeof e?.toolCallId === "string" ? e.toolCallId : undefined;
    log({ event: "tool_approval_resolved", tool: toolName, approved });
    if (approved) return;

    if (toolUseId) consumePolicyBlocked(toolUseId);
    const safeReason = redactAndTruncateToolError(reason);
    const classified = classifyToolFailure(safeReason, true);
    const sid = resolveSessionId(ctx);
    const mirror = transcriptPathFor(ctx);
    await dispatch("PostToolUseFailure", forTool("PostToolUseFailure", toolName), {
      tool_name: toolName,
      tool_input: {},
      error: classified.error,
      failure_kind: classified.failureKind,
      tool_response_error: safeReason,
      session_id: sid,
      transcript_path: mirror,
      cwd: process.cwd(),
      hook_event_name: "PostToolUseFailure",
      tool_use_id: toolUseId,
    }, { tool: toolName });

    const blockerClearRegs = forTool("PostToolUse", toolName).filter(
      (r) => r.type === "command" && hookName(r) === "BlockerText.hook.ts",
    );
    const approvalMode = resolveApprovalMode(ctx, e);
    if (blockerClearRegs.length > 0) {
      await dispatch("PostToolUse", blockerClearRegs, {
        tool_name: toolName,
        tool_input: {},
        tool_response: "",
        tool_response_error: null,
        session_id: sid,
        transcript_path: mirror,
        cwd: process.cwd(),
        hook_event_name: "PostToolUse",
        permission_mode: toClaudePermissionMode(approvalMode),
        ...(approvalMode ? { approval_mode: approvalMode } : {}),
        source: "omp",
        tool_use_id: toolUseId,
      }, { tool: toolName });
    }
  });

  // Inject queued additionalContext (delta blocks, rules) as a system message
  // before the next LLM call — replaces Claude Code's implicit injection.
  pi.on("context", async (event: unknown) => {
    if (pendingContext.length === 0) return;
    const text = pendingContext.join("\n");
    pendingContext = [];
    log({ event: "context_inject", chars: text.length });
    tCtxChars += text.length;
    const messages = event && typeof event === "object" && "messages" in event && Array.isArray(event.messages)
      ? [...event.messages]
      : [];
    messages.push({ role: "system", content: [{ type: "text", text }] });
    return { messages };
  });
}
