/**
 * TranscriptSource.ts — Host-owned 3-format session transcript adapter for LifeOS & Pulse.
 *
 * Discovery & preference order on this Linux/omp host:
 *   1. `omp` native JSONL sessions (`~/.omp/agent/sessions/**\/*.jsonl`, override `OMP_SESSIONS_DIR`)
 *   2. `claude` JSONL sessions / hook mirrors (`~/.claude/projects/**\/*.jsonl`, override `CLAUDE_PROJECTS_DIR`)
 *   3. `agy` Antigravity session transcripts (`~/.gemini/antigravity/brain/*\/.system_generated/logs/transcript.jsonl`,
 *      override `AGY_SESSIONS_DIR`)
 *
 * Deduplicates by `sessionId` with `omp` native winning over Claude-shaped hook mirrors so
 * `SessionHarvester`, `LearningPatternSynthesis`, and `VelocityAgents` read one canonical view
 * across all three harnesses without double-counting mirrored transcripts.
 */

import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { basename, join, relative } from "node:path";

export type TranscriptFormat = "omp" | "claude" | "agy";

export interface TranscriptDescriptor {
  path: string;
  format: TranscriptFormat;
  sessionId: string;
  mtimeMs: number;
  size: number;
  project?: string;
}

export interface TranscriptMessage {
  role: "user" | "assistant" | "tool" | "system";
  text: string;
  timestamp?: string;
  model?: string;
  toolName?: string;
  isError?: boolean;
  rawType?: string;
}

export interface ParsedTranscript {
  path: string;
  format: TranscriptFormat;
  sessionId: string;
  messages: TranscriptMessage[];
}

export interface TranscriptDiscoveryOptions {
  ompSessionsDir?: string;
  claudeProjectsDir?: string;
  agySessionsDir?: string;
  env?: Record<string, string | undefined>;
  homeDir?: string;
  limit?: number;
  sinceMs?: number;
  includeFallbackMirrors?: boolean;
}

export interface ProjectsEntryLike {
  sessionId?: string;
  type?: "user" | "assistant" | "summary";
  timestamp?: string;
  message?: {
    role?: string;
    model?: string;
    content?: string | Array<{ type: string; text?: string; name?: string }>;
  };
}

export interface VelocityTranscriptSourceEntry {
  path: string;
  format: TranscriptFormat;
  sessionId: string;
  rel: string;
  mtimeMs: number;
  size: number;
}

const FORMAT_PRIORITY: Record<TranscriptFormat, number> = {
  omp: 0,
  claude: 1,
  agy: 2,
};

function safeReaddir(dir: string) {
  try {
    return existsSync(dir) ? readdirSync(dir, { withFileTypes: true }) : [];
  } catch {
    return [];
  }
}

function walkJsonlFiles(root: string, maxDepth = 4): string[] {
  if (!root || !existsSync(root)) return [];
  const found: string[] = [];

  function walk(current: string, depth: number): void {
    if (depth > maxDepth) return;
    for (const entry of safeReaddir(current)) {
      if (entry.name.startsWith(".") && entry.name !== ".system_generated") continue;
      const full = join(current, entry.name);
      if (entry.isDirectory()) {
        walk(full, depth + 1);
      } else if (entry.isFile() && entry.name.endsWith(".jsonl")) {
        found.push(full);
      }
    }
  }

  walk(root, 0);
  return found;
}

function extractTextFromContent(content: unknown): { text: string; toolName?: string; isError?: boolean } {
  if (typeof content === "string") return { text: content };
  if (!Array.isArray(content)) return { text: "" };
  const parts: string[] = [];
  let toolName: string | undefined;
  let isError: boolean | undefined;
  for (const block of content) {
    if (typeof block === "string") {
      parts.push(block);
      continue;
    }
    if (!block || typeof block !== "object") continue;
    const b = block as Record<string, unknown>;
    const btype = String(b.type ?? "");
    if (btype === "text" && typeof b.text === "string") {
      parts.push(b.text);
    } else if ((btype === "tool_use" || btype === "toolCall") && typeof b.name === "string") {
      toolName ??= b.name;
    } else if (btype === "tool_result" || btype === "toolResult") {
      if (b.is_error === true || b.isError === true) isError = true;
      if (typeof b.content === "string") parts.push(b.content);
    }
  }
  return { text: parts.join("\n").trim(), toolName, isError };
}

