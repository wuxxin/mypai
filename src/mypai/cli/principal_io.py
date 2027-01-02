"""Shared Principal I/O CLI implementations (principal-inform, principal-ask, principal-approval).

All three binaries in ``bin/principal-{inform,ask,approval}`` are uniform thin
wrappers delegating to ``main_inform``, ``main_ask``, and ``main_approval``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

import httpx

from mypai.cli.common import DaguCliContext, resolve_dagu_cli_context
from mypai.defaults import (
    DEFAULT_APPROVAL_TTL_SECONDS,
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    resolve_gateway_token,
    resolve_gateway_url,
)
from mypai.http_clients import build_gateway_headers

DEFAULT_DAGU_APPROVAL_TTL_SECONDS = 3600

_VALID_CALLER_TYPES = (
    "workflow",
    "interactive-terminal",
    "headless-harness",
    "interactive-gui",
)


def _parse_fields(raw_fields: list[str]) -> list[list[str]]:
    parsed: list[list[str]] = []
    for item in raw_fields:
        if "=" not in item:
            raise ValueError(f"Invalid --field '{item}' (expected KEY=VALUE)")
        k, v = item.split("=", 1)
        parsed.append([k.strip(), v.strip()])
    return parsed


def _parse_json_arg(raw: str | None, flag: str) -> Any:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON for {flag}: {exc}") from exc


def _read_text_input(inline_text: str, file_path: str | None) -> tuple[str, int]:
    """Resolve body/question/summary text from inline text, UTF-8 file, or stdin."""
    text = inline_text
    if file_path:
        try:
            with open(file_path, encoding="utf-8") as fh:
                text = fh.read().strip()
        except OSError as exc:
            print(f"Error reading --file '{file_path}': {exc}", file=sys.stderr)
            return "", 2
    if text == "-" or (not text and not sys.stdin.isatty()):
        text = sys.stdin.read().strip()
    return text, 0


def _add_common_gateway_args(
    parser: argparse.ArgumentParser,
    *,
    default_step: str,
    default_source: str,
    from_dagu_help: str,
) -> None:
    """Register uniform target-channel, UiSurface, Dagu provenance, and attribution flags."""
    parser.add_argument(
        "--target-channel",
        choices=("auto", "messenger", "desktop"),
        default="auto",
        help="Target delivery channel (default: auto)",
    )
    parser.add_argument("--ui-surface", default=None, help="JSON UiSurface payload")
    parser.add_argument("--from-dagu", action="store_true", help=from_dagu_help)
    parser.add_argument(
        "--step",
        default=None,
        help=f"Dagu step name for --from-dagu (default: $DAG_RUN_STEP_NAME or '{default_step}')",
    )
    parser.add_argument(
        "--dag",
        default=None,
        help="Dagu DAG name override for --from-dagu (default: $DAG_NAME or 'workflow')",
    )
    parser.add_argument(
        "--run-id",
        dest="run_id",
        default=None,
        help="Dagu run ID override for --from-dagu (default: $DAG_RUN_ID or 'manual')",
    )
    parser.add_argument(
        "-k", "--idempotency-key", default=None, help="Idempotency key (deduplication)"
    )
    parser.add_argument(
        "--source",
        default=None,
        help=(
            f"Origin tag (defaults to workflow:<dag> with --from-dagu, "
            f"$MYPAI_CALLER_SOURCE, or '{default_source}')"
        ),
    )
    parser.add_argument(
        "--session-id",
        default=None,
        help="Session ID for attribution (defaults to $MYPAI_SESSION_ID)",
    )
    parser.add_argument(
        "--session-title",
        default=None,
        help="Human-readable session title for attribution (defaults to $MYPAI_SESSION_TITLE)",
    )
    parser.add_argument(
        "--session-name",
        default=None,
        help="Named session key for attribution (defaults to $MYPAI_SESSION_NAME)",
    )
    parser.add_argument(
        "--gateway-url",
        default=None,
        help="Gateway base URL (default: $PRINCIPAL_GATEWAY_URL or canonical default)",
    )


def _resolve_common_context(
    args: argparse.Namespace,
    *,
    default_step: str,
    default_source: str,
) -> tuple[DaguCliContext | None, str, str | None, str, str, str, dict[str, str]]:
    """Resolve Dagu provenance, attribution strings, and authenticated Gateway headers."""
    dagu_ctx = (
        resolve_dagu_cli_context(
            default_step=default_step,
            step=args.step,
            dag=args.dag,
            run_id=args.run_id,
            env=os.environ,
        )
        if args.from_dagu
        else None
    )
    source = (
        (args.source or "").strip()
        or (dagu_ctx.source if dagu_ctx is not None else "")
        or (os.environ.get("MYPAI_CALLER_SOURCE") or "").strip()
        or default_source
    )
    idempotency_key = (args.idempotency_key or "").strip() or (
        dagu_ctx.idempotency_key if dagu_ctx is not None else None
    )
    session_id = (
        (args.session_id or "").strip()
        or (dagu_ctx.session_id if dagu_ctx is not None else "")
        or (os.environ.get("MYPAI_SESSION_ID") or "").strip()
    )
    session_title = (
        (args.session_title or "").strip()
        or (dagu_ctx.session_title if dagu_ctx is not None else "")
        or (os.environ.get("MYPAI_SESSION_TITLE") or "").strip()
    )
    session_name = (args.session_name or "").strip() or (
        os.environ.get("MYPAI_SESSION_NAME") or ""
    ).strip()

    token = resolve_gateway_token()
    headers = build_gateway_headers(
        bearer_token=token,
        idempotency_key=idempotency_key,
        session_id=" ".join(session_id.splitlines()).strip() if session_id else None,
        session_title=" ".join(session_title.splitlines()).strip() if session_title else None,
        session_name=" ".join(session_name.splitlines()).strip() if session_name else None,
    )
    return dagu_ctx, source, idempotency_key, session_id, session_title, session_name, headers


def _attach_caller_metadata(
    payload: dict[str, Any],
    *,
    dagu_ctx: DaguCliContext | None,
    session_id: str,
    session_title: str,
    session_name: str,
) -> None:
    caller_type = (
        "workflow" if dagu_ctx is not None else os.environ.get("MYPAI_CALLER_TYPE", "").strip()
    )
    if caller_type in _VALID_CALLER_TYPES:
        payload["caller_type"] = caller_type
    caller_llm = os.environ.get("MYPAI_CALLER_LLM", "").strip()
    if caller_llm in ("cloud", "local"):
        payload["llm"] = caller_llm
    if session_id:
        payload["session_id"] = session_id
    if session_title:
        payload["session_title"] = session_title
    if session_name:
        payload["session_name"] = session_name


def main_inform(argv: list[str] | None = None) -> int:
    """Send a unified inform via ``mypai-gateway`` (``POST /v1/informs``)."""
    parser = argparse.ArgumentParser(
        prog="mypai inform", description="Send a unified inform via mypai-gateway"
    )
    parser.add_argument(
        "message",
        nargs="*",
        help="Inform body text (use '-' or omit with piped stdin to read from stdin)",
    )
    parser.add_argument(
        "-b",
        "--body",
        dest="body_flag",
        default="",
        help="Inform body text (alternative to positional args; use '-' to read from stdin)",
    )
    parser.add_argument(
        "-f",
        "--file",
        dest="body_file",
        default=None,
        help="Read inform body text from UTF-8 file (avoids shell quoting issues)",
    )
    parser.add_argument("--title", default=None, help="Optional inform title")
    parser.add_argument(
        "--tier",
        choices=("work_complete", "alert", "info"),
        default="info",
        help="Inform tier (default: info)",
    )
    parser.add_argument(
        "--urgency",
        choices=("low", "normal", "urgent"),
        default=None,
        help="Optional attention urgency override (low|normal|urgent)",
    )
    parser.add_argument(
        "--field",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Key/value metadata field (repeatable)",
    )
    parser.add_argument(
        "--interaction-mode",
        choices=("none", "confirm", "reactions"),
        default="none",
        help="Interactive reaction mode (default: none)",
    )
    parser.add_argument(
        "--reaction-actions",
        default=None,
        help="JSON mapping emoji -> InformAction for interaction_mode=reactions",
    )
    parser.add_argument(
        "--follow-up",
        default=None,
        help="JSON InformAction for 👍 in interaction_mode=confirm",
    )
    parser.add_argument(
        "--conversation-seed",
        default=None,
        help="JSON ConversationSeed {topic, context_ref?, system_hint?}",
    )
    parser.add_argument(
        "-a", "--attachment", action="append", default=[], help="Attachment file path or AT- id"
    )
    parser.add_argument("--link-preview", default=None, help="JSON LinkPreviewSpec payload")
    parser.add_argument("--render-preview-card", action="store_true")
    parser.add_argument("--voice-note", action="store_true")
    parser.add_argument("--view-once", action="store_true")
    parser.add_argument("--no-urgent", action="store_true")
    parser.add_argument(
        "--voice-text",
        dest="voice_text",
        default="",
        help="Synthesize spoken audio via gateway TTS (/v1/audio/speech)",
    )
    parser.add_argument("--voice", default=None, help="Optional TTS voice name override")
    parser.add_argument("--voice-model", default=None, help="Optional TTS model override")
    parser.add_argument(
        "--ttl-seconds",
        "--ttl",
        dest="ttl_seconds",
        type=int,
        default=None,
        help="Unread timeout in seconds (unread_timeout_seconds)",
    )
    parser.add_argument(
        "--on-unread-timeout",
        dest="on_unread_timeout",
        choices=("callback", "escalate_messenger", "noop"),
        default="noop",
        help="Action when unread timeout expires (default: noop)",
    )
    parser.add_argument(
        "--unread-timeout-action",
        default=None,
        help="JSON InformAction dispatched when on_unread_timeout=callback",
    )
    _add_common_gateway_args(
        parser,
        default_step="inform",
        default_source="mypai-inform",
        from_dagu_help="Attach Dagu workflow provenance (DAG_NAME, DAG_RUN_ID, DAG_RUN_STEP_NAME)",
    )
    parser.add_argument(
        "--json", action="store_true", dest="as_json", help="Print raw JSON response"
    )
    args = parser.parse_args(argv)

    inline = args.body_flag.strip() or " ".join(args.message).strip()
    body, rc = _read_text_input(inline, args.body_file)
    if rc != 0:
        return rc

    try:
        fields = _parse_fields(args.field)
        reaction_actions = _parse_json_arg(args.reaction_actions, "--reaction-actions")
        follow_up = _parse_json_arg(args.follow_up, "--follow-up")
        conversation_seed = _parse_json_arg(args.conversation_seed, "--conversation-seed")
        ui_surface = _parse_json_arg(args.ui_surface, "--ui-surface")
        link_preview = _parse_json_arg(args.link_preview, "--link-preview")
        unread_timeout_action = _parse_json_arg(
            args.unread_timeout_action, "--unread-timeout-action"
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if not body and not args.voice_text.strip() and not args.attachment and ui_surface is None:
        print(
            "Error: body, --voice-text, --attachment, or --ui-surface is required",
            file=sys.stderr,
        )
        return 2

    dagu_ctx, source, idempotency_key, session_id, session_title, session_name, headers = (
        _resolve_common_context(args, default_step="inform", default_source="mypai-inform")
    )

    if dagu_ctx is not None and args.title is not None and dagu_ctx.run_id:
        if not any(k.lower() == "run" for k, _ in fields):
            fields = [["Run", dagu_ctx.run_id], *fields]

    gateway_url = resolve_gateway_url(args.gateway_url)
    url = f"{gateway_url}/v1/informs"
    payload: dict[str, Any] = {
        "body": body,
        "tier": args.tier,
        "interaction_mode": args.interaction_mode,
        "target_channel": args.target_channel,
        "on_unread_timeout": args.on_unread_timeout,
        "attachments": args.attachment,
        "source": source,
    }
    if args.urgency is not None:
        payload["urgency"] = args.urgency
    if args.title is not None:
        payload["title"] = args.title
    if fields:
        payload["fields"] = fields
    if reaction_actions is not None:
        payload["reaction_actions"] = reaction_actions
    if follow_up is not None:
        payload["follow_up"] = follow_up
    if conversation_seed is not None:
        payload["conversation_seed"] = conversation_seed
    if ui_surface is not None:
        payload["ui_surface"] = ui_surface
    if link_preview is not None:
        payload["link_preview"] = link_preview
    if args.render_preview_card:
        payload["render_preview_card"] = True
    if args.voice_note:
        payload["voice_note"] = True
    if args.view_once:
        payload["view_once"] = True
    if args.no_urgent:
        payload["no_urgent"] = True
    if args.voice_text.strip():
        payload["voice_text"] = args.voice_text.strip()
        if args.voice:
            payload["voice"] = args.voice
        if args.voice_model:
            payload["voice_model"] = args.voice_model
    if args.ttl_seconds is not None:
        payload["unread_timeout_seconds"] = args.ttl_seconds
    if unread_timeout_action is not None:
        payload["unread_timeout_action"] = unread_timeout_action
    if idempotency_key:
        payload["idempotency_key"] = idempotency_key

    _attach_caller_metadata(
        payload,
        dagu_ctx=dagu_ctx,
        session_id=session_id,
        session_title=session_title,
        session_name=session_name,
    )

    try:
        resp = httpx.post(url, json=payload, headers=headers, timeout=DEFAULT_HTTP_TIMEOUT_SECONDS)
        resp.raise_for_status()
    except Exception as exc:
        print(f"Error sending inform to {url}: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(resp.text)
    else:
        data = resp.json() if resp.content else {}
        print(json.dumps(data))
    return 0


def main_ask(argv: list[str] | None = None) -> int:
    """Ask the principal a structured or free-text question via ``POST /v1/asks``."""
    parser = argparse.ArgumentParser(
        prog="mypai ask", description="Ask the principal a question via mypai-gateway"
    )
    parser.add_argument(
        "-q",
        "--question",
        default="",
        help="Question text (use '-' or omit with piped stdin to read from stdin)",
    )
    parser.add_argument(
        "-f",
        "--file",
        dest="question_file",
        default=None,
        help="Read question text from UTF-8 file (avoids shell quoting issues)",
    )
    parser.add_argument(
        "-o",
        "--option",
        action="append",
        default=[],
        help="Choice option (repeatable; omit for a free-text question)",
    )
    parser.add_argument("--multi", action="store_true", help="Allow multiple selections")
    parser.add_argument(
        "--free-text",
        action="store_true",
        help="Include a free-text answer input (automatic when no --option is given)",
    )
    parser.add_argument("--default", dest="default_option", default=None, help="Default on timeout")
    parser.add_argument(
        "--urgency",
        choices=("low", "normal", "urgent"),
        default="normal",
        help="Attention urgency level (default: normal)",
    )
    parser.add_argument("--mode", choices=("wait", "async"), default="wait")
    parser.add_argument(
        "--ttl-seconds",
        "--ttl",
        dest="ttl_seconds",
        type=int,
        default=DEFAULT_APPROVAL_TTL_SECONDS,
        help=f"TTL in seconds (default: {DEFAULT_APPROVAL_TTL_SECONDS})",
    )
    _add_common_gateway_args(
        parser,
        default_step="ask",
        default_source="mypai-ask",
        from_dagu_help="Attach Dagu workflow provenance (DAG_NAME, DAG_RUN_ID, DAG_RUN_STEP_NAME)",
    )
    args = parser.parse_args(argv)

    question, rc = _read_text_input(args.question.strip(), args.question_file)
    if rc != 0:
        return rc
    if not question:
        print("Error: --question, --file, or stdin text is required", file=sys.stderr)
        return 2

    try:
        ui_surface = _parse_json_arg(args.ui_surface, "--ui-surface")
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    options = [o.strip() for o in args.option if o.strip()]
    if len(options) == 1 and not args.free_text:
        print(
            "Error: provide at least 2 --option flags, or omit --option for free-text",
            file=sys.stderr,
        )
        return 2

    dagu_ctx, source, idempotency_key, session_id, session_title, session_name, headers = (
        _resolve_common_context(args, default_step="ask", default_source="mypai-ask")
    )

    gateway_url = resolve_gateway_url(args.gateway_url)
    url = f"{gateway_url}/v1/asks"
    payload: dict[str, Any] = {
        "source": source,
        "question": question,
        "options": options,
        "allow_multiple": bool(args.multi),
        "free_text": bool(args.free_text or not options),
        "default_option": args.default_option,
        "urgency": args.urgency,
        "mode": args.mode,
        "ttl_seconds": args.ttl_seconds,
        "target_channel": args.target_channel,
        "idempotency_key": idempotency_key,
    }
    if ui_surface is not None:
        payload["ui_surface"] = ui_surface

    _attach_caller_metadata(
        payload,
        dagu_ctx=dagu_ctx,
        session_id=session_id,
        session_title=session_title,
        session_name=session_name,
    )

    timeout = (
        float(args.ttl_seconds) + 15.0 if args.mode == "wait" else DEFAULT_HTTP_TIMEOUT_SECONDS
    )
    try:
        resp = httpx.post(url, json=payload, headers=headers, timeout=timeout)
        resp.raise_for_status()
    except Exception as exc:
        print(f"Error asking question via {url}: {exc}", file=sys.stderr)
        return 1

    data = resp.json() if resp.content else {}
    print(json.dumps(data))
    return 0


def main_approval(argv: list[str] | None = None) -> int:
    """Request explicit approval from the principal via ``POST /v1/approvals``."""
    parser = argparse.ArgumentParser(
        prog="mypai approval", description="Request principal approval via mypai-gateway"
    )
    parser.add_argument("--title", required=True, help="Short approval title")
    parser.add_argument(
        "--summary",
        default="",
        help="Approval summary (use '-' or omit with piped stdin to read from stdin)",
    )
    parser.add_argument(
        "-f",
        "--file",
        "--summary-file",
        dest="summary_file",
        default=None,
        help="Read approval summary from UTF-8 file (avoids shell quoting issues)",
    )
    parser.add_argument("--risk", choices=("normal", "high"), default="normal")
    parser.add_argument(
        "--urgency",
        choices=("low", "normal", "urgent"),
        default=None,
        help="Optional attention urgency (risk=high always enforces urgent)",
    )
    parser.add_argument(
        "--mode",
        choices=("wait", "async"),
        default=None,
        help="Approval mode (default: wait; defaults to async when --from-dagu is set)",
    )
    parser.add_argument(
        "--ttl-seconds",
        "--ttl",
        dest="ttl_seconds",
        type=int,
        default=None,
        help=(
            f"TTL in seconds (default: {DEFAULT_APPROVAL_TTL_SECONDS}; "
            f"{DEFAULT_DAGU_APPROVAL_TTL_SECONDS} with --from-dagu)"
        ),
    )
    parser.add_argument("--tool-call-id", default=None, help="Optional originating tool_call_id")
    parser.add_argument(
        "--parent-tool-call-id", default=None, help="Optional originating parent_tool_call_id"
    )
    parser.add_argument(
        "--plan-file-path", default=None, help="Optional registered plan file path for preview"
    )
    parser.add_argument("--callback-url", default=None, help="Async callback URL (e.g. dagu://...)")
    parser.add_argument("--action-hash", default=None, help="Optional action integrity hash")
    _add_common_gateway_args(
        parser,
        default_step="request_approval",
        default_source="mypai-approval",
        from_dagu_help="Attach Dagu workflow provenance, dagu:// callback URL, and async defaults",
    )
    args = parser.parse_args(argv)

    summary, rc = _read_text_input(args.summary.strip(), args.summary_file)
    if rc != 0:
        return rc
    if not summary:
        print("Error: --summary, --file, or stdin text is required", file=sys.stderr)
        return 2

    try:
        ui_surface = _parse_json_arg(args.ui_surface, "--ui-surface")
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    dagu_ctx, source, idempotency_key, session_id, session_title, session_name, headers = (
        _resolve_common_context(
            args, default_step="request_approval", default_source="mypai-approval"
        )
    )

    mode = args.mode or ("async" if dagu_ctx is not None else "wait")
    ttl_seconds = (
        args.ttl_seconds
        if args.ttl_seconds is not None
        else (
            DEFAULT_DAGU_APPROVAL_TTL_SECONDS
            if dagu_ctx is not None
            else DEFAULT_APPROVAL_TTL_SECONDS
        )
    )
    callback_url = (
        args.callback_url
        if args.callback_url is not None
        else (dagu_ctx.callback_url if dagu_ctx is not None else None)
    )

    gateway_url = resolve_gateway_url(args.gateway_url)
    url = f"{gateway_url}/v1/approvals"
    payload: dict[str, Any] = {
        "source": source,
        "title": args.title,
        "summary": summary,
        "risk": args.risk,
        "mode": mode,
        "ttl_seconds": ttl_seconds,
        "target_channel": args.target_channel,
        "callback_url": callback_url,
        "idempotency_key": idempotency_key,
    }
    if args.urgency is not None:
        payload["urgency"] = args.urgency
    if args.tool_call_id is not None:
        payload["tool_call_id"] = args.tool_call_id
    if args.parent_tool_call_id is not None:
        payload["parent_tool_call_id"] = args.parent_tool_call_id
    if args.plan_file_path is not None:
        payload["plan_file_path"] = args.plan_file_path
    if args.action_hash is not None:
        payload["action_hash"] = args.action_hash
    if ui_surface is not None:
        payload["ui_surface"] = ui_surface

    _attach_caller_metadata(
        payload,
        dagu_ctx=dagu_ctx,
        session_id=session_id,
        session_title=session_title,
        session_name=session_name,
    )

    timeout = float(ttl_seconds) + 15.0 if mode == "wait" else DEFAULT_HTTP_TIMEOUT_SECONDS
    try:
        resp = httpx.post(url, json=payload, headers=headers, timeout=timeout)
        resp.raise_for_status()
    except Exception as exc:
        print(f"Error requesting approval at {url}: {exc}", file=sys.stderr)
        return 1

    data = resp.json() if resp.content else {}
    print(json.dumps(data))
    if mode == "wait" and data.get("status") != "approved":
        return 3
    return 0


__all__ = [
    "DEFAULT_DAGU_APPROVAL_TTL_SECONDS",
    "main_approval",
    "main_ask",
    "main_inform",
]
