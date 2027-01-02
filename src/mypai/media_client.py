"""Shared async media & document extraction client (local-router + local xberg CLI).

Used by ``mypai-gateway`` (``/v1/media/*``) and ``bin/local-media`` with zero duplicated
HTTP or xberg logic.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import mimetypes
import os
import re
import shutil
import signal
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

import httpx

from mypai.defaults import (
    DEFAULT_EMBED_MODEL,
    DEFAULT_IMAGE_MODEL,
    DEFAULT_STT_MODEL,
    DEFAULT_TTS_MODEL,
    DEFAULT_TTS_VOICE,
    normalize_router_base_url,
)
from mypai.http_clients import RouterClient
from mypai.privacy import is_private_path

DEFAULT_LOCAL_STT_MODEL = DEFAULT_STT_MODEL
DEFAULT_LOCAL_TTS_MODEL = DEFAULT_TTS_MODEL
DEFAULT_LOCAL_EMBED_MODEL = DEFAULT_EMBED_MODEL
DEFAULT_LOCAL_IMAGE_MODEL = DEFAULT_IMAGE_MODEL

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


def _is_forbidden_private_media_path(resolved: Path) -> bool:
    """Defense-in-depth check blocking ~/agent-private and $LIFEOS_CWD paths."""
    return is_private_path(resolved)


def _normalize_allowed_roots(allowed_roots: Sequence[Path]) -> tuple[Path, ...]:
    out: list[Path] = []
    seen: set[Path] = set()
    for root in allowed_roots:
        resolved = Path(root).expanduser().resolve()
        if _is_forbidden_private_media_path(resolved):
            continue
        if resolved not in seen:
            seen.add(resolved)
            out.append(resolved)
    return tuple(out)


def validate_media_input_path(
    raw_path: str,
    *,
    allowed_roots: Sequence[Path],
) -> Path:
    """Validate a caller-supplied media input path strictly under *allowed_roots*.

    Checks containment both before and after strict symlink resolution so callers cannot
    probe file existence outside allowed roots or escape via symlinks.
    """
    cleaned = str(raw_path or "").strip()
    if not cleaned or "\x00" in cleaned:
        raise ValueError("Invalid media input path")
    roots = _normalize_allowed_roots(allowed_roots)
    expanded = Path(cleaned).expanduser()
    pre_resolved = expanded.resolve(strict=False)
    if _is_forbidden_private_media_path(pre_resolved) or not any(
        pre_resolved != root and root in pre_resolved.parents for root in roots
    ):
        raise PermissionError(f"Media input path is outside allowed roots: {raw_path}")
    try:
        resolved = expanded.resolve(strict=True)
    except OSError as exc:
        raise FileNotFoundError(f"Media input file not found: {raw_path}") from exc
    if _is_forbidden_private_media_path(resolved) or not any(
        resolved != root and root in resolved.parents for root in roots
    ):
        raise PermissionError(f"Media input path escapes allowed roots: {raw_path}")
    if not resolved.is_file():
        raise ValueError(f"Media input path is not a regular file: {raw_path}")
    return resolved


def validate_media_output_path(
    raw_path: str,
    *,
    allowed_roots: Sequence[Path],
) -> Path:
    """Validate a caller-supplied media ``output_path`` strictly inside *allowed_roots*."""
    cleaned = str(raw_path or "").strip()
    if not cleaned or "\x00" in cleaned:
        raise ValueError("Invalid media output_path")
    roots = _normalize_allowed_roots(allowed_roots)
    expanded = Path(cleaned).expanduser()
    resolved = expanded.resolve(strict=False)
    if _is_forbidden_private_media_path(resolved) or not any(
        resolved != root and root in resolved.parents for root in roots
    ):
        raise PermissionError(f"Media output_path is outside allowed roots: {raw_path}")
    if resolved.exists() and resolved.is_dir():
        raise ValueError(f"Media output_path cannot be a directory: {raw_path}")
    return resolved


def _resolve_output_path(
    output_path: str | None,
    output_dir: Path,
    prefix: str,
    extension: str,
    *,
    allowed_output_roots: Sequence[Path] | None = None,
) -> Path:
    if output_path:
        if allowed_output_roots is not None:
            target = validate_media_output_path(output_path, allowed_roots=allowed_output_roots)
        else:
            target = Path(output_path).expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        return target
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = int(time.time())
    short_id = uuid.uuid4().hex[:8]
    return output_dir / f"{prefix}_{stamp}_{short_id}.{extension.lstrip('.')}"


def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    """Terminate an entire subprocess session process group cleanly (with mock-safe fallback)."""
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 0:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass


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
        allowed_input_roots: Sequence[Path] | None = None,
        allowed_output_roots: Sequence[Path] | None = None,
    ) -> None:
        self.base_url = normalize_router_base_url(base_url)
        self.output_dir = output_dir or _default_output_dir()
        self._external_client = http_client
        self._timeout = timeout_seconds
        self.allowed_input_roots: tuple[Path, ...] | None = (
            tuple(Path(p).expanduser().resolve() for p in allowed_input_roots)
            if allowed_input_roots is not None
            else None
        )
        self.allowed_output_roots: tuple[Path, ...] | None = (
            tuple(Path(p).expanduser().resolve() for p in allowed_output_roots)
            if allowed_output_roots is not None
            else None
        )
        self.client_id = (
            (client_id or "").strip()
            or (os.environ.get("MYPAI_ROUTER_CLIENT_ID") or "").strip()
            or "omp"
        )
        self.call_id = (call_id or "").strip() or None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        call_id: str | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        clean_path = path.lstrip("/")
        eff_call_id = (call_id or self.call_id or "").strip() or None
        if self._external_client is not None:
            target = (
                clean_path
                if str(self._external_client.base_url)
                else f"{self.base_url}/{clean_path}"
            )
            router = RouterClient(
                base_url=self.base_url,
                client_id=self.client_id,
                call_id=eff_call_id,
                timeout=self._timeout,
                client=self._external_client,
            )
            return await router.request(method, target, **kwargs)
        async with RouterClient(
            base_url=self.base_url,
            client_id=self.client_id,
            call_id=eff_call_id,
            timeout=self._timeout,
        ) as router:
            return await router.request(method, clean_path, **kwargs)

    async def list_models(self, *, call_id: str | None = None) -> dict[str, Any]:
        resp = await self._request("GET", "/models", call_id=call_id)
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

    async def dictate_audio(
        self,
        audio_path: str | Path | None = None,
        *,
        audio_bytes: bytes | None = None,
        filename: str | None = None,
        mime_type: str | None = None,
        model: str = DEFAULT_LOCAL_STT_MODEL,
        language: str = "auto",
        style: str = "clean",
        call_id: str | None = None,
    ) -> dict[str, Any]:
        """Dictate audio via ``local-router`` ``POST /v1/audio/dictations`` (single timeout & call-id)."""
        if audio_bytes is None:
            if audio_path is None:
                raise ValueError("dictate_audio requires audio_path or audio_bytes")
            if self.allowed_input_roots is not None:
                path = validate_media_input_path(
                    str(audio_path), allowed_roots=self.allowed_input_roots
                )
            else:
                path = Path(audio_path).expanduser().resolve()
                if not path.is_file():
                    raise ValueError(f"Audio file not found: {path}")
            raw_bytes = path.read_bytes()
            eff_name = filename or path.name
            eff_mime = mime_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            resolved_path_str: str | None = str(path)
        else:
            raw_bytes = bytes(audio_bytes)
            eff_name = filename or "audio.wav"
            eff_mime = mime_type or mimetypes.guess_type(eff_name)[0] or "audio/wav"
            resolved_path_str = str(audio_path) if audio_path is not None else None

        if not raw_bytes:
            raise ValueError("Audio payload is empty")
        if len(raw_bytes) > MAX_AUDIO_BYTES:
            raise ValueError(f"Audio payload exceeds {MAX_AUDIO_BYTES} bytes limit")

        files = {"file": (eff_name, raw_bytes, eff_mime)}
        data = {
            "model": model,
            "language": (language or "auto").strip() or "auto",
            "style": (style or "clean").strip() or "clean",
        }
        resp = await self._request(
            "POST",
            "/audio/dictations",
            data=data,
            files=files,
            call_id=call_id,
        )
        body = resp.json()
        text = str(body.get("text") or "").strip()
        raw_text = str(body.get("raw_text") or text).strip()
        duration = (
            body.get("duration_s") if body.get("duration_s") is not None else body.get("duration")
        )
        return {
            "text": text,
            "raw_text": raw_text,
            "cleanup_fallback": bool(body.get("cleanup_fallback", False)),
            "duration": float(duration) if duration is not None else None,
            "model": model,
            "audio_path": resolved_path_str,
        }

    async def transcribe_audio(
        self,
        audio_path: str,
        language: str | None = None,
        model: str = DEFAULT_LOCAL_STT_MODEL,
        prompt: str | None = None,
        *,
        call_id: str | None = None,
    ) -> dict[str, Any]:
        if self.allowed_input_roots is not None:
            path = validate_media_input_path(audio_path, allowed_roots=self.allowed_input_roots)
        else:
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
        resp = await self._request(
            "POST",
            "/audio/transcriptions",
            data=data,
            files=files,
            call_id=call_id,
        )
        result = resp.json()
        return {
            "text": result.get("text", ""),
            "model": model,
            "audio_path": str(path),
            "language": result.get("language", language),
            "duration": result.get("duration"),
        }

    async def synthesize_speech_bytes(
        self,
        text: str,
        *,
        voice: str = DEFAULT_TTS_VOICE,
        model: str = DEFAULT_LOCAL_TTS_MODEL,
        response_format: str = "wav",
        speed: float = 1.0,
        call_id: str | None = None,
    ) -> bytes:
        """Synthesize *text* via ``POST /v1/audio/speech`` and return raw audio bytes."""
        if not text.strip():
            raise ValueError("Text to synthesize must not be empty")
        fmt = response_format.lower().strip().lstrip(".")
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
        resp = await self._request("POST", "/audio/speech", json=payload, call_id=call_id)
        return resp.content

    async def speak_text(
        self,
        text: str,
        voice: str = DEFAULT_TTS_VOICE,
        model: str = DEFAULT_LOCAL_TTS_MODEL,
        response_format: str = "wav",
        speed: float = 1.0,
        output_path: str | None = None,
        *,
        call_id: str | None = None,
    ) -> dict[str, Any]:
        fmt = response_format.lower().strip().lstrip(".")
        if output_path and self.allowed_output_roots is not None:
            validate_media_output_path(output_path, allowed_roots=self.allowed_output_roots)

        audio_bytes = await self.synthesize_speech_bytes(
            text,
            voice=voice,
            model=model,
            response_format=fmt,
            speed=speed,
            call_id=call_id,
        )
        target = _resolve_output_path(
            output_path,
            self.output_dir,
            "tts",
            fmt,
            allowed_output_roots=self.allowed_output_roots,
        )
        target.write_bytes(audio_bytes)
        return {
            "output_path": str(target),
            "bytes": len(audio_bytes),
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

        if output_path and self.allowed_output_roots is not None:
            validate_media_output_path(output_path, allowed_roots=self.allowed_output_roots)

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
                target = _resolve_output_path(
                    output_path,
                    self.output_dir,
                    "img",
                    "png",
                    allowed_output_roots=self.allowed_output_roots,
                )
            elif output_path:
                base = Path(output_path).expanduser().resolve()
                suffixed = base.with_name(f"{base.stem}_{idx + 1}{base.suffix or '.png'}")
                target = _resolve_output_path(
                    str(suffixed),
                    self.output_dir,
                    "img",
                    "png",
                    allowed_output_roots=self.allowed_output_roots,
                )
            else:
                target = _resolve_output_path(
                    None,
                    self.output_dir,
                    "img",
                    "png",
                    allowed_output_roots=self.allowed_output_roots,
                )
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

        if self.allowed_input_roots is not None:
            path = validate_media_input_path(document_path, allowed_roots=self.allowed_input_roots)
        else:
            path = Path(document_path).expanduser().resolve()
            if not path.is_file():
                raise FileNotFoundError(f"Document file not found: {path}")
        if output_path and self.allowed_output_roots is not None:
            validate_media_output_path(output_path, allowed_roots=self.allowed_output_roots)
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

        from mypai.gateway.role_auth import sanitize_child_gateway_env

        xberg_env = sanitize_child_gateway_env(os.environ, role=None)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=xberg_env,
            start_new_session=True,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=self._timeout)
        except TimeoutError as exc:
            _kill_process_group(proc)
            with contextlib.suppress(TimeoutError, Exception):
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            raise RuntimeError(
                f"xberg timed out after {self._timeout:.0f}s extracting {path}"
            ) from exc
        except BaseException:
            if proc.returncode is None:
                _kill_process_group(proc)
                with contextlib.suppress(Exception):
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
            saved_path = _resolve_output_path(
                output_path,
                self.output_dir,
                "doc",
                ext,
                allowed_output_roots=self.allowed_output_roots,
            )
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


__all__ = [
    "ALLOWED_AUDIO_FORMATS",
    "ALLOWED_CONTENT_FORMATS",
    "DEFAULT_DOCUMENT_MAX_CHARS",
    "DEFAULT_LOCAL_EMBED_MODEL",
    "DEFAULT_LOCAL_IMAGE_MODEL",
    "DEFAULT_LOCAL_STT_MODEL",
    "DEFAULT_LOCAL_TTS_MODEL",
    "MAX_AUDIO_BYTES",
    "MAX_DOCUMENT_BYTES",
    "QWEN3_EMBED_QUERY_PREFIX",
    "AudioFormat",
    "DocumentContentFormat",
    "LocalMediaClient",
    "_default_output_dir",
    "_find_xberg_binary",
    "validate_media_input_path",
    "validate_media_output_path",
]
