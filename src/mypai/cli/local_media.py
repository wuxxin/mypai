"""CLI for local media & document extraction (``local-media``).

Directly imports and reuses ``LocalMediaClient`` (including ``extract_document``)
from ``mypai.media_client`` with zero duplicated HTTP or xberg logic.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import mimetypes
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

from mypai.cli.telemetry import TurnTelemetry, resolve_telemetry_source
from mypai.defaults import (
    DEFAULT_EMBED_MODEL,
    DEFAULT_IMAGE_MODEL,
    DEFAULT_STT_MODEL,
    DEFAULT_TTS_MODEL,
    DEFAULT_TTS_VOICE,
    normalize_router_base_url,
)
from mypai.http_clients import extract_openai_choice_text
from mypai.inference.dictation import (
    detect_transcript_language,
    strip_thinking_tags,
)
from mypai.media_client import (
    DEFAULT_DOCUMENT_MAX_CHARS,
    MAX_AUDIO_BYTES,
    LocalMediaClient,
)
from mypai.prompts import render_prompt_asset

DEFAULT_BRIEFING_CHAT_MODEL = "chat"
DEFAULT_BRIEFING_MAX_TOKENS = 2048
DEFAULT_CLI_STT_MODEL = DEFAULT_STT_MODEL
DEFAULT_CLI_TTS_MODEL = DEFAULT_TTS_MODEL
DEFAULT_CLI_EMBED_MODEL = DEFAULT_EMBED_MODEL
DEFAULT_CLI_IMAGE_MODEL = DEFAULT_IMAGE_MODEL
BRIEFING_DEFAULT_VOICES: dict[tuple[str, str], list[str]] = {
    ("de", "solo"): ["df_victoria"],
    ("de", "dialogue"): ["df_victoria", "dm_martin"],
    ("en", "solo"): ["af_heart"],
    ("en", "dialogue"): ["af_heart", "am_adam"],
}
ALLOWED_BRIEFING_FORMATS: frozenset[str] = frozenset({"mp3", "opus", "wav"})


def _add_common_flags(parser: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    default = argparse.SUPPRESS if suppress_defaults else None
    parser.add_argument(
        "--router-url",
        default=default,
        help="local-router base URL (default: $LOCAL_ROUTER_BASE_URL or canonical default)",
    )
    parser.add_argument(
        "--client-id",
        default=default,
        help="Router X-Client-Id header (default: $MYPAI_ROUTER_CLIENT_ID or omp)",
    )
    parser.add_argument(
        "--source",
        default=default,
        help="Provenance source label (default: $MYPAI_CALLER_SOURCE)",
    )
    parser.add_argument(
        "--parent-call-id",
        default=default,
        help="Parent turn telemetry call ID (default: $MYPAI_PARENT_CALL_ID)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=argparse.SUPPRESS if suppress_defaults else 120.0,
        help="Request/extraction timeout in seconds (default: 120)",
    )
    parser.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        default=argparse.SUPPRESS if suppress_defaults else False,
        help="Suppress stdout output on success (useful for health/liveness checks)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local-media",
        description="Local media & document extraction CLI backed by LocalMediaClient (local-router + xberg).",
    )
    _add_common_flags(parser, suppress_defaults=False)

    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_transcribe = sub.add_parser("transcribe", help="Transcribe a local audio file via local STT")
    _add_common_flags(p_transcribe, suppress_defaults=True)
    p_transcribe.add_argument("audio", help="Path to local audio file")
    p_transcribe.add_argument("--model", default=DEFAULT_CLI_STT_MODEL)
    p_transcribe.add_argument("--language", default=None)
    p_transcribe.add_argument("--prompt", default=None)
    p_transcribe.add_argument("--json", dest="json_output", action="store_true")

    p_dictate = sub.add_parser(
        "dictate",
        help="Transcribe and clean dictation audio via /v1/audio/dictations (STT + local-tiny)",
    )
    _add_common_flags(p_dictate, suppress_defaults=True)
    p_dictate.add_argument("audio", help="Path to local audio file (or '-' for stdin audio bytes)")
    p_dictate.add_argument(
        "--language",
        choices=["en", "de", "auto"],
        default="auto",
        help="Dictation language hint (default: auto)",
    )
    p_dictate.add_argument(
        "--style",
        choices=["clean", "verbatim", "notes"],
        default="clean",
        help="Cleanup style (default: clean)",
    )
    p_dictate.add_argument(
        "--vocabulary",
        default=None,
        help="Comma-separated preferred spellings / domain vocabulary terms",
    )
    p_dictate.add_argument("--model", default=DEFAULT_CLI_STT_MODEL)
    p_dictate.add_argument(
        "--filename",
        default="stdin.wav",
        help="Filename hint when reading audio from stdin '-' (default: stdin.wav)",
    )
    p_dictate.add_argument("--json", dest="json_output", action="store_true")

    p_briefing = sub.add_parser(
        "briefing",
        help="Generate a native DE/EN spoken audio briefing via Strata + Kokoro TTS",
    )
    _add_common_flags(p_briefing, suppress_defaults=True)
    p_briefing.add_argument(
        "text", nargs="?", default=None, help="Markdown/text input (or '-' for stdin)"
    )
    p_briefing.add_argument(
        "-f", "--file", dest="input_file", default=None, help="Read markdown/text from file"
    )
    p_briefing.add_argument(
        "--lang",
        choices=["de", "en", "auto"],
        default="auto",
        help="Briefing language (default: auto)",
    )
    p_briefing.add_argument(
        "--style",
        choices=["solo", "dialogue"],
        default="solo",
        help="Briefing delivery style: solo prose or two-host dialogue (default: solo)",
    )
    p_briefing.add_argument(
        "--voices",
        default=None,
        help="Comma-separated Kokoro voice(s), e.g. df_victoria,dm_martin or af_heart,am_adam",
    )
    p_briefing.add_argument(
        "--format",
        dest="response_format",
        choices=["mp3", "opus", "wav"],
        default="mp3",
        help="Output audio format (default: mp3)",
    )
    p_briefing.add_argument(
        "-o", "--output", dest="output_path", default=None, help="Output audio path"
    )
    p_briefing.add_argument(
        "--model",
        default=DEFAULT_BRIEFING_CHAT_MODEL,
        help=f"Chat model used to script the briefing (default: {DEFAULT_BRIEFING_CHAT_MODEL})",
    )
    p_briefing.add_argument(
        "--tts-model",
        dest="tts_model",
        default=DEFAULT_CLI_TTS_MODEL,
        help=f"TTS model used to synthesize speech (default: {DEFAULT_CLI_TTS_MODEL})",
    )
    p_briefing.add_argument("--speed", type=float, default=1.0)
    p_briefing.add_argument("--json", dest="json_output", action="store_true")

    p_speak = sub.add_parser("speak", help="Synthesize text to audio via local TTS")
    _add_common_flags(p_speak, suppress_defaults=True)
    p_speak.add_argument("text", nargs="?", default=None, help="Text to speak (or '-' for stdin)")
    p_speak.add_argument(
        "-f", "--file", dest="input_file", default=None, help="Read text from file"
    )
    p_speak.add_argument(
        "-o", "--output", dest="output_path", default=None, help="Output audio path"
    )
    p_speak.add_argument("--voice", default=DEFAULT_TTS_VOICE)
    p_speak.add_argument("--model", default=DEFAULT_CLI_TTS_MODEL)
    p_speak.add_argument("--format", dest="response_format", default="wav")
    p_speak.add_argument("--speed", type=float, default=1.0)
    p_speak.add_argument("--json", dest="json_output", action="store_true")

    p_embed = sub.add_parser("embed", help="Generate vector embeddings via local embedding model")
    _add_common_flags(p_embed, suppress_defaults=True)
    p_embed.add_argument("texts", nargs="*", help="Input text(s) (or '-' for stdin)")
    p_embed.add_argument(
        "-f", "--file", dest="input_file", default=None, help="Read text from file"
    )
    p_embed.add_argument("--model", default=DEFAULT_CLI_EMBED_MODEL)
    p_embed.add_argument("--query-prefix", action="store_true")
    p_embed.add_argument("--json", dest="json_output", action="store_true")

    p_image = sub.add_parser("image", help="Generate image(s) via local sd-server")
    _add_common_flags(p_image, suppress_defaults=True)
    p_image.add_argument("prompt", help="Image generation prompt")
    p_image.add_argument("-o", "--output", dest="output_path", default=None, help="Output PNG path")
    p_image.add_argument("--model", default=DEFAULT_CLI_IMAGE_MODEL)
    p_image.add_argument("--size", default="1024x1024")
    p_image.add_argument("-n", type=int, default=1)
    p_image.add_argument("--json", dest="json_output", action="store_true")

    p_extract = sub.add_parser(
        "extract", help="Extract text/tables/metadata from PDF/Office/HTML/OCR docs via xberg"
    )
    _add_common_flags(p_extract, suppress_defaults=True)
    p_extract.add_argument("file", help="Path to local document file")
    p_extract.add_argument("--format", dest="content_format", default="markdown")
    p_extract.add_argument("--ocr", action="store_true")
    p_extract.add_argument("--force-ocr", action="store_true")
    p_extract.add_argument("--ocr-lang", dest="ocr_language", default=None)
    p_extract.add_argument("--pdf-page-limit", type=int, default=None)
    p_extract.add_argument("--max-chars", type=int, default=DEFAULT_DOCUMENT_MAX_CHARS)
    p_extract.add_argument("-o", "--output", dest="output_path", default=None)
    p_extract.add_argument("--json", dest="json_output", action="store_true")

    p_models = sub.add_parser("models", help="List models exposed by local-router")
    _add_common_flags(p_models, suppress_defaults=True)
    p_models.add_argument("--json", dest="json_output", action="store_true")

    return parser


def _read_text_input(
    positional: str | None,
    input_file: str | None,
    *,
    stdin_text: str | None = None,
) -> str:
    if input_file:
        path = Path(input_file).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"Input file not found: {path}")
        return path.read_text(encoding="utf-8")
    if positional == "-":
        return sys.stdin.read() if stdin_text is None else stdin_text
    if positional is not None:
        return positional
    if stdin_text is not None:
        return stdin_text
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise ValueError("No text input provided (pass text, -f <file>, or stdin '-')")


def _read_embed_inputs(
    positionals: list[str],
    input_file: str | None,
    *,
    stdin_text: str | None = None,
) -> list[str]:
    if input_file:
        path = Path(input_file).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"Input file not found: {path}")
        text = path.read_text(encoding="utf-8")
        if not text.strip():
            raise ValueError(f"Input file is empty: {path}")
        return [text]
    if positionals == ["-"]:
        raw = sys.stdin.read() if stdin_text is None else stdin_text
        if not raw.strip():
            raise ValueError("No text provided on stdin")
        return [raw]
    if positionals:
        return positionals
    if stdin_text is not None and stdin_text.strip():
        return [stdin_text]
    if not sys.stdin.isatty():
        raw = sys.stdin.read()
        if raw.strip():
            return [raw]
    raise ValueError("No text input provided (pass text(s), -f <file>, or stdin '-')")


def _resolve_briefing_output_path(
    output_path: str | None,
    output_dir: Path,
    extension: str,
) -> Path:
    if output_path:
        target = Path(output_path).expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        return target
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = int(time.time())
    short_id = uuid.uuid4().hex[:8]
    return output_dir / f"briefing_{stamp}_{short_id}.{extension.lstrip('.')}"


def _resolve_briefing_voices(voices_arg: str | None, *, lang: str, style: str) -> list[str]:
    defaults = list(BRIEFING_DEFAULT_VOICES.get((lang, style), ["af_heart"]))
    if not voices_arg or not voices_arg.strip():
        return defaults
    parsed = [v.strip() for v in voices_arg.split(",") if v.strip()]
    if not parsed:
        return defaults
    if style == "dialogue" and len(parsed) == 1:
        second = "dm_martin" if lang == "de" else "am_adam"
        if second == parsed[0]:
            second = "df_victoria" if lang == "de" else "af_heart"
        parsed.append(second)
    return parsed


def _build_briefing_messages(
    source_text: str,
    *,
    lang: str,
    style: str,
    voices: list[str],
) -> list[dict[str, str]]:
    lang_label = "German (Deutsch)" if lang == "de" else "English"
    if style == "dialogue":
        host_a = voices[0]
        host_b = voices[1] if len(voices) > 1 else voices[0]
        role_line = "You are scripting a crisp, natural two-host spoken audio briefing"
        mode_rules = (
            f"Use Kokoro inline speaker tags strictly in the format [voice:{host_a}] and [voice:{host_b}] "
            "before each speaker turn, and insert short [pause:350ms] transitions where natural.\n"
            "Rules:\n"
            "- Write pure spoken prose only: no markdown, no bullets, no headings, no URLs, no code blocks.\n"
            "- Keep turns concise, engaging, and faithful to the facts in the source material.\n"
            "- Output ONLY the tagged briefing script."
        )
    else:
        role_line = "You are scripting a clear, natural solo spoken audio briefing"
        mode_rules = (
            "Rules:\n"
            "- Write pure spoken prose only: no markdown, no bullets, no headings, no URLs, no code blocks.\n"
            "- You may insert short [pause:400ms] tags between major topics.\n"
            "- Stay faithful to the facts in the source material and keep delivery crisp and pleasant.\n"
            "- Output ONLY the spoken briefing text."
        )
    system_prompt = render_prompt_asset(
        "media-briefing.md",
        {
            "role_line": role_line,
            "language_label": lang_label,
            "mode_rules": mode_rules,
        },
    )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": source_text.strip()},
    ]


async def _run_dictate(
    args: argparse.Namespace,
    client: LocalMediaClient,
    *,
    stdin_bytes: bytes | None = None,
) -> tuple[dict[str, Any], str]:
    audio_arg = str(args.audio)
    if audio_arg == "-":
        raw_audio = stdin_bytes if stdin_bytes is not None else sys.stdin.buffer.read()
        filename = str(getattr(args, "filename", "stdin.wav") or "stdin.wav")
        audio_path_str = "-"
    else:
        path = Path(audio_arg).expanduser().resolve()
        if not path.exists():
            raise ValueError(f"Audio file not found: {path}")
        if not path.is_file():
            raise ValueError(f"Path is not a regular file: {path}")
        size = path.stat().st_size
        if size == 0:
            raise ValueError(f"Audio file is empty: {path}")
        if size > MAX_AUDIO_BYTES:
            raise ValueError(f"Audio file exceeds {MAX_AUDIO_BYTES} bytes limit: {size}")
        raw_audio = path.read_bytes()
        filename = path.name
        audio_path_str = str(path)

    if not raw_audio:
        raise ValueError("Audio input is empty")
    if len(raw_audio) > MAX_AUDIO_BYTES:
        raise ValueError(f"Audio input exceeds {MAX_AUDIO_BYTES} bytes limit: {len(raw_audio)}")

    mime, _ = mimetypes.guess_type(filename)
    content_type = mime or "audio/wav"
    data: dict[str, str] = {
        "model": str(args.model),
        "language": str(args.language),
        "style": str(args.style),
    }
    if getattr(args, "vocabulary", None):
        data["vocabulary"] = str(args.vocabulary)

    files = {"file": (filename, raw_audio, content_type)}
    resp = await client._request("POST", "/audio/dictations", data=data, files=files)
    result = resp.json()
    if not isinstance(result, dict):
        raise RuntimeError("Dictation endpoint returned non-object JSON payload")
    out = dict(result)
    out.setdefault("audio_path", audio_path_str)
    model_used = str(out.get("model_stt") or args.model)
    return out, model_used


async def _run_briefing(
    args: argparse.Namespace,
    client: LocalMediaClient,
    *,
    stdin_text: str | None = None,
) -> tuple[dict[str, Any], str]:
    source_text = _read_text_input(args.text, args.input_file, stdin_text=stdin_text)
    if not source_text.strip():
        raise ValueError("Briefing input text must not be empty")

    fmt = str(args.response_format).strip().lower()
    if fmt not in ALLOWED_BRIEFING_FORMATS:
        raise ValueError(
            f"Unsupported briefing format '{fmt}'; allowed: {sorted(ALLOWED_BRIEFING_FORMATS)}"
        )
    speed = float(args.speed)
    if not (0.25 <= speed <= 4.0):
        raise ValueError(f"speed must be between 0.25 and 4.0, got {speed}")

    raw_lang = str(args.lang).strip().lower()
    resolved_lang = (
        raw_lang
        if raw_lang in ("de", "en")
        else detect_transcript_language(source_text, default="en")
    )
    style = str(args.style).strip().lower()
    voices = _resolve_briefing_voices(args.voices, lang=resolved_lang, style=style)

    chat_payload: dict[str, Any] = {
        "model": str(args.model),
        "messages": _build_briefing_messages(
            source_text,
            lang=resolved_lang,
            style=style,
            voices=voices,
        ),
        "max_tokens": DEFAULT_BRIEFING_MAX_TOKENS,
        "temperature": 0.3,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    chat_resp = await client._request("POST", "/chat/completions", json=chat_payload)
    chat_data = chat_resp.json()
    script_raw = extract_openai_choice_text(chat_data) if isinstance(chat_data, dict) else ""

    script = strip_thinking_tags(script_raw)
    if not script:
        raise RuntimeError("Strata returned an empty briefing script")
    if style == "dialogue" and "[voice:" not in script.lower():
        script = f"[voice:{voices[0]}] {script}"

    tts_payload: dict[str, Any] = {
        "model": str(args.tts_model),
        "input": script,
        "voice": voices[0],
        "language": resolved_lang,
        "response_format": fmt,
        "speed": speed,
    }
    tts_resp = await client._request("POST", "/audio/speech", json=tts_payload)
    target = _resolve_briefing_output_path(args.output_path, client.output_dir, fmt)
    target.write_bytes(tts_resp.content)

    result: dict[str, Any] = {
        "output_path": str(target),
        "bytes": len(tts_resp.content),
        "language": resolved_lang,
        "style": style,
        "voices": voices,
        "response_format": fmt,
        "script": script,
        "model": str(args.model),
        "tts_model": str(args.tts_model),
        "usage": chat_data.get("usage") if isinstance(chat_data, dict) else None,
    }
    return result, str(args.model)


async def _dispatch(
    args: argparse.Namespace,
    client: LocalMediaClient,
    *,
    stdin_text: str | None = None,
    stdin_bytes: bytes | None = None,
) -> tuple[dict[str, Any], str]:
    subcmd = str(args.subcommand)
    if subcmd == "transcribe":
        res = await client.transcribe_audio(
            audio_path=args.audio,
            language=args.language,
            model=args.model,
            prompt=args.prompt,
        )
        return res, str(res.get("model") or args.model)

    if subcmd == "dictate":
        return await _run_dictate(args, client, stdin_bytes=stdin_bytes)

    if subcmd == "briefing":
        return await _run_briefing(args, client, stdin_text=stdin_text)

    if subcmd == "speak":
        text = _read_text_input(args.text, args.input_file, stdin_text=stdin_text)
        res = await client.speak_text(
            text=text,
            voice=args.voice,
            model=args.model,
            response_format=args.response_format,
            speed=args.speed,
            output_path=args.output_path,
        )
        return res, str(res.get("model") or args.model)

    if subcmd == "embed":
        texts = _read_embed_inputs(list(args.texts), args.input_file, stdin_text=stdin_text)
        res = await client.embed_text(
            texts=texts,
            model=args.model,
            query_prefix=bool(args.query_prefix),
        )
        return res, str(res.get("model") or args.model)

    if subcmd == "image":
        res = await client.generate_image(
            prompt=args.prompt,
            model=args.model,
            size=args.size,
            n=args.n,
            output_path=args.output_path,
        )
        return res, str(res.get("model") or args.model)

    if subcmd == "extract":
        ocr_enabled = bool(args.ocr or args.ocr_language)
        res = await client.extract_document(
            document_path=args.file,
            content_format=args.content_format,
            ocr=ocr_enabled,
            force_ocr=bool(args.force_ocr),
            ocr_language=args.ocr_language,
            pdf_page_limit=args.pdf_page_limit,
            max_chars=args.max_chars,
            output_path=args.output_path,
        )
        return res, "xberg"

    if subcmd == "models":
        res = await client.list_models()
        return res, "models"

    raise ValueError(f"Unsupported subcommand: {subcmd}")


def _format_plain_output(subcmd: str, result: dict[str, Any]) -> str:
    if subcmd in ("transcribe", "dictate"):
        return str(result.get("text") or "")
    if subcmd in ("speak", "briefing"):
        return str(result.get("output_path") or "")
    if subcmd == "image":
        files = result.get("files") or []
        return "\n".join(str(p) for p in files)
    if subcmd == "extract":
        return str(result.get("text") or "")
    if subcmd == "models":
        models = result.get("models") or []
        return "\n".join(str(m) for m in models)
    return json.dumps(result, ensure_ascii=False)


def main(
    argv: list[str] | None = None,
    *,
    http_client: httpx.AsyncClient | None = None,
    output_dir: Path | None = None,
    stdin_text: str | None = None,
    stdin_bytes: bytes | None = None,
) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.timeout <= 0:
        print("ERROR: --timeout must be > 0", file=sys.stderr)
        return 2

    env = dict(os.environ)
    client_id = (
        (args.client_id or "").strip() or (env.get("MYPAI_ROUTER_CLIENT_ID") or "").strip() or "omp"
    )
    base_url = normalize_router_base_url(args.router_url, env=env)
    source = resolve_telemetry_source(args.source, runner="local-media", environ=env)

    initial_model = getattr(args, "model", None) or (
        "xberg" if args.subcommand == "extract" else args.subcommand
    )
    telemetry = TurnTelemetry(
        runner="local-media",
        lane="local",
        source=source,
        parent_call_id=args.parent_call_id,
        client_id=client_id,
        model=str(initial_model),
        metadata={"subcommand": args.subcommand},
        environ=env,
    )

    media_client = LocalMediaClient(
        base_url=base_url,
        output_dir=output_dir,
        http_client=http_client,
        timeout_seconds=float(args.timeout),
        client_id=client_id,
        call_id=telemetry.call_id,
    )

    t0 = time.monotonic()
    telemetry.start()
    try:
        result, resolved_model = asyncio.run(
            _dispatch(args, media_client, stdin_text=stdin_text, stdin_bytes=stdin_bytes)
        )
    except Exception as exc:
        duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
        telemetry.finish(status="error", duration_ms=duration_ms, error_summary=str(exc))
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
    raw_usage = result.get("usage")
    usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
    raw_prompt_tokens = usage.get("prompt_tokens")
    input_tokens = (
        raw_prompt_tokens
        if isinstance(raw_prompt_tokens, int) and not isinstance(raw_prompt_tokens, bool)
        else None
    )
    telemetry.finish(
        status="done",
        model=resolved_model,
        input_tokens=input_tokens,
        duration_ms=duration_ms,
    )

    if not getattr(args, "quiet", False):
        if getattr(args, "json_output", False):
            out = dict(result)
            out["call_id"] = telemetry.call_id
            out["duration_ms"] = duration_ms
            print(json.dumps(out, ensure_ascii=False))
        else:
            print(_format_plain_output(str(args.subcommand), result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
