"""Unified cross-sandbox attachment store backed by $XDG_STATE_HOME/mypai/attachments and Postgres."""

from __future__ import annotations

import hashlib
import logging
import mimetypes
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.ids import PREFIX_ATTACHMENT, is_valid_entity_id, new_attachment_id
from mypai.rpc.process import iso_utc

log = logging.getLogger(__name__)

AttachmentOwnerKind = Literal["inform", "chat_turn", "inbound", "surface_card", "upload"]

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SHORT_TTL_OWNER_KINDS: frozenset[str] = frozenset({"inbound", "upload"})
_SAFE_INLINE_IMAGE_MIMES: frozenset[str] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "image/avif",
        "image/bmp",
        "image/tiff",
    }
)


def sanitize_attachment_filename(filename: str | None, mime_type: str) -> str:
    """Produce a safe single-segment filename with a fallback extension."""
    if filename:
        base = Path(filename).name
        clean = _SAFE_NAME_RE.sub("_", base).strip("._")
        if clean:
            return clean[:120]
    ext = mimetypes.guess_extension(mime_type.split(";")[0].strip()) or ".bin"
    return f"attachment{ext}"


def guess_mime_type(filename: str | None, explicit_mime: str | None = None) -> str:
    if explicit_mime and explicit_mime.strip():
        return explicit_mime.split(";")[0].strip().lower()
    if filename:
        guessed, _ = mimetypes.guess_type(filename)
        if guessed:
            return guessed.lower()
    return "application/octet-stream"


def is_inline_safe_mime(mime_type: str) -> bool:
    """Allow safe inline display for raster images, audio, and video (SVG forced as attachment)."""
    clean = mime_type.split(";")[0].strip().lower()
    if clean in _SAFE_INLINE_IMAGE_MIMES:
        return True
    return clean.startswith(("audio/", "video/"))


def validate_local_attachment_path(raw_path: str, *, config: GatewayConfig) -> Path:
    """Validate that a caller-supplied local attachment path is a regular file under allowed roots."""
    try:
        resolved = Path(raw_path).expanduser().resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"Attachment not found or unreadable: {raw_path}") from exc
    if not resolved.is_file():
        raise ValueError(f"Attachment is not a regular file: {raw_path}")
    allowed_roots = (
        (Path.home() / "agent-shared").resolve(),
        config.inbox_dir.expanduser().resolve(),
        config.syncthing.inbox_dir.expanduser().resolve(),
        config.attachments_dir.expanduser().resolve(),
    )
    if not any(resolved == root or root in resolved.parents for root in allowed_roots):
        raise ValueError(
            "Attachment path must reside under ~/agent-shared, gateway inbox_dir, "
            "syncthing inbox_dir, or gateway attachments_dir"
        )
    size = resolved.stat().st_size
    if size > config.max_attachment_bytes:
        raise ValueError(
            f"Attachment exceeds max_attachment_bytes ({size} > {config.max_attachment_bytes})"
        )
    return resolved


