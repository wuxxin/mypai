"""Host-only, opt-in Principal-assisted screenshot capture via GNOME XDG Desktop Portal.

Invokes ``org.freedesktop.portal.Screenshot.Screenshot`` over the host session
D-Bus with ``interactive = True`` unconditionally hardcoded so GNOME always
presents its interactive selection & confirmation dialog to the Principal.
Never exposes a silent or non-interactive capture mode, and refuses to execute
inside any sandbox.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import secrets
import shutil
import sys
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

import httpx

from mypai.defaults import (
    DEFAULT_GATEWAY_URL,
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    resolve_desktop_bridge_host_token,
    resolve_gateway_token,
)

PORTAL_BUS_NAME = "org.freedesktop.portal.Desktop"
PORTAL_OBJECT_PATH = "/org/freedesktop/portal/desktop"
PORTAL_SCREENSHOT_INTERFACE = "org.freedesktop.portal.Screenshot"
PORTAL_REQUEST_INTERFACE = "org.freedesktop.portal.Request"
DBUS_BUS_NAME = "org.freedesktop.DBus"
DBUS_OBJECT_PATH = "/org/freedesktop/DBus"
DBUS_INTERFACE = "org.freedesktop.DBus"
PORTAL_RESPONSE_MATCH_RULE = (
    f"type='signal',sender='{PORTAL_BUS_NAME}',"
    f"interface='{PORTAL_REQUEST_INTERFACE}',member='Response'"
)

# Security invariant: interactive portal confirmation is unconditionally True.
PORTAL_SCREENSHOT_INTERACTIVE: Literal[True] = True
DEFAULT_CAPTURE_TIMEOUT_SECONDS = 120.0

__all__ = [
    "CaptureCancelledError",
    "CaptureError",
    "DEFAULT_CAPTURE_TIMEOUT_SECONDS",
    "PORTAL_BUS_NAME",
    "PORTAL_OBJECT_PATH",
    "PORTAL_REQUEST_INTERFACE",
    "PORTAL_RESPONSE_MATCH_RULE",
    "PORTAL_SCREENSHOT_INTERACTIVE",
    "PORTAL_SCREENSHOT_INTERFACE",
    "SandboxForbiddenError",
    "build_portal_screenshot_options",
    "main",
    "parse_file_uri",
    "request_interactive_screenshot",
    "resolve_capture_token",
    "stage_capture_file",
    "upload_capture_to_gateway",
]


def resolve_capture_token(
    explicit_token: str = "",
    *,
    allow_kpxc_fallback: bool = True,
) -> str:
    """Resolve Gateway auth token: explicit arg > MYPAI_TOKEN_DESKTOP_BRIDGE > MYPAI_GATEWAY_TOKEN > host kpxc."""
    cleaned = explicit_token.strip()
    if cleaned:
        return cleaned
    for key in ("MYPAI_TOKEN_DESKTOP_BRIDGE", "MYPAI_GATEWAY_TOKEN"):
        env_tok = os.environ.get(key, "").strip()
        if env_tok:
            return env_tok
    if allow_kpxc_fallback:
        return resolve_desktop_bridge_host_token() or resolve_gateway_token()
    return ""


class CaptureError(RuntimeError):
    """Base error for Principal-assisted capture failures."""


class CaptureCancelledError(CaptureError):
    """Raised when the Principal cancels the interactive GNOME screenshot dialog."""


class SandboxForbiddenError(CaptureError):
    """Raised when ``mypai-capture`` is invoked inside a sandboxed environment."""


def _unwrap_variant(value: Any) -> Any:
    while hasattr(value, "signature") and hasattr(value, "value"):
        value = value.value
    return value


def ensure_host_environment() -> None:
    """Enforce that ``mypai-capture`` runs strictly on the host (never inside a sandbox)."""
    sandbox = (os.environ.get("SANDBOX") or os.environ.get("SANDBOX_NAME") or "").strip()
    if sandbox:
        raise SandboxForbiddenError(
            f"mypai-capture is host-only and cannot run inside sandbox '{sandbox}'"
        )


def build_portal_screenshot_options(handle_token: str) -> dict[str, Any]:
    """Build XDG Portal Screenshot options with ``interactive=True`` unconditionally hardcoded."""
    from dbus_fast import Variant

    return {
        "handle_token": Variant("s", handle_token),
        "interactive": Variant("b", True),
    }


def parse_file_uri(uri: str) -> Path:
    """Convert a ``file://`` URI returned by XDG Desktop Portal into a validated local Path."""
    cleaned = uri.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme != "file" or not parsed.path:
        raise CaptureError(f"Portal returned unsupported screenshot URI: {uri!r}")
    if parsed.netloc not in ("", "localhost"):
        raise CaptureError(f"Portal returned non-local screenshot URI: {uri!r}")
    local_path = Path(unquote(parsed.path))
    if not local_path.is_file():
        raise CaptureError(f"Captured screenshot file does not exist: {local_path}")
    return local_path


