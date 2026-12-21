/**
 * local-speech.ts — MyPAI modular local OpenAI-compatible TTS helper for Pulse VoiceServer.
 *
 * Zero-dependency (uses Bun.TOML + native fetch): isolates host-specific local TTS
 * (local-router :21080 / kokoro, WAV-only), user-tier PULSE.user.toml [voice] overrides,
 * and PipeWire-verified Linux audio player ordering (pw-play -> paplay -> ffplay)
 * from stock LIFEOS/PULSE/VoiceServer/voice.ts and pulse.ts.
 */

import { existsSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

export const SPEECH_TIMEOUT_MS = 15_000;
export const DEFAULT_SPEECH_BASE = "http://localhost:21080/v1";
export const DEFAULT_SPEECH_MODEL = "kokoro";
export const DEFAULT_SPEECH_VOICE = "af_heart";

export interface LocalSpeechUserConfig {
  enabled?: boolean;
  speech_base_url?: string;
  speech_model?: string;
  speech_voice?: string;
  speech_speed?: number;
}

export interface LocalSpeechOptions {
  baseUrl: string;
  model: string;
  voice: string;
  speed?: number;
}

export interface LocalAudioPlayerSpec {
  cmd: string;
  buildArgs: (file: string, volume: number) => string[];
}

function scaleVolume(volume: number, max: number): number {
  if (!Number.isFinite(volume) || volume < 0) return max;
  return Math.min(max, Math.round(volume * max));
}

/**
 * PipeWire-verified Linux audio player order (pw-play -> paplay -> ffplay).
 * All three decode WAV and MP3 on PipeWire; mpg123 and aplay stall on this host.
 */
export function linuxAudioPlayerCandidates(): LocalAudioPlayerSpec[] {
  return [
    { cmd: "pw-play", buildArgs: (file) => [file] },
    {
      cmd: "paplay",
      buildArgs: (file, volume) => [`--volume=${scaleVolume(volume, 65536)}`, file],
    },
    {
      cmd: "ffplay",
      buildArgs: (file, volume) => [
        "-nodisp",
        "-autoexit",
        "-loglevel",
        "quiet",
        "-volume",
        String(scaleVolume(volume, 100)),
        file,
      ],
    },
  ];
}

function resolveLifeosDir(
  env: Record<string, string | undefined>,
  home: string,
): string {
  if (env.CLAUDE_CONFIG_DIR?.trim()) return join(env.CLAUDE_CONFIG_DIR.trim(), "LIFEOS");
  if (env.LIFEOS_DIR?.trim()) return env.LIFEOS_DIR.trim();
  return join(home, ".claude", "LIFEOS");
}

/**
 * Read machine-specific [voice] overrides directly from LIFEOS/USER/CONFIG/PULSE.user.toml
 * using Bun's built-in TOML parser so LIFEOS/PULSE/pulse.ts remains 100% stock.
 */
export function loadUserVoiceConfig(
  env: Record<string, string | undefined> = process.env,
  home: string = env.HOME ?? env.USERPROFILE ?? homedir(),
): LocalSpeechUserConfig {
  const userToml = join(resolveLifeosDir(env, home), "USER", "CONFIG", "PULSE.user.toml");
  if (!existsSync(userToml)) return {};
  try {
    const parsed = Bun.TOML.parse(readFileSync(userToml, "utf-8")) as { voice?: Record<string, unknown> };
    const v = parsed?.voice;
    if (!v || typeof v !== "object") return {};
    return {
      ...(typeof v.enabled === "boolean" ? { enabled: v.enabled } : {}),
      ...(typeof v.speech_base_url === "string" && v.speech_base_url.trim()
        ? { speech_base_url: v.speech_base_url.trim() }
        : {}),
      ...(typeof v.speech_model === "string" && v.speech_model.trim()
        ? { speech_model: v.speech_model.trim() }
        : {}),
      ...(typeof v.speech_voice === "string" && v.speech_voice.trim()
        ? { speech_voice: v.speech_voice.trim() }
        : {}),
      ...(typeof v.speech_speed === "number" && Number.isFinite(v.speech_speed) && v.speech_speed > 0
        ? { speech_speed: v.speech_speed }
        : {}),
    };
  } catch {
    return {};
  }
}

export function resolveLocalSpeechOptions(
  config: LocalSpeechUserConfig,
  env: Record<string, string | undefined> = process.env,
  overrideVoice?: string,
): LocalSpeechOptions {
  const rawBase =
    config.speech_base_url ||
    env.OPENAI_BASE_URL ||
    env.LLAMA_CPP_BASE_URL ||
    DEFAULT_SPEECH_BASE;
  const baseUrl = rawBase.replace(/\/+$/, "");
  const model = config.speech_model || DEFAULT_SPEECH_MODEL;
  const voice = overrideVoice || config.speech_voice || DEFAULT_SPEECH_VOICE;
  const speed =
    typeof config.speech_speed === "number" && Number.isFinite(config.speech_speed) && config.speech_speed > 0
      ? config.speech_speed
      : undefined;
  return { baseUrl, model, voice, ...(speed !== undefined ? { speed } : {}) };
}

/**
 * Synthesize WAV audio via an OpenAI-compatible local `/audio/speech` endpoint.
 */
export async function generateLocalSpeech(
  text: string,
  opts: LocalSpeechOptions,
  extras: { preprocess?: (raw: string) => string; fetchImpl?: typeof fetch } = {},
): Promise<Uint8Array> {
  const spoken = (extras.preprocess ? extras.preprocess(text) : text).trim();
  const body: Record<string, unknown> = {
    model: opts.model,
    input: spoken,
    voice: opts.voice,
    response_format: "wav",
  };
  if (opts.speed !== undefined) {
    body.speed = opts.speed;
  }

  const fetchFn = extras.fetchImpl ?? fetch;
  const res = await fetchFn(`${opts.baseUrl}/audio/speech`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Client-Id": "pulse",
    },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(SPEECH_TIMEOUT_MS),
  });
  if (!res.ok) {
    const detail = (await res.text().catch(() => "")).slice(0, 200);
    throw new Error(`local speech HTTP ${res.status}${detail ? `: ${detail}` : ""}`);
  }
  const bytes = new Uint8Array(await res.arrayBuffer());
  if (bytes.byteLength === 0) {
    throw new Error("local speech returned empty audio buffer");
  }
  return bytes;
}
