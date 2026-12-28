"""Offline unit tests for GNOME hotkey setup helper and scripts/test-pg.sh."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mypai.desktop import hotkey_setup as hs_mod
from mypai.desktop.hotkey_setup import (
    CUSTOM_KEYBINDING_SCHEMA,
    CUSTOM_KEYBINDINGS_KEY,
    DEFAULT_BINDING,
    DEFAULT_ENTRY_PATH,
    DEFAULT_NAME,
    EXIT_ENV_ERROR,
    EXIT_NOT_CONFIGURED_OR_CONFLICT,
    EXIT_OK,
    HotkeySetupError,
    check_hotkey,
    format_gvariant_str,
    format_gvariant_str_list,
    install_hotkey,
    parse_gvariant_str,
    parse_gvariant_str_list,
    remove_hotkey,
)
from mypai.desktop.hotkey_setup import main as hotkey_main

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


class _FakeGSettingsStore:
    """In-memory fake gsettings CLI backend simulating GNOME dconf state."""

    def __init__(
        self,
        *,
        custom_keybindings: list[str] | None = None,
        entries: dict[str, dict[str, str]] | None = None,
    ) -> None:
        self.custom_keybindings: list[str] = list(custom_keybindings or [])
        self.entries: dict[str, dict[str, str]] = {k: dict(v) for k, v in (entries or {}).items()}
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        # cmd = ['/usr/bin/gsettings', op, schema, key, ...]
        args = cmd[1:]
        self.calls.append(args)
        op, schema, key = args[0], args[1], args[2]

        if op == "get":
            if schema == hs_mod.MEDIA_KEYS_SCHEMA and key == CUSTOM_KEYBINDINGS_KEY:
                return SimpleNamespace(
                    returncode=0,
                    stdout=format_gvariant_str_list(self.custom_keybindings) + "\n",
                    stderr="",
                )
            if schema.startswith(f"{CUSTOM_KEYBINDING_SCHEMA}:"):
                path = schema.split(":", 1)[1]
                val = self.entries.get(path, {}).get(key, "")
                return SimpleNamespace(
                    returncode=0,
                    stdout=format_gvariant_str(val) + "\n",
                    stderr="",
                )

        if op == "set":
            raw_val = args[3]
            if schema == hs_mod.MEDIA_KEYS_SCHEMA and key == CUSTOM_KEYBINDINGS_KEY:
                self.custom_keybindings = parse_gvariant_str_list(raw_val)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if schema.startswith(f"{CUSTOM_KEYBINDING_SCHEMA}:"):
                path = schema.split(":", 1)[1]
                self.entries.setdefault(path, {})[key] = parse_gvariant_str(raw_val)
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        if op == "reset" and schema.startswith(f"{CUSTOM_KEYBINDING_SCHEMA}:"):
            path = schema.split(":", 1)[1]
            self.entries.get(path, {}).pop(key, None)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        return SimpleNamespace(returncode=1, stdout="", stderr=f"unsupported: {args}")


def test_gvariant_parsing_and_formatting_roundtrip() -> None:
    assert parse_gvariant_str_list("@as []") == []
    assert parse_gvariant_str_list("[]") == []
    assert parse_gvariant_str_list("") == []
    assert parse_gvariant_str_list("['/a/', '/b/']") == ["/a/", "/b/"]
    assert parse_gvariant_str_list('["/a/"]') == ["/a/"]
    assert format_gvariant_str_list([]) == "@as []"
    assert format_gvariant_str_list(["/a/", "/b/"]) == "['/a/', '/b/']"

    assert parse_gvariant_str("''") == ""
    assert parse_gvariant_str("@s 'MyPAI'") == "MyPAI"
    assert parse_gvariant_str(format_gvariant_str("it's ok")) == "it's ok"

    with pytest.raises(HotkeySetupError):
        parse_gvariant_str_list("not-a-list")


def test_install_check_remove_idempotent_and_preserves_user_shortcuts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    bin_dir = fake_home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    dd_bin = bin_dir / "mypai-dropdown"
    dd_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))

    existing_path = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/"
    store = _FakeGSettingsStore(
        custom_keybindings=[existing_path],
        entries={
            existing_path: {
                "name": "Terminal",
                "command": "gnome-terminal",
                "binding": "<Control><Alt>t",
            }
        },
    )
    which_fn = lambda n: "/usr/bin/gsettings" if n == "gsettings" else None  # noqa: E731

    # 1. Check before install -> not installed
    pre_check = check_hotkey(runner=store, which=which_fn)
    assert pre_check.ok is False
    assert pre_check.installed is False

    # 2. First install -> adds DEFAULT_ENTRY_PATH after custom0 without touching custom0
    inst1 = install_hotkey(runner=store, which=which_fn)
    assert inst1.ok is True
    assert inst1.installed is True
    assert inst1.changed is True
    assert inst1.command == f"{dd_bin} --toggle"
    assert inst1.command_exists is True
    assert store.custom_keybindings == [existing_path, DEFAULT_ENTRY_PATH]
    assert store.entries[existing_path]["binding"] == "<Control><Alt>t"
    assert store.entries[DEFAULT_ENTRY_PATH] == {
        "name": DEFAULT_NAME,
        "command": f"{dd_bin} --toggle",
        "binding": DEFAULT_BINDING,
    }

    # Ensure child keys were populated BEFORE adding path to custom-keybindings
    set_calls = [c for c in store.calls if c[0] == "set"]
    list_set_idx = next(i for i, c in enumerate(set_calls) if c[1] == hs_mod.MEDIA_KEYS_SCHEMA)
    assert list_set_idx >= 3

    # 3. Check after install -> ok=True
    post_check = check_hotkey(runner=store, which=which_fn)
    assert post_check.ok is True
    assert post_check.installed is True

    # 4. Idempotent second install -> zero set calls
    store.calls.clear()
    inst2 = install_hotkey(runner=store, which=which_fn)
    assert inst2.ok is True
    assert inst2.installed is True
    assert inst2.changed is False
    assert not any(c[0] == "set" for c in store.calls)

    # 5. Remove -> drops only DEFAULT_ENTRY_PATH, keeps custom0 intact
    rem1 = remove_hotkey(runner=store, which=which_fn)
    assert rem1.ok is True
    assert rem1.installed is False
    assert rem1.changed is True
    assert store.custom_keybindings == [existing_path]
    assert store.entries[existing_path]["command"] == "gnome-terminal"
    assert store.entries[DEFAULT_ENTRY_PATH] == {}

    # 6. Idempotent second remove -> changed=False
    rem2 = remove_hotkey(runner=store, which=which_fn)
    assert rem2.ok is True
    assert rem2.changed is False


def test_install_refuses_to_clobber_conflicting_user_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    existing_path = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/"
    store = _FakeGSettingsStore(
        custom_keybindings=[existing_path],
        entries={
            existing_path: {
                "name": "User Action",
                "command": "/usr/bin/true",
                "binding": "<Super><Shift>Y",  # case-insensitive conflict with <Super><Shift>y
            }
        },
    )
    res = install_hotkey(
        runner=store,
        which=lambda n: "/usr/bin/gsettings" if n == "gsettings" else None,
    )
    assert res.ok is False
    assert res.installed is False
    assert res.changed is False
    assert res.conflict_path == existing_path
    assert "refusing to clobber" in res.message.lower()
    assert store.custom_keybindings == [existing_path]
    assert not any(c[0] == "set" for c in store.calls)


def test_hotkey_cli_modes_json_and_missing_gsettings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    store = _FakeGSettingsStore()
    monkeypatch.setattr(
        hs_mod.shutil, "which", lambda n: "/usr/bin/gsettings" if n == "gsettings" else None
    )
    monkeypatch.setattr(hs_mod.subprocess, "run", store)

    # Check before install -> exit 1
    assert hotkey_main(["--check", "--json"]) == EXIT_NOT_CONFIGURED_OR_CONFLICT
    chk_out = json.loads(capsys.readouterr().out)
    assert chk_out["ok"] is False
    assert chk_out["action"] == "check"

    # Default action is --install -> exit 0
    assert hotkey_main(["--json"]) == EXIT_OK
    inst_out = json.loads(capsys.readouterr().out)
    assert inst_out["ok"] is True
    assert inst_out["installed"] is True
    assert inst_out["binding"] == DEFAULT_BINDING

    # Check after install -> exit 0
    assert hotkey_main(["--check"]) == EXIT_OK
    assert "registered" in capsys.readouterr().out.lower()

    # Remove -> exit 0
    assert hotkey_main(["--remove", "--json"]) == EXIT_OK
    rem_out = json.loads(capsys.readouterr().out)
    assert rem_out["ok"] is True
    assert rem_out["installed"] is False

    # Missing gsettings -> exit 2
    monkeypatch.setattr(hs_mod.shutil, "which", lambda _n: None)
    assert hotkey_main(["--check", "--json"]) == EXIT_ENV_ERROR
    err_out = json.loads(capsys.readouterr().out)
    assert err_out["ok"] is False
    assert "gsettings" in err_out["error"]


def test_bin_mypai_hotkey_setup_wrapper_executable_and_help() -> None:
    wrapper = REPO_ROOT / "bin" / "mypai-hotkey-setup"
    assert wrapper.is_file()
    assert os.access(wrapper, os.X_OK)
    proc = subprocess.run([str(wrapper), "--help"], capture_output=True, text=True, check=False)
    assert proc.returncode == 0
    assert "--check" in proc.stdout
    assert "--remove" in proc.stdout


@pytest.mark.parametrize(
    "bad_db",
    [
        "mypai_gateway",
        "postgres",
        "_test",
        "mypai_gateway_prod",
        "bad;db_test",
        "bad-db_test",
    ],
)
def test_scripts_test_pg_hard_refuses_non_test_db_names(
    tmp_path: Path,
    bad_db: str,
) -> None:
    script = REPO_ROOT / "scripts" / "test-pg.sh"
    assert script.is_file()
    assert os.access(script, os.X_OK)

    # Plant poison stubs so any accidental psql/createdb/pytest invocation fails loudly.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for tool in ("psql", "createdb", "pytest"):
        stub = fake_bin / tool
        stub.write_text(
            "#!/usr/bin/env bash\necho 'MUST NOT BE CALLED' >&2\nexit 99\n", encoding="utf-8"
        )
        stub.chmod(0o755)

    env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "MYPAI_TEST_PG_DB": bad_db,
    }
    proc = subprocess.run([str(script)], env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 2
    assert "refusing non-test postgres database" in proc.stderr.lower()
    assert "MUST NOT BE CALLED" not in proc.stderr


def test_scripts_test_pg_provisions_extensions_and_runs_pytest_with_dsn(
    tmp_path: Path,
) -> None:
    script = REPO_ROOT / "scripts" / "test-pg.sh"
    log_file = tmp_path / "pg_calls.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()

    # Fake psql: DB absent initially; vector available, pgroonga absent.
    db_flag = tmp_path / "db_created"
    (fake_bin / "psql").write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
echo "psql $*" >> "{log_file}"
args="$*"
if [[ "$args" == *"pg_database"* ]]; then
    if [[ -f "{db_flag}" ]]; then
        echo "1"
    fi
    exit 0
fi
if [[ "$args" == *"pg_available_extensions"* && "$args" == *"vector"* ]]; then
    echo "1"
    exit 0
fi
if [[ "$args" == *"pg_available_extensions"* && "$args" == *"pgroonga"* ]]; then
    exit 0
fi
exit 0
""",
        encoding="utf-8",
    )
    (fake_bin / "createdb").write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
