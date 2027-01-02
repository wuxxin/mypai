"""Shared sandbox dispatch, caller telemetry, binary resolution, Dagu context, and NDJSON parsing for MyPAI CLIs."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NoReturn

from mypai.defaults import normalize_router_base_url

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_TIMEOUT = 124
EXIT_NOT_FOUND = 127

DEFAULT_PROBE_TIMEOUT_SECONDS = 15.0
DEFAULT_EPHEMERAL_MAX_OUTPUT_TOKENS = 8192

_AGY_DEFAULT_APP_DATA_DIR = "~/.gemini/antigravity"
_AGY_CLI_DEFAULT_APP_DATA_DIR = "~/.gemini/antigravity-cli"
_AGY_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_UNREPORTED_MODELS: frozenset[str] = frozenset(
    {"", "unknown", "none", "null", "n/a", "(unreported)"}
)
_SLUG_RE = re.compile(r"[^a-z0-9]+")

STOP_REASON_MAP: dict[str, str] = {
    "stop": "end_turn",
    "length": "max_tokens",
    "toolUse": "tool_use",
    "error": "error",
    "aborted": "aborted",
}


@dataclass
class TokenUsage:
    input_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class ParsedOmpResult:
    assistant_text: str
    model_name: str
    stop_reason: str
    found_assistant: bool
    error_message: str
    usage: TokenUsage


@dataclass(frozen=True)
class DaguCliContext:
    """Resolved Dagu workflow provenance metadata for ``--from-dagu`` principal CLIs."""

    dag_name: str
    run_id: str
    step_name: str
    source: str
    idempotency_key: str
    session_id: str
    session_title: str
    callback_url: str


def is_inside_sandbox(env: Mapping[str, str] | None = None) -> bool:
    """Return True when running inside a sandbox-ctl managed sandbox."""
    source = env if env is not None else os.environ
    return bool(source.get("SANDBOX_NAME") or source.get("SANDBOX"))


def find_real_binary(
    name: str,
    *,
    env_override: str | None = None,
    default_path: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Locate the real underlying binary (e.g. /usr/bin/omp or /usr/bin/agy), skipping ~/.local/bin wrappers."""
    source = env if env is not None else os.environ
    if env_override:
        override = (source.get(env_override) or "").strip()
        if override:
            cand = Path(override).expanduser()
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
            resolved = shutil.which(override, path=source.get("PATH"))
            if resolved:
                return resolved

    local_bin = (Path.home() / ".local" / "bin").resolve()
    raw_path = source.get("PATH", os.defpath)
    filtered_dirs: list[str] = []
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        try:
            if Path(entry).resolve() == local_bin:
                continue
        except OSError:
            pass
        filtered_dirs.append(entry)

    resolved = shutil.which(name, path=os.pathsep.join(filtered_dirs))
    if resolved:
        return resolved

    if default_path:
        cand = Path(default_path)
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)

    raise FileNotFoundError(f"Real binary '{name}' not found (checked {default_path or 'PATH'})")


def find_sandbox_ctl(env: Mapping[str, str] | None = None) -> str:
    """Locate the host sandbox-ctl binary."""
    source = env if env is not None else os.environ
    local_candidate = Path.home() / ".local" / "bin" / "sandbox-ctl"
    if local_candidate.is_file() and os.access(local_candidate, os.X_OK):
        return str(local_candidate)
    resolved = shutil.which("sandbox-ctl", path=source.get("PATH"))
    if resolved:
        return resolved
    raise FileNotFoundError("sandbox-ctl not found in ~/.local/bin or PATH")


def reexec_in_sandbox(
    *,
    sandbox_name: str,
    profile: str | None,
    command: str,
    argv: list[str],
    env: Mapping[str, str] | None = None,
) -> NoReturn:
    """Re-exec the current CLI inside the named sandbox via sandbox-ctl."""
    ctl = find_sandbox_ctl(env)
    cmd = [ctl, "run"]
    if profile:
        cmd.extend(["--profile", profile])
    cmd.extend([sandbox_name, command, *argv])
    os.execv(ctl, cmd)


