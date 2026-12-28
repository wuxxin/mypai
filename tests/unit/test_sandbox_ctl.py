#!/usr/bin/env python3
"""Comprehensive unit and integration test suite for Python sandbox-ctl."""

from __future__ import annotations

import base64
import importlib.machinery
import importlib.util
import json
import socket
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlparse

import pytest
from nacl.public import Box, PrivateKey, PublicKey

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SANDBOX_CTL_PATH = REPO_ROOT / "bin" / "sandbox-ctl"


def load_sandbox_ctl() -> ModuleType:
    """Load the extensionless sandbox-ctl script as a Python module."""
    loader = importlib.machinery.SourceFileLoader("sandbox_ctl", str(SANDBOX_CTL_PATH))
    spec = importlib.util.spec_from_loader("sandbox_ctl", loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sandbox_ctl"] = mod
    spec.loader.exec_module(mod)
    return mod


sctl = load_sandbox_ctl()


@pytest.fixture()
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate HOME, XDG_CONFIG_HOME, and XDG_RUNTIME_DIR into tmp_path."""
    home = tmp_path / "home"
    xdg_cfg = home / ".config"
    xdg_run = tmp_path / "run"
    home.mkdir()
    xdg_cfg.mkdir()
    xdg_run.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_cfg))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_run))
    monkeypatch.delenv("SANDBOX_SUDO_ENABLED", raising=False)
    return home


def _increment_nonce(nonce: bytes) -> bytes:
    val = (int.from_bytes(nonce, "little") + 1) % (1 << (8 * len(nonce)))
    return val.to_bytes(len(nonce), "little")


class MockKeePassXCServer:
    """Threaded PyNaCl mock KeePassXC BrowserServer over a real AF_UNIX socket."""

    def __init__(
        self,
        *,
        entries: list[dict[str, Any]] | None = None,
        groups: list[dict[str, Any]] | None = None,
        locked: bool = False,
        unlock_after_locked_calls: int | None = None,
        emit_unlock_event: bool = False,
        db_hash: str = "a1b2c3d4e5f60708",
        assoc_name: str = "sandbox-ctl",
    ) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory(prefix="kpxc-")
        self.socket_path = str(Path(self._tmp_dir.name) / "browser.sock")
        self.entries: list[dict[str, Any]] = list(entries or [])
        self.groups: list[dict[str, Any]] = list(
            groups
            or [
                {
                    "name": "Root",
                    "uuid": "grp-root",
                    "children": [
                        {"name": "mypai", "uuid": "grp-mypai", "children": []},
                        {"name": "browser", "uuid": "grp-browser", "children": []},
                    ],
                }
            ]
        )
        self.locked = locked
        self.unlock_after_locked_calls = unlock_after_locked_calls
        self.emit_unlock_event = emit_unlock_event
        self._pending_unlock_event = False
        self.locked_calls = 0
        self.db_hash = db_hash
        self.assoc_name = assoc_name
        self.associations: dict[str, str] = {}
        self.connection_count = 0
        self.actions: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._server_sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._next_uuid = 100

    def start(self) -> MockKeePassXCServer:
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.socket_path)
        srv.listen(8)
        srv.settimeout(0.05)
        self._server_sock = srv
        self._thread = threading.Thread(target=self._serve_loop, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop_event.set()
        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass
            self._server_sock = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self._tmp_dir.cleanup()

    def __enter__(self) -> MockKeePassXCServer:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    def pre_associate(self, assoc_path: Path, *, assoc_id: str = "sandbox-ctl") -> dict[str, str]:
        id_key_b64 = base64.b64encode(bytes(PrivateKey.generate().public_key)).decode("ascii")
        self.associations[assoc_id] = id_key_b64
        assoc = {"id": assoc_id, "key": id_key_b64, "hash": self.db_hash}
        sctl.KeePassXCClient.save_association(assoc_path, assoc)
        return assoc

    def _serve_loop(self) -> None:
        assert self._server_sock is not None
        while not self._stop_event.is_set():
            try:
                conn, _ = self._server_sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with self._lock:
                self.connection_count += 1
            t = threading.Thread(target=self._handle_conn, args=(conn,), daemon=True)
            t.start()

    def _handle_conn(self, conn: socket.socket) -> None:
        server_sk = PrivateKey.generate()
        server_pk_b64 = base64.b64encode(bytes(server_sk.public_key)).decode("ascii")
        box: Box | None = None
        buf = bytearray()
        decoder = json.JSONDecoder()
        conn.settimeout(1.0)
        try:
            while not self._stop_event.is_set():
                try:
                    chunk = conn.recv(65536)
                except TimeoutError:
                    continue
                if not chunk:
                    break
                buf.extend(chunk)
                while buf:
                    text = buf.decode("utf-8", errors="strict")
                    stripped = text.lstrip()
                    lead = len(text) - len(stripped)
                    if not stripped:
                        break
                    try:
                        req, end_idx = decoder.raw_decode(stripped)
                    except json.JSONDecodeError:
                        break
                    consumed = len(text[: lead + end_idx].encode("utf-8"))
                    del buf[:consumed]
                    resp, box = self._process_message(req, server_sk, server_pk_b64, box)
                    if self._pending_unlock_event:
                        self._pending_unlock_event = False
                        conn.sendall(b'{"action":"database-unlocked"}')
                    conn.sendall(json.dumps(resp, separators=(",", ":")).encode("utf-8"))
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _process_message(
        self,
        req: dict[str, Any],
        server_sk: PrivateKey,
        server_pk_b64: str,
        box: Box | None,
    ) -> tuple[dict[str, Any], Box | None]:
        action = str(req.get("action") or "")
        nonce_bytes = base64.b64decode(str(req["nonce"]))
        resp_nonce = _increment_nonce(nonce_bytes)
        resp_nonce_b64 = base64.b64encode(resp_nonce).decode("ascii")

        if action == "change-public-keys":
            client_pk = PublicKey(base64.b64decode(str(req["publicKey"])))
            new_box = Box(server_sk, client_pk)
            with self._lock:
                self.actions.append((action, req, req))
            return (
                {
                    "action": action,
                    "publicKey": server_pk_b64,
                    "nonce": resp_nonce_b64,
                    "success": "true",
                    "version": "2.7.9",
                },
                new_box,
            )

        assert box is not None
        inner = json.loads(
            box.decrypt(base64.b64decode(str(req["message"])), nonce_bytes).decode("utf-8")
        )
        with self._lock:
            self.actions.append((action, req, inner))
            if self.locked:
                self.locked_calls += 1
                if (
                    self.unlock_after_locked_calls is not None
                    and self.locked_calls > self.unlock_after_locked_calls
                ):
                    self.locked = False
                    if self.emit_unlock_event:
                        self._pending_unlock_event = True
                else:
                    return (
                        {
                            "action": action,
                            "error": "Database not opened",
                            "errorCode": "1",
                        },
                        box,
                    )

        payload = self._handle_action(action, inner, resp_nonce_b64)
        ct = box.encrypt(
            json.dumps(payload, separators=(",", ":")).encode("utf-8"), resp_nonce
        ).ciphertext
        return (
            {
                "action": action,
                "message": base64.b64encode(ct).decode("ascii"),
                "nonce": resp_nonce_b64,
            },
            box,
        )

    def _handle_action(
        self, action: str, inner: dict[str, Any], resp_nonce_b64: str
    ) -> dict[str, Any]:
        if action == "associate":
            id_key = str(inner["idKey"])
            with self._lock:
                self.associations[self.assoc_name] = id_key
            return {
                "action": action,
                "id": self.assoc_name,
                "hash": self.db_hash,
                "nonce": resp_nonce_b64,
                "success": "true",
                "version": "2.7.9",
            }

        if action == "test-associate":
            aid = str(inner.get("id") or "")
            akey = str(inner.get("key") or "")
            with self._lock:
                ok = self.associations.get(aid) == akey
            if not ok:
                return {
                    "action": action,
                    "error": "Association failed",
                    "errorCode": "8",
                }
            return {
                "action": action,
                "id": aid,
                "hash": self.db_hash,
                "nonce": resp_nonce_b64,
                "success": "true",
                "version": "2.7.9",
            }

        if action == "get-logins":
            keys = inner.get("keys") or []
            with self._lock:
                valid = any(
                    isinstance(k, dict) and self.associations.get(str(k.get("id"))) == k.get("key")
                    for k in keys
                )
            if not valid:
                return {"action": action, "error": "Association failed", "errorCode": "8"}
            wanted_host = (urlparse(str(inner.get("url") or "")).hostname or "").lower()
            matched: list[dict[str, Any]] = []
            with self._lock:
                for entry in self.entries:
                    ehost = (urlparse(str(entry.get("url") or "")).hostname or "").lower()
                    if ehost == wanted_host or str(entry.get("url") or "") == str(
                        inner.get("url") or ""
                    ):
                        matched.append(
                            {
                                "login": entry.get("login", ""),
                                "name": entry.get("name", ""),
                                "password": entry.get("password", ""),
                                "uuid": entry.get("uuid", ""),
                                "group": entry.get("group", ""),
                                "stringFields": entry.get("stringFields", []),
                            }
                        )
            if not matched:
                return {"action": action, "error": "No logins found", "errorCode": "15"}
            return {
                "action": action,
                "count": len(matched),
                "entries": matched,
                "hash": self.db_hash,
                "nonce": resp_nonce_b64,
                "success": "true",
            }

        if action == "get-totp":
            uuid = str(inner.get("uuid") or "")
            with self._lock:
                for entry in self.entries:
                    if entry.get("uuid") == uuid and entry.get("totp"):
                        return {
                            "action": action,
                            "totp": str(entry["totp"]),
                            "nonce": resp_nonce_b64,
                            "success": "true",
                        }
            return {"action": action, "totp": "", "nonce": resp_nonce_b64, "success": "true"}

        if action == "get-database-groups":
            with self._lock:
                return {
                    "action": action,
                    "groups": {
                        "defaultGroup": "KeePassXC-Browser Passwords",
                        "defaultGroupAlwaysAllow": False,
                        "groups": list(self.groups),
                    },
                    "nonce": resp_nonce_b64,
                    "success": "true",
                }

        if action == "create-new-group":
            gname = str(inner.get("groupName") or "")
            with self._lock:
                self._next_uuid += 1
                guuid = f"grp-{self._next_uuid}"
                self.groups[0]["children"].append({"name": gname, "uuid": guuid, "children": []})
            return {
                "action": action,
                "name": gname,
                "uuid": guuid,
                "nonce": resp_nonce_b64,
                "success": "true",
            }

        if action == "set-login":
            uuid = str(inner.get("uuid") or "")
            with self._lock:
                if uuid:
                    for entry in self.entries:
                        if entry.get("uuid") == uuid:
                            entry["login"] = str(inner.get("login") or "")
                            entry["password"] = str(inner.get("password") or "")
                            entry["url"] = str(inner.get("url") or "")
                            if inner.get("group"):
                                entry["group"] = str(inner["group"])
                            return {
                                "action": action,
                                "count": 1,
                                "nonce": resp_nonce_b64,
                                "success": "true",
                            }
                self._next_uuid += 1
                new_uuid = f"entry-{self._next_uuid}"
                self.entries.append(
                    {
                        "uuid": new_uuid,
                        "url": str(inner.get("url") or ""),
                        "login": str(inner.get("login") or ""),
                        "password": str(inner.get("password") or ""),
                        "group": str(inner.get("group") or ""),
                        "name": str(inner.get("url") or ""),
                        "stringFields": [],
                    }
                )
            return {
                "action": action,
                "count": 1,
                "nonce": resp_nonce_b64,
                "success": "true",
            }

        return {"action": action, "error": f"Unknown action: {action}", "errorCode": "12"}


def test_merge_env_deletion_and_override() -> None:
    """Setting a key to None deletes inherited general env/secrets."""
    base = {"A": "1", "B": "2", "GH_TOKEN": "kpxc://a:b"}
    override: dict[str, str | None] = {"B": "new", "GH_TOKEN": None, "C": "3"}
    merged = sctl.merge_env(base, override)
    assert merged == {"A": "1", "B": "new", "C": "3"}


def test_yaml_parse_and_profile_inheritance(isolated_home: Path) -> None:
    """Verify general -> binary/service inheritance, extendable mounts, and env deletion."""
    raw = {
        "schema_version": 2,
        "name": "mypai",
        "engine": "bwrap",
        "private_basepath": "~/agent-private",
        "general": {
            "capabilities": {"pid_share": True, "wayland": False, "dbus": False, "systemd": True},
            "mounts": {"private": ["lifeos"], "extra": ["~/agent-shared:agent-shared"]},
            "env": {"KEEP": "yes", "DROP_ME": "secret"},
            "secrets": {
                "GH_TOKEN": "kpxc://browser/important/github.com:GH_PUBLIC_READONLY",
                "HF_TOKEN": "kpxc://browser/huggingface.co:HF_TOKEN_READONLY",
            },
            "helpers": ["mypai-helper"],
        },
        "services": {
            "mypai-pulse": {
                "enabled": True,
                "cmd": "/usr/bin/bun",
                "args": ["run", "pulse.ts"],
                "mounts": {"extra": ["/data/logs:logs:ro"]},
                "env": {"DROP_ME": None, "SVC_ONLY": "1"},
                "secrets": {"HF_TOKEN": None},
            }
        },
        "helpers": {
            "mypai-helper": {
                "enabled": True,
                "cmd": "/usr/bin/python3",
                "args": ["helper.py"],
                "expose_sockets": [
                    {
                        "src": "$XDG_RUNTIME_DIR/mypai-helper/helper.sock",
                        "dst": "$XDG_RUNTIME_DIR/mypai-helper/helper.sock",
                        "ro": False,
                    }
                ],
            }
        },
        "profiles": {
            "antigravity-gui": {
                "capabilities": {"wayland": True, "x11": True, "dbus": True},
                "mounts": {"extra": ["~/projects:projects"]},
            }
        },
        "wrapper": [
            "omp",
            {
                "antigravity": {
                    "profile": "antigravity-gui",
                    "default_args": ["--no-sandbox", "--disable-chromium-sandbox"],
                }
            },
        ],
    }
    cfg = sctl.parse_yaml_config(raw, "mypai")
    # dbus=False forces systemd=False in general
    assert cfg.capabilities["systemd"] is False
    assert cfg.capabilities["pid_share"] is True

    # Profile overlay extends mounts and overrides capabilities
    prof_bin = sctl.build_effective_profile(
        cfg,
        profile_name="antigravity-gui",
        cli_mounts=["/tmp/ad_hoc:ad_hoc:ro"],
        cli_secrets={"HF_TOKEN": "kpxc://browser/huggingface.co:HF_TOKEN_READWRITE"},
    )
    assert prof_bin.capabilities["wayland"] is True
    assert prof_bin.capabilities["dbus"] is True
    assert len(prof_bin.mounts.extra) == 3
    assert prof_bin.secrets["HF_TOKEN"] == "kpxc://browser/huggingface.co:HF_TOKEN_READWRITE"
    assert len(prof_bin.expose_sockets) == 1

    # Service profile deletes DROP_ME and HF_TOKEN
    prof_svc = sctl.build_effective_profile(cfg, service_name="mypai-pulse")
    assert "DROP_ME" not in prof_svc.env
    assert prof_svc.env["KEEP"] == "yes"
    assert prof_svc.env["SVC_ONLY"] == "1"
    assert "HF_TOKEN" not in prof_svc.secrets
    assert prof_svc.secrets["GH_TOKEN"] == "kpxc://browser/important/github.com:GH_PUBLIC_READONLY"


def test_bwrap_and_systemd_builders(isolated_home: Path) -> None:
    """Verify bwrap and systemd property generation with pid_share, ro mounts, and in-memory secrets."""
    cfg = sctl.parse_yaml_config(
        {
            "name": "mypai",
            "general": {
                "capabilities": {
                    "pid_share": True,
                    "ipc_share": False,
                    "hardware": False,
                    "xdg_runtime": True,
                },
                "mounts": {"extra": ["/tmp/ro_src:ro_dst:ro"]},
                "env": {"FOO": "bar"},
            },
        },
        "mypai",
    )
    prof = sctl.build_effective_profile(cfg)
    secrets = {"GH_TOKEN": "s3cr3t_val"}

    bwrap_args = sctl.build_bwrap_args(prof, str(isolated_home), cfg.private_basepath, secrets)
    assert "--unshare-all" not in bwrap_args
    assert "--unshare-ipc" in bwrap_args
    assert "--unshare-pid" not in bwrap_args
    assert "--ro-bind" in bwrap_args
    idx_ro = bwrap_args.index("/tmp/ro_src")
    assert bwrap_args[idx_ro - 1] == "--ro-bind"
    assert "--setenv" in bwrap_args
    # Bug #1 fix: secrets must NEVER appear on bwrap/systemd-run command lines
    assert "s3cr3t_val" not in bwrap_args
    caps_idx = bwrap_args.index("SANDBOX_CAPS")
    assert bwrap_args[caps_idx + 1].startswith("exec,network,xdg_runtime,")

    sd_props = sctl.build_systemd_properties(
        prof, str(isolated_home), cfg.private_basepath, secrets
    )
    assert "PrivateDevices=yes" in sd_props
    assert "PrivateIPC=yes" in sd_props
    assert f"BindReadOnlyPaths=/tmp/ro_src:{isolated_home}/ro_dst" in sd_props
    assert all("s3cr3t_val" not in p for p in sd_props)
    assert any(p.startswith("Environment=SANDBOX_CAPS=exec,network,xdg_runtime,") for p in sd_props)

    hot_prof = sctl.build_effective_profile(
        cfg, sudo_enabled=True, all_access=True, session_mode="hotshell"
    )
    assert sctl.format_sandbox_caps(hot_prof).startswith("hotshell,sudo,all_access,")


def test_run_sandbox_systemd_disables_env_expansion(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """systemd-run must pass --expand-environment=no so shell hooks like ${SRC} are not eaten by systemd."""
    cfg = sctl.parse_yaml_config({"schema_version": 2, "name": "hooktest"}, "hooktest")
    prof = sctl.build_effective_profile(cfg)
    captured: dict[str, list[str]] = {}

    monkeypatch.setattr(sctl, "is_systemd_running", lambda: True)

    class _Done:
        returncode = 0

    def _fake_run(argv: list[str], **_kwargs: object) -> _Done:
        captured["argv"] = list(argv)
        return _Done()

    monkeypatch.setattr(sctl.subprocess, "run", _fake_run)
    hook_cmd = 'SRC="${LAUNCHER_INSTALL_SOURCE:-.}"; echo "${SRC}/src/mypai"'
    rc = sctl.run_sandbox(cfg, prof, ["/bin/bash", "-c", hook_cmd], resolve_secrets=False)
    assert rc == 0
    assert captured["argv"][0] == "systemd-run"
    assert "--expand-environment=no" in captured["argv"]
    assert captured["argv"][-3:] == ["/bin/bash", "-c", hook_cmd]


def test_units_and_desktops_generation(isolated_home: Path) -> None:
    """Verify systemd service, secrets RemainAfterExit, restart backoff, helper wiring, and multi-GUI .desktop files."""
    raw = {
        "schema_version": 2,
        "name": "mypai",
        "general": {
            "secrets": {"GH_TOKEN": "kpxc://browser/important/github.com:GH_PUBLIC_READONLY"}
        },
        "services": {
            "mypai-pulse": {
                "enabled": True,
                "cmd": "/usr/bin/bun",
                "args": ["run", "pulse.ts"],
                "helpers": ["mypai-helper"],
            }
        },
        "helpers": {
            "mypai-helper": {
                "enabled": True,
                "cmd": "/usr/bin/python3",
                "args": ["helper.py"],
            }
        },
        "desktop": [
            {
                "id": "mypai-antigravity",
                "name": "Antigravity (mypai)",
                "exec": "~/.local/bin/antigravity %F",
            },
            {
                "id": "mypai-antigravity-hotshell",
                "name": "Antigravity HotShell (mypai)",
                "exec": "~/.local/bin/sandbox-ctl hotshell --gui mypai",
                "terminal": True,
            },
        ],
    }
    cfg = sctl.parse_yaml_config(raw, "mypai")
    sctl.write_units_and_desktops(cfg)

    svc_text = (isolated_home / ".config" / "systemd" / "user" / "mypai-pulse.service").read_text(
        encoding="utf-8"
    )
    sec_text = (
        isolated_home / ".config" / "systemd" / "user" / "mypai-pulse-secrets.service"
    ).read_text(encoding="utf-8")
    hlp_text = (isolated_home / ".config" / "systemd" / "user" / "mypai-helper.service").read_text(
        encoding="utf-8"
    )
    assert "Wants=mypai-helper.service" in svc_text
    assert "After=mypai-helper.service" in svc_text
    assert "Requires=mypai-pulse-secrets.service" in svc_text
    assert "After=mypai-pulse-secrets.service" in svc_text
    assert "EnvironmentFile=%t/sandbox-ctl/mypai-pulse.env" in svc_text
    assert "StartLimitIntervalSec=600" in svc_text
    assert "StartLimitBurst=10" in svc_text
    assert "RestartMaxDelaySec=120" in svc_text
    assert "RestartSteps=5" in svc_text
    assert "Type=oneshot" in sec_text
    assert "RemainAfterExit=yes" in sec_text
    assert "secret-export mypai --service mypai-pulse" in sec_text
    assert "s3cr3t" not in svc_text
    assert "StartLimitIntervalSec=600" in hlp_text
    assert "RestartMaxDelaySec=120" in hlp_text
    assert "RestartSteps=5" in hlp_text

    desk1 = (
        isolated_home / ".local" / "share" / "applications" / "mypai-antigravity.desktop"
    ).read_text(encoding="utf-8")
    desk2 = (
        isolated_home / ".local" / "share" / "applications" / "mypai-antigravity-hotshell.desktop"
    ).read_text(encoding="utf-8")
    assert "Antigravity (mypai)" in desk1
    assert "Terminal=true" in desk2
    assert "hotshell --gui mypai" in desk2


def test_secret_resolver_uri_and_kpxc(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify native PyNaCl handshake, associate/test-associate, get-logins, get-totp, connection reuse, and CLI secret commands."""
    monkeypatch.setenv("UNIT_TEST_SECRET", "alpha123")
    cfg_file = isolated_home / ".config" / "sandbox-ctl" / "keepassxc-association.json"

    entries = [
        {
            "uuid": "u-hf",
            "url": "https://huggingface.co",
            "login": "hf_user",
            "password": "hf_password",
            "group": "Root/browser",
            "stringFields": [{"KPH: HF_TOKEN_READONLY": "hf_xyz"}],
            "totp": "654321",
        },
        {
            "uuid": "u-gh-ro",
            "url": "https://harness.local",
            "login": "github-readonly",
            "password": "github_pat_distinct_value",
            "group": "Root/mypai",
            "stringFields": [],
        },
        {
            "uuid": "u-hf-ro",
            "url": "https://harness.local",
            "login": "huggingface-readonly",
            "password": "hf_distinct_value",
            "group": "Root/mypai",
            "stringFields": [],
        },
        {
            "uuid": "u-wrong-group",
            "url": "https://harness.local",
            "login": "github-readonly",
            "password": "wrong_group_value",
            "group": "Root/other",
            "stringFields": [],
        },
    ]

    with MockKeePassXCServer(entries=entries) as server:
        monkeypatch.setenv("KEEPASSXC_BROWSER_SOCKET_PATH", server.socket_path)

        # 1. Native association via `sandbox-ctl secret setup` persists 0600 JSON
        assert sctl.cmd_secret(["setup"]) == 0
        out = capsys.readouterr().out
        assert "Associated: id=sandbox-ctl" in out
        assert cfg_file.is_file()
        assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600
        saved = json.loads(cfg_file.read_text(encoding="utf-8"))
        assert len(saved["associations"]) == 1
        assert saved["associations"][0]["id"] == "sandbox-ctl"
        assert saved["associations"][0]["hash"] == server.db_hash

        # 2. `secret status` & `secret groups`
        assert sctl.cmd_secret(["status"]) == 0
        status_out = capsys.readouterr().out
        assert "Config: INSTALLED" in status_out
        assert "Association: VERIFIED (sandbox-ctl)" in status_out

        assert sctl.cmd_secret(["groups"]) == 0
        groups_out = capsys.readouterr().out
        assert "Root" in groups_out and "mypai" in groups_out

        # 3. Single persistent socket reused across multiple resolve() calls + URI cache dedup
        server.connection_count = 0
        server.actions.clear()
        with sctl.SecretResolver() as resolver:
            assert resolver.resolve("env://UNIT_TEST_SECRET") == "alpha123"
            assert resolver.resolve("cmd://echo hello-secret") == "hello-secret"
            assert (
                resolver.normalize_uri("github.com/KPH: ReadOnly") == "kpxc://github.com:ReadOnly"
            )

            assert resolver.resolve("kpxc://browser/huggingface.co:HF_TOKEN_READONLY") == "hf_xyz"
            assert resolver.resolve("kpxc://browser/huggingface.co:username") == "hf_user"
            assert resolver.resolve("kpxc://browser/huggingface.co:totp") == "654321"
            assert (
                resolver.resolve("kpxc://mypai/github-readonly@harness.local")
                == "github_pat_distinct_value"
            )
            assert (
                resolver.resolve("kpxc://mypai/huggingface-readonly@harness.local")
                == "hf_distinct_value"
            )

            # Cached repeat does not trigger another get-logins RPC
            before_actions = len(server.actions)
            assert (
                resolver.resolve("kpxc://mypai/github-readonly@harness.local")
                == "github_pat_distinct_value"
            )
            assert len(server.actions) == before_actions

            # Single persistent socket and single test-associate for all 5 distinct lookups
            assert server.connection_count == 1
            action_names = [a[0] for a in server.actions]
            assert action_names.count("change-public-keys") == 1
            assert action_names.count("test-associate") == 1
            assert action_names.count("get-totp") == 1

            # Missing group / entry raises clear RuntimeError
            with pytest.raises(RuntimeError, match="No matching KeePassXC entry"):
                resolver.resolve("kpxc://nonexistent/harness.local")

        # 4. Uninstall removes association JSON
        assert sctl.cmd_secret(["uninstall"]) == 0
        assert not cfg_file.exists()


def test_secret_resolver_locked_keystore_prompts_and_aborts(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify locked KeePassXC triggers triggerUnlock retry when interactive and raises KeystoreLockedError if still locked."""
    cfg_file = isolated_home / ".config" / "sandbox-ctl" / "keepassxc-association.json"

    with MockKeePassXCServer(locked=True) as server:
        server.pre_associate(cfg_file)
        monkeypatch.setenv("DISPLAY", ":0")
        monkeypatch.delenv("SANDBOX_SECRET_NO_UNLOCK", raising=False)
        now = {"t": 100.0}
        monkeypatch.setattr(sctl.time, "monotonic", lambda: now["t"])
        monkeypatch.setattr(sctl.time, "sleep", lambda s: now.__setitem__("t", now["t"] + s))

        with sctl.SecretResolver(kpxc_socket=server.socket_path, kpxc_config=str(cfg_file)) as res:
            with pytest.raises(sctl.KeystoreLockedError, match="locked"):
                res.resolve("kpxc://browser/huggingface.co:HF_TOKEN_READONLY")

        assert any(env.get("triggerUnlock") == "true" for _, env, _ in server.actions)
        assert "Warning: KeePassXC database is locked" in capsys.readouterr().err

        # SANDBOX_SECRET_NO_UNLOCK=1 skips triggerUnlock prompt and raises immediately
        server.actions.clear()
        monkeypatch.setenv("SANDBOX_SECRET_NO_UNLOCK", "1")
        with sctl.SecretResolver(kpxc_socket=server.socket_path, kpxc_config=str(cfg_file)) as res:
            with pytest.raises(sctl.KeystoreLockedError, match="locked"):
                res.resolve("kpxc://browser/huggingface.co:HF_TOKEN_READONLY")
        assert all(env.get("triggerUnlock") != "true" for _, env, _ in server.actions)


def test_sudo_fail_closed_and_safe_polkit_rule(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify cmd_sudo fails closed, Polkit rule has no cache bypass, and status falls back to sudo test -f."""
    assert sctl.cmd_sudo("sudo", ["id"]) == 1
    rule = sctl.render_polkit_sudo_rule()
    assert "sandbox_sudo_cache" not in rule
    assert "polkit.Result.AUTH_ADMIN" in rule

    monkeypatch.setattr(sctl.Path, "is_file", lambda self: False)
    monkeypatch.setattr(sctl.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(
        sctl.shutil, "which", lambda name: "/usr/bin/sudo" if name == "sudo" else None
    )
    monkeypatch.setattr(
        sctl.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0),
    )
    assert sctl.cmd_system(["sandbox-sudo.rules", "status"]) == 0
    assert "Status: INSTALLED" in capsys.readouterr().out


def test_install_uninstall_and_wrapper_dispatch(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify install creates profile-aware wrappers, run/hotrun match wrappers, and run rejects --sudo."""
    src_dir = tmp_path / "repo"
    src_dir.mkdir()
    yml = src_dir / "mypai.yml"
    yml.write_text(
        sctl._yaml_dump(
            {
                "schema_version": 2,
                "name": "mypai",
                "engine": "bwrap",
                "profiles": {"gui": {"capabilities": {"wayland": True, "x11": True}}},
                "wrapper": [
                    "omp",
                    {"antigravity": {"profile": "gui", "default_args": ["--no-sandbox"]}},
                ],
                "desktop": [{"id": "mypai-test", "name": "Test", "exec": "~/.local/bin/omp"}],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(sctl, "is_systemd_running", lambda: False)
    assert sctl.cmd_install(["mypai", "--no-git-config", "--new-config-from", str(src_dir)]) == 0

    bin_dir = isolated_home / ".local" / "bin"
    assert (bin_dir / "omp").is_file() and not (bin_dir / "omp").is_symlink()
    assert (bin_dir / "antigravity").is_file() and not (bin_dir / "antigravity").is_symlink()
    omp_wrapper = (bin_dir / "omp").read_text(encoding="utf-8")
    agy_wrapper = (bin_dir / "antigravity").read_text(encoding="utf-8")
    assert 'run mypai omp "$@"' in omp_wrapper
    assert 'run --profile gui mypai antigravity "$@"' in agy_wrapper
    assert (isolated_home / ".local" / "share" / "applications" / "mypai-test.desktop").is_file()

    # run/shell reject --sudo and --all-access
    assert sctl.main(["sandbox-ctl", "run", "--sudo", "mypai", "ls"]) == 1
    assert sctl.main(["sandbox-ctl", "shell", "--all-access", "mypai"]) == 1

    # hotrun matches wrapper entry and passes default_args + profile
    captured: dict[str, Any] = {}

    def fake_run_sandbox(cfg: Any, profile: Any, cmd: list[str], **kwargs: Any) -> int:
        captured["caps"] = sctl.format_sandbox_caps(profile)
        captured["cmd"] = cmd
        return 0

    monkeypatch.setattr(sctl, "run_sandbox", fake_run_sandbox)
    monkeypatch.setattr(sctl, "find_real_binary", lambda name: f"/opt/{name}")
    assert sctl.main(["sandbox-ctl", "hotrun", "--sudo", "mypai", "antigravity", "--help"]) == 0
    assert captured["cmd"] == ["/opt/antigravity", "--no-sandbox", "--help"]
    assert captured["caps"].startswith("hotrun,sudo,")
    assert "wayland" in captured["caps"]

    assert sctl.cmd_uninstall("mypai") == 0
    assert not (bin_dir / "omp").exists()
    assert not (bin_dir / "antigravity").exists()
    assert not (isolated_home / ".local" / "share" / "applications" / "mypai-test.desktop").exists()


def test_secret_parse_kpxc_spec_and_store_kpxc(
    tmp_path: Path,
) -> None:
    assert sctl.SecretResolver.parse_kpxc_spec("kpxc://mypai/mypai@dagu.localhost") == (
        "mypai",
        "mypai",
        "dagu.localhost",
        "password",
    )
    assert sctl.SecretResolver.parse_kpxc_spec("mypai/alice@example.com") == (
        "mypai",
        "alice",
        "example.com",
        "password",
    )
    assert sctl.SecretResolver.parse_kpxc_spec("kpxc://browser/important/github.com:GH") == (
        "important",
        "",
        "github.com",
        "GH",
    )
    assert sctl.SecretResolver.parse_kpxc_spec("https://dagu.localhost") == (
        "",
        "",
        "dagu.localhost",
        "password",
    )

    cfg_file = tmp_path / "keepassxc-association.json"
    with MockKeePassXCServer() as server:
        server.pre_associate(cfg_file)
        with sctl.SecretResolver(
            kpxc_socket=server.socket_path, kpxc_config=str(cfg_file)
        ) as resolver:
            # Create new entry via set-login
            group, user, host = resolver.store_kpxc("kpxc://mypai/mypai@dagu.localhost", "s3cr3t")
            assert (group, user, host) == ("mypai", "mypai", "dagu.localhost")
            assert resolver.resolve("kpxc://mypai/mypai@dagu.localhost") == "s3cr3t"
            assert len(server.entries) == 1
            created_uuid = server.entries[0]["uuid"]

            # Update existing entry passes existing uuid in set-login without duplicating
            group2, user2, host2 = resolver.store_kpxc(
                "kpxc://mypai/mypai@dagu.localhost", "rot4t3d"
            )
            assert (group2, user2, host2) == ("mypai", "mypai", "dagu.localhost")
            assert len(server.entries) == 1
            assert server.entries[0]["uuid"] == created_uuid
            assert resolver.resolve("kpxc://mypai/mypai@dagu.localhost") == "rot4t3d"
            set_login_payloads = [inner for act, _, inner in server.actions if act == "set-login"]
            assert len(set_login_payloads) == 2
            assert "uuid" not in set_login_payloads[0]
            assert set_login_payloads[1]["uuid"] == created_uuid
            assert set_login_payloads[1]["group"] == "mypai"

            # Reject custom :field on store
            with pytest.raises(RuntimeError, match="custom field"):
                resolver.store_kpxc("kpxc://mypai/mypai@dagu.localhost:API_KEY", "s3cr3t")


def test_host_seeds_preserve_overwrite_and_flags(tmp_path: Path) -> None:
    """Verify host_seeds parsing, preserve vs overwrite semantics, and --no-seeds / --refresh-seeds."""
    host_dir = tmp_path / "host"
    sb_dir = tmp_path / "sandbox"
    (host_dir / ".config").mkdir(parents=True)
    sb_dir.mkdir(parents=True)

    (host_dir / ".gitconfig").write_text("[user]\nname = Host\n", encoding="utf-8")
    (host_dir / ".config" / "mimeapps.list").write_text(
        "[Default Applications]\nx-scheme-handler/https=librewolf.desktop\n", encoding="utf-8"
    )

    cfg = sctl.parse_yaml_config(
        {
            "schema_version": 2,
            "name": "demo",
            "host_seeds": [
                ".gitconfig",
                {"path": ".config/mimeapps.list", "overwrite": True},
            ],
        },
        "demo",
    )
    assert [(s.path, s.overwrite) for s in cfg.host_seeds] == [
        (".gitconfig", False),
        (".config/mimeapps.list", True),
    ]

    # Pre-existing sandbox files: .gitconfig should be preserved, mimeapps.list overwritten
    (sb_dir / ".gitconfig").write_text("[user]\nname = Sandbox\n", encoding="utf-8")
    (sb_dir / ".config").mkdir(parents=True)
    (sb_dir / ".config" / "mimeapps.list").write_text("stale\n", encoding="utf-8")

    # --no-seeds skips everything
    assert sctl.apply_host_seeds(cfg, sb_dir, no_seeds=True, host_home_dir=host_dir) == []
    assert "stale" in (sb_dir / ".config" / "mimeapps.list").read_text(encoding="utf-8")

    # Normal apply: preserves .gitconfig, overwrites mimeapps.list
    copied = sctl.apply_host_seeds(cfg, sb_dir, host_home_dir=host_dir)
    assert copied == [".config/mimeapps.list"]
    assert "Sandbox" in (sb_dir / ".gitconfig").read_text(encoding="utf-8")
    assert "librewolf.desktop" in (sb_dir / ".config" / "mimeapps.list").read_text(encoding="utf-8")

    # --refresh-seeds overwrites even overwrite=False entries
    refreshed = sctl.apply_host_seeds(cfg, sb_dir, refresh_seeds=True, host_home_dir=host_dir)
    assert refreshed == [".gitconfig", ".config/mimeapps.list"]
    assert "Host" in (sb_dir / ".gitconfig").read_text(encoding="utf-8")

    # Reject path traversal
    with pytest.raises(ValueError, match="relative"):
        sctl.parse_yaml_config({"name": "bad", "host_seeds": ["../etc/passwd"]}, "bad")


def test_run_sandbox_secrets_never_on_cmdline_and_pipe_flag(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug #1 & --pipe: secrets passed via env + value-less --setenv=K (systemd) or inherited env (bwrap)."""
    monkeypatch.setenv("MY_TEST_SECRET", "top_secret_999")
    cfg = sctl.parse_yaml_config(
        {
            "name": "secapp",
            "engine": "systemd",
            "general": {"secrets": {"API_KEY": "env://MY_TEST_SECRET"}},
        },
        "secapp",
    )
    prof = sctl.build_effective_profile(cfg)

    seen: list[tuple[list[str], dict[str, str]]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append((list(cmd), dict(kwargs.get("env") or {})))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(sctl, "is_systemd_running", lambda: True)
    monkeypatch.setattr(sctl.subprocess, "run", fake_run)

    # Systemd engine with pipe_mode=True
    assert sctl.run_sandbox(cfg, prof, ["/usr/bin/true"], pipe_mode=True) == 0
    sd_cmd, sd_env = seen[-1]
    assert "--pipe" in sd_cmd
    assert "--pty" not in sd_cmd
    assert "--setenv=API_KEY" in sd_cmd
    assert all("top_secret_999" not in tok for tok in sd_cmd)
    assert sd_env["API_KEY"] == "top_secret_999"

    # bwrap engine
    prof.engine = "bwrap"
    monkeypatch.setattr(
        sctl.shutil, "which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else None
    )
    assert sctl.run_sandbox(cfg, prof, ["/usr/bin/true"]) == 0
    bw_cmd, bw_env = seen[-1]
    assert all("top_secret_999" not in tok for tok in bw_cmd)
    assert bw_env["API_KEY"] == "top_secret_999"


def test_bwrap_expose_sockets_creates_parent_dir_and_optional_mounts(
    isolated_home: Path,
) -> None:
    """Bug #2 + optional/network mounts: bwrap emits --dir before socket bind and honors network: false."""
    cfg = sctl.parse_yaml_config(
        {
            "schema_version": 2,
            "name": "sockapp",
            "general": {
                "capabilities": {"network": False, "xdg_runtime": True},
                "mounts": {
                    "extra": [
                        {
                            "src": "/tmp/never_created_dir",
                            "dst": "opt_dst",
                            "ro": True,
                            "create": False,
                            "optional": True,
                        }
                    ]
                },
                "helpers": ["h1"],
            },
            "helpers": {
                "h1": {
                    "cmd": "/usr/bin/true",
                    "expose_sockets": [
                        {
                            "src": "$XDG_RUNTIME_DIR/mypai/bridge.sock",
                            "dst": "$XDG_RUNTIME_DIR/mypai/bridge.sock",
                            "ro": False,
                        }
                    ],
                }
            },
        },
        "sockapp",
    )
    prof = sctl.build_effective_profile(cfg)
    bw = sctl.build_bwrap_args(prof, str(isolated_home), cfg.private_basepath)
    assert "--share-net" not in bw
    sock_dst = f"{isolated_home.parent / 'run'}/mypai/bridge.sock"
    sock_dir = f"{isolated_home.parent / 'run'}/mypai"
    dir_idx = bw.index("--dir")
    assert bw[dir_idx + 1] == sock_dir
    bind_idx = bw.index(sock_dst)
    assert dir_idx < bind_idx
    assert bw[bind_idx - 1] == "--bind-try"
    assert bw[bind_idx + 1] == sock_dst
    assert "--ro-bind-try" in bw
    assert not Path("/tmp/never_created_dir").exists()

    sd = sctl.build_systemd_properties(prof, str(isolated_home), cfg.private_basepath)
    assert "PrivateNetwork=yes" in sd
    assert f"BindReadOnlyPaths=-/tmp/never_created_dir:{isolated_home}/opt_dst" in sd


def test_v1_schema_rejected_and_resume_socket_retry(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v1 schema is rejected clearly, and SecretResolver retries transient ConnectionError/socket resets."""
    with pytest.raises(ValueError, match="Unsupported schema_version: 1"):
        sctl.parse_yaml_config({"schema_version": 1, "name": "legacyapp"}, "legacyapp")

    cfg_file = isolated_home / ".config" / "sandbox-ctl" / "keepassxc-association.json"
    entries = [
        {
            "uuid": "u-resume",
            "url": "https://resume.localhost",
            "login": "mypai",
            "password": "recovered_after_reset",
            "group": "Root/mypai",
            "stringFields": [],
        }
    ]
    with MockKeePassXCServer(entries=entries) as server:
        server.pre_associate(cfg_file)
        monkeypatch.setattr(sctl.time, "sleep", lambda _s: None)
        with sctl.SecretResolver(
            kpxc_socket=server.socket_path,
            kpxc_config=str(cfg_file),
            wait_unlock_s=5.0,
            poll_interval_s=0.05,
        ) as resolver:
            attempts = {"n": 0}
            real_get_client = resolver._get_client

            def flaky_get_client(*, wait_s: float | None = None) -> Any:
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise ConnectionResetError("socket dropped on suspend")
                if attempts["n"] == 2:
                    raise sctl.KeystoreSocketError("socket recreating")
                return real_get_client(wait_s=wait_s)

            monkeypatch.setattr(resolver, "_get_client", flaky_get_client)
            res = resolver.resolve_map({"TOK": "kpxc://mypai/mypai@resume.localhost"})
            assert res == {"TOK": "recovered_after_reset"}
            assert attempts["n"] == 3


def test_secret_resolver_boot_wait_unlock_non_tty(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug #4: wait_unlock_s polls socket appearance and retries locked DB even without DISPLAY/TTY."""
    cfg_file = isolated_home / ".config" / "sandbox-ctl" / "keepassxc-association.json"
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("SANDBOX_SECRET_NO_UNLOCK", raising=False)

    entries = [
        {
            "uuid": "u-demo",
            "url": "https://demo.localhost",
            "login": "mypai",
            "password": "unlocked_ok",
            "group": "Root/mypai",
            "stringFields": [],
        }
    ]
    with MockKeePassXCServer(entries=entries, locked=True, unlock_after_locked_calls=2) as server:
        server.pre_associate(cfg_file)
        real_is_socket = sctl._is_socket
        sock_checks = {"n": 0}

        def delayed_is_socket(path: str) -> bool:
            if path != server.socket_path:
                return False
            sock_checks["n"] += 1
            if sock_checks["n"] < 2:
                return False
            return real_is_socket(path)

        monkeypatch.setattr(sctl, "_is_socket", delayed_is_socket)
        monkeypatch.setattr(sctl.time, "sleep", lambda _s: None)

        with sctl.SecretResolver(
            kpxc_socket=server.socket_path,
            kpxc_config=str(cfg_file),
            wait_unlock_s=5.0,
            poll_interval_s=0.05,
        ) as resolver:
            res = resolver.resolve_map({"TOKEN": "kpxc://mypai/mypai@demo.localhost"})

        assert res == {"TOKEN": "unlocked_ok"}
        assert sock_checks["n"] >= 2
        assert server.locked_calls == 3
        assert any(env.get("triggerUnlock") == "true" for _, env, _ in server.actions)


def test_secret_resolver_interactive_unlock_polls_after_code1(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Interactive unlock (wait_unlock_s=0 with DISPLAY) polls after immediate code 1 instead of exiting early."""
    cfg_file = isolated_home / ".config" / "sandbox-ctl" / "keepassxc-association.json"
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.delenv("SANDBOX_SECRET_NO_UNLOCK", raising=False)

    entries = [
        {
            "uuid": "u-interactive",
            "url": "https://demo.localhost",
            "login": "mypai",
            "password": "interactive_unlocked_ok",
            "group": "Root/mypai",
            "stringFields": [],
        }
    ]
    # Locked for initial probe (call 1), triggerUnlock attempt (call 2), and 1 poll (call 3);
    # unlocks on call 4 and emits an unsolicited {"action": "database-unlocked"} broadcast.
    with MockKeePassXCServer(
        entries=entries, locked=True, unlock_after_locked_calls=3, emit_unlock_event=True
    ) as server:
        server.pre_associate(cfg_file)
        monkeypatch.setattr(sctl.time, "sleep", lambda _s: None)

        with sctl.SecretResolver(
            kpxc_socket=server.socket_path,
            kpxc_config=str(cfg_file),
            wait_unlock_s=0.0,
            poll_interval_s=0.05,
        ) as resolver:
            res = resolver.resolve("kpxc://mypai/mypai@demo.localhost")

        assert res == "interactive_unlocked_ok"
        assert server.locked_calls == 4
        trigger_calls = [env for _, env, _ in server.actions if env.get("triggerUnlock") == "true"]
        assert len(trigger_calls) == 1


def test_secret_resolver_multi_db_association(isolated_home: Path) -> None:
    """Verify multi-DB keepassxc-association.json falls through errorCode 8 to matching DB."""
    cfg_file = isolated_home / ".config" / "sandbox-ctl" / "keepassxc-association.json"
    entries = [
        {
            "uuid": "u-multi",
            "url": "https://service.localhost",
            "login": "mypai",
            "password": "multi_db_secret",
            "group": "Root/mypai",
            "stringFields": [],
        }
    ]
    with MockKeePassXCServer(entries=entries, db_hash="dbhash-second") as server:
        # Save an unrelated DB association first, then the matching DB association
        other_key = base64.b64encode(bytes(PrivateKey.generate().public_key)).decode("ascii")
        sctl.KeePassXCClient.save_association(
            cfg_file, {"id": "other-db", "key": other_key, "hash": "dbhash-first"}
        )
        server.pre_associate(cfg_file, assoc_id="mypai-db")

        with sctl.SecretResolver(
            kpxc_socket=server.socket_path, kpxc_config=str(cfg_file)
        ) as resolver:
            assert resolver.resolve("kpxc://mypai/mypai@service.localhost") == "multi_db_secret"
            assert server.connection_count == 1
            test_assoc_ids = [
                inner["id"] for act, _, inner in server.actions if act == "test-associate"
            ]
            assert test_assoc_ids == ["other-db", "mypai-db"]


def test_v2_strict_validation_and_scoped_helpers(isolated_home: Path) -> None:
    """Verify v2 rejects singular service/isolated_helper/sidecars/unknown helpers and scopes helper sockets."""
    with pytest.raises(ValueError, match="singular 'service:'"):
        sctl.parse_yaml_config(
            {"schema_version": 2, "name": "x", "service": {"enabled": True}}, "x"
        )
    with pytest.raises(ValueError, match="singular 'isolated_helper:'"):
        sctl.parse_yaml_config(
            {"schema_version": 2, "name": "x", "isolated_helper": {"enabled": True}}, "x"
        )
    with pytest.raises(ValueError, match="sidecars"):
        sctl.parse_yaml_config(
            {
                "schema_version": 2,
                "name": "x",
                "services": {"s1": {"cmd": "/bin/true", "sidecars": [{"name": "sc"}]}},
            },
            "x",
        )
    with pytest.raises(ValueError, match="unknown helper"):
        sctl.parse_yaml_config(
            {
                "schema_version": 2,
                "name": "x",
                "services": {"s1": {"cmd": "/bin/true", "helpers": ["missing"]}},
            },
            "x",
        )

    raw_v2 = {
        "schema_version": 2,
        "name": "mypai",
        "persistent_home": "~/.local/sandbox/custom-mypai",
        "slices": {
            "mypai": {"description": "MyPAI Root"},
            "mypai-io": {"description": "MyPAI I/O", "cpu_weight": 200},
            "mypai-workflows": {"cpu_weight": 50, "memory_high": "4G", "memory_max": "8G"},
        },
        "targets": {
            "mypai": {
                "description": "MyPAI Stack",
                "wants": ["mypai-io.target", "mypai-workflows.target"],
                "startup_delay": "60s",
            },
            "mypai-io": {"part_of": ["mypai.target"]},
            "mypai-workflows": {"part_of": ["mypai.target"]},
        },
        "general": {
            "capabilities": {"dbus": False, "xdg_runtime": True},
            "env": {"BASE": "1"},
            "secrets": {"GW_TOK": "env://GW_TOK_VAL"},
        },
        "helpers": {
            "mypai-desktop-bridge": {
                "cmd": "/usr/bin/python3",
                "args": ["bridge.py"],
                "slice": "mypai-io",
                "expose_sockets": [
                    {
                        "src": "$XDG_RUNTIME_DIR/mypai/desktop-bridge.sock",
                        "dst": "$XDG_RUNTIME_DIR/mypai/desktop-bridge.sock",
                    }
                ],
                "unit": {"part_of": ["mypai-io.target"], "wanted_by": ["mypai-io.target"]},
                "systemd": {"runtime_directory": "mypai", "runtime_directory_preserve": True},
            },
            "mypai-dbus-secrets-proxy": {
                "cmd": "/usr/bin/xdg-dbus-proxy",
                "args": ["--filter"],
                "slice": "mypai-io",
                "expose_sockets": [
                    {
                        "src": "$XDG_RUNTIME_DIR/mypai/dbus-secrets.sock",
                        "dst": "$XDG_RUNTIME_DIR/mypai/dbus-secrets.sock",
                    }
                ],
                "unit": {"part_of": ["mypai-io.target"], "wanted_by": ["mypai-io.target"]},
                "systemd": {"runtime_directory": "mypai", "runtime_directory_preserve": True},
            },
        },
        "services": {
            "mypai-gateway": {
                "cmd": "$HOME/.local/bin/mypai-principal-gateway",
                "slice": "mypai-io.slice",
                "helpers": ["mypai-desktop-bridge"],
                "unit": {
                    "after": ["mypai-signal-cli.service"],
                    "wants": ["mypai-signal-cli.service"],
                    "part_of": ["mypai-io.target"],
                    "wanted_by": ["mypai-io.target"],
                },
                "systemd": {
                    "restart": "always",
                    "restart_sec": 5,
                    "protect_proc": "invisible",
                    "restrict_namespaces": True,
                    "restrict_suidsgid": True,
                    "exec_start_pre": ["-/usr/bin/true"],
                    "exec_stop_post": ["-/usr/bin/true"],
                },
            },
            "mypai-dagu": {
                "cmd": "/usr/bin/dagu",
                "args": ["start-all"],
                "slice": "mypai-workflows.slice",
                "helpers": ["mypai-dbus-secrets-proxy"],
                "secrets": {"GW_TOK": None},
                "unit": {
                    "part_of": ["mypai-workflows.target"],
                    "wanted_by": ["mypai-workflows.target"],
                },
                "systemd": {
                    "success_exit_status": [3, 4],
                    "restart_force_exit_status": "3 4",
                },
            },
        },
        "profiles": {
            "headless-agy": {
                "helpers": ["mypai-dbus-secrets-proxy"],
                "env": {
                    "DBUS_SESSION_BUS_ADDRESS": "unix:path=$XDG_RUNTIME_DIR/mypai/dbus-secrets.sock"
                },
            }
        },
    }
    cfg = sctl.parse_yaml_config(raw_v2, "mypai")

    # Scoped helper socket isolation
    prof_default = sctl.build_effective_profile(cfg)
    assert prof_default.persistent_home == str(isolated_home / ".local/sandbox/custom-mypai")
    assert prof_default.expose_sockets == []

    prof_gw = sctl.build_effective_profile(cfg, service_name="mypai-gateway")
    assert [Path(s.dst).name for s in prof_gw.expose_sockets] == ["desktop-bridge.sock"]

    prof_dagu = sctl.build_effective_profile(cfg, service_name="mypai-dagu")
    assert [Path(s.dst).name for s in prof_dagu.expose_sockets] == ["dbus-secrets.sock"]
    assert prof_dagu.secrets == {}

    prof_agy = sctl.build_effective_profile(cfg, profile_name="headless-agy")
    assert [Path(s.dst).name for s in prof_agy.expose_sockets] == ["dbus-secrets.sock"]

    # Render & write all units + verify manifest cleanup
    written = sctl.write_units_and_desktops(cfg)
    u_dir = isolated_home / ".config" / "systemd" / "user"
    expected_units = {
        "mypai.slice",
        "mypai-io.slice",
        "mypai-workflows.slice",
        "mypai.target",
        "mypai.timer",
        "mypai-io.target",
        "mypai-workflows.target",
        "mypai-desktop-bridge.service",
        "mypai-dbus-secrets-proxy.service",
        "mypai-gateway.service",
        "mypai-gateway-secrets.service",
        "mypai-dagu.service",
    }
    assert expected_units.issubset(set(written))
    assert "mypai-dagu-secrets.service" not in written

    io_slice = (u_dir / "mypai-io.slice").read_text(encoding="utf-8")
    assert "CPUWeight=200" in io_slice
    wf_slice = (u_dir / "mypai-workflows.slice").read_text(encoding="utf-8")
    assert "MemoryHigh=4G" in wf_slice and "MemoryMax=8G" in wf_slice

    timer_text = (u_dir / "mypai.timer").read_text(encoding="utf-8")
    assert "OnActiveSec=60s" in timer_text and "Unit=mypai.target" in timer_text

    gw_unit = (u_dir / "mypai-gateway.service").read_text(encoding="utf-8")
    assert "Slice=mypai-io.slice" in gw_unit
    assert "Wants=mypai-desktop-bridge.service" in gw_unit
    assert "PartOf=mypai-io.target" in gw_unit
    assert "WantedBy=mypai-io.target" in gw_unit
    assert "ProtectProc=invisible" in gw_unit
    assert "RestrictNamespaces=yes" in gw_unit
    assert "RestrictSUIDSGID=yes" in gw_unit
    assert "Requires=mypai-gateway-secrets.service" in gw_unit
    assert "EnvironmentFile=%t/sandbox-ctl/mypai-gateway.env" in gw_unit
    assert "dbus-secrets.sock" not in gw_unit

    gw_sec = (u_dir / "mypai-gateway-secrets.service").read_text(encoding="utf-8")
    assert "--service mypai-gateway" in gw_sec
    assert "--wait-unlock 120" in gw_sec

    dagu_unit = (u_dir / "mypai-dagu.service").read_text(encoding="utf-8")
    assert "SuccessExitStatus=3 4" in dagu_unit
    assert "RestartForceExitStatus=3 4" in dagu_unit
    assert "desktop-bridge.sock" not in dagu_unit
    assert "dbus-secrets.sock" in dagu_unit

    hlp_unit = (u_dir / "mypai-desktop-bridge.service").read_text(encoding="utf-8")
    assert "RuntimeDirectory=mypai" in hlp_unit
    assert "RuntimeDirectoryPreserve=yes" in hlp_unit

    # Removing a service cleans up stale generated unit files via manifest
    del cfg.services["mypai-dagu"]
    sctl.write_units_and_desktops(cfg)
    assert not (u_dir / "mypai-dagu.service").exists()
    assert (u_dir / "mypai-gateway.service").exists()

    # Uninstall cleans up everything
    yml_file = u_dir / "mypai.yml"
    yml_file.write_text(sctl._yaml_dump(raw_v2), encoding="utf-8")
    sctl.write_units_and_desktops(sctl.load_config("mypai"))
    assert sctl.cmd_uninstall("mypai") == 0
    for uname in expected_units:
        assert not (u_dir / uname).exists()


def test_explicit_target_unit_and_secret_export_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sctl = load_sandbox_ctl()
    home = tmp_path / "home"
    xdg_run = tmp_path / "run"
    u_dir = home / ".config" / "systemd" / "user"
    u_dir.mkdir(parents=True)
    xdg_run.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_run))

    # 1. `sandbox-ctl restart mypai.target` must pass `mypai.target` (never `mypai.target.service`)
    calls: list[list[str]] = []

    class _FakeRes:
        returncode = 0

    def _fake_run(cmd: list[str], **_kwargs: Any) -> _FakeRes:
        calls.append(cmd)
        return _FakeRes()

    monkeypatch.setattr(sctl.subprocess, "run", _fake_run)
    assert sctl.main(["sandbox-ctl", "restart", "mypai.target"]) == 0
    assert calls[-1] == ["systemctl", "--user", "restart", "mypai.target"]

    # 2. `cmd_secret_export` reuses valid 0600 RAM env file, refreshes on --refresh, and dedups --all
    raw_v2 = {
        "schema_version": 2,
        "general": {"secrets": {"TOK": "kpxc://mypai/tok.localhost"}},
        "helpers": {
            "h1": {
                "enabled": True,
                "cmd": "/usr/bin/true",
                "secrets": {"TOK": "kpxc://mypai/tok.localhost"},
            }
        },
        "services": {
            "s1": {
                "enabled": True,
                "cmd": "/usr/bin/true",
                "secrets": {"EXTRA": "kpxc://mypai/extra.localhost"},
            }
        },
    }
    (u_dir / "demo.yml").write_text(sctl._yaml_dump(raw_v2), encoding="utf-8")

    lookups: list[str] = []

    def _fake_kpxc(self: Any, spec: str) -> str:
        lookups.append(spec)
        return f"val-{len(lookups)}"

    monkeypatch.setattr(sctl.SecretResolver, "_resolve_kpxc", _fake_kpxc)

    # First --all resolves each unique kpxc:// URI only once (deduped across h1 and s1)
    assert sctl.cmd_secret_export(["demo", "--all"]) == 0
    assert lookups == ["mypai/tok.localhost", "mypai/extra.localhost"]

    # Second run without --refresh reuses existing 0600 RAM files (0 KeePassXC calls!)
    lookups.clear()
    assert sctl.cmd_secret_export(["demo", "--service", "s1"]) == 0
    assert sctl.cmd_secret_export(["demo", "--helper", "h1"]) == 0
    assert lookups == []

    # --refresh forces re-resolution from KeePassXC
    assert sctl.cmd_secret_export(["demo", "--service", "s1", "--refresh"]) == 0
    assert len(lookups) == 2


def test_resolve_target_cwd_symlinked_rw_mount(isolated_home: Path, tmp_path: Path) -> None:
    """Symlinked RW extra mount (e.g. ~/public -> /data/public) maps resolved CWD into sandbox RW dst."""
    real_data = tmp_path / "data"
    real_public = real_data / "public"
    real_music = real_public / "music"
    real_music.mkdir(parents=True)

    symlink_public = isolated_home / "public"
    symlink_public.symlink_to(real_public)

    cfg = sctl.parse_yaml_config(
        {
            "schema_version": 2,
            "name": "mypai",
            "general": {
                "mounts": {
                    "extra": [
                        f"{real_data}:data_ro:ro",
                        "~/public:public",
                    ]
                }
            },
        },
        "mypai",
    )
    prof = sctl.build_effective_profile(cfg)

    # Physical path returned by os.getcwd() after `cd ~/public/music` maps to RW ~/public/music
    assert (
        sctl.resolve_target_cwd(prof, cfg.private_basepath, host_cwd=str(real_music))
        == f"{isolated_home}/public/music"
    )
    # Exact mount root also maps cleanly
    assert (
        sctl.resolve_target_cwd(prof, cfg.private_basepath, host_cwd=str(real_public))
        == f"{isolated_home}/public"
    )
    # Logical symlink path maps to the same RW destination
    assert (
        sctl.resolve_target_cwd(prof, cfg.private_basepath, host_cwd=str(symlink_public / "music"))
        == f"{isolated_home}/public/music"
    )
    # Sibling directory outside ~/public still maps to the broader RO parent mount
    other_dir = real_data / "other"
    other_dir.mkdir()
    assert (
        sctl.resolve_target_cwd(prof, cfg.private_basepath, host_cwd=str(other_dir))
        == f"{isolated_home}/data_ro/other"
    )
    # When two mounts point to the same physical target (one RO, one RW), RW wins
    cfg_tie = sctl.parse_yaml_config(
        {
            "schema_version": 2,
            "name": "mypai",
            "general": {
                "mounts": {
                    "extra": [
                        f"{real_public}:public_ro:ro",
                        "~/public:public",
                    ]
                }
            },
        },
        "mypai",
    )
    prof_tie = sctl.build_effective_profile(cfg_tie)
    assert (
        sctl.resolve_target_cwd(prof_tie, cfg_tie.private_basepath, host_cwd=str(real_music))
        == f"{isolated_home}/public/music"
    )


def test_xdg_runtime_false_and_dbus_false_masking(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D4-1 & D4-9: xdg_runtime: false masks host_run & xdg_run and unsets XDG_RUNTIME_DIR; dbus: false masks system bus."""
    custom_xdg = tmp_path / "custom-xdg-run"
    custom_xdg.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(custom_xdg))
    host_run = f"/run/user/{sctl.host_uid()}"

    cfg = sctl.parse_yaml_config(
        {
            "schema_version": 2,
            "name": "locked",
            "general": {
                "capabilities": {
                    "xdg_runtime": False,
                    "dbus": False,
                    "wayland": False,
                    "audio": False,
                    "x11": False,
                }
            },
        },
        "locked",
    )
    prof = sctl.build_effective_profile(cfg)

    sd_props = sctl.build_systemd_properties(prof, str(isolated_home), cfg.private_basepath)
    assert "UnsetEnvironment=XDG_RUNTIME_DIR" in sd_props
    assert all(not p.startswith("Environment=XDG_RUNTIME_DIR=") for p in sd_props)
    assert f"InaccessiblePaths=-{host_run}" in sd_props
    assert f"InaccessiblePaths=-{custom_xdg}" in sd_props
    assert "InaccessiblePaths=-/run/dbus/system_bus_socket" in sd_props

    bw_args = sctl.build_bwrap_args(prof, str(isolated_home), cfg.private_basepath)
    assert "--unsetenv" in bw_args
    unset_idx = bw_args.index("--unsetenv")
    assert bw_args[unset_idx + 1] == "XDG_RUNTIME_DIR"
    # custom_xdg must be masked via --tmpfs
    tmpfs_targets = [bw_args[i + 1] for i, tok in enumerate(bw_args) if tok == "--tmpfs"]
    assert str(custom_xdg) in tmpfs_targets
    if Path(host_run).is_dir():
        assert host_run in tmpfs_targets
    if Path("/run/dbus").is_dir():
        assert "/run/dbus" in tmpfs_targets
    # Must NOT set XDG_RUNTIME_DIR
    setenv_keys = [bw_args[i + 1] for i, tok in enumerate(bw_args) if tok == "--setenv"]
    assert "XDG_RUNTIME_DIR" not in setenv_keys

    # When a helper exposes a socket under XDG_RUNTIME_DIR even with xdg_runtime: false,
    # systemd must use TemporaryFileSystem instead of InaccessiblePaths for that runtime dir.
    cfg_sock = sctl.parse_yaml_config(
        {
            "schema_version": 2,
            "name": "locked-sock",
            "general": {
                "capabilities": {"xdg_runtime": False, "dbus": False},
                "helpers": ["h1"],
            },
            "helpers": {
                "h1": {
                    "cmd": "/usr/bin/true",
                    "expose_sockets": [
                        {
                            "src": "$XDG_RUNTIME_DIR/mypai/sock",
                            "dst": "$XDG_RUNTIME_DIR/mypai/sock",
                            "ro": False,
                        }
                    ],
                }
            },
        },
        "locked-sock",
    )
    prof_sock = sctl.build_effective_profile(cfg_sock)
    sd_sock = sctl.build_systemd_properties(
        prof_sock, str(isolated_home), cfg_sock.private_basepath
    )
    assert "UnsetEnvironment=XDG_RUNTIME_DIR" in sd_sock
    assert f"TemporaryFileSystem={custom_xdg}" in sd_sock
    assert f"InaccessiblePaths=-{custom_xdg}" not in sd_sock


def test_symlink_escape_guards_in_host_writes(isolated_home: Path, tmp_path: Path) -> None:
    """D4-2: initialize_sandbox, apply_host_seeds, and _ensure_mount_target refuse escaping symlinks."""
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    victim_file = outside_dir / "victim.txt"
    victim_file.write_text("KEEP_ME\n", encoding="utf-8")

    # 1. initialize_sandbox: .local symlinked outside persistent_home
    cfg = sctl.parse_yaml_config(
        {
            "schema_version": 2,
            "name": "sym1",
            "general": {"capabilities": {"user_podman": True}},
        },
        "sym1",
    )
    prof = sctl.build_effective_profile(cfg)
    p_home = Path(prof.persistent_home)
    p_home.mkdir(parents=True, exist_ok=True)
    (p_home / ".local").symlink_to(outside_dir)
    with pytest.raises(ValueError, match="symlink traversal"):
        sctl.initialize_sandbox(prof)
    assert not (outside_dir / "bin" / sctl.LAUNCHER_NAME).exists()

    # 2. initialize_sandbox: .config symlinked outside persistent_home (user_podman containers.conf)
    cfg1b = sctl.parse_yaml_config(
        {
            "schema_version": 2,
            "name": "sym1b",
            "general": {"capabilities": {"user_podman": True}},
        },
        "sym1b",
    )
    prof1b = sctl.build_effective_profile(cfg1b)
    p_home1b = Path(prof1b.persistent_home)
    p_home1b.mkdir(parents=True, exist_ok=True)
    (p_home1b / ".config").symlink_to(outside_dir)
    with pytest.raises(ValueError, match="symlink traversal"):
        sctl.initialize_sandbox(prof1b)
    assert not (outside_dir / "containers" / "containers.conf").exists()

    # 3. apply_host_seeds: target file symlinked to outside victim file
    host_dir = tmp_path / "host_seeds_src"
    host_dir.mkdir()
    (host_dir / ".gitconfig").write_text("OVERWRITTEN\n", encoding="utf-8")
    seed_cfg = sctl.parse_yaml_config(
        {
            "schema_version": 2,
            "name": "sym2",
            "host_seeds": [{"path": ".gitconfig", "overwrite": True}],
        },
        "sym2",
    )
    sb_home2 = tmp_path / "sb_home2"
    sb_home2.mkdir()
    (sb_home2 / ".gitconfig").symlink_to(victim_file)
    with pytest.raises(ValueError, match="symlink traversal"):
        sctl.apply_host_seeds(seed_cfg, sb_home2, host_home_dir=host_dir)
    assert victim_file.read_text(encoding="utf-8") == "KEEP_ME\n"

    # 4. apply_host_seeds: intermediate parent directory symlinked outside persistent_home
    (host_dir / ".config").mkdir()
    (host_dir / ".config" / "mimeapps.list").write_text("BAD\n", encoding="utf-8")
    seed_cfg2 = sctl.parse_yaml_config(
        {
            "schema_version": 2,
            "name": "sym3",
            "host_seeds": [{"path": ".config/mimeapps.list", "overwrite": True}],
        },
        "sym3",
    )
    sb_home3 = tmp_path / "sb_home3"
    sb_home3.mkdir()
    (sb_home3 / ".config").symlink_to(outside_dir)
    with pytest.raises(ValueError, match="symlink traversal"):
        sctl.apply_host_seeds(seed_cfg2, sb_home3, host_home_dir=host_dir)
    assert not (outside_dir / "mimeapps.list").exists()

    # 5. _ensure_mount_target: intermediate component symlinked outside persistent_home
    sb_home4 = tmp_path / "sb_home4"
    sb_home4.mkdir()
    (sb_home4 / "escape").symlink_to(outside_dir)
    with pytest.raises(ValueError, match="symlink traversal"):
        sctl._ensure_mount_target(
            str(tmp_path / "host_src"),
            f"{isolated_home}/escape/nested_dir",
            str(sb_home4),
            create_host=False,
        )
    assert not (outside_dir / "nested_dir").exists()


def test_cmd_install_fails_nonzero_on_hook_error(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D4-3: cmd_install returns non-zero immediately on host_install or install hook failure."""
    src_dir = tmp_path / "repo"
    src_dir.mkdir()
    systemctl_calls: list[list[str]] = []
    sandbox_hooks_seen: list[list[str]] = []

    monkeypatch.setattr(sctl, "is_systemd_running", lambda: True)
    real_run = subprocess.run

    def _spy_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if cmd and cmd[0] == "systemctl":
            systemctl_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(sctl.subprocess, "run", _spy_run)

    # Case 1: host_install fails -> returns non-zero before sandbox install hooks and systemctl
    (src_dir / "failhost.yml").write_text(
        sctl._yaml_dump(
            {
                "schema_version": 2,
                "name": "failhost",
                "engine": "bwrap",
                "hooks": {
                    "run_uninstall_before_install": False,
                    "host_install": ["exit 42"],
                    "install": ["echo should-not-run"],
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sctl,
        "run_sandbox",
        lambda cfg, prof, cmd, **kw: (sandbox_hooks_seen.append(cmd), 0)[1],
    )
    rc = sctl.cmd_install(["failhost", "--no-seeds", "--new-config-from", str(src_dir)])
    assert rc == 42
    assert sandbox_hooks_seen == []
    assert systemctl_calls == []

    # Case 2: sandbox install hook fails -> returns non-zero before systemctl
    (src_dir / "failsb.yml").write_text(
        sctl._yaml_dump(
            {
                "schema_version": 2,
                "name": "failsb",
                "engine": "bwrap",
                "hooks": {
                    "run_uninstall_before_install": False,
                    "install": ["exit 17"],
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(sctl, "run_sandbox", lambda cfg, prof, cmd, **kw: 17)
    rc2 = sctl.cmd_install(["failsb", "--no-seeds", "--new-config-from", str(src_dir)])
    assert rc2 == 17
    assert systemctl_calls == []


def test_atomic_copy_exec_and_scriptcopy_same_file(isolated_home: Path, tmp_path: Path) -> None:
    """D4-4: _atomic_copy_exec handles same-file no-op and atomic replace with 0o755."""
    src = tmp_path / "script.py"
    src.write_text("#!/usr/bin/env python3\nprint('v1')\n", encoding="utf-8")
    src.chmod(0o644)

    # Same file -> clean no-op (no SameFileError)
    sctl._atomic_copy_exec(src, src)

    # Atomic replace into new and existing destination
    dst = tmp_path / "bin" / "sandbox-ctl"
    sctl._atomic_copy_exec(src, dst)
    assert dst.read_text(encoding="utf-8") == "#!/usr/bin/env python3\nprint('v1')\n"
    assert stat.S_IMODE(dst.stat().st_mode) == 0o755
    old_ino = dst.stat().st_ino

    src.write_text("#!/usr/bin/env python3\nprint('v2')\n", encoding="utf-8")
    sctl._atomic_copy_exec(src, dst)
    assert dst.read_text(encoding="utf-8") == "#!/usr/bin/env python3\nprint('v2')\n"
    assert dst.stat().st_ino != old_ino
    assert stat.S_IMODE(dst.stat().st_mode) == 0o755
    assert [p.name for p in dst.parent.iterdir()] == ["sandbox-ctl"]

    # scriptcopy subcommand copies to ~/.local/bin/sandbox-ctl cleanly
    assert sctl.main(["sandbox-ctl", "scriptcopy"]) == 0
    installed = isolated_home / ".local" / "bin" / sctl.LAUNCHER_NAME
    assert installed.is_file()
    assert stat.S_IMODE(installed.stat().st_mode) == 0o755


def test_map_under_ro_parent_longer_realpath_vs_symlinked_rw_child(
    isolated_home: Path, tmp_path: Path
) -> None:
    """D4-5: _map_under compares realpath specificity in both branches so symlinked RW child beats RO parent."""
    long_parent = tmp_path / "very_long_host_storage_volume_root" / "data"
    child_rw = long_parent / "public"
    sub = child_rw / "notes"
    sub.mkdir(parents=True)

    # Short symlink name ~/p -> .../very_long_host_storage_volume_root/data/public
    short_link = isolated_home / "p"
    short_link.symlink_to(child_rw)

    cfg = sctl.parse_yaml_config(
        {
            "schema_version": 2,
            "name": "spec",
            "general": {
                "mounts": {
                    "extra": [
                        f"{long_parent}:data_ro:ro",
                        "~/p:public",
                    ]
                }
            },
        },
        "spec",
    )
    prof = sctl.build_effective_profile(cfg)

    # Lexical CWD through short symlink ~/p/notes must still map to RW ~/public/notes, not RO ~/data_ro/public/notes
    assert (
        sctl.resolve_target_cwd(prof, cfg.private_basepath, host_cwd=str(short_link / "notes"))
        == f"{isolated_home}/public/notes"
    )
    # Physical CWD maps identically
    assert (
        sctl.resolve_target_cwd(prof, cfg.private_basepath, host_cwd=str(sub))
        == f"{isolated_home}/public/notes"
    )


def test_systemd_environment_quoting(isolated_home: Path) -> None:
    """D4-7: build_systemd_properties and render_isolated_helper_unit safely quote special Environment= values."""
    cfg = sctl.parse_yaml_config(
        {
            "schema_version": 2,
            "name": "envq",
            "general": {
                "env": {
                    "SIMPLE": "plain_val",
                    "WITH_SPACE": "hello world",
                    "WITH_QUOTE": 'say "hi" \\ now',
                    "WITH_SINGLE": "it's ok",
                    "WITH_NEWLINE": "line1\nline2",
                }
            },
            "helpers": {
                "h_env": {
                    "enabled": True,
                    "cmd": "/usr/bin/true",
                    "env": {
                        "PLAIN": "abc",
                        "TRICKY": 'a b "c" \\d',
                    },
                }
            },
        },
        "envq",
    )
    prof = sctl.build_effective_profile(cfg)
    props = sctl.build_systemd_properties(prof, str(isolated_home), cfg.private_basepath)
    assert "Environment=SIMPLE=plain_val" in props
    assert 'Environment="WITH_SPACE=hello world"' in props
    assert 'Environment="WITH_QUOTE=say \\"hi\\" \\\\ now"' in props
    assert 'Environment="WITH_SINGLE=it\'s ok"' in props
    assert 'Environment="WITH_NEWLINE=line1\\nline2"' in props

    helper_unit = sctl.render_isolated_helper_unit(cfg, "h_env")
    assert "Environment=PLAIN=abc" in helper_unit
    assert 'Environment="TRICKY=a b \\"c\\" \\\\d"' in helper_unit


def test_resolve_target_cwd_falls_back_to_home_when_unmounted(isolated_home: Path) -> None:
    """Host CWD under ~ that is not mounted and absent in persistent_home falls back to home (no 200/CHDIR)."""
    unmounted_dir = isolated_home / "agent-shared" / "code" / "mypai"
    unmounted_dir.mkdir(parents=True)

    cfg = sctl.parse_yaml_config(
        {
            "schema_version": 2,
            "name": "noextra",
            "general": {"mounts": {"extra": []}},
        },
        "noextra",
    )
    prof = sctl.build_effective_profile(cfg)
    assert sctl.resolve_target_cwd(prof, cfg.private_basepath, host_cwd=str(unmounted_dir)) == str(
        isolated_home
    )

    # When the relative directory DOES exist inside persistent_home, map to it.
    (Path(prof.persistent_home) / "agent-shared" / "code" / "mypai").mkdir(parents=True)
    assert sctl.resolve_target_cwd(prof, cfg.private_basepath, host_cwd=str(unmounted_dir)) == str(
        unmounted_dir
    )


@pytest.mark.parametrize(
    ("field", "directive", "valid_values", "invalid_values"),
    [
        (
            "limit_memlock",
            "LimitMEMLOCK",
            [
                "infinity",
                "0",
                67108864,
                "64M",
                "4G",
                "1T",
                "512K",
                "1024B",
                "64M:128M",
                "64M:infinity",
            ],
            [
                "",
                " ",
                "-1",
                "4GB",
                "4g",
                "50%",
                "infinity\nExecStart=/bin/sh",
                "64M;id",
                "1:2:3",
                True,
            ],
        ),
        (
            "limit_as",
            "LimitAS",
            ["infinity", "0", 1048576, "2G", "1P", "2E", "1G:2G"],
            ["", "-5", "2GB", "80%", "2G\r\nBad=1", False],
        ),
        (
            "limit_data",
            "LimitDATA",
            ["infinity", "0", "512M", "8G", "1G:infinity"],
            ["", "-10M", "512m", "50%", "512M\nFoo=bar", True],
        ),
        (
            "limit_rss",
            "LimitRSS",
            ["infinity", "0", "16G", "4096K", "4G:8G"],
            ["", "-1G", "16GiB", "75%", "16G\x00", True],
        ),
        (
            "limit_stack",
            "LimitSTACK",
            ["infinity", "0", "8M", "64M", "8M:64M"],
            ["", "-8M", "8m", "25%", "8M\nExecStart=/bin/false", False],
        ),
        (
            "memory_max",
            "MemoryMax",
            ["infinity", "0", 1073741824, "8G", "512M", "1T", "50%", "80.5%", "100%"],
            ["", "-4G", "4GB", "101%", "150%", "4G:8G", "8G\nExecStart=/bin/sh", True],
        ),
        (
            "memory_high",
            "MemoryHigh",
            ["infinity", "0", "4G", "2048M", "75%", "0%"],
            ["", "-1%", "100.1%", "4g", "4G:8G", "4G\tBad=1", False],
        ),
        (
            "memory_swap_max",
            "MemorySwapMax",
            ["infinity", "0", 0, "2G", "25%"],
            ["", "-2G", "200%", "2GB", "2G:4G", "0\nExecStart=/bin/sh", True],
        ),
        (
            "tasks_max",
            "TasksMax",
            ["infinity", "0", 512, "4096", "50%", "100%"],
            ["", "-1", "4G", "512K", "101%", "10:20", "512\nExecStart=/bin/sh", True],
        ),
    ],
)
def test_systemd_resource_limit_directives_validation_and_render(
    isolated_home: Path,
    field: str,
    directive: str,
    valid_values: list[Any],
    invalid_values: list[Any],
) -> None:
    """Every resource-limit directive validates strictly and renders cleanly in service/helper units."""
    for val in valid_values:
        cfg = sctl.parse_yaml_config(
            {
                "schema_version": 2,
                "name": "limits",
                "general": {"mounts": {"extra": []}},
                "services": {
                    "svc": {
                        "enabled": True,
                        "cmd": "/usr/bin/true",
                        "systemd": {field: val},
                    }
                },
                "helpers": {
                    "hlp": {
                        "enabled": True,
                        "cmd": "/usr/bin/true",
                        "systemd": {field: val},
                    }
                },
            },
            "limits",
        )
        svc_unit = sctl.render_service_unit(cfg, "svc", dry_run=True)
        hlp_unit = sctl.render_isolated_helper_unit(cfg, "hlp")
        expected_line = f"{directive}={val}"
        assert expected_line in svc_unit.splitlines(), f"missing {expected_line} in service unit"
        assert svc_unit.count(f"{directive}=") == 1, f"duplicate {directive}= in service unit"
        assert expected_line in hlp_unit.splitlines(), f"missing {expected_line} in helper unit"

    for bad in invalid_values:
        with pytest.raises(ValueError, match=field):
            sctl.parse_yaml_config(
                {
                    "schema_version": 2,
                    "name": "limits-bad",
                    "general": {"mounts": {"extra": []}},
                    "services": {
                        "svc": {
                            "enabled": True,
                            "cmd": "/usr/bin/true",
                            "systemd": {field: bad},
                        }
                    },
                },
                "limits-bad",
            )


def test_systemd_resource_limits_all_nine_rendered_together_and_slice_validation(
    isolated_home: Path,
) -> None:
    """All 9 directives render simultaneously on a service unit and slices enforce the same validators."""
    cfg = sctl.parse_yaml_config(
        {
            "schema_version": 2,
            "name": "all-limits",
            "general": {"mounts": {"extra": []}},
            "slices": {
                "all-limits": {
                    "memory_high": "75%",
                    "memory_max": "infinity",
                    "tasks_max": "infinity",
                }
            },
            "services": {
                "gpu-svc": {
                    "enabled": True,
                    "cmd": "/usr/bin/true",
                    "slice": "all-limits.slice",
                    "systemd": {
                        "limit_memlock": "infinity",
                        "limit_as": "infinity",
                        "limit_data": "infinity",
                        "limit_rss": "infinity",
                        "limit_stack": "infinity",
                        "memory_max": "infinity",
                        "memory_high": "infinity",
                        "memory_swap_max": "infinity",
                        "tasks_max": "infinity",
                    },
                }
            },
        },
        "all-limits",
    )
    unit = sctl.render_service_unit(cfg, "gpu-svc", dry_run=True)
    for expected in (
        "LimitMEMLOCK=infinity",
        "LimitAS=infinity",
        "LimitDATA=infinity",
        "LimitRSS=infinity",
        "LimitSTACK=infinity",
        "MemoryMax=infinity",
        "MemoryHigh=infinity",
        "MemorySwapMax=infinity",
        "TasksMax=infinity",
    ):
        assert expected in unit.splitlines()

    with pytest.raises(ValueError, match="memory_max"):
        sctl.parse_yaml_config(
            {
                "schema_version": 2,
                "name": "bad-slice",
                "slices": {"bad-slice": {"memory_max": "8G\nExecStart=/bin/sh"}},
            },
            "bad-slice",
        )


def test_sandbox_ctl_render_cli_dry_run_on_local_inference(tmp_path: Path) -> None:
    """`python3 -I bin/sandbox-ctl render local-inference.yml` succeeds cleanly without writing to disk."""
    manifest = REPO_ROOT / "local-inference.yml"
    assert manifest.is_file()
    res = subprocess.run(
        [sys.executable, "-I", str(SANDBOX_CTL_PATH), "render", str(manifest)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert "=== local-inference.slice ===" in res.stdout
    assert "=== local-inference.target ===" in res.stdout
    assert "=== local-chat-strata.service ===" in res.stdout
    assert "LimitMEMLOCK=infinity" in res.stdout
    assert "MemorySwapMax=infinity" in res.stdout


def test_strata_launcher_defaults_and_configs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Strata v0.2.29 env defaults, reclaim marker isolation, and declarative configs."""
    from mypai.inference import strata_launcher

    assert "STRATA_PREFILL_ROUTED_STREAM" not in strata_launcher.ENGINE_ENV_DEFAULTS

    monkeypatch.delenv("STRATA_PREFILL_ROUTED_STREAM", raising=False)
    monkeypatch.delenv("STRATA_CONFIG", raising=False)
    monkeypatch.delenv("STRATA_RECLAIM_MARKER", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))

    strata_launcher.apply_env_defaults()
    assert "STRATA_PREFILL_ROUTED_STREAM" not in strata_launcher.os.environ
    assert strata_launcher.default_config_path() == str(
        tmp_path / ".config" / "mypai" / "inference" / "strata.json"
    )
    assert strata_launcher.reclaim_marker_path() == str(
        tmp_path / "run" / "local-inference" / "strata-reclaimed"
    )

    strata_launcher._write_reclaim_marker()
    marker_file = tmp_path / "run" / "local-inference" / "strata-reclaimed"
    assert marker_file.is_file()
    assert marker_file.read_text(encoding="utf-8") == "ok\n"

    custom_marker = tmp_path / "custom" / "dir" / "reclaimed"
    monkeypatch.setenv("STRATA_RECLAIM_MARKER", str(custom_marker))
    assert strata_launcher.reclaim_marker_path() == str(custom_marker)
    strata_launcher._write_reclaim_marker()
    assert custom_marker.is_file()

    # Checked-in declarative configs are valid and expand cleanly
    strata_cfg = json.loads((REPO_ROOT / "config" / "inference" / "strata.json").read_text("utf-8"))
    assert strata_cfg["model_name"] == "qwen3.8-flash-next"
    assert strata_cfg["backend"] == "hip"
    expanded = strata_launcher.expand_config_paths(strata_cfg, create_dirs=True)
    spill_idx = expanded["args"].index("--conversation-spill-dir")
    assert expanded["args"][spill_idx + 1] == str(
        tmp_path / ".local" / "state" / "strata" / "spill"
    )
    assert Path(expanded["args"][spill_idx + 1]).is_dir()

    tuning_lines = [
        ln.strip()
        for ln in (REPO_ROOT / "config" / "inference" / "strata-hipblaslt.txt")
        .read_text(encoding="utf-8")
        .splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    assert tuning_lines[0] == "STRATA_HIPBLASLT_TUNING_V1 gfx1100 100500"
    assert len(tuning_lines) == 49  # 1 header + 48 gfx1100 rows


def test_audio_without_xdg_runtime_mounts_only_pipewire_and_sets_audio_env(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """audio=True + xdg_runtime=False must mask XDG_RUNTIME_DIR, mount only audio sockets, and set audio runtime env."""
    xdg_run = isolated_home.parent / "run_audio"
    xdg_run.mkdir(parents=True, exist_ok=True)
    (xdg_run / "pipewire-0").write_text("", encoding="utf-8")
    (xdg_run / "pulse").mkdir()
    (xdg_run / "wayland-0").write_text("", encoding="utf-8")
    (xdg_run / "bus").write_text("", encoding="utf-8")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_run))

    cfg = sctl.parse_yaml_config(
        {
            "schema_version": 2,
            "name": "voice-only",
            "general": {
                "capabilities": {
                    "network": True,
                    "xdg_runtime": False,
                    "audio": False,
                    "hardware": False,
                    "dbus": False,
                    "wayland": False,
                    "x11": False,
                    "ssh_auth": False,
                    "ipc_share": False,
                    "pid_share": False,
                    "systemd": False,
                    "keepassxc_browser_socket": False,
                    "user_podman": False,
                    "kvm": False,
                },
            },
            "services": {
                "voice-svc": {
                    "enabled": True,
                    "cmd": "/usr/bin/true",
                    "capabilities": {"audio": True},
                }
            },
            "profiles": {
                "voice-prof": {
                    "capabilities": {"audio": True},
                }
            },
        },
        "voice-only",
    )

    # Static systemd unit
    unit = sctl.render_service_unit(cfg, "voice-svc", dry_run=True)
    assert "UnsetEnvironment=XDG_RUNTIME_DIR" in unit
    assert f"TemporaryFileSystem={xdg_run}" in unit
    assert f"InaccessiblePaths=-{xdg_run}" not in unit
    assert f"BindPaths=-{xdg_run}/pipewire-0:{xdg_run}/pipewire-0" in unit
    assert f"BindPaths=-{xdg_run}/pulse:{xdg_run}/pulse" in unit
    assert f"BindPaths=-{xdg_run}/wayland-0" not in unit
    assert f"BindPaths=-{xdg_run}/bus" not in unit
    assert f"Environment=PIPEWIRE_RUNTIME_DIR={xdg_run}" in unit
    assert f"Environment=PULSE_RUNTIME_PATH={xdg_run}/pulse" in unit

    # Interactive transient systemd & bwrap builders
    prof = sctl.build_effective_profile(cfg, profile_name="voice-prof")
    sd_props = sctl.build_systemd_properties(prof, str(isolated_home), cfg.private_basepath, {})
    assert "UnsetEnvironment=XDG_RUNTIME_DIR" in sd_props
    assert f"TemporaryFileSystem={xdg_run}" in sd_props
    assert f"BindPaths=-{xdg_run}/pipewire-0:{xdg_run}/pipewire-0" in sd_props
    assert f"BindPaths=-{xdg_run}/pulse:{xdg_run}/pulse" in sd_props
    assert f"Environment=PIPEWIRE_RUNTIME_DIR={xdg_run}" in sd_props
    assert f"Environment=PULSE_RUNTIME_PATH={xdg_run}/pulse" in sd_props

    bwrap_args = sctl.build_bwrap_args(prof, str(isolated_home), cfg.private_basepath, {})
    assert "--unsetenv" in bwrap_args and "XDG_RUNTIME_DIR" in bwrap_args
    assert "--tmpfs" in bwrap_args and str(xdg_run) in bwrap_args
    assert f"{xdg_run}/pipewire-0" in bwrap_args
    assert f"{xdg_run}/pulse" in bwrap_args
    assert f"{xdg_run}/wayland-0" not in bwrap_args
    assert f"{xdg_run}/bus" not in bwrap_args
    assert "PIPEWIRE_RUNTIME_DIR" in bwrap_args
    assert "PULSE_RUNTIME_PATH" in bwrap_args


def test_optional_secrets_skip_missing_and_fail_closed_on_locked_or_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify '?' optional secrets omit missing entries, while locked DBs and required secrets fail closed."""
    sctl = load_sandbox_ctl()
    home = tmp_path / "home"
    xdg_run = tmp_path / "run"
    home.mkdir()
    xdg_run.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_run))
    monkeypatch.setenv("PRESENT_ENV_SECRET", "env-val-1")
    monkeypatch.delenv("MISSING_ENV_SECRET", raising=False)

    assert sctl.SecretResolver.is_optional_uri("?kpxc://mypai/mypai@pim-imap.localhost") is True
    assert sctl.SecretResolver.is_optional_uri("kpxc://mypai/mypai@dagu.localhost") is False
    assert (
        sctl.SecretResolver.normalize_uri("?kpxc://mypai/mypai@pim-imap.localhost")
        == "kpxc://mypai/mypai@pim-imap.localhost"
    )

    resolver = sctl.SecretResolver()
    resolved = resolver.resolve_map(
        {
            "REQ_ENV": "env://PRESENT_ENV_SECRET",
            "OPT_PRESENT": "?env://PRESENT_ENV_SECRET",
            "OPT_MISSING": "?env://MISSING_ENV_SECRET",
        }
    )
    assert resolved == {"REQ_ENV": "env-val-1", "OPT_PRESENT": "env-val-1"}
    assert "OPT_MISSING" not in resolved

    # Required missing env secret still fails closed
    with pytest.raises(sctl.SecretNotFoundError):
        resolver.resolve_map({"REQ_MISSING": "env://MISSING_ENV_SECRET"})

    # KeePassXC: optional entry-not-found skips cleanly; required entry-not-found raises;
    # locked DB ALWAYS fails closed even for optional '?kpxc://' URIs!
    def _fake_resolve_kpxc(spec: str) -> str:
        if "present.localhost" in spec:
            return "kpxc-secret-ok"
        if "locked.localhost" in spec:
            raise sctl.KeystoreLockedError("KeePassXC database is locked.")
        raise sctl.SecretNotFoundError(f"No matching KeePassXC entry found ({spec}).")

    monkeypatch.setattr(resolver, "_resolve_kpxc", _fake_resolve_kpxc)

    kpxc_out = resolver.resolve_map(
        {
            "REQ": "kpxc://mypai/mypai@present.localhost",
            "OPT_OK": "?kpxc://mypai/mypai@present.localhost",
            "OPT_ABSENT": "?kpxc://mypai/mypai@pim-imap.localhost",
        }
    )
    assert kpxc_out == {"REQ": "kpxc-secret-ok", "OPT_OK": "kpxc-secret-ok"}
    assert "OPT_ABSENT" not in kpxc_out

    with pytest.raises(sctl.SecretNotFoundError):
        resolver.resolve_map({"REQ_ABSENT": "kpxc://mypai/mypai@pim-imap.localhost"})

    with pytest.raises(sctl.KeystoreLockedError):
        resolver.resolve_map({"OPT_LOCKED": "?kpxc://mypai/mypai@locked.localhost"})

    # _export_unit_secrets writes only resolved keys and reuses cached file on repeat export
    runtime_dir = xdg_run / "sandbox-ctl"
    runtime_dir.mkdir(parents=True)
    call_count = 0
    orig_resolve_map = resolver.resolve_map

    def _counting_resolve_map(secrets: dict[str, str]) -> dict[str, str]:
        nonlocal call_count
        call_count += 1
        return orig_resolve_map(secrets)

    monkeypatch.setattr(resolver, "resolve_map", _counting_resolve_map)
    secrets_map = {
        "REQ": "kpxc://mypai/mypai@present.localhost",
        "OPT_ABSENT": "?kpxc://mypai/mypai@pim-imap.localhost",
    }
    sctl._export_unit_secrets(resolver, runtime_dir, "svc.env", secrets_map, refresh=False)
    assert call_count == 1
    assert (runtime_dir / "svc.env").read_text(encoding="utf-8").strip() == 'REQ="kpxc-secret-ok"'

    # Second non-refresh call reuses cached 0600 file cleanly (required subset present, <= all keys)
    sctl._export_unit_secrets(resolver, runtime_dir, "svc.env", secrets_map, refresh=False)
    assert call_count == 1

    # Explicit --refresh re-queries KeePassXC to pick up newly created optional entries
    sctl._export_unit_secrets(resolver, runtime_dir, "svc.env", secrets_map, refresh=True)
    assert call_count == 2


def test_run_ephemeral_parser_preserves_named_sandbox_run(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ephemeral privileged run parser never hijacks named-sandbox `run <sandboxid> ...` calls."""
    # Named sandbox with `--gui` and `--` returns (None, None) -> falls through to standard run
    parsed_named, err_named = sctl._parse_privileged_ephemeral_run_args(
        ["--gui", "mypai", "--", "ls", "-la"]
    )
    assert parsed_named is None
    assert err_named is None

    # No `--` returns (None, None) -> standard run
    parsed_plain, err_plain = sctl._parse_privileged_ephemeral_run_args(["mypai", "echo", "hi"])
    assert parsed_plain is None
    assert err_plain is None

    # Ephemeral form without <sandboxid> parses cleanly
    parsed_priv, err_priv = sctl._parse_privileged_ephemeral_run_args(
        [
            "--secret",
            "GH_TOKEN=kpxc://mypai/mypai@github.com",
            "--profile",
            "git-push",
            "--",
            "git",
            "push",
        ]
    )
    assert err_priv is None
    assert parsed_priv is not None
    assert parsed_priv["profile_name"] == "git-push"
    assert parsed_priv["secrets_map"] == {"GH_TOKEN": "kpxc://mypai/mypai@github.com"}
    assert parsed_priv["cmd"] == ["git", "push"]

    # Help output documents ephemeral privileged worker syntax
    assert sctl.main(["sandbox-ctl", "--help"]) == 0
    assert "mypai-priv-<uuid>.service" in capsys.readouterr().out


def test_cmd_install_refreshes_runtime_secrets_before_restart(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cmd_install refreshes RAM-only runtime secrets before restarting systemd targets."""
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "demo.yml").write_text(
        sctl._yaml_dump(
            {
                "schema_version": 2,
                "name": "demo",
                "engine": "bwrap",
                "secrets_wait_unlock": 45,
                "targets": {"demo": {"description": "Demo Stack"}},
                "services": {
                    "demo-gw": {
                        "enabled": True,
                        "cmd": "/usr/bin/true",
                        "secrets": {"MYPAI_TOKEN_ADMIN": "kpxc://mypai/admin.localhost"},
                        "unit": {"part_of": ["demo.target"], "wanted_by": ["demo.target"]},
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    events: list[tuple[str, Any]] = []

    class _Ok:
        returncode = 0

    def _fake_run(cmd: list[str], **_kwargs: Any) -> _Ok:
        if cmd[:2] == ["systemctl", "--user"]:
            events.append(("systemctl", cmd[2:]))
        return _Ok()

    def _fake_secret_export(
        app_name: str,
        *,
        export_all: bool = False,
        refresh: bool = False,
        wait_unlock_s: float = 0.0,
        **_kwargs: Any,
    ) -> int:
        events.append(("secret-export", (app_name, export_all, refresh, wait_unlock_s)))
        return 0

    monkeypatch.setattr(sctl, "is_systemd_running", lambda: True)
    monkeypatch.setattr(sctl.subprocess, "run", _fake_run)
    monkeypatch.setattr(sctl, "cmd_secret_export", _fake_secret_export)

    assert sctl.cmd_install(["demo", "--no-git-config", "--new-config-from", str(src_dir)]) == 0
    sec_idx = next(i for i, e in enumerate(events) if e[0] == "secret-export")
    restart_idx = next(
        i for i, e in enumerate(events) if e[0] == "systemctl" and e[1][0] == "restart"
    )
    assert sec_idx < restart_idx
    assert events[sec_idx] == ("secret-export", ("demo", True, True, 45.0))

    # --no-start skips refreshing secrets and stops targets instead
    events.clear()
    assert (
        sctl.cmd_install(
            ["demo", "--no-git-config", "--no-start", "--new-config-from", str(src_dir)]
        )
        == 0
    )
    assert not any(e[0] == "secret-export" for e in events)
    assert any(e == ("systemctl", ["stop", "demo.target"]) for e in events)

    # Secret refresh failure aborts before restarting services
    events.clear()
    monkeypatch.setattr(sctl, "cmd_secret_export", lambda *_a, **_kw: 1)
    assert sctl.cmd_install(["demo", "--no-git-config", "--new-config-from", str(src_dir)]) == 1
    assert not any(e[0] == "systemctl" and e[1][0] == "restart" for e in events)
