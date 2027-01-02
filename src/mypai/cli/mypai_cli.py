"""Unified MyPAI Control-Plane CLI (``bin/mypai``).

Single typed entrypoint for all Principal I/O, Chat Starters & History, Work Board,
Workflow wakes, PIM, Presence, Pricing, System Ops, and LifeOS maintenance commands —
eliminating fragmented wrappers and raw HTTP/curl glue in Dagu workflows and skills.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx

from mypai.cli.common import resolve_dagu_cli_context
from mypai.defaults import (
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    resolve_gateway_token,
    resolve_gateway_url,
)
from mypai.http_clients import build_gateway_headers
from mypai.prompts import load_prompt_asset

_TOP_LEVEL_HELP = """\
usage: mypai <command> [subcommand] [options...]

Unified MyPAI Control-Plane CLI.

commands:
  inform      Send a principal inform notification (POST /v1/informs)
  ask         Ask the principal a structured or free-text question (POST /v1/asks)
  approval    Request an explicit principal approval decision (POST /v1/approvals)
  chat        Chat operations: starter, turns
  board       Work Board operations: summary, authorize, complete, intake, plan,
              build, verify-deterministic, verify-audit, ship, list-ideas,
              dedup-ideas, verify-all
  workflow    Workflow callbacks: wake (--target hitl|board)
  pim         Local/Gateway PIM operations (status, sync, snapshot, recap, mail, cal, contacts)
  presence    Presence & routing controls: routing <auto|desktop|mobile|dnd>
  pricing     SSOT model pricing checker: check [--fetch] [--report-gateway]
  lifeos      LifeOS maintenance: harvest, prune
  system      Gateway system operations: health, upgrade, restart
