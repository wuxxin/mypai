/**
 * EvidenceRoots.ts — MyPAI modular git-repo discovery helper for LIFEOS/TOOLS/StateEvidence.ts.
 *
 * Walks colon-separated LIFEOS_EVIDENCE_ROOTS (depth <= 3) for real `.git` repositories while
 * skipping vendored/backup subtrees (`old-*`, `*archive*`, `submodules/`, `node_modules/`).
 * Falls back to `fallbackDir` (stock `getClaudeDir()`) when LIFEOS_EVIDENCE_ROOTS is unset.
 */

import { existsSync, readdirSync } from "node:fs";
import { homedir } from "node:os";
import { basename, join } from "node:path";

const MAX_DEPTH = 3;
const SKIP_DIR = /^(?:node_modules|submodules|\.git|\.venv|venv|dist|build|target|__pycache__)$/;
const isCopyDir = (name: string): boolean => /^old-/i.test(name) || /archive/i.test(name);

function expandHome(p: string, home: string): string {
  if (p === "~") return home;
  if (p.startsWith("~/")) return join(home, p.slice(2));
  return p;
}

export function resolveEvidenceRoots(
  fallbackDir: string,
  env: Record<string, string | undefined> = process.env,
  home: string = env.HOME ?? homedir(),
): string[] {
  const raw = env.LIFEOS_EVIDENCE_ROOTS?.trim();
  if (!raw) return [fallbackDir];
  const roots = raw
    .split(":")
    .map((entry) => entry.trim())
    .filter(Boolean)
    .map((entry) => expandHome(entry, home));
  return roots.length > 0 ? roots : [fallbackDir];
}

export function discoverEvidenceRepos(
  roots: readonly string[],
  maxDepth: number = MAX_DEPTH,
): string[] {
  const found: string[] = [];
  const seen = new Set<string>();

  function walk(dir: string, depth: number): void {
    if (seen.has(dir) || !existsSync(dir)) return;
    seen.add(dir);
    if (existsSync(join(dir, ".git"))) {
      found.push(dir);
      return;
    }
    if (depth >= maxDepth) return;
    let entries;
    try {
      entries = readdirSync(dir, { withFileTypes: true });
    } catch {
      return;
    }
    for (const entry of entries) {
      if (!entry.isDirectory()) continue;
      if (SKIP_DIR.test(entry.name) || isCopyDir(entry.name)) continue;
      walk(join(dir, entry.name), depth + 1);
    }
  }

  for (const root of roots) {
    const name = basename(root);
    if (SKIP_DIR.test(name) || isCopyDir(name)) continue;
    walk(root, 0);
  }
  return found.sort();
}
