"""Unit tests for Phase 21 Wave 1A privileged profiles, MPRIS/audio, presence enrichment & client."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from dbus_fast import MessageType, Variant

from mypai.desktop import system_ops as sysops_mod
from mypai.desktop.bridge import (
    ALLOWED_DESKTOP_SOUNDS,
    DesktopBridgeService,
    compute_top_bar_led_state,
    create_bridge_app,
    resolve_desktop_bridge_token,
)
from mypai.desktop.dbus_backend import DesktopDbusBackend
from mypai.desktop.system_ops import (
    PRIVILEGED_PROFILES,
    SystemOpsManager,
    build_privileged_command,
    compute_privileged_digest,
    scrub_privileged_output,
    verify_privileged_digest,
)
from mypai.gateway.desktop_client import DesktopBridgeClient


class _FakeDbus(DesktopDbusBackend):
    def __init__(self, *, bus: Any = None) -> None:
        super().__init__(afk_threshold_ms=300_000)
        self._connected = True
        self._bus = bus

    async def connect(self) -> bool:
        self._connected = True
        return True

    async def disconnect(self) -> None:
        self._connected = False


class _MockMprisBus:
    """In-memory dbus-fast session bus stub for MPRIS status & transport control."""

    def __init__(self, players: dict[str, dict[str, Any]]) -> None:
        self.players = players
        self.invoked: list[tuple[str, str]] = []

    async def call(self, msg: Any) -> Any:
        class _Reply:
            def __init__(self, body: list[Any], error_name: str = "") -> None:
                self.message_type = MessageType.ERROR if error_name else MessageType.METHOD_RETURN
                self.body = body
                self.error_name = error_name

        if msg.member == "ListNames":
            return _Reply([list(self.players.keys())])
        dest = str(msg.destination)
        if dest not in self.players:
            return _Reply([], error_name="org.freedesktop.DBus.Error.NameHasNoOwner")
        info = self.players[dest]
        if msg.member == "Get":
            prop = msg.body[1]
            if prop == "PlaybackStatus":
                return _Reply([Variant("s", info["status"])])
            if prop == "Metadata":
                return _Reply(
                    [
                        Variant(
                            "a{sv}",
                            {
                                "xesam:title": Variant("s", info["title"]),
                                "xesam:artist": Variant("as", info["artist"]),
                            },
                        )
                    ]
                )
        if msg.member in ("PlayPause", "Play", "Pause", "Next", "Previous"):
            self.invoked.append((dest, msg.member))
            if msg.member == "PlayPause":
                info["status"] = "Paused" if info["status"] == "Playing" else "Playing"
            elif msg.member == "Pause":
                info["status"] = "Paused"
            elif msg.member == "Play":
                info["status"] = "Playing"
            elif msg.member == "Next":
                info["title"] = "Next Track"
            elif msg.member == "Previous":
                info["title"] = "Previous Track"
            return _Reply([])
        return _Reply([], error_name="org.freedesktop.DBus.Error.UnknownMethod")


def test_privileged_profiles_registry_and_canonical_digest() -> None:
    """Registry defines git-push, gh-pr-merge, web-task, hotrun-omp-real-home with canonical SHA-256."""
    assert set(PRIVILEGED_PROFILES.keys()) == {
        "git-push",
        "gh-pr-merge",
        "web-task",
        "hotrun-omp-real-home",
    }
    assert PRIVILEGED_PROFILES["git-push"].secret_keys == ("GH_TOKEN",)
    assert PRIVILEGED_PROFILES["gh-pr-merge"].secret_keys == ("GH_TOKEN",)
    assert PRIVILEGED_PROFILES["web-task"].secret_keys == ("WEB_TASK_CREDENTIAL",)
    assert PRIVILEGED_PROFILES["hotrun-omp-real-home"].secret_keys == ()

    args = ["origin", "main"]
    digest = compute_privileged_digest("git-push", args)
    expected_raw = json.dumps(
        {"args": ["origin", "main"], "profile": "git-push", "secret_keys": ["GH_TOKEN"]},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    assert digest == hashlib.sha256(expected_raw.encode("utf-8")).hexdigest()
    assert verify_privileged_digest("git-push", args, digest) == digest

    with pytest.raises(ValueError, match="TOCTOU digest mismatch"):
        verify_privileged_digest("git-push", ["origin", "other-branch"], digest)
    with pytest.raises(ValueError, match="Invalid or missing"):
        verify_privileged_digest("git-push", args, "not-a-sha256")


def test_privileged_command_builder_blocks_kpxc_injection_and_path_escapes(
    tmp_path: Path,
) -> None:
    """Callers can NEVER inject kpxc:// URIs, arbitrary shell commands, or disallowed mounts."""
    allowed_repo = tmp_path / "repo"
    allowed_repo.mkdir()
    outside_repo = tmp_path / "outside"
    outside_repo.mkdir()

    # Valid git-push with allowlisted extra root
    spec, argv, mounts, workdir = build_privileged_command(
        "git-push",
        ["-C", str(allowed_repo), "origin", "feat/phase21", "--force-with-lease"],
        extra_allowed_roots=[tmp_path / "repo"],
    )
    assert spec.name == "git-push"
    assert "push" in argv
    assert "core.hooksPath=/dev/null" in argv
    assert mounts == [f"{allowed_repo.resolve()}:{allowed_repo.resolve()}:rw"]
    assert workdir == str(allowed_repo.resolve())

    # Rejects caller-supplied kpxc://, env://, cmd:// URIs
    for bad_uri in (
        "kpxc://mypai/mypai@github.com",
        "env://GH_TOKEN",
        "cmd://cat /etc/shadow",
    ):
        with pytest.raises(ValueError, match="secret URIs"):
            build_privileged_command("git-push", ["origin", bad_uri])
        with pytest.raises(ValueError, match="secret URIs"):
            build_privileged_command("gh-pr-merge", ["42", "--body", bad_uri])
        with pytest.raises(ValueError, match="secret URIs"):
            build_privileged_command("web-task", ["--task", "sync", "--param", f"x={bad_uri}"])

    # Rejects dangerous git flags & remote delete refspecs
    for bad_args in (
        ["--upload-pack=sh", "origin", "main"],
        ["--force", "origin", "main"],
        ["-c", "core.sshCommand=evil", "origin", "main"],
        ["origin", ":main"],
        ["-C", str(outside_repo), "origin", "main"],
    ):
        with pytest.raises(ValueError):
            build_privileged_command("git-push", bad_args, extra_allowed_roots=[tmp_path / "repo"])

    # Valid gh-pr-merge & rejected flags
    spec_gh, argv_gh, mounts_gh, _ = build_privileged_command(
        "gh-pr-merge",
        ["123", "--squash", "--delete-branch", "--repo", "wuxxin/mypai"],
    )
    assert spec_gh.name == "gh-pr-merge"
    assert argv_gh[1:3] == ["pr", "merge"]
    assert "--squash" in argv_gh
    assert mounts_gh == []

    with pytest.raises(ValueError, match="not allowed"):
        build_privileged_command("gh-pr-merge", ["123", "--admin"])

    # Valid web-task & rejected non-https URL / shell args
    out_file = allowed_repo / "out.json"
    spec_web, argv_web, mounts_web, _ = build_privileged_command(
        "web-task",
        [
            "--task",
            "fetch-invoice",
            "--url",
            "https://example.com/portal",
            "--output",
            str(out_file),
        ],
        extra_allowed_roots=[allowed_repo],
    )
    assert spec_web.name == "web-task"
    assert "--task" in argv_web
    assert mounts_web == [f"{allowed_repo.resolve()}:{allowed_repo.resolve()}:rw"]

    with pytest.raises(ValueError, match="https://"):
        build_privileged_command("web-task", ["--url", "file:///etc/passwd"])
    with pytest.raises(ValueError, match="not allowed"):
        build_privileged_command("web-task", ["bash", "-c", "id"])

    # Defense-in-depth token scrubber
    leaked = "token=ghp_1234567890abcdefghij1234567890 ok"
    assert "ghp_" not in scrub_privileged_output(leaked)
    assert "[REDACTED]" in scrub_privileged_output(leaked)


