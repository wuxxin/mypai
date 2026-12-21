"""Offline unit tests for host-only interactive Principal-assisted capture (mypai-capture)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from dbus_fast import MessageType, Variant

from mypai.desktop import capture as cap_mod
from mypai.desktop.capture import (
    PORTAL_BUS_NAME,
    PORTAL_OBJECT_PATH,
    PORTAL_REQUEST_INTERFACE,
    PORTAL_SCREENSHOT_INTERACTIVE,
    PORTAL_SCREENSHOT_INTERFACE,
    CaptureCancelledError,
    CaptureError,
    SandboxForbiddenError,
    build_arg_parser,
    build_portal_screenshot_options,
    ensure_host_environment,
    parse_file_uri,
    request_interactive_screenshot,
    stage_capture_file,
    upload_capture_to_gateway,
)
from mypai.desktop.capture import main as capture_main


class _FakePortalBus:
    """In-memory mock of dbus_fast MessageBus for XDG Desktop Portal Screenshot tests."""

    def __init__(
        self,
        *,
        response_code: int = 0,
        response_uri: str | None = None,
        call_error: tuple[str, str] | None = None,
        unique_name: str = ":1.42",
    ) -> None:
        self.unique_name = unique_name
        self.response_code = response_code
        self.response_uri = response_uri
        self.call_error = call_error
        self.calls: list[Any] = []
        self.handlers: list[Any] = []
        self.disconnected = False

    def add_message_handler(self, handler: Any) -> None:
        self.handlers.append(handler)

    def remove_message_handler(self, handler: Any) -> None:
        if handler in self.handlers:
            self.handlers.remove(handler)

    def disconnect(self) -> None:
        self.disconnected = True

    async def call(self, msg: Any) -> Any:
        self.calls.append(msg)
        if msg.member in ("AddMatch", "RemoveMatch"):
            return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[])

        if (
            msg.destination == PORTAL_BUS_NAME
            and msg.path == PORTAL_OBJECT_PATH
            and msg.interface == PORTAL_SCREENSHOT_INTERFACE
            and msg.member == "Screenshot"
        ):
            if self.call_error is not None:
                return SimpleNamespace(
                    message_type=MessageType.ERROR,
                    error_name=self.call_error[0],
                    body=[self.call_error[1]],
                )
            opts = msg.body[1]
            token = opts["handle_token"].value
            sender_part = self.unique_name.lstrip(":").replace(".", "_")
            req_path = f"/org/freedesktop/portal/desktop/request/{sender_part}/{token}"

            # Schedule Response signal delivery right after Screenshot returns
            async def _emit() -> None:
                await asyncio.sleep(0.01)
                results: dict[str, Any] = {}
                if self.response_uri is not None:
                    results["uri"] = Variant("s", self.response_uri)
                sig = SimpleNamespace(
                    message_type=MessageType.SIGNAL,
                    interface=PORTAL_REQUEST_INTERFACE,
                    member="Response",
                    path=req_path,
                    body=[self.response_code, results],
                )
                for h in list(self.handlers):
                    h(sig)

            asyncio.create_task(_emit())
            return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[req_path])

        return SimpleNamespace(
            message_type=MessageType.ERROR,
            error_name="org.freedesktop.DBus.Error.UnknownMethod",
            body=["unexpected"],
        )


def test_interactive_security_invariants_and_no_silent_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert PORTAL_SCREENSHOT_INTERACTIVE is True

    opts = build_portal_screenshot_options("tok_123")
    assert opts["interactive"].signature == "b"
    assert opts["interactive"].value is True
    assert opts["handle_token"].value == "tok_123"

    # CLI must NEVER accept silent / non-interactive flags
    parser = build_arg_parser()
    for forbidden in ("--non-interactive", "--no-interactive", "--silent", "--interactive"):
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args([forbidden])
        assert exc_info.value.code == 2

    # Sandbox guard rejects SANDBOX / SANDBOX_NAME
    monkeypatch.delenv("SANDBOX", raising=False)
    monkeypatch.delenv("SANDBOX_NAME", raising=False)
    ensure_host_environment()

    monkeypatch.setenv("SANDBOX_NAME", "antigravity-gui")
    with pytest.raises(SandboxForbiddenError):
        ensure_host_environment()
    assert capture_main([]) == 3


def test_bin_mypai_capture_refuses_sandbox_in_shell() -> None:
    repo_root = Path(__file__).resolve().parent.parent.parent
    script = repo_root / "bin" / "mypai-capture"
    assert script.is_file()
    assert os.access(script, os.X_OK)

    env = dict(os.environ)
    env["SANDBOX"] = "1"
    proc = subprocess.run([str(script)], env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 3
    assert "host-only" in proc.stderr.lower()


@pytest.mark.asyncio
async def test_request_interactive_screenshot_happy_path_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SANDBOX", raising=False)
    monkeypatch.delenv("SANDBOX_NAME", raising=False)

    src_png = tmp_path / "Screenshot from 2026-12-21.png"
    src_png.write_bytes(b"\x89PNG\r\n\x1a\nportal-capture-bytes")
    file_uri = src_png.as_uri()

    bus = _FakePortalBus(response_code=0, response_uri=file_uri)

    uri, local_path = await request_interactive_screenshot(bus=bus, timeout=5.0)
    assert uri == file_uri
    assert local_path == src_png
    assert bus.handlers == []  # handler cleaned up
    assert bus.disconnected is False  # caller-provided bus not closed

    # Verify ordering: AddMatch BEFORE Screenshot, interactive=True enforced, RemoveMatch after
    members = [m.member for m in bus.calls]
    assert members == ["AddMatch", "Screenshot", "RemoveMatch"]
    screenshot_call = bus.calls[1]
    assert screenshot_call.body[1]["interactive"].value is True


@pytest.mark.asyncio
async def test_request_interactive_screenshot_cancel_and_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SANDBOX", raising=False)
    monkeypatch.delenv("SANDBOX_NAME", raising=False)

    cancel_bus = _FakePortalBus(response_code=1, response_uri=None)
    with pytest.raises(CaptureCancelledError, match="cancelled"):
        await request_interactive_screenshot(bus=cancel_bus, timeout=5.0)
    assert cancel_bus.handlers == []

    err_bus = _FakePortalBus(response_code=2, response_uri=None)
    with pytest.raises(CaptureError, match="response code 2"):
        await request_interactive_screenshot(bus=err_bus, timeout=5.0)

    dbus_err_bus = _FakePortalBus(
        call_error=("org.freedesktop.DBus.Error.ServiceUnknown", "portal missing")
    )
    with pytest.raises(CaptureError, match="portal missing"):
        await request_interactive_screenshot(bus=dbus_err_bus, timeout=5.0)


def test_parse_file_uri_staging_and_upload(tmp_path: Path) -> None:
    with pytest.raises(CaptureError):
        parse_file_uri("https://example.com/a.png")
    with pytest.raises(CaptureError):
        parse_file_uri(f"file://{tmp_path / 'does-not-exist.png'}")

    src_png = tmp_path / "shot.png"
    src_png.write_bytes(b"\x89PNG\r\n\x1a\nhello")
    assert parse_file_uri(src_png.as_uri()) == src_png

    staged = stage_capture_file(src_png, tmp_path / "nested" / "out.png")
    assert staged.is_file()
    assert staged.read_bytes() == b"\x89PNG\r\n\x1a\nhello"

    seen: list[tuple[str, str, bytes]] = []

    def _upload_handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (request.method, request.url.path, request.headers.get("authorization", "").encode())
        )
        assert b"image/png" in request.content
        return httpx.Response(
            201,
            json={
                "ok": True,
                "attachment": {
                    "id": "AT-0199test",
                    "filename": "out.png",
                    "mime_type": "image/png",
                },
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(_upload_handler), base_url="http://gateway")
    res = upload_capture_to_gateway(
        staged, gateway_url="http://gateway", token="gw-tok", http_client=client
    )
    assert res["attachment_id"] == "AT-0199test"
    assert seen == [("POST", "/v1/attachments", b"Bearer gw-tok")]
    client.close()


def test_capture_cli_end_to_end_and_cancel_exit_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("SANDBOX", raising=False)
    monkeypatch.delenv("SANDBOX_NAME", raising=False)

    src_png = tmp_path / "portal-shot.png"
    src_png.write_bytes(b"\x89PNG\r\n\x1a\ncli-bytes")
    out_png = tmp_path / "staged" / "final.png"

    async def _fake_request(*_a: Any, **_kw: Any) -> tuple[str, Path]:
        return src_png.as_uri(), src_png

    def _fake_upload(path: Path, **_kw: Any) -> dict[str, Any]:
        assert path == out_png
        return {"attachment_id": "AT-0199cli", "attachment": {"id": "AT-0199cli"}}

    monkeypatch.setattr(cap_mod, "request_interactive_screenshot", _fake_request)
    monkeypatch.setattr(cap_mod, "upload_capture_to_gateway", _fake_upload)
    monkeypatch.setattr(cap_mod, "resolve_attention_token", lambda *_a, **_kw: "tok")

    rc = capture_main(["--out", str(out_png), "--upload"])
    assert rc == 0
    assert out_png.is_file()
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["interactive"] is True
    assert payload["out"] == str(out_png)
    assert payload["attachment_id"] == "AT-0199cli"

    # Principal cancellation exits with code 2 and clear stderr message
    async def _fake_cancel(*_a: Any, **_kw: Any) -> tuple[str, Path]:
        raise CaptureCancelledError("Screenshot cancelled by Principal")

    monkeypatch.setattr(cap_mod, "request_interactive_screenshot", _fake_cancel)
    rc_cancel = capture_main([])
    assert rc_cancel == 2
    assert "cancelled" in capsys.readouterr().err.lower()
