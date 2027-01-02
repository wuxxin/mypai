"""Durable SQLite signal ingestion ledger (``signal-ingest-ledger.db``).

Owns ``$LIFEOS_CWD/USER/STATE/signal-ingest-ledger.db`` with strict ``0600`` file
permissions and SQLite WAL mode, tracking every observed, baselined, settled,
processed, retried, or safely pruned item across instant drop roots and scheduled
bulk/archive scans.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LEDGER_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS signal_ingest_ledger (
    path TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL DEFAULT '',
    root_kind TEXT NOT NULL,
    status TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    settled_at TEXT,
    processed_at TEXT,
    archive_path TEXT,
    disposition TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_signal_ingest_sha256_root
    ON signal_ingest_ledger (sha256, root_kind);

CREATE INDEX IF NOT EXISTS idx_signal_ingest_root_status
    ON signal_ingest_ledger (root_kind, status);

CREATE TABLE IF NOT EXISTS signal_ingest_roots (
    root_key TEXT PRIMARY KEY,
    root_kind TEXT NOT NULL,
    initial_scan_mode TEXT NOT NULL,
    baselined_at TEXT NOT NULL,
    item_count INTEGER NOT NULL DEFAULT 0
);
"""


def utc_now_iso(now: datetime | None = None) -> str:
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_sha256(path: Path, *, chunk_size: int = 65536) -> str:
    """Stream-compute SHA-256 hex digest of *path* without loading large files into RAM."""
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _canonical_path_key(path: str | Path) -> str:
    if isinstance(path, Path):
        try:
            return str(path.resolve())
        except OSError:
            return str(path)
    text = str(path).strip()
    if text.startswith("/") or text.startswith("~"):
        try:
            return str(Path(text).expanduser().resolve())
        except OSError:
            return text
    return text


def _enforce_private_perms(db_path: Path) -> None:
    for candidate in (
        db_path,
        Path(f"{db_path}-wal"),
        Path(f"{db_path}-shm"),
    ):
        if candidate.exists():
            try:
                os.chmod(candidate, 0o600)
            except OSError:
                pass


@dataclass(frozen=True)
class LedgerEntry:
    """Single row from ``signal_ingest_ledger``."""

    path: str
    sha256: str
    root_kind: str
    status: str
    first_seen_at: str
    settled_at: str | None = None
    processed_at: str | None = None
    archive_path: str | None = None
    disposition: str | None = None
    retry_count: int = 0
    meta_json: str = "{}"

    @property
    def meta(self) -> dict[str, Any]:
        try:
            loaded = json.loads(self.meta_json)
        except (TypeError, ValueError):
            return {}
        return loaded if isinstance(loaded, dict) else {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "sha256": self.sha256,
            "root_kind": self.root_kind,
            "status": self.status,
            "first_seen_at": self.first_seen_at,
            "settled_at": self.settled_at,
            "processed_at": self.processed_at,
            "archive_path": self.archive_path,
            "disposition": self.disposition,
            "retry_count": self.retry_count,
            "meta": self.meta,
        }


def _row_to_entry(row: sqlite3.Row) -> LedgerEntry:
    return LedgerEntry(
        path=str(row["path"]),
        sha256=str(row["sha256"] or ""),
        root_kind=str(row["root_kind"]),
        status=str(row["status"]),
        first_seen_at=str(row["first_seen_at"]),
        settled_at=row["settled_at"],
        processed_at=row["processed_at"],
        archive_path=row["archive_path"],
        disposition=row["disposition"],
        retry_count=int(row["retry_count"] or 0),
        meta_json=str(row["meta_json"] or "{}"),
    )


