import { describe, expect, mock, test } from "bun:test";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const mockRoot = mkdtempSync(join(tmpdir(), "doctor-voice-root-"));

mock.module("../LIFEOS/TOOLS/lib/ForeignDataCheck", () => ({
  userDataRoot: () => join(mockRoot, "USER"),
}));
mock.module("../LIFEOS/TOOLS/lib/TreeWalk", () => ({
  treeWalk: () => [],
}));
mock.module("../LIFEOS/TOOLS/lib/DoctorPlatform", () => ({
  installHint: (_bin: string, hint: string) => hint,
  liveProbeTimeoutDetail: () => "timed out",
  liveProbeTimeoutMs: () => 5000,
}));
mock.module("../LIFEOS/TOOLS/SchedulerWatch", () => ({
  PAGER_OFF_DETAIL: "off",
  pagerChannel: () => ({ configured: false }),
  pagerDoctor: () => ({ configured: false, ok: true, detail: "off" }),
  readPagerFailure: () => null,
}));
mock.module("../LIFEOS/TOOLS/Paths", () => ({
  getClaudeDir: () => mockRoot,
  getLifeosDir: () => join(mockRoot, "LIFEOS"),
}));
mock.module("../LIFEOS/TOOLS/HookRegistry", () => ({
  membersOf: () => [],
  scriptsOf: () => [],
  stripComments: (s: string) => s,
}));
mock.module("../LIFEOS/TOOLS/LifeosUpgrade", () => ({
  hookCommandScript: () => null,
}));

const { CAPS, isLocalVoiceConfigured, probeLocalVoice } = await import(
  "../LIFEOS/TOOLS/Doctor.ts"
);

describe("Doctor.ts local :21080 voice probe", () => {
  test("isLocalVoiceConfigured defaults to true and respects PULSE.user.toml [voice] enabled = false", () => {
    const dir = mkdtempSync(join(tmpdir(), "doctor-voice-cfg-"));
    try {
      const env = { CLAUDE_CONFIG_DIR: dir };
      expect(isLocalVoiceConfigured(env)).toBe(true);

      const cfgDir = join(dir, "LIFEOS", "USER", "CONFIG");
      mkdirSync(cfgDir, { recursive: true });
      writeFileSync(join(cfgDir, "PULSE.user.toml"), "[voice]\nenabled = false\n");
      expect(isLocalVoiceConfigured(env)).toBe(false);

      writeFileSync(
        join(cfgDir, "PULSE.user.toml"),
        '[voice]\nenabled = true\nspeech_model = "kokoro"\n',
      );
      expect(isLocalVoiceConfigured(env)).toBe(true);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  test("probeLocalVoice succeeds on healthy :21080 /healthz payloads", async () => {
    // 1. Real local-router :21080 /healthz shape (backends.tts = "online" + backend_details.tts).
    const resRouter = await probeLocalVoice({
      env: {},
      routerUrl: "http://127.0.0.1:21080",
      fetchImpl: (async () =>
        Response.json({
          status: "ok",
          backends: { tts: "online", stt: "online" },
          backend_details: { tts: { online: true, status: "online", alias: "kokoro" } },
        })) as unknown as typeof fetch,
    });
    expect(resRouter).toEqual({
      ok: true,
      detail: "Local TTS ready via :21080 (kokoro)",
    });

    // 2. voice.initialized = true shape.
    const resVoice = await probeLocalVoice({
      env: {},
      routerUrl: "http://127.0.0.1:21080",
      fetchImpl: (async () =>
        Response.json({ voice: { initialized: true } })) as unknown as typeof fetch,
    });
    expect(resVoice.ok).toBe(true);
    expect(resVoice.detail).toContain(":21080");

    // 3. backends.tts = { status: "ok" } shape.
    const resObj = await probeLocalVoice({
      env: {},
      routerUrl: "http://127.0.0.1:21080",
      fetchImpl: (async () =>
        Response.json({ backends: { tts: { status: "ok" } } })) as unknown as typeof fetch,
    });
    expect(resObj.ok).toBe(true);
  });

  test("probeLocalVoice returns actionable failure when TTS backend is offline or :21080 is down", async () => {
    const offline = await probeLocalVoice({
      env: {},
      routerUrl: "http://127.0.0.1:21080",
      fetchImpl: (async () =>
        Response.json({
          status: "degraded",
          backends: { tts: "offline" },
          backend_details: { tts: { online: false, status: "offline", alias: "kokoro" } },
        })) as unknown as typeof fetch,
    });
    expect(offline.ok).toBe(false);
    expect(offline.detail).toContain("offline");
    expect(offline.fixCmd).toContain("local-tts.service");

    const http503 = await probeLocalVoice({
      env: {},
      routerUrl: "http://127.0.0.1:21080",
      fetchImpl: (async () => new Response("unavailable", { status: 503 })) as unknown as typeof fetch,
    });
    expect(http503.ok).toBe(false);
    expect(http503.detail).toContain("503");

    const down = await probeLocalVoice({
      env: {},
      routerUrl: "http://127.0.0.1:21080",
      fetchImpl: (async () => {
        throw new Error("Connection refused");
      }) as unknown as typeof fetch,
    });
    expect(down.ok).toBe(false);
    expect(down.detail).toContain("unreachable");
    expect(down.fixCmd).toContain("local-router.service");
  });

  test("CAPS voice entry probes local :21080 when ELEVENLABS_API_KEY is unset and preserves ElevenLabs when set", async () => {
    const voiceCap = CAPS.find((c) => c.id === "voice");
    expect(voiceCap).toBeDefined();

    const prevKey = process.env.ELEVENLABS_API_KEY;
    const prevRouter = process.env.LOCAL_ROUTER_URL;
    const server = Bun.serve({
      port: 0,
      fetch(req) {
        if (new URL(req.url).pathname === "/healthz") {
          return Response.json({
            status: "ok",
            backends: { tts: "online" },
            backend_details: { tts: { online: true, status: "online", alias: "kokoro" } },
          });
        }
        return new Response("not found", { status: 404 });
      },
    });

    try {
      // Without ELEVENLABS_API_KEY -> configured() is true, offline & network probes check local router.
      delete process.env.ELEVENLABS_API_KEY;
      process.env.LOCAL_ROUTER_URL = `http://127.0.0.1:${server.port}`;

      expect(voiceCap!.configured()).toBe(true);
      const offline = await voiceCap!.probeOffline();
      expect(offline.ok).toBe(true);
      expect(offline.detail).toContain(`:${server.port} (kokoro)`);

      const network = await voiceCap!.probeNetwork!();
      expect(network.ok).toBe(true);
      expect(network.detail).toContain(`:${server.port} (kokoro)`);

      // With ELEVENLABS_API_KEY set -> preserves stock ElevenLabs offline behavior.
      process.env.ELEVENLABS_API_KEY = "test-eleven-key";
      expect(voiceCap!.configured()).toBe(true);
      const elevenOffline = await voiceCap!.probeOffline();
      expect(elevenOffline).toEqual({ ok: true, detail: "ELEVENLABS_API_KEY configured" });
    } finally {
      server.stop(true);
      if (prevKey === undefined) delete process.env.ELEVENLABS_API_KEY;
      else process.env.ELEVENLABS_API_KEY = prevKey;
      if (prevRouter === undefined) delete process.env.LOCAL_ROUTER_URL;
      else process.env.LOCAL_ROUTER_URL = prevRouter;
      rmSync(mockRoot, { recursive: true, force: true });
    }
  });
});
