"""Hermetic unit & contract tests for Milestone 23 Wave 2 Track C:
Settle-Down & Anti-Spam Batched Personal Signal Ingestion, Unified Learning, CLI & Workflows.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from mypai.cli import mypai_cli
from mypai.gateway.channels.base import InboundEvent
from mypai.gateway.config import GatewayConfig
from mypai.ingest.adapters import (
    parse_subtitle_text,
    sync_github_stars,
    sync_youtube_tracks,
)
from mypai.ingest.learning import (
    consolidate_learning,
    load_local_additions_text,
    should_load_local_additions,
)
from mypai.ingest.ledger import SignalIngestLedger, compute_sha256
from mypai.ingest.pipelines import (
    ScreenshotClassification,
    baseline_configured_roots,
    parse_bodyscale_and_welltrack_file,
    parse_screenshot_classification,
    prune_expired_junk_screenshots,
    prune_verified_camera_copies,
    scan_personal_signals,
)
from mypai.ingest.storage import StorageConfigError, load_storage_config
from mypai.ingest.watcher import InstantDropWatcher, WatchedRoot

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_executable(path: Path, script: str) -> Path:
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


def _set_mtime(path: Path, dt: datetime) -> None:
    ts = dt.timestamp()
    os.utime(path, (ts, ts))


# 1. Retired syncthing.py & Zero Parallel Watchers


def test_retired_syncthing_module_deleted_and_no_librewolf_access() -> None:
    retired = REPO_ROOT / "src" / "mypai" / "gateway" / "channels" / "syncthing.py"
    assert not retired.exists(), "Legacy gateway/channels/syncthing.py must be deleted"
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("mypai.gateway.channels.syncthing")

    ingest_dir = REPO_ROOT / "src" / "mypai" / "ingest"
    for py_file in ingest_dir.glob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        assert ".librewolf" not in text or "does NOT access" in text


def test_instant_drop_watcher_rejects_bulk_roots(tmp_path: Path) -> None:
    cfg = GatewayConfig(token_admin="tok")

    async def _noop(_ev: InboundEvent) -> None:
        return None

    for forbidden_kind in ("bibliothek", "device_camera", "device_documents", "screenshots"):
        with pytest.raises(ValueError, match="instant drop roots"):
            InstantDropWatcher(
                cfg,
                None,
                _noop,
                watch_roots=[WatchedRoot(path=tmp_path, root_kind=forbidden_kind)],
            )


# 2. Declarative Storage Config & 0600 WAL SQLite Ledger


def test_storage_config_strict_loading_and_validation(tmp_path: Path) -> None:
    lifeos = tmp_path / "lifeos"
    # Missing storage.yml -> explicitly unconfigured with zero hidden hardcoded roots
    unconfigured = load_storage_config(lifeos_cwd=lifeos)
    assert unconfigured.configured is False
    assert unconfigured.screenshots_dir is None
    assert unconfigured.bibliothek_dirs == []
    assert unconfigured.device_camera_globs == []
    assert unconfigured.initial_scan == "baseline_only"
    assert unconfigured.camera_prune_days == 180

    # Valid YAML
    cfg_file = lifeos / "USER" / "CONFIG" / "storage.yml"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(
        yaml.safe_dump(
            {
                "screenshots_dir": str(tmp_path / "shots"),
                "bibliothek_dirs": [str(tmp_path / "doc"), str(tmp_path / "dl")],
                "private_pics_archive": str(tmp_path / "pics_archive"),
                "public_fun_pics_dir": str(tmp_path / "public_fun"),
                "device_camera_globs": [str(tmp_path / "device/*/camera")],
                "device_documents_globs": [str(tmp_path / "device/*/documents")],
                "device_audionotes_globs": [str(tmp_path / "device/*/audionotes")],
                "bodyscale_globs": [str(tmp_path / "device/inbox/bodyscale*")],
                "settle_seconds": 3.5,
                "batch_size": 15,
                "initial_scan": "gradual_backfill",
                "screenshot_junk_ttl_days": 7,
                "camera_prune_days": 180,
            }
        ),
        encoding="utf-8",
    )
    loaded = load_storage_config(lifeos_cwd=lifeos)
    assert loaded.configured is True
    assert loaded.screenshots_dir == tmp_path / "shots"
    assert len(loaded.bibliothek_dirs) == 2
    assert loaded.settle_seconds == 3.5
    assert loaded.batch_size == 15
    assert loaded.initial_scan == "gradual_backfill"
    assert loaded.screenshot_junk_ttl_days == 7
    assert loaded.camera_prune_days == 180

    # Invalid initial_scan fails validation cleanly
    cfg_file.write_text("initial_scan: nuke_everything\n", encoding="utf-8")
    with pytest.raises(StorageConfigError):
        load_storage_config(lifeos_cwd=lifeos)


def test_ledger_0600_wal_and_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "signal-ingest-ledger.db"
    with SignalIngestLedger(db_path) as ledger:
        assert ledger.journal_mode() == "wal"
        mode = stat.S_IMODE(db_path.stat().st_mode)
        assert mode == 0o600

        target = tmp_path / "sample.txt"
        target.write_text("hello", encoding="utf-8")
        st = target.stat()
        sha = compute_sha256(target)

        seen = ledger.upsert_seen(
            target, "bibliothek", mtime_ns=st.st_mtime_ns, size_bytes=st.st_size
        )
        assert seen.status == "seen"

        settled = ledger.mark_settled(target, "bibliothek", sha256=sha)
        assert settled.status == "settled"
        assert settled.settled_at is not None

        retried = ledger.mark_retry(target, "bibliothek", error="transient error", sha256=sha)
        assert retried.status == "retry"
        assert retried.retry_count == 1

        processed = ledger.mark_processed(
            target,
            "bibliothek",
            sha256=sha,
            archive_path=tmp_path / "idx.json",
            disposition="indexed",
        )
        assert processed.status == "processed"
        assert processed.processed_at is not None
        assert processed.archive_path == str((tmp_path / "idx.json").resolve())
        assert processed.disposition == "indexed"
        assert len(ledger.find_by_sha256(sha, root_kind="bibliothek")) == 1


# 3. InstantDropWatcher: Settle-Down + channel_hint="device_audionotes" + Batch Digest


@pytest.mark.asyncio
async def test_instant_drop_watcher_settle_debounce_and_audionotes_channel_hint(
    tmp_path: Path,
) -> None:
    audionotes = tmp_path / "device" / "dot" / "audionotes"
    audionotes.mkdir(parents=True)
    inbox = tmp_path / "device" / "inbox"
    inbox.mkdir(parents=True)

    # Pre-existing file on startup -> baseline only (no notification / dispatch)
    existing = audionotes / "old_note.ogg"
    existing.write_bytes(b"OggS-old")

    # Test W2-D AudioIntentRouter.process_audio_file(..., channel_hint=...) direct call
    received_calls: list[tuple[Path, str | None, dict[str, Any] | None]] = []

    class _W2DVoiceNoteRouter:
        async def process_audio_file(
            self,
            audio_path: Path,
            *,
            channel_hint: str | None = None,
            metadata: dict[str, Any] | None = None,
        ) -> Any:
            received_calls.append((audio_path, channel_hint, metadata))
            return type("Res", (), {"route": "note"})()

    digests: list[str] = []

    async def _on_digest(text: str) -> None:
        digests.append(text)

    cfg = GatewayConfig(token_admin="tok")
    cfg.syncthing.inbox_dir = inbox
    cfg.syncthing.storm_threshold_files = 10

    ledger = SignalIngestLedger(tmp_path / "ledger.db")
    try:
        watcher = InstantDropWatcher(
            cfg,
            None,
            lambda _ev: asyncio.sleep(0),
            voice_notes=_W2DVoiceNoteRouter(),
            ledger=ledger,
            watch_roots=[
                WatchedRoot(path=audionotes, root_kind="device_audionotes"),
                WatchedRoot(path=inbox, root_kind="device_inbox"),
            ],
            on_batch_digest=_on_digest,
            settle_seconds=0.05,
        )
        assert watcher.snapshot_watermark() == 1
        existing_entry = ledger.get(existing)
        assert existing_entry is not None
        assert existing_entry.status == "baseline"

        # Ignored temp files must never enqueue
        tmp_drop = audionotes / ".syncthing.voice.ogg.tmp"
        part_drop = audionotes / "voice.ogg.part"
        tmp_drop.write_bytes(b"part")
        part_drop.write_bytes(b"part")
        watcher.enqueue_paths([tmp_drop, part_drop])
        assert watcher._pending_paths == set()

        # Active growing file: mutating size before settle holds it back!
        live_audio = audionotes / "memo1.ogg"
        live_audio.write_bytes(b"chunk1")
        watcher.enqueue_paths([live_audio])
        # Mutate file immediately before flush
        live_audio.write_bytes(b"chunk1-plus-chunk2")
        res1 = await watcher.flush_pending()
        assert res1["audionotes"] == 0
        assert res1["rescheduled"] == 1
        assert received_calls == []

        # Wait settle_seconds without further mutations -> rescheduled timer routes cleanly
        for _ in range(30):
            if len(received_calls) >= 1:
                break
            await asyncio.sleep(0.01)
        assert len(received_calls) == 1
        rec_path, hint, rec_meta = received_calls[0]
        assert rec_path == live_audio.resolve()
        assert hint == "device_audionotes"
        assert rec_meta is not None and rec_meta["channel_hint"] == "device_audionotes"
        assert len(digests) == 1
        assert "device_audionotes" in digests[0]

        entry = ledger.get(live_audio)
        assert entry is not None and entry.status == "processed"
        assert entry.disposition == "audionote:note"

        # Also verify W2-D AudioIntentRouter.process_audio_file(..., channel_hint=...) seam
        paf_calls: list[tuple[Path, str | None]] = []

        class _W2DAudioIntentRouter:
            async def process_audio_file(
                self,
                audio_path: Path,
                *,
                channel_hint: str | None = None,
                metadata: dict[str, Any] | None = None,
            ) -> Any:
                paf_calls.append((audio_path, channel_hint))
                return type("Res", (), {"route": "biofeedback"})()

        watcher._voice_notes = _W2DAudioIntentRouter()
        live_audio2 = audionotes / "memo2.ogg"
        live_audio2.write_bytes(b"OggS-memo2")
        watcher.enqueue_paths([live_audio2])
        for _ in range(30):
            if len(paf_calls) >= 1:
                break
            await asyncio.sleep(0.01)
        assert paf_calls == [(live_audio2.resolve(), "device_audionotes")]
        await watcher.stop()
    finally:
        ledger.close()


# 4. Baseline-Only Safety, Settle-Down & Anti-Spam Batching in Scheduled Scan


@pytest.mark.asyncio
async def test_scan_baseline_only_safety_and_anti_spam_batching(tmp_path: Path) -> None:
    lifeos = tmp_path / "lifeos"
    bib = tmp_path / "bibliothek"
    bib.mkdir()
    now = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)

    # Pre-existing legacy files before first scan
    for i in range(5):
        p = bib / f"legacy_{i}.txt"
        p.write_text(f"legacy doc {i}", encoding="utf-8")
        _set_mtime(p, now - timedelta(days=30))

    cfg_file = lifeos / "USER" / "CONFIG" / "storage.yml"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(
        yaml.safe_dump(
            {
                "bibliothek_dirs": [str(bib)],
                "settle_seconds": 5.0,
                "batch_size": 3,
                "initial_scan": "baseline_only",
            }
        ),
        encoding="utf-8",
    )
    storage = load_storage_config(lifeos_cwd=lifeos)

    informs_posted: list[dict[str, Any]] = []

    def gw_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/informs":
            informs_posted.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json={"inform_id": "IN-1"})
        return httpx.Response(404)

    extracted_paths: list[str] = []

    async def fake_extract(path: Path) -> dict[str, Any]:
        extracted_paths.append(path.name)
        return {
            "text": path.read_text(encoding="utf-8"),
            "mime_type": "text/plain",
            "tables_count": 0,
        }

    with (
        SignalIngestLedger(storage.effective_ledger_path()) as ledger,
        httpx.Client(transport=httpx.MockTransport(gw_handler)) as gw_client,
    ):
        # Scan 1: baseline_only records all 5 legacy files with ZERO notifications & ZERO extracts
        rep1 = await scan_personal_signals(
            storage,
            ledger,
            notify=True,
            now=now,
            gateway_token="tok",
            gateway_client=gw_client,
            doc_extractor=fake_extract,
        )
        assert len(rep1.roots_baselined) == 1
        assert rep1.counts_by_root["bibliothek"]["baselined"] == 5
        assert rep1.batch_digest == ""
        assert rep1.notified is False
        assert extracted_paths == []
        assert informs_posted == []

        # Drop 1 brand-new file still within settle window (age = 1s < 5s) + 5 settled files
        too_fresh = bib / "writing.txt"
        too_fresh.write_text("still writing", encoding="utf-8")
        _set_mtime(too_fresh, now - timedelta(seconds=1))

        for i in range(5):
            f = bib / f"new_{i}.txt"
            f.write_text(f"unique content {i}", encoding="utf-8")
            _set_mtime(f, now - timedelta(seconds=30))

        # Also add a duplicate of new_0.txt with identical content
        dup = bib / "new_0_copy.txt"
        dup.write_text("unique content 0", encoding="utf-8")
        _set_mtime(dup, now - timedelta(seconds=30))

        # Scan 2: batch_size=3 processes strictly 3 settled files, holds too_fresh as settling,
        # defers remaining 3, and emits AT MOST ONE concise batch digest!
        rep2 = await scan_personal_signals(
            storage,
            ledger,
            notify=True,
            now=now,
            gateway_token="tok",
            gateway_client=gw_client,
            doc_extractor=fake_extract,
        )
        assert rep2.counts_by_root["bibliothek"]["settling"] == 1
        assert rep2.deferred_count == 3
        assert len(informs_posted) == 1
        assert "deferred to next batch" in informs_posted[0]["body"]
        # Bibliothek source files are NEVER auto-deleted
        assert all((bib / f"new_{i}.txt").is_file() for i in range(5))

        # Scan 3 (after settle_seconds passes): processes next block of 3 (1 remains deferred)
        rep3 = await scan_personal_signals(
            storage,
            ledger,
            notify=False,
            now=now + timedelta(seconds=20),
            gateway_token="tok",
            gateway_client=gw_client,
            doc_extractor=fake_extract,
        )
        assert rep3.deferred_count == 1

        # Scan 4: drains the final deferred item
        rep4 = await scan_personal_signals(
            storage,
            ledger,
            notify=False,
            now=now + timedelta(seconds=25),
            gateway_token="tok",
            gateway_client=gw_client,
            doc_extractor=fake_extract,
        )
        assert rep4.deferred_count == 0
        dup_entry = ledger.get(dup)
        assert dup_entry is not None
        assert dup_entry.status == "skipped"
        assert dup_entry.disposition == "duplicate_skipped"


# 5. Phone Camera Archive + Verified 180-Day Cleanup Invariant


@pytest.mark.asyncio
async def test_camera_archive_and_verified_180d_prune_safety(tmp_path: Path) -> None:
    lifeos = tmp_path / "lifeos"
    cam = tmp_path / "device" / "dot" / "camera"
    cam.mkdir(parents=True)
    archive = tmp_path / "private" / "media" / "pics"
    archive.mkdir(parents=True)

    now = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)
    # 1) Pre-existing baseline photo (>200d old): MUST NEVER be auto-pruned!
    baseline_photo = cam / "IMG_baseline_old.jpg"
    baseline_photo.write_bytes(b"jpeg-baseline-data")
    _set_mtime(baseline_photo, now - timedelta(days=240))

    cfg_file = lifeos / "USER" / "CONFIG" / "storage.yml"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(
        yaml.safe_dump(
            {
                "private_pics_archive": str(archive),
                "device_camera_globs": [str(tmp_path / "device/*/camera")],
                "settle_seconds": 2.0,
                "initial_scan": "baseline_only",
                "camera_prune_days": 180,
            }
        ),
        encoding="utf-8",
    )
    storage = load_storage_config(lifeos_cwd=lifeos)

    with SignalIngestLedger(storage.effective_ledger_path()) as ledger:
        # Initial baseline
        await scan_personal_signals(storage, ledger, now=now)
        assert baseline_photo.is_file()

        # Add 3 post-baseline photos:
        # a) old_verified (>180d) -> archived & verified -> eligible for prune
        # b) old_corrupt_archive (>180d) -> archive copy tampered -> MUST NOT prune
        # c) recent_verified (30d <= 180d) -> MUST NOT prune
        old_verified = cam / "IMG_old_ok.jpg"
        old_verified.write_bytes(b"jpeg-old-verified-123")
        _set_mtime(old_verified, now - timedelta(days=200))

        old_tampered = cam / "IMG_old_tampered.jpg"
        old_tampered.write_bytes(b"jpeg-old-tampered-456")
        _set_mtime(old_tampered, now - timedelta(days=200))

        recent_photo = cam / "IMG_recent.jpg"
        recent_photo.write_bytes(b"jpeg-recent-789")
        _set_mtime(recent_photo, now - timedelta(days=30))

        # Archive without prune first
        rep = await scan_personal_signals(storage, ledger, prune_camera=False, now=now)
        assert rep.counts_by_root["device_camera"]["processed"] == 3
        assert old_verified.is_file()

        # Corrupt archive copy of old_tampered to prove SHA-256 verification blocks deletion
        tampered_entry = ledger.get(old_tampered)
        assert tampered_entry is not None and tampered_entry.archive_path is not None
        Path(tampered_entry.archive_path).write_bytes(b"CORRUPTED!")

        # Run verified 180d prune
        pruned = prune_verified_camera_copies(storage, ledger, now=now)
        assert pruned == [str(old_verified.resolve())]
        assert not old_verified.exists()
        assert old_tampered.is_file()
        assert recent_photo.is_file()
        assert baseline_photo.is_file()

        verified_entry = ledger.get(old_verified)
        assert verified_entry is not None
        assert verified_entry.status == "deleted"
        assert verified_entry.disposition == "pruned_verified_180d"
        assert Path(verified_entry.archive_path or "").is_file()


# 6. Screenshots Vision Dispositions + Grace TTL + Phone Documents


@pytest.mark.asyncio
async def test_screenshots_dispositions_pii_downgrade_and_grace_ttl(tmp_path: Path) -> None:
    lifeos = tmp_path / "lifeos"
    shots = tmp_path / "screenshots"
    shots.mkdir()
    public_fun = tmp_path / "public_fun"
    public_fun.mkdir()
    docs = tmp_path / "device" / "dot" / "documents"
    docs.mkdir(parents=True)

    now = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)
    cfg_file = lifeos / "USER" / "CONFIG" / "storage.yml"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(
        yaml.safe_dump(
            {
                "screenshots_dir": str(shots),
                "public_fun_pics_dir": str(public_fun),
                "device_documents_globs": [str(tmp_path / "device/*/documents")],
                "settle_seconds": 1.0,
                "initial_scan": "baseline_only",
                "screenshot_junk_ttl_days": 7,
            }
        ),
        encoding="utf-8",
    )
    storage = load_storage_config(lifeos_cwd=lifeos)

    # Verify fail-closed JSON parser & PII downgrade from public_fun -> keep_archive
    assert parse_screenshot_classification("not json").disposition == "retry"
    pii_downgraded = parse_screenshot_classification(
        json.dumps(
            {
                "disposition": "public_fun",
                "title": "Chat meme with email",
                "tags": ["meme"],
                "category": "meme",
                "reason": "Funny but shows personal email",
                "contains_pii": True,
            }
        )
    )
    assert pii_downgraded.disposition == "keep_archive"

    with SignalIngestLedger(storage.effective_ledger_path()) as ledger:
        # Baseline empty dirs first
        baseline_configured_roots(storage, ledger, mode="baseline_only", now=now)

        s_archive = shots / "receipt.png"
        s_fun = shots / "cat_meme.png"
        s_active = shots / "todo_board.png"
        s_retry = shots / "blurry.png"
        s_junk = shots / "blank_capture.png"
        for p in (s_archive, s_fun, s_active, s_retry, s_junk):
            p.write_bytes(f"img-{p.name}".encode())
            _set_mtime(p, now - timedelta(seconds=30))

        scan_doc = docs / "letter_scan.jpg"
        scan_doc.write_bytes(b"fake-jpg-doc")
        _set_mtime(scan_doc, now - timedelta(seconds=30))

        mapping = {
            "receipt.png": ScreenshotClassification(
                "keep_archive",
                "Train Receipt",
                ("travel", "receipt"),
                "receipt",
                "Tax receipt",
                True,
            ),
            "cat_meme.png": ScreenshotClassification(
                "public_fun", "Cat Meme", ("funny", "cat"), "meme", "Clean meme", False
            ),
            "todo_board.png": ScreenshotClassification(
                "keep_active", "Active Spec", ("work",), "ui", "In progress", False
            ),
            "blurry.png": ScreenshotClassification(
                "retry", "Blurry", (), "other", "Retry later", True
            ),
            "blank_capture.png": ScreenshotClassification(
                "ephemeral_junk", "Accidental Blank", ("junk",), "junk", "Empty screen", False
            ),
        }

        async def fake_shot_cls(path: Path) -> ScreenshotClassification:
            return mapping[path.name]

        async def fake_doc_vision(path: Path) -> dict[str, Any]:
            return {"title": "Scanned Letter", "summary": "Short summary", "text": "Full OCR text"}

        rep = await scan_personal_signals(
            storage,
            ledger,
            now=now,
            screenshot_classifier=fake_shot_cls,
            doc_vision_extractor=fake_doc_vision,
        )
        assert rep.counts_by_root["screenshots"]["processed"] == 4
        assert rep.counts_by_root["screenshots"]["retry"] == 1
        assert rep.counts_by_root["device_documents"]["processed"] == 1

        # keep_archive wrote shadow-tag sidecar
        arch_entry = ledger.get(s_archive)
        assert arch_entry is not None and arch_entry.archive_path is not None
        assert Path(arch_entry.archive_path).is_file()
        assert Path(f"{arch_entry.archive_path}.tags.json").is_file()

        # public_fun copied cleanly
        assert (public_fun / "cat_meme.png").is_file()

        # retry tracked with retry_count == 1
        retry_entry = ledger.get(s_retry)
        assert (
            retry_entry is not None
            and retry_entry.status == "retry"
            and retry_entry.retry_count == 1
        )

        # ephemeral_junk NOT deleted immediately or before TTL (day 6)
        assert s_junk.is_file()
        assert prune_expired_junk_screenshots(storage, ledger, now=now + timedelta(days=6)) == []
        assert s_junk.is_file()

        # Auto-deleted ONLY once grace TTL (7 days) has elapsed
        pruned = prune_expired_junk_screenshots(storage, ledger, now=now + timedelta(days=8))
        assert pruned == [str(s_junk.resolve())]
        assert not s_junk.exists()

        # Phone doc archived with private .md sidecar
        doc_entry = ledger.get(scan_doc)
        assert doc_entry is not None and doc_entry.archive_path is not None
        sidecar = Path(doc_entry.meta["sidecar_path"])
        assert sidecar.is_file()
        assert "Full OCR text" in sidecar.read_text(encoding="utf-8")


# 7. 0-LLM Bodyscale + Lossless WellTrack Import with Ledger Dedup


@pytest.mark.asyncio
async def test_bodyscale_and_welltrack_0_llm_import_and_dedup(tmp_path: Path) -> None:
    lifeos = tmp_path / "lifeos"
    inbox = tmp_path / "device" / "inbox"
    inbox.mkdir(parents=True)
    now = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)

    csv_file = inbox / "bodyscale_export.csv"
    csv_file.write_text(
        "date,weight_kg,body_fat_pct,muscle_mass_kg,note\n"
        "2027-01-01T07:30:00Z,78.4,14.2,61.5,morning weigh-in\n"
        "2027-01-02T07:30:00Z,78.1,14.0,61.7,post-run\n",
        encoding="utf-8",
    )
    _set_mtime(csv_file, now - timedelta(seconds=30))

    wt_file = inbox / "bodyscale_welltrack.json"
    wt_file.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "timestamp": "2027-01-02T09:00:00Z",
                        "mind": 2,
                        "body": 1,
                        "regions": ["back_neck"],
                        "note": "slight stiffness",
                        "trigger": "desk posture",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    _set_mtime(wt_file, now - timedelta(seconds=30))

    parsed_wt = parse_bodyscale_and_welltrack_file(wt_file)
    assert len(parsed_wt) == 1
    assert "desk posture" in parsed_wt[0]["note"]  # Lossless extra preservation

    cfg_file = lifeos / "USER" / "CONFIG" / "storage.yml"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(
        yaml.safe_dump(
            {
                "bodyscale_globs": [str(inbox / "bodyscale*")],
                "settle_seconds": 1.0,
                "initial_scan": "gradual_backfill",
            }
        ),
        encoding="utf-8",
    )
    storage = load_storage_config(lifeos_cwd=lifeos)

    posted: list[dict[str, Any]] = []

    def gw_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/biofeedback/log":
            posted.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json={"ok": True})
        return httpx.Response(404)

    with (
        SignalIngestLedger(storage.effective_ledger_path()) as ledger,
        httpx.Client(transport=httpx.MockTransport(gw_handler)) as gw_client,
    ):
        rep1 = await scan_personal_signals(
            storage,
            ledger,
            now=now,
            gateway_token="tok-local",
            gateway_client=gw_client,
        )
        assert rep1.counts_by_root["bodyscale"]["records_posted"] == 3
        assert len(posted) == 3

        # Simulate re-exported overlapping CSV with 1 new row -> ONLY the 1 new row is posted!
        csv_file.write_text(
            "date,weight_kg,body_fat_pct,muscle_mass_kg,note\n"
            "2027-01-01T07:30:00Z,78.4,14.2,61.5,morning weigh-in\n"
            "2027-01-02T07:30:00Z,78.1,14.0,61.7,post-run\n"
            "2027-01-03T07:30:00Z,77.9,13.9,61.8,day 3\n",
            encoding="utf-8",
        )
        _set_mtime(csv_file, now + timedelta(seconds=10))
        # First scan sees stat change -> holds in settling
        rep_settle = await scan_personal_signals(
            storage,
            ledger,
            now=now + timedelta(seconds=10),
            gateway_token="tok-local",
            gateway_client=gw_client,
        )
        assert rep_settle.counts_by_root["bodyscale"]["settling"] == 1
        assert len(posted) == 3

        # After settle window passes -> posts strictly the 1 novel row
        rep2 = await scan_personal_signals(
            storage,
            ledger,
            now=now + timedelta(seconds=20),
            gateway_token="tok-local",
            gateway_client=gw_client,
        )
        assert rep2.counts_by_root["bodyscale"]["records_posted"] == 1
        assert len(posted) == 4
        assert posted[-1]["weight_kg"] == 77.9


# 8. Nightly Adapters: GitHub Stars & Multi-Track YouTube Subtitles (with killpg timeout)


def test_github_stars_and_youtube_subtitles_adapters(tmp_path: Path) -> None:
    lifeos = tmp_path / "lifeos"
    storage = load_storage_config(lifeos_cwd=lifeos)

    # GitHub stars sync + dedup
    gh_calls = 0

    def gh_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gh_calls
        gh_calls += 1
        assert request.url.path == "/users/wuxxin/starred"
        return httpx.Response(
            200,
            json=[
                {
                    "full_name": "astral-sh/ruff",
                    "html_url": "https://github.com/astral-sh/ruff",
                    "description": "Fast Python linter",
                    "language": "Rust",
                    "topics": ["python", "linter"],
                    "stargazers_count": 35000,
                    "pushed_at": "2027-01-01T00:00:00Z",
                }
            ],
        )

    with (
        SignalIngestLedger(storage.effective_ledger_path()) as ledger,
        httpx.Client(transport=httpx.MockTransport(gh_handler)) as gh_client,
    ):
        r1 = sync_github_stars(storage, ledger, username="wuxxin", client=gh_client)
        assert r1["fetched"] == 1 and r1["new"] == 1
        assert Path(r1["output_path"]).is_file()
        assert stat.S_IMODE(Path(r1["output_path"]).stat().st_mode) == 0o600

        r2 = sync_github_stars(storage, ledger, username="wuxxin", client=gh_client)
        assert r2["new"] == 0 and r2["unchanged"] == 1

        # YouTube subtitles sync
        assert (
            parse_subtitle_text(
                "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n<b>Hello</b> world\n"
                "00:00:03.000 --> 00:00:05.000\nHello world\nNext line\n"
            )
            == "Hello world\nNext line"
        )

        yt_cfg = storage.effective_youtube_tracks_path()
        yt_cfg.parent.mkdir(parents=True, exist_ok=True)
        yt_cfg.write_text(
            yaml.safe_dump(
                {
                    "tracks": [
                        {
                            "name": "ai-dev",
                            "urls": ["https://www.youtube.com/@example/videos"],
                            "languages": ["en"],
                            "max_items": 2,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        fake_ytdlp = _make_executable(
            tmp_path / "fake-yt-dlp",
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "cat > vid123.en.vtt <<'EOF'\n"
            "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nLocal inference rocks\nEOF\n"
            'printf \'%s\\n\' \'{"id":"vid123","title":"Local AI","channel":"Demo","webpage_url":"https://youtu.be/vid123"}\'\n',
        )
        yt_res1 = sync_youtube_tracks(
            storage, ledger, env={"MYPAI_YT_DLP_BIN": str(fake_ytdlp), "PATH": os.environ["PATH"]}
        )
        assert yt_res1["videos_ingested"] == 1
        md_file = storage.effective_knowledge_dir() / "youtube" / "ai-dev" / "vid123.md"
        assert md_file.is_file()
        assert "Local inference rocks" in md_file.read_text(encoding="utf-8")

        # Second run deduplicates via ledger
        yt_res2 = sync_youtube_tracks(
            storage, ledger, env={"MYPAI_YT_DLP_BIN": str(fake_ytdlp), "PATH": os.environ["PATH"]}
        )
        assert yt_res2["videos_ingested"] == 0 and yt_res2["videos_skipped"] == 1

        # Timeout kills process group cleanly
        hang_ytdlp = _make_executable(
            tmp_path / "hang-yt-dlp",
            "#!/usr/bin/env bash\nsleep 30 &\nwait\n",
        )
        yt_timeout = sync_youtube_tracks(
            storage,
            ledger,
            timeout_seconds=0.2,
            env={"MYPAI_YT_DLP_BIN": str(hang_ytdlp), "PATH": os.environ["PATH"]},
        )
        assert len(yt_timeout["errors"]) == 1
        assert "timed out" in yt_timeout["errors"][0]


# 9. Unified Learning Consolidation, 0600 LOCAL_ADDITIONS.local.md & Cloud Exclusion


def test_unified_learning_consolidation_work_redact_and_local_additions_guard(
    tmp_path: Path,
) -> None:
    lifeos = tmp_path / "lifeos"
    harvest_dir = lifeos / "USER" / "MEMORY" / "HARVEST"
    harvest_dir.mkdir(parents=True)
    (harvest_dir / "2027-01-02.md").write_text(
        "# Harvest\n- Fixed router retry bug\n- Prefers concise German morning summaries\n",
        encoding="utf-8",
    )

    local_additions = tmp_path / "omp_agent" / "LOCAL_ADDITIONS.local.md"
    llm_payload = {
        "parsed": {
            "code_fixes": [
                {
                    "slug": "router-retry-fix",
                    "title": "Fix retry for alice@example.com in ~/agent-private/lifeos/USER/x.md",
                    "description": (
                        "Retry logic failed with token sk-ant-1234567890abcdef1234 "
                        "at /home/wuxxin/agent-private/lifeos/MEMORY/foo.md"
                    ),
                    "priority": 90,
                    "repo_path": "~/agent-private/lifeos",
                }
            ],
            "personal_preferences": [
                {"category": "style", "preference": "Keep morning briefings under 5 bullets"}
            ],
        }
    }
    fake_llm = _make_executable(
        tmp_path / "fake-llm",
        f"#!/usr/bin/env bash\ncat >/dev/null\nprintf '%s\\n' '{json.dumps(llm_payload)}'\n",
    )

    posted_cards: list[dict[str, Any]] = []

    def gw_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/board/cards":
            body = json.loads(request.content.decode("utf-8"))
            posted_cards.append(body)
            return httpx.Response(201, json={"card": body})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(gw_handler)) as gw_client:
        res = consolidate_learning(
            lifeos_cwd=lifeos,
            date_str="2027-01-02",
            local_additions_path=local_additions,
            gateway_url="http://127.0.0.1:22085",
            token="tok-local",
            env={"MYPAI_LLM_CALL_BIN": str(fake_llm)},
            client=gw_client,
        )

    assert len(posted_cards) == 1
    card = posted_cards[0]
    assert card["privacy_scope"] == "non_private"
    assert card["status"] == "ideas"
    # Verify strict work_redact scrubbing (zero PII/secrets/private paths)
    assert "alice@example.com" not in card["title"]
    assert "sk-ant-" not in card["description"]
    assert "agent-private" not in card["title"]
    assert "agent-private" not in card["description"]
    assert "repo_path" not in card  # private repo_path stripped!

    # Verify host-local LOCAL_ADDITIONS.local.md permissions == 0600
    assert local_additions.is_file()
    assert stat.S_IMODE(local_additions.stat().st_mode) == 0o600
    assert "Keep morning briefings under 5 bullets" in local_additions.read_text(encoding="utf-8")
    assert res["local_additions"]["added_count"] == 1

    # Guard helper: allowed locally, strictly blocked in --cloud / --ephemeral / --workflow / cloud env
    clean_local_env = {"HOME": str(tmp_path)}
    assert should_load_local_additions(env=clean_local_env) is True
    assert load_local_additions_text(path=local_additions, env=clean_local_env) is not None

    assert should_load_local_additions(cloud=True, env=clean_local_env) is False
    assert should_load_local_additions(ephemeral=True, env=clean_local_env) is False
    assert should_load_local_additions(workflow=True, env=clean_local_env) is False
    assert load_local_additions_text(path=local_additions, cloud=True, env=clean_local_env) is None
    assert (
        load_local_additions_text(path=local_additions, ephemeral=True, env=clean_local_env) is None
    )
    assert (
        load_local_additions_text(path=local_additions, workflow=True, env=clean_local_env) is None
    )
    assert should_load_local_additions(env={"AGY_EPHEMERAL": "1"}) is False
    assert should_load_local_additions(env={"DAG_NAME": "morning-brief"}) is False
    assert should_load_local_additions(env={"MYPAI_GATEWAY_ROLE": "admin-cloud"}) is False
    assert should_load_local_additions(env={"SANDBOX_NAME": "mypai-agy-ops"}) is False


# 10. CLI (`mypai ingest ...`) & Dagu Workflow Contracts


def test_mypai_cli_ingest_subcommands_and_workflow_yamls(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    lifeos = tmp_path / "lifeos"
    bib = tmp_path / "bib"
    bib.mkdir()
    (bib / "book.txt").write_text("knowledge", encoding="utf-8")
    cfg_file = lifeos / "USER" / "CONFIG" / "storage.yml"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(
        yaml.safe_dump({"bibliothek_dirs": [str(bib)], "initial_scan": "baseline_only"}),
        encoding="utf-8",
    )

    rc_base = mypai_cli.main(["ingest", "baseline", "--lifeos-cwd", str(lifeos), "--json"])
    assert rc_base == 0
    base_out = json.loads(capsys.readouterr().out)
    assert base_out["mode"] == "baseline_only"
    assert len(base_out["baselined"]) == 1

    rc_status = mypai_cli.main(["ingest", "status", "--lifeos-cwd", str(lifeos), "--json"])
    assert rc_status == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["configured"] is True
    assert status_out["summary"]["total_entries"] == 1

    rc_scan = mypai_cli.main(["ingest", "scan", "--lifeos-cwd", str(lifeos), "--dry-run", "--json"])
    assert rc_scan == 0
    scan_out = json.loads(capsys.readouterr().out)
    assert scan_out["dry_run"] is True

    # Validate all 3 W2-C Dagu workflow YAMLs
    dags_dir = REPO_ROOT / "config" / "workflows" / "dags"
    for dag_name in (
        "personal-signal-ingest.yaml",
        "lifeos-memory-consolidation.yaml",
        "personal-checklist-hitl.yaml",
    ):
        dag_path = dags_dir / dag_name
        assert dag_path.is_file()
        raw = dag_path.read_text(encoding="utf-8")
        parsed = yaml.safe_load(raw)
        assert isinstance(parsed, dict)
        assert "steps" in parsed

    ingest_yaml = (dags_dir / "personal-signal-ingest.yaml").read_text(encoding="utf-8")
    assert "mypai " in ingest_yaml and "ingest scan" in ingest_yaml
    assert "ingest youtube" in ingest_yaml
    assert "ingest github-stars" in ingest_yaml

    consolidation_yaml = (dags_dir / "lifeos-memory-consolidation.yaml").read_text(encoding="utf-8")
    assert "mypai ingest consolidate-learning" in consolidation_yaml

    checklist_yaml = (dags_dir / "personal-checklist-hitl.yaml").read_text(encoding="utf-8")
    assert "action: human.task" in checklist_yaml
    assert "mypai workflow wake" in checklist_yaml
    assert "mypai chat starter" in checklist_yaml
