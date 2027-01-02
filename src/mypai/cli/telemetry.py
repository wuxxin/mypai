"""Fail-open asynchronous turn telemetry emitter for MyPAI CLI wrappers.

Mints RFC 9562 ``CL-<uuidv7>`` call IDs, links nested invocations via
``MYPAI_PARENT_CALL_ID``, and posts non-blocking ``start`` / ``finish``
UPSERTs to ``POST /v1/telemetry/turns`` on ``mypai-gateway``.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.request
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any, Literal

from mypai.defaults import resolve_gateway_url
from mypai.http_clients import sanitize_call_id
from mypai.ids import new_call_id

CALL_ID_ENV = "MYPAI_CALL_ID"
PARENT_CALL_ID_ENV = "MYPAI_PARENT_CALL_ID"
CALLER_SOURCE_ENV = "MYPAI_CALLER_SOURCE"
CALL_SOURCE_ENV = "MYPAI_CALL_SOURCE"
CALLER_TYPE_ENV = "MYPAI_CALLER_TYPE"
CALL_TITLE_ENV = "MYPAI_CALL_TITLE"
LIFEOS_HOOK_NAME_ENV = "LIFEOS_HOOK_NAME"
ROUTER_CLIENT_ID_ENV = "MYPAI_ROUTER_CLIENT_ID"
MAX_OUTPUT_TOKENS_ENV = "MYPAI_MAX_OUTPUT_TOKENS"
TELEMETRY_DISABLE_ENV = "MYPAI_TELEMETRY_DISABLE"
_TRUTHY_DISABLE_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_HOOK_SUFFIX_RE = re.compile(r"(?:\.hook)?\.(?:ts|tsx|js|mjs|cjs|sh|py)$", re.IGNORECASE)
_VALID_CALLER_TYPES: frozenset[str] = frozenset(
    {"hook", "workflow", "interactive-terminal", "headless-harness", "interactive-gui", "session"}
)

DEFAULT_TELEMETRY_TIMEOUT_SECONDS = 0.8
MAX_TELEMETRY_TIMEOUT_SECONDS = 1.0
DEFAULT_FINISH_JOIN_SECONDS = 0.25
DEFAULT_LIVE_THROTTLE_SECONDS = 0.5
DEFAULT_DB_HEARTBEAT_SECONDS = 15.0

TelemetryStatus = Literal["running", "done", "error", "cancelled"]
TelemetryLane = Literal["local", "cloud"]

PostFn = Callable[[str, dict[str, Any], str, float], None]


def _iso_utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def is_telemetry_disabled(environ: Mapping[str, str] | None = None) -> bool:
    """Return True when ``MYPAI_TELEMETRY_DISABLE`` is set to a truthy value."""
    env = os.environ if environ is None else environ
    return (env.get(TELEMETRY_DISABLE_ENV) or "").strip().lower() in _TRUTHY_DISABLE_VALUES


def normalize_hook_name(raw: str | None) -> str | None:
    """Normalize a LifeOS hook filename/label to a safe ASCII stem (e.g. ``PromptProcessing``)."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    leaf = cleaned.rsplit("/", 1)[-1].strip()
    stem = _HOOK_SUFFIX_RE.sub("", leaf).strip()
    safe = re.sub(r"[^A-Za-z0-9._:-]+", "-", stem).strip("-")
    return safe[:96] or None


def resolve_caller_type(
    *,
    explicit: str | None = None,
    environ: Mapping[str, str] | None = None,
    allow_gui: bool = False,
    stdin_is_tty: bool | None = None,
) -> str:
    """Resolve explicit telemetry ``caller_type`` without inheriting leaked ``interactive-gui``.

    Precedence:
    1. Valid explicit *explicit* value (rejecting ``interactive-gui`` when ``allow_gui=False``)
    2. ``"hook"`` when ``LIFEOS_HOOK_NAME`` is set
    3. ``"workflow"`` when ``DAG_RUN_ID`` is set
    4. Non-leaked ``MYPAI_CALLER_TYPE`` (``hook`` / ``workflow`` / ``session``; ``interactive-gui``
       only when ``allow_gui=True``)
    5. ``"interactive-terminal"`` when stdin is a TTY (and not hook/workflow)
    6. ``"headless-harness"``
    """
    env = os.environ if environ is None else environ
    if explicit:
        cleaned = explicit.strip()
        if cleaned in _VALID_CALLER_TYPES and (allow_gui or cleaned != "interactive-gui"):
            return cleaned

    if normalize_hook_name(env.get(LIFEOS_HOOK_NAME_ENV)):
        return "hook"
    if (env.get("DAG_RUN_ID") or "").strip():
        return "workflow"

    env_ctype = (env.get(CALLER_TYPE_ENV) or "").strip()
    if env_ctype in ("hook", "workflow", "session"):
        return env_ctype
    if allow_gui and env_ctype == "interactive-gui":
        return "interactive-gui"

    try:
        is_tty = sys.stdin.isatty() if stdin_is_tty is None else stdin_is_tty
    except Exception:
        is_tty = False
    return "interactive-terminal" if is_tty else "headless-harness"