@pytest.mark.asyncio
async def test_privileged_run_bridge_route_and_client_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /v1/privileged/run verifies TOCTOU digest, approval_id, invokes sandbox-ctl run, and scrubs."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    fake_sctl = tmp_path / "host-bin" / "sandbox-ctl"
    fake_sctl.parent.mkdir(parents=True)
    fake_sctl.write_text("#!/usr/bin/env python3\n", encoding="utf-8")

    called_cmds: list[list[str]] = []

    async def _fake_run_cmd(
        argv: list[str], *, cwd: Path | None = None, timeout: float = 20.0
    ) -> tuple[int, str, str]:
        called_cmds.append(list(argv))
        return 0, "Push ok ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234", ""

    monkeypatch.setattr(sysops_mod, "_find_host_sandbox_ctl", lambda _src=None: fake_sctl)
    monkeypatch.setattr(sysops_mod, "_run_cmd", _fake_run_cmd)

    sys_ops = SystemOpsManager(enabled=True, upgrade_source=repo_dir)
    svc = DesktopBridgeService(
        gateway_url="http://gw",
        desktop_bridge_token="tok-bridge-role",
        dbus_backend=_FakeDbus(),
        system_ops=sys_ops,
        presence_refresh_interval_seconds=0.0,
    )
    app = create_bridge_app(svc)

    args = ["-C", str(repo_dir), "origin", "main"]
    digest = compute_privileged_digest("git-push", args)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge"
    ) as api:
        # 1. Valid request succeeds, invokes host sandbox-ctl run --secret ... and scrubs output
        r_ok = await api.post(
            "/v1/privileged/run",
            json={
                "profile": "git-push",
                "args": args,
                "digest": digest,
                "approval_id": "AP-priv01",
                "timeout_seconds": 60,
            },
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["ok"] is True
        assert body["profile"] == "git-push"
        assert body["approval_id"] == "AP-priv01"
        assert body["digest"] == digest
        assert body["exit_code"] == 0
        assert "ghp_" not in body["stdout"]
        assert "[REDACTED]" in body["stdout"]

        sctl_argv = called_cmds[-1]
        assert sctl_argv[0] == str(fake_sctl)
        assert sctl_argv[1] == "run"
        assert "--secret" in sctl_argv
        assert "GH_TOKEN=kpxc://mypai/mypai@github.com" in sctl_argv
        assert "--ssh-auth" in sctl_argv
        assert "--" in sctl_argv

        # 2. Tampered args fail TOCTOU digest check with HTTP 400
        r_bad_digest = await api.post(
            "/v1/privileged/run",
            json={
                "profile": "git-push",
                "args": ["-C", str(repo_dir), "origin", "tampered"],
                "digest": digest,
                "approval_id": "AP-priv01",
            },
        )
        assert r_bad_digest.status_code == 400
        assert "TOCTOU" in r_bad_digest.json()["error"]

        # 3. Missing approval_id fails closed with HTTP 400
        r_no_ap = await api.post(
            "/v1/privileged/run",
            json={"profile": "git-push", "args": args, "digest": digest, "approval_id": ""},
        )
        assert r_no_ap.status_code == 400

        # 4. Disabled system_ops fails closed with HTTP 403
        sys_ops.enabled = False
        r_disabled = await api.post(
            "/v1/privileged/run",
            json={
                "profile": "git-push",
                "args": args,
                "digest": digest,
                "approval_id": "AP-priv01",
            },
        )
        assert r_disabled.status_code == 403


@pytest.mark.asyncio
async def test_mpris_control_dbus_playerctl_and_no_player_graceful(tmp_path: Path) -> None:
    """MPRIS media_control & media_status work via D-Bus, playerctl fallback, and zero-player mode."""
    pushed: list[tuple[str, dict[str, Any]]] = []

    def _gw_handler(request: httpx.Request) -> httpx.Response:
        pushed.append((request.url.path, json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200, json={"ok": True})

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_gw_handler), base_url="http://gw")

    # 1. D-Bus MPRIS path
    mpris_bus = _MockMprisBus(
        {
            "org.mpris.MediaPlayer2.spotify.instance123": {
                "status": "Playing",
                "title": "Nuvole Bianche",
                "artist": ["Ludovico Einaudi"],
            }
        }
    )
    svc = DesktopBridgeService(
        gateway_url="http://gw",
        desktop_bridge_token="tok-role-bridge",
        dbus_backend=_FakeDbus(bus=mpris_bus),
        http_client=gw_client,
        presence_refresh_interval_seconds=0.0,
    )
    app = create_bridge_app(svc)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge"
    ) as api:
        r_st = await api.get("/v1/media/status")
        assert r_st.status_code == 200
        assert r_st.json() == {
            "status": "playing",
            "player": "spotify",
            "title": "Nuvole Bianche",
            "artist": "Ludovico Einaudi",
        }

        r_pause = await api.post("/v1/media/control", json={"action": "play_pause"})
        assert r_pause.status_code == 200
        assert r_pause.json()["ok"] is True
        assert r_pause.json()["status"] == "paused"
        assert mpris_bus.invoked[-1] == ("org.mpris.MediaPlayer2.spotify.instance123", "PlayPause")

        r_next = await api.post("/v1/media/control", json={"action": "next", "player": "spotify"})
        assert r_next.status_code == 200
        assert r_next.json()["title"] == "Next Track"

        r_rescan = await api.post("/v1/media/control", json={"action": "rescan"})
        assert r_rescan.status_code == 200
        assert r_rescan.json()["rescanned"] is True

        # Invalid action & invalid player fail cleanly with HTTP 400
        assert (await api.post("/v1/media/control", json={"action": "rm_rf"})).status_code == 400
        assert (
            await api.post("/v1/media/control", json={"action": "play", "player": "--exec=bad"})
        ).status_code == 400

    # Presence push includes desktop_music!
    desktop_pushes = [p for path, p in pushed if path == "/v1/presence/desktop"]
    assert desktop_pushes
    assert desktop_pushes[-1]["desktop_music"]["player"] == "spotify"

    # 2. No player running (empty D-Bus, no playerctl) -> zero crash!
    svc_empty = DesktopBridgeService(
        gateway_url="http://gw",
        desktop_bridge_token="tok-role-bridge",
        dbus_backend=_FakeDbus(bus=_MockMprisBus({})),
        which=lambda _bin: None,
        http_client=gw_client,
        presence_refresh_interval_seconds=0.0,
    )
    st_empty = await svc_empty.get_media_status()
    assert st_empty == {"status": "stopped", "player": "", "title": "", "artist": ""}
    res_no_player = await svc_empty.media_control("play_pause")
    assert res_no_player["ok"] is False
    assert res_no_player["no_player"] is True
    assert res_no_player["status"] == "stopped"
    res_status_empty = await svc_empty.media_control("status")
    assert res_status_empty["ok"] is True
    assert res_status_empty["status"] == "stopped"

    # 3. playerctl fallback path when D-Bus bus is absent
    playerctl_calls: list[list[str]] = []

    async def _fake_media_cmd(cmd: list[str], timeout: float) -> tuple[int, str, str]:
        playerctl_calls.append(list(cmd))
        if "metadata" in cmd:
            return 0, "Playing\tstrawberry\tClair de Lune\tDebussy\n", ""
        return 0, "", ""

    svc_pctl = DesktopBridgeService(
        gateway_url="http://gw",
        desktop_bridge_token="tok-role-bridge",
        dbus_backend=_FakeDbus(bus=None),
        media_command_runner=_fake_media_cmd,
        which=lambda b: f"/usr/bin/{b}" if b == "playerctl" else None,
        http_client=gw_client,
        presence_refresh_interval_seconds=0.0,
    )
    st_pctl = await svc_pctl.get_media_status()
    assert st_pctl == {
        "status": "playing",
        "player": "strawberry",
        "title": "Clair de Lune",
        "artist": "Debussy",
    }
    res_prev = await svc_pctl.media_control("previous")
    assert res_prev["ok"] is True
    assert any(c[-1] == "previous" for c in playerctl_calls)

    await gw_client.aclose()


