"""Tests for Phase 16 Optional Unlocks (T8):

1. Desktop hotkey setup for 1-keystroke Mood Check-In (Super+Shift+M -> mypai-attention --mood)
   alongside existing Super+Shift+A (mypai-attention).
2. Scheduled zero-LLM Morning Mood Review trigger DAG (workflows/dagu/dags/morning-review.yaml).
3. GNOME Status Pad non-PII Mood indicator, live event refresh, and 1-click Mood action.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from PIL import Image

from mypai.desktop.bridge import DesktopBridgeService
from mypai.desktop.hotkey_setup import (
    DEFAULT_BINDING,
    DEFAULT_ENTRY_PATH,
    DEFAULT_MOOD_BINDING,
    DEFAULT_MOOD_ENTRY_PATH,
    DEFAULT_MOOD_NAME,
    DEFAULT_NAME,
    EXIT_NOT_CONFIGURED_OR_CONFLICT,
    EXIT_OK,
)
from mypai.gateway.app import build_app
from mypai.gateway.attachments import AttachmentRecord, AttachmentStore
from mypai.gateway.card_renderer import render_status_pad_png
from mypai.gateway.config import GatewayConfig
from mypai.gateway.events import UiEventBus
from mypai.gateway.mood_schemas import MoodOverviewSummary
from mypai.gateway.status_pad import (
    STATUS_PAD_ACTIONS,
    STATUS_PAD_MOOD_ACTION,
    StatusPadController,
    StatusPadState,
    _format_status_pad_text,
    format_mood_indicator,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
HOTKEY_WRAPPER = REPO_ROOT / "bin" / "mypai-hotkey-setup"
MORNING_DAG = REPO_ROOT / "workflows" / "dagu" / "dags" / "morning-review.yaml"
EVENING_DAG = REPO_ROOT / "workflows" / "dagu" / "dags" / "evening-review.yaml"
DAILY_DIGEST_DAG = REPO_ROOT / "workflows" / "dagu" / "dags" / "daily-digest.yaml"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

_FAKE_GSETTINGS_SCRIPT = """#!/usr/bin/env python3
import ast
import json
import os
import sys
from pathlib import Path

state_path = Path(os.environ["FAKE_GSETTINGS_STATE"])
log_path = Path(os.environ["FAKE_GSETTINGS_LOG"])
state = json.loads(state_path.read_text(encoding="utf-8"))

args = sys.argv[1:]
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

op, schema, key = args[0], args[1], args[2]
MEDIA = "org.gnome.settings-daemon.plugins.media-keys"
ENTRY_PREFIX = "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:"

def fmt_str(v: str) -> str:
    esc = v.replace("\\\\", "\\\\\\\\").replace("'", "\\\\'")
    return f"'{esc}'"

def fmt_list(items: list[str]) -> str:
    if not items:
        return "@as []"
    return "[" + ", ".join(fmt_str(i) for i in items) + "]"

def parse_list(raw: str) -> list[str]:
    text = raw.strip()
    if text in ("", "@as []", "[]"):
        return []
    if text.startswith("@as "):
        text = text[4:].strip()
    return list(ast.literal_eval(text))

def parse_str(raw: str) -> str:
    text = raw.strip()
    if text.startswith("@s "):
        text = text[3:].strip()
    return ast.literal_eval(text) if text.startswith(("'", '"')) else text

if op == "get":
    if schema == MEDIA and key == "custom-keybindings":
        print(fmt_list(state.get("custom_keybindings", [])))
        raise SystemExit(0)
    if schema.startswith(ENTRY_PREFIX):
        p = schema[len(ENTRY_PREFIX):]
        print(fmt_str(state.get("entries", {}).get(p, {}).get(key, "")))
        raise SystemExit(0)
elif op == "set":
    val = args[3]
    if schema == MEDIA and key == "custom-keybindings":
        state["custom_keybindings"] = parse_list(val)
    elif schema.startswith(ENTRY_PREFIX):
        p = schema[len(ENTRY_PREFIX):]
        state.setdefault("entries", {}).setdefault(p, {})[key] = parse_str(val)
    else:
        raise SystemExit(1)
    state_path.write_text(json.dumps(state), encoding="utf-8")
    raise SystemExit(0)