@dataclass(slots=True)
class AttachmentRecord:
    """Metadata row from ``principal_attachments``."""

    id: str
    owner_kind: str
    owner_id: str | None
    source_channel: str
    filename: str
    mime_type: str
    size_bytes: int
    sha256: str
    storage_path: str
    created_at: str | None = None
    expires_at: str | None = None
    consumed_at: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> AttachmentRecord:
        d = dict(row)
        for key in ("created_at", "expires_at", "consumed_at"):
            val = d.get(key)
            if isinstance(val, datetime):
                d[key] = iso_utc(val)
        return cls(
            id=str(d["id"]),
            owner_kind=str(d["owner_kind"]),
            owner_id=str(d["owner_id"]) if d.get("owner_id") is not None else None,
            source_channel=str(d["source_channel"]),
            filename=str(d["filename"]),
            mime_type=str(d["mime_type"]),
            size_bytes=int(d["size_bytes"]),
            sha256=str(d["sha256"]),
            storage_path=str(d["storage_path"]),
            created_at=d.get("created_at"),
            expires_at=d.get("expires_at"),
            consumed_at=d.get("consumed_at"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "owner_kind": self.owner_kind,
            "owner_id": self.owner_id,
            "source_channel": self.source_channel,
            "filename": self.filename,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "storage_path": self.storage_path,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "consumed_at": self.consumed_at,
            "is_image": self.mime_type in _SAFE_INLINE_IMAGE_MIMES,
            "inline": is_inline_safe_mime(self.mime_type),
        }


class AttachmentStore:
    """Stores gateway-owned attachments under ``attachments_dir`` with Postgres metadata."""

    def __init__(self, config: GatewayConfig, db: GatewayDatabase | None) -> None:
        self._cfg = config
        self._db = db

    @property
    def root_dir(self) -> Path:
        return self._cfg.attachments_dir.expanduser().resolve()

    def _default_ttl_seconds(self, owner_kind: str) -> int:
        if owner_kind in _SHORT_TTL_OWNER_KINDS:
            return self._cfg.attachment_ttl_seconds
        return self._cfg.attachment_retention_seconds

    def resolve_disk_path(self, storage_path: str) -> Path:
        """Resolve a relative ``storage_path`` strictly inside ``attachments_dir``."""
        root = self.root_dir
        candidate = (root / storage_path).resolve()
        if candidate != root and root not in candidate.parents:
            raise ValueError(f"Attachment storage_path escapes root: {storage_path!r}")
        return candidate

    def file_path(self, record: AttachmentRecord) -> Path:
        return self.resolve_disk_path(record.storage_path)

    def read_bytes(self, record: AttachmentRecord) -> bytes:
        return self.file_path(record).read_bytes()

    async def store_bytes(
        self,
        data: bytes,
        *,
        owner_kind: AttachmentOwnerKind,
        owner_id: str | None,
        source_channel: str,
        filename: str | None = None,
        mime_type: str | None = None,
        ttl_seconds: int | None = None,
    ) -> AttachmentRecord:
        size = len(data)
        if size > self._cfg.max_attachment_bytes:
            raise ValueError(
                f"Attachment exceeds max_attachment_bytes ({size} > {self._cfg.max_attachment_bytes})"
            )

        eff_mime = guess_mime_type(filename, mime_type)
        safe_name = sanitize_attachment_filename(filename, eff_mime)
        att_id = new_attachment_id()
        digest = hashlib.sha256(data).hexdigest()

        root = self.root_dir
        root.mkdir(parents=True, exist_ok=True)
        disk_path = self.resolve_disk_path(att_id)
        tmp_path = disk_path.with_suffix(".tmp")
        tmp_path.write_bytes(data)
        tmp_path.replace(disk_path)

        eff_ttl = self._default_ttl_seconds(owner_kind) if ttl_seconds is None else ttl_seconds
        if self._db is not None:
            row = await self._db.pool.fetchrow(
                """
                INSERT INTO principal_attachments
                    (id, owner_kind, owner_id, source_channel, filename, mime_type,
                     size_bytes, sha256, storage_path, expires_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9,
                        CASE WHEN $10::double precision IS NULL THEN NULL
                             ELSE now() + make_interval(secs => $10::double precision) END)
                RETURNING *
                """,
                att_id,
                owner_kind,
                owner_id,
                source_channel,
                safe_name,
                eff_mime,
                size,
                digest,
                att_id,
                float(eff_ttl) if eff_ttl is not None else None,
            )
            if row is not None:
                return AttachmentRecord.from_row(row)

        return AttachmentRecord(
            id=att_id,
            owner_kind=owner_kind,
            owner_id=owner_id,
            source_channel=source_channel,
            filename=safe_name,
            mime_type=eff_mime,
            size_bytes=size,
            sha256=digest,
            storage_path=att_id,
        )

    async def ingest_local_file(
        self,
        raw_path: str,
        *,
        owner_kind: AttachmentOwnerKind,
        owner_id: str | None,
        source_channel: str,
        mime_type: str | None = None,
        ttl_seconds: int | None = None,
    ) -> AttachmentRecord:
        resolved = validate_local_attachment_path(raw_path, config=self._cfg)
        data = resolved.read_bytes()
        return await self.store_bytes(
            data,
            owner_kind=owner_kind,
            owner_id=owner_id,
            source_channel=source_channel,
            filename=resolved.name,
            mime_type=mime_type,
            ttl_seconds=ttl_seconds,
        )

    async def resolve_attachments(
        self,
        refs: list[str],
        *,
        owner_kind: AttachmentOwnerKind,
        owner_id: str | None,
        source_channel: str,
    ) -> list[AttachmentRecord]:
        """Resolve a mix of existing ``AT-<uuidv7>`` IDs and sandbox-readable local paths."""
        out: list[AttachmentRecord] = []
        for raw in refs:
            ref = raw.strip()
            if not ref:
                continue
            if is_valid_entity_id(ref, prefix=PREFIX_ATTACHMENT):
                existing = await self.get(ref)
                if existing is None:
                    raise ValueError(f"Unknown attachment_id: {ref}")
                if owner_id is not None and (
                    existing.owner_id is None or existing.owner_kind == "upload"
                ):
                    await self.claim_attachment(
                        existing.id,
                        owner_kind=owner_kind,
                        owner_id=owner_id,
                    )
                    existing.owner_kind = owner_kind
                    existing.owner_id = owner_id
                out.append(existing)
            else:
                out.append(
                    await self.ingest_local_file(
                        ref,
                        owner_kind=owner_kind,
                        owner_id=owner_id,
                        source_channel=source_channel,
                    )
                )
        return out

    async def claim_attachment(
        self,
        attachment_id: str,
        *,
        owner_kind: AttachmentOwnerKind,
        owner_id: str,
    ) -> None:
        """Attach an uploaded attachment to a durable owner and extend its retention TTL."""
        if self._db is None:
            return
        ttl = self._default_ttl_seconds(owner_kind)
        await self._db.pool.execute(
            """
            UPDATE principal_attachments
            SET owner_kind = $2,
                owner_id = $3,
                consumed_at = now(),
                expires_at = now() + make_interval(secs => $4)
            WHERE id = $1
            """,
            attachment_id,
            owner_kind,
            owner_id,
            float(ttl),
        )

    async def get(self, attachment_id: str) -> AttachmentRecord | None:
        if self._db is None:
            return None
        row = await self._db.pool.fetchrow(
            """
            SELECT *
            FROM principal_attachments
            WHERE id = $1 AND (expires_at IS NULL OR expires_at > now())
            """,
            attachment_id,
        )
        return AttachmentRecord.from_row(row) if row is not None else None

    async def get_many(self, attachment_ids: list[str]) -> list[AttachmentRecord]:
        if self._db is None or not attachment_ids:
            return []
        rows = await self._db.pool.fetch(
            """
            SELECT *
            FROM principal_attachments
            WHERE id = ANY($1::text[]) AND (expires_at IS NULL OR expires_at > now())
            """,
            attachment_ids,
        )
        by_id = {str(r["id"]): AttachmentRecord.from_row(r) for r in rows}
        return [by_id[aid] for aid in attachment_ids if aid in by_id]

    async def list_by_owner(self, owner_kind: str, owner_id: str) -> list[AttachmentRecord]:
        if self._db is None:
            return []
        rows = await self._db.pool.fetch(
            """
            SELECT *
            FROM principal_attachments
            WHERE owner_kind = $1 AND owner_id = $2
              AND (expires_at IS NULL OR expires_at > now())
            ORDER BY created_at ASC
            """,
            owner_kind,
            owner_id,
        )
        return [AttachmentRecord.from_row(r) for r in rows]

    async def consume_unconsumed_inbound(self, source_channel: str) -> list[AttachmentRecord]:
        """Atomically claim unexpired, unconsumed inbound attachments for a channel."""
        if self._db is None:
            return []
        rows = await self._db.pool.fetch(
            """
            UPDATE principal_attachments
            SET consumed_at = now()
            WHERE owner_kind = 'inbound'
              AND source_channel = $1
              AND consumed_at IS NULL
              AND (expires_at IS NULL OR expires_at > now())
            RETURNING *
            """,
            source_channel,
        )
        return [AttachmentRecord.from_row(r) for r in rows]

    async def delete(self, attachment_id: str) -> bool:
        if self._db is None:
            return False
        row = await self._db.pool.fetchrow(
            "DELETE FROM principal_attachments WHERE id = $1 RETURNING storage_path",
            attachment_id,
        )
        if row is None:
            return False
        self._unlink_quietly(str(row["storage_path"]))
        return True

    async def delete_for_owner(self, owner_kind: str, owner_id: str) -> int:
        if self._db is None:
            return 0
        rows = await self._db.pool.fetch(
            """
            DELETE FROM principal_attachments
            WHERE owner_kind = $1 AND owner_id = $2
            RETURNING storage_path
            """,
            owner_kind,
            owner_id,
        )
        for row in rows:
            self._unlink_quietly(str(row["storage_path"]))
        return len(rows)

    async def prune_expired(self) -> int:
        if self._db is None:
            return 0
        rows = await self._db.pool.fetch(
            """
            DELETE FROM principal_attachments
            WHERE expires_at IS NOT NULL AND expires_at <= now()
            RETURNING storage_path
            """
        )
        for row in rows:
            self._unlink_quietly(str(row["storage_path"]))
        return len(rows)

    def _unlink_quietly(self, storage_path: str) -> None:
        try:
            self.resolve_disk_path(storage_path).unlink(missing_ok=True)
        except Exception:
            log.debug("Could not unlink attachment %s", storage_path, exc_info=True)