@pytest.mark.asyncio
async def test_play_sound_allowlist_validation_and_players(tmp_path: Path) -> None:
    """play_sound plays allowlisted sounds/validated files via pw-play or paplay and blocks traversal."""
    sounds_root = tmp_path / "sounds"
    stereo_dir = sounds_root / "freedesktop" / "stereo"
    stereo_dir.mkdir(parents=True)
    bell_file = stereo_dir / "bell.oga"
    bell_file.write_bytes(b"OggS-fake-audio")
    custom_wav = sounds_root / "custom.wav"
    custom_wav.write_bytes(b"RIFF-fake-wav")
    outside_wav = tmp_path / "outside.wav"
    outside_wav.write_bytes(b"RIFF-outside")
    bad_ext = sounds_root / "notes.txt"
    bad_ext.write_text("not audio", encoding="utf-8")

    played_cmds: list[list[str]] = []

    async def _fake_sound_cmd(cmd: list[str], timeout: float) -> tuple[int, str, str]:
        played_cmds.append(list(cmd))
        return 0, "", ""

    svc = DesktopBridgeService(
        gateway_url="http://gw",
        desktop_bridge_token="tok-role-bridge",
        dbus_backend=_FakeDbus(),
        sound_command_runner=_fake_sound_cmd,
        which=lambda b: "/usr/bin/pw-play" if b == "pw-play" else None,
        allowed_sound_roots=[sounds_root],
        presence_refresh_interval_seconds=0.0,
    )
    app = create_bridge_app(svc)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge"
    ) as api:
        assert "bell" in ALLOWED_DESKTOP_SOUNDS
        r1 = await api.post("/v1/media/sound", json={"sound": "bell", "volume": 0.75})
        assert r1.status_code == 200
        assert r1.json()["ok"] is True
        assert r1.json()["player"] == "pw-play"
        assert played_cmds[-1] == [
            "/usr/bin/pw-play",
            "--volume",
            "0.750",
            str(bell_file.resolve()),
        ]

        # Validated file_path inside allowed root
        r2 = await api.post("/v1/media/sound", json={"file_path": str(custom_wav)})
        assert r2.status_code == 200
        assert played_cmds[-1] == ["/usr/bin/pw-play", str(custom_wav.resolve())]

        # Security rejections -> HTTP 400
        assert (await api.post("/v1/media/sound", json={"sound": "evil-name"})).status_code == 400
        assert (
            await api.post("/v1/media/sound", json={"file_path": str(outside_wav)})
        ).status_code == 400
        assert (
            await api.post("/v1/media/sound", json={"file_path": str(bad_ext)})
        ).status_code == 400
        assert (
            await api.post("/v1/media/sound", json={"sound": "bell", "volume": 5.0})
        ).status_code == 400
        assert (await api.post("/v1/media/sound", json={})).status_code == 400

    # paplay fallback scales volume to 0..65536
    svc_pa = DesktopBridgeService(
        gateway_url="http://gw",
        desktop_bridge_token="tok-role-bridge",
        dbus_backend=_FakeDbus(),
        sound_command_runner=_fake_sound_cmd,
        which=lambda b: "/usr/bin/paplay" if b == "paplay" else None,
        allowed_sound_roots=[sounds_root],
        presence_refresh_interval_seconds=0.0,
    )
    rc_pa, body_pa = await svc_pa.play_sound(sound="bell", volume=0.5)
    assert rc_pa == 200
    assert body_pa["player"] == "paplay"
    assert played_cmds[-1] == ["/usr/bin/paplay", "--volume", "32768", str(bell_file.resolve())]

    # Neither pw-play nor paplay installed -> clean 503
    svc_none = DesktopBridgeService(
        gateway_url="http://gw",
        desktop_bridge_token="tok-role-bridge",
        dbus_backend=_FakeDbus(),
        which=lambda _b: None,
        allowed_sound_roots=[sounds_root],
        presence_refresh_interval_seconds=0.0,
    )
    rc_none, body_none = await svc_none.play_sound(sound="bell")
    assert rc_none == 503
    assert body_none["ok"] is False