/** Peek the first non-empty JSONL line to extract a canonical session ID and format hint. */
export function probeTranscriptHeader(
  filePath: string,
  fallbackFormat: TranscriptFormat,
): { sessionId: string; format: TranscriptFormat } {
  const stem = basename(filePath, ".jsonl");
  try {
    const raw = readFileSync(filePath, "utf8");
    const lines = raw.split("\n");
    for (let i = 0; i < Math.min(lines.length, 25); i++) {
      const line = lines[i]?.trim();
      if (!line || line[0] !== "{") continue;
      let obj: Record<string, unknown>;
      try {
        obj = JSON.parse(line) as Record<string, unknown>;
      } catch {
        continue;
      }
      if (obj.type === "session" && typeof obj.id === "string" && obj.id.trim()) {
        return { sessionId: obj.id.trim(), format: "omp" };
      }
      if (typeof obj.sessionId === "string" && obj.sessionId.trim()) {
        return { sessionId: obj.sessionId.trim(), format: fallbackFormat };
      }
      if (typeof obj.conversation_id === "string" && obj.conversation_id.trim()) {
        return { sessionId: obj.conversation_id.trim(), format: "agy" };
      }
      const eventType = String(obj.event ?? obj.type ?? "");
      if (eventType === "USER_INPUT" || eventType === "PLANNER_RESPONSE" || eventType === "TOOL_CALL") {
        // Derive conversation UUID from .../<uuid>/.system_generated/logs/transcript.jsonl
        const m = /[/\\]([^/\\]+)[/\\]\.system_generated[/\\]/i.exec(filePath);
        return { sessionId: m?.[1] ?? stem, format: "agy" };
      }
    }
  } catch {
    // Unreadable file falls back to filename stem.
  }
  if (fallbackFormat === "agy") {
    const m = /[/\\]([^/\\]+)[/\\]\.system_generated[/\\]/i.exec(filePath);
    if (m?.[1]) return { sessionId: m[1], format: "agy" };
  }
  return { sessionId: stem, format: fallbackFormat };
}

/** Detect transcript format from sample JSONL lines. */
export function detectTranscriptFormat(lines: readonly string[]): TranscriptFormat {
  for (const raw of lines) {
    const line = raw.trim();
    if (!line || line[0] !== "{") continue;
    let obj: Record<string, unknown>;
    try {
      obj = JSON.parse(line) as Record<string, unknown>;
    } catch {
      continue;
    }
    const kind = String(obj.type ?? obj.event ?? "");
    if (kind === "session" || kind === "message_end" || kind === "message") return "omp";
    if (kind === "USER_INPUT" || kind === "PLANNER_RESPONSE" || kind === "TOOL_CALL") return "agy";
    if (kind === "user" || kind === "assistant" || typeof obj.sessionId === "string") return "claude";
  }
  return "omp";
}

