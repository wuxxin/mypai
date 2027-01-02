#!/usr/bin/env python3
# local-router - Combined Local Inference Router (OpenAI Proxy)
#
# Listens on loopback and routes incoming logical model-class requests dynamically to
# local chat, tiny, embedding, fim, rerank, speech-to-text, text-to-speech, and image services.

import asyncio
import atexit
import datetime
import importlib.resources
import json
import logging
import os
import re
import signal
import sqlite3
import sys
import threading
import time
import weakref
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

import httpx
import tiktoken
import yaml
from fastapi import FastAPI, Request, Response, WebSocket
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Gauge,
    generate_latest,
)
from starlette.datastructures import UploadFile
from starlette.requests import ClientDisconnect

from mypai.defaults import (
    DEFAULT_ROUTER_BASE_URL,
    LOGICAL_MODEL_ALIASES,
    default_xdg_config_home,
    default_xdg_state_home,
)
from mypai.http_clients import (
    CALL_ID_HEADER,
    PARENT_CALL_ID_HEADER,
    RESOLVED_MODEL_HEADER,
    sanitize_call_id,
)
from mypai.inference.dictation import (
    DEFAULT_DICTATION_CLEANUP_MODEL,
    DEFAULT_DICTATION_CLEANUP_TIMEOUT,
    DEFAULT_REPORTED_STT_MODEL,
    run_dictation_pipeline,
)
from mypai.inference.voice_realtime import (
    DEFAULT_SAMPLE_RATE_IN,
    DEFAULT_SAMPLE_RATE_OUT,
    DEFAULT_SILENCE_MS,
    DEFAULT_VAD_MODEL_PATH,
    DEFAULT_VAD_THRESHOLD,
    RealtimeVoiceConfig,
    handle_realtime_websocket,
)
from mypai.iso_week import (
    ROLLUP_TIMEZONE_NAME,
    WEEKLY_ROLLUP_RETENTION_WEEKS,
    iso_week_for_date,
    iso_week_for_datetime,
    weekly_retention_cutoff_date,
)
from mypai.pricing import PricingConfig, load_pricing, router_pricing_dict

# Global client for connection pooling
log = logging.getLogger("mypai.inference.router")
client: httpx.AsyncClient = None  # type: ignore[assignment]  # ty: ignore[invalid-assignment]

# Global model inventory
model_inventory_list: list[dict] = []
model_to_service: dict[str, str] = {}

# Backend availability tracking — services confirmed online by background discovery
available_services: set[str] = set()

# Localhost-only SSE event bus (/v1/events)
SSE_COALESCE_SECONDS = 0.5
SSE_KEEPALIVE_SECONDS = 25.0
_ALLOWED_SSE_HOSTS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost", "testclient"})


class RouterEventBus:
    """In-process metadata-only SSE event bus with burst coalescing for request_done."""

    def __init__(
        self,
        *,
        coalesce_interval_s: float = SSE_COALESCE_SECONDS,
        keepalive_interval_s: float = SSE_KEEPALIVE_SECONDS,
        max_queue_size: int = 64,
    ) -> None:
        self.coalesce_interval_s = max(0.0, float(coalesce_interval_s))
        self.keepalive_interval_s = max(0.05, float(keepalive_interval_s))
        self._max_queue_size = max(8, int(max_queue_size))
        self._subscribers: set[asyncio.Queue[tuple[int, str, dict[str, Any]]]] = set()
        self._seq: int = 0
        self._last_request_emit: float = 0.0
        self._pending_request: dict[str, Any] | None = None
        self._flush_handle: asyncio.TimerHandle | None = None
        self._lock = threading.Lock()

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def reset(self) -> None:
        with self._lock:
            if self._flush_handle is not None:
                self._flush_handle.cancel()
                self._flush_handle = None
            self._pending_request = None
            self._last_request_emit = 0.0
            self._seq = 0

    def _emit_now(self, event_type: str, payload: dict[str, Any]) -> int:
        self._seq += 1
        seq = self._seq
        enriched = {
            "seq": seq,
            "event": event_type,
            "ts": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
            **payload,
        }
        item = (seq, event_type, enriched)
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(item)
            except asyncio.QueueFull:
                pass
        return seq

    def _flush_pending_request(self) -> None:
        with self._lock:
            self._flush_handle = None
            pending = self._pending_request
            self._pending_request = None
            if pending is None:
                return
            self._last_request_emit = time.monotonic()
            self._emit_now("request_done", pending)

    def publish_request_done(
        self,
        *,
        service: str,
        model: str,
        agent: str,
        status_code: int,
        streaming: bool,
        duration_ms: int,
        input_tokens: int,
        cached_input_tokens: int,
        output_tokens: int,
        active_calls: int,
    ) -> None:
        """Emit metadata-only request_done event, coalesced to <= 1 event per coalesce_interval_s."""
        meta: dict[str, Any] = {
            "service": str(service or "unknown"),
            "model": str(model or "unknown"),
            "agent": str(agent or "unknown"),
            "status_code": int(status_code),
            "streaming": bool(streaming),
            "duration_ms": max(0, int(duration_ms)),
            "input_tokens": max(0, int(input_tokens)),
            "cached_input_tokens": max(0, int(cached_input_tokens)),
            "output_tokens": max(0, int(output_tokens)),
            "active_calls": max(0, int(active_calls)),
            "coalesced_count": 1,
        }
        now = time.monotonic()
        with self._lock:
            elapsed = now - self._last_request_emit
            if (
                self._pending_request is None
                and self._flush_handle is None
                and (self._last_request_emit == 0.0 or elapsed >= self.coalesce_interval_s)
            ):
                self._last_request_emit = now
                self._emit_now("request_done", meta)
                return

            if self._pending_request is None:
                self._pending_request = meta
            else:
                prev = self._pending_request
                prev["service"] = meta["service"]
                prev["model"] = meta["model"]
                prev["agent"] = meta["agent"]
                prev["status_code"] = meta["status_code"]
                prev["streaming"] = meta["streaming"]
                prev["duration_ms"] = meta["duration_ms"]
                prev["active_calls"] = meta["active_calls"]
                prev["input_tokens"] += meta["input_tokens"]
                prev["cached_input_tokens"] += meta["cached_input_tokens"]
                prev["output_tokens"] += meta["output_tokens"]
                prev["coalesced_count"] += 1

            if self._flush_handle is None:
                delay = max(0.01, self.coalesce_interval_s - elapsed)
                try:
                    loop = asyncio.get_running_loop()
                    self._flush_handle = loop.call_later(delay, self._flush_pending_request)
                except RuntimeError:
                    # No running loop (e.g. direct sync call) — leave coalesced until next window
                    pass

    def publish_health_change(
        self,
        *,
        service: str,
        online: bool,
        status: dict[str, Any],
    ) -> None:
        """Emit metadata-only health_change event immediately on backend up/down transitions."""
        payload = {
            "service": str(service),
            "online": bool(online),
            "status": "online" if online else "offline",
            "expected": list(status.get("expected") or []),
            "online_services": list(status.get("online") or []),
            "missing": list(status.get("missing") or []),
            "degraded": bool(status.get("degraded", False)),
        }
        with self._lock:
            self._emit_now("health_change", payload)

    @asynccontextmanager
    async def subscribe(self) -> AsyncGenerator[asyncio.Queue[tuple[int, str, dict[str, Any]]]]:
        q: asyncio.Queue[tuple[int, str, dict[str, Any]]] = asyncio.Queue(
            maxsize=self._max_queue_size
        )
        self._subscribers.add(q)
        try:
            yield q
        finally:
            self._subscribers.discard(q)


router_event_bus = RouterEventBus()

# Check for mock backends mode
LROUT_MOCK_BACKENDS = os.environ.get("LROUT_MOCK_BACKENDS", "") in (
    "1",
    "true",
    "TRUE",
    "yes",
)

# --- Client Identification Headers ---

CLIENT_IDENTIFICATION_HEADERS: tuple[str, ...] = (
    "x-client-id",
    "x-agent-id",
    "x-client",
    "x-agent",
)


def sanitize_client_identifier(raw: str | None) -> str | None:
    """Sanitize raw client identifier by stripping quotes, whitespace, and special characters."""
    if not raw:
        return None
    val = raw.strip().strip("'\"").strip()
    if not val:
        return None
    clean = re.sub(r"[^\w\.-]", "", val).strip().lower()
    return clean if clean else None


def resolve_client_id(custom_identifier: str | None = None) -> str:
    """Resolve client identifier strictly from custom HTTP header or body parameter."""
    clean_custom = sanitize_client_identifier(custom_identifier)
    return clean_custom if clean_custom else "unknown"


def extract_request_call_ids(request: Request) -> tuple[str | None, str | None]:
    """Extract and strictly sanitize ``X-MyPAI-Call-Id`` and ``X-MyPAI-Parent-Call-Id``."""
    call_id = sanitize_call_id(request.headers.get(CALL_ID_HEADER))
    parent_call_id = sanitize_call_id(request.headers.get(PARENT_CALL_ID_HEADER))
    return call_id, parent_call_id


def _summarize_error_for_telemetry(
    status_code: int,
    response_body: bytes | None = None,
    fallback: str | None = None,
) -> str | None:
    """Return a short non-secret error label for HTTP >= 400 without storing raw prompt/response text."""
    if status_code < 400:
        return None
    if fallback:
        clean = " ".join(str(fallback).split())[:160]
        if clean:
            return clean
    if response_body:
        try:
            parsed = json.loads(response_body)
            if isinstance(parsed, dict):
                err_obj = parsed.get("error")
                if isinstance(err_obj, dict):
                    err_type = str(err_obj.get("type") or "").strip()
                    err_code = str(err_obj.get("code") or "").strip()
                    tag = err_type or err_code
                    if tag:
                        safe_tag = re.sub(r"[^A-Za-z0-9._:-]", "_", tag)[:64]
                        return f"HTTP {status_code} ({safe_tag})"
        except Exception:
            pass
    if status_code == 499:
        return "HTTP 499 (client_closed_request)"
    return f"HTTP {status_code}"


# --- Usage tracking state ---
STATIC_ERRORS_TEMPLATE = {
    "400": 0,
    "401": 0,
    "403": 0,
    "404": 0,
    "408": 0,
    "429": 0,
    "499": 0,  # Client canceled / abandoned
    "500": 0,
    "502": 0,
    "503": 0,
    "504": 0,
    "OTHER": 0,
}

usage_data_memory: dict[str, dict[str, dict[str, dict[str, dict[str, Any]]]]] = {}
last_written_total_tokens: int = 0
usage_lock = threading.Lock()
DEFAULT_SAVE_DEBOUNCE_SECONDS: float = 30.0
DEFAULT_REQUEST_EVENTS_RETENTION_DAYS: int = 30
DEFAULT_DAILY_AGGREGATES_RETENTION_DAYS: int = 90
_save_debounce_timer: threading.Timer | None = None
_save_debounce_lock = threading.Lock()
_last_retention_prune_date: str | None = None

SERVICE_SYSTEMD_UNITS: dict[str, str] = {
    "chat": "local-chat-strata.service",
    "tiny": "local-tiny.service",
    "embedding": "local-embedding.service",
    "fim": "local-fim.service",
    "rerank": "local-rerank.service",
    "stt": "local-stt.service",
    "tts": "local-tts.service",
    "image": "local-image.service",
}
UNIT_TO_SERVICE: dict[str, str] = {unit: svc for svc, unit in SERVICE_SYSTEMD_UNITS.items()}
_SYSTEMD_HEX_ESCAPE_RE = re.compile(r"_([0-9a-fA-F]{2})")

global_active_calls_post: int = 0
global_active_calls_stream: int = 0
active_calls_per_agent: dict[str, dict[str, int]] = {}
active_calls_per_service: dict[str, dict[str, int]] = {}
active_calls_per_model: dict[str, dict[str, int]] = {}
active_calls_lock = threading.RLock()

# --- Prometheus setup ---
metrics_registry = CollectorRegistry()

calls_gauge = Gauge(
    "local_router_calls_total",
    "Cumulative count of calls routed through local-router",
    ["agent", "service", "model"],
    registry=metrics_registry,
)

tokens_gauge = Gauge(
    "local_router_tokens_total",
    "Cumulative count of tokens processed",
    ["agent", "service", "model", "type"],
    registry=metrics_registry,
)

cost_gauge = Gauge(
    "local_router_cost_total",
    "Cumulative estimated cost of routed calls in USD",
    ["agent", "service", "model", "type"],
    registry=metrics_registry,
)

errors_gauge = Gauge(
    "local_router_errors_total",
    "Cumulative count of HTTP errors routed by service, model, call type, and HTTP code",
    ["agent", "service", "model", "call_type", "code"],
    registry=metrics_registry,
)

time_gauge = Gauge(
    "local_router_time_seconds_total",
    "Cumulative time spent in calls in seconds",
    ["agent", "service", "model", "type"],
    registry=metrics_registry,
)

calls_active_gauge = Gauge(
    "local_router_calls_active",
    "Count of current active requests waiting to return",
    ["agent", "service", "model"],
    registry=metrics_registry,
)

client_cancel_gauge = Gauge(
    "local_router_client_cancel_total",
    "Cumulative count of requests canceled or abandoned from client side",
    ["agent", "service", "model"],
    registry=metrics_registry,
)

service_online_gauge = Gauge(
    "local_router_service_online",
    "1 if an expected backend service is confirmed online, 0 if expected but missing",
    ["service"],
    registry=metrics_registry,
)

router_degraded_gauge = Gauge(
    "local_router_degraded",
    "1 when at least one expected backend service is missing, else 0",
    registry=metrics_registry,
)


def print_debug_raw(label: str, raw_bytes: bytes | None):
    if not raw_bytes:
        print(f"[ROUTER DEBUG] {label}: <empty>", file=sys.stderr)
        return
    try:
        decoded = raw_bytes.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(decoded)
            formatted = json.dumps(parsed, indent=2)
            print(f"[ROUTER DEBUG] {label} (JSON):\n{formatted}", file=sys.stderr)
        except Exception:
            print(f"[ROUTER DEBUG] {label} (TEXT):\n{decoded[:4096]}", file=sys.stderr)
    except Exception as exc:
        print(
            f"[ROUTER DEBUG] {label} (BYTES len={len(raw_bytes)}): {exc}",
            file=sys.stderr,
        )


def _get_service_pricing(
    service: str,
    *,
    config: PricingConfig | None = None,
) -> dict[str, str] | None:
    """Resolve OpenRouter-compatible per-token rates for *service* from SSOT ``pricing.yml``."""
    cfg = config if config is not None else load_pricing()
    svc_key = service.strip().lower()
    if svc_key not in cfg.services_map():
        return None
    return router_pricing_dict(svc_key, config=cfg)


DEFAULT_SERVICE_PORTS: dict[str, tuple[str, int]] = {
    "chat": ("127.0.0.1", 20080),
    "tiny": ("127.0.0.1", 20081),
    "embedding": ("127.0.0.1", 20082),
    "fim": ("127.0.0.1", 20083),
    "rerank": ("127.0.0.1", 20086),
    "stt": ("127.0.0.1", 20090),
    "tts": ("127.0.0.1", 20095),
    "image": ("127.0.0.1", 20100),
}

DEFAULT_SERVICE_ENABLED: dict[str, bool] = {
    "tiny": False,
    "fim": False,
}

DEFAULT_SERVICE_ALIASES: dict[str, str] = {name: name for name in LOGICAL_MODEL_ALIASES}

DEFAULT_SERVICE_PHYSICAL_MODELS: dict[str, str] = {
    "chat": "qwen3.8-flash-next",
    "tiny": "nanbeige4.3-3b",
    "embedding": "qwen3-embedding",
    "fim": "qwen2.5-coder-fim",
    "rerank": "qwen3-reranker",
    "stt": "parakeet-tdt-0.6b-v3",
    "tts": "kokoro",
    "image": "z-image-turbo",
}

DEFAULT_SERVICE_SECONDARY_ALIASES: dict[str, list[str]] = {}

STALE_MODEL_ALIASES: frozenset[str] = frozenset(
    {
        "qwen3.6-35b-a3b",
        "qwen3",
        "qwen3-thinking",
        "qwen3.6-moe",
        "qwen3.6",
        "qwen2.5-coder-fim",
        "qwen2.5-coder-1.5b",
        "nanbeige",
        "kokoro-tts",
    }
)

SERVICE_ENV_PREFIXES: dict[str, list[str]] = {
    "chat": ["LROUT_CHAT", "LCHAT"],
    "tiny": ["LROUT_TINY", "LTINY"],
    "embedding": ["LROUT_EMBEDDING", "LMBD"],
    "fim": ["LROUT_FIM", "LFIM"],
    "rerank": ["LROUT_RERANK", "LRR"],
    "stt": ["LROUT_STT", "LSTT"],
    "tts": ["LROUT_TTS", "LTTS"],
    "image": ["LROUT_IMAGE", "LIMG"],
}

SERVICE_TIMEOUT_DEFAULTS: dict[str, float] = {
    "image": 900.0,
    "chat": 600.0,
    "tiny": 120.0,
    "fim": 30.0,
    "tts": 300.0,
    "stt": 300.0,
    "embedding": 120.0,
    "rerank": 120.0,
}

DEFAULT_FIM_MAX_CONCURRENCY: int = 2
DEFAULT_FIM_QUEUE_WAIT_SECONDS: float = 0.25
MAX_USAGE_QUERY_LIMIT: int = 1000
_SERVICE_TOKEN_RE = re.compile(r"^[a-z0-9._-]{1,64}$")


class _FimConcurrencyGate:
    """Loop-aware bounded concurrency limiter for fast-shedding saturated FIM bursts."""

    def __init__(self) -> None:
        self._by_loop: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, tuple[int, asyncio.Semaphore]
        ] = weakref.WeakKeyDictionary()

    def _semaphore_for_loop(self, max_slots: int) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        entry = self._by_loop.get(loop)
        if entry is None or entry[0] != max_slots:
            sem = asyncio.Semaphore(max_slots)
            self._by_loop[loop] = (max_slots, sem)
            return sem
        return entry[1]

    async def acquire(self, *, max_slots: int, wait_seconds: float) -> asyncio.Semaphore | None:
        sem = self._semaphore_for_loop(max(1, int(max_slots)))
        if not sem.locked():
            await sem.acquire()
            return sem
        if wait_seconds <= 0.0:
            return None
        try:
            await asyncio.wait_for(sem.acquire(), timeout=wait_seconds)
            return sem
        except TimeoutError:
            return None

    def reset(self) -> None:
        self._by_loop.clear()


_fim_concurrency_gate = _FimConcurrencyGate()


def resolve_fim_max_concurrency() -> int:
    """Resolve max concurrent in-flight FIM slots (env > router.yml > default 2)."""
    raw_env = os.environ.get("LROUT_FIM_MAX_CONCURRENCY")
    if raw_env is not None and raw_env.strip():
        try:
            return max(1, int(raw_env.strip()))
        except ValueError:
            pass
    fim_spec = _configured_backends().get("fim", {})
    raw_cfg = fim_spec.get("max_concurrency")
    if isinstance(raw_cfg, int) and not isinstance(raw_cfg, bool) and raw_cfg >= 1:
        return raw_cfg
    return DEFAULT_FIM_MAX_CONCURRENCY


def resolve_fim_queue_wait_seconds() -> float:
    """Resolve short queue wait before fast-shedding saturated FIM bursts (default 0.25s)."""
    raw_env = os.environ.get("LROUT_FIM_QUEUE_WAIT_SECONDS")
    if raw_env is not None and raw_env.strip():
        try:
            return max(0.0, float(raw_env.strip()))
        except ValueError:
            pass
    fim_spec = _configured_backends().get("fim", {})
    raw_cfg = fim_spec.get("queue_wait_seconds")
    if isinstance(raw_cfg, (int, float)) and not isinstance(raw_cfg, bool):
        return max(0.0, float(raw_cfg))
    return DEFAULT_FIM_QUEUE_WAIT_SECONDS


DEFAULT_VOICE_CONFIG: dict[str, Any] = {
    "default_language": "en",
    "auto_detect": True,
    "de_voice": "df_victoria",
    "en_voice": "af_heart",
    "supported_formats": ["wav", "mp3", "opus"],
}

SPEECH_FORMAT_MEDIA_TYPES: dict[str, str] = {
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "opus": "audio/ogg; codecs=opus",
}

_DE_UMLAUT_RE = re.compile(r"[äöüÄÖÜß]")
_VOICE_WORD_RE = re.compile(r"[a-zäöüß]+")
_DE_STOPWORDS: frozenset[str] = frozenset(
    {
        "und",
        "der",
        "die",
        "das",
        "nicht",
        "ist",
        "ich",
        "mit",
        "für",
        "auf",
        "ein",
        "eine",
        "einen",
        "einem",
        "einer",
        "es",
        "sie",
        "wir",
        "ihr",
        "den",
        "dem",
        "des",
        "zu",
        "zum",
        "zur",
        "von",
        "vom",
        "bei",
        "nach",
        "aus",
        "als",
        "auch",
        "noch",
        "nur",
        "schon",
        "aber",
        "oder",
        "wenn",
        "weil",
        "dass",
        "wie",
        "wer",
        "wo",
        "kann",
        "wird",
        "sind",
        "haben",
        "bitte",
        "guten",
        "hallo",
        "danke",
        "ja",
        "nein",
        "über",
        "können",
        "müssen",
    }
)
_EN_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "is",
        "are",
        "were",
        "to",
        "of",
        "for",
        "on",
        "with",
        "at",
        "by",
        "from",
        "this",
        "that",
        "it",
        "not",
        "you",
        "we",
        "they",
        "have",
        "has",
        "will",
        "can",
        "please",
        "hello",
        "thanks",
        "yes",
        "no",
        "as",
        "or",
        "but",
        "if",
        "when",
        "what",
        "which",
        "would",
        "could",
        "should",
    }
)

_ROUTER_YAML_CACHE: tuple[str, int, int, dict[str, Any]] | None = None


def resolve_router_config_path() -> Path | None:
    """Resolve declarative router.yml from $LOCAL_ROUTER_CONFIG or ~/.config/mypai/inference/router.yml."""
    env_override = os.environ.get("LOCAL_ROUTER_CONFIG", "").strip()
    if env_override:
        p = Path(env_override).expanduser()
        if p.is_file():
            return p
        return None
    candidate = default_xdg_config_home() / "mypai" / "inference" / "router.yml"
    return candidate if candidate.is_file() else None


def load_router_config(config_path: Path | str | None = None) -> dict[str, Any]:
    """Load declarative config/inference/router.yml (cached by path + mtime + size)."""
    global _ROUTER_YAML_CACHE
    target = (
        Path(config_path).expanduser() if config_path is not None else resolve_router_config_path()
    )
    if target is None or not target.is_file():
        return {}
    try:
        st = target.stat()
        key_path = str(target.resolve())
        if (
            _ROUTER_YAML_CACHE is not None
            and _ROUTER_YAML_CACHE[0] == key_path
            and _ROUTER_YAML_CACHE[1] == st.st_mtime_ns
            and _ROUTER_YAML_CACHE[2] == st.st_size
        ):
            return _ROUTER_YAML_CACHE[3]
        raw = yaml.safe_load(target.read_text(encoding="utf-8"))
        parsed = raw if isinstance(raw, dict) else {}
        _ROUTER_YAML_CACHE = (key_path, st.st_mtime_ns, st.st_size, parsed)
        return parsed
    except Exception as exc:
        log.warning("Failed to load router config %s: %s", target, exc)
        return {}


def _configured_backends() -> dict[str, dict[str, Any]]:
    """Return merged declarative backend specifications (built-in defaults overlaid by router.yml)."""
    cfg = load_router_config()
    raw_backends = cfg.get("backends")
    yaml_backends = raw_backends if isinstance(raw_backends, dict) else {}

    merged: dict[str, dict[str, Any]] = {}
    all_names = list(DEFAULT_SERVICE_PORTS.keys())
    for extra in yaml_backends:
        if isinstance(extra, str) and extra not in merged and extra not in all_names:
            all_names.append(extra)

    for name in all_names:
        def_host, def_port = DEFAULT_SERVICE_PORTS.get(name, ("127.0.0.1", 20080))
        default_alias = DEFAULT_SERVICE_ALIASES.get(name, name)
        spec: dict[str, Any] = {
            "host": def_host,
            "port": def_port,
            "enabled": DEFAULT_SERVICE_ENABLED.get(name, True),
            "timeout_seconds": SERVICE_TIMEOUT_DEFAULTS.get(name, 120.0),
            "alias": default_alias,
            "physical_model": DEFAULT_SERVICE_PHYSICAL_MODELS.get(name, default_alias),
            "aliases": list(DEFAULT_SERVICE_SECONDARY_ALIASES.get(name, [])),
        }
        entry = yaml_backends.get(name)
        if isinstance(entry, dict):
            if isinstance(entry.get("host"), str) and entry["host"].strip():
                spec["host"] = entry["host"].strip()
            if isinstance(entry.get("port"), int) and not isinstance(entry.get("port"), bool):
                spec["port"] = entry["port"]
            if isinstance(entry.get("enabled"), bool):
                spec["enabled"] = entry["enabled"]
            if isinstance(entry.get("timeout_seconds"), (int, float)) and not isinstance(
                entry.get("timeout_seconds"), bool
            ):
                spec["timeout_seconds"] = float(entry["timeout_seconds"])
            has_custom_alias = False
            if isinstance(entry.get("alias"), str) and entry["alias"].strip():
                spec["alias"] = entry["alias"].strip()
                has_custom_alias = spec["alias"] != default_alias
            if isinstance(entry.get("physical_model"), str) and entry["physical_model"].strip():
                spec["physical_model"] = entry["physical_model"].strip()
            elif has_custom_alias:
                # Custom test configs that override alias without physical_model dispatch alias as-is.
                spec["physical_model"] = spec["alias"]
            if isinstance(entry.get("aliases"), list):
                spec["aliases"] = [str(a).strip() for a in entry["aliases"] if str(a).strip()]
            if isinstance(entry.get("api_path"), str) and entry["api_path"].strip():
                spec["api_path"] = entry["api_path"].strip()
            if isinstance(entry.get("engine"), str) and entry["engine"].strip():
                spec["engine"] = entry["engine"].strip()
            if (
                isinstance(entry.get("max_concurrency"), int)
                and not isinstance(entry.get("max_concurrency"), bool)
                and entry["max_concurrency"] >= 1
            ):
                spec["max_concurrency"] = entry["max_concurrency"]
            if isinstance(entry.get("queue_wait_seconds"), (int, float)) and not isinstance(
                entry.get("queue_wait_seconds"), bool
            ):
                spec["queue_wait_seconds"] = max(0.0, float(entry["queue_wait_seconds"]))
        merged[name] = spec
    return merged


def resolve_default_model() -> str:
    """Resolve default logical model alias from env override, router.yml defaults.model, or chat alias."""
    env_model = os.environ.get("LROUT_DEFAULT_MODEL", "").strip()
    if env_model:
        return env_model
    defaults = load_router_config().get("defaults")
    if isinstance(defaults, dict) and isinstance(defaults.get("model"), str):
        val = defaults["model"].strip()
        if val:
            return val
    return resolve_service_alias("chat") or "chat"


def resolve_service_timeout(service: str | None) -> float:
    """Resolve read timeout seconds from env override, router.yml, or built-in defaults."""
    backends = _configured_backends()
    yaml_default = (
        float(backends[service]["timeout_seconds"])
        if service and service in backends
        else SERVICE_TIMEOUT_DEFAULTS.get(service or "", 120.0)
    )
    env_var_name = f"LROUT_{service.upper()}_TIMEOUT" if service else "LROUT_DEFAULT_TIMEOUT"
    raw = os.environ.get(env_var_name)
    if raw is not None and raw.strip():
        try:
            return float(raw.strip())
        except ValueError:
            pass
    return yaml_default


def resolve_connect_timeout() -> float:
    raw = os.environ.get("LROUT_CONNECT_TIMEOUT")
    if raw is not None and raw.strip():
        try:
            return float(raw.strip())
        except ValueError:
            pass
    defaults = load_router_config().get("defaults")
    if isinstance(defaults, dict) and isinstance(
        defaults.get("connect_timeout_seconds"), (int, float)
    ):
        return float(defaults["connect_timeout_seconds"])
    return 5.0