def infer_caller_type(
    *,
    workflow: bool = False,
    headless: bool = False,
    stdin_is_tty: bool | None = None,
) -> str:
    """Determine canonical MYPAI_CALLER_TYPE (`workflow | interactive-terminal | headless-harness`)."""
    if workflow:
        return "workflow"
    if headless:
        return "headless-harness"
    is_tty = sys.stdin.isatty() if stdin_is_tty is None else stdin_is_tty
    return "interactive-terminal" if is_tty else "headless-harness"


def build_caller_env(
    *,
    harness: str,
    caller_type: str,
    llm: str,
    pid: int | None = None,
) -> dict[str, str]:
    """Return canonical MYPAI_CALLER_{SOURCE,TYPE,LLM} environment variables."""
    actual_pid = os.getpid() if pid is None else pid
    return {
        "MYPAI_CALLER_SOURCE": f"{actual_pid}/{harness}",
        "MYPAI_CALLER_TYPE": caller_type,
        "MYPAI_CALLER_LLM": llm,
    }


def extract_flag_value(args: Sequence[str], names: tuple[str, ...]) -> str | None:
    """Return the first non-empty value for any flag in *names* before ``--``."""
    i = 0
    n = len(args)
    while i < n:
        tok = args[i]
        if tok == "--":
            break
        for name in names:
            if tok == name and i + 1 < n:
                return args[i + 1].strip() or None
            if tok.startswith(f"{name}="):
                return tok.split("=", 1)[1].strip() or None
        i += 1
    return None