/** Parse raw JSONL lines from omp, claude, or agy into normalized TranscriptMessage entries. */
export function parseTranscriptLines(
  lines: readonly string[],
  opts: { format?: TranscriptFormat; excludeSynthetic?: boolean } = {},
): { format: TranscriptFormat; sessionId: string | null; messages: TranscriptMessage[] } {
  const format = opts.format ?? detectTranscriptFormat(lines);
  const excludeSynthetic = opts.excludeSynthetic ?? true;
  let sessionId: string | null = null;
  const messages: TranscriptMessage[] = [];

  for (const raw of lines) {
    const trimmed = raw.trim();
    if (!trimmed || trimmed[0] !== "{") continue;
    let obj: Record<string, unknown>;
    try {
      obj = JSON.parse(trimmed) as Record<string, unknown>;
    } catch {
      continue;
    }

    const kind = String(obj.type ?? obj.event ?? "");
    const ts = typeof obj.timestamp === "string" ? obj.timestamp : undefined;

    if (format === "omp") {
      if (kind === "session" && typeof obj.id === "string") {
        sessionId ??= obj.id;
        continue;
      }
      if (kind !== "message" && kind !== "message_end") continue;
      const msg = (obj.message ?? null) as Record<string, unknown> | null;
      if (!msg || typeof msg !== "object") continue;
      const roleRaw = String(msg.role ?? "").toLowerCase();
      const role: TranscriptMessage["role"] =
        roleRaw === "user"
          ? "user"
          : roleRaw === "assistant"
            ? "assistant"
            : roleRaw === "tool" || roleRaw === "toolresult"
              ? "tool"
              : "system";
      if (excludeSynthetic && role === "tool") continue;
      const extracted = extractTextFromContent(msg.content);
      const model = typeof msg.model === "string" ? msg.model : undefined;
      if (!extracted.text && !extracted.toolName) continue;
      messages.push({
        role,
        text: extracted.text,
        timestamp:
          ts ??
          (typeof msg.timestamp === "string"
            ? msg.timestamp
            : typeof msg.created_at === "string"
              ? msg.created_at
              : undefined),
        model,
        toolName: extracted.toolName,
        isError: extracted.isError,
        rawType: kind,
      });
      continue;
    }

    if (format === "claude") {
      if (typeof obj.sessionId === "string" && obj.sessionId) {
        sessionId ??= obj.sessionId;
      }
      if (excludeSynthetic && (obj.isMeta === true || obj.toolUseResult !== undefined)) continue;
      if (kind !== "user" && kind !== "assistant") continue;
      const msg = (obj.message ?? null) as Record<string, unknown> | null;
      const extracted = extractTextFromContent(msg?.content ?? obj.content);
      const model = typeof msg?.model === "string" ? msg.model : undefined;
      if (!extracted.text && !extracted.toolName) continue;
      messages.push({
        role: kind === "user" ? "user" : "assistant",
        text: extracted.text,
        timestamp: ts ?? (typeof msg?.created_at === "string" ? msg.created_at : undefined),
        model,
        toolName: extracted.toolName,
        isError: extracted.isError,
        rawType: kind,
      });
      continue;
    }

    // agy format (transcript.jsonl: USER_INPUT / PLANNER_RESPONSE / TOOL_CALL)
    if (typeof obj.conversation_id === "string" && obj.conversation_id) {
      sessionId ??= obj.conversation_id;
    }
    if (kind === "USER_INPUT") {
      const text =
        typeof obj.text === "string"
          ? obj.text
          : typeof obj.content === "string"
            ? obj.content
            : extractTextFromContent(obj.content).text;
      if (text.trim()) {
        messages.push({ role: "user", text: text.trim(), timestamp: ts, rawType: kind });
      }
    } else if (kind === "PLANNER_RESPONSE") {
      const text =
        typeof obj.text === "string"
          ? obj.text
          : typeof obj.response === "string"
            ? obj.response
            : extractTextFromContent(obj.content).text;
      const model = typeof obj.model === "string" ? obj.model : undefined;
      if (text.trim()) {
        messages.push({ role: "assistant", text: text.trim(), timestamp: ts, model, rawType: kind });
      }
    } else if (kind === "TOOL_CALL" && !excludeSynthetic) {
      const toolName = typeof obj.tool === "string" ? obj.tool : typeof obj.name === "string" ? obj.name : undefined;
      messages.push({
        role: "tool",
        text: typeof obj.summary === "string" ? obj.summary : "",
        timestamp: ts,
        toolName,
        isError: obj.error === true || obj.is_error === true,
        rawType: kind,
      });
    }
  }

  return { format, sessionId, messages };
}

/** Read and parse a single transcript file in omp, claude, or agy JSONL format. */
export function parseTranscriptFile(
  filePath: string,
  opts: { format?: TranscriptFormat; excludeSynthetic?: boolean } = {},
): ParsedTranscript {
  const raw = readFileSync(filePath, "utf8");
  const lines = raw.split("\n");
  const parsed = parseTranscriptLines(lines, opts);
  const probed = parsed.sessionId
    ? { sessionId: parsed.sessionId, format: parsed.format }
    : probeTranscriptHeader(filePath, parsed.format);
  return {
    path: filePath,
    format: parsed.format,
    sessionId: probed.sessionId,
    messages: parsed.messages,
  };
}

/**
 * Discover transcripts across omp (primary), claude (fallback), and agy (fallback).
 *
 * When a `sessionId` exists in both `omp` native storage and a `claude` hook mirror,
 * the `omp` native transcript always wins (deduplicated) unless `includeFallbackMirrors` is true.
 */
