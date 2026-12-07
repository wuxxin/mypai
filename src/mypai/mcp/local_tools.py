"""local-tools-mcp: stdio MCP server wrapping local-router (:21080/v1) media backends.

Exposes:
- transcribe_audio (Whisper STT :20090)
- speak_text (Kokoro TTS :20095)
- embed_text (Qwen3-Embedding :20082)
- generate_image (sd-server / z-image-turbo :20100)
- list_media_models (local-router /v1/models)
"""

from __future__ import annotations

import argparse
import base64
import mimetypes
import os
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

DEFAULT_ROUTER_BASE_URL = "http://127.0.0.1:21080/v1"
DEFAULT_STT_MODEL = "whisper-1"
DEFAULT_TTS_MODEL = "kokoro"
DEFAULT_TTS_VOICE = "af_heart"
DEFAULT_EMBED_MODEL = "qwen3-embedding"
DEFAULT_IMAGE_MODEL = "z-image-turbo"
MAX_AUDIO_BYTES = 100 * 1024 * 1024  # 100 MiB

QWEN3_EMBED_QUERY_PREFIX = (
    "Instruct: Given a personal-memory recall query, retrieve stored facts "
    "relevant to answering it\nQuery: "
)

ALLOWED_AUDIO_FORMATS = {"wav", "mp3", "opus", "flac", "aac", "pcm"}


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


class LocalMediaClient:
    """Async HTTP client wrapping local-router media endpoints."""

    def __init__(
        self,
        base_url: str | None = None,
        output_dir: Path | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 120.0,
    ) -> None:
        raw_base = (
            base_url
            or os.environ.get("LOCAL_ROUTER_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL", DEFAULT_ROUTER_BASE_URL)
        )
        self.base_url = raw_base.rstrip("/")
        self.output_dir = output_dir or _default_output_dir()
        self._external_client = http_client
        self._timeout = timeout_seconds

    def _client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        return httpx.AsyncClient(timeout=self._timeout)

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        url = f"{self.base_url}/{path.lstrip('/')}"
        if self._external_client is not None:
            resp = await self._external_client.request(method, url, **kwargs)
            resp.raise_for_status()
            return resp
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.request(method, url, **kwargs)
            resp.raise_for_status()
            return resp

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
        model: str = DEFAULT_STT_MODEL,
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
        model: str = DEFAULT_TTS_MODEL,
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
        model: str = DEFAULT_EMBED_MODEL,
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
        model: str = DEFAULT_IMAGE_MODEL,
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


def create_server(
    base_url: str | None = None,
    output_dir: Path | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> MCPServer:
    """Create and configure the local-tools-mcp MCPServer instance."""
    media = LocalMediaClient(
        base_url=base_url,
        output_dir=output_dir,
        http_client=http_client,
    )
    server = MCPServer(
        name="local-tools",
        instructions=(
            "Local media capability server backed by local-router (http://127.0.0.1:21080/v1): "
            "Whisper STT, Kokoro TTS, Qwen3 embeddings, and local image generation."
        ),
    )

    @server.tool()
    async def list_media_models() -> dict[str, Any]:
        """List models currently exposed by local-router (:21080/v1/models).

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
        model: str = DEFAULT_STT_MODEL,
        prompt: str | None = None,
    ) -> dict[str, Any]:
        """Transcribe a local audio file via Whisper STT (:21080 -> :20090).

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
        model: str = DEFAULT_TTS_MODEL,
        response_format: str = "wav",
        speed: float = 1.0,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        """Synthesize text to an audio file via Kokoro TTS (:21080 -> :20095).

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
        model: str = DEFAULT_EMBED_MODEL,
        query_prefix: bool = False,
    ) -> dict[str, Any]:
        """Generate dense vector embeddings via Qwen3-Embedding (:21080 -> :20082).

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
        model: str = DEFAULT_IMAGE_MODEL,
        size: str = "1024x1024",
        n: int = 1,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        """Generate image(s) via local sd-server (:21080 -> :20100) and save to disk.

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

    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="local-tools-mcp stdio server")
    parser.add_argument(
        "--base-url",
        default=None,
        help=f"local-router base URL (default: $LOCAL_ROUTER_BASE_URL or {DEFAULT_ROUTER_BASE_URL})",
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