def parse_positive_float_flag(flag: str, raw: str) -> float:
    """Parse a strictly positive finite float CLI flag value."""
    try:
        val = float(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid {flag} {raw!r}: expected positive number") from exc
    if not (val > 0.0) or val == float("inf"):
        raise ValueError(f"{flag} must be > 0")
    return val


def parse_positive_int_flag(flag: str, raw: str) -> int:
    """Parse a strictly positive integer CLI flag value."""
    try:
        val = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid {flag} {raw!r}: expected positive integer") from exc
    if val <= 0:
        raise ValueError(f"{flag} must be > 0")
    return val


def normalize_json_schema_arg(raw: str) -> str:
    """Validate and normalize a ``--json-schema`` value (inline JSON object or schema file path)."""
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("--json-schema value must not be empty")
    if cleaned.startswith(("{", "[")):
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid --json-schema inline JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("--json-schema inline JSON must be a JSON object")
        return cleaned
    return cleaned


def exit_code_to_telemetry_status(returncode: int) -> Literal["done", "error", "cancelled"]:
    """Map a subprocess return code to canonical telemetry status."""
    if returncode == 0:
        return "done"
    if returncode < 0 or returncode >= 128:
        return "cancelled"
    return "error"


def resolve_dagu_cli_context(
    *,
    default_step: str,
    step: str | None = None,
    dag: str | None = None,
    run_id: str | None = None,
    env: Mapping[str, str] | None = None,
) -> DaguCliContext:
    """Resolve canonical Dagu provenance metadata for ``principal-{inform,approval,ask} --from-dagu``."""
    source_env = os.environ if env is None else env
    resolved_dag = (dag or "").strip() or (source_env.get("DAG_NAME") or "").strip() or "workflow"
    resolved_run = (
        (run_id or "").strip() or (source_env.get("DAG_RUN_ID") or "").strip() or "manual"
    )
    resolved_step = (
        (step or "").strip() or (source_env.get("DAG_RUN_STEP_NAME") or "").strip() or default_step
    )
    session_id = (
        source_env.get("MYPAI_SESSION_ID") or ""
    ).strip() or f"workflow:{resolved_dag}:{resolved_run}"
    session_title = (
        source_env.get("MYPAI_SESSION_TITLE") or ""
    ).strip() or f"{resolved_dag} ({resolved_step})"
    return DaguCliContext(
        dag_name=resolved_dag,
        run_id=resolved_run,
        step_name=resolved_step,
        source=f"workflow:{resolved_dag}",
        idempotency_key=f"workflow:{resolved_dag}:{resolved_run}:{resolved_step}",
        session_id=session_id,
        session_title=session_title,
        callback_url=f"dagu://{resolved_dag}/{resolved_run}/{resolved_step}",
    )


def _to_nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return 0
    return max(0, int(val))


def _iter_ndjson_dicts(raw_output: str) -> Iterator[dict[str, Any]]:
    """Yield valid top-level JSON objects from line-delimited stdout."""
    for raw_line in raw_output.splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            yield obj


def parse_omp_events(raw_output: str, default_model: str = "") -> ParsedOmpResult:
    """Parse ``omp -p --mode=json`` NDJSON output without double-counting turn/agent summaries."""
    assistant_text = ""
    model_name = default_model
    stop_reason = "end_turn"
    found_assistant = False
    error_message = ""
    usage_totals = TokenUsage()

    message_end_assistants: list[dict[str, Any]] = []
    turn_end_assistants: list[dict[str, Any]] = []
    agent_end_assistants: list[dict[str, Any]] = []

    for event in _iter_ndjson_dicts(raw_output):
        event_type = event.get("type")
        if event_type == "error":
            err_val = event.get("error") or event.get("message") or "Unknown error"
            error_message = str(err_val)
        elif event_type == "message_end":
            msg = event.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                message_end_assistants.append(msg)
        elif event_type == "turn_end":
            msg = event.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                turn_end_assistants.append(msg)
        elif event_type == "agent_end":
            msgs = event.get("messages")
            if isinstance(msgs, list):
                for item in msgs:
                    if isinstance(item, dict) and item.get("role") == "assistant":
                        agent_end_assistants.append(item)

    assistant_messages = message_end_assistants or turn_end_assistants or agent_end_assistants

    for msg in assistant_messages:
        content = msg.get("content", [])
        text_parts: list[str] = []
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    if part.get("type") == "text":
                        text_parts.append(str(part.get("text", "")))
                elif isinstance(part, str):
                    text_parts.append(part)
        elif isinstance(content, str):
            text_parts.append(content)

        if text_parts:
            assistant_text = "".join(text_parts)
            found_assistant = True

        usage = msg.get("usage")
        if isinstance(usage, dict):
            usage_totals.input_tokens += _to_nonneg_int(
                usage.get("input", usage.get("inputTokens", 0))
            )
            usage_totals.cache_read_input_tokens += _to_nonneg_int(
                usage.get("cacheRead", usage.get("cacheReadInputTokens", 0))
            )
            usage_totals.cache_creation_input_tokens += _to_nonneg_int(
                usage.get("cacheWrite", usage.get("cacheCreationInputTokens", 0))
            )
            usage_totals.output_tokens += _to_nonneg_int(
                usage.get("output", usage.get("outputTokens", 0))
            )

        prov = msg.get("provider")
        mod = msg.get("model")
        if isinstance(prov, str) and prov and isinstance(mod, str) and mod and "/" not in mod:
            model_name = f"{prov}/{mod}"
        elif isinstance(mod, str) and mod:
            model_name = mod

        sr = msg.get("stopReason")
        if isinstance(sr, str) and sr:
            stop_reason = STOP_REASON_MAP.get(sr, sr)
            if sr in ("error", "aborted"):
                msg_err = msg.get("errorMessage")
                if isinstance(msg_err, str) and msg_err and not error_message:
                    error_message = msg_err

    return ParsedOmpResult(
        assistant_text=assistant_text,
        model_name=model_name,
        stop_reason=stop_reason,
        found_assistant=found_assistant,
        error_message=error_message,
        usage=usage_totals,
    )


def extract_omp_json_text(raw_output: str) -> str:
    """Extract the final assistant text message from ``omp -p --mode=json`` NDJSON output."""
    return parse_omp_events(raw_output, "").assistant_text.strip()


def extract_agy_stream_json_text(raw_output: str) -> str:
    """Extract the final result response from ``agy --output-format stream-json`` NDJSON output."""
    last_text = ""
    for obj in _iter_ndjson_dicts(raw_output):
        if obj.get("event") == "result":
            res = obj.get("result")
            if isinstance(res, dict):
                if isinstance(res.get("response"), str) and res["response"].strip():
                    last_text = res["response"].strip()
                elif res.get("structured_output") is not None:
                    last_text = json.dumps(res["structured_output"], ensure_ascii=False)
        elif obj.get("type") == "result" and isinstance(obj.get("result"), str):
            text = obj["result"].strip()
            if text:
                last_text = text
    return last_text


def _clean_reported_model(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in _UNREPORTED_MODELS:
        return None
    return cleaned


def _as_nonneg_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return max(0, int(val))
    if isinstance(val, str) and val.strip().isdigit():
        return int(val.strip())
    return None


def _as_nonneg_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)) and float(val) >= 0.0:
        return float(val)
    return None