export function discoverTranscripts(opts: TranscriptDiscoveryOptions = {}): TranscriptDescriptor[] {
  const env = opts.env ?? process.env;
  const home = opts.homeDir ?? env.HOME ?? homedir();
  const ompDir = opts.ompSessionsDir ?? env.OMP_SESSIONS_DIR ?? join(home, ".omp", "agent", "sessions");
  const claudeDir = opts.claudeProjectsDir ?? env.CLAUDE_PROJECTS_DIR ?? join(home, ".claude", "projects");
  const explicitAgyDir = opts.agySessionsDir ?? env.AGY_SESSIONS_DIR;
  const agyDirs = explicitAgyDir
    ? [explicitAgyDir]
    : [join(home, ".gemini", "antigravity", "brain"), join(home, ".gemini", "antigravity-cli", "brain")];

  const candidates: TranscriptDescriptor[] = [];

  const collect = (files: string[], defaultFormat: TranscriptFormat, baseDir: string) => {
    for (const filePath of files) {
      let st;
      try {
        st = statSync(filePath);
      } catch {
        continue;
      }
      if (!st.isFile() || st.size === 0) continue;
      if (opts.sinceMs !== undefined && st.mtimeMs < opts.sinceMs) continue;
      const probed = probeTranscriptHeader(filePath, defaultFormat);
      const rel = relative(baseDir, filePath);
      const project = rel.includes("/") ? rel.split("/")[0] : undefined;
      candidates.push({
        path: filePath,
        format: probed.format,
        sessionId: probed.sessionId,
        mtimeMs: st.mtimeMs,
        size: st.size,
        project,
      });
    }
  };

  // 1. Primary: omp native sessions
  collect(walkJsonlFiles(ompDir, 4), "omp", ompDir);

  // 2. Fallback: claude projects/mirrors
  collect(walkJsonlFiles(claudeDir, 4), "claude", claudeDir);

  // 3. Fallback: agy GUI + CLI brain logs (transcript.jsonl only, skipping *_full.jsonl duplicates)
  for (const agyDir of agyDirs) {
    const agyFiles = walkJsonlFiles(agyDir, 4).filter((p) => basename(p) === "transcript.jsonl");
    collect(agyFiles, "agy", agyDir);
  }

  // Sort by format priority first for dedup stability, then mtime desc.
  candidates.sort((a, b) => {
    const prio = FORMAT_PRIORITY[a.format] - FORMAT_PRIORITY[b.format];
    if (prio !== 0) return prio;
    return b.mtimeMs - a.mtimeMs;
  });

  const out: TranscriptDescriptor[] = [];
  if (opts.includeFallbackMirrors) {
    out.push(...candidates);
  } else {
    const seen = new Set<string>();
    for (const item of candidates) {
      if (seen.has(item.sessionId)) continue;
      seen.add(item.sessionId);
      out.push(item);
    }
  }

  out.sort((a, b) => b.mtimeMs - a.mtimeMs || FORMAT_PRIORITY[a.format] - FORMAT_PRIORITY[b.format]);
  return opts.limit !== undefined && opts.limit > 0 ? out.slice(0, opts.limit) : out;
}

/** Return the most recently-modified deduplicated transcript path across omp, claude, and agy. */
export function findMostRecentTranscript(opts: TranscriptDiscoveryOptions = {}): string | null {
  return discoverTranscripts({ ...opts, limit: 1 })[0]?.path ?? null;
}

/** Project normalized TranscriptMessages into SessionHarvester's ProjectsEntry shape. */
export function toSessionHarvesterEntries(parsed: ParsedTranscript): ProjectsEntryLike[] {
  const entries: ProjectsEntryLike[] = [];
  for (const msg of parsed.messages) {
    if (msg.role !== "user" && msg.role !== "assistant") continue;
    entries.push({
      sessionId: parsed.sessionId,
      type: msg.role,
      timestamp: msg.timestamp,
      message: {
        role: msg.role,
        ...(msg.model ? { model: msg.model } : {}),
        content: msg.text,
      },
    });
  }
  return entries;
}

/** Project discovered transcripts into VelocityAgents-ready file inventory records. */
export function toVelocityTranscriptSources(
  opts: TranscriptDiscoveryOptions = {},
): VelocityTranscriptSourceEntry[] {
  return discoverTranscripts(opts).map((d) => ({
    path: d.path,
    format: d.format,
    sessionId: d.sessionId,
    rel: `${d.format}/${d.project ? `${d.project}/` : ""}${basename(d.path)}`,
    mtimeMs: d.mtimeMs,
    size: d.size,
  }));
}

/** Extract concise user/assistant turn summaries for LearningPatternSynthesis cross-harness scans. */
export function toPatternSynthesisSessions(
  opts: TranscriptDiscoveryOptions = {},
): Array<{ sessionId: string; format: TranscriptFormat; userTurns: number; assistantTurns: number; errorCount: number }> {
  return discoverTranscripts(opts).map((desc) => {
    const parsed = parseTranscriptFile(desc.path, { format: desc.format, excludeSynthetic: false });
    let userTurns = 0;
    let assistantTurns = 0;
    let errorCount = 0;
    for (const m of parsed.messages) {
      if (m.role === "user") userTurns++;
      else if (m.role === "assistant") assistantTurns++;
      if (m.isError) errorCount++;
    }
    return {
      sessionId: parsed.sessionId,
      format: parsed.format,
      userTurns,
      assistantTurns,
      errorCount,
    };
  });
}