def resolve_service_alias(name: str) -> str:
    """Resolve the canonical logical model alias for a service from env overrides, router.yml, or defaults."""
    backends = _configured_backends()
    yaml_alias = str(backends.get(name, {}).get("alias") or DEFAULT_SERVICE_ALIASES.get(name, name))
    if name == "chat":
        strata_val = os.environ.get("LCHAT_STRATA_ENABLED", "0")
        if strata_val.lower() not in ("0", "false", "no"):
            return os.environ.get("LCHAT_STRATA_ALIAS") or yaml_alias or "chat"
        return (
            os.environ.get("LROUT_CHAT_ALIAS")
            or os.environ.get("LCHAT_ALIAS")
            or yaml_alias
            or DEFAULT_SERVICE_ALIASES["chat"]
        )

    prefixes = SERVICE_ENV_PREFIXES.get(name, [f"LROUT_{name.upper()}"])
    for pfx in prefixes:
        val = os.environ.get(f"{pfx}_ALIAS")
        if val:
            return val
    return yaml_alias


def resolve_service_physical_model(name: str) -> str:
    """Resolve the physical backend model ID used for dispatch, telemetry, /status, and response headers."""
    env_key = f"LROUT_{name.upper()}_PHYSICAL_MODEL"
    env_val = os.environ.get(env_key, "").strip()
    if env_val:
        return env_val
    backends = _configured_backends()
    spec = backends.get(name, {})
    physical = str(spec.get("physical_model") or "").strip()
    if physical:
        return physical
    return DEFAULT_SERVICE_PHYSICAL_MODELS.get(name) or resolve_service_alias(name)


def is_stale_model_alias(model_name: str | None) -> bool:
    """Return True when *model_name* is a retired legacy alias not explicitly configured."""
    if not isinstance(model_name, str):
        return False
    low = model_name.strip().lower()
    if not low or low not in STALE_MODEL_ALIASES:
        return False
    for svc_name, spec in _configured_backends().items():
        alias = str(spec.get("alias") or "").strip().lower()
        if low == alias or (svc_name == "chat" and low == f"{alias}-thinking"):
            return False
        if any(low == str(a).strip().lower() for a in (spec.get("aliases") or [])):
            return False
    return True


def _stale_model_error_response(model_name: str) -> JSONResponse:
    allowed = ", ".join(LOGICAL_MODEL_ALIASES)
    return JSONResponse(
        status_code=400,
        content={
            "error": {
                "message": (
                    f"Model alias '{model_name}' has been retired. "
                    f"Use canonical logical aliases: {allowed}."
                ),
                "type": "invalid_request_error",
                "code": "model_not_found",
            }
        },
    )


def _reject_if_stale_model(model_name: str | None) -> JSONResponse | None:
    if isinstance(model_name, str) and is_stale_model_alias(model_name):
        return _stale_model_error_response(model_name.strip())
    return None


def resolve_service_secondary_aliases(name: str) -> list[str]:
    """Resolve secondary model aliases from env overrides or router.yml."""
    if name == "chat":
        sec_str = (
            os.environ.get("LROUT_CHAT_ALIASES")
            or os.environ.get("LCHAT_STRATA_ALIASES")
            or os.environ.get("LCHAT_ALIASES")
        )
        if sec_str is not None:
            return [s.strip() for s in sec_str.split(",") if s.strip()]
    else:
        env_sec = os.environ.get(f"LROUT_{name.upper()}_ALIASES")
        if env_sec is not None:
            return [s.strip() for s in env_sec.split(",") if s.strip()]
    backends = _configured_backends()
    aliases = backends.get(name, {}).get("aliases")
    if isinstance(aliases, list):
        return [str(a).strip() for a in aliases if str(a).strip()]
    return list(DEFAULT_SERVICE_SECONDARY_ALIASES.get(name, []))


def resolve_service_from_model_id(model_id: str, default_svc: str) -> str:
    """Resolve the proper service name for a given model ID to apply correct pricing and mapping."""
    model_lower = model_id.strip().lower()
    if "embedding" in model_lower:
        return "embedding"
    elif "reranker" in model_lower or "rerank" in model_lower:
        return "rerank"
    elif "tts" in model_lower or "kokoro" in model_lower or "pocket" in model_lower:
        return "tts"
    elif "whisper" in model_lower or "parakeet" in model_lower or "stt" in model_lower:
        return "stt"
    elif "image" in model_lower:
        return "image"
    elif (
        model_lower in ("fim", "autocomplete")
        or "fim" in model_lower
        or "sweep-next-edit" in model_lower
        or "mellum" in model_lower
        or model_lower == resolve_service_alias("fim").lower()
        or model_lower in [a.lower() for a in resolve_service_secondary_aliases("fim")]
    ):
        return "fim"
    elif (
        model_lower in ("tiny", "fast")
        or "nanbeige" in model_lower
        or model_lower == resolve_service_alias("tiny").lower()
        or model_lower in [a.lower() for a in resolve_service_secondary_aliases("tiny")]
    ):
        return "tiny"
    return default_svc


def normalize_speech_language(raw_lang: str | None) -> str | None:
    """Normalize explicit language tags/names to 'de' or 'en', or return None."""
    if not isinstance(raw_lang, str):
        return None
    low = raw_lang.strip().lower()
    if not low or low == "auto":
        return None
    if low in ("de", "german", "deutsch") or low.startswith(("de-", "de_")):
        return "de"
    if low in ("en", "english") or low.startswith(("en-", "en_")):
        return "en"
    return None


def resolve_voice_config() -> dict[str, Any]:
    """Resolve declarative voice routing configuration from router.yml with env overrides."""
    raw_voice = load_router_config().get("voice")
    cfg_dict = raw_voice if isinstance(raw_voice, dict) else {}

    raw_default_lang = os.environ.get("LROUT_VOICE_DEFAULT_LANGUAGE") or str(
        cfg_dict.get("default_language") or DEFAULT_VOICE_CONFIG["default_language"]
    )
    default_lang = normalize_speech_language(raw_default_lang) or "en"

    auto_raw = os.environ.get("LROUT_VOICE_AUTO_DETECT")
    if auto_raw is not None and auto_raw.strip():
        auto_detect = auto_raw.strip().lower() not in ("0", "false", "no", "off")
    elif isinstance(cfg_dict.get("auto_detect"), bool):
        auto_detect = bool(cfg_dict["auto_detect"])
    else:
        auto_detect = bool(DEFAULT_VOICE_CONFIG["auto_detect"])

    de_voice = (
        os.environ.get("LROUT_VOICE_DE")
        or str(cfg_dict.get("de_voice") or DEFAULT_VOICE_CONFIG["de_voice"])
    ).strip() or str(DEFAULT_VOICE_CONFIG["de_voice"])
    en_voice = (
        os.environ.get("LROUT_VOICE_EN")
        or str(cfg_dict.get("en_voice") or DEFAULT_VOICE_CONFIG["en_voice"])
    ).strip() or str(DEFAULT_VOICE_CONFIG["en_voice"])

    raw_formats = cfg_dict.get("supported_formats")
    if isinstance(raw_formats, list) and raw_formats:
        supported_formats = [str(f).strip().lower() for f in raw_formats if str(f).strip()]
    else:
        supported_formats = list(DEFAULT_VOICE_CONFIG["supported_formats"])

    raw_cleanup = cfg_dict.get("dictation_cleanup")
    cleanup_dict = raw_cleanup if isinstance(raw_cleanup, dict) else {}
    cleanup_enabled = (
        bool(cleanup_dict["enabled"]) if isinstance(cleanup_dict.get("enabled"), bool) else True
    )
    cleanup_model = (
        str(cleanup_dict.get("model") or DEFAULT_DICTATION_CLEANUP_MODEL).strip()
        or DEFAULT_DICTATION_CLEANUP_MODEL
    )
    raw_cleanup_timeout = cleanup_dict.get("timeout_seconds")
    cleanup_timeout = (
        float(raw_cleanup_timeout)
        if isinstance(raw_cleanup_timeout, (int, float))
        and not isinstance(raw_cleanup_timeout, bool)
        else DEFAULT_DICTATION_CLEANUP_TIMEOUT
    )

    raw_rt = cfg_dict.get("realtime")
    rt_dict = raw_rt if isinstance(raw_rt, dict) else {}
    vad_model_path = (
        str(rt_dict.get("vad_model_path") or DEFAULT_VAD_MODEL_PATH).strip()
        or DEFAULT_VAD_MODEL_PATH
    )
    raw_vad_thr = rt_dict.get("vad_threshold")
    vad_threshold = (
        float(raw_vad_thr)
        if isinstance(raw_vad_thr, (int, float)) and not isinstance(raw_vad_thr, bool)
        else DEFAULT_VAD_THRESHOLD
    )
    raw_sil = rt_dict.get("silence_ms")
    silence_ms = (
        int(raw_sil)
        if isinstance(raw_sil, int) and not isinstance(raw_sil, bool)
        else DEFAULT_SILENCE_MS
    )
    raw_sr_in = rt_dict.get("sample_rate_in")
    sample_rate_in = (
        int(raw_sr_in)
        if isinstance(raw_sr_in, int) and not isinstance(raw_sr_in, bool)
        else DEFAULT_SAMPLE_RATE_IN
    )
    raw_sr_out = rt_dict.get("sample_rate_out")
    sample_rate_out = (
        int(raw_sr_out)
        if isinstance(raw_sr_out, int) and not isinstance(raw_sr_out, bool)
        else DEFAULT_SAMPLE_RATE_OUT
    )

    return {
        "default_language": default_lang,
        "auto_detect": auto_detect,
        "de_voice": de_voice,
        "en_voice": en_voice,
        "supported_formats": supported_formats,
        "dictation_cleanup": {
            "enabled": cleanup_enabled,
            "model": cleanup_model,
            "timeout_seconds": cleanup_timeout,
        },
        "realtime": {
            "vad_model_path": vad_model_path,
            "vad_threshold": vad_threshold,
            "silence_ms": silence_ms,
            "sample_rate_in": sample_rate_in,
            "sample_rate_out": sample_rate_out,
        },
    }


def detect_speech_language(
    text: str,
    *,
    explicit_language: str | None = None,
    default_language: str = "en",
    auto_detect: bool = True,
) -> str:
    """Detect DE vs EN deterministically using explicit language first, then umlaut/stopword heuristic."""
    norm_explicit = normalize_speech_language(explicit_language)
    if norm_explicit is not None:
        return norm_explicit

    fallback = normalize_speech_language(default_language) or "en"
    if not auto_detect or not text.strip():
        return fallback

    umlaut_count = len(_DE_UMLAUT_RE.findall(text))
    words = _VOICE_WORD_RE.findall(text.lower())
    de_hits = sum(1 for w in words if w in _DE_STOPWORDS)
    en_hits = sum(1 for w in words if w in _EN_STOPWORDS)

    de_score = umlaut_count * 2 + de_hits
    en_score = en_hits
    if de_score > en_score:
        return "de"
    if en_score > de_score:
        return "en"
    return fallback