def mint_call_id(explicit: str | None = None) -> str:
    """Return a sanitized explicit call ID or mint a new RFC 9562 ``CL-<uuidv7>`` ID."""
    return sanitize_call_id(explicit) or new_call_id()


def resolve_parent_call_id(
    explicit: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve ASCII-sanitized parent call ID from explicit CLI flag or ``$MYPAI_PARENT_CALL_ID``."""
    cleaned = sanitize_call_id(explicit)
    if cleaned:
        return cleaned
    env = os.environ if environ is None else environ
    return sanitize_call_id(env.get(PARENT_CALL_ID_ENV))


def resolve_telemetry_source(
    explicit: str | None = None,
    *,
    runner: str,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve provenance source, normalizing hook invocations to ``hook:<HookName>``."""
    env = os.environ if environ is None else environ
    hook_label = normalize_hook_name(env.get(LIFEOS_HOOK_NAME_ENV))
    cleaned = (explicit or "").strip()
    if cleaned:
        if cleaned.lower().startswith("hook:"):
            norm = normalize_hook_name(cleaned[5:])
            return f"hook:{norm or 'hook'}"
        return cleaned
    if hook_label:
        return f"hook:{hook_label}"
    for key in (CALL_SOURCE_ENV, CALLER_SOURCE_ENV):
        from_env = (env.get(key) or "").strip()
        if from_env:
            if from_env.lower().startswith("hook:"):
                norm = normalize_hook_name(from_env[5:])
                return f"hook:{norm or 'hook'}"
            return from_env
    return f"{os.getpid()}/{runner}"


def build_telemetry_child_env(
    call_id: str,
    base_env: Mapping[str, str] | None = None,
    *,
    export_call_id: bool = False,
    scrub_gui_caller_type: bool = True,
) -> dict[str, str]:
    """Return a child environment dict exporting ``MYPAI_PARENT_CALL_ID=<call_id>``."""
    env = dict(os.environ if base_env is None else base_env)
    clean_id = sanitize_call_id(call_id)
    if clean_id:
        if export_call_id:
            env[CALL_ID_ENV] = clean_id
        env[PARENT_CALL_ID_ENV] = clean_id
    if scrub_gui_caller_type and (env.get(CALLER_TYPE_ENV) or "").strip() == "interactive-gui":
        env.pop(CALLER_TYPE_ENV, None)
    return env


def propagate_call_env(
    env: dict[str, str],
    *,
    call_id: str | None = None,
    parent_call_id: str | None = None,
    scrub_gui_caller_type: bool = False,
) -> str:
    """Ensure ``env`` carries a valid ``CL-`` ``MYPAI_CALL_ID`` and ``MYPAI_PARENT_CALL_ID``."""
    clean_call_id = mint_call_id(call_id or env.get(CALL_ID_ENV))
    env[CALL_ID_ENV] = clean_call_id
    explicit_parent = sanitize_call_id(parent_call_id)
    if explicit_parent:
        env[PARENT_CALL_ID_ENV] = explicit_parent
    elif not sanitize_call_id(env.get(PARENT_CALL_ID_ENV)):
        env[PARENT_CALL_ID_ENV] = clean_call_id
    if scrub_gui_caller_type and (env.get(CALLER_TYPE_ENV) or "").strip() == "interactive-gui":
        env.pop(CALLER_TYPE_ENV, None)
    return clean_call_id


def _default_post_turn(url: str, payload: dict[str, Any], token: str, timeout: float) -> None:
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        resp.read()


class TurnTelemetry:
    """Fail-open, daemon-threaded start/finish turn telemetry emitter."""

    def __init__(
        self,
        *,
        runner: str,
        lane: TelemetryLane,
        source: str | None = None,
        parent_call_id: str | None = None,
        caller_type: str | None = None,
        allow_gui_caller_type: bool = False,
        client_id: str | None = None,
        model: str | None = None,
        session_id: str | None = None,
        title: str | None = None,
        harness_call: str | None = None,
        session_size_bytes: int | None = None,
        cost_usd: float | None = None,
        resolved_model: str | None = None,
        metadata: dict[str, Any] | None = None,
        call_id: str | None = None,
        gateway_url: str | None = None,
        gateway_token: str | None = None,
        timeout_seconds: float = DEFAULT_TELEMETRY_TIMEOUT_SECONDS,
        environ: Mapping[str, str] | None = None,
        post_fn: PostFn | None = None,
    ) -> None:
        env = os.environ if environ is None else environ
        self.call_id: str = mint_call_id(call_id)
        self.parent_call_id: str | None = resolve_parent_call_id(parent_call_id, environ=env)
        self.source: str = resolve_telemetry_source(source, runner=runner, environ=env)
        self.caller_type: str | None = resolve_caller_type(
            explicit=caller_type,
            environ=env,
            allow_gui=allow_gui_caller_type,
        )
        raw_client_id = (client_id or env.get(ROUTER_CLIENT_ID_ENV) or "").strip()
        self.client_id: str | None = raw_client_id or None
        self.lane: TelemetryLane = lane
        self.runner: str = runner
        self.model: str | None = (model or "").strip() or None
        raw_dag = (env.get("DAG_NAME") or "").strip()
        raw_run = (env.get("DAG_RUN_ID") or "").strip()
        self.dag_name: str | None = raw_dag or None
        self.run_id: str | None = raw_run or None
        raw_sid = (session_id or env.get("MYPAI_SESSION_ID") or "").strip()
        if not raw_sid and raw_dag and raw_run:
            raw_sid = f"dagu:{raw_dag}:{raw_run}"
        self.session_id: str | None = raw_sid or None
        self.title: str | None = (title or env.get("MYPAI_SESSION_TITLE") or "").strip() or None
        self.harness_call: str | None = harness_call
        self.session_size_bytes: int | None = session_size_bytes
        self.cost_usd: float | None = cost_usd
        self.resolved_model: str | None = resolved_model
        self.metadata: dict[str, Any] = dict(metadata) if metadata else {}

        raw_url = resolve_gateway_url(gateway_url, env=env)
        self._endpoint: str = f"{raw_url}/v1/telemetry/turns"
        self._live_endpoint: str = f"{raw_url}/v1/telemetry/turns/{self.call_id}/live"
        if gateway_token is not None:
            self._token: str = gateway_token.strip()
        else:
            self._token = (env.get("MYPAI_GATEWAY_TOKEN") or "").strip()
        self._timeout: float = min(max(0.05, float(timeout_seconds)), MAX_TELEMETRY_TIMEOUT_SECONDS)
        self._post_fn: PostFn = post_fn or _default_post_turn
        self._disabled: bool = is_telemetry_disabled(env)

        self.started_at: str = _iso_utc_now()
        self._started_monotonic: float = time.monotonic()
        self._last_live_push_mono: float = 0.0
        self._last_db_push_mono: float = 0.0
        self._threads: list[threading.Thread] = []

    def child_env(
        self,
        base_env: Mapping[str, str] | None = None,
        *,
        export_call_id: bool = False,
    ) -> dict[str, str]:
        """Return a copy of *base_env* with ``MYPAI_PARENT_CALL_ID`` set to this call's ID."""
        return build_telemetry_child_env(
            self.call_id, base_env=base_env, export_call_id=export_call_id
        )

    def apply_child_env(
        self,
        env: dict[str, str],
        *,
        scrub_gui_caller_type: bool = True,
    ) -> None:
        """Mutate *env* in place to export this call's ``MYPAI_CALL_ID`` and ``MYPAI_PARENT_CALL_ID``."""
        env[CALL_ID_ENV] = self.call_id
        env[PARENT_CALL_ID_ENV] = self.call_id
        if scrub_gui_caller_type and (env.get(CALLER_TYPE_ENV) or "").strip() == "interactive-gui":
            env.pop(CALLER_TYPE_ENV, None)

    def _build_payload(
        self,
        *,
        status: TelemetryStatus,
        input_tokens: int | None = None,
        cached_input_tokens: int | None = None,
        output_tokens: int | None = None,
        duration_ms: int | None = None,
        error_summary: str | None = None,
        finished_at: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "call_id": self.call_id,
            "parent_call_id": self.parent_call_id,
            "source": self.source,
            "caller_type": self.caller_type,
            "client_id": self.client_id,
            "lane": self.lane,
            "runner": self.runner,
            "model": self.model,
            "session_id": self.session_id,
            "status": status,
            "input_tokens": input_tokens,
            "cached_input_tokens": cached_input_tokens,
            "output_tokens": output_tokens,
            "duration_ms": duration_ms,
            "error_summary": error_summary,
            "metadata": dict(self.metadata),
            "started_at": self.started_at,
            "finished_at": finished_at,
        }
        if self.title is not None:
            payload["title"] = self.title
        if self.harness_call is not None:
            payload["harness_call"] = self.harness_call
        if self.session_size_bytes is not None:
            payload["session_size_bytes"] = self.session_size_bytes
        if self.cost_usd is not None:
            payload["cost_usd"] = self.cost_usd
        if self.resolved_model is not None:
            payload["resolved_model"] = self.resolved_model
        return payload

    def _dispatch(
        self,
        payload: dict[str, Any],
        *,
        endpoint: str | None = None,
    ) -> threading.Thread | None:
        if self._disabled or not self._token:
            return None
        target_endpoint = endpoint or self._endpoint

        def _send() -> None:
            try:
                self._post_fn(target_endpoint, payload, self._token, self._timeout)
            except Exception:
                pass

        thread = threading.Thread(
            target=_send,
            name=f"mypai-telemetry-{self.call_id[-6:]}",
            daemon=True,
        )
        self._threads.append(thread)
        thread.start()
        return thread

    def start(self) -> dict[str, Any]:
        """Emit an asynchronous ``status="running"`` telemetry row (never blocks or raises)."""
        self.started_at = _iso_utc_now()
        self._started_monotonic = time.monotonic()
        self._last_db_push_mono = self._started_monotonic
        payload = self._build_payload(status="running")
        if self._disabled:
            return payload
        self._dispatch(payload)
        return payload

    def push_live(
        self,
        *,
        model: str | None = None,
        resolved_model: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        thinking: str | None = None,
        text_preview: str | None = None,
        input_tokens: int | None = None,
        cached_input_tokens: int | None = None,
        output_tokens: int | None = None,
        status: TelemetryStatus = "running",
        error_summary: str | None = None,
        duration_ms: int | None = None,
        force: bool = False,
        min_interval_seconds: float = DEFAULT_LIVE_THROTTLE_SECONDS,
    ) -> dict[str, Any] | None:
        """Push a throttled RAM-only live trace snapshot to ``POST /v1/telemetry/turns/{call_id}/live``."""
        now_mono = time.monotonic()
        if (
            not force
            and self._last_live_push_mono > 0.0
            and (now_mono - self._last_live_push_mono) < max(0.0, float(min_interval_seconds))
        ):
            return None
        self._last_live_push_mono = now_mono

        if model and model.strip():
            self.model = model.strip()
        if resolved_model and resolved_model.strip():
            self.resolved_model = resolved_model.strip()

        elapsed_ms = (
            max(0, int(duration_ms))
            if duration_ms is not None
            else max(0, int(round((now_mono - self._started_monotonic) * 1000.0)))
        )
        payload: dict[str, Any] = {
            "call_id": self.call_id,
            "parent_call_id": self.parent_call_id,
            "source": self.source,
            "actor": self.source,
            "caller_type": self.caller_type,
            "lane": self.lane,
            "runner": self.runner,
            "model": self.model,
            "resolved_model": self.resolved_model or self.model,
            "session_id": self.session_id,
            "dag_name": self.dag_name,
            "run_id": self.run_id,
            "title": self.title,
            "harness_call": self.harness_call,
            "status": status,
            "duration_ms": elapsed_ms,
            "started_at": self.started_at,
        }
        if tools is not None:
            payload["tools"] = tools[-50:]
        if thinking is not None:
            payload["thinking"] = thinking[-8192:]
        if text_preview is not None:
            payload["text_preview"] = text_preview[-4096:]
        if input_tokens is not None or cached_input_tokens is not None or output_tokens is not None:
            inp = max(0, int(input_tokens or 0))
            cached = max(0, int(cached_input_tokens or 0))
            out = max(0, int(output_tokens or 0))
            payload["tokens"] = {
                "input": inp,
                "cached_input": cached,
                "output": out,
                "total": inp + out,
            }
        if error_summary and error_summary.strip():
            payload["error_summary"] = error_summary.strip()[:500]
        if self._disabled:
            return payload
        self._dispatch(payload, endpoint=self._live_endpoint)
        return payload

    def update(
        self,
        *,
        model: str | None = None,
        resolved_model: str | None = None,
        session_id: str | None = None,
        input_tokens: int | None = None,
        cached_input_tokens: int | None = None,
        output_tokens: int | None = None,
        duration_ms: int | None = None,
        metadata: dict[str, Any] | None = None,
        min_db_interval_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Emit an asynchronous in-flight ``status="running"`` progress upsert (never blocks or raises)."""
        now_mono = time.monotonic()
        if model and model.strip():
            self.model = model.strip()
        if resolved_model and resolved_model.strip():
            self.resolved_model = resolved_model.strip()
        if session_id and session_id.strip():
            self.session_id = session_id.strip()
        if metadata:
            self.metadata.update(metadata)
        self.metadata["last_heartbeat_at"] = _iso_utc_now()
        elapsed_ms = (
            max(0, int(duration_ms))
            if duration_ms is not None
            else max(0, int(round((now_mono - self._started_monotonic) * 1000.0)))
        )
        payload = self._build_payload(
            status="running",
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            output_tokens=output_tokens,
            duration_ms=elapsed_ms,
        )
        if self._disabled:
            return payload
        if (
            min_db_interval_seconds is not None
            and self._last_db_push_mono > 0.0
            and (now_mono - self._last_db_push_mono) < max(0.0, float(min_db_interval_seconds))
        ):
            return payload
        self._last_db_push_mono = now_mono
        self._dispatch(payload)
        return payload

    def finish(
        self,
        *,
        status: Literal["done", "error", "cancelled"] = "done",
        model: str | None = None,
        session_id: str | None = None,
        input_tokens: int | None = None,
        cached_input_tokens: int | None = None,
        output_tokens: int | None = None,
        duration_ms: int | None = None,
        error_summary: str | None = None,
        metadata: dict[str, Any] | None = None,
        join_timeout: float = DEFAULT_FINISH_JOIN_SECONDS,
    ) -> dict[str, Any]:
        """Emit the terminal telemetry row and wait briefly for loopback flush."""
        if model and model.strip():
            self.model = model.strip()
        if session_id and session_id.strip():
            self.session_id = session_id.strip()
        if metadata:
            self.metadata.update(metadata)

        elapsed_ms = (
            max(0, int(duration_ms))
            if duration_ms is not None
            else max(0, int(round((time.monotonic() - self._started_monotonic) * 1000.0)))
        )
        clean_err = error_summary.strip()[:500] if error_summary and error_summary.strip() else None
        payload = self._build_payload(
            status=status,
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            output_tokens=output_tokens,
            duration_ms=elapsed_ms,
            error_summary=clean_err,
            finished_at=_iso_utc_now(),
        )
        if self._disabled:
            return payload
        thread = self._dispatch(payload)
        if thread is not None and join_timeout > 0:
            thread.join(timeout=min(join_timeout, MAX_TELEMETRY_TIMEOUT_SECONDS))
        return payload

    def flush(self, timeout: float = 0.5) -> None:
        """Wait up to *timeout* seconds for pending telemetry threads (mainly for tests)."""
        deadline = time.monotonic() + max(0.0, timeout)
        for thread in list(self._threads):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)


TelemetryReporter = TurnTelemetry