@pytest.mark.asyncio
async def test_role_bound_token_precedence_mic_presence_and_non_pii_led_helpers() -> None:
    """Verify Phase 21 token precedence, mic_recording presence enrichment, and strictly non-PII LED state."""
    # 1. Token-first precedence: MYPAI_TOKEN_DESKTOP_BRIDGE > MYPAI_GATEWAY_TOKEN
    assert (
        resolve_desktop_bridge_token(
            env={
                "MYPAI_TOKEN_DESKTOP_BRIDGE": "tok-bridge",
                "MYPAI_GATEWAY_TOKEN": "tok-gw",
                "PRINCIPAL_GATEWAY_TOKEN": "tok-legacy",
            }
        )
        == "tok-bridge"
    )
    assert (
        resolve_desktop_bridge_token(
            env={"MYPAI_GATEWAY_TOKEN": "tok-gw", "PRINCIPAL_GATEWAY_TOKEN": "tok-legacy"}
        )
        == "tok-gw"
    )
    assert resolve_desktop_bridge_token(env={"PRINCIPAL_GATEWAY_TOKEN": "tok-legacy"}) == ""

    # DesktopBridgeService uses desktop_bridge_token over gateway_token
    svc = DesktopBridgeService(
        gateway_url="http://gw",
        desktop_bridge_token="tok-role-bridge",
        gateway_token="tok-old-gw",
        dbus_backend=_FakeDbus(),
        presence_refresh_interval_seconds=0.0,
    )
    assert svc.active_auth_token == "tok-role-bridge"
    assert svc._auth_headers() == {"Authorization": "Bearer tok-role-bridge"}

    child_env: dict[str, str] = {}
    svc._apply_child_auth_env(child_env)
    assert child_env["MYPAI_TOKEN_DESKTOP_BRIDGE"] == "tok-role-bridge"
    assert child_env["MYPAI_GATEWAY_TOKEN"] == "tok-role-bridge"

    # 2. mic_recording modes + presence enrichment
    assert svc.mic_recording_state() == {"active": False, "mode": "idle"}
    svc.set_mic_recording_mode("passive_coach")
    assert svc.mic_recording_state() == {"active": True, "mode": "passive_coach"}
    pres = svc.desktop_presence_payload()
    assert pres["mic_recording"] == {"active": True, "mode": "passive_coach"}
    assert pres["desktop_music"] == {"status": "stopped", "player": "", "title": "", "artist": ""}

    with pytest.raises(ValueError, match="Invalid mic_recording mode"):
        svc.set_mic_recording_mode("wiretap")

    # 3. Non-PII LED helper priority & zero-PII invariant
    led_rec = compute_top_bar_led_state(
        attention_count=3,
        urgent_count=1,
        mic_recording={"active": True, "mode": "live_voice"},
        desktop_music={
            "status": "playing",
            "player": "spotify",
            "title": "PRIVATE_SONG_TITLE",
            "artist": "PRIVATE_ARTIST",
        },
    )
    assert led_rec["state"] == "recording"
    assert led_rec["color"] == "indigo"
    assert led_rec["pulse"] is True
    assert led_rec["music_status"] == "playing"
    serialized = json.dumps(led_rec)
    assert "PRIVATE_SONG_TITLE" not in serialized
    assert "PRIVATE_ARTIST" not in serialized

    led_urg = compute_top_bar_led_state(urgent_count=2, attention_count=5)
    assert led_urg["state"] == "urgent" and led_urg["color"] == "rose" and led_urg["pulse"] is True

    led_idle = compute_top_bar_led_state()
    assert (
        led_idle["state"] == "idle" and led_idle["color"] == "slate" and led_idle["pulse"] is False
    )

    # GET /v1/led-state endpoint works cleanly
    app = create_bridge_app(svc)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge"
    ) as api:
        r_led = await api.get("/v1/led-state")
        assert r_led.status_code == 200
        assert r_led.json()["state"] == "recording"
        assert r_led.json()["color"] == "indigo"


