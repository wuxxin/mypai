"""Interactive streaming TTY client & --once CLI for multi-surface principal-chat (/v1/chat/*)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, TextIO

import httpx
from httpx_sse import aconnect_sse

from mypai.defaults import (
    resolve_bridge_callback_token,
    resolve_gateway_token,
    resolve_gateway_url,
)
from mypai.gateway.ids import PREFIX_ATTACHMENT, is_valid_entity_id

_CHANNEL_LABELS: dict[str, str] = {
    "messenger": "messenger",
    "ui": "ui",
    "terminal": "terminal",
}

_PROVENANCE_BADGES: dict[str, str] = {
    "messenger": "Signal",
    "signal": "Signal",
    "ui": "WebUI",
    "terminal": "Terminal",
}

LOCAL_CLIENT_COMMANDS: tuple[str, ...] = (
    "/exit",
    "/quit",
    "/history",
    "/attach",
    "/clear",
)

_SUBCOMMAND_COMPLETIONS: dict[str, tuple[str, ...]] = {
    "/mode": ("auto", "desktop", "mobile", "dnd"),
    "/dnd": ("on", "off", "status", "30m", "2h"),
    "/board": ("list", "add", "promote", "ok", "ship", "changes", "merge", "park", "resume"),
    "/system": ("upgrade", "restart"),
}


def _supports_ansi(stream: TextIO) -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    return bool(getattr(stream, "isatty", lambda: False)())


def _style(text: str, code: str, *, ansi: bool) -> str:
    if not ansi:
        return text
    return f"\033[{code}m{text}\033[0m"


def channel_provenance_badge(source_channel: str | None) -> str:
    """Return human-readable provenance badge for live turn headers."""
    key = str(source_channel or "terminal").strip().lower()
    return _PROVENANCE_BADGES.get(key, key or "Terminal")


class SlashCommandCompleter:
    """Zero-dependency readline completer backed by GET /v1/chat/commands + local TTY controls."""

    def __init__(self, commands: list[dict[str, Any]] | None = None) -> None:
        self._specs: list[dict[str, Any]] = [c for c in (commands or []) if isinstance(c, dict)]
        names: set[str] = set(LOCAL_CLIENT_COMMANDS)
        for spec in self._specs:
            raw_name = str(spec.get("name") or "").strip()
            if raw_name.startswith("/"):
                names.add(raw_name)
            raw_aliases = spec.get("aliases")
            if isinstance(raw_aliases, list):
                for alias in raw_aliases:
                    a = str(alias).strip()
                    if a.startswith("/"):
                        names.add(a)
        self._all_commands: list[str] = sorted(names)
        self._last_matches: list[str] = []

    @property
    def all_commands(self) -> list[str]:
        return list(self._all_commands)

    def matches_for_line(self, line_buffer: str, text: str) -> list[str]:
        """Compute completion candidates for *text* given the full current *line_buffer*."""
        stripped_left = line_buffer.lstrip()
        if not stripped_left.startswith("/"):
            return []

        parts = stripped_left.split()
        completing_first_token = len(parts) <= 1 and not stripped_left.endswith(" ")
        if completing_first_token:
            prefix = text.lower()
            return [cmd for cmd in self._all_commands if cmd.lower().startswith(prefix)]

        cmd = parts[0].lower()
        if len(parts) == 1 or (len(parts) == 2 and not stripped_left.endswith(" ")):
            prefix = text.lower()
            if cmd == "/help":
                help_names = sorted(
                    {
                        str(spec.get("name") or "").lstrip("/")
                        for spec in self._specs
                        if str(spec.get("name") or "").startswith("/")
                    }
                )
                return [name for name in help_names if name.lower().startswith(prefix.lstrip("/"))]
            sub_opts = _SUBCOMMAND_COMPLETIONS.get(cmd)
            if sub_opts:
                return sorted(opt for opt in sub_opts if opt.startswith(prefix))
        return []

    def complete(self, text: str, state: int) -> str | None:
        if state == 0:
            line_buffer = text
            try:
                import readline

                line_buffer = readline.get_line_buffer()
            except Exception:
                pass
            self._last_matches = self.matches_for_line(line_buffer, text)
        if 0 <= state < len(self._last_matches):
            return self._last_matches[state]
        return None


def _configure_readline(completer: SlashCommandCompleter, *, enabled: bool) -> bool:
    """Attach SlashCommandCompleter to stdlib readline when running in an interactive TTY."""
    if not enabled:
        return False
    try:
        import readline

        readline.set_completer_delims(" \t\n")
        readline.set_completer(completer.complete)
        readline.parse_and_bind("tab: complete")
        return True
    except Exception:
        return False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="principal-chat",
        description="Interactive streaming TTY chat client & --once CLI for mypai-gateway.",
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
        default=None,
        help="Gateway base URL (default: $PRINCIPAL_GATEWAY_URL or canonical default).",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Gateway Bearer token (default: host desktop-bridge callback.token, then PRINCIPAL_GATEWAY_TOKEN).",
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
    slash_meta = turn.get("slash_command")
    if role == "assistant" and (
        turn.get("kind") == "slash_command" or isinstance(slash_meta, dict)
    ):
        cmd_name = (
            str(slash_meta.get("command") or "cmd") if isinstance(slash_meta, dict) else "cmd"
        )
        who = f"cmd:{cmd_name}"
    else:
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


async def fetch_commands(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    """Fetch unified Gateway slash-command specs from GET /v1/chat/commands (fail-soft)."""
    try:
        resp = await client.get("/v1/chat/commands")
        if resp.status_code != 200:
            return []
        data = resp.json()
        raw = data.get("commands") if isinstance(data, dict) else None
        if isinstance(raw, list):
            return [item for item in raw if isinstance(item, dict)]
    except Exception:
        return []
    return []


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


async def abort_active_turn(client: httpx.AsyncClient) -> bool:
    """Best-effort abort of the active principal-chat turn on Ctrl+C."""
    try:
        resp = await client.post("/v1/sessions/principal-chat/abort", timeout=5.0)
        if resp.status_code == 200:
            data = resp.json()
            return bool(data.get("aborted", True)) if isinstance(data, dict) else True
    except Exception:
        pass
    try:
        resp = await client.post(
            "/v1/chat/turns",
            json={
                "text": "/abort",
                "source_channel": "terminal",
                "attachment_ids": [],
                "inform_id": None,
                "mode": "prompt",
            },
            timeout=5.0,
        )
        return resp.status_code == 200
    except Exception:
        return False


class _ChatStreamState:
    """Tracks live SSE delta rendering, turn headers, and provenance badges across a turn or REPL."""

    def __init__(self, stdout: TextIO, stderr: TextIO) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.ansi = _supports_ansi(stdout)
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

    def _write_assistant_header(self, source_channel: str) -> None:
        badge = channel_provenance_badge(source_channel)
        hdr = _style(f"[{badge} | assistant]", "36;1", ansi=self.ansi)
        self.stdout.write(f"{hdr}\n")
        self.stdout.flush()

    def _write_slash_reply(self, cmd_name: str, reply: str, *, repl_mode: bool) -> None:
        if repl_mode:
            hdr = _style(f"[cmd {cmd_name}]", "33;1", ansi=self.ansi)
            self.stdout.write(f"{hdr}\n")
        self.stdout.write(reply + ("\n" if not reply.endswith("\n") else ""))
        self.stdout.flush()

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
            if repl_mode and src and src != "terminal":
                txt = str(payload.get("text") or "")
                badge = channel_provenance_badge(src)
                hdr = _style(f"[{badge} | you]", "35;1", ansi=self.ansi)
                self.stdout.write(f"\n{hdr} {txt}\n")
                self.stdout.flush()
            return

        if etype == "chat_delta":
            delta = payload.get("delta")
            if isinstance(delta, str) and delta:
                if repl_mode and not self.streamed_deltas:
                    self._write_assistant_header(src or "terminal")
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
            is_slash = payload.get("kind") == "slash_command" or isinstance(
                payload.get("slash_command"), dict
            )
            if self.streamed_deltas:
                self.stdout.write("\n")
                self.stdout.flush()
            elif repl_mode and reply:
                if is_slash:
                    raw_slash = payload.get("slash_command")
                    cmd_name = (
                        str(raw_slash.get("command") or "/cmd")
                        if isinstance(raw_slash, dict)
                        else "/cmd"
                    )
                    self._write_slash_reply(cmd_name, reply, repl_mode=True)
                else:
                    self._write_assistant_header(src or "terminal")
                    self.stdout.write(reply + ("\n" if not reply.endswith("\n") else ""))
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

    if res.get("ok") is False and res.get("kind") != "slash_command":
        err = str(res.get("error") or "Chat turn failed")
        if state.last_error != err:
            stderr.write(f"Error: {err}\n")
            stderr.flush()
        return 1
    return 0


def _read_prompt_line(stdin: TextIO, stdout: TextIO, *, prompt: str, is_tty: bool) -> str | None:
    """Read one REPL input line (uses input() on real TTYs for readline tab-completion)."""
    if is_tty and stdin is sys.stdin and stdout is sys.stdout:
        try:
            return input(prompt)
        except EOFError:
            return None
    if is_tty:
        stdout.write(prompt)
        stdout.flush()
    raw = stdin.readline()
    if not raw:
        return None
    return raw.rstrip("\r\n")


async def _dispatch_turn_interruptible(
    client: httpx.AsyncClient,
    *,
    text: str,
    attachment_ids: list[str],
    inform_id: str | None,
    mode: str,
    is_tty: bool,
) -> tuple[dict[str, Any] | None, bool]:
    """Run send_turn so Ctrl+C cancels the wait and aborts the active Gateway turn cleanly."""
    turn_task = asyncio.create_task(
        send_turn(
            client,
            text=text,
            attachment_ids=attachment_ids,
            inform_id=inform_id,
            mode=mode,
        )
    )
    interrupted = False
    loop = asyncio.get_running_loop()
    installed_sigint = False

    def _on_sigint() -> None:
        nonlocal interrupted
        interrupted = True
        if not turn_task.done():
            turn_task.cancel()

    if is_tty:
        with suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(signal.SIGINT, _on_sigint)
            installed_sigint = True

    try:
        res = await turn_task
        return res, False
    except (asyncio.CancelledError, KeyboardInterrupt):
        if interrupted or not turn_task.done():
            turn_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await turn_task
        return None, True
    finally:
        if installed_sigint:
            with suppress(NotImplementedError, RuntimeError, ValueError):
                loop.remove_signal_handler(signal.SIGINT)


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
    is_tty = bool(getattr(stdin, "isatty", lambda: False)())
    ansi = _supports_ansi(stdout)

    # Fetch live Gateway slash commands for tab-completion (fail-soft)
    gateway_commands = await fetch_commands(client)
    completer = SlashCommandCompleter(gateway_commands)
    _configure_readline(completer, enabled=is_tty and stdin is sys.stdin)

    if is_tty:
        cmd_count = len(gateway_commands)
        banner = _style(
            f"Connected to session:principal-chat ({cmd_count} slash commands · /help, /exit, Ctrl+C to abort)",
            "2",
            ansi=ansi,
        )
        stdout.write(banner + "\n")
        stdout.flush()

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
    prompt_str = _style("you> ", "32;1", ansi=ansi)

    try:
        while True:
            try:
                raw_line = await asyncio.to_thread(
                    _read_prompt_line,
                    stdin,
                    stdout,
                    prompt=prompt_str,
                    is_tty=is_tty,
                )
            except KeyboardInterrupt:
                stdout.write("\n^C (type /exit or Ctrl+D to quit)\n")
                stdout.flush()
                continue

            if raw_line is None:
                break
            text = raw_line.strip()
            if not text:
                continue

            # Client-local terminal control commands ONLY
            lower_text = text.lower()
            if lower_text in ("/exit", "/quit"):
                break

            if lower_text == "/clear":
                if is_tty:
                    stdout.write("\033[2J\033[H")
                else:
                    stdout.write("---\n")
                stdout.flush()
                continue

            if lower_text == "/history" or lower_text.startswith("/history "):
                parts = text.split(maxsplit=1)
                n = int(parts[1]) if len(parts) > 1 and parts[1].strip().isdigit() else 20
                hist = await fetch_history(client, limit=n)
                for turn in hist.get("turns") or []:
                    stdout.write(format_turn_line(turn) + "\n")
                stdout.flush()
                continue

            if lower_text == "/attach" or lower_text.startswith("/attach "):
                parts = text.split(maxsplit=1)
                arg = parts[1].strip() if len(parts) > 1 else ""
                if not arg:
                    if pending_attachments:
                        stdout.write(f"Staged attachments: {', '.join(pending_attachments)}\n")
                    else:
                        stdout.write("No staged attachments. Usage: /attach <path|AT-ID>\n")
                    stdout.flush()
                    continue
                if arg.lower() == "clear":
                    pending_attachments.clear()
                    stdout.write("Cleared staged attachments.\n")
                    stdout.flush()
                    continue
                try:
                    resolved_atts = resolve_attachment_refs([arg])
                except FileNotFoundError as exc:
                    stderr.write(f"Error: {exc}\n")
                    stderr.flush()
                    continue
                pending_attachments.extend(resolved_atts)
                stdout.write(f"Attached: {', '.join(resolved_atts)}\n")
                stdout.flush()
                continue

            mode = default_mode
            inform_id = pending_inform_id
            # Map legacy /follow <msg> -> canonical Gateway /queue <msg>
            if lower_text.startswith("/follow "):
                text = "/queue " + text[len("/follow ") :].strip()
                mode = "prompt"
            elif lower_text == "/follow":
                text = "/queue"
                mode = "prompt"
            elif lower_text.startswith("/inform "):
                parts = text.split(maxsplit=2)
                if len(parts) >= 2:
                    inform_id = parts[1].strip()
                    text = parts[2].strip() if len(parts) > 2 else ""

            state.reset_for_turn()
            res, was_interrupted = await _dispatch_turn_interruptible(
                client,
                text=text,
                attachment_ids=pending_attachments,
                inform_id=inform_id,
                mode=mode,
                is_tty=is_tty,
            )
            if was_interrupted:
                await abort_active_turn(client)
                stderr.write("\n[aborted active turn]\n")
                stderr.flush()
                continue

            pending_inform_id = None
            pending_attachments = []

            if sse_task is not None and not state.seen_done:
                with suppress(TimeoutError):
                    await asyncio.wait_for(state.done_event.wait(), timeout=0.1)

            if res is not None and not state.streamed_deltas and not state.seen_done:
                reply = str(res.get("reply") or "")
                if reply:
                    is_slash = res.get("kind") == "slash_command" or isinstance(
                        res.get("slash_command"), dict
                    )
                    if is_slash:
                        raw_slash = res.get("slash_command")
                        cmd_name = (
                            str(raw_slash.get("command") or "/cmd")
                            if isinstance(raw_slash, dict)
                            else "/cmd"
                        )
                        state._write_slash_reply(cmd_name, reply, repl_mode=True)
                    else:
                        stdout.write(reply + ("\n" if not reply.endswith("\n") else ""))
                        stdout.flush()
    finally:
        if sse_task is not None:
            sse_task.cancel()
            with suppress(asyncio.CancelledError):
                await sse_task
    return 0


def resolve_principal_chat_token(
    explicit_token: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    callback_token_paths: Sequence[Path] | None = None,
) -> str:
    """Resolve auth token for principal-chat: explicit --token > host callback.token > PRINCIPAL_GATEWAY_TOKEN.

    Prefers the host-only ``0600`` desktop-bridge ``callback.token`` when readable on the host so
    Principal slash commands on ``POST /v1/chat/turns`` authenticate with ``principal_verified=True``.
    Falls back to ``PRINCIPAL_GATEWAY_TOKEN`` when ``callback.token`` is unavailable.
    """
    if explicit_token is not None:
        return explicit_token.strip()
    bridge_tok = resolve_bridge_callback_token(env=env, callback_token_paths=callback_token_paths)
    if bridge_tok:
        return bridge_tok
    return resolve_gateway_token(env=env)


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

    token = resolve_principal_chat_token(args.token)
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
        base_url=resolve_gateway_url(args.gateway_url),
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