def resolve_speech_voice(
    data: Mapping[str, Any] | None,
    voice_cfg: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Resolve target TTS voice and language ('de' | 'en') from request payload & voice config."""
    cfg = voice_cfg if voice_cfg is not None else resolve_voice_config()
    payload = data if isinstance(data, Mapping) else {}
    raw_voice = payload.get("voice")
    voice_str = raw_voice.strip() if isinstance(raw_voice, str) else ""
    explicit_lang = payload.get("language") if isinstance(payload.get("language"), str) else None
    text = str(payload.get("input") or payload.get("text") or "")

    lang = detect_speech_language(
        text,
        explicit_language=explicit_lang,
        default_language=str(cfg["default_language"]),
        auto_detect=bool(cfg["auto_detect"]),
    )
    if not voice_str or voice_str.lower() == "auto":
        resolved = str(cfg["de_voice"] if lang == "de" else cfg["en_voice"])
        return resolved, lang
    return voice_str, lang


async def transcode_wav_audio(wav_bytes: bytes, target_format: str) -> tuple[bytes, str]:
    """Transcode backend WAV audio to ``wav``, ``mp3``, or ``opus`` via pipe-only ``ffmpeg``."""
    fmt = target_format.strip().lower()
    if fmt == "wav":
        return wav_bytes, SPEECH_FORMAT_MEDIA_TYPES["wav"]
    if fmt == "mp3":
        if wav_bytes.startswith(b"ID3") or (
            len(wav_bytes) >= 2 and wav_bytes[0] == 0xFF and (wav_bytes[1] & 0xE0) == 0xE0
        ):
            return wav_bytes, SPEECH_FORMAT_MEDIA_TYPES["mp3"]
        ffmpeg_cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "wav",
            "-i",
            "pipe:0",
            "-f",
            "mp3",
            "-codec:a",
            "libmp3lame",
            "-q:a",
            "2",
            "pipe:1",
        ]
    elif fmt == "opus":
        if wav_bytes.startswith(b"OggS"):
            return wav_bytes, SPEECH_FORMAT_MEDIA_TYPES["opus"]
        ffmpeg_cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "wav",
            "-i",
            "pipe:0",
            "-f",
            "ogg",
            "-codec:a",
            "libopus",
            "-b:a",
            "64k",
            "-vbr",
            "on",
            "pipe:1",
        ]
    else:
        raise ValueError(f"Unsupported audio transcode format: {target_format!r}")

    proc = await asyncio.create_subprocess_exec(
        *ffmpeg_cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(input=wav_bytes), timeout=60.0)
    except TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"ffmpeg transcode to {fmt} timed out") from exc

    if proc.returncode != 0 or not stdout:
        err_detail = stderr.decode("utf-8", errors="replace").strip()[:300]
        raise RuntimeError(
            f"ffmpeg transcode to {fmt} failed (rc={proc.returncode}): {err_detail or 'empty output'}"
        )
    return stdout, SPEECH_FORMAT_MEDIA_TYPES[fmt]


def get_enabled_services() -> dict[str, bool]:
    """Services expected online: env overrides > router.yml enabled flags > built-in defaults."""

    def truthy(value: Any) -> bool | None:
        if value is None or not str(value).strip():
            return None
        return str(value).strip().lower() not in ("0", "false", "no", "off")

    def resolve(keys: list[str], default_val: bool) -> bool:
        for key in keys:
            decided = truthy(os.environ.get(key))
            if decided is not None:
                return decided
        return default_val

    backends = _configured_backends()
    enabled: dict[str, bool] = {}
    for name, spec in backends.items():
        prefixes = SERVICE_ENV_PREFIXES.get(name, [f"LROUT_{name.upper()}"])
        env_keys = [f"{pfx}_ENABLED" for pfx in prefixes]
        enabled[name] = resolve(env_keys, bool(spec.get("enabled", True)))

    # Strata serves the local chat backend, so enabling it means chat is expected.
    if (
        truthy(os.environ.get("LCHAT_STRATA_ENABLED"))
        and truthy(os.environ.get("LROUT_CHAT_ENABLED")) is None
    ):
        enabled["chat"] = True
    return enabled


def get_service_status() -> dict[str, Any]:
    """Expected backend services versus those confirmed online by discovery.

    Single source for the health endpoint, the usage payload, Prometheus, and the UI.
    """
    expected = [name for name, enabled in get_enabled_services().items() if enabled]
    missing = [name for name in expected if name not in available_services]
    return {
        "expected": expected,
        "online": [name for name in expected if name not in missing],
        "missing": missing,
        "degraded": bool(missing),
    }


def _set_service_availability(svc_name: str, online: bool) -> None:
    """Update backend online set and emit health_change SSE event on up/down transitions."""
    was_online = svc_name in available_services
    if online:
        available_services.add(svc_name)
    else:
        available_services.discard(svc_name)
    if was_online != online:
        router_event_bus.publish_health_change(
            service=svc_name,
            online=online,
            status=get_service_status(),
        )


async def check_service(name: str, url: str) -> list[dict] | None:
    """Check if a service is available.

    Returns a list of models if available, or None if not available.
    """
    match = re.search(r"//([^/:]+)(?::(\d+))?", url)
    if not match:
        if is_debug():
            print(
                f"[ROUTER CHECK] Invalid URL '{url}' for service '{name}'",
                file=sys.stderr,
            )
        return None
    host = match.group(1)
    port = int(match.group(2)) if match.group(2) else 80

    if is_debug():
        print(f"[ROUTER CHECK] Probing service '{name}' at {url}...", file=sys.stderr)

    if name in ("chat", "tiny", "fim", "embedding", "rerank", "tts"):
        try:
            models_url = f"{url}/v1/models"
            if is_debug():
                print(f"[ROUTER CHECK] Attempting GET {models_url}...", file=sys.stderr)
            resp = await client.get(models_url, timeout=1.0)
            if is_debug():
                print(
                    f"[ROUTER CHECK] GET {models_url} -> status {resp.status_code}",
                    file=sys.stderr,
                )
            if resp.status_code == 200:
                data = resp.json().get("data", [])
                return data
            elif resp.status_code == 404:
                health_url = f"{url}/health"
                if is_debug():
                    print(
                        f"[ROUTER CHECK] GET {models_url} returned 404. Probing fallback GET {health_url}...",
                        file=sys.stderr,
                    )
                hresp = await client.get(health_url, timeout=1.0)
                if is_debug():
                    print(
                        f"[ROUTER CHECK] GET {health_url} -> status {hresp.status_code}",
                        file=sys.stderr,
                    )
                if hresp.status_code == 200:
                    return []
        except Exception as exc:
            if is_debug():
                print(
                    f"[ROUTER CHECK] Probe error for '{name}' at {url}: {exc}",
                    file=sys.stderr,
                )
            pass
        if name == "tts":
            try:
                reader, writer = await asyncio.open_connection(host, port)
                writer.close()
                await writer.wait_closed()
                return []
            except Exception:
                return None
    else:
        # For STT and Image: check if port is open
        try:
            if is_debug():
                print(
                    f"[ROUTER CHECK] Opening TCP connection to {host}:{port} for '{name}'...",
                    file=sys.stderr,
                )
            reader, writer = await asyncio.open_connection(host, port)
            writer.close()
            await writer.wait_closed()
            if is_debug():
                print(
                    f"[ROUTER CHECK] TCP connection to {host}:{port} for '{name}' succeeded.",
                    file=sys.stderr,
                )
            return []
        except Exception as exc:
            if is_debug():
                print(
                    f"[ROUTER CHECK] TCP connection to {host}:{port} for '{name}' failed: {exc}",
                    file=sys.stderr,
                )
            return None


def _init_fallback_inventory():
    """Seed inventory with canonical logical aliases so the router responds immediately at startup."""
    global model_inventory_list, model_to_service
    model_inventory_list = []
    model_to_service = {}

    pricing_cfg = load_pricing()
    for name in _configured_backends():
        alias = resolve_service_alias(name)
        if alias:
            true_svc = resolve_service_from_model_id(alias, name)
            model_to_service[alias] = true_svc
            entry: dict[str, Any] = {
                "id": alias,
                "object": "model",
                "owned_by": "local-inference",
            }
            pricing = _get_service_pricing(true_svc, config=pricing_cfg)
            if pricing:
                entry["pricing"] = pricing
            model_inventory_list.append(entry)
            if name == "chat":
                thinking_id = f"{alias}-thinking"
                model_to_service[thinking_id] = name
                thinking_entry: dict[str, Any] = {
                    "id": thinking_id,
                    "object": "model",
                    "owned_by": "local-inference",
                }
                if pricing:
                    thinking_entry["pricing"] = pricing
                model_inventory_list.append(thinking_entry)

            for sa in resolve_service_secondary_aliases(name):
                model_to_service[sa] = name
                if name == "chat":
                    model_to_service[f"{sa}-thinking"] = name
                if not any(m.get("id") == sa for m in model_inventory_list):
                    sa_entry: dict[str, Any] = {
                        "id": sa,
                        "object": "model",
                        "owned_by": "local-inference",
                    }
                    if pricing:
                        sa_entry["pricing"] = pricing
                    model_inventory_list.append(sa_entry)


def _merge_discovered_models(svc_name: str, models: list[dict]):
    """Mark a discovered backend online while keeping /v1/models strictly canonical.

    Logical model-class aliases (and any explicitly configured ``aliases:`` in
    ``router.yml``) are seeded by ``_init_fallback_inventory()``. Raw physical or
    retired model IDs reported by upstream backends (e.g. ``qwen3``,
    ``qwen2.5-coder-fim``, ``kokoro-tts``) must not be leaked into
    ``/v1/models`` or ``model_to_service`` because physical names live strictly
    in ``physical_model`` and ``X-MyPAI-Resolved-Model``.
    """
    global model_inventory_list, model_to_service, available_services

    _set_service_availability(svc_name, True)

    configured_ids = {str(m.get("id") or "").strip().lower() for m in model_inventory_list}
    for model_data in models:
        m_id = str(model_data.get("id") or "").strip()
        if not m_id:
            continue
        if is_stale_model_alias(m_id) or m_id.lower() not in configured_ids:
            continue
        true_svc = resolve_service_from_model_id(m_id, svc_name)
        model_to_service[m_id] = true_svc


def _systemd_object_path_to_service(object_path: str | None) -> str | None:
    """Decode a systemd D-Bus unit object path back to a logical router service name."""
    if not object_path:
        return None
    prefix = "/org/freedesktop/systemd1/unit/"
    if not object_path.startswith(prefix):
        return None
    encoded = object_path[len(prefix) :]
    unit_name = _SYSTEMD_HEX_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), encoded)
    return UNIT_TO_SERVICE.get(unit_name)


def _unwrap_dbus_value(val: Any) -> Any:
    return getattr(val, "value", val)


def _mark_backend_connect_error(service: str | None) -> None:
    """Passively mark a backend service offline on connection refusal (zero steady-state probes)."""
    if service and service in _configured_backends():
        _set_service_availability(service, False)


async def _probe_single_service(
    name: str,
    *,
    retries: int = 5,
    retry_delay_s: float = 0.5,
) -> bool:
    """Probe one backend after a systemd unit activation event until its socket responds."""
    config = resolve_config()
    url = config.get(name)
    if not url:
        return False
    attempts = max(1, int(retries))
    for attempt in range(attempts):
        res = await check_service(name, url)
        if res is not None:
            _merge_discovered_models(name, res)
            return True
        if attempt + 1 < attempts:
            await asyncio.sleep(retry_delay_s)
    _set_service_availability(name, False)
    return False


def handle_systemd_unit_signal(
    *,
    member: str,
    path: str | None,
    body: list[Any],
    expected_services: set[str] | None = None,
) -> tuple[str, str] | None:
    """Interpret a systemd D-Bus ``PropertiesChanged`` or ``JobRemoved`` signal.

    Returns ``(service_name, 'probe' | 'offline')`` when a known local-inference unit
    changed state, else ``None``.
    """
    if member == "PropertiesChanged" and len(body) >= 2:
        iface = str(_unwrap_dbus_value(body[0]) or "")
        if iface != "org.freedesktop.systemd1.Unit":
            return None
        svc = _systemd_object_path_to_service(path)
        if svc is None or (expected_services is not None and svc not in expected_services):
            return None
        changed = body[1]
        if not isinstance(changed, dict) or "ActiveState" not in changed:
            return None
        active_state = str(_unwrap_dbus_value(changed["ActiveState"]) or "").strip().lower()
        if active_state == "active":
            return (svc, "probe")
        if active_state in ("inactive", "failed", "deactivating"):
            return (svc, "offline")
        return None

    if member == "JobRemoved" and len(body) >= 4:
        unit_name = str(_unwrap_dbus_value(body[2]) or "").strip()
        result = str(_unwrap_dbus_value(body[3]) or "").strip().lower()
        svc = UNIT_TO_SERVICE.get(unit_name)
        if svc is None or (expected_services is not None and svc not in expected_services):
            return None
        if result == "done":
            return (svc, "probe")
        if result in ("failed", "canceled", "timeout"):
            return (svc, "offline")
    return None


async def _watch_systemd_backend_units(expected_services: list[str]) -> None:
    """Subscribe to user systemd D-Bus unit signals instead of running 60s backend probe polls."""
    try:
        from dbus_fast import BusType, Message, MessageType
        from dbus_fast.aio import MessageBus
    except ImportError:
        log.debug("dbus_fast unavailable; backend availability stays passive (zero polling)")
        return

    expected_set = set(expected_services)
    probe_tasks: dict[str, asyncio.Task[bool]] = {}
    bus: Any = None
    try:
        bus = await MessageBus(bus_type=BusType.SESSION).connect()
        # Ask systemd user manager to emit unit lifecycle signals.
        sub_msg = Message(
            destination="org.freedesktop.systemd1",
            path="/org/freedesktop/systemd1",
            interface="org.freedesktop.systemd1.Manager",
            member="Subscribe",
        )
        await bus.call(sub_msg)

        for rule in (
            "type='signal',sender='org.freedesktop.systemd1',"
            "interface='org.freedesktop.systemd1.Manager',member='JobRemoved'",
            "type='signal',sender='org.freedesktop.systemd1',"
            "interface='org.freedesktop.DBus.Properties',member='PropertiesChanged',"
            "arg0='org.freedesktop.systemd1.Unit'",
        ):
            await bus.call(
                Message(
                    destination="org.freedesktop.DBus",
                    path="/org/freedesktop/DBus",
                    interface="org.freedesktop.DBus",
                    member="AddMatch",
                    signature="s",
                    body=[rule],
                )
            )

        def _on_message(msg: Any) -> bool | None:
            if getattr(msg, "message_type", None) != MessageType.SIGNAL:
                return None
            action = handle_systemd_unit_signal(
                member=str(getattr(msg, "member", "") or ""),
                path=getattr(msg, "path", None),
                body=list(getattr(msg, "body", None) or ()),
                expected_services=expected_set,
            )
            if action is None:
                return None
            svc, kind = action
            if kind == "offline":
                prev = probe_tasks.pop(svc, None)
                if prev is not None and not prev.done():
                    prev.cancel()
                _set_service_availability(svc, False)
            elif kind == "probe":
                prev = probe_tasks.get(svc)
                if prev is not None and not prev.done():
                    prev.cancel()
                task = asyncio.create_task(_probe_single_service(svc), name=f"probe-{svc}")
                probe_tasks[svc] = task
                task.add_done_callback(
                    lambda t, s=svc: probe_tasks.pop(s, None) if probe_tasks.get(s) is t else None
                )
            return None

        bus.add_message_handler(_on_message)
        log.debug("Subscribed to systemd D-Bus unit signals for %s", expected_services)
        await bus.wait_for_disconnect()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug(
            "systemd D-Bus unit watcher unavailable (%s); using passive ECONNREFUSED offline mode",
            exc,
        )
    finally:
        for task in list(probe_tasks.values()):
            if not task.done():
                task.cancel()
        if probe_tasks:
            await asyncio.gather(*list(probe_tasks.values()), return_exceptions=True)
        probe_tasks.clear()
        if bus is not None:
            try:
                bus.disconnect()
            except Exception:
                pass


async def discover_services_background():
    """Startup discovery followed by event-driven systemd D-Bus unit watching (zero 60s poll)."""
    global model_inventory_list, model_to_service, available_services

    if LROUT_MOCK_BACKENDS:
        _init_fallback_inventory()
        for s in LOGICAL_MODEL_ALIASES:
            available_services.add(s)
        return

    # Seed inventory from configured aliases so the router works immediately
    _init_fallback_inventory()
    log.debug("Fallback inventory seeded: %s", [m["id"] for m in model_inventory_list])

    enabled_services = get_enabled_services()
    expected_services = [
        name
        for name, enabled in enabled_services.items()
        if enabled and not (name == "embedding" and not enabled_services["embedding"])
    ]
    log.debug("Async startup service detection (timeout 120s): %s", expected_services)

    # Phase 1: Bounded startup convergence (up to 120s timeout while services boot in parallel)
    start_time = asyncio.get_running_loop().time()
    timeout = 120.0
    poll_interval = 2.0

    while True:
        try:
            config = resolve_config()
            for name in expected_services:
                if name not in available_services:
                    res = await check_service(name, config[name])
                    if res is not None:
                        _merge_discovered_models(name, res)

            missing = [s for s in expected_services if s not in available_services]
            if not missing:
                log.info(
                    "All expected inference services are online and ready (%s)",
                    expected_services,
                )
                break

            elapsed = asyncio.get_running_loop().time() - start_time
            if elapsed >= timeout:
                log.warning(
                    "Not all expected inference services came online within %ds. "
                    "Missing services: %s. Continuing in degraded mode; "
                    "requests routed to them will fail until they come up.",
                    int(timeout),
                    ", ".join(missing),
                )
                break

            await asyncio.sleep(poll_interval)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            log.warning("Startup discovery probe error: %s", exc)
            await asyncio.sleep(poll_interval)

    # Phase 2: Pure event-driven systemd D-Bus watcher (zero 60s steady-state probe polling)
    await _watch_systemd_backend_units(expected_services)


def _is_tiny_model_name(model_name: str) -> bool:
    """Return True when *model_name* targets the configured ``tiny`` backend/aliases."""
    low = model_name.strip().lower()
    if not low or is_stale_model_alias(low):
        return False
    tiny_alias = resolve_service_alias("tiny").strip().lower()
    tiny_physical = resolve_service_physical_model("tiny").strip().lower()
    tiny_aliases = {a.strip().lower() for a in resolve_service_secondary_aliases("tiny")}
    tiny_aliases.add("tiny")
    if tiny_alias:
        tiny_aliases.add(tiny_alias)
    if tiny_physical:
        tiny_aliases.add(tiny_physical)
    return low in tiny_aliases


def _is_fim_model_name(model_name: str) -> bool:
    """Return True when *model_name* targets the configured ``fim`` backend/aliases."""
    low = model_name.strip().lower()
    if not low or is_stale_model_alias(low):
        return False
    fim_alias = resolve_service_alias("fim").strip().lower()
    fim_physical = resolve_service_physical_model("fim").strip().lower()
    fim_aliases = {a.strip().lower() for a in resolve_service_secondary_aliases("fim")}
    fim_aliases.add("fim")
    if fim_alias:
        fim_aliases.add(fim_alias)
    if fim_physical:
        fim_aliases.add(fim_physical)
    return low in fim_aliases


def _is_service_alias_or_thinking(service: str, model_name: str) -> bool:
    low = model_name.strip().lower()
    if not low:
        return True
    alias = resolve_service_alias(service).strip().lower()
    if low == alias or (service == "chat" and low == f"{alias}-thinking"):
        return True
    sec = {a.strip().lower() for a in resolve_service_secondary_aliases(service)}
    if low in sec or (service == "chat" and any(low == f"{a}-thinking" for a in sec)):
        return True
    return False


def resolve_target_service(model_name: str) -> str:
    """Resolve the target service name ('chat', 'tiny', 'embedding', etc.) based on the requested model name."""
    if not model_name:
        default_model = resolve_default_model()
        if default_model and default_model in model_to_service:
            return model_to_service[default_model]
        chat_alias = resolve_service_alias("chat")
        if chat_alias and chat_alias in model_to_service:
            return model_to_service[chat_alias]
        return "chat"

    if _is_fim_model_name(model_name):
        return "fim"

    if _is_tiny_model_name(model_name):
        return "tiny"

    low = model_name.strip().lower()
    for svc_name in _configured_backends():
        if _is_service_alias_or_thinking(svc_name, low):
            return svc_name
        if low == resolve_service_physical_model(svc_name).strip().lower():
            return svc_name

    # Exact match in inventory
    if model_name in model_to_service:
        return model_to_service[model_name]

    # Clean thinking suffix check
    if model_name.endswith("-thinking"):
        base_name = model_name[:-9]
        if base_name in model_to_service:
            return model_to_service[base_name]

    # Fallback substring matching rules
    if "embedding" in low:
        return "embedding"
    elif "rerank" in low:
        return "rerank"
    return "chat"


def resolve_target_service_and_model(model_name: str) -> tuple[str, str]:
    """Resolve both the target service name and normalized model name."""
    clean = model_name.strip() if isinstance(model_name, str) else ""
    if not clean:
        resolved_model = resolve_default_model() or resolve_service_alias("chat") or "chat"
    else:
        resolved_model = clean
    return resolve_target_service(resolved_model), resolved_model


# --- Usage Tracking helper functions ---


def get_token_count(text: str) -> int:
    """Helper to count tokens in a string using tiktoken (cl100k_base)."""
    if not text:
        return 0
    try:
        encoding = tiktoken.get_encoding("cl100k_base")
        return len(encoding.encode(text))
    except Exception:
        return len(text.split())


_db_conn: sqlite3.Connection | None = None
_db_lock = threading.Lock()
_db_dirty: bool = False


def get_usage_db_path() -> str:
    target_dir = default_xdg_state_home() / "local-router"
    target_dir.mkdir(parents=True, exist_ok=True)
    return str(target_dir / "local-router-usage.db")


def get_usage_file_path() -> str:
    """Backward compatibility alias pointing to SQLite usage DB."""
    return get_usage_db_path()


def _migrate_request_events_schema(conn: sqlite3.Connection) -> None:
    """Idempotently add Phase 18 correlation/audit columns and partial indexes to ``request_events``."""
    existing_cols = {
        str(row[1]).lower() for row in conn.execute("PRAGMA table_info(request_events)").fetchall()
    }
    for col_name, col_type in (
        ("call_id", "TEXT"),
        ("parent_call_id", "TEXT"),
        ("resolved_model", "TEXT"),
        ("endpoint", "TEXT"),
        ("error", "TEXT"),
    ):
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE request_events ADD COLUMN {col_name} {col_type};")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_requests_call_id "
        "ON request_events (call_id) WHERE call_id IS NOT NULL;"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_requests_parent_call_id "
        "ON request_events (parent_call_id) WHERE parent_call_id IS NOT NULL;"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_requests_errors_ts "
        "ON request_events (status_code, timestamp DESC) WHERE status_code >= 400;"
    )


def _migrate_weekly_aggregates_schema(conn: sqlite3.Connection) -> None:
    """Idempotently create and migrate the 2-year (104-week) ISO-week ``weekly_aggregates`` table."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS weekly_aggregates (
            iso_week TEXT NOT NULL,
            week_start TEXT NOT NULL,
            week_end TEXT NOT NULL,
            timezone TEXT NOT NULL DEFAULT 'Europe/Berlin',
            agent TEXT NOT NULL,
            service TEXT NOT NULL,
            model TEXT NOT NULL,
            calls INTEGER NOT NULL DEFAULT 0,
            streaming_calls INTEGER NOT NULL DEFAULT 0,
            calls_post INTEGER NOT NULL DEFAULT 0,
            uncached_input INTEGER NOT NULL DEFAULT 0,
            cached_input INTEGER NOT NULL DEFAULT 0,
            cached_write INTEGER NOT NULL DEFAULT 0,
            output INTEGER NOT NULL DEFAULT 0,
            duration_post REAL NOT NULL DEFAULT 0.0,
            duration_streaming REAL NOT NULL DEFAULT 0.0,
            median_tok_s REAL,
            p95_tok_s REAL,
            median_duration_s REAL,
            p95_duration_s REAL,
            errors_json TEXT NOT NULL DEFAULT '{}',
            updated_at REAL NOT NULL DEFAULT 0.0,
            PRIMARY KEY (iso_week, agent, service, model)
        );
        """
    )
    existing_cols = {
        str(row[1]).lower()
        for row in conn.execute("PRAGMA table_info(weekly_aggregates)").fetchall()
    }
    for col_name, col_def in (
        ("week_start", "TEXT NOT NULL DEFAULT ''"),
        ("week_end", "TEXT NOT NULL DEFAULT ''"),
        ("timezone", "TEXT NOT NULL DEFAULT 'Europe/Berlin'"),
        ("streaming_calls", "INTEGER NOT NULL DEFAULT 0"),
        ("calls_post", "INTEGER NOT NULL DEFAULT 0"),
        ("uncached_input", "INTEGER NOT NULL DEFAULT 0"),
        ("cached_input", "INTEGER NOT NULL DEFAULT 0"),
        ("cached_write", "INTEGER NOT NULL DEFAULT 0"),
        ("output", "INTEGER NOT NULL DEFAULT 0"),
        ("duration_post", "REAL NOT NULL DEFAULT 0.0"),
        ("duration_streaming", "REAL NOT NULL DEFAULT 0.0"),
        ("median_tok_s", "REAL"),
        ("p95_tok_s", "REAL"),
        ("median_duration_s", "REAL"),
        ("p95_duration_s", "REAL"),
        ("errors_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("updated_at", "REAL NOT NULL DEFAULT 0.0"),
    ):
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE weekly_aggregates ADD COLUMN {col_name} {col_def};")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_weekly_aggregates_week_start "
        "ON weekly_aggregates (week_start DESC);"
    )


def _compute_percentile(sorted_vals: list[float], pct: float) -> float | None:
    """Compute a deterministic percentile (0..100) via linear interpolation on sorted floats."""
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 4)
    pos = (max(0.0, min(100.0, pct)) / 100.0) * (len(sorted_vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    val = sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac
    return round(val, 4)


def _merge_error_counts_json(existing_json: str | None, status_code: int) -> str:
    """Increment the HTTP status code bucket in a JSON error-count map when status_code >= 400."""
    try:
        parsed = json.loads(existing_json) if existing_json else {}
        counts = (
            {str(k): int(v) for k, v in parsed.items() if int(v) > 0}
            if isinstance(parsed, dict)
            else {}
        )
    except Exception:
        counts = {}
    if status_code >= 400:
        key = str(int(status_code))
        counts[key] = counts.get(key, 0) + 1
    return json.dumps(counts, sort_keys=True)


def rollup_weekly_aggregates(
    conn: sqlite3.Connection | None = None,
    *,
    iso_week: str | None = None,
    now: datetime.datetime | None = None,
    retention_weeks: int = WEEKLY_ROLLUP_RETENTION_WEEKS,
) -> dict[str, int]:
    """Recompute 2-year (104-week) ISO-week ``weekly_aggregates`` from SQLite history and prune old weeks.

    Aggregates exact counts, tokens, HTTP error status maps, and median/p95 ``tok/s`` & duration
    from ``request_events`` (grouped by ``Europe/Berlin`` Monday-Sunday ISO week). Any older weeks
    present only in ``daily_aggregates`` (after raw ``request_events`` pruning) are backfilled with
    token/call/error totals so 2-year history stays lossless.
    """
    own_conn = conn is None
    db_conn = get_db_connection() if own_conn else conn
    assert db_conn is not None
    now_ts = now.timestamp() if now is not None else time.time()
    cutoff_start = weekly_retention_cutoff_date(now, retention_weeks=retention_weeks).isoformat()

    def _run(c: sqlite3.Connection) -> dict[str, int]:
        _migrate_weekly_aggregates_schema(c)

        class _WeeklyBucket:
            __slots__ = (
                "week_start",
                "week_end",
                "calls",
                "streaming_calls",
                "calls_post",
                "uncached_input",
                "cached_input",
                "cached_write",
                "output",
                "duration_post",
                "duration_streaming",
                "tok_s_vals",
                "duration_vals",
                "errors",
            )

            def __init__(self, week_start: str, week_end: str) -> None:
                self.week_start = week_start
                self.week_end = week_end
                self.calls = 0
                self.streaming_calls = 0
                self.calls_post = 0
                self.uncached_input = 0
                self.cached_input = 0
                self.cached_write = 0
                self.output = 0
                self.duration_post = 0.0
                self.duration_streaming = 0.0
                self.tok_s_vals: list[float] = []
                self.duration_vals: list[float] = []
                self.errors: dict[str, int] = {}

        buckets: dict[tuple[str, str, str, str], _WeeklyBucket] = {}
        weeks_from_events: set[str] = set()

        for row in c.execute(
            """
            SELECT timestamp, date, agent, service, model,
                   uncached_input, cached_input, cached_write, output,
                   is_streaming, status_code, duration
            FROM request_events
            """
        ).fetchall():
            ts_val, day_str, agent, service, model = row[0], row[1], row[2], row[3], row[4]
            if ts_val is not None:
                win = iso_week_for_datetime(float(ts_val))
            elif day_str:
                try:
                    win = iso_week_for_date(datetime.date.fromisoformat(str(day_str)))
                except ValueError:
                    continue
            else:
                continue
            if win.week_start.isoformat() < cutoff_start:
                continue
            if iso_week is not None and win.iso_week != iso_week:
                continue

            weeks_from_events.add(win.iso_week)
            key = (
                win.iso_week,
                str(agent or "unknown"),
                str(service or "unknown"),
                str(model or "unknown"),
            )
            acc = buckets.get(key)
            if acc is None:
                acc = _WeeklyBucket(win.week_start.isoformat(), win.week_end.isoformat())
                buckets[key] = acc

            u_in = int(row[5] or 0)
            c_in = int(row[6] or 0)
            c_wr = int(row[7] or 0)
            out_tok = int(row[8] or 0)
            is_str = bool(row[9])
            status = int(row[10] or 200)
            dur = float(row[11] or 0.0)

            acc.calls += 1
            if is_str:
                acc.streaming_calls += 1
                acc.duration_streaming += dur
            else:
                acc.calls_post += 1
                acc.duration_post += dur
            acc.uncached_input += u_in
            acc.cached_input += c_in
            acc.cached_write += c_wr
            acc.output += out_tok
            if dur > 0.0:
                acc.duration_vals.append(dur)
                if out_tok > 0:
                    acc.tok_s_vals.append(out_tok / dur)
            if status >= 400:
                code_k = str(status)
                acc.errors[code_k] = acc.errors.get(code_k, 0) + 1

        # Backfill older weeks present in daily_aggregates but absent from raw request_events.
        for row in c.execute(
            """
            SELECT date, agent, service, model,
                   calls, streaming_calls, calls_post,
                   uncached_input, cached_input, cached_write, output,
                   duration_post, duration_streaming,
                   errors_streaming_json, errors_post_json
            FROM daily_aggregates
            """
        ).fetchall():
            day_str = str(row[0] or "")
            try:
                win = iso_week_for_date(datetime.date.fromisoformat(day_str))
            except ValueError:
                continue
            if win.week_start.isoformat() < cutoff_start:
                continue
            if iso_week is not None and win.iso_week != iso_week:
                continue
            if win.iso_week in weeks_from_events:
                continue

            key = (
                win.iso_week,
                str(row[1] or "unknown"),
                str(row[2] or "unknown"),
                str(row[3] or "unknown"),
            )
            acc = buckets.get(key)
            if acc is None:
                acc = _WeeklyBucket(win.week_start.isoformat(), win.week_end.isoformat())
                buckets[key] = acc

            acc.calls += int(row[4] or 0)
            acc.streaming_calls += int(row[5] or 0)
            acc.calls_post += int(row[6] or 0)
            acc.uncached_input += int(row[7] or 0)
            acc.cached_input += int(row[8] or 0)
            acc.cached_write += int(row[9] or 0)
            acc.output += int(row[10] or 0)
            acc.duration_post += float(row[11] or 0.0)
            acc.duration_streaming += float(row[12] or 0.0)
            for raw_err_json in (row[13], row[14]):
                try:
                    parsed_err = json.loads(raw_err_json) if raw_err_json else {}
                except Exception:
                    parsed_err = {}
                if isinstance(parsed_err, dict):
                    for k, v in parsed_err.items():
                        iv = int(v or 0)
                        if iv > 0:
                            acc.errors[str(k)] = acc.errors.get(str(k), 0) + iv

        upserted = 0
        for (wk, agent, service, model), acc in buckets.items():
            tok_s_sorted = sorted(acc.tok_s_vals)
            dur_sorted = sorted(acc.duration_vals)
            c.execute(
                """
                INSERT INTO weekly_aggregates (
                    iso_week, week_start, week_end, timezone,
                    agent, service, model,
                    calls, streaming_calls, calls_post,
                    uncached_input, cached_input, cached_write, output,
                    duration_post, duration_streaming,
                    median_tok_s, p95_tok_s, median_duration_s, p95_duration_s,
                    errors_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(iso_week, agent, service, model) DO UPDATE SET
                    week_start = excluded.week_start,
                    week_end = excluded.week_end,
                    timezone = excluded.timezone,
                    calls = excluded.calls,
                    streaming_calls = excluded.streaming_calls,
                    calls_post = excluded.calls_post,
                    uncached_input = excluded.uncached_input,
                    cached_input = excluded.cached_input,
                    cached_write = excluded.cached_write,
                    output = excluded.output,
                    duration_post = excluded.duration_post,
                    duration_streaming = excluded.duration_streaming,
                    median_tok_s = excluded.median_tok_s,
                    p95_tok_s = excluded.p95_tok_s,
                    median_duration_s = excluded.median_duration_s,
                    p95_duration_s = excluded.p95_duration_s,
                    errors_json = excluded.errors_json,
                    updated_at = excluded.updated_at;
                """,
                (
                    wk,
                    acc.week_start,
                    acc.week_end,
                    ROLLUP_TIMEZONE_NAME,
                    agent,
                    service,
                    model,
                    acc.calls,
                    acc.streaming_calls,
                    acc.calls_post,
                    acc.uncached_input,
                    acc.cached_input,
                    acc.cached_write,
                    acc.output,
                    acc.duration_post,
                    acc.duration_streaming,
                    _compute_percentile(tok_s_sorted, 50.0),
                    _compute_percentile(tok_s_sorted, 95.0),
                    _compute_percentile(dur_sorted, 50.0),
                    _compute_percentile(dur_sorted, 95.0),
                    json.dumps(acc.errors, sort_keys=True),
                    now_ts,
                ),
            )
            upserted += 1

        pruned = c.execute(
            "DELETE FROM weekly_aggregates WHERE week_start < ?;",
            (cutoff_start,),
        ).rowcount
        c.commit()
        return {"upserted": upserted, "pruned": max(0, int(pruned or 0))}

    if own_conn:
        with _db_lock:
            return _run(db_conn)
    return _run(db_conn)


def query_weekly_aggregates(
    weeks: int = WEEKLY_ROLLUP_RETENTION_WEEKS,
    *,
    conn: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """Query up to 104 ISO-week (Mo-So, Europe/Berlin) weekly rollup rows ordered chronologically."""
    clamped = max(1, min(int(weeks), WEEKLY_ROLLUP_RETENTION_WEEKS))
    own_conn = conn is None
    db_conn = get_db_connection() if own_conn else conn
    assert db_conn is not None

    def _run(c: sqlite3.Connection) -> list[dict[str, Any]]:
        _migrate_weekly_aggregates_schema(c)
        rows = c.execute(
            """
            WITH recent_weeks AS (
                SELECT DISTINCT iso_week, week_start
                FROM weekly_aggregates
                ORDER BY week_start DESC
                LIMIT ?
            )
            SELECT w.iso_week, w.week_start, w.week_end, w.timezone,
                   w.agent, w.service, w.model,
                   w.calls, w.streaming_calls, w.calls_post,
                   w.uncached_input, w.cached_input, w.cached_write, w.output,
                   w.duration_post, w.duration_streaming,
                   w.median_tok_s, w.p95_tok_s, w.median_duration_s, w.p95_duration_s,
                   w.errors_json, w.updated_at
            FROM weekly_aggregates w
            JOIN recent_weeks r ON r.iso_week = w.iso_week
            ORDER BY w.week_start ASC, w.service ASC, w.model ASC, w.agent ASC;
            """,
            (clamped,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                errors = json.loads(r[20]) if r[20] else {}
            except Exception:
                errors = {}
            out.append(
                {
                    "iso_week": r[0],
                    "week_start": r[1],
                    "week_end": r[2],
                    "timezone": r[3],
                    "agent": r[4],
                    "service": r[5],
                    "model": r[6],
                    "calls": int(r[7] or 0),
                    "streaming_calls": int(r[8] or 0),
                    "calls_post": int(r[9] or 0),
                    "uncached_input": int(r[10] or 0),
                    "cached_input": int(r[11] or 0),
                    "cached_write": int(r[12] or 0),
                    "output": int(r[13] or 0),
                    "duration_post": float(r[14] or 0.0),
                    "duration_streaming": float(r[15] or 0.0),
                    "median_tok_s": r[16],
                    "p95_tok_s": r[17],
                    "median_duration_s": r[18],
                    "p95_duration_s": r[19],
                    "errors": errors if isinstance(errors, dict) else {},
                    "updated_at": float(r[21] or 0.0),
                }
            )
        return out

    if own_conn:
        with _db_lock:
            return _run(db_conn)
    return _run(db_conn)


def _resolve_backend_name(service: str) -> str:
    svc = (service or "").strip().lower() or "unknown"
    backends = _configured_backends()
    engine = backends.get(svc, {}).get("engine")
    if isinstance(engine, str) and engine.strip():
        return engine.strip()
    return svc


def _summarize_http_error_buckets(errors: Mapping[str, Any] | None) -> dict[str, Any]:
    counts: dict[str, int] = {}
    status_5xx = 0
    status_504 = 0
    status_499 = 0
    status_4xx = 0
    total_errors = 0
    if isinstance(errors, Mapping):
        for raw_k, raw_v in errors.items():
            try:
                cnt = int(raw_v or 0)
            except (TypeError, ValueError):
                continue
            if cnt <= 0:
                continue
            key_str = str(raw_k).strip()
            try:
                code = int(key_str)
            except ValueError:
                counts[key_str] = counts.get(key_str, 0) + cnt
                total_errors += cnt
                continue
            if code == 499:
                # Benign client disconnect / cancel — tracked separately from router/backend errors.
                status_499 += cnt
                continue
            counts[key_str] = counts.get(key_str, 0) + cnt
            total_errors += cnt
            if 500 <= code <= 599:
                status_5xx += cnt
                if code == 504:
                    status_504 += cnt
            elif 400 <= code <= 499:
                status_4xx += cnt
    return {
        "total_errors": total_errors,
        "client_cancels": status_499,
        "status_5xx": status_5xx,
        "status_504": status_504,
        "status_499": status_499,
        "status_4xx": status_4xx,
        "errors_by_status": dict(sorted(counts.items())),
    }


def get_weekly_usage(
    weeks: int = 12,
    *,
    conn: sqlite3.Connection | None = None,
    refresh: bool = True,
) -> dict[str, Any]:
    """Return structured 2-year ISO-week (Mo-So, Europe/Berlin) usage buckets from ``weekly_aggregates``."""
    clamped = max(1, min(int(weeks), WEEKLY_ROLLUP_RETENTION_WEEKS))
    own_conn = conn is None
    db_conn = get_db_connection() if own_conn else conn
    assert db_conn is not None

    def _run(c: sqlite3.Connection) -> dict[str, Any]:
        _migrate_weekly_aggregates_schema(c)
        if refresh:
            existing_count = int(c.execute("SELECT COUNT(*) FROM weekly_aggregates;").fetchone()[0])
            if existing_count == 0:
                rollup_weekly_aggregates(c)
            else:
                rollup_weekly_aggregates(c, iso_week=iso_week_for_datetime().iso_week)

        rows = query_weekly_aggregates(weeks=clamped, conn=c)
        target_weeks = {str(r["iso_week"]) for r in rows}

        # Gather exact per-request tok/s & duration samples from request_events for any target weeks
        # still present in raw retention so totals / by_backend / by_model / by_service percentiles
        # are exact, falling back to persisted weekly_aggregates percentiles for pruned historical weeks.
        raw_samples: dict[tuple[str, str, str], tuple[list[float], list[float]]] = {}
        if target_weeks:
            for ev in c.execute(
                """
                SELECT timestamp, date, service, model, output, duration
                FROM request_events
                WHERE duration IS NOT NULL AND duration > 0
                """
            ).fetchall():
                ts_val, day_str, svc, mdl, out_tok, dur = ev
                if ts_val is not None:
                    wk = iso_week_for_datetime(float(ts_val)).iso_week
                elif day_str:
                    try:
                        wk = iso_week_for_date(datetime.date.fromisoformat(str(day_str))).iso_week
                    except ValueError:
                        continue
                else:
                    continue
                if wk not in target_weeks:
                    continue
                svc_s = str(svc or "unknown")
                mdl_s = str(mdl or "unknown")
                be_s = _resolve_backend_name(svc_s)
                dur_f = float(dur)
                out_i = int(out_tok or 0)
                tok_s_val = (out_i / dur_f) if out_i > 0 and dur_f > 0.0 else None
                for dim, key in (
                    ("totals", "totals"),
                    ("service", svc_s),
                    ("backend", be_s),
                    ("model", mdl_s),
                ):
                    slot = raw_samples.setdefault((wk, dim, key), ([], []))
                    slot[1].append(dur_f)
                    if tok_s_val is not None:
                        slot[0].append(tok_s_val)

        def _new_acc(key: str, label: str) -> dict[str, Any]:
            return {
                "key": key,
                "label": label,
                "calls": 0,
                "streaming_calls": 0,
                "calls_post": 0,
                "uncached_input": 0,
                "cached_input": 0,
                "cached_write": 0,
                "output": 0,
                "total_duration_s": 0.0,
                "errors": {},
                "_med_tok_s_weighted": [],
                "_p95_tok_s_vals": [],
                "_med_dur_weighted": [],
                "_p95_dur_vals": [],
            }

        def _accum(acc: dict[str, Any], row: Mapping[str, Any]) -> None:
            calls_v = int(row.get("calls") or 0)
            acc["calls"] += calls_v
            acc["streaming_calls"] += int(row.get("streaming_calls") or 0)
            acc["calls_post"] += int(row.get("calls_post") or 0)
            acc["uncached_input"] += int(row.get("uncached_input") or 0)
            acc["cached_input"] += int(row.get("cached_input") or 0)
            acc["cached_write"] += int(row.get("cached_write") or 0)
            acc["output"] += int(row.get("output") or 0)
            acc["total_duration_s"] += float(row.get("duration_post") or 0.0) + float(
                row.get("duration_streaming") or 0.0
            )
            errs = row.get("errors")
            if isinstance(errs, Mapping):
                for ek, ev in errs.items():
                    iv = int(ev or 0)
                    if iv > 0:
                        acc["errors"][str(ek)] = acc["errors"].get(str(ek), 0) + iv
            weight = max(1, calls_v)
            if row.get("median_tok_s") is not None:
                acc["_med_tok_s_weighted"].append((float(row["median_tok_s"]), weight))
            if row.get("p95_tok_s") is not None:
                acc["_p95_tok_s_vals"].append(float(row["p95_tok_s"]))
            if row.get("median_duration_s") is not None:
                acc["_med_dur_weighted"].append((float(row["median_duration_s"]), weight))
            if row.get("p95_duration_s") is not None:
                acc["_p95_dur_vals"].append(float(row["p95_duration_s"]))

        def _weighted_avg(pairs: list[tuple[float, int]]) -> float | None:
            if not pairs:
                return None
            total_w = sum(w for _, w in pairs)
            if total_w <= 0:
                return None
            return round(sum(v * w for v, w in pairs) / total_w, 4)

        def _finalize(
            wk: str,
            dim: str,
            acc: dict[str, Any],
            *,
            include_identity: bool = True,
        ) -> dict[str, Any]:
            prompt_tokens = int(acc["uncached_input"]) + int(acc["cached_input"])
            cached_tokens = int(acc["cached_input"])
            cached_write = int(acc["cached_write"])
            completion_tokens = int(acc["output"])
            cache_hit_pct = (
                round((cached_tokens / prompt_tokens) * 100.0, 2) if prompt_tokens > 0 else 0.0
            )
            sample_pair = raw_samples.get((wk, dim, str(acc["key"])))
            if sample_pair is not None and sample_pair[1]:
                tok_sorted = sorted(sample_pair[0])
                dur_sorted = sorted(sample_pair[1])
                median_tok_s = _compute_percentile(tok_sorted, 50.0)
                p95_tok_s = _compute_percentile(tok_sorted, 95.0)
                median_duration_s = _compute_percentile(dur_sorted, 50.0)
                p95_duration_s = _compute_percentile(dur_sorted, 95.0)
            else:
                median_tok_s = _weighted_avg(acc["_med_tok_s_weighted"])
                p95_tok_s = (
                    round(max(acc["_p95_tok_s_vals"]), 4) if acc["_p95_tok_s_vals"] else None
                )
                median_duration_s = _weighted_avg(acc["_med_dur_weighted"])
                p95_duration_s = (
                    round(max(acc["_p95_dur_vals"]), 4) if acc["_p95_dur_vals"] else None
                )

            err_summary = _summarize_http_error_buckets(acc["errors"])
            payload: dict[str, Any] = {
                "calls": int(acc["calls"]),
                "streaming_calls": int(acc["streaming_calls"]),
                "calls_post": int(acc["calls_post"]),
                "prompt_tokens": prompt_tokens,
                "uncached_input_tokens": int(acc["uncached_input"]),
                "cached_tokens": cached_tokens,
                "cached_write_tokens": cached_write,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + cached_write + completion_tokens,
                "cache_hit_pct": cache_hit_pct,
                "total_duration_s": round(float(acc["total_duration_s"]), 4),
                "median_tok_s": median_tok_s,
                "p95_tok_s": p95_tok_s,
                "median_duration_s": median_duration_s,
                "p95_duration_s": p95_duration_s,
                **err_summary,
            }
            if include_identity:
                return {"key": str(acc["key"]), "label": str(acc["label"]), **payload}
            return payload

        by_week_order: list[str] = []
        week_meta: dict[str, tuple[str, str, str]] = {}
        week_totals: dict[str, dict[str, Any]] = {}
        week_backends: dict[str, dict[str, dict[str, Any]]] = {}
        week_models: dict[str, dict[str, dict[str, Any]]] = {}
        week_services: dict[str, dict[str, dict[str, Any]]] = {}

        for row in rows:
            wk = str(row["iso_week"])
            if wk not in week_meta:
                by_week_order.append(wk)
                week_meta[wk] = (
                    str(row["week_start"]),
                    str(row["week_end"]),
                    str(row.get("timezone") or ROLLUP_TIMEZONE_NAME),
                )
                week_totals[wk] = _new_acc("totals", "Totals")
                week_backends[wk] = {}
                week_models[wk] = {}
                week_services[wk] = {}

            svc = str(row.get("service") or "unknown")
            mdl = str(row.get("model") or "unknown")
            be = _resolve_backend_name(svc)

            _accum(week_totals[wk], row)
            _accum(week_backends[wk].setdefault(be, _new_acc(be, be)), row)
            _accum(week_models[wk].setdefault(mdl, _new_acc(mdl, mdl)), row)
            _accum(week_services[wk].setdefault(svc, _new_acc(svc, svc)), row)

        def _sort_key(item: dict[str, Any]) -> tuple[int, int, str]:
            return (-int(item["calls"]), -int(item["total_tokens"]), str(item["key"]))

        week_buckets: list[dict[str, Any]] = []
        for wk in by_week_order:
            ws, we, tz_name = week_meta[wk]
            week_buckets.append(
                {
                    "iso_week": wk,
                    "week_start": ws,
                    "week_end": we,
                    "timezone": tz_name,
                    "totals": _finalize(wk, "totals", week_totals[wk], include_identity=False),
                    "by_backend": sorted(
                        (_finalize(wk, "backend", a) for a in week_backends[wk].values()),
                        key=_sort_key,
                    ),
                    "by_model": sorted(
                        (_finalize(wk, "model", a) for a in week_models[wk].values()),
                        key=_sort_key,
                    ),
                    "by_service": sorted(
                        (_finalize(wk, "service", a) for a in week_services[wk].values()),
                        key=_sort_key,
                    ),
                }
            )

        return {
            "available": True,
            "weeks_requested": clamped,
            "retention_weeks": WEEKLY_ROLLUP_RETENTION_WEEKS,
            "timezone": ROLLUP_TIMEZONE_NAME,
            "weeks": week_buckets,
        }

    if own_conn:
        with _db_lock:
            return _run(db_conn)
    return _run(db_conn)


def get_db_connection() -> sqlite3.Connection:
    global _db_conn
    with _db_lock:
        if _db_conn is None:
            db_path = get_usage_db_path()
            conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS request_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL,
                    date TEXT,
                    agent TEXT,
                    service TEXT,
                    model TEXT,
                    uncached_input INTEGER,
                    cached_input INTEGER,
                    cached_write INTEGER,
                    output INTEGER,
                    is_streaming INTEGER,
                    status_code INTEGER,
                    duration REAL,
                    call_id TEXT,
                    parent_call_id TEXT,
                    resolved_model TEXT,
                    endpoint TEXT,
                    error TEXT
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_requests_date ON request_events(date);")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_requests_agent_model ON request_events(agent, model);"
            )
            _migrate_request_events_schema(conn)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS daily_aggregates (
                    date TEXT,
                    agent TEXT,
                    service TEXT,
                    model TEXT,
                    calls INTEGER DEFAULT 0,
                    streaming_calls INTEGER DEFAULT 0,
                    calls_post INTEGER DEFAULT 0,
                    uncached_input INTEGER DEFAULT 0,
                    cached_input INTEGER DEFAULT 0,
                    cached_write INTEGER DEFAULT 0,
                    output INTEGER DEFAULT 0,
                    duration_post REAL DEFAULT 0.0,
                    duration_streaming REAL DEFAULT 0.0,
                    errors_streaming_json TEXT DEFAULT '{}',
                    errors_post_json TEXT DEFAULT '{}',
                    PRIMARY KEY (date, agent, service, model)
                );
            """)
            _migrate_weekly_aggregates_schema(conn)
            conn.commit()
            _db_conn = conn
        return _db_conn


