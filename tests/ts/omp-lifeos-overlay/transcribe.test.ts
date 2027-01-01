import { describe, expect, mock, test } from "bun:test";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

mock.module("../../../src/omp-lifeos-overlay/LIFEOS/TOOLS/models", () => ({
  CROSS_VENDOR: { openaiTranscribe: "gpt-4o-transcribe" },
}));

const { resolveTranscribeConfig, transcribeAudioHttp } = await import(
  "../../../src/omp-lifeos-overlay/LIFEOS/TOOLS/lib/LocalTranscribe.ts"
);

describe("LocalTranscribe local Whisper routing", () => {
  test("resolveTranscribeConfig defaults to local :21080 whisper-1 without requiring OPENAI_API_KEY", () => {
    const cfg = resolveTranscribeConfig({});
    expect(cfg.baseUrl).toBe("http://localhost:21080/v1");
    expect(cfg.model).toBe("whisper-1");
    expect(cfg.isLocal).toBe(true);
    expect(cfg.apiKey).toBeUndefined();
  });

  test("resolveTranscribeConfig honors explicit remote endpoint and OPENAI_API_KEY", () => {
    const cfg = resolveTranscribeConfig({
      OPENAI_BASE_URL: "https://api.openai.com/v1/",
      OPENAI_API_KEY: "sk-test-token",
    });
    expect(cfg.baseUrl).toBe("https://api.openai.com/v1");
    expect(cfg.isLocal).toBe(false);
    expect(cfg.apiKey).toBe("sk-test-token");
  });

  test("transcribeAudioHttp posts multipart FormData to /audio/transcriptions and unwraps text/json", async () => {
    const dir = mkdtempSync(join(tmpdir(), "lifeos-transcribe-test-"));
    try {
      const audio = join(dir, "sample.wav");
      writeFileSync(audio, Buffer.from("RIFF0000WAVEfmt "));

      let capturedUrl = "";
      let capturedModel = "";
      let capturedFormat = "";
      let capturedAuth: string | null = null;

      const mockFetch = (async (input: string | URL | Request, init?: RequestInit) => {
        capturedUrl = String(input);
        const headers = new Headers(init?.headers);
        capturedAuth = headers.get("authorization");
        const body = init?.body as FormData;
        capturedModel = String(body.get("model"));
        capturedFormat = String(body.get("response_format"));
        return new Response(JSON.stringify({ text: "hello local whisper" }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }) as typeof fetch;

      const cfg = resolveTranscribeConfig({});
      const out = await transcribeAudioHttp(audio, "txt", cfg, { language: "de", fetchImpl: mockFetch });
      expect(out).toBe("hello local whisper");
      expect(capturedUrl).toBe("http://localhost:21080/v1/audio/transcriptions");
      expect(capturedModel).toBe("whisper-1");
      expect(capturedFormat).toBe("text");
      expect(capturedAuth).toBeNull();

      await expect(
        transcribeAudioHttp(audio, "txt", cfg, { language: "invalid", fetchImpl: mockFetch }),
      ).rejects.toThrow("ISO-639-1");
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });
});