@pytest.mark.asyncio
async def test_desktop_bridge_client_new_methods_contract(tmp_path: Path) -> None:
    """DesktopBridgeClient new typed async methods map cleanly to bridge routes and handle offline mode."""
    # Offline socket fallback -> never crashes
    offline = DesktopBridgeClient(tmp_path / "missing.sock")
    assert await offline.get_media_status() == {
        "status": "stopped",
        "player": "",
        "title": "",
        "artist": "",
    }
    res_priv_off = await offline.run_privileged(
        profile="git-push", args=["origin", "main"], digest="a" * 64, approval_id="AP-1"
    )
    assert res_priv_off["ok"] is False
    assert res_priv_off["status_code"] == 503

    res_mc_off = await offline.media_control("play_pause")
    assert res_mc_off["ok"] is False
    assert res_mc_off["status_code"] == 503

    res_snd_off = await offline.play_sound(sound="bell")
    assert res_snd_off["ok"] is False
    assert res_snd_off["status_code"] == 503

    # Wired mock _post_with_status / _get verifies exact payload & route paths
    sock = tmp_path / "bridge.sock"
    sock.write_text("", encoding="utf-8")
    client = DesktopBridgeClient(sock)
    posts: list[tuple[str, dict[str, Any], float]] = []
    gets: list[str] = []

    async def _fake_post(
        path: str, payload: dict[str, Any], *, timeout: float = 25.0
    ) -> tuple[int, dict[str, Any]]:
        posts.append((path, payload, timeout))
        return 200, {"ok": True, "path": path}

    async def _fake_get(path: str, *, timeout: float = 3.0) -> dict[str, Any] | None:
        gets.append(path)
        return {"status": "playing", "player": "vlc", "title": "Song", "artist": "Band"}

    client._post_with_status = cast(Any, _fake_post)
    client._get = cast(Any, _fake_get)

    r_priv = await client.run_privileged(
        profile="gh-pr-merge",
        args=["42", "--squash"],
        digest="b" * 64,
        approval_id="AP-42",
        timeout_seconds=90.0,
    )
    assert r_priv["ok"] is True
    assert posts[-1][0] == "/v1/privileged/run"
    assert posts[-1][1] == {
        "profile": "gh-pr-merge",
        "args": ["42", "--squash"],
        "digest": "b" * 64,
        "approval_id": "AP-42",
        "timeout_seconds": 90.0,
    }
    assert posts[-1][2] == 105.0

    r_mc = await client.media_control("next", player="vlc")
    assert r_mc["ok"] is True
    assert posts[-1][0] == "/v1/media/control"
    assert posts[-1][1] == {"action": "next", "player": "vlc"}

    r_snd = await client.play_sound(sound="chime", volume=0.8)
    assert r_snd["ok"] is True
    assert posts[-1][0] == "/v1/media/sound"
    assert posts[-1][1] == {"sound": "chime", "volume": 0.8}

    st = await client.get_media_status()
    assert gets == ["/v1/media/status"]
    assert st == {"status": "playing", "player": "vlc", "title": "Song", "artist": "Band"}
    assert os.fspath(client.socket_path) == str(sock)


