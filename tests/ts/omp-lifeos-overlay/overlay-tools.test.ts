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
} from "../../../src/omp-lifeos-overlay/tools/lib.ts";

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

  test("CONSTITUTION.md rendered-only check tolerates last_reviewed frontmatter update", () => {
    const tmp = mkdtempSync(join(tmpdir(), "lifeos-constitution-test-"));
    try {
      const stock = join(tmp, "stock");
      const live = join(tmp, "live");
      const overlay = join(tmp, "overlay");
      mkdirSync(overlay, { recursive: true });

      writeRel(stock, "LifeOS/install/LIFEOS/VERSION", "10.0.311.1\n");
      writeRel(
        stock,
        "LifeOS/install/LIFEOS/CONSTITUTION.md",
        "---\nlast_reviewed: 2026-12-01\n---\nHello {{PRINCIPAL_NAME}}\n",
      );

      const manifest = generateCanonicalManifest(stock, { commit: "0a2eed363621" });
      writeRel(live, "LIFEOS/VERSION", "10.0.311.1");
      writeRel(
        live,
        "LIFEOS/CONSTITUTION.md",
        "---\nlast_reviewed: 2026-12-21\n---\nHello Alice\n",
      );

      const report = diffAgainstManifest({ manifest, liveRoot: live, overlayRoot: overlay, stockDir: stock });
      expect(report.counts.rendered).toBe(1);
      expect(report.issues.length).toBe(0);
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});

describe("modular host-owned overlay helpers", () => {
  test("EvidenceRoots discovers git repos up to depth 3 and skips archive/submodules/node_modules", async () => {
    const { discoverEvidenceRepos, resolveEvidenceRoots } = await import("../../../src/omp-lifeos-overlay/LIFEOS/TOOLS/lib/EvidenceRoots.ts");
    const tmp = mkdtempSync(join(tmpdir(), "lifeos-evidence-roots-test-"));
    try {
      mkdirSync(join(tmp, "code", "repo-a", ".git"), { recursive: true });
      mkdirSync(join(tmp, "code", "repo-a", "submodules", "nested", ".git"), { recursive: true });
      mkdirSync(join(tmp, "code", "old-backup", ".git"), { recursive: true });
      mkdirSync(join(tmp, "code", "my-archive", ".git"), { recursive: true });
      mkdirSync(join(tmp, "code", "node_modules", "pkg", ".git"), { recursive: true });
      mkdirSync(join(tmp, "health", "journal", ".git"), { recursive: true });

      const roots = resolveEvidenceRoots("/fallback", {
        LIFEOS_EVIDENCE_ROOTS: `${join(tmp, "code")}:${join(tmp, "health")}`,
      });
      expect(discoverEvidenceRepos(roots)).toEqual([
        join(tmp, "code", "repo-a"),
        join(tmp, "health", "journal"),
      ]);
      expect(resolveEvidenceRoots("/fallback", {})).toEqual(["/fallback"]);
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });

  test("DataHomeGitignore merges stock v10 rules (incl. MEMORY/STATVS/) and prefixes USER/ cleanly", async () => {
    const { buildUserDataGitignore, renderDataHomeGitignore } = await import(
      "../../../src/omp-lifeos-overlay/skills/LifeOS/Tools/lib/DataHomeGitignore.ts"
    );
    const stock = "CONFIG/CREDENTIALS/\n*.env\nMEMORY/STATVS/\nMEMORY/STATE/*\n!MEMORY/STATE/work.json\n";
    const combined = buildUserDataGitignore(stock);
    expect(combined).toContain("MEMORY/STATVS/");
    expect(combined).toContain("ERRATA/*.jsonl");

    const rendered = renderDataHomeGitignore(combined);
    expect(rendered).toContain("/.omp/");
    expect(rendered).toContain("/.lifeos-migration-backups/");
    expect(rendered).toContain("/WORK/");
    expect(rendered).toContain("/RELAY/bridge/");
    expect(rendered).toContain("USER/MEMORY/STATVS/");
    expect(rendered).toContain("!USER/MEMORY/STATE/work.json");
    expect(rendered).toContain("*.env\n");
    expect(rendered).toContain("*.tmp\n");
    expect(rendered).toContain("\\#*\\#\n");
    expect(rendered).toContain("__pycache__/\n");
    expect(rendered).toContain("/USER/Backups/");
  });

  test("local-speech resolves PULSE.user.toml [voice], PipeWire player order, and POSTs WAV request", async () => {
    const tmp = mkdtempSync(join(tmpdir(), "lifeos-local-speech-test-"));
    try {
      const {
        generateLocalSpeech,
        linuxAudioPlayerCandidates,
        loadUserVoiceConfig,
        resolveLocalSpeechOptions,
      } = await import("../../../src/omp-lifeos-overlay/LIFEOS/PULSE/VoiceServer/local-speech.ts");

      expect(linuxAudioPlayerCandidates().map((c) => c.cmd)).toEqual(["pw-play", "paplay", "ffplay"]);

      writeRel(
        tmp,
        "LIFEOS/USER/CONFIG/PULSE.user.toml",
        '[voice]\nspeech_voice = "df_eva"\nspeech_speed = 1.15\nspeech_model = "kokoro"\n',
      );
      const userCfg = loadUserVoiceConfig({ LIFEOS_DIR: join(tmp, "LIFEOS") });
      expect(userCfg).toEqual({ speech_voice: "df_eva", speech_speed: 1.15, speech_model: "kokoro" });

      const opts = resolveLocalSpeechOptions(userCfg, { OPENAI_BASE_URL: "http://localhost:21080/v1/" });
      expect(opts).toEqual({
        baseUrl: "http://localhost:21080/v1",
        model: "kokoro",
        voice: "df_eva",
        speed: 1.15,
      });

      let capturedBody: Record<string, unknown> | null = null;
      let capturedHeaders: Record<string, string> | null = null;
      const wav = await generateLocalSpeech("[warm] Hello world", opts, {
        preprocess: (s) => s.replace(/\[[^\]]+\]\s*/g, ""),
        fetchImpl: (async (_url: string | URL | Request, init?: RequestInit) => {
          capturedBody = JSON.parse(String(init?.body)) as Record<string, unknown>;
          capturedHeaders = (init?.headers ?? null) as Record<string, string> | null;
          return new Response(new Uint8Array([82, 73, 70, 70]), { status: 200 });
        }) as typeof fetch,
      });
      expect(wav.byteLength).toBe(4);
      expect(capturedHeaders).toEqual({
        "Content-Type": "application/json",
        "X-Client-Id": "pulse",
      });
      expect(capturedBody).toEqual({
        model: "kokoro",
        input: "Hello world",
        voice: "df_eva",
        response_format: "wav",
        speed: 1.15,
      });
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});
