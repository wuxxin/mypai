"""Unit, contract, and privacy-firewall ACL regression tests for lifeos-mcp."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from mypai.mcp.lifeos import LifeOSService, SanitizedPolicy, create_server


def _build_fixture_tree(tmp_path: Path) -> tuple[Path, Path, Path]:
    home = tmp_path / "home"
    shared_code = home / "agent-shared" / "code" / "demo"
    private_lifeos = home / "agent-private" / "lifeos"
    (shared_code / "docs").mkdir(parents=True)
    (shared_code / "USER").mkdir(parents=True)
    (private_lifeos / "USER" / "MEMORY").mkdir(parents=True)

    (shared_code / "docs" / "spec.md").write_text("# Spec\nPublic project spec\n", encoding="utf-8")
    (shared_code / ".env").write_text("SECRET_KEY=supersecret\n", encoding="utf-8")
    (shared_code / "TELOS.md").write_text("Private goals\n", encoding="utf-8")
    (shared_code / "USER" / "journal.md").write_text("Personal journal\n", encoding="utf-8")
    (private_lifeos / "USER" / "TELOS.md").write_text(
        "# TELOS\nMy private mission\n", encoding="utf-8"
    )
    (private_lifeos / "USER" / "MEMORY" / "notes.md").write_text(
        "Remember dentist appointment\n", encoding="utf-8"
    )
    (private_lifeos / ".env").write_text("API_KEY=do_not_expose\n", encoding="utf-8")

    # Symlink inside shared_code pointing to private_lifeos
    (shared_code / "docs" / "escape_link.md").symlink_to(private_lifeos / "USER" / "TELOS.md")

    # Sandbox shadow config dirs (.omp, .ssh) without private keys
    (home / ".omp" / "agent").mkdir(parents=True)
    (home / ".omp" / "agent" / "config.yml").write_text("theme: dark\n", encoding="utf-8")
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "config").write_text("Host example\n", encoding="utf-8")
    (home / ".ssh" / "id_ed25519").write_text("PRIVATE KEY\n", encoding="utf-8")
    return home, shared_code, private_lifeos


@pytest.mark.asyncio
async def test_sanitized_vs_local_tool_registration(tmp_path: Path) -> None:
    home, _, private_lifeos = _build_fixture_tree(tmp_path)
    policy = SanitizedPolicy.load(home_dir=home)

    sanitized_server = create_server(
        scope="sanitized", lifeos_dir=private_lifeos, sanitized_policy=policy
    )
    sanitized_tools = {t.name for t in await sanitized_server.list_tools()}
    assert sanitized_tools == {
        "lifeos_policy",
        "list_allowed_files",
        "read_allowed_file",
        "search_allowed_files",
        "pulse_health",
    }
    # Local-only tools MUST NOT even be registered in sanitized scope
    assert "read_telos" not in sanitized_tools
    assert "read_lifeos_file" not in sanitized_tools
    assert "search_lifeos_memory" not in sanitized_tools
    assert "pulse_status" not in sanitized_tools
    assert "query_postgres" not in sanitized_tools

    local_server = create_server(scope="local", lifeos_dir=private_lifeos, sanitized_policy=policy)
    local_tools = {t.name for t in await local_server.list_tools()}
    assert {
        "read_telos",
        "read_lifeos_file",
        "search_lifeos_memory",
        "pulse_status",
        "query_postgres",
    }.issubset(local_tools)


def test_sanitized_acl_blocks_traversal_symlinks_user_memory_and_secrets(tmp_path: Path) -> None:
    home, shared_code, private_lifeos = _build_fixture_tree(tmp_path)
    policy = SanitizedPolicy.load(home_dir=home)
    svc = LifeOSService(scope="sanitized", lifeos_dir=private_lifeos, sanitized_policy=policy)

    # Allowed spec file and sandbox shadow configs succeed
    spec = svc.read_allowed_file(str(shared_code / "docs" / "spec.md"))
    assert "Public project spec" in spec["content"]
    omp_cfg = svc.read_allowed_file(str(home / ".omp" / "agent" / "config.yml"))
    assert "theme: dark" in omp_cfg["content"]
    ssh_cfg = svc.read_allowed_file(str(home / ".ssh" / "config"))
    assert "Host example" in ssh_cfg["content"]

    # Private key files inside .ssh remain blocked by SECRET_FILENAME_PATTERNS
    with pytest.raises(PermissionError):
        svc.read_allowed_file(str(home / ".ssh" / "id_ed25519"))

    # Path traversal into ~/agent-private fails
    with pytest.raises(PermissionError):
        svc.read_allowed_file(
            str(shared_code / ".." / ".." / ".." / "agent-private" / "lifeos" / "USER" / "TELOS.md")
        )

    # Direct read of ~/agent-private fails
    with pytest.raises(PermissionError):
        svc.read_allowed_file(str(private_lifeos / "USER" / "MEMORY" / "notes.md"))

    # Symlink inside allowlisted dir escaping to ~/agent-private fails
    with pytest.raises(PermissionError):
        svc.read_allowed_file(str(shared_code / "docs" / "escape_link.md"))

    # .env, TELOS.md, and USER/ inside allowlisted dir all fail
    with pytest.raises(PermissionError):
        svc.read_allowed_file(str(shared_code / ".env"))
    with pytest.raises(PermissionError):
        svc.read_allowed_file(str(shared_code / "TELOS.md"))
    with pytest.raises(PermissionError):
        svc.read_allowed_file(str(shared_code / "USER" / "journal.md"))

    # Null byte rejected
    with pytest.raises(PermissionError):
        svc.read_allowed_file(f"{shared_code}/docs/spec.md\x00.txt")

    # list_allowed_files and search_allowed_files never leak denied files
    listed = svc.list_allowed_files(root=str(shared_code), glob_pattern="**/*")
    assert listed["files"] == [str((shared_code / "docs" / "spec.md").resolve())]

    searched = svc.search_allowed_files("private")
    assert searched["count"] == 0


def test_sanitized_config_yaml_still_hard_blocks_agent_private(tmp_path: Path) -> None:
    home, shared_code, private_lifeos = _build_fixture_tree(tmp_path)
    cfg = tmp_path / "allowlist.yml"
    cfg.write_text(
        f"allowed_roots:\n  - {private_lifeos}\n  - {shared_code}\n",
        encoding="utf-8",
    )
    policy = SanitizedPolicy.load(config_path=cfg, home_dir=home)
    # Even if a misconfigured YAML adds ~/agent-private/lifeos, hard-deny strips it!
    assert private_lifeos.resolve() not in policy.allowed_roots
    assert shared_code.resolve() in policy.allowed_roots


def test_sanitized_restrict_self_modify_blocks_omp_claude_gemini(tmp_path: Path) -> None:
    home, _, private_lifeos = _build_fixture_tree(tmp_path)
    (home / ".gemini").mkdir(parents=True)
    (home / ".gemini" / "config.json").write_text("{}\n", encoding="utf-8")

    policy = SanitizedPolicy.load(home_dir=home, restrict_self_modify=True)
    assert policy.restrict_self_modify is True
    assert (home / ".omp").resolve() not in policy.allowed_roots
    assert (home / ".gemini").resolve() not in policy.allowed_roots
    assert (home / ".omp").resolve() in policy.denied_roots
    assert (home / ".gemini").resolve() in policy.denied_roots

    svc = LifeOSService(scope="sanitized", lifeos_dir=private_lifeos, sanitized_policy=policy)
    with pytest.raises(PermissionError):
        svc.read_allowed_file(str(home / ".omp" / "agent" / "config.yml"))
    with pytest.raises(PermissionError):
        svc.read_allowed_file(str(home / ".gemini" / "config.json"))
    # .ssh/config remains allowed
    assert "Host example" in svc.read_allowed_file(str(home / ".ssh" / "config"))["content"]


def test_local_scope_reads_telos_memory_and_blocks_escape_and_env(tmp_path: Path) -> None:
    home, shared_code, private_lifeos = _build_fixture_tree(tmp_path)
    policy = SanitizedPolicy.load(home_dir=home)
    svc = LifeOSService(scope="local", lifeos_dir=private_lifeos, sanitized_policy=policy)

    telos = svc.read_telos()
    assert "My private mission" in telos["content"]

    mem = svc.search_lifeos_memory("dentist")
    assert mem["count"] == 1
    assert mem["matches"][0]["path"] == "USER/MEMORY/notes.md"

    # Local scope still blocks escaping LIFEOS_CONFIG_DIR and reading .env
    with pytest.raises(PermissionError):
        svc.read_lifeos_file("../../agent-shared/code/demo/docs/spec.md")
    with pytest.raises(PermissionError):
        svc.read_lifeos_file(".env")


@pytest.mark.asyncio
async def test_pulse_health_sanitization_and_readonly_sql_guard(tmp_path: Path) -> None:
    home, _, private_lifeos = _build_fixture_tree(tmp_path)
    policy = SanitizedPolicy.load(home_dir=home)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "service": "pulse",
                    "uptime": 123,
                    "memory": {"rssMb": 100},
                    "secret_internal_field": "should_be_stripped",
                    "subsystems": {
                        "cron": {
                            "jobs": [
                                {
                                    "name": "vigil-tick",
                                    "lastRun": "2026-12-03T23:00:00Z",
                                    "result": "ok",
                                    "failures": 0,
                                    "raw_output": "private_text",
                                }
                            ]
                        }
                    },
                },
            )
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sanitized_svc = LifeOSService(
        scope="sanitized",
        lifeos_dir=private_lifeos,
        sanitized_policy=policy,
        pulse_base_url="http://mock:31337",
        http_client=client,
    )
    health = await sanitized_svc.pulse_health()
    assert health == {
        "status": "ok",
        "service": "pulse",
        "uptime": 123,
        "cron_jobs": [
            {
                "name": "vigil-tick",
                "lastRun": "2026-12-03T23:00:00Z",
                "result": "ok",
                "failures": 0,
            }
        ],
    }

    # Local SQL guard rejects mutating or multi-statement SQL before even connecting
    local_svc = LifeOSService(
        scope="local",
        lifeos_dir=private_lifeos,
        sanitized_policy=policy,
        pg_dsn="postgresql://user:pass@127.0.0.1:5432/db",
    )
    with pytest.raises(PermissionError, match="read-only"):
        await local_svc.query_postgres("DELETE FROM principal_approvals")
    with pytest.raises(PermissionError, match="Multiple SQL statements"):
        await local_svc.query_postgres("SELECT 1; DROP TABLE users")
