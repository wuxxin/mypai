"""Hermetic regression tests for Milestone 23 Wave 3 architecture, split-brain & hygiene fixes."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from starlette.testclient import TestClient

from mypai.cli.common import resolve_llm_bin, sanitize_slug
from mypai.cli.omp_call import _collect_system_prompt, parse_args
from mypai.defaults import resolve_desktop_bridge_token
from mypai.desktop.audio_capture import DictationTranscriptionClient
from mypai.desktop.bridge import DesktopBridgeService
from mypai.desktop.console import FOCUS_TARGET_TO_NEXT, build_console_next_path
from mypai.gateway.api import create_http_app
from mypai.gateway.app import build_app
from mypai.gateway.chat_memory import STATE_KEY_FRICTION_CAPTURE
from mypai.gateway.config import GatewayConfig
from mypai.gateway.events import UiEventBus
from mypai.gateway.routes.telemetry import build_telemetry_routes
from mypai.gateway.routes.ui_sessions import build_ui_sessions_routes
from mypai.gateway.ui_auth import UiAuthManager
from mypai.gateway.voice_notes import VoiceNoteRouter

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


@pytest.mark.asyncio
async def test_arch_a2_a5_voice_notes_accepts_device_audionotes_and_uses_local_media_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ch. 4 ~/device/*/audionotes paths are allowlisted and transcription sends X-MyPAI-Call-Id."""
    lifeos_dir = tmp_path / "lifeos"
    cfg_dir = lifeos_dir / "USER" / "CONFIG"
    cfg_dir.mkdir(parents=True)
    audionotes_dir = tmp_path / "device" / "dot" / "audionotes"
    audionotes_dir.mkdir(parents=True)
    sample_wav = audionotes_dir / "note1.wav"
    sample_wav.write_bytes(b"RIFF\x00\x00\x00\x00WAVEfmt ")

    (cfg_dir / "storage.yml").write_text(
        f"device_audionotes_globs:\n  - {tmp_path}/device/*/audionotes\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("LIFEOS_CWD", str(lifeos_dir))

    seen_headers: list[dict[str, str]] = []
    seen_paths: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        seen_headers.append(dict(request.headers))
        return httpx.Response(200, json={"text": "weight 79.2", "raw_text": "weight 79.2"})

    http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        base_url="http://router",
    )
    try:
        cfg = GatewayConfig(router_base_url="http://router/v1")
        router = VoiceNoteRouter(cfg, http_client=http_client)

        # _effective_audio_roots must include storage.yml audionote roots
        roots = router._effective_audio_roots()
        assert audionotes_dir.resolve() in roots

        # process_audio_file accepts file inside ~/device/*/audionotes cleanly (no PermissionError)
        safe = router._resolve_safe_audio_path(str(sample_wav), enforce_roots=True)
        assert safe == sample_wav.resolve()

        # transcribe_audio_bytes delegates to LocalMediaClient.dictate_audio with X-MyPAI-Call-Id
        transcript = await router.transcribe_audio_bytes(
            sample_wav.read_bytes(),
            filename="note1.wav",
            call_id="CL-test-dictation-01",
        )
        assert transcript == "weight 79.2"
        assert seen_paths == ["/v1/audio/dictations"]
        assert seen_headers[-1].get("x-mypai-call-id") == "CL-test-dictation-01"

        # DictationTranscriptionClient also reuses LocalMediaClient and propagates X-MyPAI-Call-Id
        desktop_client = DictationTranscriptionClient(
            router_base_url="http://router/v1",
            http_client=http_client,
        )
        res = await desktop_client.transcribe_wav(sample_wav, call_id="CL-test-dictation-02")
        assert res.text == "weight 79.2"
        assert seen_paths[-1] == "/v1/audio/dictations"
        assert seen_headers[-1].get("x-mypai-call-id") == "CL-test-dictation-02"
    finally:
        await http_client.aclose()


