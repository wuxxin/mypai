/**
 * SkillCatalogExtension.ts — Zero-MCP hot/cold skill catalog & in-process discovery for omp / lifeos.
 *
 * - Reads the declarative `skills.hotSkills` allowlist from `~/.omp/agent/config.yml` and any
 *   `--config <path>` overlays (e.g. `~/.omp/agent/lifeos-config.yml`) plus project `.omp/config.yml`.
 * - On `session_start`, hides every discovered skill not in `hotSkills` via `ctx.hideSkill(name)`
 *   so newly added LifeOS skills default to cold automatically and spawned subagents inherit
 *   `hiddenSkills`. Hidden skills remain directly readable via `skill://<name>` and `/skill:<name>`.
 * - Registers one `<2 ms` in-process read-only tool `find_skills(query, limit?, unhide_top?)`
 *   searching all loaded skill names, descriptions, and trigger phrases with zero network or shell I/O.
 */

import { existsSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { isAbsolute, join, resolve } from "node:path";
import type { ExtensionAPI, ExtensionContext } from "@oh-my-pi/pi-coding-agent";

export interface SkillEntry {
  readonly name: string;
  readonly description: string;
  readonly filePath?: string;
  readonly baseDir?: string;
  readonly source?: string;
  readonly hide?: boolean;
  readonly triggers?: readonly string[];
  readonly metadata?: Readonly<Record<string, unknown>>;
}

export interface SkillMatch {
  name: string;
  handle: string;
  description: string;
  score: number;
  hidden: boolean;
  source?: string;
}

export interface SkillCatalogOptions {
  /** Override exact config file paths to load in merge order (for deterministic tests). */
  configPaths?: readonly string[];
  /** Override base agent directory (default `~/.omp/agent`). */
  agentDir?: string;
  /** Override environment map (default `process.env`). */
  env?: Readonly<Record<string, string | undefined>>;
  /** Override CLI argv scanned for `--config` overlays (default `process.argv`). */
  argv?: readonly string[];
  /** Override project cwd scanned for `.omp/config.yml`. */
  cwd?: string;
  /** Direct allowlist override (bypasses disk config reads when provided). */
  hotSkills?: readonly string[];
}

interface SkillCatalogContext extends ExtensionContext {
  readonly skills?: readonly SkillEntry[];
  hideSkill?: (name: string) => Promise<void> | void;
  unhideSkill?: (name: string) => Promise<void> | void;
}

interface TypeBoxLike {
  Type?: {
    Object: (properties: Record<string, unknown>, options?: Record<string, unknown>) => unknown;
    String: (options?: Record<string, unknown>) => unknown;
    Number: (options?: Record<string, unknown>) => unknown;
    Boolean: (options?: Record<string, unknown>) => unknown;
    Optional: (schema: unknown) => unknown;
  };
}

interface RegisterableTool {
  name: string;
  label: string;
  description: string;
  parameters: unknown;
  approval?: "read" | "write" | "exec";
  loadMode?: "essential" | "discoverable";
  execute: (
    toolCallId: string,
    params: Record<string, unknown>,
    signal: AbortSignal | undefined,
    onUpdate: unknown,
    ctx: ExtensionContext,
  ) => Promise<{
    content: Array<{ type: "text"; text: string }>;
    details?: Record<string, unknown>;
  }>;
}

interface SkillCatalogAPI extends ExtensionAPI {
  typebox?: TypeBoxLike;
  registerTool?: (tool: RegisterableTool) => void;
}

const DEFAULT_LIMIT = 8;
const MAX_LIMIT = 25;
const TRIGGER_SPLIT_RE = /\b(?:use when|triggers?\s*:|when to use\s*:)/i;

function expandTilde(rawPath: string, homeDir: string): string {
  if (rawPath === "~") return homeDir;
  if (rawPath.startsWith("~/")) return join(homeDir, rawPath.slice(2));
  return rawPath;
}

function parseYamlDocument(raw: string): unknown {
  const bunYaml = (
    globalThis as { Bun?: { YAML?: { parse?: (source: string) => unknown } } }
  ).Bun?.YAML?.parse;
  if (typeof bunYaml === "function") {
    return bunYaml(raw);
  }
  return parseHotSkillsFallback(raw);
}

/**
 * Minimal zero-dependency fallback parser for `skills.hotSkills` when `Bun.YAML` is unavailable.
 */
function parseHotSkillsFallback(raw: string): Record<string, unknown> | null {
  const lines = raw.split(/\r?\n/);
  let inSkills = false;
  let skillsIndent = -1;
  let inHotSkills = false;
  let hotIndent = -1;
  const items: string[] = [];
  let foundHotKey = false;

  for (const line of lines) {
    const stripped = line.replace(/#.*$/, "");
    if (!stripped.trim()) continue;
    const indent = stripped.length - stripped.trimStart().length;
    const trimmed = stripped.trim();

    if (!inSkills) {
      if (indent === 0 && /^skills\s*:/.test(trimmed)) {
        inSkills = true;
        skillsIndent = indent;
      }
      continue;
    }

    if (indent <= skillsIndent) {
      inSkills = false;
      inHotSkills = false;
      continue;
    }

    if (!inHotSkills) {
      const m = trimmed.match(/^hotSkills\s*:\s*(.*)$/);
      if (m) {
        foundHotKey = true;
        const rest = m[1].trim();
        if (rest.startsWith("[") && rest.endsWith("]")) {
          const inner = rest.slice(1, -1).trim();
          if (inner) {
            for (const part of inner.split(",")) {
              const cleaned = part.trim().replace(/^['"]|['"]$/g, "").trim();
              if (cleaned) items.push(cleaned);
            }
          }
          return { skills: { hotSkills: items } };
        }
        inHotSkills = true;
        hotIndent = indent;
      }
      continue;
    }

    if (indent <= hotIndent && !trimmed.startsWith("-")) {
      inHotSkills = false;
      continue;
    }

    const itemMatch = trimmed.match(/^-\s+(.+)$/);
    if (itemMatch) {
      const cleaned = itemMatch[1].trim().replace(/^['"]|['"]$/g, "").trim();
      if (cleaned) items.push(cleaned);
    }
  }

  return foundHotKey ? { skills: { hotSkills: items } } : null;
}

/**
 * Parse `skills.hotSkills` from a YAML config document.
 *
 * Returns `undefined` when the document does not declare `skills.hotSkills`
 * (allowing an earlier config layer to remain in effect), or a normalized string[]
 * (possibly empty `[]`) when explicitly declared.
 */
export function parseHotSkillsFromYaml(raw: string): string[] | undefined {
  if (!raw.trim()) return undefined;
  let parsed: unknown;
  try {
    parsed = parseYamlDocument(raw);
  } catch {
    return undefined;
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    return undefined;
  }
  const skillsObj = (parsed as Record<string, unknown>).skills;
  if (!skillsObj || typeof skillsObj !== "object" || Array.isArray(skillsObj)) {
    return undefined;
  }
  const skillsRec = skillsObj as Record<string, unknown>;
  if (!Object.prototype.hasOwnProperty.call(skillsRec, "hotSkills")) {
    return undefined;
  }
  const hot = skillsRec.hotSkills;
  if (!Array.isArray(hot)) {
    return undefined;
  }
  const out: string[] = [];
  const seen = new Set<string>();
  for (const item of hot) {
    if (typeof item !== "string") continue;
    const cleaned = item.trim();
    if (!cleaned) continue;
    const key = cleaned.toLowerCase();
    if (!seen.has(key)) {
      seen.add(key);
      out.push(cleaned);
    }
  }
  return out;
}

/**
 * Resolve config YAML paths in omp's precedence order:
 * 1. `<agentDir>/config.yml`
 * 2. Every `--config <path>` / `--config=<path>` overlay from `argv` (e.g. `lifeos-config.yml`)
 * 3. `<cwd>/.omp/config.yml` (if `cwd` is known)
 */
export function resolveConfigPaths(options?: {
  agentDir?: string;
  env?: Readonly<Record<string, string | undefined>>;
  argv?: readonly string[];
  cwd?: string;
}): string[] {
  const env = options?.env ?? process.env;
  const homeDir = env.HOME?.trim() || homedir();
  const baseAgentDir = options?.agentDir
    ? expandTilde(options.agentDir, homeDir)
    : env.OMP_AGENT_DIR?.trim()
      ? expandTilde(env.OMP_AGENT_DIR.trim(), homeDir)
      : env.PI_CODING_AGENT_DIR?.trim()
        ? expandTilde(env.PI_CODING_AGENT_DIR.trim(), homeDir)
        : join(homeDir, ".omp", "agent");

  const paths: string[] = [resolve(join(baseAgentDir, "config.yml"))];
  const argv = options?.argv ?? process.argv;
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    let rawCfg: string | undefined;
    if (arg === "--config" && i + 1 < argv.length) {
      rawCfg = argv[i + 1];
      i += 1;
    } else if (arg.startsWith("--config=")) {
      rawCfg = arg.slice("--config=".length);
    }
    if (rawCfg && rawCfg.trim()) {
      const expanded = expandTilde(rawCfg.trim(), homeDir);
      const resolvedPath = isAbsolute(expanded)
        ? resolve(expanded)
        : resolve(options?.cwd ?? process.cwd(), expanded);
      if (!paths.includes(resolvedPath)) {
        paths.push(resolvedPath);
      }
    }
  }

  if (options?.cwd) {
    const projectCfg = resolve(join(options.cwd, ".omp", "config.yml"));
    if (!paths.includes(projectCfg)) {
      paths.push(projectCfg);
    }
  }

  return paths;
}

/**
 * Load effective `skills.hotSkills` allowlist across layered config files.
 * Later files that explicitly declare `skills.hotSkills` override earlier ones;
 * files that omit `skills.hotSkills` leave the earlier list intact.
 */
export function loadHotSkills(options?: SkillCatalogOptions): string[] | undefined {
  if (options?.hotSkills !== undefined) {
    return options.hotSkills.map((s) => s.trim()).filter(Boolean);
  }
  const paths = options?.configPaths ?? resolveConfigPaths(options);
  let effective: string[] | undefined;
  for (const cfgPath of paths) {
    if (!cfgPath || !existsSync(cfgPath)) continue;
    try {
      const raw = readFileSync(cfgPath, "utf-8");
      const parsed = parseHotSkillsFromYaml(raw);
      if (parsed !== undefined) {
        effective = parsed;
      }
    } catch {
      // Unreadable config layer is ignored rather than crashing session startup.
    }
  }
  return effective;
}

/**
 * Split identifiers including kebab-case, snake_case, and CamelCase into lowercase tokens.
 */
export function tokenizeIdentifier(text: string): string[] {
  const splitCamel = text
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2");
  const rawTokens = splitCamel.toLowerCase().split(/[^a-z0-9]+/);
  const out: string[] = [];
  const seen = new Set<string>();
  for (const tok of rawTokens) {
    if (!tok || seen.has(tok)) continue;
    seen.add(tok);
    out.push(tok);
  }
  return out;
}

function extractTriggerText(skill: SkillEntry): string {
  const parts: string[] = [];
  if (Array.isArray(skill.triggers)) {
    for (const t of skill.triggers) {
      if (typeof t === "string" && t.trim()) parts.push(t.trim());
    }
  }
  const metaTriggers = skill.metadata?.triggers;
  if (Array.isArray(metaTriggers)) {
    for (const t of metaTriggers) {
      if (typeof t === "string" && t.trim()) parts.push(t.trim());
    }
  } else if (typeof metaTriggers === "string" && metaTriggers.trim()) {
    parts.push(metaTriggers.trim());
  }
  const desc = skill.description ?? "";
  const match = TRIGGER_SPLIT_RE.exec(desc);
  if (match && match.index >= 0) {
    parts.push(desc.slice(match.index));
  }
  return parts.join(" ").toLowerCase();
}

interface IndexedSkill {
  readonly nameLower: string;
  readonly descLower: string;
  readonly triggerLower: string;
  readonly nameTokens: readonly string[];
}

const SKILL_INDEX_CACHE = new WeakMap<SkillEntry, IndexedSkill>();

function isAlphaNumCode(code: number): boolean {
  return (
    (code >= 48 && code <= 57) || // 0-9
    (code >= 97 && code <= 122) // a-z
  );
}

function hasWholeWord(haystack: string, needle: string): boolean {
  if (!needle) return false;
  let idx = haystack.indexOf(needle);
  while (idx !== -1) {
    const beforeOk = idx === 0 || !isAlphaNumCode(haystack.charCodeAt(idx - 1));
    const afterIdx = idx + needle.length;
    const afterOk = afterIdx === haystack.length || !isAlphaNumCode(haystack.charCodeAt(afterIdx));
    if (beforeOk && afterOk) return true;
    idx = haystack.indexOf(needle, idx + 1);
  }
  return false;
}

function getIndexedSkill(skill: SkillEntry): IndexedSkill {
  const cached = SKILL_INDEX_CACHE.get(skill);
  if (cached) return cached;
  const indexed: IndexedSkill = {
    nameLower: skill.name.toLowerCase(),
    descLower: (skill.description ?? "").toLowerCase(),
    triggerLower: extractTriggerText(skill),
    nameTokens: tokenizeIdentifier(skill.name),
  };
  SKILL_INDEX_CACHE.set(skill, indexed);
  return indexed;
}

function scoreSkill(
  skill: SkillEntry,
  normalizedQuery: string,
  queryTokens: readonly string[],
): number {
  const { nameLower, descLower, triggerLower, nameTokens } = getIndexedSkill(skill);

  let score = 0;

  if (nameLower === normalizedQuery) {
    score += 120;
  } else if (nameLower.startsWith(normalizedQuery)) {
    score += 70;
  } else if (nameLower.includes(normalizedQuery)) {
    score += 50;
  }

  if (triggerLower && triggerLower.includes(normalizedQuery)) {
    score += 35;
  } else if (descLower.includes(normalizedQuery)) {
    score += 20;
  }

  let matchedTokens = 0;
  for (const qt of queryTokens) {
    let tokenScore = 0;

    if (nameTokens.includes(qt)) {
      tokenScore = 28;
    } else if (nameTokens.some((nt) => nt.startsWith(qt) || (qt.length >= 3 && nt.includes(qt)))) {
      tokenScore = 16;
    } else if (nameLower.includes(qt)) {
      tokenScore = 12;
    }

    if (tokenScore < 15 && triggerLower && triggerLower.includes(qt)) {
      tokenScore = Math.max(tokenScore, hasWholeWord(triggerLower, qt) ? 15 : 10);
    }

    if (tokenScore < 11 && descLower.includes(qt)) {
      tokenScore = Math.max(tokenScore, hasWholeWord(descLower, qt) ? 11 : 5);
    }

    if (tokenScore > 0) {
      matchedTokens += 1;
      score += tokenScore;
    }
  }

  if (queryTokens.length > 1 && matchedTokens === queryTokens.length) {
    score += 20;
  }

  return score;
}

/**
 * In-process `<2 ms` search over all loaded skills (names, descriptions, and trigger phrases).
 */
export function searchSkills(
  skills: readonly SkillEntry[],
  query: string,
  opts?: { limit?: number; hiddenNames?: ReadonlySet<string> },
): SkillMatch[] {
  const rawLimit = typeof opts?.limit === "number" && Number.isFinite(opts.limit)
    ? Math.trunc(opts.limit)
    : DEFAULT_LIMIT;
  const limit = Math.max(1, Math.min(rawLimit, MAX_LIMIT));
  const normalizedQuery = query.trim().toLowerCase();
  const hiddenNames = opts?.hiddenNames;

  if (!normalizedQuery) {
    return [...skills]
      .sort((a, b) => a.name.localeCompare(b.name))
      .slice(0, limit)
      .map((s) => ({
        name: s.name,
        handle: `skill://${s.name}`,
        description: s.description ?? "",
        score: 1,
        hidden: s.hide === true || hiddenNames?.has(s.name) === true,
        ...(s.source ? { source: s.source } : {}),
      }));
  }

  const queryTokens = tokenizeIdentifier(normalizedQuery);
  const scored: SkillMatch[] = [];

  for (const skill of skills) {
    const score = scoreSkill(skill, normalizedQuery, queryTokens);
    if (score <= 0) continue;
    scored.push({
      name: skill.name,
      handle: `skill://${skill.name}`,
      description: skill.description ?? "",
      score,
      hidden: skill.hide === true || hiddenNames?.has(skill.name) === true,
      ...(skill.source ? { source: skill.source } : {}),
    });
  }

  scored.sort((a, b) => b.score - a.score || a.name.localeCompare(b.name));
  return scored.slice(0, limit);
}

function buildFindSkillsParameters(pi: SkillCatalogAPI): unknown {
  const Type = pi.typebox?.Type;
  if (Type?.Object && Type.String && Type.Number && Type.Boolean && Type.Optional) {
    return Type.Object({
      query: Type.String({
        description:
          "Search keywords, topic, or trigger phrase to match against loaded skill names, descriptions, and triggers (empty string lists available skills).",
      }),
      limit: Type.Optional(
        Type.Number({
          description: "Maximum number of matching skills to return (1-25, default 8).",
          minimum: 1,
          maximum: MAX_LIMIT,
        }),
      ),
      unhide_top: Type.Optional(
        Type.Boolean({
          description:
            "When true, unhide the top matched skill in the active session via ctx.unhideSkill(name).",
        }),
      ),
    });
  }

  return {
    type: "object",
    properties: {
      query: {
        type: "string",
        description:
          "Search keywords, topic, or trigger phrase to match against loaded skill names, descriptions, and triggers (empty string lists available skills).",
      },
      limit: {
        type: "integer",
        minimum: 1,
        maximum: MAX_LIMIT,
        default: DEFAULT_LIMIT,
        description: "Maximum number of matching skills to return (1-25, default 8).",
      },
      unhide_top: {
        type: "boolean",
        default: false,
        description:
          "When true, unhide the top matched skill in the active session via ctx.unhideSkill(name).",
      },
    },
    required: ["query"],
  };
}

function formatSearchOutput(
  query: string,
  matches: readonly SkillMatch[],
  totalSkills: number,
  unhiddenName: string | undefined,
): string {
  if (matches.length === 0) {
    return `No skills matched "${query}" (searched ${totalSkills} loaded skills).`;
  }
  const lines = matches.map((m) => {
    const tag = m.hidden ? " [cold]" : " [hot]";
    const desc = m.description.replace(/\s+/g, " ").trim();
    const snippet = desc.length > 180 ? `${desc.slice(0, 177)}...` : desc;
    return `- ${m.handle}${tag}${snippet ? ` — ${snippet}` : ""}`;
  });
  const header = query.trim()
    ? `Matched ${matches.length} of ${totalSkills} skills for "${query.trim()}":`
    : `Listing ${matches.length} of ${totalSkills} loaded skills:`;
  const footer = unhiddenName
    ? `\nUnhidden top match: ${unhiddenName} (load via read("skill://${unhiddenName}")).`
    : `\nLoad any skill directly via read("skill://<name>").`;
  return `${header}\n${lines.join("\n")}${footer}`;
}

export function createSkillCatalogExtension(options?: SkillCatalogOptions) {
  return function skillCatalogExtension(pi: ExtensionAPI): void {
    const api = pi as SkillCatalogAPI;
    const hiddenByExtension = new Set<string>();

    const applyHotSkillFilter = async (ctx: ExtensionContext): Promise<void> => {
      const skillCtx = ctx as SkillCatalogContext;
      const skills = Array.isArray(skillCtx.skills) ? skillCtx.skills : [];
      if (skills.length === 0 || typeof skillCtx.hideSkill !== "function") {
        return;
      }

      const hotSkills = loadHotSkills({
        ...options,
        cwd: options?.cwd ?? (typeof ctx.cwd === "string" ? ctx.cwd : undefined),
      });
      if (hotSkills === undefined) {
        return;
      }

      const hotSet = new Set(hotSkills.map((name) => name.toLowerCase()));
      hiddenByExtension.clear();

      for (const skill of skills) {
        if (!skill?.name) continue;
        if (!hotSet.has(skill.name.toLowerCase())) {
          try {
            await skillCtx.hideSkill(skill.name);
            hiddenByExtension.add(skill.name);
          } catch {
            // Never fail session startup on an individual skill hide error.
          }
        }
      }
    };

    pi.on("session_start", async (_event, ctx) => {
      await applyHotSkillFilter(ctx);
    });

    pi.on("session_switch", async (_event, ctx) => {
      await applyHotSkillFilter(ctx);
    });

    if (typeof api.registerTool === "function") {
      api.registerTool({
        name: "find_skills",
        label: "Find Skills",
        description:
          "Search all loaded local skills (including cold/hidden skills) by name, description, or trigger phrases in-process (<2 ms). Returns matching skill://<name> handles and optionally unhides the top match for this session.",
        parameters: buildFindSkillsParameters(api),
        approval: "read",
        loadMode: "essential",
        async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
          const startedAt = performance.now();
          const skillCtx = ctx as SkillCatalogContext;
          const skills = Array.isArray(skillCtx.skills) ? skillCtx.skills : [];
          const query = typeof params?.query === "string" ? params.query : "";
          const limit = typeof params?.limit === "number" ? params.limit : DEFAULT_LIMIT;
          const unhideTop = Boolean(params?.unhide_top ?? params?.unhideTop);

          const matches = searchSkills(skills, query, {
            limit,
            hiddenNames: hiddenByExtension,
          });

          let unhiddenName: string | undefined;
          if (
            unhideTop &&
            matches.length > 0 &&
            typeof skillCtx.unhideSkill === "function"
          ) {
            const top = matches[0];
            if (top.hidden) {
              try {
                await skillCtx.unhideSkill(top.name);
                hiddenByExtension.delete(top.name);
                top.hidden = false;
                unhiddenName = top.name;
              } catch {
                // Keep search result intact even if unhideSkill throws.
              }
            }
          }

          const elapsedMs = Number((performance.now() - startedAt).toFixed(3));
          return {
            content: [
              {
                type: "text",
                text: formatSearchOutput(query, matches, skills.length, unhiddenName),
              },
            ],
            details: {
              query,
              totalSkills: skills.length,
              matches,
              unhidden: unhiddenName ?? null,
              elapsedMs,
            },
          };
        },
      });
    }
  };
}

export default function skillCatalogExtension(pi: ExtensionAPI): void {
  createSkillCatalogExtension()(pi);
}
