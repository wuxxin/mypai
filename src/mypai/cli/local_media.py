"""CLI counterpart to `local-tools-mcp` (`local-media`).

Directly imports and reuses ``LocalMediaClient`` (including ``extract_document``)
from ``mypai.mcp.local_tools`` with zero duplicated HTTP or xberg logic.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from mypai.cli.common import normalize_router_base_url
from mypai.cli.telemetry import TurnTelemetry, resolve_telemetry_source
from mypai.defaults import (
    DEFAULT_EMBED_MODEL,
    DEFAULT_IMAGE_MODEL,
    DEFAULT_STT_MODEL,
    DEFAULT_TTS_MODEL,
    DEFAULT_TTS_VOICE,
)
from mypai.mcp.local_tools import DEFAULT_DOCUMENT_MAX_CHARS, LocalMediaClient


def _add_common_flags(parser: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    default = argparse.SUPPRESS if suppress_defaults else None
    parser.add_argument(
        "--router-url",
        default=default,
        help="local-router base URL (default: $LOCAL_ROUTER_BASE_URL or http://127.0.0.1:21080/v1)",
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local-media",
        description="Local media & document extraction CLI backed by LocalMediaClient (:21080 + xberg).",
    )
    _add_common_flags(parser, suppress_defaults=False)

    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_transcribe = sub.add_parser(
        "transcribe", help="Transcribe a local audio file via Whisper STT"
    )
    _add_common_flags(p_transcribe, suppress_defaults=True)
    p_transcribe.add_argument("audio", help="Path to local audio file")
    p_transcribe.add_argument("--model", default=DEFAULT_STT_MODEL)
    p_transcribe.add_argument("--language", default=None)
    p_transcribe.add_argument("--prompt", default=None)
    p_transcribe.add_argument("--json", dest="json_output", action="store_true")

    p_speak = sub.add_parser("speak", help="Synthesize text to audio via Kokoro TTS")
    _add_common_flags(p_speak, suppress_defaults=True)
    p_speak.add_argument("text", nargs="?", default=None, help="Text to speak (or '-' for stdin)")
    p_speak.add_argument(
        "-f", "--file", dest="input_file", default=None, help="Read text from file"
    )
    p_speak.add_argument(
        "-o", "--output", dest="output_path", default=None, help="Output audio path"
    )
    p_speak.add_argument("--voice", default=DEFAULT_TTS_VOICE)
    p_speak.add_argument("--model", default=DEFAULT_TTS_MODEL)
    p_speak.add_argument("--format", dest="response_format", default="wav")
    p_speak.add_argument("--speed", type=float, default=1.0)
    p_speak.add_argument("--json", dest="json_output", action="store_true")

    p_embed = sub.add_parser("embed", help="Generate vector embeddings via Qwen3-Embedding")
    _add_common_flags(p_embed, suppress_defaults=True)
    p_embed.add_argument("texts", nargs="*", help="Input text(s) (or '-' for stdin)")
    p_embed.add_argument(
        "-f", "--file", dest="input_file", default=None, help="Read text from file"
    )
    p_embed.add_argument("--model", default=DEFAULT_EMBED_MODEL)
    p_embed.add_argument("--query-prefix", action="store_true")
    p_embed.add_argument("--json", dest="json_output", action="store_true")

    p_image = sub.add_parser("image", help="Generate image(s) via local sd-server")
    _add_common_flags(p_image, suppress_defaults=True)
    p_image.add_argument("prompt", help="Image generation prompt")
    p_image.add_argument("-o", "--output", dest="output_path", default=None, help="Output PNG path")
    p_image.add_argument("--model", default=DEFAULT_IMAGE_MODEL)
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


async def _dispatch(
    args: argparse.Namespace,
    client: LocalMediaClient,
    *,
    stdin_text: str | None = None,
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
    if subcmd == "transcribe":
        return str(result.get("text") or "")
    if subcmd == "speak":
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
        result, resolved_model = asyncio.run(_dispatch(args, media_client, stdin_text=stdin_text))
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
