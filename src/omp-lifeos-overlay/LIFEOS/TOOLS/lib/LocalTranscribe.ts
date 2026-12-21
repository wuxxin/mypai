/**
 * LocalTranscribe.ts — MyPAI modular OpenAI-compatible local Whisper STT helper.
 *
 * Isolates local `:21080` Whisper HTTP transcription (Bun native `fetch` + `FormData`,
 * zero external `openai` SDK dependency) from stock `LIFEOS/TOOLS/ExtractTranscript.ts`
 * and `LIFEOS/TOOLS/SplitAndTranscribe.ts`, while honoring v10's ISO-639-1 `--language`.
 */

import { readFileSync } from "node:fs";
import { basename } from "node:path";
import { CROSS_VENDOR } from "../models";

export const DEFAULT_LOCAL_BASE_URL = "http://localhost:21080/v1";
export const DEFAULT_LOCAL_STT_MODEL = "whisper-1";
const ISO_639_1 = /^[a-z]{2}$/;

export interface TranscribeEndpointConfig {
  baseUrl: string;
  model: string;
  apiKey?: string;
  isLocal: boolean;
}

export function resolveTranscribeConfig(
  env: Record<string, string | undefined> = process.env,
  overrides: { baseUrl?: string; model?: string } = {},
): TranscribeEndpointConfig {
  const rawBase = (
    overrides.baseUrl ||
    env.LIFEOS_TRANSCRIBE_BASE_URL ||
    env.LOCAL_ROUTER_BASE_URL ||
    env.OPENAI_BASE_URL ||
    DEFAULT_LOCAL_BASE_URL
  ).replace(/\/+$/, "");
  const isLocal = /^https?:\/\/(localhost|127\.0\.0\.1|\[::1\])(?::\d+)?(\/|$)/i.test(rawBase);
  const model =
    overrides.model ||
    env.LIFEOS_TRANSCRIBE_MODEL ||
    (isLocal ? DEFAULT_LOCAL_STT_MODEL : CROSS_VENDOR.openaiTranscribe);
  const apiKey = env.OPENAI_API_KEY || undefined;
  return { baseUrl: rawBase, model, apiKey, isLocal };
}

/**
 * Transcribe a single audio file against an OpenAI-compatible /audio/transcriptions endpoint
 * using Bun's native fetch + FormData (no external `openai` npm package required).
 */
export async function transcribeAudioHttp(
  filePath: string,
  format: string,
  config: TranscribeEndpointConfig,
  opts: { language?: string; fetchImpl?: typeof fetch } = {},
): Promise<string> {
  if (opts.language !== undefined && !ISO_639_1.test(opts.language)) {
    throw new Error(`language must be a two-letter ISO-639-1 code (en, es, ru), got "${opts.language}"`);
  }
  const fetchFn = opts.fetchImpl ?? fetch;
  const responseFormat = format === "txt" ? "text" : format;
  const fileBuf = readFileSync(filePath);
  const form = new FormData();
  form.append("file", new File([fileBuf], basename(filePath)));
  form.append("model", config.model);
  form.append("response_format", responseFormat);
  if (opts.language) {
    form.append("language", opts.language);
  }

  const headers: Record<string, string> = {};
  if (config.apiKey) {
    headers.Authorization = `Bearer ${config.apiKey}`;
  }

  const url = `${config.baseUrl}/audio/transcriptions`;
  const resp = await fetchFn(url, {
    method: "POST",
    headers,
    body: form,
  });

  if (!resp.ok) {
    const body = await resp.text().catch(() => "");
    throw new Error(`HTTP ${resp.status} from ${url}: ${body || resp.statusText}`);
  }

  const contentType = resp.headers.get("content-type") ?? "";
  if (contentType.includes("application/json")) {
    const data = (await resp.json()) as Record<string, unknown>;
    if (format === "txt" && typeof data.text === "string") {
      return data.text;
    }
    return JSON.stringify(data, null, 2);
  }
  return await resp.text();
}
