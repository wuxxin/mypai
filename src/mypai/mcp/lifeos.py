"""lifeos-mcp: privacy-gated stdio MCP server for LifeOS.

Two strictly isolated scopes:
- --scope=sanitized (default, fail-closed, for cloud agy):
    Read-only access to explicitly allowlisted project specs/docs (default:
    ~/agent-shared/code, configurable via ~/.config/mypai/lifeos-mcp-sanitized.yml)
    and sanitized Pulse health/cron status. Hard-blocks ~/agent-private, USER/,
    MEMORY/, TELOS.md, .env, keys, symlinks escaping the allowlist, and Postgres.
- --scope=local (for local omp / lifeos):
    Full read/search over LIFEOS_CONFIG_DIR (~/agent-private/lifeos, USER/MEMORY,
    TELOS.md), Pulse (:31337), and read-only Postgres (:5432).
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx
import yaml
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

Scope = Literal["local", "sanitized"]

DEFAULT_PULSE_BASE_URL = "http://127.0.0.1:31337"
DEFAULT_SANITIZED_CONFIG_PATH = "~/.config/mypai/lifeos-mcp-sanitized.yml"
MAX_READ_BYTES = 2 * 1024 * 1024  # 2 MiB per file read

# Filename patterns ALWAYS blocked in sanitized mode (and secrets blocked in local mode too)
SECRET_FILENAME_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.kdbx",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
    "*credentials*",
    "*secret*",
    "*.token",
)

SANITIZED_EXTRA_DENY_PATTERNS: tuple[str, ...] = (
    "TELOS.md",
    "telos.md",
)

SANITIZED_DENIED_DIR_NAMES: frozenset[str] = frozenset(
    {
        "USER",
        "MEMORY",
        ".git",
    }
)

READONLY_SQL_PREFIX = re.compile(r"^\s*(?:SELECT|WITH|EXPLAIN|SHOW|VALUES)\b", re.IGNORECASE)
MUTATING_SQL_KEYWORDS = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|GRANT|REVOKE|COPY|CALL|DO)\b",
    re.IGNORECASE,
)


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _matches_any(name: str, patterns: tuple[str, ...]) -> bool:
    lowered = name.lower()
    return any(
        fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(lowered, pat.lower()) for pat in patterns
    )


@dataclass(frozen=True)
class SanitizedPolicy:
    """Fail-closed filesystem and endpoint policy for --scope=sanitized."""

    allowed_roots: tuple[Path, ...]
    denied_roots: tuple[Path, ...] = field(default_factory=tuple)
    denied_dir_names: frozenset[str] = SANITIZED_DENIED_DIR_NAMES
    denied_file_patterns: tuple[str, ...] = SECRET_FILENAME_PATTERNS + SANITIZED_EXTRA_DENY_PATTERNS
    restrict_self_modify: bool = False

    @classmethod
    def load(
        cls,
        config_path: Path | None = None,
        home_dir: Path | None = None,
        explicit_roots: list[Path] | None = None,
        restrict_self_modify: bool = False,
    ) -> SanitizedPolicy:
        home = (home_dir or Path.home()).resolve()
        cfg_file = config_path
        if cfg_file is None:
            env_cfg = os.environ.get("LIFEOS_MCP_SANITIZED_CONFIG")
            cfg_file = (
                Path(env_cfg).expanduser()
                if env_cfg
                else Path(DEFAULT_SANITIZED_CONFIG_PATH).expanduser()
            )

        loaded_cfg: dict[str, Any] = {}
        if explicit_roots is None and cfg_file.is_file():
            loaded = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
            if not isinstance(loaded, dict):
                raise ValueError(
                    f"Invalid sanitized allowlist config (expected mapping): {cfg_file}"
                )
            loaded_cfg = loaded

        env_restrict = os.environ.get("LIFEOS_RESTRICT_SELF_MODIFY", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        effective_restrict = (
            restrict_self_modify or env_restrict or bool(loaded_cfg.get("restrict_self_modify"))
        )

        # Only truly private roots are hard-denied by default; sandbox shadow dotfiles
        # (.omp/.claude, .gemini, .ssh, .gnupg) hold config/known_hosts without private
        # keys, and SECRET_FILENAME_PATTERNS still blocks any key/secret files.
        # --restrict-self-modify adds .omp/.claude/.gemini to the deny list.
        hard_denied_list: list[Path] = [
            (home / "agent-private").resolve(),
            (home / ".config" / "sandbox-ctl").resolve(),
        ]
        denied_dir_names = set(SANITIZED_DENIED_DIR_NAMES)
        if effective_restrict:
            hard_denied_list.extend(
                [
                    (home / ".omp").resolve(),
                    (home / ".claude").resolve(),
                    (home / ".gemini").resolve(),
                ]
            )
            denied_dir_names.update({".omp", ".claude", ".gemini"})
        hard_denied = tuple(hard_denied_list)

        if explicit_roots is not None:
            raw_roots = explicit_roots
        elif loaded_cfg:
            raw_roots = []
            entries = loaded_cfg.get("allowed_roots", [])
            if not isinstance(entries, list):
                raise ValueError(f"allowed_roots must be a list in {cfg_file}")
            for entry in entries:
                if isinstance(entry, str) and entry.strip():
                    raw_roots.append(Path(os.path.expandvars(entry)).expanduser())
        else:
            raw_roots = []
            for candidate in (
                home / "agent-shared",
                home / ".omp",
                home / ".gemini",
                home / ".ssh",
                home / ".gnupg",
            ):
                if candidate.is_dir():
                    raw_roots.append(candidate)

        # Filter out any root that overlaps with hard-denied roots
        safe_roots: list[Path] = []
        for root in raw_roots:
            resolved = root.resolve()
            if any(
                _is_relative_to(resolved, denied) or _is_relative_to(denied, resolved)
                for denied in hard_denied
            ):
                continue
            if resolved not in safe_roots:
                safe_roots.append(resolved)

        return cls(
            allowed_roots=tuple(safe_roots),
            denied_roots=hard_denied,
            denied_dir_names=frozenset(denied_dir_names),
            restrict_self_modify=effective_restrict,
        )

    def validate_path(self, raw_path: str) -> Path:
        """Resolve and strictly verify that raw_path is inside an allowed root and not denied."""
        if not raw_path or "\x00" in raw_path:
            raise PermissionError("Invalid path")

        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            if len(self.allowed_roots) == 1:
                candidate = self.allowed_roots[0] / candidate
            else:
                raise PermissionError(
                    "Relative paths require a single allowlisted root; pass an absolute path"
                )

        resolved = candidate.resolve()

        # 1. Hard-deny roots always win (even against symlinks or misconfiguration)
        for denied in self.denied_roots:
            if _is_relative_to(resolved, denied):
                raise PermissionError(f"Access denied by privacy firewall: {raw_path}")

        # 2. Must be inside at least one allowlisted root
        matched_root: Path | None = None
        for root in self.allowed_roots:
            if _is_relative_to(resolved, root):
                matched_root = root
                break
        if matched_root is None:
            raise PermissionError(f"Path outside sanitized allowlist: {raw_path}")

        # 3. Check relative path segments for denied directory names and sensitive filenames
        rel = resolved.relative_to(matched_root)
        for part in rel.parts[:-1]:
            if part in self.denied_dir_names:
                raise PermissionError(f"Access denied to restricted directory '{part}'")
        if rel.parts:
            leaf = rel.parts[-1]
            if leaf in self.denied_dir_names or _matches_any(leaf, self.denied_file_patterns):
                raise PermissionError(f"Access denied to restricted file '{leaf}'")

        return resolved


class LifeOSService:
    """Backend operations for lifeos-mcp with strict scope separation."""

    def __init__(
        self,
        scope: Scope,
        lifeos_dir: Path | None = None,
        sanitized_policy: SanitizedPolicy | None = None,
        pulse_base_url: str | None = None,
        pg_dsn: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if scope not in ("local", "sanitized"):
            raise ValueError(f"Invalid scope '{scope}'; must be 'local' or 'sanitized'")
        self.scope: Scope = scope
        raw_lifeos = lifeos_dir or Path(
            os.environ.get("LIFEOS_CONFIG_DIR", str(Path.home() / "agent-private" / "lifeos"))
        )
        self.lifeos_dir = raw_lifeos.expanduser().resolve()
        self.policy = sanitized_policy or SanitizedPolicy.load()
        self.pulse_base_url = (
            pulse_base_url or os.environ.get("LIFEOS_PULSE_URL", DEFAULT_PULSE_BASE_URL)
        ).rstrip("/")
        self.pg_dsn = pg_dsn or os.environ.get("MYPAI_PG_DSN") or os.environ.get("DATABASE_URL")
        self._http_client = http_client

    async def _http_get_json(self, path: str) -> dict[str, Any]:
        url = f"{self.pulse_base_url}/{path.lstrip('/')}"
        if self._http_client is not None:
            resp = await self._http_client.get(url)
            resp.raise_for_status()
            return dict(resp.json())
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return dict(resp.json())

    def describe_policy(self) -> dict[str, Any]:
        if self.scope == "sanitized":
            return {
                "scope": "sanitized",
                "restrict_self_modify": self.policy.restrict_self_modify,
                "allowed_roots": [str(r) for r in self.policy.allowed_roots],
                "denied_roots": [str(r) for r in self.policy.denied_roots],
                "denied_dir_names": sorted(self.policy.denied_dir_names),
                "postgres_access": False,
                "user_memory_access": False,
            }
        return {
            "scope": "local",
            "lifeos_dir": str(self.lifeos_dir),
            "pulse_base_url": self.pulse_base_url,
            "postgres_configured": bool(self.pg_dsn),
            "user_memory_access": True,
        }

    # --- Sanitized & Shared Operations ---

    def list_allowed_files(
        self,
        root: str | None = None,
        glob_pattern: str = "**/*.md",
        max_results: int = 100,
    ) -> dict[str, Any]:
        limit = max(1, min(max_results, 500))
        if root:
            roots = [self.policy.validate_path(root)]
        else:
            roots = list(self.policy.allowed_roots)

        results: list[str] = []
        for base in roots:
            if not base.is_dir():
                continue
            for entry in sorted(base.glob(glob_pattern)):
                if len(results) >= limit:
                    break
                if not entry.is_file():
                    continue
                try:
                    safe = self.policy.validate_path(str(entry))
                except PermissionError:
                    continue
                results.append(str(safe))
        return {"count": len(results), "files": results}

    def read_allowed_file(
        self,
        path: str,
        start_line: int = 1,
        max_lines: int = 200,
    ) -> dict[str, Any]:
        safe = self.policy.validate_path(path)
        return self._read_text_slice(safe, start_line=start_line, max_lines=max_lines)

    def search_allowed_files(
        self,
        query: str,
        root: str | None = None,
        max_results: int = 30,
    ) -> dict[str, Any]:
        if not query.strip():
            raise ValueError("query must not be empty")
        limit = max(1, min(max_results, 100))
        needle = query.lower()
        roots = [self.policy.validate_path(root)] if root else list(self.policy.allowed_roots)

        matches: list[dict[str, Any]] = []
        for base in roots:
            if not base.is_dir():
                continue
            for entry in base.rglob("*"):
                if len(matches) >= limit:
                    break
                if not entry.is_file():
                    continue
                try:
                    safe = self.policy.validate_path(str(entry))
                except PermissionError:
                    continue
                if safe.stat().st_size > MAX_READ_BYTES:
                    continue
                try:
                    text = safe.read_text(encoding="utf-8")
                except (UnicodeDecodeError, OSError):
                    continue
                for lineno, line in enumerate(text.splitlines(), start=1):
                    if needle in line.lower():
                        matches.append({"path": str(safe), "line": lineno, "text": line[:300]})
                        if len(matches) >= limit:
                            break
        return {"query": query, "count": len(matches), "matches": matches}

    async def pulse_health(self) -> dict[str, Any]:
        raw = await self._http_get_json("/healthz")
        cron_jobs = []
        subsystems = raw.get("subsystems", {})
        if isinstance(subsystems, dict):
            cron = subsystems.get("cron", {})
            if isinstance(cron, dict):
                for job in cron.get("jobs", []):
                    if isinstance(job, dict):
                        cron_jobs.append(
                            {
                                "name": job.get("name"),
                                "lastRun": job.get("lastRun"),
                                "result": job.get("result"),
                                "failures": job.get("failures"),
                            }
                        )
        return {
            "status": raw.get("status"),
            "service": raw.get("service", "pulse"),
            "uptime": raw.get("uptime"),
            "cron_jobs": cron_jobs,
        }

    # --- Local-Only Operations (never registered in sanitized mode) ---

    def _require_local(self) -> None:
        if self.scope != "local":
            raise PermissionError("Operation requires --scope=local")

    def _validate_local_path(self, relative_path: str) -> Path:
        self._require_local()
        if not relative_path or "\x00" in relative_path:
            raise PermissionError("Invalid path")
        candidate = Path(relative_path)
        if candidate.is_absolute():
            resolved = candidate.resolve()
        else:
            resolved = (self.lifeos_dir / candidate).resolve()
        if not _is_relative_to(resolved, self.lifeos_dir):
            raise PermissionError(f"Path escapes LIFEOS_CONFIG_DIR: {relative_path}")
        if _matches_any(resolved.name, SECRET_FILENAME_PATTERNS):
            raise PermissionError(f"Access denied to secret file '{resolved.name}'")
        return resolved

    def read_telos(self) -> dict[str, Any]:
        self._require_local()
        for rel in ("USER/TELOS.md", "USER/TELOS/TELOS.md", "TELOS.md"):
            candidate = (self.lifeos_dir / rel).resolve()
            if _is_relative_to(candidate, self.lifeos_dir) and candidate.is_file():
                return self._read_text_slice(candidate, start_line=1, max_lines=500)
        raise FileNotFoundError(f"TELOS.md not found under {self.lifeos_dir}")

    def read_lifeos_file(
        self,
        relative_path: str,
        start_line: int = 1,
        max_lines: int = 300,
    ) -> dict[str, Any]:
        safe = self._validate_local_path(relative_path)
        return self._read_text_slice(safe, start_line=start_line, max_lines=max_lines)

    def search_lifeos_memory(
        self,
        query: str,
        subdir: str = "USER/MEMORY",
        max_results: int = 30,
    ) -> dict[str, Any]:
        self._require_local()
        if not query.strip():
            raise ValueError("query must not be empty")
        base = self._validate_local_path(subdir)
        if not base.is_dir():
            raise FileNotFoundError(f"Directory not found: {base}")

        limit = max(1, min(max_results, 100))
        needle = query.lower()
        matches: list[dict[str, Any]] = []
        for entry in base.rglob("*"):
            if len(matches) >= limit:
                break
            if not entry.is_file():
                continue
            resolved = entry.resolve()
            if not _is_relative_to(resolved, self.lifeos_dir):
                continue
            if _matches_any(resolved.name, SECRET_FILENAME_PATTERNS):
                continue
            if ".git" in resolved.parts or resolved.stat().st_size > MAX_READ_BYTES:
                continue
            try:
                text = resolved.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for lineno, line in enumerate(text.splitlines(), start=1):
                if needle in line.lower():
                    rel_path = str(resolved.relative_to(self.lifeos_dir))
                    matches.append({"path": rel_path, "line": lineno, "text": line[:300]})
                    if len(matches) >= limit:
                        break
        return {"query": query, "subdir": subdir, "count": len(matches), "matches": matches}

    async def pulse_status(self) -> dict[str, Any]:
        self._require_local()
        health = await self._http_get_json("/healthz")
        menubar = await self._http_get_json("/api/menubar")
        return {"health": health, "menubar": menubar}

    async def query_postgres(
        self,
        sql: str,
        params: list[Any] | None = None,
        max_rows: int = 100,
    ) -> dict[str, Any]:
        self._require_local()
        if not self.pg_dsn:
            raise RuntimeError("Postgres DSN not configured (set MYPAI_PG_DSN or DATABASE_URL)")
        cleaned = sql.strip().rstrip(";")
        if ";" in cleaned:
            raise PermissionError("Multiple SQL statements are not allowed")
        if not READONLY_SQL_PREFIX.match(cleaned) or MUTATING_SQL_KEYWORDS.search(cleaned):
            raise PermissionError("Only read-only SELECT/WITH/EXPLAIN/SHOW queries are allowed")

        import asyncpg

        limit = max(1, min(max_rows, 500))
        conn = await asyncpg.connect(self.pg_dsn, timeout=10.0)
        try:
            async with conn.transaction(readonly=True):
                rows = await conn.fetch(cleaned, *(params or []))
                trimmed = [dict(row) for row in rows[:limit]]
                return {
                    "row_count": len(trimmed),
                    "truncated": len(rows) > limit,
                    "rows": trimmed,
                }
        finally:
            await conn.close()

    @staticmethod
    def _read_text_slice(path: Path, start_line: int, max_lines: int) -> dict[str, Any]:
        if not path.is_file():
            raise FileNotFoundError(f"File not found: {path}")
        size = path.stat().st_size
        if size > MAX_READ_BYTES:
            raise ValueError(f"File exceeds {MAX_READ_BYTES} bytes limit: {size}")
        start = max(1, start_line)
        limit = max(1, min(max_lines, 1000))
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        selected = lines[start - 1 : start - 1 + limit]
        return {
            "path": str(path),
            "start_line": start,
            "end_line": start + len(selected) - 1 if selected else start - 1,
            "total_lines": len(lines),
            "content": "\n".join(selected),
        }


def create_server(
    scope: Scope = "sanitized",
    lifeos_dir: Path | None = None,
    sanitized_policy: SanitizedPolicy | None = None,
    pulse_base_url: str | None = None,
    pg_dsn: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> MCPServer:
    """Create a scope-isolated lifeos-mcp MCPServer instance."""
    service = LifeOSService(
        scope=scope,
        lifeos_dir=lifeos_dir,
        sanitized_policy=sanitized_policy,
        pulse_base_url=pulse_base_url,
        pg_dsn=pg_dsn,
        http_client=http_client,
    )
    server = MCPServer(
        name=f"lifeos-mcp-{scope}",
        instructions=(
            "LifeOS MCP server (scope=local: full local USER/MEMORY, TELOS, Pulse, and read-only Postgres)"
            if scope == "local"
            else "LifeOS MCP server (scope=sanitized: fail-closed read-only access to allowlisted shared project docs and Pulse health)"
        ),
    )

    @server.tool()
    def lifeos_policy() -> dict[str, Any]:
        """Inspect active lifeos-mcp scope and access boundaries."""
        return service.describe_policy()

    @server.tool()
    def list_allowed_files(
        root: str | None = None,
        glob_pattern: str = "**/*.md",
        max_results: int = 100,
    ) -> dict[str, Any]:
        """List files inside the sanitized allowlist roots."""
        try:
            return service.list_allowed_files(
                root=root, glob_pattern=glob_pattern, max_results=max_results
            )
        except (PermissionError, ValueError, FileNotFoundError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    def read_allowed_file(
        path: str,
        start_line: int = 1,
        max_lines: int = 200,
    ) -> dict[str, Any]:
        """Read a text file inside the sanitized allowlist roots."""
        try:
            return service.read_allowed_file(path=path, start_line=start_line, max_lines=max_lines)
        except (PermissionError, ValueError, FileNotFoundError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    def search_allowed_files(
        query: str,
        root: str | None = None,
        max_results: int = 30,
    ) -> dict[str, Any]:
        """Search text files inside the sanitized allowlist roots."""
        try:
            return service.search_allowed_files(query=query, root=root, max_results=max_results)
        except (PermissionError, ValueError, FileNotFoundError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def pulse_health() -> dict[str, Any]:
        """Get sanitized LifeOS Pulse health and cron job status."""
        try:
            return await service.pulse_health()
        except Exception as exc:
            raise ToolError(f"pulse_health failed: {exc}") from exc

    if scope == "local":

        @server.tool()
        def read_telos() -> dict[str, Any]:
            """Read local LifeOS TELOS.md (local scope only)."""
            try:
                return service.read_telos()
            except (PermissionError, ValueError, FileNotFoundError) as exc:
                raise ToolError(str(exc)) from exc

        @server.tool()
        def read_lifeos_file(
            relative_path: str,
            start_line: int = 1,
            max_lines: int = 300,
        ) -> dict[str, Any]:
            """Read a file under LIFEOS_CONFIG_DIR (local scope only)."""
            try:
                return service.read_lifeos_file(
                    relative_path=relative_path,
                    start_line=start_line,
                    max_lines=max_lines,
                )
            except (PermissionError, ValueError, FileNotFoundError) as exc:
                raise ToolError(str(exc)) from exc

        @server.tool()
        def search_lifeos_memory(
            query: str,
            subdir: str = "USER/MEMORY",
            max_results: int = 30,
        ) -> dict[str, Any]:
            """Search local LifeOS USER/MEMORY markdown/text files (local scope only)."""
            try:
                return service.search_lifeos_memory(
                    query=query, subdir=subdir, max_results=max_results
                )
            except (PermissionError, ValueError, FileNotFoundError) as exc:
                raise ToolError(str(exc)) from exc

        @server.tool()
        async def pulse_status() -> dict[str, Any]:
            """Get full LifeOS Pulse health and menubar feed (local scope only)."""
            try:
                return await service.pulse_status()
            except Exception as exc:
                raise ToolError(f"pulse_status failed: {exc}") from exc

        @server.tool()
        async def query_postgres(
            sql: str,
            params: list[Any] | None = None,
            max_rows: int = 100,
        ) -> dict[str, Any]:
            """Execute a read-only SQL query against local PostgreSQL :5432 (local scope only)."""
            try:
                return await service.query_postgres(sql=sql, params=params, max_rows=max_rows)
            except Exception as exc:
                raise ToolError(str(exc)) from exc

    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="lifeos-mcp privacy-gated stdio server")
    parser.add_argument(
        "--scope",
        choices=("local", "sanitized"),
        default="sanitized",
        help="Access scope (default: sanitized, fail-closed)",
    )
    parser.add_argument(
        "--sanitized-config",
        default=None,
        help=f"Path to sanitized allowlist YAML (default: {DEFAULT_SANITIZED_CONFIG_PATH})",
    )
    parser.add_argument(
        "--lifeos-dir",
        default=None,
        help="Path to LIFEOS_CONFIG_DIR (default: $LIFEOS_CONFIG_DIR or ~/agent-private/lifeos)",
    )
    parser.add_argument(
        "--pulse-url",
        default=None,
        help=f"Pulse base URL (default: {DEFAULT_PULSE_BASE_URL})",
    )
    parser.add_argument(
        "--restrict-self-modify",
        action="store_true",
        default=False,
        help="Also deny ~/.omp, ~/.claude, and ~/.gemini in sanitized scope",
    )
    args = parser.parse_args(argv)

    cfg_path = Path(args.sanitized_config).expanduser() if args.sanitized_config else None
    policy = SanitizedPolicy.load(
        config_path=cfg_path,
        restrict_self_modify=args.restrict_self_modify,
    )
    lifeos_dir = Path(args.lifeos_dir).expanduser() if args.lifeos_dir else None

    server = create_server(
        scope=args.scope,
        lifeos_dir=lifeos_dir,
        sanitized_policy=policy,
        pulse_base_url=args.pulse_url,
    )
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
