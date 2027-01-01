import { describe, expect, mock, test } from "bun:test";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const mockRoot = mkdtempSync(join(tmpdir(), "doctor-voice-root-"));

mock.module("../../../src/omp-lifeos-overlay/LIFEOS/TOOLS/lib/ForeignDataCheck", () => ({
  userDataRoot: () => join(mockRoot, "USER"),
}));
mock.module("../../../src/omp-lifeos-overlay/LIFEOS/TOOLS/lib/TreeWalk", () => ({
  treeWalk: () => [],
}));
mock.module("../../../src/omp-lifeos-overlay/LIFEOS/TOOLS/lib/DoctorPlatform", () => ({
  installHint: (_bin: string, hint: string) => hint,
  liveProbeTimeoutDetail: () => "timed out",
  liveProbeTimeoutMs: () => 5000,
}));
mock.module("../../../src/omp-lifeos-overlay/LIFEOS/TOOLS/SchedulerWatch", () => ({
  PAGER_OFF_DETAIL: "off",
  pagerChannel: () => ({ configured: false }),
  pagerDoctor: () => ({ configured: false, ok: true, detail: "off" }),
  readPagerFailure: () => null,
}));
mock.module("../../../src/omp-lifeos-overlay/LIFEOS/TOOLS/Paths", () => ({
  getClaudeDir: () => mockRoot,
  getLifeosDir: () => join(mockRoot, "LIFEOS"),
}));
mock.module("../../../src/omp-lifeos-overlay/LIFEOS/TOOLS/HookRegistry", () => ({
  membersOf: () => [],
  scriptsOf: () => [],
  stripComments: (s: string) => s,
}));
mock.module("../../../src/omp-lifeos-overlay/LIFEOS/TOOLS/LifeosUpgrade", () => ({
  hookCommandScript: () => null,
}));

const { CAPS, isLocalVoiceConfigured, probeHeadlessAgy, probeLocalVoice } = await import(
  "../../../src/omp-lifeos-overlay/LIFEOS/TOOLS/Doctor.ts"
);
const { DEFAULT_SPEECH_MODEL, resolveLocalSpeechOptions } = await import(
  "../../../src/omp-lifeos-overlay/LIFEOS/PULSE/VoiceServer/local-speech.ts"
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

  test("resolveLocalSpeechOptions prefers LOCAL_ROUTER_BASE_URL over OPENAI_BASE_URL and defaults model to tts", () => {
    expect(DEFAULT_SPEECH_MODEL).toBe("tts");
    expect(
      resolveLocalSpeechOptions({}, {
        LOCAL_ROUTER_BASE_URL: "http://127.0.0.1:21080/v1/",
        OPENAI_BASE_URL: "http://127.0.0.1:29999/v1",
      }),
    ).toMatchObject({
      baseUrl: "http://127.0.0.1:21080/v1",
      model: "tts",
    });
    expect(
      resolveLocalSpeechOptions({}, {
        OPENAI_BASE_URL: "http://127.0.0.1:21081/v1",
      }),
    ).toMatchObject({
      baseUrl: "http://127.0.0.1:21081/v1",
      model: "tts",
    });
  });

  test("probeLocalVoice strips trailing /v1 from LOCAL_ROUTER_BASE_URL and OPENAI_BASE_URL", async () => {
    const requestedUrls: string[] = [];
    const res = await probeLocalVoice({
      env: { LOCAL_ROUTER_BASE_URL: "http://127.0.0.1:21080/v1/" },
      fetchImpl: (async (url: string | URL | Request) => {
        requestedUrls.push(String(url));
        return Response.json({ backends: { tts: "online" } });
      }) as unknown as typeof fetch,
    });
    expect(requestedUrls).toEqual(["http://127.0.0.1:21080/healthz"]);
    expect(res).toEqual({
      ok: true,
      detail: "Local TTS ready via :21080 (tts)",
    });

    requestedUrls.length = 0;
    const resFallback = await probeLocalVoice({
      env: { OPENAI_BASE_URL: "http://127.0.0.1:21080/v1" },
      fetchImpl: (async (url: string | URL | Request) => {
        requestedUrls.push(String(url));
        return Response.json({ backends: { tts: "online" } });
      }) as unknown as typeof fetch,
    });
    expect(requestedUrls).toEqual(["http://127.0.0.1:21080/healthz"]);
    expect(resFallback.ok).toBe(true);
  });

  test("CAPS voice entry probes local :21080 when ELEVENLABS_API_KEY is unset and preserves ElevenLabs when set", async () => {
    const voiceCap = CAPS.find((c) => c.id === "voice");
    expect(voiceCap).toBeDefined();

    const prevKey = process.env.ELEVENLABS_API_KEY;
    const prevRouter = process.env.LOCAL_ROUTER_BASE_URL;
    const server = Bun.serve({
      port: 0,
      fetch(req) {
        if (new URL(req.url).pathname === "/healthz") {
          return Response.json({
            status: "ok",
            backends: { tts: "online" },
            backend_details: { tts: { online: true, status: "online", alias: "tts" } },
          });
        }
        return new Response("not found", { status: 404 });
      },
    });

    try {
      // Without ELEVENLABS_API_KEY -> configured() is true, offline & network probes check local router.
      delete process.env.ELEVENLABS_API_KEY;
      process.env.LOCAL_ROUTER_BASE_URL = `http://127.0.0.1:${server.port}/v1`;

      expect(voiceCap!.configured()).toBe(true);
      const offline = await voiceCap!.probeOffline();
      expect(offline.ok).toBe(true);
      expect(offline.detail).toContain(`:${server.port} (tts)`);

      const network = await voiceCap!.probeNetwork!();
      expect(network.ok).toBe(true);
      expect(network.detail).toContain(`:${server.port} (tts)`);

      // With ELEVENLABS_API_KEY set -> preserves stock ElevenLabs offline behavior.
      process.env.ELEVENLABS_API_KEY = "test-eleven-key";
      expect(voiceCap!.configured()).toBe(true);
      const elevenOffline = await voiceCap!.probeOffline();
      expect(elevenOffline).toEqual({ ok: true, detail: "ELEVENLABS_API_KEY configured" });
    } finally {
      server.stop(true);
      if (prevKey === undefined) delete process.env.ELEVENLABS_API_KEY;
      else process.env.ELEVENLABS_API_KEY = prevKey;
      if (prevRouter === undefined) delete process.env.LOCAL_ROUTER_BASE_URL;
      else process.env.LOCAL_ROUTER_BASE_URL = prevRouter;
      rmSync(mockRoot, { recursive: true, force: true });
    }
  });
});