def add_usage_record(
    agent: str,
    service: str,
    model: str,
    uncached_input: int,
    cached_input: int,
    cached_write: int,
    output: int,
    is_streaming: bool,
    status_code: int = 200,
    duration: float = 0.0,
    *,
    call_id: str | None = None,
    parent_call_id: str | None = None,
    resolved_model: str | None = None,
    endpoint: str | None = None,
    error: str | None = None,
):
    global _db_dirty
    agent = agent or "unknown"
    service = service or "unknown"
    model = model or "unknown"
    clean_call_id = sanitize_call_id(call_id)
    clean_parent_call_id = sanitize_call_id(parent_call_id)
    clean_resolved_model = (resolved_model or model).strip() or model
    clean_endpoint = (endpoint or "").strip()[:128] or None
    clean_error = (
        " ".join(str(error).split())[:160]
        if error and status_code >= 400
        else (_summarize_error_for_telemetry(status_code) if status_code >= 400 else None)
    )
    today = datetime.date.today().isoformat()
    timestamp = time.time()

    with usage_lock:
        if today not in usage_data_memory:
            usage_data_memory[today] = {}
        if agent not in usage_data_memory[today]:
            usage_data_memory[today][agent] = {}
        if service not in usage_data_memory[today][agent]:
            usage_data_memory[today][agent][service] = {}
        if model not in usage_data_memory[today][agent][service]:
            usage_data_memory[today][agent][service][model] = {
                "calls": 0,
                "streaming_calls": 0,
                "calls_post": 0,
                "input": 0,
                "cached_input": 0,
                "cached_write": 0,
                "output": 0,
                "errors_streaming": dict(STATIC_ERRORS_TEMPLATE),
                "errors_post": dict(STATIC_ERRORS_TEMPLATE),
                "duration_post": 0.0,
                "duration_streaming": 0.0,
                "_req_input_vals": [],
                "_req_cached_input_vals": [],
                "_req_cached_write_vals": [],
                "_req_output_vals": [],
                "_req_total_vals": [],
                "_req_total_input_vals": [],
                "_req_uniq_input_vals": [],
            }

        entry = usage_data_memory[today][agent][service][model]

        entry["calls"] += 1
        if is_streaming:
            entry["streaming_calls"] += 1
            entry["duration_streaming"] += duration
        else:
            entry["calls_post"] += 1
            entry["duration_post"] += duration

        entry["input"] += uncached_input
        entry["cached_input"] += cached_input
        entry["cached_write"] += cached_write
        entry["output"] += output

        total_input_req = uncached_input + cached_input
        per_request_total = total_input_req + cached_write + output

        entry["_req_total_input_vals"].append(total_input_req)
        entry["_req_cached_input_vals"].append(cached_input)
        entry["_req_cached_write_vals"].append(cached_write)
        entry["_req_uniq_input_vals"].append(uncached_input)
        entry["_req_output_vals"].append(output)
        entry["_req_total_vals"].append(per_request_total)
        entry["_req_input_vals"].append(total_input_req)

        max_in_mem = 500
        if len(entry["_req_total_vals"]) > max_in_mem:
            entry["_req_total_input_vals"] = entry["_req_total_input_vals"][-max_in_mem:]
            entry["_req_cached_input_vals"] = entry["_req_cached_input_vals"][-max_in_mem:]
            entry["_req_cached_write_vals"] = entry["_req_cached_write_vals"][-max_in_mem:]
            entry["_req_uniq_input_vals"] = entry["_req_uniq_input_vals"][-max_in_mem:]
            entry["_req_output_vals"] = entry["_req_output_vals"][-max_in_mem:]
            entry["_req_total_vals"] = entry["_req_total_vals"][-max_in_mem:]
            entry["_req_input_vals"] = entry["_req_input_vals"][-max_in_mem:]

        if status_code >= 400:
            code_str = str(status_code)
            error_dict = entry["errors_streaming"] if is_streaming else entry["errors_post"]
            if code_str in error_dict:
                error_dict[code_str] += 1
            else:
                error_dict["OTHER"] += 1

        err_str_json = json.dumps(entry["errors_streaming"])
        err_post_json = json.dumps(entry["errors_post"])

    # Persist incrementally to SQLite WAL
    conn = get_db_connection()
    with _db_lock:
        try:
            conn.execute(
                """
                INSERT INTO request_events (
                    timestamp, date, agent, service, model,
                    uncached_input, cached_input, cached_write, output,
                    is_streaming, status_code, duration,
                    call_id, parent_call_id, resolved_model, endpoint, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
                (
                    timestamp,
                    today,
                    agent,
                    service,
                    model,
                    uncached_input,
                    cached_input,
                    cached_write,
                    output,
                    1 if is_streaming else 0,
                    status_code,
                    duration,
                    clean_call_id,
                    clean_parent_call_id,
                    clean_resolved_model,
                    clean_endpoint,
                    clean_error,
                ),
            )
            conn.execute(
                """
                INSERT INTO daily_aggregates (
                    date, agent, service, model,
                    calls, streaming_calls, calls_post,
                    uncached_input, cached_input, cached_write, output,
                    duration_post, duration_streaming,
                    errors_streaming_json, errors_post_json
                ) VALUES (
                    ?, ?, ?, ?,
                    1, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?,
                    ?, ?
                )
                ON CONFLICT(date, agent, service, model) DO UPDATE SET
                    calls = calls + 1,
                    streaming_calls = streaming_calls + excluded.streaming_calls,
                    calls_post = calls_post + excluded.calls_post,
                    uncached_input = uncached_input + excluded.uncached_input,
                    cached_input = cached_input + excluded.cached_input,
                    cached_write = cached_write + excluded.cached_write,
                    output = output + excluded.output,
                    duration_post = duration_post + excluded.duration_post,
                    duration_streaming = duration_streaming + excluded.duration_streaming,
                    errors_streaming_json = excluded.errors_streaming_json,
                    errors_post_json = excluded.errors_post_json;
            """,
                (
                    today,
                    agent,
                    service,
                    model,
                    1 if is_streaming else 0,
                    0 if is_streaming else 1,
                    uncached_input,
                    cached_input,
                    cached_write,
                    output,
                    0.0 if is_streaming else duration,
                    duration if is_streaming else 0.0,
                    err_str_json,
                    err_post_json,
                ),
            )
            wk = iso_week_for_datetime(timestamp)
            existing_wk = conn.execute(
                """
                SELECT errors_json FROM weekly_aggregates
                WHERE iso_week = ? AND agent = ? AND service = ? AND model = ?;
                """,
                (wk.iso_week, agent, service, model),
            ).fetchone()
            wk_errors_json = _merge_error_counts_json(
                str(existing_wk[0]) if existing_wk is not None else None,
                status_code,
            )
            conn.execute(
                """
                INSERT INTO weekly_aggregates (
                    iso_week, week_start, week_end, timezone,
                    agent, service, model,
                    calls, streaming_calls, calls_post,
                    uncached_input, cached_input, cached_write, output,
                    duration_post, duration_streaming,
                    errors_json, updated_at
                ) VALUES (
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    1, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?,
                    ?, ?
                )
                ON CONFLICT(iso_week, agent, service, model) DO UPDATE SET
                    calls = calls + 1,
                    streaming_calls = streaming_calls + excluded.streaming_calls,
                    calls_post = calls_post + excluded.calls_post,
                    uncached_input = uncached_input + excluded.uncached_input,
                    cached_input = cached_input + excluded.cached_input,
                    cached_write = cached_write + excluded.cached_write,
                    output = output + excluded.output,
                    duration_post = duration_post + excluded.duration_post,
                    duration_streaming = duration_streaming + excluded.duration_streaming,
                    errors_json = excluded.errors_json,
                    updated_at = excluded.updated_at;
                """,
                (
                    wk.iso_week,
                    wk.week_start.isoformat(),
                    wk.week_end.isoformat(),
                    ROLLUP_TIMEZONE_NAME,
                    agent,
                    service,
                    model,
                    1 if is_streaming else 0,
                    0 if is_streaming else 1,
                    uncached_input,
                    cached_input,
                    cached_write,
                    output,
                    0.0 if is_streaming else duration,
                    duration if is_streaming else 0.0,
                    wk_errors_json,
                    timestamp,
                ),
            )
            conn.commit()
            _db_dirty = True
            schedule_debounced_save()
        except Exception as exc:
            print(f"Error persisting usage to SQLite: {exc}", file=sys.stderr)


def load_usage_data():
    global usage_data_memory, last_written_total_tokens
    usage_data_memory = {}
    conn = get_db_connection()
    with _db_lock:
        cursor = conn.execute("""
            SELECT date, agent, service, model,
                   calls, streaming_calls, calls_post,
                   uncached_input, cached_input, cached_write, output,
                   duration_post, duration_streaming,
                   errors_streaming_json, errors_post_json
            FROM daily_aggregates
        """)
        for row in cursor.fetchall():
            day, agent, service, model = row[0], row[1], row[2], row[3]
            if day not in usage_data_memory:
                usage_data_memory[day] = {}
            if agent not in usage_data_memory[day]:
                usage_data_memory[day][agent] = {}
            if service not in usage_data_memory[day][agent]:
                usage_data_memory[day][agent][service] = {}

            try:
                err_str = json.loads(row[13])
            except Exception:
                err_str = dict(STATIC_ERRORS_TEMPLATE)
            try:
                err_post = json.loads(row[14])
            except Exception:
                err_post = dict(STATIC_ERRORS_TEMPLATE)

            usage_data_memory[day][agent][service][model] = {
                "calls": row[4],
                "streaming_calls": row[5],
                "calls_post": row[6],
                "input": row[7],
                "cached_input": row[8],
                "cached_write": row[9],
                "output": row[10],
                "duration_post": row[11],
                "duration_streaming": row[12],
                "errors_streaming": err_str,
                "errors_post": err_post,
                "_req_total_input_vals": [],
                "_req_cached_input_vals": [],
                "_req_cached_write_vals": [],
                "_req_uniq_input_vals": [],
                "_req_output_vals": [],
                "_req_total_vals": [],
                "_req_input_vals": [],
            }
    today = datetime.date.today().isoformat()
    last_written_total_tokens = get_total_tokens_for_day(today)


def get_total_tokens_for_day(day: str) -> int:
    total = 0
    if day in usage_data_memory:
        for _agent, services_map in usage_data_memory[day].items():
            if not isinstance(services_map, dict):
                continue
            for _service, models_map in services_map.items():
                if not isinstance(models_map, dict):
                    continue
                for _model, counts in models_map.items():
                    if isinstance(counts, dict):
                        total += counts.get("input", 0)
                        total += counts.get("cached_input", 0)
                        total += counts.get("cached_write", 0)
                        total += counts.get("output", 0)
    return total


def _resolve_save_debounce_seconds() -> float:
    raw = os.environ.get("LROUT_SAVE_DEBOUNCE_SECONDS", "").strip()
    if raw:
        try:
            return max(0.05, float(raw))
        except ValueError:
            pass
    return DEFAULT_SAVE_DEBOUNCE_SECONDS


def _resolve_request_events_retention_days() -> int:
    raw = os.environ.get("LROUT_REQUEST_EVENTS_RETENTION_DAYS", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return DEFAULT_REQUEST_EVENTS_RETENTION_DAYS


def _resolve_daily_aggregates_retention_days() -> int:
    raw = os.environ.get("LROUT_DAILY_AGGREGATES_RETENTION_DAYS", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return DEFAULT_DAILY_AGGREGATES_RETENTION_DAYS


def prune_usage_retention(
    conn: sqlite3.Connection | None = None,
    *,
    request_events_days: int | None = None,
    daily_aggregates_days: int | None = None,
    today: datetime.date | None = None,
) -> dict[str, int]:
    """Prune expired SQLite ``request_events`` and ``daily_aggregates`` after rolling up weeks."""
    req_days = (
        max(1, int(request_events_days))
        if request_events_days is not None
        else _resolve_request_events_retention_days()
    )
    daily_days = (
        max(1, int(daily_aggregates_days))
        if daily_aggregates_days is not None
        else _resolve_daily_aggregates_retention_days()
    )
    ref_day = today if today is not None else datetime.date.today()
    req_cutoff = (ref_day - datetime.timedelta(days=req_days)).isoformat()
    daily_cutoff = (ref_day - datetime.timedelta(days=daily_days)).isoformat()

    def _run(c: sqlite3.Connection) -> dict[str, int]:
        # Roll up weekly aggregates first so 2-year weekly rollups never lose pruned rows.
        ref_dt = datetime.datetime(
            ref_day.year, ref_day.month, ref_day.day, 12, 0, tzinfo=datetime.timezone.utc
        )
        rollup_weekly_aggregates(c, now=ref_dt)
        req_cur = c.execute("DELETE FROM request_events WHERE date < ?;", (req_cutoff,))
        daily_cur = c.execute("DELETE FROM daily_aggregates WHERE date < ?;", (daily_cutoff,))
        c.commit()
        return {
            "request_events_pruned": max(0, int(req_cur.rowcount or 0)),
            "daily_aggregates_pruned": max(0, int(daily_cur.rowcount or 0)),
        }

    if conn is None:
        db_conn = get_db_connection()
        with _db_lock:
            return _run(db_conn)
    return _run(conn)


def cancel_debounced_save() -> None:
    """Cancel any pending dirty-flag debounced save timer."""
    global _save_debounce_timer
    with _save_debounce_lock:
        if _save_debounce_timer is not None:
            _save_debounce_timer.cancel()
            _save_debounce_timer = None


def schedule_debounced_save(delay_seconds: float | None = None) -> None:
    """Arm a single resettable dirty-flag debounced save timer (zero 10m polling loop)."""
    global _save_debounce_timer
    delay = (
        max(0.01, float(delay_seconds))
        if delay_seconds is not None
        else _resolve_save_debounce_seconds()
    )

    def _flush() -> None:
        global _save_debounce_timer
        with _save_debounce_lock:
            _save_debounce_timer = None
        try:
            check_and_save_usage()
        except Exception as exc:
            log.warning("Debounced usage flush failed: %s", exc)

    with _save_debounce_lock:
        if _save_debounce_timer is not None:
            _save_debounce_timer.cancel()
        timer = threading.Timer(delay, _flush)
        timer.daemon = True
        timer.name = "local-router-debounced-save"
        _save_debounce_timer = timer
        timer.start()


def check_and_save_usage(force=False):
    global last_written_total_tokens, _db_dirty, _last_retention_prune_date
    if not force and not _db_dirty:
        return
    today = datetime.date.today().isoformat()
    last_written_total_tokens = get_total_tokens_for_day(today)
    conn = get_db_connection()
    with _db_lock:
        try:
            rollup_weekly_aggregates(conn, iso_week=iso_week_for_datetime().iso_week)
            if _last_retention_prune_date != today:
                prune_usage_retention(conn)
                _last_retention_prune_date = today
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
            _db_dirty = False
        except Exception as e:
            print(f"Error checking usage db: {e}")


def compute_req_stats(vals: list[int]) -> dict[str, int]:
    """Compute min, median, max from a list of integer values."""
    if not vals:
        return {"min": 0, "median": 0, "max": 0}
    sorted_vals = sorted(vals)
    n = len(sorted_vals)
    if n % 2 == 1:
        median = sorted_vals[n // 2]
    else:
        median = (sorted_vals[n // 2 - 1] + sorted_vals[n // 2]) // 2
    return {"min": sorted_vals[0], "median": median, "max": sorted_vals[-1]}


def get_cumulative_metrics(
    day_filter: str | None = None, range_filter: str | None = None
) -> dict[str, Any]:
    models_acc: dict[str, dict[str, Any]] = {}
    agents_acc: dict[str, dict[str, Any]] = {}
    services_acc: dict[str, dict[str, Any]] = {}
    daily_acc: dict[str, dict[str, Any]] = {}

    def _new_acc_dict() -> dict[str, Any]:
        return {
            "calls": 0,
            "streaming_calls": 0,
            "calls_post": 0,
            "calls_active_post": 0,
            "calls_active_stream": 0,
            "calls_active": 0,
            "input": 0,
            "cached_input": 0,
            "cached_write": 0,
            "output": 0,
            "total_tokens": 0,
            "total_cost": 0.0,
            "cache_pct": 0.0,
            "costs": {
                "cached_input_cost": 0.0,
                "input_cost": 0.0,
                "cached_write_cost": 0.0,
                "output_cost": 0.0,
                "total_cost": 0.0,
            },
            "errors_streaming": dict(STATIC_ERRORS_TEMPLATE),
            "errors_post": dict(STATIC_ERRORS_TEMPLATE),
            "duration_post": 0.0,
            "duration_streaming": 0.0,
            "total_duration": 0.0,
            "_req_total_input_vals": [],
            "_req_cached_input_vals": [],
            "_req_cached_write_vals": [],
            "_req_uniq_input_vals": [],
            "_req_output_vals": [],
            "_req_total_vals": [],
            "_req_input_vals": [],
        }

    totals_acc = _new_acc_dict()
    days_to_process = []

    with usage_lock:
        resolved_days = _resolve_range_dates(day_filter, range_filter)
        if resolved_days is not None:
            days_to_process = resolved_days
        else:
            days_to_process = list(usage_data_memory.keys())

        usage_pricing_cfg = load_pricing()
        for day in sorted(days_to_process):
            day_data = usage_data_memory.get(day, {})
            if day not in daily_acc:
                daily_acc[day] = _new_acc_dict()

            for agent, services_map in day_data.items():
                if not isinstance(services_map, dict):
                    continue
                if agent not in agents_acc:
                    agents_acc[agent] = _new_acc_dict()

                for service, models_map in services_map.items():
                    if not isinstance(models_map, dict):
                        continue
                    if service not in services_acc:
                        services_acc[service] = _new_acc_dict()

                    pricing = _get_service_pricing(service, config=usage_pricing_cfg) or {}
                    cost_prompt = float(pricing.get("prompt", "0.0"))
                    cost_completion = float(pricing.get("completion", "0.0"))
                    cost_cache_read = float(pricing.get("input_cache_read", "0.0"))
                    cost_cache_write = float(pricing.get("input_cache_write", "0.0"))

                    for model, counts in models_map.items():
                        if not isinstance(counts, dict):
                            continue
                        model_key = f"{agent}:{model}:{service}"
                        if model_key not in models_acc:
                            models_acc[model_key] = _new_acc_dict()

                        calls = counts.get("calls", 0)
                        str_calls = counts.get("streaming_calls", 0)
                        norm_calls = counts.get("calls_post", counts.get("normal_calls", 0))
                        if str_calls == 0 and norm_calls == 0 and calls > 0:
                            norm_calls = calls

                        inp = counts.get("input", 0)
                        c_inp = counts.get("cached_input", 0)
                        c_wr = counts.get("cached_write", 0)
                        out = counts.get("output", 0)
                        tot = inp + c_inp + c_wr + out

                        c_inp_cost = c_inp * cost_cache_read
                        inp_cost = inp * cost_prompt
                        c_wr_cost = c_wr * cost_cache_write
                        out_cost = out * cost_completion
                        tot_cost = c_inp_cost + inp_cost + c_wr_cost + out_cost

                        dur_post = counts.get("duration_post", 0.0)
                        dur_str = counts.get("duration_streaming", 0.0)
                        tot_dur = dur_post + dur_str

                        src_tot_in = (
                            counts.get("_req_total_input_vals")
                            or counts.get("_req_input_vals")
                            or []
                        )
                        src_c_in = counts.get("_req_cached_input_vals") or []
                        src_c_wr = counts.get("_req_cached_write_vals") or []
                        src_u_in = counts.get("_req_uniq_input_vals") or []
                        src_out = counts.get("_req_output_vals") or []
                        src_tot = counts.get("_req_total_vals") or []

                        def accum(target: dict[str, Any]):
                            target["calls"] += calls
                            target["streaming_calls"] += str_calls
                            target["calls_post"] += norm_calls
                            target["input"] += inp
                            target["cached_input"] += c_inp
                            target["cached_write"] += c_wr
                            target["output"] += out
                            target["total_tokens"] += tot
                            target["costs"]["cached_input_cost"] += c_inp_cost
                            target["costs"]["input_cost"] += inp_cost
                            target["costs"]["cached_write_cost"] += c_wr_cost
                            target["costs"]["output_cost"] += out_cost
                            target["costs"]["total_cost"] += tot_cost
                            target["duration_post"] += dur_post
                            target["duration_streaming"] += dur_str
                            target["total_duration"] += tot_dur
                            for code in STATIC_ERRORS_TEMPLATE:
                                err_str_val = counts.get("errors_streaming", {}).get(code, 0)
                                err_post_val = counts.get("errors_post", {}).get(code, 0)
                                target["errors_streaming"][code] += err_str_val
                                target["errors_post"][code] += err_post_val

                            if src_tot_in:
                                target["_req_total_input_vals"].extend(src_tot_in)
                            if src_c_in:
                                target["_req_cached_input_vals"].extend(src_c_in)
                            if src_c_wr:
                                target["_req_cached_write_vals"].extend(src_c_wr)
                            if src_u_in:
                                target["_req_uniq_input_vals"].extend(src_u_in)
                            if src_out:
                                target["_req_output_vals"].extend(src_out)
                            if src_tot:
                                target["_req_total_vals"].extend(src_tot)

                        accum(models_acc[model_key])
                        accum(agents_acc[agent])
                        accum(services_acc[service])
                        accum(totals_acc)

                        daily_target = daily_acc[day]
                        daily_target["calls"] += calls
                        daily_target["streaming_calls"] += str_calls
                        daily_target["calls_post"] += norm_calls
                        daily_target["input"] += inp
                        daily_target["cached_input"] += c_inp
                        daily_target["cached_write"] += c_wr
                        daily_target["output"] += out
                        daily_target["total_tokens"] += tot
                        daily_target["total_cost"] += tot_cost
                        daily_target["duration_post"] += dur_post
                        daily_target["duration_streaming"] += dur_str
                        daily_target["total_duration"] += tot_dur
                        for code in STATIC_ERRORS_TEMPLATE:
                            daily_target["errors_streaming"][code] = daily_target.get(
                                "errors_streaming", {}
                            ).get(code, 0) + counts.get("errors_streaming", {}).get(code, 0)
                            daily_target["errors_post"][code] = daily_target.get(
                                "errors_post", {}
                            ).get(code, 0) + counts.get("errors_post", {}).get(code, 0)

                        if src_tot_in:
                            daily_target["_req_total_input_vals"].extend(src_tot_in)
                        if src_c_in:
                            daily_target["_req_cached_input_vals"].extend(src_c_in)
                        if src_c_wr:
                            daily_target["_req_cached_write_vals"].extend(src_c_wr)
                        if src_u_in:
                            daily_target["_req_uniq_input_vals"].extend(src_u_in)
                        if src_out:
                            daily_target["_req_output_vals"].extend(src_out)
                        if src_tot:
                            daily_target["_req_total_vals"].extend(src_tot)

    for entry in models_acc.values():
        total_inp = entry["cached_input"] + entry["input"]
        entry["cache_pct"] = (entry["cached_input"] / total_inp * 100.0) if total_inp > 0 else 0.0

    for entry in agents_acc.values():
        total_inp = entry["cached_input"] + entry["input"]
        entry["cache_pct"] = (entry["cached_input"] / total_inp * 100.0) if total_inp > 0 else 0.0

    for entry in services_acc.values():
        total_inp = entry["cached_input"] + entry["input"]
        entry["cache_pct"] = (entry["cached_input"] / total_inp * 100.0) if total_inp > 0 else 0.0

    total_inp = totals_acc["cached_input"] + totals_acc["input"]
    totals_acc["cache_pct"] = (
        (totals_acc["cached_input"] / total_inp * 100.0) if total_inp > 0 else 0.0
    )

    # Compute per-request statistics for all buckets
    def _finalize_req_stats(bucket_dict):
        for entry in bucket_dict.values():
            src_tot_in = entry.pop("_req_total_input_vals", [])
            src_c_in = entry.pop("_req_cached_input_vals", [])
            src_c_wr = entry.pop("_req_cached_write_vals", [])
            src_u_in = entry.pop("_req_uniq_input_vals", [])
            src_out = entry.pop("_req_output_vals", [])
            src_tot = entry.pop("_req_total_vals", [])

            src_legacy = entry.pop("_req_input_vals", [])
            if not src_tot_in and src_legacy:
                src_tot_in = list(src_legacy)
            if not src_u_in and src_legacy:
                src_u_in = list(src_legacy)

            entry["req_stats"] = {
                "total_input": compute_req_stats(src_tot_in),
                "cached_input": compute_req_stats(src_c_in),
                "cached_write": compute_req_stats(src_c_wr),
                "uniq_input": compute_req_stats(src_u_in),
                "output": compute_req_stats(src_out),
                "per_request": compute_req_stats(src_tot),
                # Backward compatibility aliases
                "input": compute_req_stats(src_tot_in),
                "input_read": compute_req_stats(src_c_in),
                "input_write": compute_req_stats(src_c_wr),
            }

    _finalize_req_stats(models_acc)
    _finalize_req_stats(agents_acc)
    _finalize_req_stats(services_acc)
    _finalize_req_stats(daily_acc)

    # Compute for totals_acc as well
    src_tot_in = totals_acc.pop("_req_total_input_vals", [])
    src_c_in = totals_acc.pop("_req_cached_input_vals", [])
    src_c_wr = totals_acc.pop("_req_cached_write_vals", [])
    src_u_in = totals_acc.pop("_req_uniq_input_vals", [])
    src_out = totals_acc.pop("_req_output_vals", [])
    src_tot = totals_acc.pop("_req_total_vals", [])

    src_legacy = totals_acc.pop("_req_input_vals", [])
    if not src_tot_in and src_legacy:
        src_tot_in = list(src_legacy)
    if not src_u_in and src_legacy:
        src_u_in = list(src_legacy)

    totals_acc["req_stats"] = {
        "total_input": compute_req_stats(src_tot_in),
        "cached_input": compute_req_stats(src_c_in),
        "cached_write": compute_req_stats(src_c_wr),
        "uniq_input": compute_req_stats(src_u_in),
        "output": compute_req_stats(src_out),
        "per_request": compute_req_stats(src_tot),
        # Backward compatibility aliases
        "input": compute_req_stats(src_tot_in),
        "input_read": compute_req_stats(src_c_in),
        "input_write": compute_req_stats(src_c_wr),
    }

    with active_calls_lock:
        for ag, item in agents_acc.items():
            ac = active_calls_per_agent.get(ag, {"post": 0, "stream": 0})
            item["calls_active_post"] = ac.get("post", 0)
            item["calls_active_stream"] = ac.get("stream", 0)
            item["calls_active"] = ac.get("post", 0) + ac.get("stream", 0)
        for svc, item in services_acc.items():
            ac = active_calls_per_service.get(svc, {"post": 0, "stream": 0})
            item["calls_active_post"] = ac.get("post", 0)
            item["calls_active_stream"] = ac.get("stream", 0)
            item["calls_active"] = ac.get("post", 0) + ac.get("stream", 0)
        for m_key, item in models_acc.items():
            ac = active_calls_per_model.get(m_key, {"post": 0, "stream": 0})
            item["calls_active_post"] = ac.get("post", 0)
            item["calls_active_stream"] = ac.get("stream", 0)
            item["calls_active"] = ac.get("post", 0) + ac.get("stream", 0)

        totals_acc["calls_active_post"] = global_active_calls_post
        totals_acc["calls_active_stream"] = global_active_calls_stream
        totals_acc["calls_active"] = global_active_calls_post + global_active_calls_stream

    # Build hierarchical model -> |_ agent breakdown for /v1/usage and :21080/ui
    model_groups: dict[str, dict[str, Any]] = {}
    for m_key, item in models_acc.items():
        parts = m_key.split(":", 2)
        if len(parts) == 3:
            ag_name, md_name, svc_name = parts
        else:
            ag_name, md_name, svc_name = "unknown", m_key, "unknown"

        calls_val = int(item.get("calls", 0))
        stream_val = int(item.get("streaming_calls", 0))
        in_val = int(item.get("input", 0)) + int(item.get("cached_input", 0))
        cached_val = int(item.get("cached_input", 0))
        out_val = int(item.get("output", 0))
        dur_val = float(item.get("total_duration", 0.0))
        err_val = int(
            sum(v for k, v in item.get("errors_streaming", {}).items() if str(k) != "499")
        ) + int(sum(v for k, v in item.get("errors_post", {}).items() if str(k) != "499"))
        cancel_val = int(item.get("errors_streaming", {}).get("499", 0)) + int(
            item.get("errors_post", {}).get("499", 0)
        )

        grp: dict[str, Any] | None = model_groups.get(md_name)
        if grp is None:
            service_counts: dict[str, int] = {}
            agents_map: dict[str, dict[str, Any]] = {}
            grp = {
                "model": md_name,
                "service_counts": service_counts,
                "calls": 0,
                "stream_calls": 0,
                "input_tokens": 0,
                "cached_tokens": 0,
                "output_tokens": 0,
                "total_duration": 0.0,
                "error_calls": 0,
                "client_cancels": 0,
                "agents": agents_map,
            }
            model_groups[md_name] = grp

        svc_counts_map: dict[str, int] = grp["service_counts"]
        svc_counts_map[svc_name] = svc_counts_map.get(svc_name, 0) + calls_val
        grp["calls"] = int(grp["calls"]) + calls_val
        grp["stream_calls"] = int(grp["stream_calls"]) + stream_val
        grp["input_tokens"] = int(grp["input_tokens"]) + in_val
        grp["cached_tokens"] = int(grp["cached_tokens"]) + cached_val
        grp["output_tokens"] = int(grp["output_tokens"]) + out_val
        grp["total_duration"] = float(grp["total_duration"]) + dur_val
        grp["error_calls"] = int(grp["error_calls"]) + err_val
        grp["client_cancels"] = int(grp["client_cancels"]) + cancel_val

        grp_agents: dict[str, dict[str, Any]] = grp["agents"]
        ag_acc: dict[str, Any] | None = grp_agents.get(ag_name)
        if ag_acc is None:
            ag_acc = {
                "agent": ag_name,
                "calls": 0,
                "stream_calls": 0,
                "input_tokens": 0,
                "cached_tokens": 0,
                "output_tokens": 0,
                "total_duration": 0.0,
                "error_calls": 0,
                "client_cancels": 0,
            }
            grp_agents[ag_name] = ag_acc

        ag_acc["calls"] = int(ag_acc["calls"]) + calls_val
        ag_acc["stream_calls"] = int(ag_acc["stream_calls"]) + stream_val
        ag_acc["input_tokens"] = int(ag_acc["input_tokens"]) + in_val
        ag_acc["cached_tokens"] = int(ag_acc["cached_tokens"]) + cached_val
        ag_acc["output_tokens"] = int(ag_acc["output_tokens"]) + out_val
        ag_acc["total_duration"] = float(ag_acc["total_duration"]) + dur_val
        ag_acc["error_calls"] = int(ag_acc["error_calls"]) + err_val
        ag_acc["client_cancels"] = int(ag_acc["client_cancels"]) + cancel_val

    def _finalize_hierarchy_stats(bucket: dict[str, Any]) -> dict[str, Any]:
        c = int(bucket["calls"])
        dur = float(bucket["total_duration"])
        out_tok = int(bucket["output_tokens"])
        avg_tps = round(out_tok / dur, 2) if dur > 0.0 and out_tok > 0 else 0.0
        avg_dur_ms = int(round((dur * 1000.0) / c)) if c > 0 else 0
        return {
            "calls": c,
            "stream_calls": int(bucket["stream_calls"]),
            "input_tokens": int(bucket["input_tokens"]),
            "cached_tokens": int(bucket["cached_tokens"]),
            "output_tokens": out_tok,
            "avg_tok_per_sec": avg_tps,
            "avg_duration_ms": avg_dur_ms,
            "error_calls": int(bucket["error_calls"]),
            "client_cancels": int(bucket.get("client_cancels", 0)),
        }

    models_hierarchy: list[dict[str, Any]] = []
    for grp in sorted(model_groups.values(), key=lambda g: (-g["calls"], g["model"])):
        primary_service = (
            max(grp["service_counts"].items(), key=lambda kv: (kv[1], kv[0]))[0]
            if grp["service_counts"]
            else "unknown"
        )
        child_agents = [
            {"agent": ag["agent"], **_finalize_hierarchy_stats(ag)}
            for ag in sorted(grp["agents"].values(), key=lambda a: (-a["calls"], a["agent"]))
        ]
        models_hierarchy.append(
            {
                "model": grp["model"],
                "service": primary_service,
                **_finalize_hierarchy_stats(grp),
                "agents": child_agents,
            }
        )

    unknown_client_calls = int(agents_acc.get("unknown", {}).get("calls", 0))
    totals_acc["client_cancels"] = int(totals_acc.get("errors_streaming", {}).get("499", 0)) + int(
        totals_acc.get("errors_post", {}).get("499", 0)
    )
    totals_acc["total_errors"] = int(
        sum(v for k, v in totals_acc.get("errors_streaming", {}).items() if str(k) != "499")
    ) + int(sum(v for k, v in totals_acc.get("errors_post", {}).items() if str(k) != "499"))

    return {
        "models": models_acc,
        "models_hierarchy": models_hierarchy,
        "agents": agents_acc,
        "services": services_acc,
        "totals": totals_acc,
        "daily": daily_acc,
        "unknown_client_calls": unknown_client_calls,
    }


def _iso_utc_from_epoch(ts: float | None) -> str:
    if ts is None:
        return ""
    try:
        return (
            datetime.datetime.fromtimestamp(float(ts), tz=datetime.timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )
    except (OverflowError, OSError, ValueError):
        return ""


def _resolve_range_dates(day_filter: str | None, range_filter: str | None) -> list[str] | None:
    if day_filter:
        return [day_filter.strip()]
    if not range_filter:
        return None
    rf = range_filter.strip().lower()
    if rf in ("all", "*"):
        return None
    today = datetime.date.today()
    if rf in ("today", "1d", "24h"):
        return [today.isoformat()]
    if rf == "7d":
        return [(today - datetime.timedelta(days=i)).isoformat() for i in range(7)]
    if rf == "30d":
        return [(today - datetime.timedelta(days=i)).isoformat() for i in range(30)]
    if rf == "90d":
        return [(today - datetime.timedelta(days=i)).isoformat() for i in range(90)]
    return None


def _row_to_request_event_dict(row: tuple[Any, ...]) -> dict[str, Any]:
    (
        row_id,
        ts_val,
        agent,
        service,
        model,
        uncached_input,
        cached_input,
        output,
        is_streaming,
        status_code,
        duration,
        call_id,
        parent_call_id,
        resolved_model,
        endpoint,
        error,
    ) = row
    dur_s = float(duration or 0.0)
    in_uncached = int(uncached_input or 0)
    in_cached = int(cached_input or 0)
    out_tok = int(output or 0)
    status_i = int(status_code or 0)
    tok_per_sec = round(out_tok / dur_s, 2) if dur_s > 0.0 and out_tok > 0 else 0.0
    return {
        "id": int(row_id),
        "ts": _iso_utc_from_epoch(ts_val),
        "client_id": str(agent or "unknown"),
        "service": str(service or "unknown"),
        "model": str(model or "unknown"),
        "resolved_model": str(resolved_model or model or "unknown"),
        "endpoint": str(endpoint or ""),
        "stream": bool(is_streaming),
        "status_code": status_i,
        "duration_ms": int(round(dur_s * 1000.0)),
        "prompt_tokens": in_uncached + in_cached,
        "cached_tokens": in_cached,
        "completion_tokens": out_tok,
        "tok_per_sec": tok_per_sec,
        "call_id": call_id,
        "parent_call_id": parent_call_id,
        "error": error if error else (f"HTTP {status_i}" if status_i >= 400 else None),
    }


def _parse_service_filter(raw: str | None) -> list[str]:
    """Parse an optional comma-separated list of service filter names safely."""
    if not raw or not raw.strip():
        return []
    tokens: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        cleaned = part.strip().lower()
        if cleaned and _SERVICE_TOKEN_RE.match(cleaned) and cleaned not in seen:
            seen.add(cleaned)
            tokens.append(cleaned)
    return tokens


def get_usage_requests(
    *,
    call_id: str | None = None,
    parent_call_id: str | None = None,
    include_children: bool = False,
    service: str | None = None,
    exclude_service: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Query linked ``request_events`` rows from SQLite via strictly parameterized SQL."""
    bounded_limit = max(1, min(MAX_USAGE_QUERY_LIMIT, int(limit)))
    clean_call_id = sanitize_call_id(call_id)
    clean_parent_id = sanitize_call_id(parent_call_id)
    include_services = _parse_service_filter(service)
    exclude_services = _parse_service_filter(exclude_service)

    select_cols = """
        SELECT id, timestamp, agent, service, model,
               uncached_input, cached_input, output,
               is_streaming, status_code, duration,
               call_id, parent_call_id, resolved_model, endpoint, error
        FROM request_events
    """
    where_parts: list[str] = []
    params: list[Any] = []
    if clean_call_id and include_children:
        where_parts.append("(call_id = ? OR parent_call_id = ?)")
        params.extend((clean_call_id, clean_call_id))
    elif clean_call_id:
        where_parts.append("call_id = ?")
        params.append(clean_call_id)
    elif clean_parent_id:
        where_parts.append("parent_call_id = ?")
        params.append(clean_parent_id)

    if include_services:
        placeholders = ",".join("?" for _ in include_services)
        where_parts.append(f"LOWER(COALESCE(service, '')) IN ({placeholders})")
        params.extend(include_services)
    if exclude_services:
        placeholders = ",".join("?" for _ in exclude_services)
        where_parts.append(f"LOWER(COALESCE(service, '')) NOT IN ({placeholders})")
        params.extend(exclude_services)

    where_sql = f" WHERE {' AND '.join(where_parts)}" if where_parts else ""
    params.append(bounded_limit)

    conn = get_db_connection()
    with _db_lock:
        cursor = conn.execute(
            f"{select_cols}{where_sql} ORDER BY timestamp DESC, id DESC LIMIT ?;",
            tuple(params),
        )
        rows = cursor.fetchall()

    return {
        "call_id": clean_call_id,
        "requests": [_row_to_request_event_dict(r) for r in rows],
    }


def get_usage_audit(
    *,
    day_filter: str | None = None,
    range_filter: str | None = None,
    service: str | None = None,
    exclude_service: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Audit unknown-client requests and recorded HTTP >= 400 errors from SQLite ``request_events``."""
    bounded_limit = max(1, min(MAX_USAGE_QUERY_LIMIT, int(limit)))
    dates = _resolve_range_dates(day_filter, range_filter)
    include_services = _parse_service_filter(service)
    exclude_services = _parse_service_filter(exclude_service)

    base_parts: list[str] = []
    base_params_list: list[Any] = []
    if dates is not None:
        placeholders = ",".join("?" for _ in dates)
        base_parts.append(f"date IN ({placeholders})")
        base_params_list.extend(dates)
    if include_services:
        placeholders = ",".join("?" for _ in include_services)
        base_parts.append(f"LOWER(COALESCE(service, '')) IN ({placeholders})")
        base_params_list.extend(include_services)
    if exclude_services:
        placeholders = ",".join("?" for _ in exclude_services)
        base_parts.append(f"LOWER(COALESCE(service, '')) NOT IN ({placeholders})")
        base_params_list.extend(exclude_services)

    base_cond = " AND ".join(base_parts)
    base_params = tuple(base_params_list)

    def _and_where(cond: str) -> str:
        return f"WHERE {base_cond} AND ({cond})" if base_cond else f"WHERE ({cond})"

    base_where = f"WHERE {base_cond}" if base_cond else ""
    conn = get_db_connection()
    with _db_lock:
        total_calls = int(
            conn.execute(
                f"SELECT COUNT(*) FROM request_events {base_where};", base_params
            ).fetchone()[0]
        )
        unknown_client_calls = int(
            conn.execute(
                f"SELECT COUNT(*) FROM request_events {_and_where('agent IS NULL OR agent = ? OR LOWER(agent) = ?')};",
                (*base_params, "", "unknown"),
            ).fetchone()[0]
        )
        unknown_by_model_rows = conn.execute(
            f"SELECT COALESCE(model, 'unknown'), COUNT(*) FROM request_events "
            f"{_and_where('agent IS NULL OR agent = ? OR LOWER(agent) = ?')} "
            "GROUP BY COALESCE(model, 'unknown') ORDER BY COUNT(*) DESC;",
            (*base_params, "", "unknown"),
        ).fetchall()
        client_cancels = int(
            conn.execute(
                f"SELECT COUNT(*) FROM request_events {_and_where('status_code = 499')};",
                base_params,
            ).fetchone()[0]
        )
        err_status_rows = conn.execute(
            f"SELECT status_code, COUNT(*) FROM request_events {_and_where('status_code >= 400 AND status_code != 499')} "
            "GROUP BY status_code ORDER BY COUNT(*) DESC;",
            base_params,
        ).fetchall()
        err_model_rows = conn.execute(
            f"SELECT COALESCE(model, 'unknown'), COUNT(*) FROM request_events "
            f"{_and_where('status_code >= 400 AND status_code != 499')} "
            "GROUP BY COALESCE(model, 'unknown') ORDER BY COUNT(*) DESC;",
            base_params,
        ).fetchall()
        err_agent_rows = conn.execute(
            f"SELECT COALESCE(agent, 'unknown'), COUNT(*) FROM request_events "
            f"{_and_where('status_code >= 400 AND status_code != 499')} "
            "GROUP BY COALESCE(agent, 'unknown') ORDER BY COUNT(*) DESC;",
            base_params,
        ).fetchall()
        recent_err_rows = conn.execute(
            f"""
            SELECT id, timestamp, agent, service, model,
                   uncached_input, cached_input, output,
                   is_streaming, status_code, duration,
                   call_id, parent_call_id, resolved_model, endpoint, error
            FROM request_events
            {_and_where("status_code >= 400 AND status_code != 499")}
            ORDER BY timestamp DESC, id DESC
            LIMIT ?;
            """,
            (*base_params, bounded_limit),
        ).fetchall()

    errors_by_status = {str(int(code)): int(cnt) for code, cnt in err_status_rows}
    errors_by_model = {str(md): int(cnt) for md, cnt in err_model_rows}
    errors_by_agent = {str(ag): int(cnt) for ag, cnt in err_agent_rows}
    unknown_by_model = {str(md): int(cnt) for md, cnt in unknown_by_model_rows}
    total_errors = sum(errors_by_status.values())

    return {
        "total_calls": total_calls,
        "unknown_client_calls": unknown_client_calls,
        "unknown_by_model": unknown_by_model,
        "total_errors": total_errors,
        "client_cancels": client_cancels,
        "errors_by_status": errors_by_status,
        "errors_by_model": errors_by_model,
        "errors_by_agent": errors_by_agent,
        "recent_errors": [_row_to_request_event_dict(r) for r in recent_err_rows],
    }


def update_prometheus_metrics():
    metrics = get_cumulative_metrics()
    for key, val in metrics["models"].items():
        agent, model, service = key.split(":", 2)
        calls_gauge.labels(agent=agent, service=service, model=model).set(val["calls"])
        client_cancel_count = val["errors_streaming"].get("499", 0) + val["errors_post"].get(
            "499", 0
        )
        client_cancel_gauge.labels(agent=agent, service=service, model=model).set(
            client_cancel_count
        )

        tokens_gauge.labels(agent=agent, service=service, model=model, type="input").set(
            val["input"]
        )
        tokens_gauge.labels(agent=agent, service=service, model=model, type="cached_input").set(
            val["cached_input"]
        )
        tokens_gauge.labels(agent=agent, service=service, model=model, type="cached_write").set(
            val["cached_write"]
        )
        tokens_gauge.labels(agent=agent, service=service, model=model, type="output").set(
            val["output"]
        )
        tokens_gauge.labels(agent=agent, service=service, model=model, type="total").set(
            val["total_tokens"]
        )

        cost_gauge.labels(agent=agent, service=service, model=model, type="input").set(
            val["costs"]["input_cost"]
        )
        cost_gauge.labels(agent=agent, service=service, model=model, type="cached_input").set(
            val["costs"]["cached_input_cost"]
        )
        cost_gauge.labels(agent=agent, service=service, model=model, type="cached_write").set(
            val["costs"]["cached_write_cost"]
        )
        cost_gauge.labels(agent=agent, service=service, model=model, type="output").set(
            val["costs"]["output_cost"]
        )
        cost_gauge.labels(agent=agent, service=service, model=model, type="total").set(
            val["costs"]["total_cost"]
        )

        time_gauge.labels(agent=agent, service=service, model=model, type="post").set(
            val.get("duration_post", 0.0)
        )
        time_gauge.labels(agent=agent, service=service, model=model, type="stream").set(
            val.get("duration_streaming", 0.0)
        )
        time_gauge.labels(agent=agent, service=service, model=model, type="total").set(
            val.get("total_duration", 0.0)
        )

        # Update errors
        for code in STATIC_ERRORS_TEMPLATE:
            errors_gauge.labels(
                agent=agent,
                service=service,
                model=model,
                call_type="streaming",
                code=code,
            ).set(val["errors_streaming"].get(code, 0))
            errors_gauge.labels(
                agent=agent, service=service, model=model, call_type="post", code=code
            ).set(val["errors_post"].get(code, 0))

    status = get_service_status()
    router_degraded_gauge.set(1 if status["degraded"] else 0)
    for name in status["expected"]:
        service_online_gauge.labels(service=name).set(0 if name in status["missing"] else 1)


def format_usage_table(data: dict[str, Any]) -> str:
    models = data.get("models", {})
    agents = data.get("agents", {})
    services = data.get("services", {})
    totals = data.get("totals", {})

    lines = []
    width = 166
    lines.append("-" * width)
    lines.append(
        f"| {'AGENT:MODEL:SERVICE':<30} | {'CALLS':<6} | {'STREAM':<6} | {'POST':<6} | {'INPUT':<10} | {'CACHED IN':<10} | {'CACHED WR':<10} | {'OUTPUT':<10} | {'CACHE %':<8} | {'p.TimeT':<10} | {'EST COST':<9} | {'ERRORS (STR / POST)':<18} |"
    )
    lines.append("-" * width)

    def get_errors_str(stats: dict[str, Any]) -> str:
        str_errs = sum(v for k, v in stats.get("errors_streaming", {}).items() if str(k) != "499")
        post_errs = sum(v for k, v in stats.get("errors_post", {}).items() if str(k) != "499")
        return f"{str_errs} / {post_errs}"

    for model_key, stats in sorted(models.items()):
        cost = stats.get("costs", {}).get("total_cost", 0.0)
        errs_str = get_errors_str(stats)
        time_mins = stats.get("total_duration", 0.0) / 60.0
        lines.append(
            f"| {model_key:<30} | {stats.get('calls', 0):<6} | {stats.get('streaming_calls', 0):<6} | {stats.get('calls_post', 0):<6} | {stats.get('input', 0):<10} | {stats.get('cached_input', 0):<10} | {stats.get('cached_write', 0):<10} | {stats.get('output', 0):<10} | {stats.get('cache_pct', 0.0):<8.2f} | {time_mins:<10.2f} | ${cost:<8.4f} | {errs_str:<18} |"
        )

    lines.append("-" * width)

    for agent_name, stats in sorted(agents.items()):
        cost = stats.get("costs", {}).get("total_cost", 0.0)
        errs_str = get_errors_str(stats)
        time_mins = stats.get("total_duration", 0.0) / 60.0
        lines.append(
            f"| {f'Agent {agent_name.upper()} Total':<30} | {stats.get('calls', 0):<6} | {stats.get('streaming_calls', 0):<6} | {stats.get('calls_post', 0):<6} | {stats.get('input', 0):<10} | {stats.get('cached_input', 0):<10} | {stats.get('cached_write', 0):<10} | {stats.get('output', 0):<10} | {stats.get('cache_pct', 0.0):<8.2f} | {time_mins:<10.2f} | ${cost:<8.4f} | {errs_str:<18} |"
        )

    lines.append("-" * width)

    for svc_name, stats in sorted(services.items()):
        cost = stats.get("costs", {}).get("total_cost", 0.0)
        errs_str = get_errors_str(stats)
        time_mins = stats.get("total_duration", 0.0) / 60.0
        lines.append(
            f"| {f'Service {svc_name.upper()} Total':<30} | {stats.get('calls', 0):<6} | {stats.get('streaming_calls', 0):<6} | {stats.get('calls_post', 0):<6} | {stats.get('input', 0):<10} | {stats.get('cached_input', 0):<10} | {stats.get('cached_write', 0):<10} | {stats.get('output', 0):<10} | {stats.get('cache_pct', 0.0):<8.2f} | {time_mins:<10.2f} | ${cost:<8.4f} | {errs_str:<18} |"
        )

    lines.append("-" * width)
    total_cost = totals.get("costs", {}).get("total_cost", 0.0)
    total_errs_str = get_errors_str(totals)
    tot_time_mins = totals.get("total_duration", 0.0) / 60.0
    lines.append(
        f"| {'GRAND TOTAL':<30} | {totals.get('calls', 0):<6} | {totals.get('streaming_calls', 0):<6} | {totals.get('calls_post', 0):<6} | {totals.get('input', 0):<10} | {totals.get('cached_input', 0):<10} | {totals.get('cached_write', 0):<10} | {totals.get('output', 0):<10} | {totals.get('cache_pct', 0.0):<8.2f} | {tot_time_mins:<10.2f} | ${total_cost:<8.4f} | {total_errs_str:<18} |"
    )
    lines.append("-" * width)

    has_errors = False
    for name, stats in (
        [("GRAND TOTAL", totals)]
        + list(sorted((f"Agent {k.upper()}", v) for k, v in agents.items()))
        + list(sorted(models.items()))
    ):
        str_err_codes = {
            k: v for k, v in stats.get("errors_streaming", {}).items() if v > 0 and str(k) != "499"
        }
        post_err_codes = {
            k: v for k, v in stats.get("errors_post", {}).items() if v > 0 and str(k) != "499"
        }
        if str_err_codes or post_err_codes:
            if not has_errors:
                lines.append("\nHTTP Errors Breakdown:")
                has_errors = True
            lines.append(f"  {name}:")
            if str_err_codes:
                lines.append(
                    "    Streaming errors: "
                    + ", ".join(f"{k}:{v}" for k, v in sorted(str_err_codes.items()))
                )
            if post_err_codes:
                lines.append(
                    "    Post errors:      "
                    + ", ".join(f"{k}:{v}" for k, v in sorted(post_err_codes.items()))
                )

    return "\n".join(lines) + "\n"


def save_on_exit():
    check_and_save_usage(force=True)


# Register exit handlers
atexit.register(save_on_exit)


def handle_exit_signal(signum, frame):
    # Shutdown is handled by uvicorn via lifespan cleanup — do nothing here
    pass


# Register signals (ignore errors if in non-main threads or during testing)
try:
    signal.signal(signal.SIGTERM, handle_exit_signal)
    signal.signal(signal.SIGINT, handle_exit_signal)
except Exception:
    pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    global client, _last_retention_prune_date
    load_usage_data()
    try:
        prune_usage_retention()
        _last_retention_prune_date = datetime.date.today().isoformat()
    except Exception as exc:
        log.warning("Startup SQLite retention prune skipped: %s", exc)
    # Global client timeout: 900s total, 5s connect
    client = httpx.AsyncClient(timeout=httpx.Timeout(900.0, connect=5.0))
    # Startup discovery + event-driven systemd D-Bus watcher (zero 60s probe poll, zero 10m save poll)
    discovery_task = asyncio.create_task(discover_services_background())
    yield
    # --- shutdown ---
    discovery_task.cancel()
    await asyncio.gather(discovery_task, return_exceptions=True)
    cancel_debounced_save()
    save_on_exit()
    if client:
        try:
            await asyncio.wait_for(client.aclose(), timeout=2.0)
        except Exception:
            pass


app = FastAPI(
    title="Local Inference Combined Router",
    description="Combined gateway mimicking OpenAI-compatible endpoints for local LLM, TTS, STT, and Image backends.",
    version="1.0.0",
    lifespan=lifespan,
)


def resolve_router_log_level() -> str:
    """Resolve effective uvicorn/Python log level from CLI, env, and router.yml (default: info)."""
    if "--debug" in sys.argv:
        return "debug"
    for env_key in ("MYPAI_DEBUG", "LROUT_DEBUG"):
        if os.environ.get(env_key, "").strip().lower() in ("1", "true", "yes"):
            return "debug"
    for env_key in ("LROUT_LOG_LEVEL", "LOG_LEVEL"):
        raw = os.environ.get(env_key, "").strip().lower()
        if raw in ("critical", "error", "warning", "info", "debug"):
            return raw
    defaults = load_router_config().get("defaults")
    if isinstance(defaults, dict):
        raw_yaml = str(defaults.get("log_level") or "").strip().lower()
        if raw_yaml in ("critical", "error", "warning", "info", "debug"):
            return raw_yaml
    return "info"


def get_log_config() -> tuple[bool, bool]:
    """Resolve fused verbose and debug settings from CLI args and environment variables."""
    log_level = (
        os.environ.get("LROUT_LOG_LEVEL", "").strip().lower()
        or os.environ.get("LOG_LEVEL", "").strip().lower()
    )
    env_verbose = os.environ.get("LROUT_VERBOSE", "").lower() in ("1", "true", "yes")
    env_debug = os.environ.get("LROUT_DEBUG", "").lower() in ("1", "true", "yes") or os.environ.get(
        "MYPAI_DEBUG", ""
    ).lower() in ("1", "true", "yes")

    cli_verbose = "--verbose" in sys.argv
    cli_debug = "--debug" in sys.argv

    verbose = cli_verbose or env_verbose or log_level in ("verbose", "debug")
    debug = cli_debug or env_debug or log_level == "debug"

    if debug:
        verbose = True

    return verbose, debug


def is_verbose() -> bool:
    v, _ = get_log_config()
    return v


def is_debug() -> bool:
    _, d = get_log_config()
    return d


def mock_n_ctx() -> int:
    """Context length reported by the mock backend; matches the strata engine's real meta.n_ctx."""
    try:
        return int(os.environ.get("LROUT_MOCK_N_CTX", "240384"))
    except ValueError:
        return 240384


def resolve_config() -> dict[str, str]:
    """Resolve routing destinations from router.yml with env variable overrides."""
    enabled_map = get_enabled_services()
    lmbd_enabled = enabled_map.get("embedding", True)
    backends = _configured_backends()

    config: dict[str, str] = {}
    for svc, spec in backends.items():
        prefixes = SERVICE_ENV_PREFIXES.get(svc, [f"LROUT_{svc.upper()}"])
        host = str(spec.get("host") or "127.0.0.1")
        port = int(spec.get("port") or 20080)

        for pfx in prefixes:
            h_val = os.environ.get(f"{pfx}_HOST")
            if h_val:
                host = h_val
                break
        for pfx in prefixes:
            p_val = os.environ.get(f"{pfx}_PORT")
            if p_val:
                try:
                    port = int(p_val)
                    break
                except ValueError:
                    pass

        config[svc] = f"http://{host}:{port}"

    if not lmbd_enabled and "chat" in config:
        config["embedding"] = config["chat"]

    yaml_rerank_path = str(backends.get("rerank", {}).get("api_path") or "/v1/rerank")
    yaml_stt_path = str(backends.get("stt", {}).get("api_path") or "/v1/audio/transcriptions")
    config["rerank_api_path"] = (
        os.environ.get("LROUT_RERANK_PATH") or os.environ.get("LRR_API_PATH") or yaml_rerank_path
    )
    config["stt_api_path"] = (
        os.environ.get("LROUT_STT_PATH") or os.environ.get("LSTT_INFERENCE_PATH") or yaml_stt_path
    )
    return config


async def handle_mock_backend(
    service: str, model: str, request: Request, request_content: bytes
) -> Response:
    is_streaming = False
    if request_content:
        try:
            req_json = json.loads(request_content)
            is_streaming = req_json.get("stream", False)
        except Exception:
            pass

    service = service or "chat"
    model = model or resolve_service_physical_model(service)

    if "error-" in model:
        try:
            code = int(model.split("error-")[-1])
            if is_streaming:

                async def err_sse_gen():
                    yield f'data: {{"error": {{"message": "Mocked {code}", "code": {code}}}}}\n\n'.encode(
                        "utf-8"
                    )
                    yield b"data: [DONE]\n\n"

                return StreamingResponse(
                    err_sse_gen(), status_code=code, media_type="text/event-stream"
                )
            return JSONResponse({"error": f"Mocked {code}"}, status_code=code)
        except Exception:
            pass

    if request.url.path in ("/props", "/v1/props"):
        # Mock only: the live path proxies the engine's /v1/models, whose chat
        # entry carries the real value under meta.n_ctx (240384 on strata).
        return JSONResponse(
            {
                "default_generation_settings": {"n_ctx": mock_n_ctx()},
                "model_alias": resolve_service_alias("chat") or "chat",
                "physical_model": resolve_service_physical_model("chat"),
            }
        )
    if request.url.path in ("/status", "/v1/status"):
        return JSONResponse(
            {
                "status": "ok",
                "alias": resolve_service_alias("chat") or "chat",
                "physical_model": resolve_service_physical_model("chat"),
            }
        )
    if request.url.path in ("/tokenize", "/v1/tokenize"):
        return JSONResponse({"tokens": [1, 2, 3]})
    if request.url.path in ("/detokenize", "/v1/detokenize"):
        return JSONResponse({"content": "mock detokenized text"})

    if service in ("chat", "tiny"):
        if is_streaming:

            async def sse_gen():
                yield b'data: {"choices": [{"delta": {"content": "Mock"}, "index": 0}]}\n\n'
                await asyncio.sleep(0.01)
                yield b'data: {"choices": [{"delta": {"content": " response"}, "index": 0}]}\n\n'
                await asyncio.sleep(0.01)
                usage_data = {
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 100,
                        "completion_tokens": 50,
                        "prompt_tokens_details": {"cached_tokens": 20},
                    },
                }
                yield f"data: {json.dumps(usage_data)}\n\n".encode("utf-8")
                yield b"data: [DONE]\n\n"

            return StreamingResponse(sse_gen(), media_type="text/event-stream")
        else:
            return JSONResponse(
                {
                    "choices": [{"message": {"role": "assistant", "content": "Mock response"}}],
                    "usage": {
                        "prompt_tokens": 100,
                        "completion_tokens": 50,
                        "prompt_tokens_details": {"cached_tokens": 20},
                    },
                }
            )
    elif service == "embedding":
        return JSONResponse(
            {
                "data": [{"embedding": [0.1] * 128, "index": 0}],
                "usage": {"prompt_tokens": 10, "total_tokens": 10},
            }
        )
    elif service == "rerank":
        return JSONResponse(
            {
                "results": [
                    {"index": 0, "relevance_score": 0.95},
                    {"index": 1, "relevance_score": 0.12},
                ],
                "usage": {"prompt_tokens": 15, "total_tokens": 15},
            }
        )
    elif service == "tts":
        req_fmt = "mp3"
        if request_content:
            try:
                req_json = json.loads(request_content)
                if isinstance(req_json, dict) and req_json.get("response_format"):
                    req_fmt = str(req_json["response_format"]).strip().lower()
            except Exception:
                pass
        if req_fmt == "wav":
            return Response(content=b"RIFF\x24\x00\x00\x00WAVEfmt ", media_type="audio/wav")
        if req_fmt == "opus":
            return Response(
                content=b"OggS_MOCK_OPUS_BYTES",
                media_type=SPEECH_FORMAT_MEDIA_TYPES["opus"],
            )
        return Response(content=b"MOCK_AUDIO_DATA_MP3_BYTES", media_type="audio/mpeg")
    elif service == "fim":
        if request.url.path == "/infill":
            if is_streaming:

                async def fim_infill_sse():
                    yield b'data: {"content": "a + b", "stop": false}\n\n'
                    yield b'data: {"content": "", "stop": true, "tokens_predicted": 3}\n\n'
                    yield b"data: [DONE]\n\n"

                return StreamingResponse(fim_infill_sse(), media_type="text/event-stream")
            return JSONResponse({"content": "a + b", "tokens_predicted": 3, "stop": True})
        if is_streaming:

            async def fim_sse():
                yield b'data: {"id": "cmpl-mock", "object": "text_completion", "choices": [{"text": "a + ", "index": 0, "finish_reason": null}]}\n\n'
                yield b'data: {"id": "cmpl-mock", "object": "text_completion", "choices": [{"text": "b", "index": 0, "finish_reason": "stop"}], "usage": {"prompt_tokens": 20, "completion_tokens": 3, "total_tokens": 23}}\n\n'
                yield b"data: [DONE]\n\n"

            return StreamingResponse(fim_sse(), media_type="text/event-stream")
        return JSONResponse(
            {
                "id": "cmpl-mock",
                "object": "text_completion",
                "model": model,
                "choices": [{"text": "a + b", "index": 0, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 3, "total_tokens": 23},
            }
        )
    elif service == "stt":
        return JSONResponse({"text": "Mock transcribed text."})
    elif service == "image":
        return JSONResponse({"data": [{"url": "http://127.0.0.1:21080/mock_image.png"}]})

    return JSONResponse({"error": "Unsupported mock service"}, status_code=400)


async def process_response_usage(
    agent: str,
    service: str,
    model: str,
    is_sse: bool,
    response_body: bytes,
    request_body: bytes | None,
    is_streaming: bool,
    status_code: int = 200,
    duration: float = 0.0,
    *,
    call_id: str | None = None,
    parent_call_id: str | None = None,
    resolved_model: str | None = None,
    endpoint: str | None = None,
    error: str | None = None,
):
    estimated_input_tokens = 0
    request_prompt = ""
    if request_body:
        try:
            req_data = json.loads(request_body)
            if "messages" in req_data:
                request_prompt = "\n".join(
                    [m.get("content", "") for m in req_data["messages"] if isinstance(m, dict)]
                )
            elif "prompt" in req_data:
                if isinstance(req_data["prompt"], list):
                    request_prompt = "\n".join(req_data["prompt"])
                else:
                    request_prompt = str(req_data["prompt"])
            elif "input" in req_data:
                if isinstance(req_data["input"], list):
                    request_prompt = "\n".join(req_data["input"])
                else:
                    request_prompt = str(req_data["input"])
            elif "query" in req_data:
                request_prompt = str(req_data["query"])
                if "documents" in req_data:
                    request_prompt += "\n" + "\n".join(req_data["documents"])
            elif "content" in req_data:
                if isinstance(req_data["content"], list):
                    request_prompt = "\n".join(str(item) for item in req_data["content"])
                else:
                    request_prompt = str(req_data["content"])
            elif "inputs" in req_data:
                if isinstance(req_data["inputs"], list):
                    request_prompt = "\n".join(str(item) for item in req_data["inputs"])
                else:
                    request_prompt = str(req_data["inputs"])
            estimated_input_tokens = get_token_count(request_prompt)
        except Exception:
            pass

    prompt_tokens = 0
    completion_tokens = 0
    cached_input = 0
    cached_write = 0

    if is_sse:
        lines = response_body.decode("utf-8", errors="ignore").split("\n")
        generated_text = ""
        found_usage = False
        for line in lines:
            line = line.strip()
            if line.startswith("data:"):
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    continue
                try:
                    data_json = json.loads(data_str)
                    usage = data_json.get("usage")
                    if usage:
                        prompt_tokens = usage.get("prompt_tokens", 0)
                        completion_tokens = usage.get("completion_tokens", 0)
                        details = usage.get("prompt_tokens_details", {})
                        cached_input = details.get("cached_tokens", 0) or usage.get(
                            "cache_read_input_tokens", 0
                        )
                        cached_write = details.get("cache_creation_input_tokens", 0) or usage.get(
                            "cache_creation_input_tokens", 0
                        )
                        found_usage = True

                    choices = data_json.get("choices", [])
                    if choices:
                        delta = choices[0].get("delta", {})
                        if isinstance(delta, dict) and "content" in delta:
                            generated_text += delta["content"]
                        elif isinstance(choices[0], dict) and isinstance(
                            choices[0].get("text"), str
                        ):
                            generated_text += choices[0]["text"]
                except Exception:
                    pass
        if not found_usage:
            prompt_tokens = estimated_input_tokens
            completion_tokens = get_token_count(generated_text)
    else:
        try:
            resp_data = json.loads(response_body)
            usage = resp_data.get("usage")
            if usage:
                prompt_tokens = usage.get("prompt_tokens", 0)
                completion_tokens = usage.get("completion_tokens", 0)
                details = usage.get("prompt_tokens_details", {})
                cached_input = details.get("cached_tokens", 0) or usage.get(
                    "cache_read_input_tokens", 0
                )
                cached_write = details.get("cache_creation_input_tokens", 0) or usage.get(
                    "cache_creation_input_tokens", 0
                )
            else:
                if service == "embedding":
                    prompt_tokens = estimated_input_tokens
                    completion_tokens = 0
                elif service == "rerank":
                    prompt_tokens = estimated_input_tokens
                    completion_tokens = 0
                elif service == "tts":
                    prompt_tokens = estimated_input_tokens
                    words = len(request_prompt.split())
                    duration_val = words / 2.5
                    completion_tokens = int(duration_val * 283)
                elif service == "stt":
                    prompt_tokens = 0
                    transcribed = resp_data.get("text", "")
                    completion_tokens = get_token_count(transcribed)
                elif service == "image":
                    prompt_tokens = estimated_input_tokens
                    n = 1
                    try:
                        if request_body:
                            n = int(json.loads(request_body).get("n", 1))
                    except Exception:
                        pass
                    completion_tokens = n * 1117
                elif service == "fim":
                    prompt_tokens = estimated_input_tokens
                    fim_text = ""
                    choices = resp_data.get("choices")
                    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                        fim_text = str(choices[0].get("text") or "")
                    elif isinstance(resp_data.get("content"), str):
                        fim_text = resp_data["content"]
                    completion_tokens = get_token_count(fim_text)
                else:
                    prompt_tokens = estimated_input_tokens
                    completion_tokens = 0
        except Exception:
            prompt_tokens = estimated_input_tokens
            completion_tokens = 0

    uncached_input = max(0, prompt_tokens - cached_input)
    error_label = _summarize_error_for_telemetry(
        status_code, response_body=response_body, fallback=error
    )

    add_usage_record(
        agent=agent or "unknown",
        service=service or "unknown",
        model=model or "unknown",
        uncached_input=uncached_input,
        cached_input=cached_input,
        cached_write=cached_write,
        output=completion_tokens,
        is_streaming=is_streaming,
        status_code=status_code,
        duration=duration,
        call_id=call_id,
        parent_call_id=parent_call_id,
        resolved_model=resolved_model or model or "unknown",
        endpoint=endpoint,
        error=error_label,
    )
    with active_calls_lock:
        active_now = global_active_calls_post + global_active_calls_stream
    router_event_bus.publish_request_done(
        service=service or "unknown",
        model=model or "unknown",
        agent=agent or "unknown",
        status_code=status_code,
        streaming=is_streaming,
        duration_ms=int(round(duration * 1000.0)),
        input_tokens=uncached_input,
        cached_input_tokens=cached_input,
        output_tokens=completion_tokens,
        active_calls=active_now,
    )

    if is_verbose():
        status_info = (
            f"status={status_code}" if status_code != 499 else "status=499 (CLIENT CANCELED)"
        )
        print(
            f"[ROUTER VERBOSE] client='{agent or 'unknown'}' service='{service or 'unknown'}' model='{model or 'unknown'}' input={uncached_input + cached_input} output={completion_tokens} {status_info} duration={duration:.3f}s",
            file=sys.stderr,
        )
    if is_debug() and response_body:
        print_debug_raw(f"RESPONSE [{agent}:{service}:{model}] status={status_code}", response_body)


def _increment_active_call(agent_id: str, service_id: str, model_id: str, is_streaming: bool):
    global global_active_calls_stream, global_active_calls_post
    model_key = f"{agent_id}:{model_id}:{service_id}"
    calls_active_gauge.labels(agent=agent_id, service=service_id, model=model_id).inc()
    with active_calls_lock:
        if is_streaming:
            global_active_calls_stream += 1
            if agent_id not in active_calls_per_agent:
                active_calls_per_agent[agent_id] = {"post": 0, "stream": 0}
            active_calls_per_agent[agent_id]["stream"] += 1
            if service_id not in active_calls_per_service:
                active_calls_per_service[service_id] = {"post": 0, "stream": 0}
            active_calls_per_service[service_id]["stream"] += 1
            if model_key not in active_calls_per_model:
                active_calls_per_model[model_key] = {"post": 0, "stream": 0}
            active_calls_per_model[model_key]["stream"] += 1
        else:
            global_active_calls_post += 1
            if agent_id not in active_calls_per_agent:
                active_calls_per_agent[agent_id] = {"post": 0, "stream": 0}
            active_calls_per_agent[agent_id]["post"] += 1
            if service_id not in active_calls_per_service:
                active_calls_per_service[service_id] = {"post": 0, "stream": 0}
            active_calls_per_service[service_id]["post"] += 1
            if model_key not in active_calls_per_model:
                active_calls_per_model[model_key] = {"post": 0, "stream": 0}
            active_calls_per_model[model_key]["post"] += 1


def _decrement_active_call(agent_id: str, service_id: str, model_id: str, is_streaming: bool):
    global global_active_calls_stream, global_active_calls_post
    model_key = f"{agent_id}:{model_id}:{service_id}"
    calls_active_gauge.labels(agent=agent_id, service=service_id, model=model_id).dec()
    with active_calls_lock:
        if is_streaming:
            global_active_calls_stream = max(0, global_active_calls_stream - 1)
            if agent_id in active_calls_per_agent:
                active_calls_per_agent[agent_id]["stream"] = max(
                    0, active_calls_per_agent[agent_id]["stream"] - 1
                )
            if service_id in active_calls_per_service:
                active_calls_per_service[service_id]["stream"] = max(
                    0, active_calls_per_service[service_id]["stream"] - 1
                )
            if model_key in active_calls_per_model:
                active_calls_per_model[model_key]["stream"] = max(
                    0, active_calls_per_model[model_key]["stream"] - 1
                )
        else:
            global_active_calls_post = max(0, global_active_calls_post - 1)
            if agent_id in active_calls_per_agent:
                active_calls_per_agent[agent_id]["post"] = max(
                    0, active_calls_per_agent[agent_id]["post"] - 1
                )
            if service_id in active_calls_per_service:
                active_calls_per_service[service_id]["post"] = max(
                    0, active_calls_per_service[service_id]["post"] - 1
                )
            if model_key in active_calls_per_model:
                active_calls_per_model[model_key]["post"] = max(
                    0, active_calls_per_model[model_key]["post"] - 1
                )


async def _wait_for_http_disconnect(request: Request) -> bool:
    """Await ASGI ``http.disconnect`` event directly without any polling sleep."""
    receive = getattr(request, "receive", None)
    if not callable(receive):
        await asyncio.Future()
        return False
    while True:
        msg = await receive()
        if not isinstance(msg, dict):
            return False
        if msg.get("type") == "http.disconnect":
            try:
                setattr(request, "_is_disconnected", True)
            except Exception:
                pass
            return True


async def _send_with_disconnect_watch(
    req: httpx.Request,
    request: Request,
) -> httpx.Response:
    """Send upstream request while racing ASGI ``http.disconnect`` (zero 50ms polling)."""
    if await request.is_disconnected():
        raise ClientDisconnect()

    send_task: asyncio.Task[httpx.Response] = asyncio.create_task(client.send(req, stream=True))
    watch_task: asyncio.Task[bool] = asyncio.create_task(_wait_for_http_disconnect(request))
    try:
        done, _pending = await asyncio.wait(
            {send_task, watch_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if watch_task in done and not send_task.done():
            send_task.cancel()
            try:
                maybe_resp = await send_task
            except (asyncio.CancelledError, Exception):
                maybe_resp = None
            if maybe_resp is not None:
                try:
                    await maybe_resp.aclose()
                except Exception:
                    pass
            raise ClientDisconnect()
        return send_task.result()
    finally:
        if not watch_task.done():
            watch_task.cancel()
            try:
                await watch_task
            except (asyncio.CancelledError, Exception):
                pass
        if not send_task.done():
            send_task.cancel()
            try:
                maybe_resp = await send_task
            except (asyncio.CancelledError, Exception):
                maybe_resp = None
            if maybe_resp is not None:
                try:
                    await maybe_resp.aclose()
                except Exception:
                    pass


async def proxy_request(
    target_url: str,
    request: Request,
    content: bytes | None = None,
    service: str | None = None,
    model: str | None = None,
    agent: str | None = None,
    track_usage: bool = True,
    resolved_model: str | None = None,
    extra_response_headers: Mapping[str, str] | None = None,
    fallback_on_tiny_ctx_overflow: tuple[str, bytes, str] | None = None,
) -> Response:
    """Asynchronously streams request to target and forwards the response back."""
    start_time = time.perf_counter()

    agent_id = agent or "unknown"
    service_id = service or "unknown"
    model_id = model or "unknown"
    req_call_id, req_parent_call_id = extract_request_call_ids(request)
    req_endpoint = request.url.path
    header_model = (
        resolved_model or (model if model and model not in ("props", "status") else "") or ""
    ).strip()

    try:
        body = content if content is not None else await request.body()
    except ClientDisconnect:
        if track_usage:
            elapsed = time.perf_counter() - start_time
            client_cancel_gauge.labels(agent=agent_id, service=service_id, model=model_id).inc()
            try:
                await process_response_usage(
                    agent=agent_id,
                    service=service_id,
                    model=model_id,
                    is_sse=False,
                    response_body=b"",
                    request_body=None,
                    is_streaming=False,
                    status_code=499,
                    duration=elapsed,
                    call_id=req_call_id,
                    parent_call_id=req_parent_call_id,
                    resolved_model=header_model or model_id,
                    endpoint=req_endpoint,
                    error="HTTP 499 (client_closed_request)",
                )
            except Exception:
                pass
        return JSONResponse(
            status_code=499,
            content={
                "error": {
                    "message": "Client closed request",
                    "type": "client_closed_request",
                    "code": 499,
                }
            },
        )

    is_streaming = False
    if body:
        try:
            is_streaming = json.loads(body).get("stream", False)
        except Exception:
            pass

    stream_response_returned = False
    active_decremented = False
    acquired_fim_sem: asyncio.Semaphore | None = None
    fim_slot_released = False

    def _release_fim_slot() -> None:
        nonlocal fim_slot_released
        if acquired_fim_sem is not None and not fim_slot_released:
            fim_slot_released = True
            acquired_fim_sem.release()

    if is_debug() and body:
        print_debug_raw(
            f"REQUEST [{agent_id}:{service_id}:{model_id}] {request.method} {request.url.path}",
            body,
        )

    # If the target backend hasn't been confirmed online yet, tell the client to retry
    if not LROUT_MOCK_BACKENDS and service and service not in available_services:
        print(
            f"[ROUTER] Backend '{service}' not yet available — returning 503 (Retry-After: 5s)",
            file=sys.stderr,
        )
        return JSONResponse(
            status_code=503,
            content={
                "error": {
                    "message": f"Backend service '{service}' is not available yet — retry shortly",
                    "type": "service_unavailable",
                }
            },
            headers={"Retry-After": "5"},
        )

    # Fast-abort if client already disconnected before acquiring a backend concurrency slot
    if await request.is_disconnected():
        if track_usage:
            elapsed = time.perf_counter() - start_time
            client_cancel_gauge.labels(agent=agent_id, service=service_id, model=model_id).inc()
            try:
                await process_response_usage(
                    agent=agent_id,
                    service=service_id,
                    model=model_id,
                    is_sse=False,
                    response_body=b"",
                    request_body=body,
                    is_streaming=is_streaming,
                    status_code=499,
                    duration=elapsed,
                    call_id=req_call_id,
                    parent_call_id=req_parent_call_id,
                    resolved_model=header_model or model_id,
                    endpoint=req_endpoint,
                    error="HTTP 499 (client_closed_request)",
                )
            except Exception:
                pass
        return JSONResponse(
            status_code=499,
            content={
                "error": {
                    "message": "Client closed request",
                    "type": "client_closed_request",
                    "code": 499,
                }
            },
        )

    # Fast-shed saturated FIM queue instead of piling into 30s upstream timeout storms
    if service == "fim" and track_usage:
        acquired_fim_sem = await _fim_concurrency_gate.acquire(
            max_slots=resolve_fim_max_concurrency(),
            wait_seconds=resolve_fim_queue_wait_seconds(),
        )
        if acquired_fim_sem is None:
            elapsed = time.perf_counter() - start_time
            try:
                await process_response_usage(
                    agent=agent_id,
                    service=service_id,
                    model=model_id,
                    is_sse=False,
                    response_body=b"",
                    request_body=body,
                    is_streaming=is_streaming,
                    status_code=429,
                    duration=elapsed,
                    call_id=req_call_id,
                    parent_call_id=req_parent_call_id,
                    resolved_model=header_model or model_id,
                    endpoint=req_endpoint,
                    error="HTTP 429 (fim_queue_saturated)",
                )
            except Exception:
                pass
            return JSONResponse(
                status_code=429,
                content={
                    "error": {
                        "message": "FIM backend queue is saturated — retry shortly",
                        "type": "fim_queue_saturated",
                        "code": 429,
                    }
                },
                headers={"Retry-After": "1"},
            )

    if track_usage:
        _increment_active_call(agent_id, service_id, model_id, is_streaming)

    try:
        if LROUT_MOCK_BACKENDS:
            mock_resp = await handle_mock_backend(service or "", model or "", request, body)
            is_sse = (
                isinstance(mock_resp, StreamingResponse)
                and mock_resp.media_type == "text/event-stream"
            )

            if isinstance(mock_resp, JSONResponse):
                if track_usage:
                    resp_body = (
                        mock_resp.body
                        if isinstance(mock_resp.body, bytes)
                        else bytes(mock_resp.body)
                    )
                    elapsed = time.perf_counter() - start_time
                    await process_response_usage(
                        agent or "unknown",
                        service or "",
                        model or "",
                        is_sse,
                        resp_body,
                        body,
                        is_streaming,
                        status_code=mock_resp.status_code,
                        duration=elapsed,
                        call_id=req_call_id,
                        parent_call_id=req_parent_call_id,
                        resolved_model=header_model or model_id,
                        endpoint=req_endpoint,
                    )
            elif isinstance(mock_resp, Response) and not isinstance(mock_resp, StreamingResponse):
                if track_usage:
                    resp_body = (
                        mock_resp.body
                        if isinstance(mock_resp.body, bytes)
                        else bytes(mock_resp.body)
                    )
                    elapsed = time.perf_counter() - start_time
                    await process_response_usage(
                        agent or "unknown",
                        service or "",
                        model or "",
                        is_sse,
                        resp_body,
                        body,
                        is_streaming,
                        status_code=mock_resp.status_code,
                        duration=elapsed,
                        call_id=req_call_id,
                        parent_call_id=req_parent_call_id,
                        resolved_model=header_model or model_id,
                        endpoint=req_endpoint,
                    )
            elif isinstance(mock_resp, StreamingResponse):
                original_chunks = []

                async def mock_generator():
                    nonlocal active_decremented
                    try:
                        async for chunk in mock_resp.body_iterator:
                            yield chunk
                            original_chunks.append(chunk)
                        if track_usage:
                            full_body = b"".join(original_chunks)
                            elapsed = time.perf_counter() - start_time
                            await process_response_usage(
                                agent or "unknown",
                                service or "",
                                model or "",
                                is_sse,
                                full_body,
                                body,
                                is_streaming,
                                status_code=mock_resp.status_code,
                                duration=elapsed,
                                call_id=req_call_id,
                                parent_call_id=req_parent_call_id,
                                resolved_model=header_model or model_id,
                                endpoint=req_endpoint,
                            )
                    except Exception as e:
                        print(f"Error processing mock usage: {e}", file=sys.stderr)
                    finally:
                        _release_fim_slot()
                        if track_usage and not active_decremented:
                            _decrement_active_call(agent_id, service_id, model_id, is_streaming)
                            active_decremented = True

                stream_response_returned = True
                mock_headers = dict(mock_resp.headers)
                if header_model:
                    mock_headers[RESOLVED_MODEL_HEADER] = header_model
                if extra_response_headers:
                    mock_headers.update(extra_response_headers)
                return StreamingResponse(
                    mock_generator(),
                    status_code=mock_resp.status_code,
                    headers=mock_headers,
                    media_type=mock_resp.media_type,
                )
            if header_model:
                mock_resp.headers[RESOLVED_MODEL_HEADER] = header_model
            if extra_response_headers:
                for hk, hv in extra_response_headers.items():
                    mock_resp.headers[hk] = hv
            return mock_resp

        headers = {
            k: v for k, v in request.headers.items() if k.lower() not in ("host", "content-length")
        }

        try:
            read_timeout_val = resolve_service_timeout(service)
            connect_timeout_val = resolve_connect_timeout()

            req_timeout = httpx.Timeout(
                timeout=read_timeout_val,
                connect=connect_timeout_val,
                read=read_timeout_val,
                write=60.0,
                pool=10.0,
            )
            req = client.build_request(
                method=request.method,
                url=target_url,
                headers=headers,
                content=body,
                params=request.query_params,
                timeout=req_timeout,
            )

            response = await _send_with_disconnect_watch(req, request)

            # Reactive context-overflow fallback for local-tiny (nanbeige4.3-3b 16k ctx):
            # When tiny returns HTTP 400 exceed_context_size_error before any chunk is yielded,
            # transparently escalate once to chat (240k context) instead of failing the caller.
            if (
                service == "tiny"
                and response.status_code == 400
                and fallback_on_tiny_ctx_overflow is not None
            ):
                err_bytes = await response.aread()
                await response.aclose()
                err_low = err_bytes.decode("utf-8", errors="ignore").lower()
                if (
                    "exceed_context_size" in err_low
                    or "exceeds the available context size" in err_low
                    or "n_ctx" in err_low
                ):
                    fb_url, fb_body, fb_model = fallback_on_tiny_ctx_overflow
                    log.info(
                        "Escalating tiny HTTP 400 exceed_context_size_error for agent=%s to chat (%s)",
                        agent_id,
                        fb_model,
                    )
                    if track_usage and not active_decremented:
                        _decrement_active_call(agent_id, service_id, model_id, is_streaming)
                        active_decremented = True
                    return await proxy_request(
                        fb_url,
                        request,
                        content=fb_body,
                        service="chat",
                        model=fb_model,
                        agent=agent_id,
                        track_usage=track_usage,
                        resolved_model=fb_model,
                        extra_response_headers={
                            **(dict(extra_response_headers) if extra_response_headers else {}),
                            "X-MyPAI-Fallback-From": "tiny",
                        },
                        fallback_on_tiny_ctx_overflow=None,
                    )
                # Not a context overflow — record & return the exact 400 body faithfully.
                if track_usage:
                    elapsed = time.perf_counter() - start_time
                    await process_response_usage(
                        agent or "unknown",
                        service or "",
                        model or "",
                        False,
                        err_bytes,
                        body,
                        is_streaming,
                        status_code=400,
                        duration=elapsed,
                        call_id=req_call_id,
                        parent_call_id=req_parent_call_id,
                        resolved_model=header_model or model_id,
                        endpoint=req_endpoint,
                    )
                err_headers = {
                    k: v
                    for k, v in response.headers.items()
                    if k.lower() not in ("transfer-encoding", "content-length")
                }
                if header_model:
                    err_headers[RESOLVED_MODEL_HEADER] = header_model
                return Response(
                    content=err_bytes,
                    status_code=400,
                    headers=err_headers,
                    media_type=response.headers.get("content-type"),
                )

            is_sse = response.headers.get("content-type", "").startswith("text/event-stream")

            async def response_generator():
                nonlocal active_decremented
                body_accumulator = []
                final_status = response.status_code
                final_error: str | None = None
                stream_completed = False
                try:
                    async for chunk in response.aiter_bytes():
                        if await request.is_disconnected():
                            final_status = 499
                            final_error = "HTTP 499 (client_closed_request)"
                            client_cancel_gauge.labels(
                                agent=agent_id, service=service_id, model=model_id
                            ).inc()
                            break
                        yield chunk
                        body_accumulator.append(chunk)
                    else:
                        stream_completed = True
                except (ClientDisconnect, asyncio.CancelledError) as exc:
                    final_status = 499
                    final_error = "HTTP 499 (client_closed_request)"
                    client_cancel_gauge.labels(
                        agent=agent_id, service=service_id, model=model_id
                    ).inc()
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                except GeneratorExit:
                    if not stream_completed and final_status < 400:
                        final_status = 499
                        final_error = "HTTP 499 (client_closed_request)"
                        client_cancel_gauge.labels(
                            agent=agent_id, service=service_id, model=model_id
                        ).inc()
                    raise
                except httpx.TimeoutException as exc:
                    print(
                        f"Stream TimeoutException proxying to {target_url}: {exc}", file=sys.stderr
                    )
                    final_status = 504
                    final_error = "HTTP 504 (gateway_timeout)"
                finally:
                    _release_fim_slot()
                    if track_usage and not active_decremented:
                        _decrement_active_call(agent_id, service_id, model_id, is_streaming)
                        active_decremented = True
                    try:
                        await response.aclose()
                    except Exception:
                        pass
                    if track_usage:
                        try:
                            full_body = b"".join(body_accumulator)
                            elapsed = time.perf_counter() - start_time
                            await process_response_usage(
                                agent or "unknown",
                                service or "",
                                model or "",
                                is_sse,
                                full_body,
                                body,
                                is_streaming,
                                status_code=final_status,
                                duration=elapsed,
                                call_id=req_call_id,
                                parent_call_id=req_parent_call_id,
                                resolved_model=header_model or model_id,
                                endpoint=req_endpoint,
                                error=final_error,
                            )
                        except Exception as e:
                            print(f"Error processing usage: {e}", file=sys.stderr)

            # Strip content-length and transfer-encoding headers to let FastAPI handle chunking correctly
            resp_headers = {
                k: v
                for k, v in response.headers.items()
                if k.lower() not in ("transfer-encoding", "content-length")
            }
            if header_model:
                resp_headers[RESOLVED_MODEL_HEADER] = header_model
            if extra_response_headers:
                resp_headers.update(extra_response_headers)

            stream_response_returned = True
            return StreamingResponse(
                response_generator(),
                status_code=response.status_code,
                headers=resp_headers,
                media_type=response.headers.get("content-type"),
            )

        except ClientDisconnect:
            if track_usage:
                elapsed = time.perf_counter() - start_time
                client_cancel_gauge.labels(agent=agent_id, service=service_id, model=model_id).inc()
                try:
                    await process_response_usage(
                        agent=agent_id,
                        service=service_id,
                        model=model_id,
                        is_sse=False,
                        response_body=b"",
                        request_body=body,
                        is_streaming=is_streaming,
                        status_code=499,
                        duration=elapsed,
                        call_id=req_call_id,
                        parent_call_id=req_parent_call_id,
                        resolved_model=header_model or model_id,
                        endpoint=req_endpoint,
                        error="HTTP 499 (client_closed_request)",
                    )
                except Exception:
                    pass
            return JSONResponse(
                status_code=499,
                content={
                    "error": {
                        "message": "Client closed request",
                        "type": "client_closed_request",
                        "code": 499,
                    }
                },
            )
        except httpx.HTTPStatusError as exc:
            print(f"HTTPStatusError proxying to {target_url}: {exc}", file=sys.stderr)
            if track_usage:
                elapsed = time.perf_counter() - start_time
                try:
                    await process_response_usage(
                        agent=agent or "unknown",
                        service=service or "",
                        model=model or "",
                        is_sse=False,
                        response_body=b"",
                        request_body=body,
                        is_streaming=is_streaming,
                        status_code=exc.response.status_code,
                        duration=elapsed,
                        call_id=req_call_id,
                        parent_call_id=req_parent_call_id,
                        resolved_model=header_model or model_id,
                        endpoint=req_endpoint,
                        error=f"HTTP {exc.response.status_code} (backend_error)",
                    )
                except Exception:
                    pass
            return JSONResponse(
                status_code=exc.response.status_code,
                content={
                    "error": {
                        "message": f"Backend error: {str(exc)}",
                        "type": "backend_error",
                    }
                },
            )
        except httpx.TimeoutException as exc:
            print(f"TimeoutException proxying to {target_url}: {exc}", file=sys.stderr)
            if track_usage:
                elapsed = time.perf_counter() - start_time
                try:
                    await process_response_usage(
                        agent=agent or "unknown",
                        service=service or "",
                        model=model or "",
                        is_sse=False,
                        response_body=b"",
                        request_body=body,
                        is_streaming=is_streaming,
                        status_code=504,
                        duration=elapsed,
                        call_id=req_call_id,
                        parent_call_id=req_parent_call_id,
                        resolved_model=header_model or model_id,
                        endpoint=req_endpoint,
                        error="HTTP 504 (gateway_timeout)",
                    )
                except Exception:
                    pass
            return JSONResponse(
                status_code=504,
                content={
                    "error": {
                        "message": f"Local service backend ({target_url}) timed out. {str(exc)}",
                        "type": "gateway_timeout",
                        "code": 504,
                    }
                },
            )
        except httpx.ConnectError as exc:
            _mark_backend_connect_error(service)
            print(f"ConnectionError proxying to {target_url}: {exc}", file=sys.stderr)
            if track_usage:
                elapsed = time.perf_counter() - start_time
                # Gracefully handle backend downtime
                try:
                    await process_response_usage(
                        agent=agent or "unknown",
                        service=service or "",
                        model=model or "",
                        is_sse=False,
                        response_body=b"",
                        request_body=body,
                        is_streaming=is_streaming,
                        status_code=502,
                        duration=elapsed,
                        call_id=req_call_id,
                        parent_call_id=req_parent_call_id,
                        resolved_model=header_model or model_id,
                        endpoint=req_endpoint,
                        error="HTTP 502 (backend_unreachable)",
                    )
                except Exception:
                    pass
            return JSONResponse(
                status_code=502,
                content={
                    "error": {
                        "message": f"Local service backend ({target_url}) is currently offline or unreachable. {str(exc)}",
                        "type": "gateway_error",
                        "code": 502,
                    }
                },
            )
        except Exception as exc:
            print(f"Exception proxying to {target_url}: {exc}", file=sys.stderr)
            import traceback

            traceback.print_exc(file=sys.stderr)
            if track_usage:
                elapsed = time.perf_counter() - start_time
                try:
                    await process_response_usage(
                        agent=agent or "unknown",
                        service=service or "",
                        model=model or "",
                        is_sse=False,
                        response_body=b"",
                        request_body=body,
                        is_streaming=is_streaming,
                        status_code=500,
                        duration=elapsed,
                        call_id=req_call_id,
                        parent_call_id=req_parent_call_id,
                        resolved_model=header_model or model_id,
                        endpoint=req_endpoint,
                        error="HTTP 500 (proxy_error)",
                    )
                except Exception:
                    pass
            return JSONResponse(
                status_code=500,
                content={
                    "error": {
                        "message": f"Internal proxy routing error: {str(exc)}",
                        "type": "proxy_error",
                    }
                },
            )
    except asyncio.CancelledError:
        if track_usage:
            elapsed = time.perf_counter() - start_time
            client_cancel_gauge.labels(agent=agent_id, service=service_id, model=model_id).inc()
            if is_verbose():
                print(
                    f"[ROUTER VERBOSE] client='{agent_id}' path='{request.url.path}' service='{service_id}' model='{model_id}' status=499 (CLIENT CANCELED) duration={elapsed:.3f}s",
                    file=sys.stderr,
                )
            try:
                await process_response_usage(
                    agent=agent_id,
                    service=service_id,
                    model=model_id,
                    is_sse=False,
                    response_body=b"",
                    request_body=body,
                    is_streaming=is_streaming,
                    status_code=499,
                    duration=elapsed,
                    call_id=req_call_id,
                    parent_call_id=req_parent_call_id,
                    resolved_model=header_model or model_id,
                    endpoint=req_endpoint,
                    error="HTTP 499 (client_closed_request)",
                )
            except Exception:
                pass
        raise
    finally:
        if not stream_response_returned:
            _release_fim_slot()
            if track_usage and not active_decremented:
                _decrement_active_call(agent_id, service_id, model_id, is_streaming)
                active_decremented = True


# --- Usage & Metrics Routes ---


@app.get("/usage")
@app.get("/v1/usage")
async def route_usage(day: str | None = None, range: str | None = None, format: str = "json"):
    try:
        metrics = get_cumulative_metrics(day_filter=day, range_filter=range)
        if format == "text":
            return PlainTextResponse(format_usage_table(metrics))
        metrics["health"] = get_service_status()
        return metrics
    except Exception as e:
        print(f"Error in route_usage: {e}", file=sys.stderr)
        if format == "text":
            return PlainTextResponse(f"Error: {e}", status_code=500)
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.get("/usage/weekly")
@app.get("/v1/usage/weekly")
async def route_usage_weekly(weeks: int = 12):
    try:
        return get_weekly_usage(weeks=weeks)
    except Exception as e:
        print(f"Error in route_usage_weekly: {e}", file=sys.stderr)
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.get("/usage/requests")
@app.get("/v1/usage/requests")
async def route_usage_requests(
    call_id: str | None = None,
    parent_call_id: str | None = None,
    include_children: bool = False,
    service: str | None = None,
    exclude_service: str | None = None,
    limit: int = 50,
):
    if call_id is not None and call_id.strip() and sanitize_call_id(call_id) is None:
        return JSONResponse(
            status_code=400,
            content={"error": "Invalid call_id format", "call_id": None, "requests": []},
        )
    if (
        parent_call_id is not None
        and parent_call_id.strip()
        and sanitize_call_id(parent_call_id) is None
    ):
        return JSONResponse(
            status_code=400,
            content={"error": "Invalid parent_call_id format", "call_id": None, "requests": []},
        )
    try:
        return get_usage_requests(
            call_id=call_id,
            parent_call_id=parent_call_id,
            include_children=include_children,
            service=service,
            exclude_service=exclude_service,
            limit=limit,
        )
    except Exception as e:
        print(f"Error in route_usage_requests: {e}", file=sys.stderr)
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.get("/usage/audit")
@app.get("/v1/usage/audit")
async def route_usage_audit(
    day: str | None = None,
    range: str | None = None,
    service: str | None = None,
    exclude_service: str | None = None,
    limit: int = 50,
):
    try:
        return get_usage_audit(
            day_filter=day,
            range_filter=range,
            service=service,
            exclude_service=exclude_service,
            limit=limit,
        )
    except Exception as e:
        print(f"Error in route_usage_audit: {e}", file=sys.stderr)
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.get("/metrics")
@app.get("/v1/metrics")
async def route_metrics():
    try:
        update_prometheus_metrics()
        return Response(content=generate_latest(metrics_registry), media_type=CONTENT_TYPE_LATEST)
    except Exception as e:
        print(f"Error in route_metrics: {e}", file=sys.stderr)
        return Response(
            content=f"Error generating metrics: {e}",
            status_code=500,
            media_type="text/plain",
        )


@app.api_route("/", methods=["GET", "HEAD"])
async def route_root():
    """Redirect root path to the Web Dashboard UI."""
    return RedirectResponse(url="/ui", status_code=302)


def _load_router_ui_html() -> str | None:
    """Locate router_ui.html via package path or importlib.resources."""
    local_path = Path(__file__).with_name("router_ui.html")
    if local_path.is_file():
        return local_path.read_text(encoding="utf-8")
    try:
        res = importlib.resources.files("mypai.inference").joinpath("router_ui.html")
        if res.is_file():
            return res.read_text(encoding="utf-8")
    except Exception:
        pass
    return None


@app.get("/routing/ui", response_class=HTMLResponse)
@app.get("/ui", response_class=HTMLResponse)
async def route_ui():
    content = _load_router_ui_html()
    if content is None:
        return HTMLResponse("<h1>Error: router_ui.html not found</h1>", status_code=404)
    return HTMLResponse(content)


@app.get("/v1/events")
async def route_events(request: Request):
    """Localhost-only metadata-only SSE event stream (request_done coalesced <=1/500ms, health_change, 25s keepalive)."""
    client_host = (request.client.host if request.client else "").strip().lower()
    if client_host not in _ALLOWED_SSE_HOSTS:
        return JSONResponse(
            status_code=403,
            content={"error": "SSE stream /v1/events is restricted to localhost"},
        )

    async def event_stream() -> AsyncGenerator[str]:
        yield ": connected\n\n"
        async with router_event_bus.subscribe() as queue:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    seq, ev_type, payload = await asyncio.wait_for(
                        queue.get(),
                        timeout=router_event_bus.keepalive_interval_s,
                    )
                    data_json = json.dumps(payload, separators=(",", ":"))
                    yield f"id: {seq}\nevent: {ev_type}\ndata: {data_json}\n\n"
                except TimeoutError:
                    yield ": keepalive\n\n"
                except asyncio.CancelledError:
                    break

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# --- Routes Mapping ---


def extract_request_agent(request: Request, body_data: Mapping[str, Any] | None = None) -> str:
    """Extract and normalize client identifier strictly from request HTTP headers or JSON body payload."""
    custom: str | None = None
    for header_name in CLIENT_IDENTIFICATION_HEADERS:
        val = request.headers.get(header_name)
        if val:
            custom = val
            break

    if not custom and isinstance(body_data, Mapping):
        c_val = (
            body_data.get("client_id")
            or body_data.get("agent_id")
            or body_data.get("client")
            or body_data.get("agent")
        )
        if isinstance(c_val, str):
            custom = c_val
        elif isinstance(body_data.get("extra_body"), Mapping):
            eb = body_data["extra_body"]
            eb_val = (
                eb.get("client_id") or eb.get("agent_id") or eb.get("client") or eb.get("agent")
            )
            if isinstance(eb_val, str):
                custom = eb_val

    # Fallback: check explicit MyPAI caller source header or well-known User-Agent prefixes
    if not custom:
        caller_src = (request.headers.get("x-mypai-caller-source") or "").strip()
        if caller_src:
            custom = caller_src.split(":", 1)[0].split("/", 1)[-1]

    if not custom:
        ua_raw = request.headers.get("user-agent", "")
        ua_lower = ua_raw.lower()
        if "zed/" in ua_lower or "zed-" in ua_lower:
            custom = "zed"
        elif "hindsight" in ua_lower:
            custom = "hindsight"
        elif "hermes" in ua_lower:
            custom = "hermes"
        elif "omp/" in ua_lower or "oh-my-pi" in ua_lower:
            custom = "oh-my-pi"
        elif "mypai" in ua_lower:
            custom = "mypai"
        elif "antigravity" in ua_lower or "agy/" in ua_lower:
            custom = "agy"
        elif "dagu" in ua_lower:
            custom = "dagu"
        elif "pulse" in ua_lower:
            custom = "pulse"
    agent = resolve_client_id(custom)
    if agent == "unknown":
        client_host = request.client.host if request.client else "unknown"
        path = request.url.path
        method = request.method
        ua = request.headers.get("user-agent", "")
        log.debug(
            "Unmapped client: %s %s | User-Agent: '%s' | Custom Identifier: '%s' | IP: %s",
            method,
            path,
            ua or "<missing>",
            custom or "<none>",
            client_host,
        )
    return agent


TINY_MAX_REASONING_BUDGET = 2048
TINY_MAX_CONTEXT_TOKENS = 16384
TINY_PREFLIGHT_SAFE_TOKENS = 12288


def _estimate_chat_request_tokens(data: Mapping[str, Any]) -> int:
    """Conservatively estimate prompt + tool-schema tokens for pre-flight tiny ctx guard."""
    total_chars = 0
    for key in ("messages", "tools", "response_format", "functions"):
        val = data.get(key)
        if val is None:
            continue
        try:
            total_chars += len(json.dumps(val, ensure_ascii=False, separators=(",", ":")))
        except Exception:
            total_chars += len(str(val))
    # Conservative 3 chars/token covers JSON schemas, code, and German text safely.
    est_prompt_tokens = total_chars // 3
    raw_max = data.get("max_tokens") or data.get("max_completion_tokens") or 0
    out_budget = (
        min(max(0, int(raw_max)), 4096)
        if isinstance(raw_max, (int, float)) and not isinstance(raw_max, bool)
        else 0
    )
    return est_prompt_tokens + out_budget


def _can_escalate_tiny_to_chat() -> bool:
    if not get_enabled_services().get("chat", True):
        return False
    return bool(LROUT_MOCK_BACKENDS or "chat" in available_services)


def _prepare_tiny_chat_fallback_body(data: Mapping[str, Any], orig_model: str) -> tuple[bytes, str]:
    """Build a chat-backend request body preserving the caller's tiny non-thinking preference."""
    chat_data = dict(data)
    chat_physical = resolve_service_physical_model("chat")
    chat_data["model"] = chat_physical
    chat_data.pop("reasoning_budget", None)
    # Preserve non-thinking unless caller explicitly opted into thinking on tiny.
    ctk = (
        dict(chat_data.get("chat_template_kwargs") or {})
        if isinstance(chat_data.get("chat_template_kwargs"), Mapping)
        else {}
    )
    if ctk.get("enable_thinking") is not True and not (
        isinstance(orig_model, str) and orig_model.endswith("-thinking")
    ):
        ctk["enable_thinking"] = False
    chat_data["chat_template_kwargs"] = ctk
    return json.dumps(chat_data).encode("utf-8"), chat_physical


def _parse_tiny_reasoning_budget(
    data: dict[str, Any],
    chat_template_kwargs: dict[str, Any],
) -> int | None:
    """Extract and clamp an optional non-negative per-request reasoning_budget for local-tiny."""
    raw: Any = None
    if "reasoning_budget" in data and data["reasoning_budget"] is not None:
        raw = data["reasoning_budget"]
    elif (
        "reasoning_budget" in chat_template_kwargs
        and chat_template_kwargs["reasoning_budget"] is not None
    ):
        raw = chat_template_kwargs["reasoning_budget"]
    elif (
        isinstance(data.get("thinking"), dict) and data["thinking"].get("budget_tokens") is not None
    ):
        raw = data["thinking"]["budget_tokens"]
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return 0
    return min(val, TINY_MAX_REASONING_BUDGET)


def _apply_chat_thinking_defaults(
    data: dict[str, Any],
    *,
    target_svc: str,
    model: str,
) -> None:
    """Normalize chat_template_kwargs and optional local-tiny reasoning_budget in place."""
    reasoning_effort = data.get("reasoning_effort")
    thinking_dict = data.get("thinking")
    chat_template_kwargs = data.get("chat_template_kwargs")
    if not isinstance(chat_template_kwargs, dict):
        chat_template_kwargs = {}

    explicit_disable = (
        reasoning_effort == "none"
        or chat_template_kwargs.get("enable_thinking") is False
        or (isinstance(thinking_dict, dict) and thinking_dict.get("enabled") is False)
    )

    explicit_enable = (
        (isinstance(model, str) and model.endswith("-thinking"))
        or (
            isinstance(reasoning_effort, str)
            and reasoning_effort.lower()
            in ["minimal", "low", "medium", "high", "xhigh", "true", "enabled"]
        )
        or (isinstance(thinking_dict, dict) and thinking_dict.get("enabled") is True)
        or chat_template_kwargs.get("enable_thinking") is True
    )

    if target_svc == "tiny":
        budget = _parse_tiny_reasoning_budget(data, chat_template_kwargs)
        chat_template_kwargs.pop("reasoning_budget", None)
        if explicit_disable or budget == 0:
            chat_template_kwargs["enable_thinking"] = False
            data["reasoning_budget"] = 0
        elif budget is not None and budget > 0:
            chat_template_kwargs["enable_thinking"] = True
            data["reasoning_budget"] = budget
        elif explicit_enable:
            chat_template_kwargs["enable_thinking"] = True
            data.pop("reasoning_budget", None)
        else:
            # Default tiny utility calls strictly stay zero-thinking when budget is omitted.
            chat_template_kwargs["enable_thinking"] = False
            data["reasoning_budget"] = 0
    else:
        if explicit_disable:
            chat_template_kwargs["enable_thinking"] = False
        elif explicit_enable:
            chat_template_kwargs["enable_thinking"] = True
        else:
            # Default to True for chat service routes so reasoning models retain CoT scratchpad.
            chat_template_kwargs["enable_thinking"] = True

    if target_svc == "tiny" and _is_service_alias_or_thinking("tiny", model):
        data["model"] = resolve_service_physical_model("tiny")
    elif target_svc == "chat" and _is_service_alias_or_thinking("chat", model):
        data["model"] = resolve_service_physical_model("chat")
    elif isinstance(model, str) and model.endswith("-thinking"):
        data["model"] = model[:-9]

    data["chat_template_kwargs"] = chat_template_kwargs


@app.post("/v1/chat/completions")
async def route_chat(request: Request):
    config = resolve_config()
    body = await request.body()
    data: dict[str, Any] | None = None
    chat_alias = resolve_service_alias("chat") or "chat"
    model = chat_alias
    target_svc = "chat"
    extra_resp_headers: dict[str, str] | None = None
    fallback_on_tiny_ctx_overflow: tuple[str, bytes, str] | None = None
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            data = parsed
            model = str(data.get("model") or chat_alias)
            stale_err = _reject_if_stale_model(model)
            if stale_err is not None:
                return stale_err
            resolved_svc, _ = resolve_target_service_and_model(model)
            target_svc = resolved_svc if resolved_svc in ("chat", "tiny") else "chat"

            if target_svc == "tiny" and not get_enabled_services().get("tiny", False):
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": {
                            "message": "Backend service 'tiny' is disabled in router configuration",
                            "type": "service_unavailable",
                        }
                    },
                    headers={"Retry-After": "5"},
                )

            # Pre-flight context-window guard for local-tiny (nanbeige4.3-3b, 16k ctx):
            # Dagu/omp streaming calls with full tool definitions can exceed 16k tokens and
            # trigger HTTP 400 exceed_context_size_error on tiny. Escalate cleanly to chat.
            if (
                target_svc == "tiny"
                and _estimate_chat_request_tokens(data) > TINY_PREFLIGHT_SAFE_TOKENS
                and _can_escalate_tiny_to_chat()
            ):
                _apply_chat_thinking_defaults(data, target_svc="tiny", model=model)
                fb_body, _fb_model = _prepare_tiny_chat_fallback_body(data, model)
                target_svc = "chat"
                body = fb_body
                extra_resp_headers = {"X-MyPAI-Fallback-From": "tiny"}
            else:
                _apply_chat_thinking_defaults(data, target_svc=target_svc, model=model)
                body = json.dumps(data).encode("utf-8")
                if target_svc == "tiny" and _can_escalate_tiny_to_chat():
                    fb_body, fb_model = _prepare_tiny_chat_fallback_body(data, model)
                    fallback_on_tiny_ctx_overflow = (
                        f"{config['chat']}/v1/chat/completions",
                        fb_body,
                        fb_model,
                    )
    except Exception:
        pass
    resolved_physical = resolve_service_physical_model(target_svc)
    agent = extract_request_agent(request, data)
    return await proxy_request(
        f"{config[target_svc]}/v1/chat/completions",
        request,
        content=body,
        service=target_svc,
        model=resolved_physical,
        agent=agent,
        resolved_model=resolved_physical,
        extra_response_headers=extra_resp_headers,
        fallback_on_tiny_ctx_overflow=fallback_on_tiny_ctx_overflow,
    )


@app.post("/v1/embeddings")
async def route_embedding(request: Request):
    config = resolve_config()
    default_alias = resolve_service_alias("embedding") or "embedding"
    resolved_physical = resolve_service_physical_model("embedding")
    model = default_alias
    body = None
    data: dict[str, Any] | None = None
    try:
        body = await request.body()
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            data = parsed
            model = str(data.get("model") or default_alias)
            stale_err = _reject_if_stale_model(model)
            if stale_err is not None:
                return stale_err
            if _is_service_alias_or_thinking("embedding", model):
                data["model"] = resolved_physical
                body = json.dumps(data).encode("utf-8")
    except Exception:
        pass
    agent = extract_request_agent(request, data)
    return await proxy_request(
        f"{config['embedding']}/v1/embeddings",
        request,
        content=body,
        service="embedding",
        model=resolved_physical,
        agent=agent,
        resolved_model=resolved_physical,
    )


@app.post("/v1/rerank")
@app.post("/rerank")
async def route_rerank(request: Request):
    config = resolve_config()
    default_alias = resolve_service_alias("rerank") or "rerank"
    resolved_physical = resolve_service_physical_model("rerank")
    model = default_alias
    body = None
    data: dict[str, Any] | None = None
    try:
        body = await request.body()
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            data = parsed
            model = str(data.get("model") or default_alias)
            stale_err = _reject_if_stale_model(model)
            if stale_err is not None:
                return stale_err
            if _is_service_alias_or_thinking("rerank", model):
                data["model"] = resolved_physical
                body = json.dumps(data).encode("utf-8")
    except Exception:
        pass
    agent = extract_request_agent(request, data)
    return await proxy_request(
        f"{config['rerank']}{config['rerank_api_path']}",
        request,
        content=body,
        service="rerank",
        model=resolved_physical,
        agent=agent,
        resolved_model=resolved_physical,
    )


async def _execute_dictation_from_form(
    request: Request,
    form: Any,
    *,
    agent: str,
    model_default: str,
) -> tuple[dict[str, Any] | None, Response | None]:
    """Shared dictation execution for ``/v1/audio/dictations`` and ``/v1/audio/transcriptions`` (cleanup=true)."""
    config = resolve_config()
    voice_cfg = resolve_voice_config()
    cleanup_cfg = voice_cfg.get("dictation_cleanup") or {}

    file_field = form.get("file")
    if file_field is None or not isinstance(file_field, UploadFile):
        return None, JSONResponse(
            status_code=400,
            content={
                "error": {
                    "message": "Missing required multipart field 'file'",
                    "type": "invalid_request_error",
                }
            },
        )

    audio_bytes = await file_field.read()
    if not audio_bytes:
        return None, JSONResponse(
            status_code=400,
            content={
                "error": {
                    "message": "Uploaded audio file is empty",
                    "type": "invalid_request_error",
                }
            },
        )

    raw_model = form.get("model")
    stt_model = (
        raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else model_default
    )
    stale_err = _reject_if_stale_model(stt_model)
    if stale_err is not None:
        return None, stale_err
    stt_physical = resolve_service_physical_model("stt")
    raw_lang = form.get("language")
    language = raw_lang.strip() if isinstance(raw_lang, str) and raw_lang.strip() else "auto"
    raw_vocab = form.get("vocabulary")
    vocabulary = raw_vocab if isinstance(raw_vocab, str) else None
    raw_style = form.get("style")
    style = raw_style.strip() if isinstance(raw_style, str) and raw_style.strip() else "clean"

    cleanup_cfg_model = str(
        cleanup_cfg.get("model") or resolve_service_alias("tiny") or DEFAULT_DICTATION_CLEANUP_MODEL
    )
    cleanup_physical = (
        resolve_service_physical_model("tiny")
        if _is_service_alias_or_thinking("tiny", cleanup_cfg_model)
        else cleanup_cfg_model
    )

    if LROUT_MOCK_BACKENDS:
        mock_payload: dict[str, Any] = {
            "raw_text": "Mock transcribed text.",
            "text": "Mock transcribed text.",
            "language": "en" if language == "auto" else language,
            "duration_s": 1.0,
            "stt_ms": 5,
            "cleanup_ms": 5,
            "model_stt": stt_physical or DEFAULT_REPORTED_STT_MODEL,
            "model_cleanup": cleanup_physical,
        }
        return mock_payload, None

    if not get_enabled_services().get("stt", True):
        return None, JSONResponse(
            status_code=503,
            content={
                "error": {
                    "message": "Backend service 'stt' is disabled in router configuration",
                    "type": "service_unavailable",
                }
            },
            headers={"Retry-After": "5"},
        )

    if "stt" not in available_services:
        return None, JSONResponse(
            status_code=503,
            content={
                "error": {
                    "message": "Backend service 'stt' is not available yet — retry shortly",
                    "type": "service_unavailable",
                }
            },
            headers={"Retry-After": "5"},
        )

    inf_path = config.get("stt_api_path", "/v1/audio/transcriptions")
    stt_url = f"{config['stt']}{inf_path}"
    tiny_url = config.get("tiny", "http://127.0.0.1:20081")
    tiny_enabled = bool(get_enabled_services().get("tiny", False))
    cleanup_enabled = bool(cleanup_cfg.get("enabled", True)) and tiny_enabled
    cleanup_timeout = float(cleanup_cfg.get("timeout_seconds") or DEFAULT_DICTATION_CLEANUP_TIMEOUT)

    req_call_id, req_parent_call_id = extract_request_call_ids(request)
    req_endpoint = request.url.path
    start_time = time.perf_counter()
    _increment_active_call(agent, "stt", stt_physical, False)
    try:
        result = await run_dictation_pipeline(
            client,
            stt_url=stt_url,
            tiny_url=tiny_url,
            audio_bytes=audio_bytes,
            filename=file_field.filename or "audio.wav",
            content_type=file_field.content_type or "audio/wav",
            language=language,
            vocabulary=vocabulary,
            style=style,
            stt_model=stt_model,
            reported_stt_model=stt_physical or DEFAULT_REPORTED_STT_MODEL,
            cleanup_model=cleanup_physical,
            cleanup_enabled=cleanup_enabled,
            cleanup_timeout_seconds=cleanup_timeout,
            stt_timeout_seconds=resolve_service_timeout("stt"),
            agent=agent,
            default_language=str(voice_cfg.get("default_language") or "en"),
        )
        payload = result.to_dict()
        elapsed = time.perf_counter() - start_time
        await process_response_usage(
            agent=agent,
            service="stt",
            model=stt_physical,
            is_sse=False,
            response_body=json.dumps(payload).encode("utf-8"),
            request_body=None,
            is_streaming=False,
            status_code=200,
            duration=elapsed,
            call_id=req_call_id,
            parent_call_id=req_parent_call_id,
            resolved_model=stt_physical,
            endpoint=req_endpoint,
        )
        return payload, None
    except ValueError as exc:
        return None, JSONResponse(
            status_code=400,
            content={"error": {"message": str(exc), "type": "invalid_request_error"}},
        )
    except httpx.HTTPStatusError as exc:
        elapsed = time.perf_counter() - start_time
        await process_response_usage(
            agent=agent,
            service="stt",
            model=stt_physical,
            is_sse=False,
            response_body=exc.response.content,
            request_body=None,
            is_streaming=False,
            status_code=exc.response.status_code,
            duration=elapsed,
            call_id=req_call_id,
            parent_call_id=req_parent_call_id,
            resolved_model=stt_physical,
            endpoint=req_endpoint,
        )
        return None, Response(
            content=exc.response.content,
            status_code=exc.response.status_code,
            media_type=exc.response.headers.get("content-type"),
        )
    except Exception as exc:
        elapsed = time.perf_counter() - start_time
        await process_response_usage(
            agent=agent,
            service="stt",
            model=stt_physical,
            is_sse=False,
            response_body=b"",
            request_body=None,
            is_streaming=False,
            status_code=502,
            duration=elapsed,
            call_id=req_call_id,
            parent_call_id=req_parent_call_id,
            resolved_model=stt_physical,
            endpoint=req_endpoint,
            error="HTTP 502 (dictation_failed)",
        )
        return None, JSONResponse(
            status_code=502,
            content={
                "error": {
                    "message": f"Dictation pipeline failed: {exc}",
                    "type": "gateway_error",
                }
            },
        )
    finally:
        _decrement_active_call(agent, "stt", stt_physical, False)


@app.post("/v1/audio/dictations")
async def route_dictations(request: Request):
    """Unified dictation & transcript cleanup (CPU sherpa-onnx -> iGPU local-tiny)."""
    agent = extract_request_agent(request)
    model_default = resolve_service_alias("stt") or "stt"
    stt_physical = resolve_service_physical_model("stt")
    try:
        form = await request.form()
    except Exception as exc:
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "message": f"Invalid multipart form-data: {exc}",
                    "type": "invalid_request_error",
                }
            },
        )
    payload, err = await _execute_dictation_from_form(
        request,
        form,
        agent=agent,
        model_default=model_default,
    )
    if err is not None or payload is None:
        return err or JSONResponse(
            status_code=500,
            content={"error": {"message": "Dictation failed", "type": "server_error"}},
        )
    return JSONResponse(payload, headers={RESOLVED_MODEL_HEADER: stt_physical})


