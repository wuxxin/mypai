#!/usr/bin/env bun
/**
 * lifeos-overlay.ts — Apply, capture, and privacy-scan LifeOS shadow overlay files.
 *
 * Usage:
 *   bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --apply [--dry-run] [--backup-dir <dir>] [--live <dir>]
 *   bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --capture <relpath...> [--dry-run] [--live <dir>]
 *   bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --privacy-scan [--deny-term <term>...]
 */
import { join } from "node:path";
import {
  DEFAULT_LIVE_ROOT,
  OVERLAY_ROOT,
  applyOverlayToLive,
  captureLiveToOverlay,
  scanOverlayPrivacy,
} from "./lib.ts";

function parseArgs(argv: string[]) {
  const opts = {
    mode: "" as "" | "apply" | "capture" | "privacy-scan",
    dryRun: false,
    liveRoot: DEFAULT_LIVE_ROOT,
    overlayRoot: OVERLAY_ROOT,
    backupDir: "" as string,
    capturePaths: [] as string[],
    denyTerms: (process.env.LIFEOS_PRIVACY_DENY_TERMS ?? "")
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean),
  };

  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--apply") opts.mode = "apply";
    else if (a === "--capture") opts.mode = "capture";
    else if (a === "--privacy-scan") opts.mode = "privacy-scan";
    else if (a === "--dry-run") opts.dryRun = true;
    else if (a === "--live" && argv[i + 1]) opts.liveRoot = argv[++i];
    else if (a === "--overlay" && argv[i + 1]) opts.overlayRoot = argv[++i];
    else if (a === "--backup-dir" && argv[i + 1]) opts.backupDir = argv[++i];
    else if (a === "--deny-term" && argv[i + 1]) opts.denyTerms.push(argv[++i]);
    else if (a === "--help" || a === "-h") {
      console.log(
        [
          "Usage:",
          "  bun lifeos-overlay.ts --apply [--dry-run] [--backup-dir <dir>] [--live <dir>]",
          "  bun lifeos-overlay.ts --capture <relpath...> [--dry-run] [--live <dir>]",
          "  bun lifeos-overlay.ts --privacy-scan [--deny-term <term>...]",
        ].join("\n"),
      );
      process.exit(0);
    } else if (opts.mode === "capture" && !a.startsWith("-")) {
      opts.capturePaths.push(a);
    } else {
      console.error(`Unknown argument: ${a}`);
      process.exit(2);
    }
  }
  return opts;
}

const opts = parseArgs(process.argv.slice(2));

if (!opts.mode) {
  console.error("Specify one of: --apply, --capture <paths...>, --privacy-scan");
  process.exit(2);
}

if (opts.mode === "apply") {
  const stamp = new Date().toISOString().replaceAll(":", "-").replace(/\..+$/, "");
  const backupDir = opts.backupDir || join(opts.liveRoot, ".lifeos-overlay-backups", `mypai-${stamp}`);
  const res = applyOverlayToLive({
    overlayRoot: opts.overlayRoot,
    liveRoot: opts.liveRoot,
    dryRun: opts.dryRun,
    backupDir,
  });
  console.log(
    `${opts.dryRun ? "[dry-run] " : ""}apply: copied=${res.copied.length} unchanged=${res.unchanged.length} backed_up=${res.backedUp.length}`,
  );
  for (const rel of res.copied) console.log(`  + ${rel}`);
  process.exit(0);
}

if (opts.mode === "capture") {
  if (opts.capturePaths.length === 0) {
    console.error("--capture requires at least one relative path (e.g. LIFEOS/TOOLS/State.ts)");
    process.exit(2);
  }
  const res = captureLiveToOverlay({
    relPaths: opts.capturePaths,
    liveRoot: opts.liveRoot,
    overlayRoot: opts.overlayRoot,
    dryRun: opts.dryRun,
  });
  console.log(`${opts.dryRun ? "[dry-run] " : ""}capture: captured=${res.captured.length} missing=${res.missing.length}`);
  for (const rel of res.captured) console.log(`  + ${rel}`);
  for (const rel of res.missing) console.error(`  ! missing in live tree: ${rel}`);
  const hits = scanOverlayPrivacy(opts.overlayRoot, opts.denyTerms);
  if (hits.length > 0) {
    console.error(`Privacy scan flagged ${hits.length} hit(s):`);
    for (const h of hits) console.error(`  [${h.tag}] ${h.path}`);
    process.exit(1);
  }
  process.exit(res.missing.length > 0 ? 1 : 0);
}

const hits = scanOverlayPrivacy(opts.overlayRoot, opts.denyTerms);
if (hits.length === 0) {
  console.log("Privacy scan clean (0 hits).");
  process.exit(0);
}
console.error(`Privacy scan flagged ${hits.length} hit(s):`);
for (const h of hits) console.error(`  [${h.tag}] ${h.path}`);
process.exit(1);
