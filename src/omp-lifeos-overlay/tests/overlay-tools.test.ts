import { describe, expect, test } from "bun:test";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  applyOverlayToLive,
  captureLiveToOverlay,
  diffAgainstManifest,
  generateCanonicalManifest,
  isRenderedOnly,
  scanOverlayPrivacy,
} from "../tools/lib.ts";

function writeRel(root: string, rel: string, content: string): void {
  const full = join(root, rel);
  mkdirSync(join(full, ".."), { recursive: true });
  writeFileSync(full, content, "utf8");
}

describe("omp-lifeos-overlay SHA-256 manifest tools", () => {
  test("generateCanonicalManifest + diffAgainstManifest detect clean, rendered, overlay, drift, missing, add, and stale overlay", () => {
    const tmp = mkdtempSync(join(tmpdir(), "lifeos-overlay-tools-test-"));
    try {
      const stock = join(tmp, "stock");
      const live = join(tmp, "live");
      const overlay = join(tmp, "overlay");
      mkdirSync(overlay, { recursive: true });

      // Seed stock release tree under stock/LifeOS/install/
      writeRel(stock, "LifeOS/install/LIFEOS/VERSION", "8.761.0\n");
      writeRel(stock, "LifeOS/install/LIFEOS/TOOLS/Pure.ts", "export const a = 1;\n");
      writeRel(stock, "LifeOS/install/LIFEOS/TOOLS/Edited.ts", "export const b = 1;\n");
      writeRel(stock, "LifeOS/install/LIFEOS/TOOLS/Rendered.ts", "export const name = '{{PRINCIPAL_NAME}}';\n");
      writeRel(stock, "LifeOS/install/LIFEOS/TOOLS/Missing.ts", "export const m = 1;\n");
      writeRel(stock, "LifeOS/install/hooks/Keep.ts", "export const h = 1;\n");
      writeRel(stock, "LifeOS/install/skills/LifeOS/SKILL.md", "# Stock skill\n");
      writeRel(stock, "LifeOS/install/LIFEOS/PULSE/node_modules/pkg/index.js", "ignored\n");
      writeRel(stock, "LifeOS/install/LIFEOS/PULSE/Observability/out/index.html", "ignored\n");

      const manifest = generateCanonicalManifest(stock, { commit: "abc123" });
      expect(manifest.lifeos_version).toBe("8.761.0");
      expect(manifest.upstream_commit).toBe("abc123");
      expect(manifest.file_count).toBe(7);
      expect(manifest.files["LIFEOS/TOOLS/Rendered.ts"].has_placeholders).toBe(true);
      expect(manifest.files["LIFEOS/TOOLS/Pure.ts"].has_placeholders).toBe(false);

      // Seed live tree
      writeRel(live, "LIFEOS/VERSION", "8.761.0"); // no trailing newline -> runtime_ignored
      writeRel(live, "LIFEOS/TOOLS/Pure.ts", "export const a = 1;\n");
      writeRel(live, "LIFEOS/TOOLS/Edited.ts", "export const b = 2;\n");
      writeRel(live, "LIFEOS/TOOLS/Rendered.ts", "export const name = 'Alice';\n");
      writeRel(live, "hooks/Keep.ts", "export const h = 99;\n"); // untracked mod
      writeRel(live, "skills/LifeOS/SKILL.md", "# Stock skill\n");
      writeRel(live, "LIFEOS/PULSE/SessionTree/Sweep.ts", "// overlay added\n");
      writeRel(live, "LIFEOS/TOOLS/Extra.ts", "// untracked add\n");
      writeRel(live, "LIFEOS/TOOLS/bun.lock", "lock\n"); // runtime_ignored

      // Seed overlay shadow copies
      writeRel(overlay, "LIFEOS/TOOLS/Edited.ts", "export const b = 2;\n"); // synced overlay
      writeRel(overlay, "LIFEOS/PULSE/SessionTree/Sweep.ts", "// overlay added\n"); // synced overlay-added
      writeRel(overlay, "skills/LifeOS/SKILL.md", "# Stock skill\n"); // stale overlay (same as stock)

      const report = diffAgainstManifest({ manifest, liveRoot: live, overlayRoot: overlay, stockDir: stock });
      expect(report.counts.stock_match).toBe(1);
      expect(report.counts.overlay_match).toBe(3); // Edited.ts, Sweep.ts, SKILL.md
      expect(report.counts.rendered).toBe(1);
      expect(report.counts.runtime_ignored).toBe(2); // VERSION + bun.lock
      expect(report.counts.missing).toBe(1);
      expect(report.counts.untracked_mod).toBe(1);
      expect(report.counts.untracked_add).toBe(1);
      expect(report.counts.stale_overlay).toBe(1);
      expect(report.counts.overlay_drift).toBe(0);

      // Detect overlay_drift when live differs from overlay
      writeRel(live, "LIFEOS/TOOLS/Edited.ts", "export const b = 3;\n");
      const drifted = diffAgainstManifest({ manifest, liveRoot: live, overlayRoot: overlay });
      expect(drifted.counts.overlay_drift).toBe(1);
      expect(drifted.issues.some((i) => i.kind === "overlay_drift" && i.path === "LIFEOS/TOOLS/Edited.ts")).toBe(true);
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });

  test("applyOverlayToLive backs up overwritten files and captureLiveToOverlay + privacy scan work", () => {
    const tmp = mkdtempSync(join(tmpdir(), "lifeos-overlay-apply-test-"));
    try {
      const live = join(tmp, "live");
      const overlay = join(tmp, "overlay");
      const backup = join(tmp, "backup");

      writeRel(live, "LIFEOS/TOOLS/Foo.ts", "old\n");
      writeRel(overlay, "LIFEOS/TOOLS/Foo.ts", "new\n");

      const applied = applyOverlayToLive({ overlayRoot: overlay, liveRoot: live, backupDir: backup });
      expect(applied.copied).toEqual(["LIFEOS/TOOLS/Foo.ts"]);
      expect(applied.backedUp).toEqual(["LIFEOS/TOOLS/Foo.ts"]);
      expect(readFileSync(join(live, "LIFEOS/TOOLS/Foo.ts"), "utf8")).toBe("new\n");
      expect(readFileSync(join(backup, "LIFEOS/TOOLS/Foo.ts"), "utf8")).toBe("old\n");

      // Second apply is a no-op
      const second = applyOverlayToLive({ overlayRoot: overlay, liveRoot: live, backupDir: backup });
      expect(second.copied).toEqual([]);
      expect(second.unchanged).toEqual(["LIFEOS/TOOLS/Foo.ts"]);

      // Capture + privacy scan
      writeRel(live, "LIFEOS/TOOLS/SecretLeak.ts", "const k = 'sk-1234567890abcdef1234';\n");
      const cap = captureLiveToOverlay({
        relPaths: ["LIFEOS/TOOLS/SecretLeak.ts", "LIFEOS/TOOLS/Nope.ts"],
        liveRoot: live,
        overlayRoot: overlay,
      });
      expect(cap.captured).toEqual(["LIFEOS/TOOLS/SecretLeak.ts"]);
      expect(cap.missing).toEqual(["LIFEOS/TOOLS/Nope.ts"]);
      expect(existsSync(join(overlay, "LIFEOS/TOOLS/SecretLeak.ts"))).toBe(true);

      const hits = scanOverlayPrivacy(overlay, ["customterm"]);
      expect(hits.some((h) => h.tag === "secret:sk-" && h.path === "LIFEOS/TOOLS/SecretLeak.ts")).toBe(true);
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });

  test("isRenderedOnly verifies both placeholder shapes", () => {
    expect(isRenderedOnly("Hi {{PRINCIPAL_NAME}} from {DA_IDENTITY.NAME}!", "Hi Alice from Bob!")).toBe(true);
    expect(isRenderedOnly("Hi {{PRINCIPAL_NAME}}!", "Bye Alice!")).toBe(false);
    expect(isRenderedOnly("No placeholders here", "No placeholders here")).toBe(false);
  });
});