def test_mpris_picker_prefers_dedicated_player_and_falls_back_on_closed_browser() -> None:
    """Tauon/dedicated players beat paused browsers, and a closed preferred player falls back cleanly."""
    entries = [
        (
            "org.mpris.MediaPlayer2.librewolf.instance123",
            {"status": "paused", "player": "librewolf", "title": "Old Video", "artist": ""},
        ),
        (
            "org.mpris.MediaPlayer2.tauon",
            {"status": "paused", "player": "tauon", "title": "Track 1", "artist": "Artist"},
        ),
    ]
    picked = DesktopBridgeService._pick_best_media_player(entries)
    assert picked is not None
    assert picked[1]["player"] == "tauon"

    # Closed browser tab passed as preferred_player falls back to live Tauon instead of None
    entries_only_tauon = [entries[1]]
    fallback = DesktopBridgeService._pick_best_media_player(
        entries_only_tauon, preferred_player="librewolf"
    )
    assert fallback is not None
    assert fallback[1]["player"] == "tauon"

    # Active Playing player always wins over Paused regardless of player type
    entries_browser_playing = [
        (
            "org.mpris.MediaPlayer2.librewolf.instance123",
            {"status": "playing", "player": "librewolf", "title": "Live Video", "artist": ""},
        ),
        entries[1],
    ]
    picked_playing = DesktopBridgeService._pick_best_media_player(entries_browser_playing)
    assert picked_playing is not None
    assert picked_playing[1]["player"] == "librewolf"