async def _connect_session_bus() -> Any:
    from dbus_fast.aio import MessageBus

    return await MessageBus().connect()


async def request_interactive_screenshot(
    *,
    bus: Any | None = None,
    bus_factory: Callable[[], Awaitable[Any]] | None = None,
    timeout: float = DEFAULT_CAPTURE_TIMEOUT_SECONDS,
) -> tuple[str, Path]:
    """Invoke ``org.freedesktop.portal.Screenshot.Screenshot`` with ``interactive=True``.

    Waits for the portal ``org.freedesktop.portal.Request.Response`` signal and
    returns ``(uri, local_path)``. Raises ``CaptureCancelledError`` when the
    Principal cancels the portal dialog (``response == 1``).
    """
    ensure_host_environment()

    from dbus_fast import Message, MessageType

    eff_timeout = max(1.0, float(timeout))
    active_bus = bus
    owns_bus = False
    match_added = False
    handler_added = False
    loop = asyncio.get_running_loop()
    response_future: asyncio.Future[tuple[int, dict[str, Any]]] = loop.create_future()

    handle_token = f"mypai_capture_{secrets.token_hex(8)}"
    accepted_paths: set[str] = set()

    def _on_message(msg: Any) -> bool | None:
        if response_future.done():
            return None
        if getattr(msg, "message_type", None) != MessageType.SIGNAL:
            return None
        if getattr(msg, "interface", None) != PORTAL_REQUEST_INTERFACE:
            return None
        if getattr(msg, "member", None) != "Response":
            return None
        path = str(getattr(msg, "path", "") or "")
        if accepted_paths and path not in accepted_paths:
            return None
        body = getattr(msg, "body", None) or []
        if len(body) < 2:
            return None
        resp_code = int(_unwrap_variant(body[0]))
        raw_results = body[1] if isinstance(body[1], dict) else {}
        results = {str(k): _unwrap_variant(v) for k, v in raw_results.items()}
        response_future.set_result((resp_code, results))
        return None

    try:
        if active_bus is None:
            factory = bus_factory or _connect_session_bus
            active_bus = await asyncio.wait_for(factory(), timeout=min(10.0, eff_timeout))
            owns_bus = True

        unique_name = str(getattr(active_bus, "unique_name", "") or "").strip()
        if unique_name:
            sender_part = unique_name.lstrip(":").replace(".", "_")
            accepted_paths.add(
                f"/org/freedesktop/portal/desktop/request/{sender_part}/{handle_token}"
            )

        # Subscribe to Response BEFORE calling Screenshot to eliminate signal races.
        add_match_msg = Message(
            destination=DBUS_BUS_NAME,
            path=DBUS_OBJECT_PATH,
            interface=DBUS_INTERFACE,
            member="AddMatch",
            signature="s",
            body=[PORTAL_RESPONSE_MATCH_RULE],
        )
        add_reply = await asyncio.wait_for(active_bus.call(add_match_msg), timeout=5.0)
        if getattr(add_reply, "message_type", None) == MessageType.METHOD_RETURN:
            match_added = True

        active_bus.add_message_handler(_on_message)
        handler_added = True

        options = build_portal_screenshot_options(handle_token)
        # Double-check invariant before dispatching over D-Bus
        if _unwrap_variant(options.get("interactive")) is not True:
            raise CaptureError("Refusing non-interactive screenshot request")

        call_msg = Message(
            destination=PORTAL_BUS_NAME,
            path=PORTAL_OBJECT_PATH,
            interface=PORTAL_SCREENSHOT_INTERFACE,
            member="Screenshot",
            signature="sa{sv}",
            body=["", options],
        )
        call_reply = await asyncio.wait_for(active_bus.call(call_msg), timeout=10.0)
        if getattr(call_reply, "message_type", None) != MessageType.METHOD_RETURN:
            err_name = str(getattr(call_reply, "error_name", "") or "D-Bus error")
            err_body = getattr(call_reply, "body", None) or []
            detail = str(err_body[0]) if err_body else err_name
            raise CaptureError(f"Portal Screenshot call failed ({err_name}): {detail}")

        reply_body = getattr(call_reply, "body", None) or []
        if reply_body and isinstance(reply_body[0], str) and reply_body[0].strip():
            accepted_paths.add(reply_body[0].strip())

        try:
            response_code, results = await asyncio.wait_for(response_future, timeout=eff_timeout)
        except TimeoutError as exc:
            raise CaptureError(
                f"Timed out waiting {eff_timeout:.0f}s for Principal screenshot confirmation"
            ) from exc

        if response_code == 1:
            raise CaptureCancelledError("Screenshot cancelled by Principal")
        if response_code != 0:
            raise CaptureError(f"Portal screenshot failed with response code {response_code}")

        raw_uri = results.get("uri")
        if not isinstance(raw_uri, str) or not raw_uri.strip():
            raise CaptureError("Portal screenshot succeeded without returning a file URI")
        uri = raw_uri.strip()
        local_path = parse_file_uri(uri)
        return uri, local_path
    finally:
        if active_bus is not None:
            if handler_added and hasattr(active_bus, "remove_message_handler"):
                with contextlib.suppress(Exception):
                    active_bus.remove_message_handler(_on_message)
            if match_added:
                with contextlib.suppress(Exception):
                    rem_msg = Message(
                        destination=DBUS_BUS_NAME,
                        path=DBUS_OBJECT_PATH,
                        interface=DBUS_INTERFACE,
                        member="RemoveMatch",
                        signature="s",
                        body=[PORTAL_RESPONSE_MATCH_RULE],
                    )
                    await asyncio.wait_for(active_bus.call(rem_msg), timeout=2.0)
            if owns_bus and hasattr(active_bus, "disconnect"):
                with contextlib.suppress(Exception):
                    active_bus.disconnect()