def test_arch_a3_preferences_host_authoritative_max_font_scale_140_and_no_color_scheme() -> None:
    """Host bridge is authoritative on read for host-owned keys; MAX_FONT_SCALE=140; no color_scheme."""

    class _FakeDb:
        def __init__(self) -> None:
            self.kv: dict[str, Any] = {
                "ui_preferences": {
                    "theme": "light",
                    "font_scale": 100,
                    "default_console_mode": "half",
                    "bauchbinde_enabled": False,
                    "bauchbinde_source": "~/stale.txt",
                    "bauchbinde_interval_seconds": 30,
                    "bauchbinde_duration_ms": 6000,
                    "default_audio_player": "vlc",
                }
            }

        async def get_state(self, key: str, default: Any = None) -> Any:
            return self.kv.get(key, default)

        async def set_state(self, key: str, value: Any) -> None:
            self.kv[key] = value

    class _LiveHostBridge:
        def __init__(self) -> None:
            self.state: dict[str, Any] = {
                "half_console_position": "left",
                "default_console_mode": "full",
                "show_myinfo": True,
                "show_net_disk": False,
                "hide_activities_button": True,
                "myinfo_position": "left",
                "mypai_position": "right",
                "myinfo_refresh_seconds": 3,
                "bauchbinde_enabled": True,
                "bauchbinde_source": "~/live-from-prefs.txt",
                "bauchbinde_interval_seconds": 45,
                "bauchbinde_duration_ms": 8000,
                "theme": "dark",
                "font_scale": 120,
                "focus_halo": False,
                "default_audio_player": "spotify",
            }
            self.patches: list[dict[str, Any]] = []

        async def get_preferences(self) -> tuple[int, dict[str, Any]]:
            return 200, {"ok": True, "preferences": dict(self.state)}

        async def patch_preferences(self, updates: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            self.patches.append(dict(updates))
            self.state.update(updates)
            return 200, {"ok": True, "preferences": dict(self.state)}

    db = _FakeDb()
    bridge = _LiveHostBridge()
    cfg = GatewayConfig()
    auth_mgr = UiAuthManager(db=None, ui_password="pw-1", username=cfg.ui.username)
    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, object()),
        approvals=cast(Any, object()),
        event_bus=UiEventBus(),
        ui_auth=auth_mgr,
        desktop_bridge=cast(Any, bridge),
        probe_external_overview=False,
    )
    tc = TestClient(app)
    assert (
        tc.post(
            "/ui/login",
            data={"username": cfg.ui.username, "password": "pw-1"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    csrf = tc.get("/ui/session").json()["csrf_token"]
    hdrs = {"Origin": "http://testserver", "X-CSRF-Token": csrf}

    # Retired /ui/chat/settings returns 404
    assert tc.get("/ui/chat/settings", headers=hdrs).status_code == 404
    assert (
        tc.post(
            "/ui/chat/settings", headers=hdrs, json={"friction_capture_enabled": True}
        ).status_code
        == 404
    )

    # Host bridge live edits win on read for host-owned GSettings & console prefs
    r_get = tc.get("/ui/preferences", headers={"Origin": "http://testserver"})
    assert r_get.status_code == 200
    prefs = r_get.json()["preferences"]
    assert prefs["bauchbinde_enabled"] is True
    assert prefs["bauchbinde_source"] == "~/live-from-prefs.txt"
    assert prefs["bauchbinde_interval_seconds"] == 45
    assert prefs["bauchbinde_duration_ms"] == 8000
    assert prefs["default_console_mode"] == "full"
    assert prefs["theme"] == "dark"
    assert prefs["font_scale"] == 120
    assert prefs["default_audio_player"] == "spotify"
    assert "color_scheme" not in prefs

    # MAX_FONT_SCALE standardized to 140 (145 rejected, 140 accepted)
    assert tc.patch("/ui/preferences", headers=hdrs, json={"font_scale": 145}).status_code == 422
    assert tc.patch("/ui/preferences", headers=hdrs, json={"font_scale": 140}).status_code == 200

    # Duplicate color_scheme alias is rejected (extra=forbid)
    assert (
        tc.patch("/ui/preferences", headers=hdrs, json={"color_scheme": "dark"}).status_code == 422
    )

    # Friction capture persists raw bool (unified STATE_KEY_FRICTION_CAPTURE shape)
    r_fc = tc.patch("/ui/preferences", headers=hdrs, json={"friction_capture_enabled": True})
    assert r_fc.status_code == 200
    assert db.kv[STATE_KEY_FRICTION_CAPTURE] is True


@pytest.mark.asyncio
async def test_sec_p2_11_bauchbinde_source_path_hardening_bridge_and_gnome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """bridge.py restricts bauchbinde_source to regular files under $HOME; runtime.js enforces 256 KiB cap."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    valid_file = fake_home / "notes.txt"
    valid_file.write_text("Focus on one thing\n", encoding="utf-8")
    subdir = fake_home / "subdir"
    subdir.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    escape_link = fake_home / "escape.txt"
    escape_link.symlink_to(outside)

    svc = DesktopBridgeService(console_prefs_path=tmp_path / "console-prefs.json")

    # Valid regular file under $HOME and empty string succeed
    res_ok = await svc.patch_preferences({"bauchbinde_source": "~/notes.txt"})
    assert res_ok["ok"] is True
    res_empty = await svc.patch_preferences({"bauchbinde_source": ""})
    assert res_empty["ok"] is True

    # Rejects outside $HOME, .. traversal, symlink outside $HOME, directory, and font_scale > 140
    for bad_path in ("/etc/passwd", "/dev/zero", "~/../outside.txt", "~/escape.txt", "~/subdir"):
        with pytest.raises(ValueError):
            await svc.patch_preferences({"bauchbinde_source": bad_path})

    with pytest.raises(ValueError):
        await svc.patch_preferences({"font_scale": 145})
    with pytest.raises(ValueError):
        await svc.patch_preferences({"color_scheme": "dark"})

    # Verify runtime.js enforces regular-file + 256 KiB cap + $HOME check
    rt_src = (REPO_ROOT / "src" / "gnome-extension" / "runtime.js").read_text(encoding="utf-8")
    assert "BAUCHBINDE_MAX_FILE_BYTES = 256 * 1024" in rt_src
    assert "Gio.FileType.REGULAR" in rt_src
    assert "readBauchbindeFileSync" in rt_src
    assert "isSafePathUnderHome" in rt_src

    node_bin = shutil.which("node")
    if node_bin:
        fn_src = rt_src.split("function isSafePathUnderHome", 1)[1].split(
            "function readBauchbindeFileSync", 1
        )[0]
        script = (
            "function isSafePathUnderHome"
            + fn_src
            + """
if (!isSafePathUnderHome('/home/alice/notes.txt', '/home/alice')) process.exit(1);
if (isSafePathUnderHome('/etc/passwd', '/home/alice')) process.exit(2);
if (isSafePathUnderHome('/home/alice/../etc/passwd', '/home/alice')) process.exit(3);
if (isSafePathUnderHome('/home/alice', '/home/alice')) process.exit(4);
if (isSafePathUnderHome('/home/alice2/notes.txt', '/home/alice')) process.exit(5);
"""
        )
        proc = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr


def test_arch_a4_app_threads_singleton_gateway_llm_to_chat_controller() -> None:
    """build_app threads singleton gateway_llm -> NamedSessionManager -> PrincipalChatController."""
    app = build_app(GatewayConfig(config_file=REPO_ROOT / "config" / "gateway.yml"))
    gateway_llm = app.state.gateway_llm
    chat = app.state.voice_notes._chat
    assert gateway_llm is not None
    assert chat is not None
    assert getattr(chat, "_gateway_llm", None) is gateway_llm


def test_arch_a7_dedups_routes_and_pim_focus_target() -> None:
    """Common slug/llm_bin, centralized token resolver, telemetry route consolidation, PIM target."""
    assert sanitize_slug("Hello World!!", 1, prefix="idea") == "hello-world"
    assert sanitize_slug("!!!", 3, prefix="fix") == "fix-3"
    assert resolve_llm_bin({"MYPAI_LLM_CALL_BIN": "/custom/llm-call"}) == "/custom/llm-call"

    assert (
        resolve_desktop_bridge_token(
            env={"MYPAI_TOKEN_DESKTOP_BRIDGE": "tok-b", "MYPAI_GATEWAY_TOKEN": "tok-g"}
        )
        == "tok-b"
    )
    assert resolve_desktop_bridge_token(env={"MYPAI_GATEWAY_TOKEN": "tok-g"}) == "tok-g"

    assert FOCUS_TARGET_TO_NEXT["pim"] == "/ui#/pim?surface=console"
    assert build_console_next_path("pim") == "/ui#/pim?surface=console"

    dummy_ctx = cast(Any, SimpleNamespace())
    telem_paths = {r.path for r in build_telemetry_routes(dummy_ctx)}
    sess_paths = {r.path for r in build_ui_sessions_routes(dummy_ctx)}
    assert "/ui/telemetry/summary" in telem_paths
    assert "/ui/telemetry/turns/{call_id}/requests" in telem_paths
    assert "/ui/telemetry/summary" not in sess_paths
    assert "/ui/telemetry/turns/{call_id}/requests" not in sess_paths


def test_sec_p2_13_omp_call_loads_local_additions_only_on_interactive_local(tmp_path: Path) -> None:
    """omp_call wires load_local_additions_text on interactive local runs and blocks cloud/ephemeral/workflow."""
    agent_dir = tmp_path / ".omp" / "agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "APPEND_SYSTEM.md").write_text("BASE APPEND", encoding="utf-8")
    additions = agent_dir / "LOCAL_ADDITIONS.local.md"
    additions.write_text("- [style] Always keep answers crisp.\n", encoding="utf-8")
    os.chmod(additions, 0o600)

    env = {"HOME": str(tmp_path), "PI_CODING_AGENT_DIR": str(agent_dir)}

    # Interactive --local loads APPEND_SYSTEM.md + LOCAL_ADDITIONS.local.md
    local_prompt = _collect_system_prompt(parse_args(["--local"]), env)
    assert "BASE APPEND" in local_prompt
    assert "LOCAL_ADDITIONS.local.md" in local_prompt
    assert "Always keep answers crisp." in local_prompt

    # Fail-closed exclusion on --cloud, --ephemeral, and --workflow
    for flags in (["--cloud"], ["--local", "--ephemeral"], ["--local", "--workflow"]):
        blocked_prompt = _collect_system_prompt(parse_args(flags), env)
        assert "Always keep answers crisp." not in blocked_prompt
        assert "LOCAL_ADDITIONS.local.md" not in blocked_prompt