@app.post("/v1/audio/transcriptions")
async def route_stt(request: Request):
    config = resolve_config()
    inf_path = config.get("stt_api_path", "/v1/audio/transcriptions")
    agent = extract_request_agent(request)
    model = resolve_service_alias("stt") or "stt"
    stt_physical = resolve_service_physical_model("stt")
    body_bytes = b""
    form: Any = None
    cleanup_requested = False
    response_format = "json"
    try:
        body_bytes = await request.body()
        form = await request.form()
        model_form = form.get("model")
        if isinstance(model_form, str) and model_form.strip():
            model = model_form.strip()
        cleanup_raw = form.get("cleanup")
        if isinstance(cleanup_raw, str):
            cleanup_requested = cleanup_raw.strip().lower() in ("1", "true", "yes", "on")
        fmt_raw = form.get("response_format")
        if isinstance(fmt_raw, str) and fmt_raw.strip():
            response_format = fmt_raw.strip().lower()
    except Exception:
        pass

    stale_err = _reject_if_stale_model(model)
    if stale_err is not None:
        return stale_err

    if cleanup_requested and form is not None:
        payload, err = await _execute_dictation_from_form(
            request,
            form,
            agent=agent,
            model_default=model,
        )
        if err is not None or payload is None:
            return err or JSONResponse(
                status_code=500,
                content={
                    "error": {"message": "Transcription cleanup failed", "type": "server_error"}
                },
            )
        hdrs = {RESOLVED_MODEL_HEADER: stt_physical}
        if response_format == "text":
            return PlainTextResponse(str(payload.get("text") or ""), headers=hdrs)
        if response_format == "verbose_json":
            return JSONResponse(
                {**payload, "duration": payload.get("duration_s", 0.0)},
                headers=hdrs,
            )
        return JSONResponse(payload, headers=hdrs)

    return await proxy_request(
        f"{config['stt']}{inf_path}",
        request,
        content=body_bytes,
        service="stt",
        model=stt_physical,
        agent=agent,
        resolved_model=stt_physical,
    )


