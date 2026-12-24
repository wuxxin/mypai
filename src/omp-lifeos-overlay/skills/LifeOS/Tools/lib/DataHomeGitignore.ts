/**
 * DataHomeGitignore.ts — MyPAI modular helper for private LifeOS data-home `.gitignore` rules.
 *
 * Keeps host-specific ignore rules and data-home-rooted rendering (`USER/` prefixing + `.omp/`)
 * isolated from stock `skills/LifeOS/Tools/InstallEngine.ts` while inheriting all stock rules
 * (including v10's `MEMORY/STATVS/` Replay record exclusion).
 */

const GLOBAL_PATTERNS = new Set([
  "*.env",
  "*.env.*",
  "!*.env.example",
  "node_modules/",
  "*.log",
  "*.bak",
  ".DS_Store",
  // Editor and temp junk: never authored content, so global (no `USER/` prefix).
  "*.tmp",
  "*~",
  "*.swp",
  "\\#*\\#",
  "__pycache__/",
  "Thumbs.db",
]);

/** Extra ephemeral/runtime patterns specific to this host's LifeOS data-home layout. */
export const MYPAI_USER_DATA_EXTRA_RULES = `# --- Host-specific runtime & perpetual append-only logs (MyPAI) ---
[Dd]aemon/
/Backups/
/CUSTOMIZATIONS/SKILLS/*/runs/
ERRATA/*.jsonl
STATE/current.json
CONDUIT/events/
CONDUIT/state.json
CONDUIT/daily/
MEMORY/LEDGER/archive/
MEMORY/LEDGER/cortex-events.jsonl
MEMORY/UPGRADES/.state.json
MEMORY/UPGRADES/.stale-cache.json
MEMORY/UPGRADES/records/
*.bak
# --- Editor & temp junk (global) ---
*.tmp
*~
*.swp
\\#*\\#
__pycache__/
Thumbs.db
`;
// `#` at the start of a gitignore line is a comment, so autosave files need escaped hashes.

/** Merge stock `USER_DATA_GITIGNORE` with MyPAI host extras (deduplicating identical rules). */
export function buildUserDataGitignore(stockRules: string): string {
  const existing = new Set(
    stockRules
      .split("\n")
      .map((line) => line.trim())
      .filter((line) => line && !line.startsWith("#")),
  );
  const extraLines = MYPAI_USER_DATA_EXTRA_RULES.trimEnd()
    .split("\n")
    .filter((line) => {
      const trimmed = line.trim();
      return !trimmed || trimmed.startsWith("#") || !existing.has(trimmed);
    });
  return `${stockRules.trimEnd()}\n\n${extraLines.join("\n")}\n`;
}

/**
 * Render the `.gitignore` for a data-home-rooted repo (`<configDir>/.gitignore`,
 * where `USER/` sits one level below the repo root) directly from the combined rules.
 */
export function renderDataHomeGitignore(combinedRules: string): string {
  const lines = combinedRules
    .trimEnd()
    .split("\n")
    .map((line) => {
      const trimmed = line.trim();
      if (!trimmed || trimmed.startsWith("#") || GLOBAL_PATTERNS.has(trimmed)) return line;
      if (trimmed.startsWith("!")) {
        const rest = trimmed.slice(1);
        return rest.startsWith("/") ? `!/USER${rest}` : `!USER/${rest}`;
      }
      if (trimmed.startsWith("/")) return `/USER${trimmed}`;
      return `USER/${trimmed}`;
    });
  return [
    "# Generated from skills/LifeOS/Tools/InstallEngine.ts + lib/DataHomeGitignore.ts.",
    "# Repo root is the LifeOS data home; USER/ rules are prefixed automatically.",
    "",
    "# --- Harness profile overlay copies (canonical in ~/.omp/agent/) ---",
    "/.omp/",
    "",
    "# --- Root-level runtime, migration backup & local Work Board artifacts ---",
    "/.lifeos-migration-backups/",
    "/WORK/",
    "/RELAY/bridge/",
    "",
    ...lines,
    "",
  ].join("\n");
}