class SignalIngestLedger:
    """WAL-mode ``0600`` SQLite ledger for personal signal ingestion."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path).expanduser()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self._db_path.parent, 0o700)
        except OSError:
            pass
        self._conn = sqlite3.connect(str(self._db_path), timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._conn.executescript(LEDGER_SCHEMA_SQL)
        self._conn.commit()
        _enforce_private_perms(self._db_path)

    @property
    def db_path(self) -> Path:
        return self._db_path

    def close(self) -> None:
        self._conn.close()
        _enforce_private_perms(self._db_path)

    def __enter__(self) -> SignalIngestLedger:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def journal_mode(self) -> str:
        row = self._conn.execute("PRAGMA journal_mode;").fetchone()
        return str(row[0]).lower() if row else ""

    def get(self, path: str | Path) -> LedgerEntry | None:
        key = _canonical_path_key(path)
        row = self._conn.execute(
            "SELECT * FROM signal_ingest_ledger WHERE path = ?",
            (key,),
        ).fetchone()
        return _row_to_entry(row) if row is not None else None

    def find_by_sha256(
        self,
        sha256: str,
        *,
        root_kind: str | None = None,
        statuses: Sequence[str] | None = None,
    ) -> list[LedgerEntry]:
        if not sha256:
            return []
        clauses = ["sha256 = ?"]
        params: list[Any] = [sha256]
        if root_kind:
            clauses.append("root_kind = ?")
            params.append(root_kind)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        sql = f"SELECT * FROM signal_ingest_ledger WHERE {' AND '.join(clauses)} ORDER BY first_seen_at ASC"
        rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_entry(r) for r in rows]

    def _merge_meta(
        self,
        existing: LedgerEntry | None,
        updates: Mapping[str, Any] | None,
    ) -> str:
        merged = existing.meta if existing is not None else {}
        if updates:
            merged.update(updates)
        return json.dumps(merged, sort_keys=True, ensure_ascii=False)

    def upsert_seen(
        self,
        path: str | Path,
        root_kind: str,
        *,
        mtime_ns: int,
        size_bytes: int,
        now: datetime | None = None,
        meta: Mapping[str, Any] | None = None,
        reset_first_seen: bool = False,
    ) -> LedgerEntry:
        key = _canonical_path_key(path)
        existing = self.get(key)
        ts = utc_now_iso(now)
        merged_meta = self._merge_meta(
            existing,
            {
                "mtime_ns": int(mtime_ns),
                "size_bytes": int(size_bytes),
                **(dict(meta) if meta else {}),
            },
        )
        if existing is None:
            self._conn.execute(
                """
                INSERT INTO signal_ingest_ledger (
                    path, sha256, root_kind, status, first_seen_at, meta_json
                ) VALUES (?, '', ?, 'seen', ?, ?)
                """,
                (key, root_kind, ts, merged_meta),
            )
        else:
            first_seen = ts if reset_first_seen else existing.first_seen_at
            new_status = "seen" if reset_first_seen else existing.status
            self._conn.execute(
                """
                UPDATE signal_ingest_ledger
                SET root_kind = ?, status = ?, first_seen_at = ?, meta_json = ?
                WHERE path = ?
                """,
                (root_kind, new_status, first_seen, merged_meta, key),
            )
        self._conn.commit()
        entry = self.get(key)
        assert entry is not None
        return entry

    def mark_settled(
        self,
        path: str | Path,
        root_kind: str,
        *,
        sha256: str,
        mtime_ns: int | None = None,
        size_bytes: int | None = None,
        now: datetime | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> LedgerEntry:
        key = _canonical_path_key(path)
        existing = self.get(key)
        ts = utc_now_iso(now)
        extra: dict[str, Any] = dict(meta) if meta else {}
        if mtime_ns is not None:
            extra["mtime_ns"] = int(mtime_ns)
        if size_bytes is not None:
            extra["size_bytes"] = int(size_bytes)
        merged_meta = self._merge_meta(existing, extra)
        if existing is None:
            self._conn.execute(
                """
                INSERT INTO signal_ingest_ledger (
                    path, sha256, root_kind, status, first_seen_at, settled_at, meta_json
                ) VALUES (?, ?, ?, 'settled', ?, ?, ?)
                """,
                (key, sha256, root_kind, ts, ts, merged_meta),
            )
        else:
            self._conn.execute(
                """
                UPDATE signal_ingest_ledger
                SET sha256 = ?, root_kind = ?, status = 'settled', settled_at = ?, meta_json = ?
                WHERE path = ?
                """,
                (sha256, root_kind, ts, merged_meta, key),
            )
        self._conn.commit()
        entry = self.get(key)
        assert entry is not None
        return entry

    def mark_baseline(
        self,
        path: str | Path,
        root_kind: str,
        *,
        sha256: str,
        mtime_ns: int,
        size_bytes: int,
        now: datetime | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> LedgerEntry:
        key = _canonical_path_key(path)
        existing = self.get(key)
        ts = utc_now_iso(now)
        extra: dict[str, Any] = {
            "mtime_ns": int(mtime_ns),
            "size_bytes": int(size_bytes),
            "baseline_only": True,
            **(dict(meta) if meta else {}),
        }
        merged_meta = self._merge_meta(existing, extra)
        if existing is None:
            self._conn.execute(
                """
                INSERT INTO signal_ingest_ledger (
                    path, sha256, root_kind, status, first_seen_at, settled_at, disposition, meta_json
                ) VALUES (?, ?, ?, 'baseline', ?, ?, 'baseline_only', ?)
                """,
                (key, sha256, root_kind, ts, ts, merged_meta),
            )
        else:
            self._conn.execute(
                """
                UPDATE signal_ingest_ledger
                SET sha256 = ?, root_kind = ?, status = 'baseline',
                    settled_at = COALESCE(settled_at, ?), disposition = 'baseline_only',
                    meta_json = ?
                WHERE path = ?
                """,
                (sha256, root_kind, ts, merged_meta, key),
            )
        self._conn.commit()
        entry = self.get(key)
        assert entry is not None
        return entry

    def mark_processed(
        self,
        path: str | Path,
        root_kind: str,
        *,
        sha256: str | None = None,
        archive_path: str | Path | None = None,
        disposition: str | None = None,
        status: str = "processed",
        now: datetime | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> LedgerEntry:
        key = _canonical_path_key(path)
        existing = self.get(key)
        ts = utc_now_iso(now)
        eff_sha = sha256 if sha256 is not None else (existing.sha256 if existing else "")
        eff_archive = (
            _canonical_path_key(archive_path)
            if archive_path is not None
            else (existing.archive_path if existing else None)
        )
        eff_disp = (
            disposition if disposition is not None else (existing.disposition if existing else None)
        )
        merged_meta = self._merge_meta(existing, meta)
        if existing is None:
            self._conn.execute(
                """
                INSERT INTO signal_ingest_ledger (
                    path, sha256, root_kind, status, first_seen_at, settled_at,
                    processed_at, archive_path, disposition, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (key, eff_sha, root_kind, status, ts, ts, ts, eff_archive, eff_disp, merged_meta),
            )
        else:
            self._conn.execute(
                """
                UPDATE signal_ingest_ledger
                SET sha256 = ?, root_kind = ?, status = ?,
                    settled_at = COALESCE(settled_at, ?),
                    processed_at = ?,
                    archive_path = ?,
                    disposition = ?,
                    meta_json = ?
                WHERE path = ?
                """,
                (eff_sha, root_kind, status, ts, ts, eff_archive, eff_disp, merged_meta, key),
            )
        self._conn.commit()
        entry = self.get(key)
        assert entry is not None
        return entry

    def mark_retry(
        self,
        path: str | Path,
        root_kind: str,
        *,
        error: str,
        sha256: str | None = None,
        disposition: str = "retry",
        now: datetime | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> LedgerEntry:
        key = _canonical_path_key(path)
        existing = self.get(key)
        ts = utc_now_iso(now)
        eff_sha = sha256 if sha256 is not None else (existing.sha256 if existing else "")
        retry_count = (existing.retry_count if existing else 0) + 1
        extra = {"last_error": error[:500], "last_retry_at": ts, **(dict(meta) if meta else {})}
        merged_meta = self._merge_meta(existing, extra)
        if existing is None:
            self._conn.execute(
                """
                INSERT INTO signal_ingest_ledger (
                    path, sha256, root_kind, status, first_seen_at, settled_at,
                    disposition, retry_count, meta_json
                ) VALUES (?, ?, ?, 'retry', ?, ?, ?, ?, ?)
                """,
                (key, eff_sha, root_kind, ts, ts, disposition, retry_count, merged_meta),
            )
        else:
            self._conn.execute(
                """
                UPDATE signal_ingest_ledger
                SET sha256 = ?, root_kind = ?, status = 'retry',
                    disposition = ?, retry_count = ?, meta_json = ?
                WHERE path = ?
                """,
                (eff_sha, root_kind, disposition, retry_count, merged_meta, key),
            )
        self._conn.commit()
        entry = self.get(key)
        assert entry is not None
        return entry

    def mark_deleted(
        self,
        path: str | Path,
        *,
        disposition: str,
        now: datetime | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> LedgerEntry | None:
        key = _canonical_path_key(path)
        existing = self.get(key)
        if existing is None:
            return None
        ts = utc_now_iso(now)
        extra = {"deleted_at": ts, **(dict(meta) if meta else {})}
        merged_meta = self._merge_meta(existing, extra)
        self._conn.execute(
            """
            UPDATE signal_ingest_ledger
            SET status = 'deleted', disposition = ?, processed_at = ?, meta_json = ?
            WHERE path = ?
            """,
            (disposition, ts, merged_meta, key),
        )
        self._conn.commit()
        return self.get(key)

    def is_root_baselined(self, root_key: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM signal_ingest_roots WHERE root_key = ?",
            (root_key,),
        ).fetchone()
        return row is not None

    def get_root_state(self, root_key: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM signal_ingest_roots WHERE root_key = ?",
            (root_key,),
        ).fetchone()
        return dict(row) if row is not None else None

    def mark_root_baselined(
        self,
        root_key: str,
        root_kind: str,
        mode: str,
        item_count: int,
        *,
        now: datetime | None = None,
    ) -> None:
        ts = utc_now_iso(now)
        self._conn.execute(
            """
            INSERT INTO signal_ingest_roots (
                root_key, root_kind, initial_scan_mode, baselined_at, item_count
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(root_key) DO UPDATE SET
                initial_scan_mode = excluded.initial_scan_mode,
                baselined_at = excluded.baselined_at,
                item_count = excluded.item_count
            """,
            (root_key, root_kind, mode, ts, int(item_count)),
        )
        self._conn.commit()

    def list_entries(
        self,
        *,
        root_kind: str | None = None,
        status: str | None = None,
        disposition: str | None = None,
        limit: int = 100,
    ) -> list[LedgerEntry]:
        clauses: list[str] = []
        params: list[Any] = []
        if root_kind:
            clauses.append("root_kind = ?")
            params.append(root_kind)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if disposition:
            clauses.append("disposition = ?")
            params.append(disposition)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM signal_ingest_ledger {where} ORDER BY first_seen_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_entry(r) for r in rows]

    def summary(self) -> dict[str, Any]:
        counts_rows = self._conn.execute(
            """
            SELECT root_kind, status, COUNT(*) AS cnt
            FROM signal_ingest_ledger
            GROUP BY root_kind, status
            ORDER BY root_kind, status
            """
        ).fetchall()
        by_root: dict[str, dict[str, int]] = {}
        by_status: dict[str, int] = {}
        total = 0
        for row in counts_rows:
            rk = str(row["root_kind"])
            st = str(row["status"])
            cnt = int(row["cnt"])
            by_root.setdefault(rk, {})[st] = cnt
            by_status[st] = by_status.get(st, 0) + cnt
            total += cnt

        root_rows = self._conn.execute(
            "SELECT * FROM signal_ingest_roots ORDER BY root_key ASC"
        ).fetchall()
        return {
            "db_path": str(self._db_path),
            "journal_mode": self.journal_mode(),
            "total_entries": total,
            "by_status": by_status,
            "by_root": by_root,
            "baselined_roots": [dict(r) for r in root_rows],
        }


__all__ = [
    "LEDGER_SCHEMA_SQL",
    "LedgerEntry",
    "SignalIngestLedger",
    "compute_sha256",
    "parse_iso_utc",
    "utc_now_iso",
]