def stage_capture_file(source_path: Path, dest_path: Path) -> Path:
    """Atomically copy a confirmed screenshot PNG to ``dest_path``."""
    target = dest_path.expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".capture.", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as dst, source_path.open("rb") as src:
            shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(tmp_name, target)
        return target
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def upload_capture_to_gateway(
    png_path: Path,
    *,
    gateway_url: str = DEFAULT_GATEWAY_URL,
    token: str = "",
    http_client: httpx.Client | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Upload captured PNG to Principal Gateway ``POST /v1/attachments`` and return attachment info."""
    if not png_path.is_file():
        raise CaptureError(f"Capture file not found for upload: {png_path}")

    data = png_path.read_bytes()
    if not data:
        raise CaptureError(f"Capture file is empty: {png_path}")

    headers = {"Authorization": f"Bearer {token.strip()}"} if token.strip() else {}
    owns_client = http_client is None
    client = http_client or httpx.Client(base_url=gateway_url.rstrip("/"), timeout=timeout)
    try:
        resp = client.post(
            "/v1/attachments",
            files={"file": (png_path.name or "capture.png", data, "image/png")},
            headers=headers,
        )
    except Exception as exc:
        raise CaptureError(f"Gateway attachment upload failed: {exc}") from exc
    finally:
        if owns_client:
            client.close()

    if resp.status_code >= 400:
        detail = resp.text[:240].strip()
        with contextlib.suppress(Exception):
            err_json = resp.json()
            if isinstance(err_json, dict) and err_json.get("error"):
                detail = str(err_json["error"])
        raise CaptureError(
            f"Gateway POST /v1/attachments returned HTTP {resp.status_code}: {detail}"
        )

    body = resp.json()
    if not isinstance(body, dict):
        raise CaptureError("Gateway POST /v1/attachments returned non-object JSON")

    att_obj = body.get("attachment") if isinstance(body.get("attachment"), dict) else {}
    attachment_id = body.get("attachment_id") or att_obj.get("id") or body.get("id")
    if not isinstance(attachment_id, str) or not attachment_id.strip():
        raise CaptureError("Gateway POST /v1/attachments response missing attachment_id")

    return {
        "attachment_id": attachment_id.strip(),
        "attachment": att_obj or body,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser (strictly zero silent/non-interactive flags)."""
    parser = argparse.ArgumentParser(
        description=(
            "Opt-in host-only Principal-assisted GNOME screenshot capture "
            "(always interactive via org.freedesktop.portal.Screenshot)"
        )
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Optional output path to copy/stage the confirmed PNG screenshot",
    )
    parser.add_argument(
        "--upload",
        action="store_true",
        help="Upload confirmed PNG to Principal Gateway POST /v1/attachments and return attachment_id",
    )
    parser.add_argument(
        "--gateway-url",
        default=os.environ.get("PRINCIPAL_GATEWAY_URL", DEFAULT_GATEWAY_URL),
        help="Principal Gateway base URL (used with --upload)",
    )
    parser.add_argument(
        "--token",
        default="",
        help="Optional explicit Bearer token for --upload",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_CAPTURE_TIMEOUT_SECONDS,
        help="Seconds to wait for Principal interactive portal confirmation",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        uri, captured_path = asyncio.run(request_interactive_screenshot(timeout=args.timeout))
        staged_path: Path | None = None
        if args.out:
            staged_path = stage_capture_file(captured_path, Path(args.out))

        result: dict[str, Any] = {
            "ok": True,
            "interactive": True,
            "uri": uri,
            "path": str(staged_path or captured_path),
            "source_path": str(captured_path),
        }
        if staged_path is not None:
            result["out"] = str(staged_path)

        if args.upload:
            token = resolve_capture_token(args.token)
            upload_res = upload_capture_to_gateway(
                staged_path or captured_path,
                gateway_url=args.gateway_url,
                token=token,
            )
            result["attachment_id"] = upload_res["attachment_id"]
            result["attachment"] = upload_res["attachment"]

        print(json.dumps(result, indent=2))
        return 0
    except CaptureCancelledError as exc:
        print(f"cancelled: {exc}", file=sys.stderr)
        return 2
    except SandboxForbiddenError as exc:
        print(f"forbidden: {exc}", file=sys.stderr)
        return 3
    except CaptureError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
