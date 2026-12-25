"""local-tools-mcp: stdio MCP server wrapping local-router media & local xberg extraction.

Exposes:
- transcribe_audio (local-router logical model `stt`)
- speak_text (local-router logical model `tts`)
- embed_text (local-router logical model `embedding`)
- generate_image (local-router logical model `image`)
- extract_document (local xberg CLI: PDF/Office/HTML/email/OCR)
- list_media_models (local-router /v1/models)
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import mimetypes
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from mypai.defaults import (
    DEFAULT_TTS_VOICE,
    normalize_router_base_url,
)
from mypai.http_clients import RouterClient

DEFAULT_LOCAL_STT_MODEL = "stt"
DEFAULT_LOCAL_TTS_MODEL = "tts"
DEFAULT_LOCAL_EMBED_MODEL = "embedding"
DEFAULT_LOCAL_IMAGE_MODEL = "image"

MAX_AUDIO_BYTES = 100 * 1024 * 1024  # 100 MiB
MAX_DOCUMENT_BYTES = 100 * 1024 * 1024  # 100 MiB
DEFAULT_DOCUMENT_MAX_CHARS = 32_000

QWEN3_EMBED_QUERY_PREFIX = (
    "Instruct: Given a personal-memory recall query, retrieve stored facts "
    "relevant to answering it\nQuery: "
)

ALLOWED_AUDIO_FORMATS = {"wav", "mp3", "opus", "flac", "aac", "pcm"}
ALLOWED_CONTENT_FORMATS = {"markdown", "plain", "html", "djot"}
AudioFormat = Literal["wav", "mp3", "opus", "flac", "aac", "pcm"]
DocumentContentFormat = Literal["markdown", "plain", "html", "djot"]
_OCR_LANGUAGE_RE = re.compile(r"^[A-Za-z0-9_+-]+$")


def _find_xberg_binary() -> str:
    """Locate the local xberg CLI binary (honors XBERG_BIN override)."""
    override = os.environ.get("XBERG_BIN", "").strip()
    if override:
        cand = Path(override).expanduser()
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
        resolved = shutil.which(override)
        if resolved:
            return resolved
        raise FileNotFoundError(f"XBERG_BIN points to missing or non-executable binary: {override}")
    resolved = shutil.which("xberg")
    if resolved:
        return resolved
    raise FileNotFoundError(
        "xberg binary not found in PATH "
        "(build/install submodules/aur-packages/xberg or set XBERG_BIN)"
    )


def _default_output_dir() -> Path:
    env_dir = os.environ.get("LOCAL_MEDIA_OUTPUT_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg_cache).expanduser() if xdg_cache else Path.home() / ".cache"
    return (base / "mypai-media").resolve()


def _resolve_output_path(
    output_path: str | None,
    output_dir: Path,
    prefix: str,
    extension: str,
) -> Path:
    if output_path:
        target = Path(output_path).expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        return target
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = int(time.time())
    short_id = uuid.uuid4().hex[:8]
    return output_dir / f"{prefix}_{stamp}_{short_id}.{extension.lstrip('.')}"


def _format_http_error(action: str, exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        body = exc.response.text.strip()[:400]
        return f"{action} failed with HTTP {exc.response.status_code}: {body}"
    if isinstance(exc, httpx.RequestError):
        return f"{action} failed to reach local-router: {exc}"
    return f"{action} failed: {exc}"


def _format_xberg_error(exc: Exception) -> str:
    """Format local xberg CLI/file errors cleanly without HTTP/local-router phrasing."""
    if isinstance(exc, FileNotFoundError):
        return f"extract_document (xberg) file/binary error: {exc}"
    if isinstance(exc, PermissionError):
        return f"extract_document (xberg) permission denied: {exc}"
    if isinstance(exc, ValueError):
        return f"extract_document invalid input: {exc}"
    return f"extract_document (xberg) failed: {exc}"


class LocalMediaClient:
    """Async HTTP client wrapping local-router media endpoints via ``RouterClient``."""

    def __init__(
        self,
        base_url: str | None = None,
        output_dir: Path | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 120.0,
        client_id: str | None = None,
        call_id: str | None = None,
    ) -> None:
        self.base_url = normalize_router_base_url(base_url)
        self.output_dir = output_dir or _default_output_dir()
        self._external_client = http_client
        self._timeout = timeout_seconds
        self.client_id = (
            (client_id or "").strip()
            or (os.environ.get("MYPAI_ROUTER_CLIENT_ID") or "").strip()
            or "omp"
        )
        self.call_id = (call_id or "").strip() or None

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        clean_path = path.lstrip("/")
        if self._external_client is not None:
            target = (
                clean_path
                if str(self._external_client.base_url)
                else f"{self.base_url}/{clean_path}"
            )
            router = RouterClient(
                base_url=self.base_url,
                client_id=self.client_id,
                call_id=self.call_id,
                timeout=self._timeout,
                client=self._external_client,
            )
            return await router.request(method, target, **kwargs)
        async with RouterClient(
            base_url=self.base_url,
            client_id=self.client_id,
            call_id=self.call_id,
            timeout=self._timeout,
        ) as router:
            return await router.request(method, clean_path, **kwargs)

    async def list_models(self) -> dict[str, Any]:
        resp = await self._request("GET", "/models")
        payload = resp.json()
        models = [
            item["id"]
            for item in payload.get("data", [])
            if isinstance(item, dict) and "id" in item
        ]
        return {
            "base_url": self.base_url,
            "models": models,
        }

    async def transcribe_audio(
        self,
        audio_path: str,
        language: str | None = None,
        model: str = DEFAULT_LOCAL_STT_MODEL,
        prompt: str | None = None,
    ) -> dict[str, Any]:
        path = Path(audio_path).expanduser().resolve()
        if not path.exists():
            raise ValueError(f"Audio file not found: {path}")
        if not path.is_file():
            raise ValueError(f"Path is not a regular file: {path}")
        size = path.stat().st_size
        if size == 0:
            raise ValueError(f"Audio file is empty: {path}")
        if size > MAX_AUDIO_BYTES:
            raise ValueError(f"Audio file exceeds {MAX_AUDIO_BYTES} bytes limit: {size}")

        mime, _ = mimetypes.guess_type(path.name)
        content_type = mime or "application/octet-stream"
        data: dict[str, str] = {"model": model}
        if language:
            data["language"] = language
        if prompt:
            data["prompt"] = prompt

        audio_bytes = path.read_bytes()
        files = {"file": (path.name, audio_bytes, content_type)}
        resp = await self._request("POST", "/audio/transcriptions", data=data, files=files)
        result = resp.json()
        return {
            "text": result.get("text", ""),
            "model": model,
            "audio_path": str(path),
            "language": result.get("language", language),
            "duration": result.get("duration"),
        }

    async def speak_text(
        self,
        text: str,
        voice: str = DEFAULT_TTS_VOICE,
        model: str = DEFAULT_LOCAL_TTS_MODEL,
        response_format: str = "wav",
        speed: float = 1.0,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        if not text.strip():
            raise ValueError("Text to synthesize must not be empty")
        fmt = response_format.lower().strip()
        if fmt not in ALLOWED_AUDIO_FORMATS:
            raise ValueError(
                f"Unsupported response_format '{fmt}'; allowed: {sorted(ALLOWED_AUDIO_FORMATS)}"
            )
        if not (0.25 <= speed <= 4.0):
            raise ValueError(f"speed must be between 0.25 and 4.0, got {speed}")

        payload = {
            "model": model,
            "input": text,
            "voice": voice,
            "response_format": fmt,
            "speed": speed,
        }
        resp = await self._request("POST", "/audio/speech", json=payload)
        target = _resolve_output_path(output_path, self.output_dir, "tts", fmt)
        target.write_bytes(resp.content)
        return {
            "output_path": str(target),
            "bytes": len(resp.content),
            "model": model,
            "voice": voice,
            "response_format": fmt,
        }

    async def embed_text(
        self,
        texts: list[str] | str,
        model: str = DEFAULT_LOCAL_EMBED_MODEL,
        query_prefix: bool = False,
    ) -> dict[str, Any]:
        items = [texts] if isinstance(texts, str) else list(texts)
        if not items or any(not isinstance(item, str) or not item for item in items):
            raise ValueError("texts must be a non-empty string or list of non-empty strings")

        prepared = (
            [f"{QWEN3_EMBED_QUERY_PREFIX}{item}" for item in items] if query_prefix else items
        )
        payload = {"model": model, "input": prepared}
        resp = await self._request("POST", "/embeddings", json=payload)
        result = resp.json()
        data = sorted(result.get("data", []), key=lambda d: d.get("index", 0))
        embeddings = [entry["embedding"] for entry in data]
        dimensions = len(embeddings[0]) if embeddings else 0
        return {
            "model": result.get("model", model),
            "count": len(embeddings),
            "dimensions": dimensions,
            "embeddings": embeddings,
            "usage": result.get("usage"),
        }

    async def generate_image(
        self,
        prompt: str,
        model: str = DEFAULT_LOCAL_IMAGE_MODEL,
        size: str = "1024x1024",
        n: int = 1,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        if not prompt.strip():
            raise ValueError("Image prompt must not be empty")
        if not (1 <= n <= 4):
            raise ValueError(f"n must be between 1 and 4, got {n}")

        payload = {
            "model": model,
            "prompt": prompt,
            "size": size,
            "n": n,
            "response_format": "b64_json",
        }
        resp = await self._request("POST", "/images/generations", json=payload)
        result = resp.json()
        entries = result.get("data", [])
        if not entries:
            raise RuntimeError("Image generation returned no images")

        saved_files: list[str] = []
        for idx, entry in enumerate(entries):
            b64_data = entry.get("b64_json")
            if not b64_data:
                raise RuntimeError("Image response entry missing b64_json payload")
            raw_bytes = base64.b64decode(b64_data)
            if output_path and n == 1:
                target = _resolve_output_path(output_path, self.output_dir, "img", "png")
            elif output_path:
                base = Path(output_path).expanduser().resolve()
                suffixed = base.with_name(f"{base.stem}_{idx + 1}{base.suffix or '.png'}")
                target = _resolve_output_path(str(suffixed), self.output_dir, "img", "png")
            else:
                target = _resolve_output_path(None, self.output_dir, "img", "png")
            target.write_bytes(raw_bytes)
            saved_files.append(str(target))

        return {
            "files": saved_files,
            "model": model,
            "prompt": prompt,
            "size": size,
        }

    async def extract_document(
        self,
        document_path: str,
        *,
        content_format: str = "markdown",
        ocr: bool = False,
        force_ocr: bool = False,
        ocr_language: str | None = None,
        pdf_page_limit: int | None = None,
        max_chars: int = DEFAULT_DOCUMENT_MAX_CHARS,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        """Extract text, tables, and metadata from a local document via the xberg CLI."""
        fmt = content_format.lower().strip()
        if fmt not in ALLOWED_CONTENT_FORMATS:
            raise ValueError(
                f"Unsupported content_format '{content_format}'; "
                f"allowed: {sorted(ALLOWED_CONTENT_FORMATS)}"
            )
        if max_chars <= 0:
            raise ValueError("max_chars must be a positive integer")
        if pdf_page_limit is not None and pdf_page_limit <= 0:
            raise ValueError("pdf_page_limit must be a positive integer")
        cleaned_ocr_language: str | None = None
        if ocr_language is not None and ocr_language.strip():
            cleaned_ocr_language = ocr_language.strip()
            if not _OCR_LANGUAGE_RE.match(cleaned_ocr_language):
                raise ValueError(
                    f"Invalid ocr_language {ocr_language!r}; must match ^[A-Za-z0-9_+-]+$"
                )

        path = Path(document_path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Document file not found: {path}")
        size = path.stat().st_size
        if size == 0:
            raise ValueError(f"Document file is empty: {path}")
        if size > MAX_DOCUMENT_BYTES:
            raise ValueError(
                f"Document file exceeds {MAX_DOCUMENT_BYTES // (1024 * 1024)} MiB limit ({size} bytes)"
            )

        xberg_bin = _find_xberg_binary()
        cmd = [
            xberg_bin,
            "--log-level",
            "error",
            "extract",
            str(path),
            "--no-config-discovery",
            "--format",
            "json",
            "--content-format",
            fmt,
        ]
        if force_ocr or ocr:
            cmd.extend(["--ocr=true", "--ocr-backend", "tesseract"])
            if cleaned_ocr_language:
                cmd.extend(["--ocr-language", cleaned_ocr_language])
            if force_ocr:
                cmd.append("--force-ocr=true")
        else:
            cmd.append("--ocr=false")
        if pdf_page_limit is not None:
            cmd.extend(["--pdf-page-limit", str(pdf_page_limit)])

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=self._timeout)
        except TimeoutError as exc:
            proc.kill()
            await proc.communicate()
            raise RuntimeError(
                f"xberg timed out after {self._timeout:.0f}s extracting {path}"
            ) from exc
        except BaseException:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise

        if proc.returncode != 0:
            err = stderr_b.decode("utf-8", errors="replace").strip()[:400]
            raise RuntimeError(f"xberg exited with code {proc.returncode}: {err or 'no stderr'}")

        raw_stdout = stdout_b.decode("utf-8", errors="replace").strip()
        try:
            payload = json.loads(raw_stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"xberg returned invalid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("xberg returned unexpected non-object JSON payload")

        doc_payload = payload.get("result") if isinstance(payload.get("result"), dict) else payload
        full_text = str(doc_payload.get("content") or "")
        total_chars = len(full_text)
        truncated = total_chars > max_chars
        inline_text = full_text[:max_chars] if truncated else full_text

        saved_path: Path | None = None
        if output_path or truncated:
            ext = {"markdown": "md", "plain": "txt", "html": "html", "djot": "djot"}[fmt]
            saved_path = _resolve_output_path(output_path, self.output_dir, "doc", ext)
            saved_path.write_text(full_text, encoding="utf-8")

        tables = doc_payload.get("tables")
        metadata = doc_payload.get("metadata")
        return {
            "path": str(path),
            "mime_type": doc_payload.get("mime_type"),
            "content_format": fmt,
            "text": inline_text,
            "total_chars": total_chars,
            "truncated": truncated,
            "output_path": str(saved_path) if saved_path else None,
            "tables_count": len(tables) if isinstance(tables, list) else 0,
            "metadata": metadata if isinstance(metadata, dict) else {},
            "extraction_time_ms": payload.get("extraction_time_ms"),
        }


def create_server(
    base_url: str | None = None,
    output_dir: Path | None = None,
    http_client: httpx.AsyncClient | None = None,
    client_id: str | None = None,
) -> MCPServer:
    """Create and configure the local-tools-mcp MCPServer instance."""
    media = LocalMediaClient(
        base_url=base_url,
        output_dir=output_dir,
        http_client=http_client,
        client_id=client_id,
    )
    server = MCPServer(
        name="local-tools",
        instructions=(
            "Local media and document capability server backed by local-router "
            "(logical model aliases: stt, tts, embedding, image) and local xberg "
            "PDF/Office/OCR document extraction."
        ),
    )

    @server.tool()
    async def list_media_models() -> dict[str, Any]:
        """List logical models currently exposed by local-router (/v1/models).

        Example: {}
        """
        try:
            return await media.list_models()
        except Exception as exc:
            raise ToolError(_format_http_error("list_media_models", exc)) from exc

    @server.tool()
    async def transcribe_audio(
        audio_path: str,
        language: str | None = None,
        model: str = DEFAULT_LOCAL_STT_MODEL,
        prompt: str | None = None,
    ) -> dict[str, Any]:
        """Transcribe a local audio file via local-router STT backend (default model: `stt`).

        Example: {"audio_path": "/tmp/voice.ogg", "language": "de"}
        """
        try:
            return await media.transcribe_audio(
                audio_path=audio_path,
                language=language,
                model=model,
                prompt=prompt,
            )
        except Exception as exc:
            raise ToolError(_format_http_error("transcribe_audio", exc)) from exc

    @server.tool()
    async def speak_text(
        text: str,
        voice: str = DEFAULT_TTS_VOICE,
        model: str = DEFAULT_LOCAL_TTS_MODEL,
        response_format: AudioFormat = "wav",
        speed: Annotated[
            float,
            Field(ge=0.25, le=4.0, description="Playback speed multiplier (0.25 to 4.0)."),
        ] = 1.0,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        """Synthesize text to an audio file via local-router TTS backend (default model: `tts`).

        Common voices: af_heart (English), df_victoria (German).
        Example: {"text": "Build complete.", "voice": "af_heart", "response_format": "wav"}
        """
        try:
            return await media.speak_text(
                text=text,
                voice=voice,
                model=model,
                response_format=response_format,
                speed=speed,
                output_path=output_path,
            )
        except Exception as exc:
            raise ToolError(_format_http_error("speak_text", exc)) from exc

    @server.tool()
    async def embed_text(
        texts: list[str] | str,
        model: str = DEFAULT_LOCAL_EMBED_MODEL,
        query_prefix: bool = False,
    ) -> dict[str, Any]:
        """Generate dense vector embeddings via local-router (default model: `embedding`).

        Example: {"texts": ["Find recent meeting notes"], "query_prefix": true}
        """
        try:
            return await media.embed_text(
                texts=texts,
                model=model,
                query_prefix=query_prefix,
            )
        except Exception as exc:
            raise ToolError(_format_http_error("embed_text", exc)) from exc

    @server.tool()
    async def generate_image(
        prompt: str,
        model: str = DEFAULT_LOCAL_IMAGE_MODEL,
        size: Annotated[
            str,
            Field(
                pattern=r"^\d{2,4}x\d{2,4}$",
                description="Image dimensions in WxH format (e.g. '1024x1024').",
            ),
        ] = "1024x1024",
        n: Annotated[
            int,
            Field(ge=1, le=4, description="Number of images to generate (1 to 4)."),
        ] = 1,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        """Generate image(s) via local-router image backend (default model: `image`) and save to disk.

        Example: {"prompt": "Minimalist isometric server rack diagram", "size": "1024x1024", "n": 1}
        """
        try:
            return await media.generate_image(
                prompt=prompt,
                model=model,
                size=size,
                n=n,
                output_path=output_path,
            )
        except Exception as exc:
            raise ToolError(_format_http_error("generate_image", exc)) from exc

    @server.tool()
    async def extract_document(
        document_path: str,
        content_format: DocumentContentFormat = "markdown",
        ocr: bool = False,
        force_ocr: bool = False,
        ocr_language: str | None = None,
        pdf_page_limit: Annotated[
            int | None,
            Field(ge=1, description="Optional maximum number of PDF pages to extract (>= 1)."),
        ] = None,
        max_chars: Annotated[
            int,
            Field(
                ge=1,
                le=1_000_000,
                description="Maximum inline characters before spilling full text to output_path (1 to 1,000,000).",
            ),
        ] = DEFAULT_DOCUMENT_MAX_CHARS,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        """Extract clean text, tables, and metadata from PDF/Office/HTML/scanned docs via local xberg.

        Large extractions exceeding max_chars automatically spill full content to output_path
        (default: ~/.cache/mypai-media/) and return a bounded preview.
        Example: {"document_path": "/home/user/device/inbox/invoice.pdf", "ocr": false}
        """
        try:
            return await media.extract_document(
                document_path=document_path,
                content_format=content_format,
                ocr=ocr,
                force_ocr=force_ocr,
                ocr_language=ocr_language,
                pdf_page_limit=pdf_page_limit,
                max_chars=max_chars,
                output_path=output_path,
            )
        except Exception as exc:
            raise ToolError(_format_xberg_error(exc)) from exc

    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="local-tools-mcp stdio server")
    parser.add_argument(
        "--base-url",
        default=None,
        help="local-router base URL (default: $LOCAL_ROUTER_BASE_URL, $OPENAI_BASE_URL, or loopback default)",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Directory for generated TTS/image artifacts",
    )
    args = parser.parse_args(argv)
    out_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else None
    server = create_server(base_url=args.base_url, output_dir=out_dir)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