"""

_BOARD_STAGE_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "authorize",
        "complete",
        "intake",
        "plan",
        "build",
        "verify-deterministic",
        "verify-audit",
        "ship",
        "list-ideas",
        "dedup-ideas",
        "verify-all",
    }
)


def _read_optional_text(inline: str | None, file_path: str | None) -> tuple[str, int]:
    text = inline or ""
    if file_path:
        if file_path == "-":
            text = sys.stdin.read().strip()
        else:
            try:
                text = Path(file_path).expanduser().read_text(encoding="utf-8").strip()
            except OSError as exc:
                print(f"Error reading '{file_path}': {exc}", file=sys.stderr)
                return "", 2
    elif text == "-":
        text = sys.stdin.read().strip()
    return text, 0


def _gateway_request(
    method: str,
    path: str,
    *,
    gateway_url: str | None = None,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    require_auth: bool = True,
    idempotency_key: str | None = None,
    client: httpx.Client | None = None,
) -> tuple[dict[str, Any] | None, int]:
    base_url = resolve_gateway_url(gateway_url)
    token = resolve_gateway_token()
    if require_auth and not token:
        print("Error: MYPAI_GATEWAY_TOKEN is not set", file=sys.stderr)
        return None, 1
    headers = build_gateway_headers(
        bearer_token=token if require_auth else "",
        idempotency_key=idempotency_key,
    )
    url = f"{base_url}{path}"
    try:
        if client is not None:
            resp = client.request(
                method,
                url,
                params=params,
                json=json_body,
                headers=headers,
                timeout=timeout,
            )
        else:
            with httpx.Client(timeout=timeout) as owned:
                resp = owned.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
    except httpx.HTTPError as exc:
        print(f"Error connecting to Gateway ({url}): {exc}", file=sys.stderr)
        return None, 1

    if resp.status_code >= 400:
        detail = resp.text.strip()[:500]
        print(f"Gateway HTTP {resp.status_code}: {detail}", file=sys.stderr)
        return None, 1

    try:
        data = resp.json() if resp.content else {"ok": True}
    except ValueError:
        data = {"ok": True, "text": resp.text}
    if not isinstance(data, dict):
        data = {"ok": True, "data": data}
    return data, 0


def _cmd_chat(argv: list[str], *, client: httpx.Client | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mypai chat", description="Gateway chat operations")
    sub = parser.add_subparsers(dest="chat_cmd", required=True)

    p_starter = sub.add_parser(
        "starter",
        help="Open or continue a proactive conversation starter (POST /v1/chat/starters)",
    )
    p_starter.add_argument("--topic", required=True, help="Starter topic key (e.g. morning-brief)")
    p_starter.add_argument(
        "--prompt-asset",
        default=None,
        help="Prompt asset filename under $MYPAI_PROMPTS_DIR (e.g. morning-brief.md)",
    )
    p_starter.add_argument(
        "--prompt-file",
        default=None,
        help="Explicit prompt file path (overrides --prompt-asset)",
    )
    p_starter.add_argument(
        "--fallback-prompt",
        default="",
        help="Fallback prompt text when --prompt-asset/--prompt-file is absent",
    )
    p_starter.add_argument(
        "--context",
        default=None,
        help="Pre-assembled context text (use '-' for stdin)",
    )
    p_starter.add_argument(
        "--context-file",
        default=None,
        help="Read pre-assembled context from file (use '-' for stdin)",
    )
    p_starter.add_argument(
        "--context-heading",
        default="## Pre-Assembled Local Context",
        help="Markdown heading separating prompt and pre-assembled context",
    )
    p_starter.add_argument(
        "--preferred-if-unsure",
        choices=("signal", "desktop", "webui", "console"),
        default="signal",
        help="Fallback channel when presence is uncertain (default: signal)",
    )
    p_starter.add_argument(
        "--inactivity-threshold",
        type=int,
        default=7200,
        help="Inactivity window in seconds for session continuity (default: 7200)",
    )
    p_starter.add_argument(
        "--urgency",
        choices=("low", "normal", "urgent"),
        default="normal",
        help="Starter urgency (default: normal)",
    )
    p_starter.add_argument("--from-dagu", action="store_true", help="Attach Dagu workflow source")
    p_starter.add_argument(
        "--source", default=None, help="Origin tag (e.g. workflow:morning-brief)"
    )
    p_starter.add_argument("--gateway-url", default=None, help="Gateway base URL override")
    p_starter.add_argument("--timeout", type=float, default=150.0, help="HTTP timeout in seconds")

    p_turns = sub.add_parser("turns", help="Query persisted chat history (GET /v1/chat/turns)")
    p_turns.add_argument("--session-id", default=None, help="Filter by session_id")
    p_turns.add_argument("--q", default=None, help="Substring/keyword search query")
    p_turns.add_argument("--before-id", type=int, default=None, help="Pagination cursor turn ID")
    p_turns.add_argument("--limit", type=int, default=50, help="Maximum turns to return")
    p_turns.add_argument("--gateway-url", default=None, help="Gateway base URL override")
    p_turns.add_argument("--timeout", type=float, default=DEFAULT_HTTP_TIMEOUT_SECONDS)

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.chat_cmd == "starter":
        prompt_text = ""
        if args.prompt_file:
            p = Path(args.prompt_file).expanduser()
            if p.is_file():
                prompt_text = p.read_text(encoding="utf-8").strip()
            else:
                prompt_text = args.fallback_prompt.strip()
        elif args.prompt_asset:
            try:
                prompt_text = load_prompt_asset(args.prompt_asset).strip()
            except FileNotFoundError:
                prompt_text = args.fallback_prompt.strip()
        elif args.fallback_prompt:
            prompt_text = args.fallback_prompt.strip()

        ctx_text, rc = _read_optional_text(args.context, args.context_file)
        if rc != 0:
            return rc

        parts: list[str] = []
        if prompt_text:
            parts.append(prompt_text)
        if ctx_text:
            if parts:
                parts.append("---")
            if args.context_heading:
                parts.append(f"{args.context_heading}\n\n{ctx_text}")
            else:
                parts.append(ctx_text)
        precomputed = "\n\n".join(parts).strip()
        if not precomputed:
            print(
                "Error: provide --prompt-asset, --prompt-file, --fallback-prompt, or --context",
                file=sys.stderr,
            )
            return 2

        dagu_ctx = (
            resolve_dagu_cli_context(default_step="starter", env=os.environ)
            if args.from_dagu
            else None
        )
        source = (
            (args.source or "").strip()
            or (dagu_ctx.source if dagu_ctx is not None else "")
            or f"cli:{args.topic}"
        )
        payload: dict[str, Any] = {
            "topic": args.topic,
            "precomputed_context": precomputed,
            "preferred_if_unsure": args.preferred_if_unsure,
            "inactivity_threshold_seconds": max(0, int(args.inactivity_threshold)),
            "urgency": args.urgency,
            "source": source,
        }
        data, status = _gateway_request(
            "POST",
            "/v1/chat/starters",
            gateway_url=args.gateway_url,
            json_body=payload,
            timeout=float(args.timeout),
            idempotency_key=dagu_ctx.idempotency_key if dagu_ctx is not None else None,
            client=client,
        )
        if status != 0 or data is None:
            return status or 1
        print(json.dumps(data, ensure_ascii=False))
        return 0

    if args.chat_cmd == "turns":
        params: dict[str, Any] = {"limit": max(1, min(int(args.limit), 500))}
        if args.session_id:
            params["session_id"] = args.session_id
        if args.q:
            params["q"] = args.q
        if args.before_id is not None:
            params["before_id"] = args.before_id
        data, status = _gateway_request(
            "GET",
            "/v1/chat/turns",
            gateway_url=args.gateway_url,
            params=params,
            timeout=float(args.timeout),
            client=client,
        )
        if status != 0 or data is None:
            return status or 1
        print(json.dumps(data, ensure_ascii=False))
        return 0

    return 2


def _cmd_board(argv: list[str], *, client: httpx.Client | None = None) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(
            "usage: mypai board <summary|authorize|complete|intake|plan|build|"
            "verify-deterministic|verify-audit|ship|list-ideas|dedup-ideas|verify-all> [args...]"
        )
        return 0 if argv else 2

    subcmd, rest = argv[0], argv[1:]
    if subcmd == "summary":
        parser = argparse.ArgumentParser(
            prog="mypai board summary",
            description="Fetch Work Board & Gateway summary (GET /v1/board/summary)",
        )
        parser.add_argument("--gateway-url", default=None, help="Gateway base URL override")
        parser.add_argument("--timeout", type=float, default=10.0, help="HTTP timeout in seconds")
        parser.add_argument("--json", action="store_true", help="Emit JSON output (default)")
        try:
            args = parser.parse_args(rest)
        except SystemExit as exc:
            return int(exc.code) if isinstance(exc.code, int) else 2
        data, status = _gateway_request(
            "GET",
            "/v1/board/summary",
            gateway_url=args.gateway_url,
            timeout=float(args.timeout),
            client=client,
        )
        if status != 0 or data is None:
            return status or 1
        print(json.dumps(data, ensure_ascii=False))
        return 0

    if subcmd in _BOARD_STAGE_SUBCOMMANDS:
        from mypai.cli.board_stage import main as board_stage_main

        return int(board_stage_main([subcmd, *rest]))

    print(f"mypai board: unknown subcommand '{subcmd}'", file=sys.stderr)
    return 2


def _cmd_workflow(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print("usage: mypai workflow wake [args...]")
        return 0 if argv else 2
    subcmd, rest = argv[0], argv[1:]
    if subcmd == "wake":
        from mypai.cli.board_stage import main as board_stage_main

        return int(board_stage_main(["wake", *rest]))
    print(f"mypai workflow: unknown subcommand '{subcmd}'", file=sys.stderr)
    return 2


def _cmd_presence(argv: list[str], *, client: httpx.Client | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mypai presence",
        description="Presence and routing controls",
    )
    sub = parser.add_subparsers(dest="presence_cmd", required=True)
    p_routing = sub.add_parser(
        "routing",
        help="Update Principal notification routing mode (POST /v1/presence/routing)",
    )
    p_routing.add_argument("mode", choices=("auto", "desktop", "mobile", "dnd"))
    p_routing.add_argument("--gateway-url", default=None, help="Gateway base URL override")
    p_routing.add_argument("--timeout", type=float, default=15.0)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.presence_cmd == "routing":
        data, status = _gateway_request(
            "POST",
            "/v1/presence/routing",
            gateway_url=args.gateway_url,
            json_body={"mode": args.mode},
            timeout=float(args.timeout),
            client=client,
        )
        if status != 0 or data is None:
            return status or 1
        print(json.dumps(data, ensure_ascii=False))
        return 0
    return 2


def _cmd_lifeos(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print("usage: mypai lifeos <harvest|prune> [args...]")
        return 0 if argv else 2
    subcmd, rest = argv[0], argv[1:]
    if subcmd == "harvest":
        from mypai.cli.signal_harvest import main as harvest_main

        return int(harvest_main(rest))
    if subcmd == "prune":
        from mypai.maintenance.prune import main as prune_main

        return int(prune_main(rest))
    print(f"mypai lifeos: unknown subcommand '{subcmd}'", file=sys.stderr)
    return 2


def _cmd_system(argv: list[str], *, client: httpx.Client | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mypai system",
        description="Gateway system health, upgrade, and service restart commands",
    )
    sub = parser.add_subparsers(dest="sys_cmd", required=True)

    p_health = sub.add_parser("health", help="Check Gateway health (GET /health)")
    p_health.add_argument("--gateway-url", default=None)
    p_health.add_argument("--timeout", type=float, default=10.0)

    p_upgrade = sub.add_parser(
        "upgrade",
        help="Request Principal-approved host upgrade (POST /v1/system/upgrade)",
    )
    p_upgrade.add_argument(
        "--target",
        choices=("mypai", "signal", "syncthing", "local-inference", "all"),
        default="mypai",
    )
    p_upgrade.add_argument("--gateway-url", default=None)
    p_upgrade.add_argument("--timeout", type=float, default=30.0)

    p_restart = sub.add_parser(
        "restart",
        help="Request Principal-approved host service restart (POST /v1/system/restart)",
    )
    p_restart.add_argument("unit", help="Target systemd unit (e.g. mypai-gateway.service)")
    p_restart.add_argument("--gateway-url", default=None)
    p_restart.add_argument("--timeout", type=float, default=30.0)

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.sys_cmd == "health":
        data, status = _gateway_request(
            "GET",
            "/health",
            gateway_url=args.gateway_url,
            timeout=float(args.timeout),
            require_auth=False,
            client=client,
        )
        if status != 0 or data is None:
            return status or 1
        print(json.dumps(data, ensure_ascii=False))
        return 0

    if args.sys_cmd == "upgrade":
        data, status = _gateway_request(
            "POST",
            "/v1/system/upgrade",
            gateway_url=args.gateway_url,
            json_body={"target": args.target},
            timeout=float(args.timeout),
            client=client,
        )
        if status != 0 or data is None:
            return status or 1
        print(json.dumps(data, ensure_ascii=False))
        return 0

    if args.sys_cmd == "restart":
        data, status = _gateway_request(
            "POST",
            "/v1/system/restart",
            gateway_url=args.gateway_url,
            json_body={"unit": args.unit},
            timeout=float(args.timeout),
            client=client,
        )
        if status != 0 or data is None:
            return status or 1
        print(json.dumps(data, ensure_ascii=False))
        return 0

    return 2


def main(
    argv: Sequence[str] | None = None,
    *,
    client: httpx.Client | None = None,
) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(_TOP_LEVEL_HELP.rstrip())
        return 0 if args else 2

    cmd, rest = args[0], args[1:]

    if cmd == "inform":
        from mypai.cli.principal_io import main_inform

        return int(main_inform(rest))
    if cmd == "ask":
        from mypai.cli.principal_io import main_ask

        return int(main_ask(rest))
    if cmd == "approval":
        from mypai.cli.principal_io import main_approval

        return int(main_approval(rest))
    if cmd == "chat":
        return _cmd_chat(rest, client=client)
    if cmd == "board":
        return _cmd_board(rest, client=client)
    if cmd == "workflow":
        return _cmd_workflow(rest)
    if cmd == "pim":
        from mypai.cli.local_pim import main as pim_main

        return int(pim_main(rest))
    if cmd == "presence":
        return _cmd_presence(rest, client=client)
    if cmd == "pricing":
        from mypai.pricing import main as pricing_main

        return int(pricing_main(rest))
    if cmd == "lifeos":
        return _cmd_lifeos(rest)
    if cmd == "system":
        return _cmd_system(rest, client=client)

    print(f"mypai: unknown command '{cmd}' (run 'mypai --help')", file=sys.stderr)
    return 2


__all__ = ["main"]


if __name__ == "__main__":
    raise SystemExit(main())