def _extract_usage_triplet(item: Mapping[str, Any]) -> tuple[int | None, int | None, int | None]:
    inp: int | None = None
    for key in ("input_tokens", "prompt_tokens", "inputTokens", "promptTokenCount", "input"):
        if key in item:
            inp = _as_nonneg_int(item.get(key))
            if inp is not None:
                break
    cached: int | None = None
    for key in (
        "cached_input_tokens",
        "cache_read_input_tokens",
        "cache_read_tokens",
        "cacheReadInputTokens",
        "cacheReadTokens",
        "cachedTokens",
        "cachedContentTokenCount",
        "cached",
    ):
        if key in item:
            cached = _as_nonneg_int(item.get(key))
            if cached is not None:
                break
    out: int | None = None
    for key in (
        "output_tokens",
        "completion_tokens",
        "outputTokens",
        "candidates_tokens",
        "candidatesTokenCount",
        "candidates",
        "output",
    ):
        if key in item:
            out = _as_nonneg_int(item.get(key))
            if out is not None:
                break
    return inp, cached, out


def extract_agy_stream_json_meta(raw_output: str) -> dict[str, Any]:
    """Extract resolved model, token usage, cost, and conversation/transcript pointers from ``agy --output-format stream-json``."""
    model: str | None = None
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None
    conversation_id: str | None = None
    transcript_path: str | None = None

    # Accumulate per-model token maps when top-level cumulative counters are omitted.
    model_map_in = 0
    model_map_cached = 0
    model_map_out = 0
    saw_model_map_tokens = False

    for obj in _iter_ndjson_dicts(raw_output):
        containers: list[dict[str, Any]] = [obj]
        for key in ("result", "stats", "usage", "message", "metadata", "data", "response"):
            sub = obj.get(key)
            if isinstance(sub, dict):
                containers.append(sub)
                for nested in ("usage", "stats", "tokens", "metadata", "response"):
                    sub2 = sub.get(nested)
                    if isinstance(sub2, dict):
                        containers.append(sub2)

        for item in containers:
            for cid_key in ("conversation_id", "conversationId", "session_id", "sessionId"):
                raw_cid = item.get(cid_key)
                if isinstance(raw_cid, str) and raw_cid.strip():
                    conversation_id = raw_cid.strip()
                    break

            for tx_key in ("transcript_path", "transcriptPath"):
                raw_tx = item.get(tx_key)
                if isinstance(raw_tx, str) and raw_tx.strip():
                    transcript_path = raw_tx.strip()
                    break

            for m_key in ("resolved_model", "resolvedModel", "modelName", "model_name", "model"):
                cand_model = _clean_reported_model(item.get(m_key))
                if cand_model:
                    model = cand_model
                    break

            for cost_key in ("cost_usd", "total_cost_usd", "costUsd"):
                cand_cost = _as_nonneg_float(item.get(cost_key))
                if cand_cost is not None:
                    cost_usd = cand_cost
                    break

            inp, cached, out = _extract_usage_triplet(item)
            if inp is not None:
                input_tokens = inp
            if cached is not None:
                cached_input_tokens = cached
            if out is not None:
                output_tokens = out

            # Support Gemini/Antigravity stats.models and Claude-style modelUsage maps.
            for map_key in ("models", "modelUsage", "model_usage"):
                raw_map = item.get(map_key)
                if not isinstance(raw_map, dict):
                    continue
                for mk, mv in raw_map.items():
                    cand = _clean_reported_model(mk)
                    if cand:
                        model = cand
                    if isinstance(mv, dict):
                        tok_src = mv.get("tokens") if isinstance(mv.get("tokens"), dict) else mv
                        if isinstance(tok_src, dict):
                            mi, mc, mo = _extract_usage_triplet(tok_src)
                            if mi is not None or mc is not None or mo is not None:
                                saw_model_map_tokens = True
                                model_map_in += mi or 0
                                model_map_cached += mc or 0
                                model_map_out += mo or 0

    if input_tokens is None and output_tokens is None and saw_model_map_tokens:
        input_tokens = model_map_in
        cached_input_tokens = model_map_cached
        output_tokens = model_map_out

    return {
        "model": model,
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": cost_usd,
        "conversation_id": conversation_id,
        "transcript_path": transcript_path,
    }