describe("Doctor.ts headless-agy probe", () => {
  test("probeHeadlessAgy succeeds when agy-call --probe returns ok JSON", async () => {
    const calls: Array<{ cmd: string[]; timeoutMs: number }> = [];
    const res = await probeHeadlessAgy({
      timeoutMs: 12_000,
      whichImpl: () => true,
      runImpl: async (cmd, timeoutMs) => {
        calls.push({ cmd, timeoutMs });
        return {
          code: 0,
          out: JSON.stringify({ ok: true, sandbox: "mypai", models_count: 5, duration_ms: 210 }),
        };
      },
    });
    expect(calls).toEqual([{ cmd: ["agy-call", "--probe", "--probe-timeout", "12"], timeoutMs: 12_000 }]);
    expect(res).toEqual({
      ok: true,
      detail: "headless-agy ready in mypai (5 models, 210ms)",
    });
  });

  test("probeHeadlessAgy fails fast with actionable fixCmd on missing binary, error, or timeout", async () => {
    const missing = await probeHeadlessAgy({
      whichImpl: () => false,
      runImpl: async () => {
        throw new Error("should not run when binary is absent");
      },
    });
    expect(missing.ok).toBe(false);
    expect(missing.detail).toContain("not on PATH");
    expect(missing.fixCmd).toContain("agy-call --probe");

    const failed = await probeHeadlessAgy({
      whichImpl: () => true,
      runImpl: async () => ({
        code: 1,
        out: JSON.stringify({ ok: false, error: "sandbox socket unreachable" }),
      }),
    });
    expect(failed.ok).toBe(false);
    expect(failed.detail).toContain("sandbox socket unreachable");
    expect(failed.fixCmd).toContain("mypai-dbus-secrets-proxy.service");

    const timedOut = await probeHeadlessAgy({
      timeoutMs: 10_000,
      whichImpl: () => true,
      runImpl: async () => ({ code: 124, out: "" }),
    });
    expect(timedOut.ok).toBe(false);
    expect(timedOut.detail).toContain("timed out after 10s");

    const cap = CAPS.find((c) => c.id === "headless-agy");
    expect(cap).toBeDefined();
    expect(cap!.fixCmd).toContain("agy-call --probe");
  });
});