@app.websocket("/v1/realtime")
async def route_voice_realtime(websocket: WebSocket):
    """Loopback-only OpenAI-Realtime bidirectional voice WebSocket (/v1/realtime)."""
    config = resolve_config()
    voice_cfg = resolve_voice_config()
    rt_cfg = voice_cfg.get("realtime") or {}
    inf_path = config.get("stt_api_path", "/v1/audio/transcriptions")

    rt_voice_config = RealtimeVoiceConfig(
        stt_url=f"{config['stt']}{inf_path}",
        chat_url=f"{config['chat']}/v1/chat/completions",
        tts_url=f"{config['tts']}/v1/audio/speech",
        chat_model=resolve_service_physical_model("chat"),
        stt_model=resolve_service_physical_model("stt"),
        tts_model=resolve_service_physical_model("tts"),
        default_voice=str(voice_cfg.get("en_voice") or "af_heart"),
        en_voice=str(voice_cfg.get("en_voice") or "af_heart"),
        de_voice=str(voice_cfg.get("de_voice") or "df_victoria"),
        default_language="auto",
        vad_model_path=str(rt_cfg.get("vad_model_path") or DEFAULT_VAD_MODEL_PATH),
        vad_threshold=float(rt_cfg.get("vad_threshold") or DEFAULT_VAD_THRESHOLD),
        silence_ms=int(rt_cfg.get("silence_ms") or DEFAULT_SILENCE_MS),
        sample_rate_in=int(rt_cfg.get("sample_rate_in") or DEFAULT_SAMPLE_RATE_IN),
        sample_rate_out=int(rt_cfg.get("sample_rate_out") or DEFAULT_SAMPLE_RATE_OUT),
        client_id="voice-realtime",
    )
    await handle_realtime_websocket(websocket, rt_voice_config, http_client=client)