def test_desktop_presence_request_preserves_music_and_mic_in_signature() -> None:
    """DesktopPresenceUpdateRequest retains desktop_music/mic_recording and flips routing_signature."""
    from mypai.gateway.config import PresenceConfig
    from mypai.gateway.presence import PrincipalPresenceState
    from mypai.gateway.schemas import DesktopPresenceUpdateRequest

    req = DesktopPresenceUpdateRequest.model_validate(
        {
            "active": True,
            "idle_ms": 0,
            "locked": False,
            "dnd": False,
            "connected": True,
            "desktop_music": {
                "status": "playing",
                "player": "tauon",
                "title": "Nocturne",
                "artist": "Chopin",
            },
            "mic_recording": {"active": True, "mode": "dictation"},
        }
    )
    assert req.desktop_music is not None and req.desktop_music["player"] == "tauon"
    assert req.mic_recording is not None and req.mic_recording["mode"] == "dictation"

    state = PrincipalPresenceState(PresenceConfig())
    before = state.routing_signature()
    state.update_desktop_state(
        active=req.active,
        idle_ms=req.idle_ms,
        locked=req.locked,
        dnd=req.dnd,
        connected=req.connected,
        desktop_music=req.desktop_music,
        mic_recording=req.mic_recording,
    )
    after = state.routing_signature()
    assert after != before
    assert after["desktop_music"]["player"] == "tauon"
    assert after["desktop_music"]["status"] == "playing"
    assert after["mic_recording"]["mode"] == "dictation"
