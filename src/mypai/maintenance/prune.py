"""Atomic nightly pruner capping LifeOS STATE/workflows and OBSERVABILITY/*.jsonl disk growth."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from mypai.defaults import (
    DEFAULT_PRUNE_MAX_AGE_DAYS,
    DEFAULT_PRUNE_MAX_ARTIFACT_BYTES,
    DEFAULT_PRUNE_MAX_FILE_BYTES,
    DEFAULT_PRUNE_MAX_JSONL_LINES,
)


@dataclass(slots=True)
class PruneAction:
    path: str
    kind: str  # "jsonl_trim" | "artifact_rm"
    before_bytes: int
    after_bytes: int
    removed_items: int = 0


def _dir_size(path: Path) -> int:
    if path.is_file() or path.is_symlink():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for fname in files:
            try:
                total += (Path(root) / fname).stat().st_size
            except OSError:
                continue
    return total


def trim_jsonl_file(
    path: Path,
    *,
    max_bytes: int,
    dry_run: bool = False,
) -> PruneAction | None:
    """Keep the trailing complete UTF-8 lines of a JSONL file within max_bytes via atomic replace."""
    if not path.is_file():
        return None
    before = path.stat().st_size
    if before <= max_bytes:
        return None

    with path.open("rb") as fh:
        fh.seek(max(0, before - max_bytes))
        chunk = fh.read()

    # Align to the next newline boundary so the first retained line is valid JSONL
    if before > max_bytes:
        nl = chunk.find(b"\n")
        if nl != -1 and nl + 1 < len(chunk):
            chunk = chunk[nl + 1 :]
        elif nl != -1:
            chunk = b""

    after = len(chunk)
    if not dry_run:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    return PruneAction(
        path=str(path),
        kind="jsonl_trim",
        before_bytes=before,
        after_bytes=after,
    )


def prune_artifact_dir(
    artifacts_dir: Path,
    *,
    max_age_days: float = DEFAULT_PRUNE_MAX_AGE_DAYS,
    max_entries: int = DEFAULT_PRUNE_MAX_JSONL_LINES,
    now_ts: float | None = None,
    dry_run: bool = False,
) -> PruneAction | None:
    """Remove workflow artifact entries older than max_age_days or exceeding max_entries (oldest first)."""
    if not artifacts_dir.is_dir():
        return None

    now = time.time() if now_ts is None else now_ts
    cutoff = now - max(0.0, max_age_days) * 86400.0
    entries: list[tuple[float, Path]] = []
    for child in artifacts_dir.iterdir():
        try:
            mtime = child.stat().st_mtime
        except OSError:
            continue
        entries.append((mtime, child))

    if not entries:
        return None

    entries.sort(key=lambda item: item[0])  # oldest first
    to_remove: list[Path] = []
    survivors: list[tuple[float, Path]] = []
    for mtime, child in entries:
        if mtime < cutoff:
            to_remove.append(child)
        else:
            survivors.append((mtime, child))

    if len(survivors) > max_entries:
        overflow = len(survivors) - max_entries
        to_remove.extend(child for _, child in survivors[:overflow])

    if not to_remove:
        return None

    removed_bytes = sum(_dir_size(p) for p in to_remove)
    before_total = _dir_size(artifacts_dir)
    if not dry_run:
        for child in to_remove:
            try:
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink(missing_ok=True)
            except OSError:
                continue

    return PruneAction(
        path=str(artifacts_dir),
        kind="artifact_rm",
        before_bytes=before_total,
        after_bytes=max(0, before_total - removed_bytes),
        removed_items=len(to_remove),
    )


def prune_lifeos_state(
    config_dir: Path,
    *,
    workflow_runs_max_bytes: int = DEFAULT_PRUNE_MAX_FILE_BYTES,
    workflow_skipped_max_bytes: int = 512 * 1024,
    observability_max_bytes: int = DEFAULT_PRUNE_MAX_ARTIFACT_BYTES,
    artifact_max_age_days: float = DEFAULT_PRUNE_MAX_AGE_DAYS,
    artifact_max_entries: int = DEFAULT_PRUNE_MAX_JSONL_LINES,
    dry_run: bool = False,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Prune LifeOS STATE/workflows and OBSERVABILITY/*.jsonl under config_dir."""
    memory_root = config_dir / "USER" / "MEMORY"
    wf_dir = memory_root / "STATE" / "workflows"
    obs_dir = memory_root / "OBSERVABILITY"

    actions: list[PruneAction] = []

    for rel_path, cap in (
        (wf_dir / "runs.jsonl", workflow_runs_max_bytes),
        (wf_dir / "schedule" / "skipped.jsonl", workflow_skipped_max_bytes),
    ):
        act = trim_jsonl_file(rel_path, max_bytes=cap, dry_run=dry_run)
        if act is not None:
            actions.append(act)

    art_act = prune_artifact_dir(
        wf_dir / "artifacts",
        max_age_days=artifact_max_age_days,
        max_entries=artifact_max_entries,
        now_ts=now_ts,
        dry_run=dry_run,
    )
    if art_act is not None:
        actions.append(art_act)

    if obs_dir.is_dir():
        for jsonl_file in sorted(obs_dir.glob("*.jsonl")):
            act = trim_jsonl_file(jsonl_file, max_bytes=observability_max_bytes, dry_run=dry_run)
            if act is not None:
                actions.append(act)

    reclaimed = sum(max(0, a.before_bytes - a.after_bytes) for a in actions)
    return {
        "ok": True,
        "config_dir": str(config_dir),
        "dry_run": dry_run,
        "actions_count": len(actions),
        "reclaimed_bytes": reclaimed,
        "actions": [asdict(a) for a in actions],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Cap LifeOS STATE/workflows and OBSERVABILITY/*.jsonl disk usage atomically."
    )
    parser.add_argument(
        "--config-dir",
        default=os.environ.get("LIFEOS_CONFIG_DIR", str(Path.home() / "agent-private" / "lifeos")),
        help="LifeOS data home (default: $LIFEOS_CONFIG_DIR).",
    )
    parser.add_argument(
        "--workflow-runs-mib",
        type=float,
        default=DEFAULT_PRUNE_MAX_FILE_BYTES / (1024 * 1024),
    )
    parser.add_argument(
        "--observability-mib",
        type=float,
        default=DEFAULT_PRUNE_MAX_ARTIFACT_BYTES / (1024 * 1024),
    )
    parser.add_argument(
        "--artifact-max-age-days",
        type=float,
        default=DEFAULT_PRUNE_MAX_AGE_DAYS,
    )
    parser.add_argument(
        "--artifact-max-entries",
        type=int,
        default=DEFAULT_PRUNE_MAX_JSONL_LINES,
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    cfg_dir = Path(os.path.expandvars(args.config_dir)).expanduser()
    report = prune_lifeos_state(
        cfg_dir,
        workflow_runs_max_bytes=int(args.workflow_runs_mib * 1024 * 1024),
        observability_max_bytes=int(args.observability_mib * 1024 * 1024),
        artifact_max_age_days=args.artifact_max_age_days,
        artifact_max_entries=args.artifact_max_entries,
        dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        mb = report["reclaimed_bytes"] / (1024 * 1024)
        mode = "DRY-RUN" if args.dry_run else "PRUNED"
        print(
            f"[{mode}] {report['actions_count']} action(s), reclaimed {mb:.2f} MiB under {cfg_dir}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