elif op == "reset" and schema.startswith(ENTRY_PREFIX):
    p = schema[len(ENTRY_PREFIX):]
    state.get("entries", {}).get(p, {}).pop(key, None)
    state_path.write_text(json.dumps(state), encoding="utf-8")
    raise SystemExit(0)

print(f"unsupported: {args}", file=sys.stderr)
raise SystemExit(1)
"""


def _setup_mock_gsettings_env(
    tmp_path: Path,
    *,
    initial_paths: list[str] | None = None,
    initial_entries: dict[str, dict[str, str]] | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[dict[str, str], Path, Path, Path]:
    fake_home = tmp_path / "home"
    local_bin = fake_home / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    attn_bin = local_bin / "mypai-attention"
    attn_bin.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    attn_bin.chmod(0o755)

    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    gsettings = fake_bin / "gsettings"
    gsettings.write_text(_FAKE_GSETTINGS_SCRIPT, encoding="utf-8")
    gsettings.chmod(0o755)

    state_file = tmp_path / "gsettings_state.json"
    state_file.write_text(
        json.dumps(
            {
                "custom_keybindings": list(initial_paths or []),
                "entries": dict(initial_entries or {}),
            }
        ),
        encoding="utf-8",
    )
    log_file = tmp_path / "gsettings_calls.jsonl"
    log_file.write_text("", encoding="utf-8")

    env = {
        "HOME": str(fake_home),
        "XDG_DATA_HOME": str(fake_home / ".local" / "share"),
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "FAKE_GSETTINGS_STATE": str(state_file),
        "FAKE_GSETTINGS_LOG": str(log_file),
    }
    if extra_env:
        env.update(extra_env)
    return env, state_file, log_file, attn_bin


# Unlock 1: Desktop Hotkey for 1-Keystroke Mood Check-In


def test_unlock1_hotkey_setup_help_mentions_mood_and_status(tmp_path: Path) -> None:
    assert HOTKEY_WRAPPER.is_file()
    assert os.access(HOTKEY_WRAPPER, os.X_OK)
    env = {**os.environ, "XDG_DATA_HOME": str(tmp_path / "empty-xdg")}
    env.pop("PYTHONPATH", None)
    proc = subprocess.run(
        [str(HOTKEY_WRAPPER), "--help"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--mood-binding" in proc.stdout
    assert "--status" in proc.stdout
    assert "--dry-run" in proc.stdout
    assert "--only" in proc.stdout
    assert "MYPAI_MOOD_HOTKEY" in proc.stdout
    assert "Super+Shift+A" in proc.stdout
    assert "Super+Shift+M" in proc.stdout


def test_unlock1_hotkey_setup_dual_install_dry_run_status_idempotent_remove(
    tmp_path: Path,
) -> None:
    unrelated_path = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/"
    unrelated_entry = {
        "name": "Terminal",
        "command": "gnome-terminal",
        "binding": "<Control><Alt>t",
    }
    env, state_file, log_file, attn_bin = _setup_mock_gsettings_env(
        tmp_path,
        initial_paths=[unrelated_path],
        initial_entries={unrelated_path: unrelated_entry},
    )

    def run_cli(
        *args: str, override_env: dict[str, str] | None = None
    ) -> tuple[int, dict[str, Any]]:
        run_env = {**env, **(override_env or {})}
        proc = subprocess.run(
            [str(HOTKEY_WRAPPER), *args],
            env=run_env,
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode, json.loads(proc.stdout)

    # 1. --status before install -> exit 1 (not configured)
    rc, status_pre = run_cli("--status", "--json")
    assert rc == EXIT_NOT_CONFIGURED_OR_CONFLICT
    assert status_pre["ok"] is False
    assert status_pre["installed"] is False
    assert len(status_pre["hotkeys"]) == 2

    # 2. --dry-run preview -> reports changed=True for both slots without mutating gsettings
    log_file.write_text("", encoding="utf-8")
    rc, dry_res = run_cli("--install", "--dry-run", "--json")
    assert rc == EXIT_OK
    assert dry_res["ok"] is True
    assert dry_res["dry_run"] is True
    assert dry_res["changed"] is True
    assert all(
        json.loads(line)[0] == "get"
        for line in log_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )
    assert json.loads(state_file.read_text(encoding="utf-8"))["custom_keybindings"] == [
        unrelated_path
    ]

    # 3. Real --install -> installs BOTH Super+Shift+A and Super+Shift+M, preserving custom0
    rc, inst1 = run_cli("--install", "--json")
    assert rc == EXIT_OK
    assert inst1["ok"] is True
    assert inst1["installed"] is True
    assert inst1["changed"] is True
    assert inst1["command_exists"] is True
    assert inst1["binding"] == DEFAULT_BINDING
    assert inst1["mood"]["binding"] == DEFAULT_MOOD_BINDING
    assert inst1["mood"]["command"] == f"{attn_bin} --mood"
    assert inst1["mood"]["command_exists"] is True

    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["custom_keybindings"] == [
        unrelated_path,
        DEFAULT_ENTRY_PATH,
        DEFAULT_MOOD_ENTRY_PATH,
    ]
    assert state["entries"][unrelated_path] == unrelated_entry
    assert state["entries"][DEFAULT_ENTRY_PATH] == {
        "name": DEFAULT_NAME,
        "command": str(attn_bin),
        "binding": DEFAULT_BINDING,
    }
    assert state["entries"][DEFAULT_MOOD_ENTRY_PATH] == {
        "name": DEFAULT_MOOD_NAME,
        "command": f"{attn_bin} --mood",
        "binding": DEFAULT_MOOD_BINDING,
    }

    # 4. --status after install -> exit 0, both installed
    rc, status_post = run_cli("--status", "--json")
    assert rc == EXIT_OK
    assert status_post["ok"] is True
    assert status_post["installed"] is True
    assert [h["slot"] for h in status_post["hotkeys"]] == ["attention", "mood"]

    # 5. Second --install -> strictly idempotent (zero set/reset calls)
    log_file.write_text("", encoding="utf-8")
    rc, inst2 = run_cli("--install", "--json")
    assert rc == EXIT_OK
    assert inst2["ok"] is True
    assert inst2["changed"] is False
    assert all(
        json.loads(line)[0] == "get"
        for line in log_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )

    # 6. Env var & CLI overrides for Mood binding
    rc, env_override = run_cli(
        "--only",
        "mood",
        "--install",
        "--json",
        override_env={"MYPAI_MOOD_HOTKEY": "<Super><Alt>m"},
    )
    assert rc == EXIT_OK
    assert env_override["binding"] == "<Super><Alt>m"
    assert env_override["changed"] is True

    rc, cli_override = run_cli(
        "--only",
        "mood",
        "--mood-binding",
        "<Super><Shift>m",
        "--install",
        "--json",
        override_env={"MYPAI_MOOD_HOTKEY": "<Super><Alt>m"},
    )
    assert rc == EXIT_OK
    assert cli_override["binding"] == DEFAULT_MOOD_BINDING

    # 7. --remove -> removes ONLY the two MyPAI slots, preserving custom0
    rc, rem1 = run_cli("--remove", "--json")
    assert rc == EXIT_OK
    assert rem1["ok"] is True
    assert rem1["installed"] is False
    assert rem1["changed"] is True

    state_after = json.loads(state_file.read_text(encoding="utf-8"))
    assert state_after["custom_keybindings"] == [unrelated_path]
    assert state_after["entries"][unrelated_path] == unrelated_entry
    assert state_after["entries"][DEFAULT_ENTRY_PATH] == {}
    assert state_after["entries"][DEFAULT_MOOD_ENTRY_PATH] == {}

    # 8. Second --remove -> idempotent (changed=False)
    rc, rem2 = run_cli("--remove", "--json")
    assert rc == EXIT_OK
    assert rem2["changed"] is False


def test_unlock1_hotkey_setup_refuses_mood_conflict_atomically(tmp_path: Path) -> None:
    user_slot = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/"
    env, state_file, log_file, _attn_bin = _setup_mock_gsettings_env(
        tmp_path,
        initial_paths=[user_slot],
        initial_entries={
            user_slot: {
                "name": "Existing Music App",
                "command": "/usr/bin/true",
                "binding": "<Super><Shift>M",  # case-insensitive conflict with mood binding
            }
        },
    )

    proc = subprocess.run(
        [str(HOTKEY_WRAPPER), "--install", "--json"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == EXIT_NOT_CONFIGURED_OR_CONFLICT
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["conflict_path"] == user_slot
    # Zero writes happened — neither Attention nor Mood was partially installed.
    assert json.loads(state_file.read_text(encoding="utf-8"))["custom_keybindings"] == [user_slot]
    assert not any(
        json.loads(line)[0] == "set"
        for line in log_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )

    # Intra-batch collision between --binding and --mood-binding is also rejected atomically.
    proc_dup = subprocess.run(
        [
            str(HOTKEY_WRAPPER),
            "--install",
            "--binding",
            "<Super><Shift>x",
            "--mood-binding",
            "<Super><Shift>X",
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_dup.returncode == EXIT_NOT_CONFIGURED_OR_CONFLICT
    dup_payload = json.loads(proc_dup.stdout)
    assert dup_payload["ok"] is False
    assert "collides" in dup_payload["message"].lower()


# Unlock 2: Scheduled Zero-LLM Morning Review Trigger DAG


def test_unlock2_morning_review_dag_schema_schedule_and_validate(tmp_path: Path) -> None:
    assert MORNING_DAG.is_file()
    text = MORNING_DAG.read_text(encoding="utf-8")
    doc = yaml.safe_load(text)

    assert doc["schedule"] == "30 7 * * *"
    assert doc["queue"] == "cron-local"
    assert doc["worker_selector"] == {"lane": "local", "lifeos": "true", "tier": "cron"}
    assert doc["overlap_policy"] == "latest"
    assert doc["catchup_window"] == "3h"

    # Complements daily-digest.yaml (09:45) and evening-review.yaml (22:00) without collision.
    digest_doc = yaml.safe_load(DAILY_DIGEST_DAG.read_text(encoding="utf-8"))
    evening_doc = yaml.safe_load(EVENING_DAG.read_text(encoding="utf-8"))
    assert doc["schedule"] != digest_doc["schedule"]
    assert doc["schedule"] != evening_doc["schedule"]

    # Failure handling inherits from workflows/dagu/base.yaml (Phase 17 SSOT boilerplate purge).
    assert "handler_on" not in doc

    # Single zero-LLM trigger step with zero retired patterns.
    steps = doc.get("steps") or []
    assert len(steps) == 1
    assert steps[0]["name"] == "trigger_morning_mood_review"
    for forbidden in (
        "curl ",
        "jq ",
        ":22085",
        ":21080",
        "omp-call",
        "llm-call",
        "agy-call",
        "--conversation-seed",
        "workflow-inform",
        "python3 -c",
    ):
        assert forbidden not in text, f"Forbidden token {forbidden!r} found in morning-review.yaml"
    assert "principal-mood trigger" in text
    assert "--period morning" in text

    dagu_bin = shutil.which("dagu")
    if dagu_bin:
        dagu_dir = REPO_ROOT / "workflows" / "dagu"
        raw_cfg = (dagu_dir / "config.yaml").read_text(encoding="utf-8")
        tmp_cfg = tmp_path / "dagu-validate.yaml"
        tmp_cfg.write_text(
            raw_cfg.replace("~/.config/dagu/base.yaml", str(dagu_dir / "base.yaml")).replace(
                "~/.config/dagu/dags", str(dagu_dir / "dags")
            ),
            encoding="utf-8",
        )
        res = subprocess.run(
            [dagu_bin, "validate", "-c", str(tmp_cfg), str(MORNING_DAG)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"dagu validate failed:\n{res.stdout}\n{res.stderr}"


def test_unlock2_morning_review_step_executes_against_loopback_http(tmp_path: Path) -> None:
    doc = yaml.safe_load(MORNING_DAG.read_text(encoding="utf-8"))
    step_script = str(doc["steps"][0]["run"])

    captured: list[dict[str, Any]] = []
    response_mode = {"status": 200}

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length).decode("utf-8")
            captured.append(
                {
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "content_type": self.headers.get("Content-Type"),
                    "body": json.loads(raw_body),
                }
            )
            status = response_mode["status"]
            if status == 200:
                reply = json.dumps(
                    {
                        "ok": True,
                        "id": "MR-01945a2b-1111-7aaa-8bbb-00000011affe",
                        "kind": "morning",
                        "status": "active",
                        "journal_day": "2026-12-22",
                        "created": True,
                        "signal_sent": False,
                    }
                ).encode("utf-8")
            else:
                reply = json.dumps({"error": "mood disabled"}).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, format: str, *args: Any) -> None:
            _ = (format, args)
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        gateway_url = f"http://127.0.0.1:{port}"
        rendered = step_script.replace("${consts.PRINCIPAL_GATEWAY}", gateway_url)

        bin_path = f"{REPO_ROOT / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}"
        src_py = str(REPO_ROOT / "src")
        xdg_empty = str(tmp_path / "xdg-empty")

        # 1. Success path
        res = subprocess.run(
            ["bash", "-c", rendered],
            env={
                "PATH": bin_path,
                "XDG_DATA_HOME": xdg_empty,
                "PYTHONPATH": src_py,
                "PRINCIPAL_GATEWAY_TOKEN": "tok-morning-1",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert len(captured) == 1
        assert captured[0]["path"] == "/v1/mood/reviews/trigger"
        assert captured[0]["auth"] == "Bearer tok-morning-1"
        assert captured[0]["content_type"] == "application/json"
        assert captured[0]["body"] == {
            "kind": "morning",
            "source": "dagu:morning-review",
            "notify_signal": True,
        }
        receipt = json.loads(res.stdout)
        assert receipt["ok"] is True
        assert receipt["kind"] == "morning"
        assert receipt["signal_sent"] is False

        # 2. Missing token fails clearly
        res_missing = subprocess.run(
            ["bash", "-c", rendered],
            env={
                "PATH": bin_path,
                "XDG_DATA_HOME": xdg_empty,
                "PYTHONPATH": src_py,
                "SANDBOX": "test",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_missing.returncode != 0
        assert "PRINCIPAL_GATEWAY_TOKEN" in res_missing.stderr

        # 3. Non-2xx gateway error fails non-zero
        response_mode["status"] = 503
        res_err = subprocess.run(
            ["bash", "-c", rendered],
            env={
                "PATH": bin_path,
                "XDG_DATA_HOME": xdg_empty,
                "PYTHONPATH": src_py,
                "PRINCIPAL_GATEWAY_TOKEN": "tok-morning-1",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_err.returncode != 0
        assert "503" in res_err.stderr
    finally:
        server.shutdown()
        server.server_close()


# Unlock 3: GNOME Status Pad Mood Indicator


class _MemDb:
    def __init__(self) -> None:
        self.state: dict[str, Any] = {}

    async def get_state(self, key: str, default: Any = None) -> Any:
        return self.state.get(key, default)

    async def set_state(self, key: str, value: Any) -> None:
        self.state[key] = value


class _FakeAttachmentStore:
    def __init__(self, root: Path) -> None:
        self._root = root
        self._seq = 0
        self.records: dict[str, AttachmentRecord] = {}

    async def store_bytes(
        self,
        data: bytes,
        *,
        owner_kind: str,
        owner_id: str | None,
        source_channel: str,
        filename: str | None = None,
        mime_type: str | None = None,
        ttl_seconds: int | None = None,
    ) -> AttachmentRecord:
        self._seq += 1
        att_id = f"AT-unlock-{self._seq}"
        self._root.mkdir(parents=True, exist_ok=True)
        (self._root / att_id).write_bytes(data)
        rec = AttachmentRecord(
            id=att_id,
            owner_kind=owner_kind,
            owner_id=owner_id,
            source_channel=source_channel,
            filename=filename or "status-pad.png",
            mime_type=mime_type or "image/png",
            size_bytes=len(data),
            sha256="0" * 64,
            storage_path=att_id,
        )
        self.records[att_id] = rec
        return rec

    async def delete(self, attachment_id: str) -> bool:
        self.records.pop(attachment_id, None)
        return True


class _FakeDesktopClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._next_nid = 80

    async def send_notification(self, **kwargs: Any) -> int:
        replaces_id = int(kwargs.get("replaces_id") or 0)
        nid = replaces_id if replaces_id > 0 else self._next_nid
        if replaces_id <= 0:
            self._next_nid += 1
        self.calls.append({"nid": nid, **kwargs})
        return nid

    async def close_notification(self, _notification_id: int) -> bool:
        return True


class _FakeMoodEngine:
    def __init__(self, summary: MoodOverviewSummary | dict[str, Any]) -> None:
        self.summary = summary
        self.calls = 0

    async def get_overview_summary(self) -> MoodOverviewSummary | dict[str, Any]:
        self.calls += 1
        return self.summary


@pytest.mark.asyncio
async def test_unlock3_status_pad_mood_states_non_pii_and_card_rendering(tmp_path: Path) -> None:
    cfg = GatewayConfig()
    db = _MemDb()
    desktop = _FakeDesktopClient()
    att_store = _FakeAttachmentStore(tmp_path / "att")
    fake_mood = _FakeMoodEngine(
        MoodOverviewSummary(enabled=True, active_count=1, active_kinds=["evening"])
    )

    ctrl = StatusPadController(
        cfg,
        db,
        cast(Any, desktop),
        attachments=cast(AttachmentStore, att_store),
        mood=cast(Any, fake_mood),
        debounce_seconds=0.01,
    )

    # 1. Active evening review -> shows non-PII Mood indicator + Mood Check-In action + expanded PNG
    assert await ctrl.refresh() is True
    assert fake_mood.calls == 1
    assert len(desktop.calls) == 1
    ev_call = desktop.calls[-1]
    assert "Mood: 1 active (evening)" in ev_call["body"]
    assert STATUS_PAD_MOOD_ACTION in ev_call["actions"]
    ev_png = (tmp_path / "att" / ev_call["preview_attachment_id"]).read_bytes()
    assert ev_png.startswith(PNG_MAGIC)
    assert Image.open(io.BytesIO(ev_png)).height == 218

    # Unchanged mood state -> no duplicate push
    assert await ctrl.refresh() is False
    assert len(desktop.calls) == 1

    # 2. Concurrent evening + morning reviews -> updates in-place via replaces_id
    fake_mood.summary = MoodOverviewSummary(
        enabled=True, active_count=2, active_kinds=["evening", "morning"]
    )
    assert await ctrl.refresh() is True
    assert len(desktop.calls) == 2
    both_call = desktop.calls[-1]
    assert both_call["replaces_id"] == 80
    assert "Mood: 2 active (evening, morning)" in both_call["body"]
    assert STATUS_PAD_MOOD_ACTION in both_call["actions"]

    # 3. Back to 0 active reviews -> clears Mood line, restores standard actions & 186px PNG
    fake_mood.summary = MoodOverviewSummary(enabled=True, active_count=0, active_kinds=[])
    assert await ctrl.refresh() is True
    assert len(desktop.calls) == 3
    clear_call = desktop.calls[-1]
    assert "Mood:" not in clear_call["body"]
    assert clear_call["actions"] == STATUS_PAD_ACTIONS
    clear_png = (tmp_path / "att" / clear_call["preview_attachment_id"]).read_bytes()
    assert Image.open(io.BytesIO(clear_png)).height == 186

    # 4. Non-PII sanitization: stray notes/ratings/unknown kind strings NEVER leak into status pad
    fake_mood.summary = {
        "enabled": True,
        "active_count": 1,
        "active_kinds": ["morning", "PRIVATE_NOTE_DO_NOT_LEAK"],
        "session_note": "TOP_SECRET_VERBATIM_MOOD_NOTE",
        "answers": {"E": -3},
        "protocol": "PRIVATE_PROTOCOL_QUESTION",
    }
    assert await ctrl.refresh() is True
    safe_call = desktop.calls[-1]
    assert "Mood: 1 active (morning)" in safe_call["body"]
    for secret in (
        "PRIVATE_NOTE_DO_NOT_LEAK",
        "TOP_SECRET_VERBATIM_MOOD_NOTE",
        "PRIVATE_PROTOCOL_QUESTION",
        "-3",
    ):
        assert secret not in safe_call["title"]
        assert secret not in safe_call["body"]
        assert all(secret not in str(a) for a in safe_call["actions"])
        assert secret not in str(ctrl.last_pushed_tuple)

    # 5. Disabled mood config -> suppresses indicator even if stale counts existed
    fake_mood.summary = MoodOverviewSummary(enabled=False, active_count=1, active_kinds=["evening"])
    assert await ctrl.refresh() is True
    assert "Mood:" not in desktop.calls[-1]["body"]
    await ctrl.stop()


def test_unlock3_format_helpers_and_png_renderer_backward_compatible() -> None:
    assert format_mood_indicator(0, ()) == ""
    assert format_mood_indicator(1, ("evening",)) == "Mood: 1 active (evening)"
    assert format_mood_indicator(2, ("morning", "evening")) == "Mood: 2 active (evening, morning)"

    title_idle, body_idle = _format_status_pad_text(StatusPadState())
    assert title_idle == "MyPAI Status"
    assert "Mood:" not in body_idle

    _title_active, body_active = _format_status_pad_text(
        StatusPadState(active_mood_count=1, active_mood_kinds=("evening",))
    )
    assert "Mood: 1 active (evening)" in body_active

    png_no_mood = render_status_pad_png(
        open_approvals=0,
        open_asks=0,
        unread_informs=0,
        active_sessions=1,
        inference_label="local",
        dnd_active=False,
    )
    png_with_mood = render_status_pad_png(
        open_approvals=0,
        open_asks=0,
        unread_informs=0,
        active_sessions=1,
        inference_label="local",
        dnd_active=False,
        active_mood_count=2,
        active_mood_kinds=("evening", "morning"),
    )
    assert Image.open(io.BytesIO(png_no_mood)).height == 186
    assert Image.open(io.BytesIO(png_with_mood)).height == 218


@pytest.mark.asyncio
async def test_unlock3_app_wires_mood_into_status_pad_and_event_bus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[StatusPadController] = []
    scheduled: list[bool] = []

    class _SpyStatusPad(StatusPadController):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            created.append(self)

        def schedule_refresh(self, *, force: bool = False) -> None:
            scheduled.append(bool(force))

    monkeypatch.setattr("mypai.gateway.app.StatusPadController", _SpyStatusPad)

    app = build_app(GatewayConfig(), sessions=[])
    assert len(created) == 1
    pad = created[0]
    assert app.state.mood is not None
    assert pad._mood is app.state.mood

    bus: UiEventBus = app.state.event_bus
    bus.publish("mood", {"action": "started", "kind": "evening"})
    assert len(scheduled) == 1

    # Unrelated topic should not trigger status pad refresh
    bus.publish("telemetry", {"call_id": "CL-1"})
    assert len(scheduled) == 1


@pytest.mark.asyncio
async def test_unlock3_desktop_bridge_status_pad_open_mood_launches_with_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned: list[list[str]] = []

    async def _fake_exec(*cmd: str, **_kwargs: Any) -> object:
        spawned.append(list(cmd))
        return object()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr(
        "mypai.desktop.bridge.shutil.which",
        lambda name: "/usr/local/bin/mypai-attention" if name == "mypai-attention" else None,
    )

    svc = DesktopBridgeService(gateway_url="http://127.0.0.1:22085", callback_token="tok")
    await svc.handle_action_invoked(1, "status_pad:open_mood")
    assert spawned == [["/usr/local/bin/mypai-attention", "--mood"]]

    await svc.handle_action_invoked(1, "attention:open")
    assert spawned[-1] == ["/usr/local/bin/mypai-attention"]