def resolve_agy_app_data_dirs(env: Mapping[str, str] | None = None) -> tuple[Path, ...]:
    """Return candidate Antigravity app-data dirs (GUI + CLI unless explicitly pinned via env)."""
    source_env = os.environ if env is None else env
    explicit = (source_env.get("ANTIGRAVITY_APP_DATA_DIR") or "").strip()
    if explicit:
        return (Path(explicit).expanduser(),)
    dirs: list[Path] = []
    for raw in (_AGY_DEFAULT_APP_DATA_DIR, _AGY_CLI_DEFAULT_APP_DATA_DIR):
        p = Path(raw).expanduser()
        if p not in dirs:
            dirs.append(p)
    return tuple(dirs)


def resolve_agy_transcript_path(
    *,
    conversation_id: str | None = None,
    transcript_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Resolve an Antigravity ``transcript.jsonl`` path confined inside ``<app_data_dir>/brain``."""
    brain_roots: list[Path] = []
    for app_data_dir in resolve_agy_app_data_dirs(env):
        try:
            brain_roots.append((app_data_dir / "brain").resolve())
        except OSError:
            continue
    if not brain_roots:
        return None

    if transcript_path is not None:
        try:
            cand = Path(transcript_path).expanduser().resolve()
        except OSError:
            cand = None
        if cand is not None and cand.is_file() and any(cand.is_relative_to(r) for r in brain_roots):
            return cand

    cid = (conversation_id or "").strip()
    if not cid or not _AGY_UUID_RE.match(cid):
        return None
    for brain_root in brain_roots:
        for variant in (cid, cid.lower()):
            candidate = brain_root / variant / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                resolved_cand = candidate.resolve()
            except OSError:
                continue
            if resolved_cand.is_relative_to(brain_root) and resolved_cand.is_file():
                return resolved_cand
    return None


def read_agy_transcript_meta(transcript_path: Path) -> dict[str, Any] | None:
    """Read strictly numeric/model ``PLANNER_RESPONSE`` counters from an Antigravity ``transcript.jsonl``."""
    if not transcript_path.is_file():
        return None

    planner_turns = 0
    input_tokens = 0
    cached_input_tokens = 0
    output_tokens = 0
    last_model: str | None = None
    total_cost: float | None = None
    session_size_bytes: int | None = None

    try:
        session_size_bytes = max(0, int(transcript_path.stat().st_size))
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    row = json.loads(stripped)
                except (ValueError, TypeError):
                    continue
                if not isinstance(row, dict) or row.get("type") != "PLANNER_RESPONSE":
                    continue
                planner_turns += 1
                raw_resp = row.get("response")
                resp: dict[str, Any] = raw_resp if isinstance(raw_resp, dict) else {}
                raw_usage = row.get("usage")
                if isinstance(raw_usage, dict):
                    usage: dict[str, Any] = raw_usage
                else:
                    nested_usage = resp.get("usage")
                    usage = nested_usage if isinstance(nested_usage, dict) else {}

                cand_model = (
                    _clean_reported_model(row.get("model"))
                    or _clean_reported_model(resp.get("model"))
                    or _clean_reported_model(usage.get("model"))
                )
                if cand_model:
                    last_model = cand_model

                ri, rc, ro = _extract_usage_triplet(row)
                ui, uc, uo = _extract_usage_triplet(usage)
                input_tokens += ri if ri is not None else (ui or 0)
                cached_input_tokens += rc if rc is not None else (uc or 0)
                output_tokens += ro if ro is not None else (uo or 0)

                row_cost = (
                    _as_nonneg_float(row.get("cost_usd"))
                    or _as_nonneg_float(usage.get("cost_usd"))
                    or _as_nonneg_float(resp.get("cost_usd"))
                )
                if row_cost is not None:
                    total_cost = (total_cost or 0.0) + row_cost
    except OSError:
        return None

    if planner_turns == 0:
        return None

    return {
        "planner_turns": planner_turns,
        "model": last_model,
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": round(total_cost, 6) if total_cost is not None else None,
        "session_size_bytes": session_size_bytes,
    }


def snapshot_agy_brain_transcripts(env: Mapping[str, str] | None = None) -> dict[Path, float]:
    """Snapshot existing ``brain/<uuid>/.system_generated/logs/transcript.jsonl`` mtimes before a run."""
    snap: dict[Path, float] = {}
    for app_data_dir in resolve_agy_app_data_dirs(env):
        brain_dir = app_data_dir / "brain"
        if not brain_dir.is_dir():
            continue
        try:
            for entry in brain_dir.iterdir():
                if not entry.is_dir() or not _AGY_UUID_RE.match(entry.name):
                    continue
                tx = entry / ".system_generated" / "logs" / "transcript.jsonl"
                if tx.is_file():
                    try:
                        snap[tx] = tx.stat().st_mtime
                    except OSError:
                        continue
        except OSError:
            continue
    return snap


def find_single_updated_agy_transcript(
    before: Mapping[Path, float],
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[str, Path] | None:
    """Return ``(conversation_id, transcript_path)`` if exactly one brain transcript changed."""
    after = snapshot_agy_brain_transcripts(env=env)
    changed: list[tuple[str, Path]] = []
    for tx_path, mtime in after.items():
        prev = before.get(tx_path)
        if prev is None or mtime > prev:
            cid = tx_path.parents[2].name
            changed.append((cid, tx_path))
    if len(changed) == 1:
        return changed[0]
    return None


def sanitize_slug(raw: str, idx: int, *, prefix: str = "item") -> str:
    """Sanitize a free-form string into a bounded ASCII slug with a deterministic fallback."""
    cleaned = _SLUG_RE.sub("-", raw.strip().lower()).strip("-")
    return cleaned[:48].rstrip("-") or f"{prefix}-{idx}"


def resolve_llm_bin(env: Mapping[str, str] | None = None) -> str:
    """Resolve the ``llm-call`` binary via ``MYPAI_LLM_CALL_BIN``, ``PATH``, or repo ``bin/``."""
    source = os.environ if env is None else env
    override = (source.get("MYPAI_LLM_CALL_BIN") or "").strip()
    if override:
        return override
    found = shutil.which("llm-call", path=source.get("PATH"))
    if found:
        return found
    repo_bin = Path(__file__).resolve().parents[3] / "bin" / "llm-call"
    if repo_bin.is_file() and os.access(repo_bin, os.X_OK):
        return str(repo_bin)
    return "llm-call"


__all__ = [
    "DEFAULT_EPHEMERAL_MAX_OUTPUT_TOKENS",
    "DEFAULT_PROBE_TIMEOUT_SECONDS",
    "EXIT_ERROR",
    "EXIT_NOT_FOUND",
    "EXIT_OK",
    "EXIT_TIMEOUT",
    "EXIT_USAGE",
    "STOP_REASON_MAP",
    "DaguCliContext",
    "ParsedOmpResult",
    "TokenUsage",
    "build_caller_env",
    "exit_code_to_telemetry_status",
    "extract_agy_stream_json_meta",
    "extract_agy_stream_json_text",
    "extract_flag_value",
    "extract_omp_json_text",
    "find_real_binary",
    "find_sandbox_ctl",
    "find_single_updated_agy_transcript",
    "infer_caller_type",
    "is_inside_sandbox",
    "normalize_json_schema_arg",
    "normalize_router_base_url",
    "parse_omp_events",
    "parse_positive_float_flag",
    "parse_positive_int_flag",
    "read_agy_transcript_meta",
    "reexec_in_sandbox",
    "resolve_agy_transcript_path",
    "resolve_dagu_cli_context",
    "resolve_llm_bin",
    "sanitize_slug",
    "snapshot_agy_brain_transcripts",
]
