// Shared manifest, diff, apply, and privacy-scan engine for src/omp-lifeos-overlay.
import { createHash } from "node:crypto";
import { copyFileSync, existsSync, lstatSync, mkdirSync, readdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";

export const OVERLAY_ROOT = resolve(import.meta.dir, "..");
export const DEFAULT_MANIFEST_PATH = join(OVERLAY_ROOT, "canonical-manifest.sha256.json");
export const DEFAULT_LIVE_ROOT = join(homedir(), ".claude");

export const PLACEHOLDER_RE = /\{{1,2}[A-Z0-9_]+(?:\.[A-Z0-9_]+)*\}{1,2}/g;

export interface ManifestEntry {
  sha256: string;
  bytes: number;
  has_placeholders: boolean;
}

export interface CanonicalManifest {
  schema_version: 1;
  lifeos_version: string;
  upstream_commit: string;
  generated_at: string;
  file_count: number;
  files: Record<string, ManifestEntry>;
}

export interface DiffIssue {
  path: string;
  kind: "overlay_drift" | "untracked_mod" | "untracked_add" | "missing" | "stale_overlay";
  detail?: string;
}

export interface DiffReport {
  manifest_version: string;
  elapsed_ms: number;
  counts: {
    stock_match: number;
    overlay_match: number;
    rendered: number;
    runtime_ignored: number;
    overlay_drift: number;
    untracked_mod: number;
    untracked_add: number;
    missing: number;
    stale_overlay: number;
  };
  rendered_paths: string[];
  overlay_paths: string[];
  issues: DiffIssue[];
}

const SKIP_DIR_NAMES = new Set(["node_modules", ".git", ".bin", ".next"]);

// Subtrees relative to ~/.claude (or stock install/) that hold build artifacts,
// symlinks to USER_DATA, or upstream staging payloads rather than installed LifeOS source.
const SKIP_REL_PREFIXES = [
  "LIFEOS/USER/",
  "LIFEOS/MEMORY/",
  "LIFEOS/PULSE/Observability/out/",
  "LIFEOS/STATUSLINE/fast/target/",
  "skills/LifeOS/install/",
];

const MANAGED_SUBDIRS = ["LIFEOS", "hooks", "skills"] as const;
const MANAGED_ROOT_FILES = ["package.json", "CLAUDE.template.md"] as const;

export function isSkippedRelPath(relPath: string): boolean {
  const norm = relPath.replaceAll("\\", "/");
  for (const prefix of SKIP_REL_PREFIXES) {
    const bare = prefix.slice(0, -1);
    if (norm === bare || norm.startsWith(prefix)) return true;
  }
  return false;
}

export function isRuntimeIgnored(relPath: string): boolean {
  const norm = relPath.replaceAll("\\", "/");
  if (norm === "bun.lock" || norm.endsWith("/bun.lock")) return true;
  if (norm.endsWith(".tsbuildinfo") || norm.endsWith(".db-shm") || norm.endsWith(".db-wal")) return true;
  if (norm.startsWith("LIFEOS/PULSE/state/")) return true;
  if (norm === "LIFEOS/PULSE/Performance/aggregator-state.json") return true;
  if (norm === "CLAUDE.md") return true;
  return false;
}

export function sha256Buffer(buf: Buffer): string {
  return createHash("sha256").update(buf).digest("hex");
}

export function sha256File(filePath: string): string {
  return sha256Buffer(readFileSync(filePath));
}

export function hasPlaceholders(text: string): boolean {
  PLACEHOLDER_RE.lastIndex = 0;
  return PLACEHOLDER_RE.test(text);
}

export function isRenderedOnly(stockText: string, liveText: string): boolean {
  const parts = stockText
    .split(PLACEHOLDER_RE)
    .map((s) => s.replace(/[.*+?^${}()|[\]\\]/g, String.raw`\$&`));
  if (parts.length < 2) return false;
  return new RegExp("^" + parts.join("[\\s\\S]*?") + "$").test(liveText);
}

export function walkManagedTree(root: string, prefix: string): string[] {
  const startDir = join(root, prefix);
  if (!existsSync(startDir)) return [];
  const out: string[] = [];

  function recurse(relDir: string): void {
    const fullDir = join(root, relDir);
    let entries;
    try {
      entries = readdirSync(fullDir, { withFileTypes: true });
    } catch {
      return;
    }
    for (const entry of entries) {
      if (SKIP_DIR_NAMES.has(entry.name)) continue;
      if (entry.name.endsWith(".db-shm") || entry.name.endsWith(".db-wal")) continue;
      const rel = `${relDir}/${entry.name}`;
      if (isSkippedRelPath(rel)) continue;
      const fullPath = join(root, rel);
      const lst = lstatSync(fullPath);
      if (lst.isSymbolicLink()) continue;
      if (lst.isDirectory()) {
        recurse(rel);
      } else if (lst.isFile()) {
        out.push(rel);
      }
    }
  }

  recurse(prefix);
  return out;
}

export function resolveInstallRoot(stockDir: string): string {
  const nested = join(stockDir, "LifeOS", "install");
  if (existsSync(join(nested, "LIFEOS"))) return nested;
  const direct = join(stockDir, "install");
  if (existsSync(join(direct, "LIFEOS"))) return direct;
  if (existsSync(join(stockDir, "LIFEOS"))) return stockDir;
  throw new Error(`Could not locate LifeOS install/ payload under ${stockDir}`);
}

export function generateCanonicalManifest(
  stockDir: string,
  opts: { version?: string; commit?: string } = {},
): CanonicalManifest {
  const installRoot = resolveInstallRoot(stockDir);
  const versionPath = join(installRoot, "LIFEOS", "VERSION");
  const detectedVersion = existsSync(versionPath) ? readFileSync(versionPath, "utf8").trim() : "unknown";
  const relPaths: string[] = [];

  for (const sub of MANAGED_SUBDIRS) {
    relPaths.push(...walkManagedTree(installRoot, sub));
  }
  for (const rootFile of MANAGED_ROOT_FILES) {
    const full = join(installRoot, rootFile);
    if (existsSync(full) && statSync(full).isFile()) relPaths.push(rootFile);
  }
  relPaths.sort();

  const files: Record<string, ManifestEntry> = {};
  for (const rel of relPaths) {
    const full = join(installRoot, rel);
    const buf = readFileSync(full);
    const isText = !buf.includes(0);
    files[rel] = {
      sha256: sha256Buffer(buf),
      bytes: buf.length,
      has_placeholders: isText ? hasPlaceholders(buf.toString("utf8")) : false,
    };
  }

  return {
    schema_version: 1,
    lifeos_version: opts.version ?? detectedVersion,
    upstream_commit: opts.commit ?? "unknown",
    generated_at: new Date().toISOString(),
    file_count: relPaths.length,
    files,
  };
}

export function listOverlayFiles(overlayRoot: string = OVERLAY_ROOT): string[] {
  const out: string[] = [];
  for (const sub of MANAGED_SUBDIRS) {
    out.push(...walkManagedTree(overlayRoot, sub));
  }
  out.sort();
  return out;
}

export function diffAgainstManifest(opts: {
  manifest: CanonicalManifest;
  liveRoot: string;
  overlayRoot: string;
  stockDir?: string;
}): DiffReport {
  const started = performance.now();
  const { manifest, liveRoot, overlayRoot, stockDir } = opts;
  const installRoot = stockDir ? resolveInstallRoot(stockDir) : null;

  const overlayFiles = new Set(listOverlayFiles(overlayRoot));
  const counts: DiffReport["counts"] = {
    stock_match: 0,
    overlay_match: 0,
    rendered: 0,
    runtime_ignored: 0,
    overlay_drift: 0,
    untracked_mod: 0,
    untracked_add: 0,
    missing: 0,
    stale_overlay: 0,
  };
  const rendered_paths: string[] = [];
  const overlay_paths: string[] = [];
  const issues: DiffIssue[] = [];

  // 1. Check stale overlays (shadow copies byte-identical to stock).
  for (const rel of overlayFiles) {
    const stockEntry = manifest.files[rel];
    if (stockEntry && sha256File(join(overlayRoot, rel)) === stockEntry.sha256) {
      counts.stale_overlay++;
      issues.push({ path: rel, kind: "stale_overlay", detail: "shadow copy is byte-identical to canonical stock" });
    }
  }

  // 2. Verify all manifest entries against live tree + overlay.
  const manifestPaths = Object.keys(manifest.files).sort();
  for (const rel of manifestPaths) {
    if (rel === "CLAUDE.template.md") continue; // rendered onto CLAUDE.md
    if (isRuntimeIgnored(rel)) {
      counts.runtime_ignored++;
      continue;
    }

    const entry = manifest.files[rel];
    const livePath = join(liveRoot, rel);
    if (!existsSync(livePath)) {
      counts.missing++;
      issues.push({ path: rel, kind: "missing" });
      continue;
    }

    const liveSha = sha256File(livePath);
    if (overlayFiles.has(rel)) {
      const overlaySha = sha256File(join(overlayRoot, rel));
      if (liveSha === overlaySha) {
        counts.overlay_match++;
        overlay_paths.push(rel);
      } else {
        counts.overlay_drift++;
        issues.push({ path: rel, kind: "overlay_drift", detail: "live file differs from overlay shadow copy" });
      }
      continue;
    }

    if (liveSha === entry.sha256) {
      counts.stock_match++;
      continue;
    }

    // LIFEOS/VERSION differs only by trailing newline between tag and installer output.
    if (rel === "LIFEOS/VERSION" && readFileSync(livePath, "utf8").trim() === manifest.lifeos_version) {
      counts.runtime_ignored++;
      continue;
    }

    if (entry.has_placeholders) {
      if (installRoot) {
        const stockPath = join(installRoot, rel);
        if (existsSync(stockPath) && isRenderedOnly(readFileSync(stockPath, "utf8"), readFileSync(livePath, "utf8"))) {
          counts.rendered++;
          rendered_paths.push(rel);
          continue;
        }
        // Check if CONSTITUTION.md differs only by frontmatter last_reviewed + placeholders.
        if (
          rel === "LIFEOS/CONSTITUTION.md" &&
          existsSync(stockPath) &&
          isRenderedOnly(
            readFileSync(stockPath, "utf8").replace(/^last_reviewed:.*$/m, "last_reviewed: {{LAST_REVIEWED}}"),
            readFileSync(livePath, "utf8"),
          )
        ) {
          counts.rendered++;
          rendered_paths.push(rel);
          continue;
        }
        counts.untracked_mod++;
        issues.push({
          path: rel,
          kind: "untracked_mod",
          detail: "differs from stock beyond placeholder substitution",
        });
        continue;
      }
      counts.rendered++;
      rendered_paths.push(rel);
      continue;
    }

    counts.untracked_mod++;
    issues.push({ path: rel, kind: "untracked_mod", detail: "differs from canonical manifest with no overlay shadow" });
  }

  // 3. Scan live tree for additions not in manifest.
  const liveFiles: string[] = [];
  for (const sub of MANAGED_SUBDIRS) {
    liveFiles.push(...walkManagedTree(liveRoot, sub));
  }
  liveFiles.sort();

  for (const rel of liveFiles) {
    if (rel in manifest.files) continue;
    if (isRuntimeIgnored(rel)) {
      counts.runtime_ignored++;
      continue;
    }
    if (overlayFiles.has(rel)) {
      const liveSha = sha256File(join(liveRoot, rel));
      const overlaySha = sha256File(join(overlayRoot, rel));
      if (liveSha === overlaySha) {
        counts.overlay_match++;
        overlay_paths.push(rel);
      } else {
        counts.overlay_drift++;
        issues.push({ path: rel, kind: "overlay_drift", detail: "live added file differs from overlay shadow copy" });
      }
      continue;
    }
    counts.untracked_add++;
    issues.push({ path: rel, kind: "untracked_add", detail: "present in live tree but absent from manifest and overlay" });
  }

  return {
    manifest_version: manifest.lifeos_version,
    elapsed_ms: Math.round((performance.now() - started) * 10) / 10,
    counts,
    rendered_paths,
    overlay_paths,
    issues,
  };
}

export interface PrivacyHit {
  path: string;
  tag: string;
}

const GENERIC_CI_USERS = new Set([
  "runner",
  "root",
  "ubuntu",
  "ci",
  "github",
  "actions",
  "vscode",
  "codespace",
  "node",
  "user",
  "admin",
  "build",
  "builder",
]);

export function scanOverlayPrivacy(
  overlayRoot: string = OVERLAY_ROOT,
  extraDenyTerms: string[] = [],
): PrivacyHit[] {
  const user = (process.env.USER ?? "").trim();
  const home = homedir();
  const patterns: Array<[RegExp, string]> = [
    [/\bsk-[A-Za-z0-9]{16,}/g, "secret:sk-"],
    [/\bghp_[A-Za-z0-9]{20,}/g, "secret:ghp_"],
  ];
  if (home && home.length > 5) {
    patterns.push([new RegExp(home.replace(/[.*+?^${}()|[\]\\]/g, String.raw`\$&`), "g"), "path:home"]);
  }
  if (user && user.length >= 3 && !GENERIC_CI_USERS.has(user.toLowerCase())) {
    patterns.push([new RegExp(`\\b${user.replace(/[.*+?^${}()|[\]\\]/g, String.raw`\$&`)}\\b`, "g"), "user:env"]);
  }
  for (const term of extraDenyTerms) {
    const trimmed = term.trim();
    if (!trimmed) continue;
    patterns.push([new RegExp(`\\b${trimmed.replace(/[.*+?^${}()|[\]\\]/g, String.raw`\$&`)}\\b`, "gi"), `term:${trimmed}`]);
  }

  const hits: PrivacyHit[] = [];
  for (const rel of listOverlayFiles(overlayRoot)) {
    if (!/\.(md|ts|tsx|js|json|css|sh|yaml|yml|toml)$/.test(rel)) continue;
    const text = readFileSync(join(overlayRoot, rel), "utf8");
    for (const [re, tag] of patterns) {
      re.lastIndex = 0;
      if (re.test(text)) hits.push({ path: rel, tag });
    }
  }
  return hits;
}

export function applyOverlayToLive(opts: {
  overlayRoot: string;
  liveRoot: string;
  dryRun?: boolean;
  backupDir?: string;
}): { copied: string[]; unchanged: string[]; backedUp: string[] } {
  const copied: string[] = [];
  const unchanged: string[] = [];
  const backedUp: string[] = [];

  for (const rel of listOverlayFiles(opts.overlayRoot)) {
    const src = join(opts.overlayRoot, rel);
    const dst = join(opts.liveRoot, rel);
    const srcSha = sha256File(src);
    if (existsSync(dst) && sha256File(dst) === srcSha) {
      unchanged.push(rel);
      continue;
    }
    if (!opts.dryRun) {
      if (existsSync(dst) && opts.backupDir) {
        const bak = join(opts.backupDir, rel);
        mkdirSync(dirname(bak), { recursive: true });
        copyFileSync(dst, bak);
        backedUp.push(rel);
      }
      mkdirSync(dirname(dst), { recursive: true });
      copyFileSync(src, dst);
    }
    copied.push(rel);
  }
  return { copied, unchanged, backedUp };
}

export function captureLiveToOverlay(opts: {
  relPaths: string[];
  liveRoot: string;
  overlayRoot: string;
  dryRun?: boolean;
}): { captured: string[]; missing: string[] } {
  const captured: string[] = [];
  const missing: string[] = [];
  const liveRootResolved = resolve(opts.liveRoot);
  const overlayRootResolved = resolve(opts.overlayRoot);
  for (const raw of opts.relPaths) {
    const rel = raw.replace(/^\/+/, "");
    if (!rel || rel.split(/[\\/]/).includes("..")) {
      throw new Error(`Invalid relative path (escapes root): ${raw}`);
    }
    const src = resolve(liveRootResolved, rel);
    const dst = resolve(overlayRootResolved, rel);
    if (
      !(src === liveRootResolved || src.startsWith(liveRootResolved + "/")) ||
      !(dst === overlayRootResolved || dst.startsWith(overlayRootResolved + "/"))
    ) {
      throw new Error(`Invalid relative path (escapes root): ${raw}`);
    }
    if (!existsSync(src)) {
      missing.push(rel);
      continue;
    }
    if (!opts.dryRun) {
      mkdirSync(dirname(dst), { recursive: true });
      copyFileSync(src, dst);
    }
    captured.push(rel);
  }
  return { captured, missing };
}

export function writeManifest(path: string, manifest: CanonicalManifest): void {
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, JSON.stringify(manifest, null, 2) + "\n", "utf8");
}

export function readManifest(path: string): CanonicalManifest {
  return JSON.parse(readFileSync(path, "utf8")) as CanonicalManifest;
}