@app.post("/v1/audio/speech")
async def route_tts(request: Request):
    config = resolve_config()
    voice_cfg = resolve_voice_config()
    default_model = resolve_service_alias("tts") or "tts"
    tts_physical = resolve_service_physical_model("tts")
    model = default_model
    body = await request.body()
    data: dict[str, Any] | None = None
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            data = parsed
            model = str(data.get("model") or default_model)
    except Exception:
        pass

    stale_err = _reject_if_stale_model(model)
    if stale_err is not None:
        return stale_err

    agent = extract_request_agent(request, data)
    if not get_enabled_services().get("tts", True):
        return JSONResponse(
            status_code=503,
            content={
                "error": {
                    "message": "Backend service 'tts' is disabled in router configuration",
                    "type": "service_unavailable",
                }
            },
            headers={"Retry-After": "5"},
        )

    if data is None:
        return await proxy_request(
            f"{config['tts']}/v1/audio/speech",
            request,
            content=body,
            service="tts",
            model=tts_physical,
            agent=agent,
            resolved_model=tts_physical,
        )

    raw_fmt = data.get("response_format")
    target_fmt = (str(raw_fmt).strip().lower() if raw_fmt is not None else "wav") or "wav"
    supported = {
        str(f).strip().lower()
        for f in (voice_cfg.get("supported_formats") or ["wav", "mp3", "opus"])
    }
    if target_fmt not in supported or target_fmt not in SPEECH_FORMAT_MEDIA_TYPES:
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "message": (
                        f"Unsupported response_format {target_fmt!r}; "
                        f"supported formats: {sorted(supported)}"
                    ),
                    "type": "invalid_request_error",
                }
            },
        )

    resolved_voice, _lang = resolve_speech_voice(data, voice_cfg)
    data["voice"] = resolved_voice
    if _is_service_alias_or_thinking("tts", model):
        data["model"] = tts_physical

    if LROUT_MOCK_BACKENDS:
        data["response_format"] = target_fmt
        mock_body = json.dumps(data).encode("utf-8")
        return await proxy_request(
            f"{config['tts']}/v1/audio/speech",
            request,
            content=mock_body,
            service="tts",
            model=tts_physical,
            agent=agent,
            resolved_model=tts_physical,
        )

    if "tts" not in available_services:
        print(
            "[ROUTER] Backend 'tts' not yet available — returning 503 (Retry-After: 5s)",
            file=sys.stderr,
        )
        return JSONResponse(
            status_code=503,
            content={
                "error": {
                    "message": "Backend service 'tts' is not available yet — retry shortly",
                    "type": "service_unavailable",
                }
            },
            headers={"Retry-After": "5"},
        )

    # Always ask backend TTS for WAV when transcoding to mp3/opus so both
    # WAV-only engines (pocket-tts-cpp) and multi-format engines behave identically.
    forward_payload = dict(data)
    forward_payload["response_format"] = "wav"
    forward_body = json.dumps(forward_payload).encode("utf-8")
    target_url = f"{config['tts']}/v1/audio/speech"

    req_call_id, req_parent_call_id = extract_request_call_ids(request)
    req_endpoint = request.url.path
    start_time = time.perf_counter()
    _increment_active_call(agent, "tts", tts_physical, False)
    try:
        read_timeout_val = resolve_service_timeout("tts")
        connect_timeout_val = resolve_connect_timeout()
        req_timeout = httpx.Timeout(
            timeout=read_timeout_val,
            connect=connect_timeout_val,
            read=read_timeout_val,
            write=60.0,
            pool=10.0,
        )
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in ("host", "content-length", "accept-encoding")
        }
        headers["content-type"] = "application/json"
        resp = await client.post(
            target_url,
            headers=headers,
            content=forward_body,
            params=request.query_params,
            timeout=req_timeout,
        )
        if resp.status_code >= 400:
            elapsed = time.perf_counter() - start_time
            await process_response_usage(
                agent=agent,
                service="tts",
                model=tts_physical,
                is_sse=False,
                response_body=resp.content,
                request_body=forward_body,
                is_streaming=False,
                status_code=resp.status_code,
                duration=elapsed,
                call_id=req_call_id,
                parent_call_id=req_parent_call_id,
                resolved_model=tts_physical,
                endpoint=req_endpoint,
            )
            return Response(
                content=resp.content,
                status_code=resp.status_code,
                media_type=resp.headers.get("content-type"),
                headers={RESOLVED_MODEL_HEADER: tts_physical},
            )

        out_bytes, out_media = await transcode_wav_audio(resp.content, target_fmt)
        elapsed = time.perf_counter() - start_time
        await process_response_usage(
            agent=agent,
            service="tts",
            model=tts_physical,
            is_sse=False,
            response_body=out_bytes,
            request_body=forward_body,
            is_streaming=False,
            status_code=resp.status_code,
            duration=elapsed,
            call_id=req_call_id,
            parent_call_id=req_parent_call_id,
            resolved_model=tts_physical,
            endpoint=req_endpoint,
        )
        return Response(
            content=out_bytes,
            status_code=resp.status_code,
            media_type=out_media,
            headers={RESOLVED_MODEL_HEADER: tts_physical},
        )
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        _mark_backend_connect_error("tts")
        elapsed = time.perf_counter() - start_time
        await process_response_usage(
            agent=agent,
            service="tts",
            model=tts_physical,
            is_sse=False,
            response_body=b"",
            request_body=forward_body,
            is_streaming=False,
            status_code=502,
            duration=elapsed,
            call_id=req_call_id,
            parent_call_id=req_parent_call_id,
            resolved_model=tts_physical,
            endpoint=req_endpoint,
            error="HTTP 502 (backend_unreachable)",
        )
        return JSONResponse(
            status_code=502,
            content={
                "error": {
                    "message": f"Local service backend ({target_url}) is currently offline or unreachable. {exc}",
                    "type": "gateway_error",
                    "code": 502,
                }
            },
        )
    except Exception as exc:
        elapsed = time.perf_counter() - start_time
        await process_response_usage(
            agent=agent,
            service="tts",
            model=tts_physical,
            is_sse=False,
            response_body=b"",
            request_body=forward_body,
            is_streaming=False,
            status_code=502,
            duration=elapsed,
            call_id=req_call_id,
            parent_call_id=req_parent_call_id,
            resolved_model=tts_physical,
            endpoint=req_endpoint,
            error="HTTP 502 (tts_error)",
        )
        return JSONResponse(
            status_code=502,
            content={
                "error": {
                    "message": f"TTS synthesis/transcoding error: {exc}",
                    "type": "tts_error",
                }
            },
        )
    finally:
        _decrement_active_call(agent, "tts", tts_physical, False)