echo "createdb $*" >> "{log_file}"
touch "{db_flag}"
""",
        encoding="utf-8",
    )
    fake_pytest = fake_bin / "pytest"
    fake_pytest.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
echo "pytest dsn=${{MYPAI_TEST_POSTGRES_DSN:-}} args=$*" >> "{log_file}"
""",
        encoding="utf-8",
    )
    for name in ("psql", "createdb", "pytest"):
        (fake_bin / name).chmod(0o755)

    env = {"PATH": f"{fake_bin}:/usr/bin:/bin"}

    # 1. Invoke like `make test-pg`: `scripts/test-pg.sh /path/to/pytest --tb=short`
    proc = subprocess.run(
        [str(script), str(fake_pytest), "--tb=short"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "extension 'pgroonga' is not available" in proc.stderr

    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert any(line == "createdb -T template0 mypai_gateway_test" for line in lines)
    assert any("CREATE EXTENSION IF NOT EXISTS vector;" in line for line in lines)
    assert not any("CREATE EXTENSION IF NOT EXISTS pgroonga;" in line for line in lines)
    assert any(
        line
        == "pytest dsn=postgresql://postgres@127.0.0.1:5432/mypai_gateway_test args=-m live_db -v --tb=short"
        for line in lines
    )

    # 2. Second run with custom *_test DB already existing skips createdb.
    log_file.unlink()
    env_custom = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "MYPAI_TEST_PG_DB": "custom_ci_test",
        "PYTEST_BIN": str(fake_pytest),
    }
    proc2 = subprocess.run(
        [str(script), "-k", "approval"],
        env=env_custom,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc2.returncode == 0, proc2.stderr
    lines2 = log_file.read_text(encoding="utf-8").splitlines()
    assert not any(line.startswith("createdb ") for line in lines2)
    assert any(
        line
        == "pytest dsn=postgresql://postgres@127.0.0.1:5432/custom_ci_test args=-m live_db -v -k approval"
        for line in lines2
    )
