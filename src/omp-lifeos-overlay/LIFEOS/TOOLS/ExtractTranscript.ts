#!/usr/bin/env bun

/**
 * @version 1.5.0-overlay
 * ExtractTranscript.ts
 *
 * CLI tool for extracting transcripts from audio/video files using an
 * OpenAI-compatible Whisper API (defaults to local router http://localhost:21080/v1).
 * Part of LifeOS's extracttranscript skill.
 *
 * Usage:
 *   bun ExtractTranscript.ts <file-or-folder> [options]
 *
 * Examples:
 *   bun ExtractTranscript.ts audio.m4a
 *   bun ExtractTranscript.ts video.mp4 --format srt
 *   bun ExtractTranscript.ts ~/Podcasts/ --batch
 */

import { existsSync, statSync, readdirSync, mkdirSync, readFileSync } from "fs";
import { join, basename, extname, dirname } from "path";
import { writeFile } from "fs/promises";
import { CROSS_VENDOR } from "./models";

const DEFAULT_LOCAL_BASE_URL = "http://localhost:21080/v1";
const DEFAULT_LOCAL_STT_MODEL = "whisper-1";

// Supported audio/video formats
const SUPPORTED_FORMATS = [
  ".m4a",
  ".mp3",
  ".wav",
  ".flac",
  ".ogg",
  ".mp4",
  ".mpeg",
  ".mpga",
  ".webm",
];

// Output formats
const OUTPUT_FORMATS = ["txt", "json", "srt", "vtt"];

export interface Options {
  format: string;
  batch: boolean;
  outputDir?: string;
  language?: string;
  model?: string;
  baseUrl?: string;
}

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

/**
 * Parse command line arguments
 */
function parseArgs(): { path: string; options: Options } {
  const args = process.argv.slice(2);

  if (args.length === 0) {
    console.error("Error: No file or folder path provided");
    console.log("\nUsage: bun ExtractTranscript.ts <file-or-folder> [options]");
    console.log("\nOptions:");
    console.log("  --format <format>    Output format (txt, json, srt, vtt) [default: txt]");
    console.log("  --language <lang>    Optional ISO-639-1 language hint (default: auto)");
    console.log("  --model <model>      STT model id [default: whisper-1 on local router]");
    console.log("  --base-url <url>     Override STT API base URL");
    console.log("  --batch              Process all files in folder");
    console.log("  --output <dir>       Output directory [default: same as input]");
    console.log("\nEnvironment:");
    console.log("  LIFEOS_TRANSCRIBE_BASE_URL / OPENAI_BASE_URL  Base URL [default: http://localhost:21080/v1]");
    console.log("  OPENAI_API_KEY                                Required only for remote OpenAI endpoints");
    process.exit(1);
  }

  const path = args[0];
  const options: Options = {
    format: "txt",
    batch: false,
  };

  for (let i = 1; i < args.length; i++) {
    const arg = args[i];

    if (arg === "--format" && i + 1 < args.length) {
      const format = args[i + 1];
      if (!OUTPUT_FORMATS.includes(format)) {
        console.error(
          `Error: Invalid format "${format}". Must be one of: ${OUTPUT_FORMATS.join(", ")}`,
        );
        process.exit(1);
      }
      options.format = format;
      i++;
    } else if (arg === "--batch") {
      options.batch = true;
    } else if (arg === "--output" && i + 1 < args.length) {
      options.outputDir = args[i + 1];
      i++;
    } else if (arg === "--language" && i + 1 < args.length) {
      options.language = args[i + 1];
      i++;
    } else if (arg === "--model" && i + 1 < args.length) {
      options.model = args[i + 1];
      i++;
    } else if (arg === "--base-url" && i + 1 < args.length) {
      options.baseUrl = args[i + 1];
      i++;
    }
  }

  return { path, options };
}

function isSupportedFile(filePath: string): boolean {
  const ext = extname(filePath).toLowerCase();
  return SUPPORTED_FORMATS.includes(ext);
}

function getFilesFromDirectory(dirPath: string): string[] {
  const files: string[] = [];

  try {
    const entries = readdirSync(dirPath);

    for (const entry of entries) {
      const fullPath = join(dirPath, entry);
      const stat = statSync(fullPath);

      if (stat.isFile() && isSupportedFile(fullPath)) {
        files.push(fullPath);
      }
    }
  } catch (error) {
    console.error(`Error reading directory: ${error}`);
    process.exit(1);
  }

  return files;
}

function getFileSizeMB(filePath: string): number {
  const stats = statSync(filePath);
  return stats.size / (1024 * 1024);
}