@app.get("/v1/audio/voices")
async def route_voices(request: Request):
    config = resolve_config()
    tts_physical = resolve_service_physical_model("tts")
    agent = extract_request_agent(request)
    return await proxy_request(
        f"{config['tts']}/v1/audio/voices",
        request,
        service="tts",
        model=tts_physical,
        agent=agent,
        resolved_model=tts_physical,
    )


@app.post("/v1/audio/voices/combine")
async def route_voices_combine(request: Request):
    config = resolve_config()
    body = await request.body()
    tts_physical = resolve_service_physical_model("tts")
    agent = extract_request_agent(request)
    return await proxy_request(
        f"{config['tts']}/v1/audio/voices/combine",
        request,
        content=body,
        service="tts",
        model=tts_physical,
        agent=agent,
        resolved_model=tts_physical,
    )


@app.post("/v1/images/generations")
async def route_image(request: Request):
    config = resolve_config()
    default_alias = resolve_service_alias("image") or "image"
    resolved_physical = resolve_service_physical_model("image")
    model = default_alias
    body = None
    data: dict[str, Any] | None = None
    try:
        body = await request.body()
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            data = parsed
            model = str(data.get("model") or default_alias)
            stale_err = _reject_if_stale_model(model)
            if stale_err is not None:
                return stale_err
            if _is_service_alias_or_thinking("image", model):
                data["model"] = resolved_physical
                body = json.dumps(data).encode("utf-8")
    except Exception:
        pass
    agent = extract_request_agent(request, data)
    return await proxy_request(
        f"{config['image']}/v1/images/generations",
        request,
        content=body,
        service="image",
        model=resolved_physical,
        agent=agent,
        resolved_model=resolved_physical,
    )


@app.post("/v1/completions")
@app.post("/completion")
async def route_completions(request: Request):
    """Routes completions / completion requests to the chat, tiny, or fim service."""
    config = resolve_config()
    path = request.url.path
    chat_alias = resolve_service_alias("chat") or "chat"
    model = chat_alias
    target_svc = "chat"
    body = None
    data: dict[str, Any] | None = None
    try:
        body = await request.body()
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            data = parsed
            model = str(data.get("model") or chat_alias)
            stale_err = _reject_if_stale_model(model)
            if stale_err is not None:
                return stale_err
            resolved_svc, _ = resolve_target_service_and_model(model)
            target_svc = resolved_svc if resolved_svc in ("chat", "tiny", "fim") else "chat"
            if target_svc in ("tiny", "fim") and not get_enabled_services().get(target_svc, False):
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": {
                            "message": f"Backend service '{target_svc}' is disabled in router configuration",
                            "type": "service_unavailable",
                        }
                    },
                    headers={"Retry-After": "5"},
                )
            if _is_service_alias_or_thinking(target_svc, model):
                data["model"] = resolve_service_physical_model(target_svc)
                body = json.dumps(data).encode("utf-8")
    except Exception:
        pass
    resolved_physical = resolve_service_physical_model(target_svc)
    agent = extract_request_agent(request, data)
    return await proxy_request(
        f"{config[target_svc]}{path}",
        request,
        content=body,
        service=target_svc,
        model=resolved_physical,
        agent=agent,
        resolved_model=resolved_physical,
    )


@app.post("/infill")
async def route_infill(request: Request):
    """Routes llama.cpp native /infill FIM requests to the fim service."""
    config = resolve_config()
    if not get_enabled_services().get("fim", False):
        return JSONResponse(
            status_code=503,
            content={
                "error": {
                    "message": "Backend service 'fim' is disabled in router configuration",
                    "type": "service_unavailable",
                }
            },
            headers={"Retry-After": "5"},
        )
    fim_alias = resolve_service_alias("fim") or "fim"
    resolved_physical = resolve_service_physical_model("fim")
    model = fim_alias
    body = None
    data: dict[str, Any] | None = None
    try:
        body = await request.body()
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            data = parsed
            model = str(data.get("model") or fim_alias)
            stale_err = _reject_if_stale_model(model)
            if stale_err is not None:
                return stale_err
            if _is_service_alias_or_thinking("fim", model):
                data["model"] = resolved_physical
                body = json.dumps(data).encode("utf-8")
    except Exception:
        pass
    agent = extract_request_agent(request, data)
    return await proxy_request(
        f"{config['fim']}/infill",
        request,
        content=body,
        service="fim",
        model=resolved_physical,
        agent=agent,
        resolved_model=resolved_physical,
    )


@app.post("/embedding")
async def route_native_embedding(request: Request):
    """Routes native llama.cpp /embedding requests to the embedding service."""
    config = resolve_config()
    agent = extract_request_agent(request)
    resolved_physical = resolve_service_physical_model("embedding")
    body = None
    try:
        body = await request.body()
    except Exception:
        pass
    return await proxy_request(
        f"{config['embedding']}/embedding",
        request,
        content=body,
        service="embedding",
        model=resolved_physical,
        agent=agent,
        resolved_model=resolved_physical,
    )


@app.get("/props")
@app.get("/v1/props")
async def route_props(request: Request):
    """Routes properties query to the chat service as default fallback."""
    config = resolve_config()
    agent = extract_request_agent(request)
    path = request.url.path
    return await proxy_request(
        f"{config['chat']}{path}",
        request,
        service="chat",
        model="props",
        agent=agent,
        track_usage=False,
        resolved_model=resolve_service_physical_model("chat"),
    )


@app.get("/v1/status")
@app.get("/status")
async def route_status(request: Request):
    """Pass the engine's /v1/status through (slots, concurrency, cache) so tooling
    that measures the service — e.g. strata_bench.py — can go through the router
    and still see engine state. Same shape as route_props: chat service only."""
    config = resolve_config()
    agent = extract_request_agent(request)
    return await proxy_request(
        f"{config['chat']}/v1/status",
        request,
        service="chat",
        model="status",
        agent=agent,
        track_usage=False,
        resolved_model=resolve_service_physical_model("chat"),
    )


@app.post("/tokenize")
@app.post("/v1/tokenize")
async def route_tokenize(request: Request):
    """Routes tokenization requests to the matching model service backend."""
    body_bytes = await request.body()
    data: dict[str, Any] | None = None
    try:
        parsed = json.loads(body_bytes)
        if isinstance(parsed, dict):
            data = parsed
    except Exception:
        pass

    agent = extract_request_agent(request, data)
    raw_model = data.get("model") if isinstance(data, dict) else None
    model_name = raw_model.strip() if isinstance(raw_model, str) else ""
    stale_err = _reject_if_stale_model(model_name)
    if stale_err is not None:
        return stale_err

    config = resolve_config()
    target_svc, _resolved_model = resolve_target_service_and_model(model_name)
    resolved_physical = resolve_service_physical_model(target_svc)
    target_url = config.get(target_svc, config["chat"])

    path = request.url.path
    return await proxy_request(
        f"{target_url}{path}",
        request,
        content=body_bytes,
        service=target_svc,
        model=resolved_physical,
        agent=agent,
        resolved_model=resolved_physical,
    )


@app.post("/detokenize")
@app.post("/v1/detokenize")
async def route_detokenize(request: Request):
    """Routes detokenization requests to the matching model service backend."""
    body_bytes = await request.body()
    data: dict[str, Any] | None = None
    try:
        parsed = json.loads(body_bytes)
        if isinstance(parsed, dict):
            data = parsed
    except Exception:
        pass

    agent = extract_request_agent(request, data)
    raw_model = data.get("model") if isinstance(data, dict) else None
    model_name = raw_model.strip() if isinstance(raw_model, str) else ""
    stale_err = _reject_if_stale_model(model_name)
    if stale_err is not None:
        return stale_err

    config = resolve_config()
    target_svc, _resolved_model = resolve_target_service_and_model(model_name)
    resolved_physical = resolve_service_physical_model(target_svc)
    target_url = config.get(target_svc, config["chat"])

    path = request.url.path
    return await proxy_request(
        f"{target_url}{path}",
        request,
        content=body_bytes,
        service=target_svc,
        model=resolved_physical,
        agent=agent,
        resolved_model=resolved_physical,
    )


@app.get("/health")
@app.get("/healthz")
async def route_health():
    """Aggregates router status and connection health checks to registered backends."""
    config = resolve_config()
    enabled_map = get_enabled_services()
    configured = _configured_backends()
    res: dict[str, Any] = {"status": "ok", "backends": {}, "backend_details": {}}

    for key in configured:
        url = config.get(key, "")
        enabled = bool(enabled_map.get(key, True))
        alias = resolve_service_alias(key)
        physical_model = resolve_service_physical_model(key)
        match = re.search(r"//([^/:]+):(\d+)", url)
        host = match.group(1) if match else str(configured[key].get("host", "127.0.0.1"))
        port = int(match.group(2)) if match else int(configured[key].get("port", 0))
        if not enabled:
            state = "disabled"
            online = False
        elif port > 0:
            try:
                _reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(host, port), timeout=0.5
                )
                writer.close()
                await writer.wait_closed()
                state = "online"
                online = True
            except Exception:
                state = "offline"
                online = False
        else:
            state = "unknown"
            online = False
        res["backends"][key] = state
        res["backend_details"][key] = {
            "role": key,
            "host": host,
            "port": port,
            "enabled": enabled,
            "online": online,
            "status": state,
            "alias": alias,
            "physical_model": physical_model,
        }

    status = get_service_status()
    if status["degraded"]:
        res["status"] = "degraded"
    res["services"] = status
    return res


@app.get("/v1/models")
async def route_models():
    """Returns the cached model inventory built on startup."""
    return {"object": "list", "data": model_inventory_list}


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "HEAD", "PATCH"])
async def route_catchall(path: str, request: Request):
    """Graceful handler for unmapped routes."""
    print(f"Error: Route not found: {request.method} /{path}", file=sys.stderr)
    return JSONResponse(
        status_code=404,
        content={
            "error": {
                "message": f"Combined endpoint proxy path '/{path}' not found.",
                "type": "invalid_request_error",
                "code": 404,
            }
        },
    )


if __name__ == "__main__":
    import uvicorn

    yaml_listen = load_router_config().get("listen")
    listen_cfg = yaml_listen if isinstance(yaml_listen, dict) else {}
    default_listen = urlparse(DEFAULT_ROUTER_BASE_URL)
    host = os.environ.get("LROUT_HOST") or str(
        listen_cfg.get("host") or default_listen.hostname or "127.0.0.1"
    )
    port = int(os.environ.get("LROUT_PORT") or listen_cfg.get("port") or default_listen.port or 0)
    eff_log_level = resolve_router_log_level()
    logging.basicConfig(
        level=getattr(logging, eff_log_level.upper(), logging.INFO),
        format="%(levelname)s %(name)s: %(message)s",
    )
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level=eff_log_level,
        access_log=(eff_log_level == "debug"),
        timeout_graceful_shutdown=5,
    )
