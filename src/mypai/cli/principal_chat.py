"""Thin terminal CLI & interactive REPL for multi-surface principal-chat (:22085/v1/chat/*)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any, TextIO

import httpx
from httpx_sse import aconnect_sse

from mypai.defaults import DEFAULT_GATEWAY_URL, resolve_gateway_token
from mypai.gateway.ids import PREFIX_ATTACHMENT, is_valid_entity_id

_CHANNEL_LABELS: dict[str, str] = {
    "messenger": "messenger",
    "ui": "ui",
    "terminal": "terminal",
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="principal-chat",
        description="Terminal chat client (interactive REPL & --once) for mypai-principal-gateway.",
    )
    parser.add_argument(
        "--once",
        default=None,
        metavar="MESSAGE",
        help="Send a single message and exit (use '-' to read message from stdin).",
    )
    parser.add_argument(
        "--inform-id",
        default=None,
        help="Optional inform ID (IN-...) for inform-to-chat handoff.",
    )
    parser.add_argument(
        "--attach",
        action="append",
        default=[],
        metavar="PATH_OR_ID",
        help="Attach a local file path or AT-... attachment ID (repeatable).",
    )
    parser.add_argument(
        "--mode",
        choices=("prompt", "steer", "follow_up"),
        default="prompt",
        help="Turn dispatch mode (default: prompt).",
    )
    parser.add_argument(
        "--history",
        type=int,
        default=None,
        metavar="N",
        help="Fetch and display the last N turns (prints and exits if --once is unset and stdin is non-interactive).",
    )
    parser.add_argument(
        "--gateway-url",
        default=DEFAULT_GATEWAY_URL,
        help=f"Gateway base URL (default: {DEFAULT_GATEWAY_URL}).",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Gateway Bearer token (default: PRINCIPAL_GATEWAY_TOKEN).",
    )
    parser.add_argument(
        "--no-stream",
        action="store_true",
        help="Disable SSE delta streaming and wait for the synchronous JSON reply.",
    )
    return parser


def resolve_attachment_refs(raw_refs: list[str]) -> list[str]:
    """Validate and normalize --attach arguments (AT-... IDs or existing local paths)."""
    resolved: list[str] = []
    for raw in raw_refs:
        cleaned = raw.strip()
        if not cleaned:
            continue
        if is_valid_entity_id(cleaned, prefix=PREFIX_ATTACHMENT):
            resolved.append(cleaned)
            continue
        path = Path(cleaned).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Attachment file not found: {cleaned}")
        resolved.append(str(path))
    return resolved


def format_turn_line(turn: dict[str, Any]) -> str:
    """Format a persisted chat turn for terminal display."""
    role = str(turn.get("role") or "unknown")
    ch = _CHANNEL_LABELS.get(
        str(turn.get("source_channel") or ""), str(turn.get("source_channel") or "")
    )
    raw_ts = str(turn.get("created_at") or "")
    ts_short = raw_ts[11:16] + "Z" if len(raw_ts) >= 16 else raw_ts
    who = "you" if role == "principal" else "assistant"
    prefix_bits = [b for b in (ts_short, ch, who) if b]
    content = str(turn.get("content") or "")
    atts = turn.get("attachments") or []
    att_suffix = ""
    if isinstance(atts, list) and atts:
        names = [
            str(a.get("filename") or a.get("id") or "file") for a in atts if isinstance(a, dict)
        ]
        if names:
            att_suffix = f" [attachments: {', '.join(names)}]"
    return f"[{' | '.join(prefix_bits)}] {content}{att_suffix}"


async def fetch_history(
    client: httpx.AsyncClient,
    *,
    limit: int = 20,
    before_id: int | None = None,
    session_id: str | None = None,
    query: str | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"limit": max(1, min(int(limit), 200))}
    if before_id is not None:
        params["before_id"] = before_id
    if session_id:
        params["session_id"] = session_id
    if query:
        params["q"] = query
    resp = await client.get("/v1/chat/turns", params=params)
    resp.raise_for_status()
    return dict(resp.json())


async def send_turn(
    client: httpx.AsyncClient,
    *,
    text: str,
    attachment_ids: list[str] | None = None,
    inform_id: str | None = None,
    mode: str = "prompt",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "text": text,
        "source_channel": "terminal",
        "attachment_ids": list(attachment_ids or []),
        "inform_id": inform_id,
        "mode": mode,
    }
    resp = await client.post("/v1/chat/turns", json=payload)
    resp.raise_for_status()
    return dict(resp.json())


class _ChatStreamState:
    """Tracks live SSE delta rendering across a turn or REPL session."""

    def __init__(self, stdout: TextIO, stderr: TextIO) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.connected = asyncio.Event()
        self.done_event = asyncio.Event()
        self.streamed_deltas: bool = False
        self.seen_done: bool = False
        self.last_error: str | None = None

    def reset_for_turn(self) -> None:
        self.done_event.clear()
        self.streamed_deltas = False
        self.seen_done = False
        self.last_error = None

    def handle_sse_event(self, event_name: str, raw_data: str, *, repl_mode: bool = False) -> None:
        if event_name == "connected":
            self.connected.set()
            return
        if event_name != "chat" or not raw_data.strip():
            return
        try:
            payload = json.loads(raw_data)
        except json.JSONDecodeError:
            return
        if not isinstance(payload, dict):
            return

        etype = str(payload.get("type") or "")
        src = str(payload.get("source_channel") or "")

        if etype == "chat_turn_start":
            if repl_mode and src != "terminal":
                txt = str(payload.get("text") or "")
                self.stdout.write(f"\n[{src} | you] {txt}\n")
                self.stdout.flush()
            return

        if etype == "chat_delta":
            delta = payload.get("delta")
            if isinstance(delta, str) and delta:
                self.streamed_deltas = True
                self.stdout.write(delta)
                self.stdout.flush()
            return

        if etype == "chat_tool_status":
            tool = str(payload.get("tool") or "")
            status = str(payload.get("status") or "")
            if tool:
                self.stderr.write(f"[tool] {tool}: {status}\n")
                self.stderr.flush()
            return

        if etype == "chat_turn_done":
            self.seen_done = True
            reply = str(payload.get("reply") or "")
            if self.streamed_deltas:
                self.stdout.write("\n")
                self.stdout.flush()
            elif repl_mode and reply:
                self.stdout.write(f"[{src or 'assistant'} | assistant] {reply}\n")
                self.stdout.flush()
            self.done_event.set()
            return

        if etype == "chat_error":
            err = str(payload.get("error") or "Unknown error")
            self.last_error = err
            self.stderr.write(f"[error] {err}\n")
            self.stderr.flush()
            self.done_event.set()


async def _stream_chat_events(
    client: httpx.AsyncClient,
    state: _ChatStreamState,
    *,
    repl_mode: bool = False,
) -> None:
    try:
        async with aconnect_sse(client, "GET", "/v1/chat/stream") as event_source:
            async for sse in event_source.aiter_sse():
                state.handle_sse_event(sse.event or "message", sse.data, repl_mode=repl_mode)
    except asyncio.CancelledError:
        raise
    except Exception:
        # Non-fatal: caller falls back to synchronous POST response body
        state.connected.set()


async def run_once(
    client: httpx.AsyncClient,
    *,
    message: str,
    attachment_ids: list[str],
    inform_id: str | None,
    mode: str,
    stream: bool,
    stdout: TextIO,
    stderr: TextIO,
) -> int:
    state = _ChatStreamState(stdout, stderr)
    sse_task: asyncio.Task[None] | None = None
    if stream:
        sse_task = asyncio.create_task(_stream_chat_events(client, state, repl_mode=False))
        with suppress(TimeoutError):
            await asyncio.wait_for(state.connected.wait(), timeout=0.4)

    try:
        res = await send_turn(
            client,
            text=message,
            attachment_ids=attachment_ids,
            inform_id=inform_id,
            mode=mode,
        )
        if sse_task is not None and not state.seen_done:
            with suppress(TimeoutError):
                await asyncio.wait_for(state.done_event.wait(), timeout=0.15)
    finally:
        if sse_task is not None:
            sse_task.cancel()
            with suppress(asyncio.CancelledError):
                await sse_task

    reply = str(res.get("reply") or "")
    if not state.streamed_deltas and reply:
        stdout.write(reply + ("\n" if not reply.endswith("\n") else ""))
        stdout.flush()
    elif state.streamed_deltas and not state.seen_done:
        stdout.write("\n")
        stdout.flush()

    if res.get("ok") is False:
        err = str(res.get("error") or "Chat turn failed")
        if state.last_error != err:
            stderr.write(f"Error: {err}\n")
            stderr.flush()
        return 1
    return 0


async def run_repl(
    client: httpx.AsyncClient,
    *,
    history_limit: int,
    initial_inform_id: str | None,
    initial_attachments: list[str],
    default_mode: str,
    stream: bool,
    stdin: TextIO,
    stdout: TextIO,
    stderr: TextIO,
) -> int:
    if history_limit > 0:
        hist = await fetch_history(client, limit=history_limit)
        for turn in hist.get("turns") or []:
            stdout.write(format_turn_line(turn) + "\n")
        stdout.flush()

    state = _ChatStreamState(stdout, stderr)
    sse_task: asyncio.Task[None] | None = None
    if stream:
        sse_task = asyncio.create_task(_stream_chat_events(client, state, repl_mode=True))
        with suppress(TimeoutError):
            await asyncio.wait_for(state.connected.wait(), timeout=0.3)

    pending_inform_id = initial_inform_id
    pending_attachments = list(initial_attachments)
    is_tty = bool(getattr(stdin, "isatty", lambda: False)())

    try:
        while True:
            if is_tty:
                stdout.write("you> ")
                stdout.flush()
            line = await asyncio.to_thread(stdin.readline)
            if not line:
                break
            text = line.strip()
            if not text:
                continue
            if text in ("/exit", "/quit"):
                break
            if text.startswith("/history"):
                parts = text.split(maxsplit=1)
                n = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 20
                hist = await fetch_history(client, limit=n)
                for turn in hist.get("turns") or []:
                    stdout.write(format_turn_line(turn) + "\n")
                stdout.flush()
                continue

            mode = default_mode
            inform_id = pending_inform_id
            if text.startswith("/steer "):
                mode = "steer"
                text = text[len("/steer ") :].strip()
            elif text.startswith("/follow "):
                mode = "follow_up"
                text = text[len("/follow ") :].strip()
            elif text.startswith("/inform "):
                parts = text.split(maxsplit=2)
                if len(parts) >= 2:
                    inform_id = parts[1].strip()
                    text = parts[2].strip() if len(parts) > 2 else ""

            state.reset_for_turn()
            res = await send_turn(
                client,
                text=text,
                attachment_ids=pending_attachments,
                inform_id=inform_id,
                mode=mode,
            )
            pending_inform_id = None
            pending_attachments = []

            if not state.streamed_deltas and not state.seen_done:
                reply = str(res.get("reply") or "")
                if reply:
                    stdout.write(reply + ("\n" if not reply.endswith("\n") else ""))
                    stdout.flush()
    finally:
        if sse_task is not None:
            sse_task.cancel()
            with suppress(asyncio.CancelledError):
                await sse_task
    return 0


async def run_cli(
    argv: list[str] | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    err_stream = stderr if stderr is not None else sys.stderr

    token = args.token if args.token is not None else resolve_gateway_token()
    if not token:
        err_stream.write(
            "Error: gateway bearer token missing (set PRINCIPAL_GATEWAY_TOKEN or pass --token)\n"
        )
        return 2

    try:
        attachment_ids = resolve_attachment_refs(args.attach)
    except FileNotFoundError as exc:
        err_stream.write(f"Error: {exc}\n")
        return 2

    headers = {
        "Authorization": f"Bearer {token}",
        "X-MyPAI-Caller-Source": "principal-chat",
        "X-MyPAI-Caller-Type": "interactive-terminal",
    }
    timeout = httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0)

    async with httpx.AsyncClient(
        base_url=args.gateway_url.rstrip("/"),
        headers=headers,
        timeout=timeout,
        transport=transport,
    ) as client:
        # Standalone --history N when --once is not set and stdin is not interactive
        is_tty = bool(getattr(in_stream, "isatty", lambda: False)())
        if args.once is None and args.history is not None and not is_tty:
            hist = await fetch_history(client, limit=args.history)
            for turn in hist.get("turns") or []:
                out_stream.write(format_turn_line(turn) + "\n")
            out_stream.flush()
            return 0

        if args.once is not None:
            msg = in_stream.read().strip() if args.once == "-" else args.once
            if not msg and not attachment_ids and not args.inform_id:
                err_stream.write(
                    "Error: --once requires a non-empty message, --attach, or --inform-id\n"
                )
                return 2
            return await run_once(
                client,
                message=msg,
                attachment_ids=attachment_ids,
                inform_id=args.inform_id,
                mode=args.mode,
                stream=not args.no_stream,
                stdout=out_stream,
                stderr=err_stream,
            )

        history_n = args.history if args.history is not None else 20
        return await run_repl(
            client,
            history_limit=history_n,
            initial_inform_id=args.inform_id,
            initial_attachments=attachment_ids,
            default_mode=args.mode,
            stream=not args.no_stream,
            stdin=in_stream,
            stdout=out_stream,
            stderr=err_stream,
        )


def main(argv: list[str] | None = None) -> int:
    try:
        return asyncio.run(run_cli(argv))
    except KeyboardInterrupt:
        return 130
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text.strip()[:300]
        sys.stderr.write(f"Gateway HTTP {exc.response.status_code}: {detail}\n")
        return 1
    except httpx.HTTPError as exc:
        sys.stderr.write(f"Gateway connection error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