async function transcribeFile(
  filePath: string,
  options: Options,
  config: TranscribeEndpointConfig,
): Promise<string> {
  console.log(`\nTranscribing: ${basename(filePath)}`);

  const fileSizeMB = getFileSizeMB(filePath);
  console.log(`File size: ${fileSizeMB.toFixed(2)} MB`);

  if (fileSizeMB > 25) {
    throw new Error(
      `File size (${fileSizeMB.toFixed(2)} MB) exceeds 25MB single-request limit. Run \`bun SplitAndTranscribe.ts "${filePath}" ${options.format}\`, which chunks the file and transcribes each part.`,
    );
  }

  console.log(`Format: ${options.format}`);
  console.log(`Endpoint: ${config.baseUrl} (model=${config.model})`);

  try {
    const transcript = await transcribeAudioHttp(filePath, options.format, config, {
      language: options.language,
    });
    console.log("✓ Transcription complete");
    return transcript;
  } catch (error: unknown) {
    const message = error instanceof Error ? error.message : String(error);
    throw new Error(`Transcription failed: ${message}`);
  }
}

async function saveTranscript(
  filePath: string,
  transcript: string,
  options: Options,
): Promise<string> {
  const outputDir = options.outputDir || dirname(filePath);
  if (!existsSync(outputDir)) {
    mkdirSync(outputDir, { recursive: true });
  }
  const baseName = basename(filePath, extname(filePath));
  const outputPath = join(outputDir, `${baseName}.${options.format}`);
  await writeFile(outputPath, transcript, "utf-8");
  return outputPath;
}

function calculateCost(fileSizeMB: number, isLocal: boolean): string {
  if (isLocal) return "$0.000 (local)";
  const estimatedCost = fileSizeMB * 0.006;
  return `$${estimatedCost.toFixed(3)}`;
}

async function main() {
  const { path, options } = parseArgs();
  const config = resolveTranscribeConfig(process.env, {
    baseUrl: options.baseUrl,
    model: options.model,
  });

  if (!config.isLocal && !config.apiKey) {
    console.error(`Error: OPENAI_API_KEY is required for non-local endpoint ${config.baseUrl}`);
    process.exit(1);
  }

  if (!existsSync(path)) {
    console.error(`Error: Path does not exist: ${path}`);
    process.exit(1);
  }

  const stat = statSync(path);
  let files: string[];

  if (stat.isDirectory()) {
    if (!options.batch) {
      console.error(
        "Error: Path is a directory. Use --batch flag to process all files in folder.",
      );
      process.exit(1);
    }

    console.log(`Processing directory: ${path}`);
    files = getFilesFromDirectory(path);

    if (files.length === 0) {
      console.error("Error: No supported audio/video files found in directory");
      console.log(`Supported formats: ${SUPPORTED_FORMATS.join(", ")}`);
      process.exit(1);
    }

    console.log(`Found ${files.length} file(s) to transcribe`);
  } else if (stat.isFile()) {
    if (!isSupportedFile(path)) {
      console.error(`Error: Unsupported file format: ${extname(path)}`);
      console.log(`Supported formats: ${SUPPORTED_FORMATS.join(", ")}`);
      process.exit(1);
    }
    files = [path];
  } else {
    console.error(`Error: Path is neither a file nor a directory: ${path}`);
    process.exit(1);
  }

  const totalSizeMB = files.reduce((sum, file) => sum + getFileSizeMB(file), 0);
  const estimatedCost = calculateCost(totalSizeMB, config.isLocal);

  console.log(`\nTotal size: ${totalSizeMB.toFixed(2)} MB`);
  console.log(`Estimated cost: ${estimatedCost}\n`);

  const results: Array<{ file: string; output: string }> = [];
  const errors: Array<{ file: string; error: string }> = [];

  for (const file of files) {
    try {
      const transcript = await transcribeFile(file, options, config);
      const outputPath = await saveTranscript(file, transcript, options);
      results.push({ file, output: outputPath });
      console.log(`✓ Saved to: ${outputPath}`);
    } catch (error) {
      const errorMsg = error instanceof Error ? error.message : String(error);
      errors.push({ file: basename(file), error: errorMsg });
      console.error(`✗ Failed to transcribe ${basename(file)}: ${errorMsg}`);
    }
  }

  console.log(`\n${"=".repeat(60)}`);
  console.log("Transcription complete!");
  console.log(`Successfully processed: ${results.length}/${files.length} files`);
  if (errors.length > 0) {
    console.log(`Failed: ${errors.length} files`);
  }
  console.log(`${"=".repeat(60)}`);

  if (results.length > 0) {
    console.log("\nOutput files:");
    results.forEach(({ output }) => console.log(`  - ${output}`));
  }

  if (errors.length > 0) {
    console.log("\nErrors:");
    errors.forEach(({ file, error }) => console.log(`  - ${file}: ${error}`));
    process.exit(1);
  }
}

if (import.meta.main) {
  main().catch((error) => {
    console.error(`Fatal error: ${error}`);
    process.exit(1);
  });
}
