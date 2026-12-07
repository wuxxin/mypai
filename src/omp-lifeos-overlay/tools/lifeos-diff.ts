#!/usr/bin/env bun
/**
 * lifeos-diff.ts — Fast SHA-256 drift verifier and canonical manifest generator for LifeOS.
 *
 * Usage:
 *   bun src/omp-lifeos-overlay/tools/lifeos-diff.ts [--check] [--json] [--stock <dir>]
 *   bun src/omp-lifeos-overlay/tools/lifeos-diff.ts --generate-manifest <stock-dir> [--version <ver>] [--commit <sha>] [--out <path>]
 */
import { existsSync } from "node:fs";
import {
  DEFAULT_LIVE_ROOT,
  DEFAULT_MANIFEST_PATH,
  OVERLAY_ROOT,
  diffAgainstManifest,
  generateCanonicalManifest,
  readManifest,
  writeManifest,
} from "./lib.ts";

function parseArgs(argv: string[]) {
  const opts = {
    generateStockDir: "" as string,
    version: undefined as string | undefined,
    commit: undefined as string | undefined,
    manifestPath: DEFAULT_MANIFEST_PATH,
    liveRoot: DEFAULT_LIVE_ROOT,
    overlayRoot: OVERLAY_ROOT,
    stockDir: undefined as string | undefined,
    check: false,
    json: false,
  };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--generate-manifest" && argv[i + 1]) opts.generateStockDir = argv[++i];
    else if (a === "--version" && argv[i + 1]) opts.version = argv[++i];
    else if (a === "--commit" && argv[i + 1]) opts.commit = argv[++i];
    else if ((a === "--out" || a === "--manifest") && argv[i + 1]) opts.manifestPath = argv[++i];
    else if (a === "--live" && argv[i + 1]) opts.liveRoot = argv[++i];
    else if (a === "--overlay" && argv[i + 1]) opts.overlayRoot = argv[++i];
    else if (a === "--stock" && argv[i + 1]) opts.stockDir = argv[++i];
    else if (a === "--check") opts.check = true;
    else if (a === "--json") opts.json = true;
    else if (a === "--help" || a === "-h") {
      console.log(
        [
          "Usage:",
          "  bun lifeos-diff.ts [--check] [--json] [--manifest <path>] [--live <dir>] [--overlay <dir>] [--stock <dir>]",
          "  bun lifeos-diff.ts --generate-manifest <stock-dir> [--version <ver>] [--commit <sha>] [--out <path>]",
        ].join("\n"),
      );
      process.exit(0);
    } else {
      console.error(`Unknown argument: ${a}`);
      process.exit(2);
    }
  }
  return opts;
}

const opts = parseArgs(process.argv.slice(2));

if (opts.generateStockDir) {
  const manifest = generateCanonicalManifest(opts.generateStockDir, {
    version: opts.version,
    commit: opts.commit,
  });
  writeManifest(opts.manifestPath, manifest);
  if (opts.json) {
    console.log(
      JSON.stringify(
        {
          out: opts.manifestPath,
          lifeos_version: manifest.lifeos_version,
          upstream_commit: manifest.upstream_commit,
          file_count: manifest.file_count,
        },
        null,
        2,
      ),
    );
  } else {
    console.log(
      `Generated ${opts.manifestPath}: v${manifest.lifeos_version} (${manifest.upstream_commit.slice(0, 12)}), ${manifest.file_count} files`,
    );
  }
  process.exit(0);
}

if (!existsSync(opts.manifestPath)) {
  console.error(`Manifest not found: ${opts.manifestPath} (run --generate-manifest <stock-dir> first)`);
  process.exit(2);
}

const manifest = readManifest(opts.manifestPath);
const report = diffAgainstManifest({
  manifest,
  liveRoot: opts.liveRoot,
  overlayRoot: opts.overlayRoot,
  stockDir: opts.stockDir,
});

if (opts.json) {
  console.log(JSON.stringify(report, null, 2));
} else {
  const c = report.counts;
  console.log(
    `LifeOS v${report.manifest_version} diff (${report.elapsed_ms}ms): ` +
      `stock=${c.stock_match} overlay=${c.overlay_match} rendered=${c.rendered} runtime_ignored=${c.runtime_ignored} | ` +
      `issues=${report.issues.length} (overlay_drift=${c.overlay_drift} untracked_mod=${c.untracked_mod} untracked_add=${c.untracked_add} missing=${c.missing} stale_overlay=${c.stale_overlay})`,
  );
  if (report.issues.length > 0) {
    for (const issue of report.issues) {
      console.log(`  [${issue.kind}] ${issue.path}${issue.detail ? ` — ${issue.detail}` : ""}`);
    }
  }
}

if (opts.check && report.issues.length > 0) {
  process.exit(1);
}
