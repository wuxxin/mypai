"""Host systemd --user (`mypai.target`) and cgroup process tree inspector for mypai-desktop-bridge."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_TARGET = "mypai.target"
LOCAL_INFERENCE_TARGET = "local-inference.target"
DEFAULT_SLICE = "mypai.slice"
LOCAL_INFERENCE_SLICE = "local-inference.slice"
CORE_EXTRA_UNITS = (
    "mypai.target",
    "mypai.timer",
    "mypai.slice",
    "mypai-io.slice",
    "mypai-core.slice",
    "mypai-workflows.slice",
    "mypai-io.target",
    "mypai-core.target",
    "mypai-workflows.target",
)
LOCAL_INFERENCE_EXTRA_UNITS = (
    "local-inference.target",
    "local-inference.slice",
    "local-router.service",
    "local-chat-strata.service",
    "local-tiny.service",
    "local-embedding.service",
    "local-stt.service",
    "local-tts.service",
    "local-rerank.service",
    "local-image.service",
)
S3_SLEEP_HOOK_SCRIPT = Path("/usr/lib/systemd/system-sleep/local-chat-strata.sh")
S3_SYSTEMD_SYSTEM_DIR = Path("/etc/systemd/system")
S3_FREEZE_DROPIN_SERVICES = (
    "systemd-suspend",
    "systemd-hibernate",
    "systemd-hybrid-sleep",
    "systemd-suspend-then-hibernate",
)
_CARD_NAME_RE = re.compile(r"^card(\d+)$")
_RENDER_NAME_RE = re.compile(r"^renderD(\d+)$")
_TEMP_LABEL_RE = re.compile(r"^temp(\d+)_label$")
_PCI_SLOT_RE = re.compile(r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F]$")
_DRM_MEM_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([A-Za-z]*)$")
_DRM_SIZE_UNITS: dict[str, int] = {
    "": 1,
    "b": 1,
    "byte": 1,
    "bytes": 1,
    "k": 1024,
    "kb": 1024,
    "kib": 1024,
    "m": 1024**2,
    "mb": 1024**2,
    "mib": 1024**2,
    "g": 1024**3,
    "gb": 1024**3,
    "gib": 1024**3,
    "t": 1024**4,
    "tb": 1024**4,
    "tib": 1024**4,
}
_PROC_CPU_SAMPLES: dict[tuple[str, int, int], tuple[float, float]] = {}
_PROC_CPU_SAMPLE_MIN_DT = 0.05
_PROC_CPU_SAMPLE_MAX_ENTRIES = 4096

# Known PCI device lookup: (vendor_id_lower, device_id_lower) -> (display_name, role)
_KNOWN_GPU_PCI_IDS: dict[tuple[str, str], tuple[str, str]] = {
    ("0x1002", "0x744c"): ("AMD Radeon RX 7900 XTX (gfx1100)", "dgpu"),
    ("0x1002", "0x7448"): ("AMD Radeon RX 7900 XT (gfx1100)", "dgpu"),
    ("0x1002", "0x744a"): ("AMD Radeon PRO W7900 (gfx1100)", "dgpu"),
    ("0x1002", "0x747e"): ("AMD Radeon RX 7800 XT (gfx1101)", "dgpu"),
    ("0x1002", "0x164e"): ("AMD Radeon Graphics (Raphael iGPU)", "igpu"),
    ("0x1002", "0x1638"): ("AMD Radeon Graphics (iGPU)", "igpu"),
    ("0x1002", "0x15bf"): ("AMD Radeon Graphics (Phoenix iGPU)", "igpu"),
    ("0x1002", "0x15c8"): ("AMD Radeon Graphics (Hawk Point iGPU)", "igpu"),
    ("0x1002", "0x150e"): ("AMD Radeon Graphics (Strix Point iGPU)", "igpu"),
}
SHOW_PROPERTIES = (
    "Id",
    "Description",
    "LoadState",
    "ActiveState",
    "SubState",
    "UnitFileState",
    "MainPID",
    "MemoryCurrent",
    "CPUUsageNSec",
    "ActiveEnterTimestamp",
    "NextElapseUSecRealtime",
    "LastTriggerUSec",
    "Triggers",
    "Slice",
    "PartOf",
    "ControlGroup",
)
_UNIT_RE = re.compile(r"([A-Za-z0-9@._-]+\.(?:service|target|timer|slice|socket|scope))")
_CLK_TCK = int(os.sysconf("SC_CLK_TCK")) if hasattr(os, "sysconf") else 100


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _unit_kind(unit_id: str) -> str:
    for suffix in ("slice", "target", "timer", "service", "socket", "scope"):
        if unit_id.endswith(f".{suffix}"):
            return suffix
    return "other"


def _parse_int_or_none(raw: str | None) -> int | None:
    if not raw:
        return None
    val = raw.strip()
    if not val or val in ("[not set]", "infinity", "18446744073709551615"):
        return None
    try:
        n = int(val)
        return n if n >= 0 else None
    except ValueError:
        return None


def parse_dependencies_output(stdout: str) -> list[str]:
    """Extract ordered, deduplicated unit names from `systemctl list-dependencies --plain`."""
    seen: set[str] = set()
    units: list[str] = []
    for line in stdout.splitlines():
        cleaned = line.strip().lstrip("●○×*- ")
        m = _UNIT_RE.search(cleaned)
        if not m:
            continue
        uid = m.group(1)
        if uid not in seen:
            seen.add(uid)
            units.append(uid)
    return units


def parse_systemctl_show(stdout: str) -> list[dict[str, Any]]:
    """Parse blank-line-separated `systemctl show` stanzas into normalized unit dicts."""
    stanzas = [block.strip() for block in stdout.strip().split("\n\n") if block.strip()]
    units: list[dict[str, Any]] = []
    for block in stanzas:
        props: dict[str, str] = {}
        for line in block.splitlines():
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()
        uid = props.get("Id", "").strip()
        if not uid:
            continue
        load_state = props.get("LoadState", "unknown")
        if load_state == "not-found":
            continue
        mem_bytes = _parse_int_or_none(props.get("MemoryCurrent"))
        cpu_ns = _parse_int_or_none(props.get("CPUUsageNSec"))
        main_pid = _parse_int_or_none(props.get("MainPID"))
        if main_pid == 0:
            main_pid = None

        entry: dict[str, Any] = {
            "id": uid,
            "kind": _unit_kind(uid),
            "description": props.get("Description") or uid,
            "load_state": load_state,
            "active_state": props.get("ActiveState", "unknown"),
            "sub_state": props.get("SubState", "unknown"),
            "unit_file_state": props.get("UnitFileState") or None,
            "main_pid": main_pid,
            "memory_mib": round(mem_bytes / (1024 * 1024), 1) if mem_bytes is not None else None,
            "cpu_seconds": round(cpu_ns / 1e9, 2) if cpu_ns is not None else None,
            "active_since": props.get("ActiveEnterTimestamp") or None,
            "slice": props.get("Slice") or None,
            "part_of": [p for p in props.get("PartOf", "").split() if p],
            "cgroup": props.get("ControlGroup") or None,
        }
        if entry["kind"] == "timer":
            entry["next_elapse"] = props.get("NextElapseUSecRealtime") or None
            entry["last_trigger"] = props.get("LastTriggerUSec") or None
            entry["triggers"] = [t for t in props.get("Triggers", "").split() if t]
        units.append(entry)
    return units


async def _run_systemctl(*args: str, timeout: float = 3.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "systemctl",
        "--user",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "", "systemctl timed out"
    return (
        int(proc.returncode or 0),
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
    )


def _normalize_target_name(target: str) -> str:
    clean = (target or DEFAULT_TARGET).strip()
    if clean == "mypai":
        return DEFAULT_TARGET
    if clean == "local-inference":
        return LOCAL_INFERENCE_TARGET
    return clean


def _extra_units_for_target(target: str) -> tuple[str, ...]:
    if target == DEFAULT_TARGET:
        return CORE_EXTRA_UNITS
    if target == LOCAL_INFERENCE_TARGET:
        return LOCAL_INFERENCE_EXTRA_UNITS
    return (target,)


def _unit_belongs_to_target(uid: str, target: str) -> bool:
    """Filter out transitive user-session units (basic.target, dbus.socket, gpg-agent.*, etc.)."""
    if target == DEFAULT_TARGET:
        return uid.startswith(("mypai", "syncthing"))
    if target == LOCAL_INFERENCE_TARGET:
        return uid.startswith("local-")
    return True


async def collect_mypai_units(
    *,
    target: str = DEFAULT_TARGET,
    runner: Any = None,
) -> dict[str, Any]:
    """Collect status for a systemd user target (`mypai.target` or `local-inference.target`)."""
    resolved_target = _normalize_target_name(target)
    exec_fn = runner or _run_systemctl
    rc_dep, out_dep, err_dep = await exec_fn(
        "list-dependencies",
        resolved_target,
        "--all",
        "--plain",
        "--no-legend",
    )
    discovered = [
        uid
        for uid in (parse_dependencies_output(out_dep) if rc_dep == 0 else [])
        if _unit_belongs_to_target(uid, resolved_target)
    ]

    ordered_ids: list[str] = []
    seen: set[str] = set()
    for uid in (*_extra_units_for_target(resolved_target), *discovered):
        if uid not in seen:
            seen.add(uid)
            ordered_ids.append(uid)

    if not ordered_ids:
        return {
            "ok": False,
            "collected_at": _iso_now(),
            "target": resolved_target,
            "error": err_dep.strip() or "No units discovered",
            "summary": {"total": 0, "active": 0, "failed": 0, "timers": 0},
            "slices": [],
            "targets": [],
            "timers": [],
            "services": [],
        }

    prop_args = [f"--property={p}" for p in SHOW_PROPERTIES]
    rc_show, out_show, err_show = await exec_fn("show", *prop_args, *ordered_ids)
    if rc_show != 0 and not out_show.strip():
        return {
            "ok": False,
            "collected_at": _iso_now(),
            "target": resolved_target,
            "error": err_show.strip() or f"systemctl show exited {rc_show}",
            "summary": {"total": 0, "active": 0, "failed": 0, "timers": 0},
            "slices": [],
            "targets": [],
            "timers": [],
            "services": [],
        }

    all_units = parse_systemctl_show(out_show)
    slices = [u for u in all_units if u["kind"] == "slice"]
    targets = [u for u in all_units if u["kind"] == "target"]
    timers = [u for u in all_units if u["kind"] == "timer"]
    services = [u for u in all_units if u["kind"] not in ("slice", "target", "timer")]

    active_svcs = sum(1 for u in services if u["active_state"] == "active")
    failed_svcs = sum(1 for u in services if u["active_state"] == "failed")
    total_mem = round(sum(float(u["memory_mib"] or 0.0) for u in services), 1)

    return {
        "ok": True,
        "collected_at": _iso_now(),
        "target": resolved_target,
        "summary": {
            "total_services": len(services),
            "active_services": active_svcs,
            "failed_services": failed_svcs,
            "timers": len(timers),
            "targets": len(targets),
            "slices": len(slices),
            "total_memory_mib": total_mem,
        },
        "slices": slices,
        "targets": targets,
        "timers": timers,
        "services": services,
    }


async def collect_local_inference_units(*, runner: Any = None) -> dict[str, Any]:
    """Collect systemd --user units for `local-inference.target`."""
    return await collect_mypai_units(target=LOCAL_INFERENCE_TARGET, runner=runner)


def _slice_hierarchy_relpath(slice_name: str) -> Path:
    """Return systemd nested cgroup relative path for a slice unit.

    In systemd, hyphenated slices form a hierarchy (e.g. ``local-inference.slice``
    lives at ``local.slice/local-inference.slice``).
    """
    clean = slice_name.strip().strip("/")
    if not clean.endswith(".slice"):
        return Path(clean)
    stem = clean[:-6]
    parts = [p for p in stem.split("-") if p]
    if len(parts) <= 1:
        return Path(clean)
    segs = [f"{'-'.join(parts[:i])}.slice" for i in range(1, len(parts) + 1)]
    return Path(*segs)


def _find_slice_under_user_service(
    user_service_dir: Path,
    slice_name: str,
    *,
    max_depth: int = 4,
) -> Path | None:
    """Resolve ``slice_name`` directly, via systemd nested hierarchy, or bounded walk."""
    if not user_service_dir.is_dir():
        return None
    direct = user_service_dir / slice_name
    if direct.is_dir():
        return direct
    nested = user_service_dir / _slice_hierarchy_relpath(slice_name)
    if nested != direct and nested.is_dir():
        return nested

    # Bounded BFS across nested *.slice directories for non-standard hierarchies.
    queue: list[tuple[Path, int]] = [(user_service_dir, 0)]
    while queue:
        cur, depth = queue.pop(0)
        if depth >= max_depth:
            continue
        try:
            entries = sorted(cur.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir() or not entry.name.endswith(".slice"):
                continue
            if entry.name == slice_name:
                return entry
            queue.append((entry, depth + 1))
    return None


def _find_mypai_slice_cgroup_dir(
    *,
    slice_name: str = DEFAULT_SLICE,
    proc_root: Path = Path("/proc"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
) -> Path | None:
    """Locate a top-level or nested systemd user slice cgroup directory."""
    clean_slice = slice_name.strip().strip("/")
    if not clean_slice:
        return None

    self_cg = proc_root / "self" / "cgroup"
    try:
        raw = self_cg.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        raw = ""
    for line in raw.splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        rel = parts[2].strip().lstrip("/")
        segs = [s for s in rel.split("/") if s]
        if clean_slice in segs:
            idx = segs.index(clean_slice)
            candidate = cgroup_root.joinpath(*segs[: idx + 1])
            if candidate.is_dir():
                return candidate
        # Derive user@<uid>.service parent and check direct/nested slice_name
        m = re.search(r"(user\.slice/user-\d+\.slice/user@\d+\.service)", rel)
        if m:
            found = _find_slice_under_user_service(cgroup_root / m.group(1), clean_slice)
            if found is not None:
                return found

    uid = os.getuid()
    user_service_dir = cgroup_root / "user.slice" / f"user-{uid}.slice" / f"user@{uid}.service"
    return _find_slice_under_user_service(user_service_dir, clean_slice)


def _read_proc_uptime(proc_root: Path = Path("/proc")) -> float | None:
    """Read system uptime in seconds from ``/proc/uptime``."""
    try:
        raw = (proc_root / "uptime").read_text(encoding="utf-8", errors="ignore").strip()
        if not raw:
            return None
        return float(raw.split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _extract_unit_from_cgroup(cgroup_text: str) -> str:
    for line in cgroup_text.splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        rel = parts[2].strip()
        for seg in reversed(rel.split("/")):
            if seg.endswith((".service", ".scope", ".slice")):
                return seg
    return "unknown"


def _compute_proc_cpu_percent(
    *,
    proc_root: Path,
    pid: int,
    starttime_ticks: int | None,
    cpu_seconds: float,
    uptime_seconds: float | None,
    now: float,
    sample_cache: dict[tuple[str, int, int], tuple[float, float]] | None,
) -> float:
    """Estimate process CPU% from consecutive sample deltas or lifetime average fallback."""
    cache = _PROC_CPU_SAMPLES if sample_cache is None else sample_cache
    key = (str(proc_root), pid, starttime_ticks or 0)
    prev = cache.get(key)
    cpu_percent: float | None = None

    if prev is not None:
        prev_ts, prev_cpu = prev
        dt = now - prev_ts
        if dt >= _PROC_CPU_SAMPLE_MIN_DT:
            cpu_percent = round(max(0.0, ((cpu_seconds - prev_cpu) / dt) * 100.0), 1)
            cache[key] = (now, cpu_seconds)
    else:
        if len(cache) >= _PROC_CPU_SAMPLE_MAX_ENTRIES:
            cache.clear()
        cache[key] = (now, cpu_seconds)

    if cpu_percent is None and uptime_seconds is not None and starttime_ticks is not None:
        elapsed = uptime_seconds - (starttime_ticks / max(1, _CLK_TCK))
        if elapsed > 0.0:
            cpu_percent = round(max(0.0, (cpu_seconds / elapsed) * 100.0), 1)

    return cpu_percent if cpu_percent is not None else 0.0


def _read_proc_entry(
    pid: int,
    *,
    proc_root: Path = Path("/proc"),
    uptime_seconds: float | None = None,
    now: float | None = None,
    sample_cache: dict[tuple[str, int, int], tuple[float, float]] | None = None,
) -> dict[str, Any] | None:
    pdir = proc_root / str(pid)
    try:
        stat_raw = (pdir / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    rparen = stat_raw.rfind(")")
    lparen = stat_raw.find("(")
    if lparen == -1 or rparen == -1 or rparen <= lparen:
        return None
    comm = stat_raw[lparen + 1 : rparen]
    fields = stat_raw[rparen + 2 :].split()
    if len(fields) < 15:
        return None
    state = fields[0]
    ppid = int(fields[1]) if fields[1].lstrip("-").isdigit() else 0
    utime = int(fields[11]) if fields[11].isdigit() else 0
    stime = int(fields[12]) if fields[12].isdigit() else 0
    starttime_ticks = int(fields[19]) if len(fields) > 19 and fields[19].isdigit() else None
    cpu_seconds = round((utime + stime) / max(1, _CLK_TCK), 2)
    cpu_percent = _compute_proc_cpu_percent(
        proc_root=proc_root,
        pid=pid,
        starttime_ticks=starttime_ticks,
        cpu_seconds=cpu_seconds,
        uptime_seconds=uptime_seconds,
        now=time.monotonic() if now is None else now,
        sample_cache=sample_cache,
    )

    rss_mib = 0.0
    threads = 1
    try:
        for line in (pdir / "status").read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("VmRSS:"):
                kb = int(line.split()[1])
                rss_mib = round(kb / 1024.0, 1)
            elif line.startswith("Threads:"):
                threads = int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass

    cmdline = comm
    try:
        raw_cmd = (pdir / "cmdline").read_bytes()
        if raw_cmd:
            parts = [p.decode("utf-8", errors="replace") for p in raw_cmd.split(b"\x00") if p]
            if parts:
                cmdline = " ".join(parts)
    except OSError:
        pass

    unit = "unknown"
    try:
        cg_text = (pdir / "cgroup").read_text(encoding="utf-8", errors="ignore")
        unit = _extract_unit_from_cgroup(cg_text)
    except OSError:
        pass

    return {
        "pid": pid,
        "ppid": ppid,
        "unit": unit,
        "comm": comm,
        "cmdline": cmdline[:240],
        "state": state,
        "threads": threads,
        "rss_mib": rss_mib,
        "cpu_seconds": cpu_seconds,
        "cpu_percent": cpu_percent,
    }


def build_process_tree(processes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build nested parent->children tree grouped cleanly by systemd unit."""
    by_pid: dict[int, dict[str, Any]] = {}
    for proc in processes:
        node = dict(proc)
        node["children"] = []
        by_pid[int(proc["pid"])] = node

    roots: list[dict[str, Any]] = []
    for pid, node in sorted(by_pid.items()):
        ppid = int(node.get("ppid") or 0)
        parent = by_pid.get(ppid)
        if parent is not None and parent["unit"] == node["unit"] and ppid != pid:
            parent["children"].append(node)
        else:
            roots.append(node)

    roots.sort(key=lambda n: (str(n.get("unit") or ""), int(n["pid"])))
    return roots


def collect_mypai_procs(
    *,
    slice_name: str = DEFAULT_SLICE,
    proc_root: Path = Path("/proc"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    now: float | None = None,
    sample_cache: dict[tuple[str, int, int], tuple[float, float]] | None = None,
) -> dict[str, Any]:
    """Collect the live process tree for all processes inside a systemd user slice."""
    slice_dir = _find_mypai_slice_cgroup_dir(
        slice_name=slice_name,
        proc_root=proc_root,
        cgroup_root=cgroup_root,
    )
    if slice_dir is None:
        return {
            "ok": False,
            "collected_at": _iso_now(),
            "slice": slice_name,
            "error": f"Cgroup directory for {slice_name} not found",
            "summary": {
                "total_processes": 0,
                "total_rss_mib": 0.0,
                "total_threads": 0,
                "total_cpu_seconds": 0.0,
                "total_cpu_percent": 0.0,
                "unit_count": 0,
            },
            "processes": [],
            "tree": [],
            "by_unit": {},
        }

    pids: set[int] = set()
    for root, _dirs, files in os.walk(slice_dir):
        if "cgroup.procs" not in files:
            continue
        pfile = Path(root) / "cgroup.procs"
        try:
            for line in pfile.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if line.isdigit():
                    pids.add(int(line))
        except OSError:
            continue

    uptime_seconds = _read_proc_uptime(proc_root)
    sample_now = time.monotonic() if now is None else now
    processes: list[dict[str, Any]] = []
    for pid in sorted(pids):
        entry = _read_proc_entry(
            pid,
            proc_root=proc_root,
            uptime_seconds=uptime_seconds,
            now=sample_now,
            sample_cache=sample_cache,
        )
        if entry is not None:
            processes.append(entry)

    processes.sort(key=lambda p: (str(p["unit"]), int(p["pid"])))
    by_unit: dict[str, dict[str, Any]] = {}
    for p in processes:
        u = str(p["unit"])
        bucket = by_unit.setdefault(
            u,
            {
                "count": 0,
                "rss_mib": 0.0,
                "threads": 0,
                "cpu_seconds": 0.0,
                "cpu_percent": 0.0,
                "pids": [],
            },
        )
        bucket["count"] += 1
        bucket["rss_mib"] = round(bucket["rss_mib"] + float(p["rss_mib"]), 1)
        bucket["threads"] += int(p["threads"])
        bucket["cpu_seconds"] = round(bucket["cpu_seconds"] + float(p["cpu_seconds"]), 2)
        bucket["cpu_percent"] = round(bucket["cpu_percent"] + float(p["cpu_percent"]), 1)
        bucket["pids"].append(int(p["pid"]))

    total_rss = round(sum(float(p["rss_mib"]) for p in processes), 1)
    total_threads = sum(int(p["threads"]) for p in processes)
    total_cpu_seconds = round(sum(float(p["cpu_seconds"]) for p in processes), 2)
    total_cpu_percent = round(sum(float(p["cpu_percent"]) for p in processes), 1)
    return {
        "ok": True,
        "collected_at": _iso_now(),
        "slice": slice_name,
        "cgroup_path": str(slice_dir),
        "summary": {
            "total_processes": len(processes),
            "total_rss_mib": total_rss,
            "total_threads": total_threads,
            "total_cpu_seconds": total_cpu_seconds,
            "total_cpu_percent": total_cpu_percent,
            "unit_count": len(by_unit),
        },
        "processes": processes,
        "tree": build_process_tree(processes),
        "by_unit": by_unit,
    }


def collect_local_inference_procs(
    *,
    proc_root: Path = Path("/proc"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    now: float | None = None,
    sample_cache: dict[tuple[str, int, int], tuple[float, float]] | None = None,
) -> dict[str, Any]:
    """Collect the live cgroup process tree for `local-inference.slice`."""
    return collect_mypai_procs(
        slice_name=LOCAL_INFERENCE_SLICE,
        proc_root=proc_root,
        cgroup_root=cgroup_root,
        now=now,
        sample_cache=sample_cache,
    )


def _read_sysfs_text(path: Path) -> str | None:
    try:
        val = path.read_text(encoding="utf-8", errors="ignore").strip()
        return val if val else None
    except OSError:
        return None


def _read_sysfs_int(path: Path) -> int | None:
    raw = _read_sysfs_text(path)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _classify_gpu(
    vendor_id: str | None,
    device_id: str | None,
    *,
    product_name: str | None = None,
    vram_total_bytes: int | None = None,
) -> tuple[str, str]:
    """Resolve human-readable GPU name and role (`dgpu` or `igpu`) purely from PCI/sysfs metadata."""
    v = (vendor_id or "").lower()
    d = (device_id or "").lower()
    known = _KNOWN_GPU_PCI_IDS.get((v, d))
    if known is not None:
        return known

    role = "dgpu"
    if v == "0x1002":
        if d.startswith(("0x15", "0x16")):
            role = "igpu"
    elif v == "0x8086":
        if vram_total_bytes is None or vram_total_bytes < 4 * 1024**3:
            role = "igpu"

    if product_name:
        return product_name, role

    vendor_label = {
        "0x1002": "AMD GPU",
        "0x10de": "NVIDIA GPU",
        "0x8086": "Intel GPU",
    }.get(v, "GPU")
    suffix = f" ({d})" if d else ""
    return f"{vendor_label}{suffix}", role


def _read_gpu_hwmon_temps(device_dir: Path) -> tuple[float | None, float | None]:
    """Read edge and junction temperatures in Celsius from sysfs hwmon without subprocesses."""
    hwmon_root = device_dir / "hwmon"
    if not hwmon_root.is_dir():
        return None, None

    temp_edge: float | None = None
    temp_junction: float | None = None
    fallback_temp1: float | None = None

    try:
        hwmon_dirs = sorted(hwmon_root.iterdir(), key=lambda p: p.name)
    except OSError:
        return None, None

    for hdir in hwmon_dirs:
        if not hdir.is_dir():
            continue
        try:
            entries = sorted(hdir.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for entry in entries:
            m = _TEMP_LABEL_RE.match(entry.name)
            if not m:
                continue
            label = (_read_sysfs_text(entry) or "").lower()
            raw_val = _read_sysfs_int(hdir / f"temp{m.group(1)}_input")
            if raw_val is None:
                continue
            celsius = round(raw_val / 1000.0, 1)
            if label == "edge" and temp_edge is None:
                temp_edge = celsius
            elif label in ("junction", "hotspot") and temp_junction is None:
                temp_junction = celsius
        if fallback_temp1 is None:
            raw_t1 = _read_sysfs_int(hdir / "temp1_input")
            if raw_t1 is not None:
                fallback_temp1 = round(raw_t1 / 1000.0, 1)

    if temp_edge is None and fallback_temp1 is not None:
        temp_edge = fallback_temp1
    return temp_edge, temp_junction


def _read_gpu_pci_slot(device_dir: Path) -> str | None:
    """Resolve normalized lowercase PCI slot (e.g. ``0000:03:00.0``) from sysfs device."""
    uevent = _read_sysfs_text(device_dir / "uevent")
    if uevent:
        for line in uevent.splitlines():
            if line.startswith("PCI_SLOT_NAME="):
                slot = line.split("=", 1)[1].strip().lower()
                if slot:
                    return slot
    try:
        resolved_name = device_dir.resolve().name.lower()
        if _PCI_SLOT_RE.match(resolved_name):
            return resolved_name
    except OSError:
        pass
    return None


def collect_gpu_telemetry(*, drm_root: Path = Path("/sys/class/drm")) -> list[dict[str, Any]]:
    """Read GPU VRAM, GTT, utilization, and temperatures directly from Linux sysfs (<1 ms, zero ioctls)."""
    if not drm_root.is_dir():
        return []

    cards: list[tuple[int, Path]] = []
    try:
        for entry in drm_root.iterdir():
            m = _CARD_NAME_RE.match(entry.name)
            if m:
                cards.append((int(m.group(1)), entry))
    except OSError:
        return []

    cards.sort(key=lambda item: item[0])
    gpus: list[dict[str, Any]] = []
    for _idx, card_path in cards:
        device_dir = card_path / "device"
        if not device_dir.is_dir():
            continue
        vendor_id = _read_sysfs_text(device_dir / "vendor")
        device_id = _read_sysfs_text(device_dir / "device")
        vram_used = _read_sysfs_int(device_dir / "mem_info_vram_used")
        vram_total = _read_sysfs_int(device_dir / "mem_info_vram_total")
        gtt_used = _read_sysfs_int(device_dir / "mem_info_gtt_used")
        gtt_total = _read_sysfs_int(device_dir / "mem_info_gtt_total")
        gpu_busy = _read_sysfs_int(device_dir / "gpu_busy_percent")
        product_name = _read_sysfs_text(device_dir / "product_name")
        if vendor_id is None and device_id is None and vram_total is None:
            continue

        temp_edge, temp_junction = _read_gpu_hwmon_temps(device_dir)
        name, role = _classify_gpu(
            vendor_id,
            device_id,
            product_name=product_name,
            vram_total_bytes=vram_total,
        )
        pci_slot = _read_gpu_pci_slot(device_dir)
        gpus.append(
            {
                "card": card_path.name,
                "name": name,
                "role": role,
                "pci_slot": pci_slot,
                "vendor_id": vendor_id,
                "device_id": device_id,
                "vram_used_bytes": vram_used,
                "vram_total_bytes": vram_total,
                "vram_used_mib": round(vram_used / (1024 * 1024), 1)
                if vram_used is not None
                else None,
                "vram_total_mib": round(vram_total / (1024 * 1024), 1)
                if vram_total is not None
                else None,
                "gtt_used_bytes": gtt_used,
                "gtt_total_bytes": gtt_total,
                "gtt_used_mib": round(gtt_used / (1024 * 1024), 1)
                if gtt_used is not None
                else None,
                "gtt_total_mib": round(gtt_total / (1024 * 1024), 1)
                if gtt_total is not None
                else None,
                "gpu_busy_percent": gpu_busy,
                "temp_edge_c": temp_edge,
                "temp_junction_c": temp_junction,
            }
        )
    return gpus


def _parse_drm_size_bytes(raw: str | None) -> int | None:
    """Parse Linux DRM fdinfo memory values (e.g. ``132752 KiB``, ``2 MiB``, ``4096``) to bytes."""
    if not raw:
        return None
    m = _DRM_MEM_RE.match(raw.strip())
    if not m:
        return None
    try:
        value = float(m.group(1))
    except ValueError:
        return None
    unit = m.group(2).lower()
    mult = _DRM_SIZE_UNITS.get(unit)
    if mult is None:
        return None
    return max(0, int(round(value * mult)))


def _build_drm_device_lookup(
    drm_root: Path,
    gpus: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Map PCI slot names and ``/dev/dri/{cardN,renderDM}`` nodes to GPU metadata."""
    by_slot: dict[str, dict[str, Any]] = {}
    by_dev: dict[str, dict[str, Any]] = {}
    by_resolved_dev: dict[Path, dict[str, Any]] = {}

    for g in gpus:
        card_name = str(g.get("card") or "")
        slot = str(g.get("pci_slot") or "").strip().lower() or None
        info = {
            "card": card_name or None,
            "role": str(g.get("role") or "unknown"),
            "name": str(g.get("name") or card_name or "GPU"),
            "pci_slot": slot,
        }
        if slot:
            by_slot[slot] = info
        if card_name:
            by_dev[f"/dev/dri/{card_name}"] = info
            by_dev[card_name] = info
            dev_dir = drm_root / card_name / "device"
            try:
                if dev_dir.exists():
                    by_resolved_dev[dev_dir.resolve()] = info
            except OSError:
                pass

    if drm_root.is_dir():
        try:
            entries = sorted(drm_root.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []
        for entry in entries:
            if not _RENDER_NAME_RE.match(entry.name):
                continue
            dev_dir = entry / "device"
            if not dev_dir.is_dir():
                continue
            slot = _read_gpu_pci_slot(dev_dir)
            matched = by_slot.get(slot) if slot else None
            if matched is None:
                try:
                    matched = by_resolved_dev.get(dev_dir.resolve())
                except OSError:
                    matched = None
            if matched is not None:
                by_dev[f"/dev/dri/{entry.name}"] = matched
                by_dev[entry.name] = matched

    return by_slot, by_dev


def _read_proc_identity(
    pid: int,
    *,
    proc_root: Path = Path("/proc"),
) -> tuple[str, str, str, str]:
    """Return ``(comm, cmdline, unit, group)`` for a process."""
    pdir = proc_root / str(pid)
    comm = ""
    try:
        comm = (pdir / "comm").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pass

    cmdline = comm
    try:
        raw_cmd = (pdir / "cmdline").read_bytes()
        if raw_cmd:
            parts = [p.decode("utf-8", errors="replace") for p in raw_cmd.split(b"\x00") if p]
            if parts:
                cmdline = " ".join(parts)
                if not comm:
                    comm = Path(parts[0]).name
    except OSError:
        pass

    if not comm:
        comm = f"pid-{pid}"
    if not cmdline:
        cmdline = comm

    cg_text = ""
    try:
        cg_text = (pdir / "cgroup").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        pass
    unit = _extract_unit_from_cgroup(cg_text) if cg_text else "unknown"
    is_local_inference = LOCAL_INFERENCE_SLICE in cg_text or (
        unit.startswith("local-") and unit.endswith(".service")
    )
    group = "local-inference" if is_local_inference else "desktop"
    return comm, cmdline[:240], unit, group


@dataclass
class _DrmAccum:
    pid: int
    gpu_info: dict[str, Any]
    vram_bytes: int = 0
    gtt_bytes: int = 0
    client_ids: list[str] = field(default_factory=list)


def collect_drm_process_memory(
    *,
    proc_root: Path = Path("/proc"),
    drm_root: Path = Path("/sys/class/drm"),
    gpus: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Parse ``/proc/<pid>/fdinfo/*`` for per-process DRM VRAM and GTT usage.

    Deduplicates shared DRM handles by ``(gpu, drm-client-id)`` (both duplicate FDs
    within a process and inherited FDs across child processes), attributes memory to
    ``dgpu`` vs. ``igpu`` via ``drm-pdev`` or ``/dev/dri/*`` fd symlinks, and groups
    processes into ``local-inference`` services vs. ``desktop`` apps.
    """
    gpu_list = collect_gpu_telemetry(drm_root=drm_root) if gpus is None else gpus
    by_slot, by_dev = _build_drm_device_lookup(drm_root, gpu_list)

    pids: list[int] = []
    if proc_root.is_dir():
        try:
            for entry in proc_root.iterdir():
                if entry.name.isdigit() and entry.is_dir():
                    pids.append(int(entry.name))
        except OSError:
            pids = []
    pids.sort()

    seen_clients: set[tuple[str, str]] = set()
    accum: dict[tuple[int, str], _DrmAccum] = {}

    for pid in pids:
        fdinfo_dir = proc_root / str(pid) / "fdinfo"
        try:
            fd_entries = sorted(
                fdinfo_dir.iterdir(),
                key=lambda p: (0, int(p.name)) if p.name.isdigit() else (1, p.name),
            )
        except OSError:
            continue

        for fd_file in fd_entries:
            try:
                content = fd_file.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if "drm-" not in content:
                continue

            kv: dict[str, str] = {}
            for line in content.splitlines():
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                key_l = k.strip().lower()
                if key_l.startswith("drm-"):
                    kv[key_l] = v.strip()

            vram_raw = (
                kv.get("drm-memory-vram") or kv.get("drm-resident-vram") or kv.get("drm-total-vram")
            )
            gtt_raw = (
                kv.get("drm-memory-gtt") or kv.get("drm-resident-gtt") or kv.get("drm-total-gtt")
            )
            client_id = kv.get("drm-client-id")
            pdev = kv.get("drm-pdev", "").lower() or None

            if vram_raw is None and gtt_raw is None and client_id is None and pdev is None:
                continue

            vram_bytes = _parse_drm_size_bytes(vram_raw) or 0
            gtt_bytes = _parse_drm_size_bytes(gtt_raw) or 0

            gpu_info: dict[str, Any] | None = by_slot.get(pdev) if pdev else None
            if gpu_info is None:
                fd_link = proc_root / str(pid) / "fd" / fd_file.name
                try:
                    target = os.readlink(fd_link)
                except OSError:
                    target = ""
                if target:
                    gpu_info = by_dev.get(target) or by_dev.get(Path(target).name)

            if gpu_info is None:
                gpu_info = {
                    "card": None,
                    "role": "unknown",
                    "name": "Unknown GPU",
                    "pci_slot": pdev,
                }

            gpu_key = str(gpu_info.get("pci_slot") or gpu_info.get("card") or "unknown")
            if client_id:
                dedup_key = (gpu_key, client_id)
                if dedup_key in seen_clients:
                    continue
                seen_clients.add(dedup_key)

            bucket_key = (pid, gpu_key)
            bucket = accum.get(bucket_key)
            if bucket is None:
                bucket = _DrmAccum(pid=pid, gpu_info=gpu_info)
                accum[bucket_key] = bucket
            bucket.vram_bytes += vram_bytes
            bucket.gtt_bytes += gtt_bytes
            if client_id and client_id not in bucket.client_ids:
                bucket.client_ids.append(client_id)

    identity_cache: dict[int, tuple[str, str, str, str]] = {}
    entries: list[dict[str, Any]] = []
    for (_pid, _gpu_key), bucket in accum.items():
        vram_b = bucket.vram_bytes
        gtt_b = bucket.gtt_bytes
        if vram_b == 0 and gtt_b == 0:
            continue
        pid = bucket.pid
        ident = identity_cache.get(pid)
        if ident is None:
            ident = _read_proc_identity(pid, proc_root=proc_root)
            identity_cache[pid] = ident
        comm, cmdline, unit, group = ident
        gpu_info = bucket.gpu_info
        entries.append(
            {
                "pid": pid,
                "comm": comm,
                "cmdline": cmdline,
                "unit": unit,
                "group": group,
                "card": gpu_info["card"],
                "gpu_role": gpu_info["role"],
                "gpu_name": gpu_info["name"],
                "pci_slot": gpu_info["pci_slot"],
                "client_ids": sorted(
                    bucket.client_ids,
                    key=lambda cid: (0, int(cid)) if cid.isdigit() else (1, cid),
                ),
                "vram_bytes": vram_b,
                "vram_mib": round(vram_b / (1024 * 1024), 1),
                "gtt_bytes": gtt_b,
                "gtt_mib": round(gtt_b / (1024 * 1024), 1),
            }
        )

    entries.sort(
        key=lambda e: (-(int(e["vram_bytes"]) + int(e["gtt_bytes"])), int(e["pid"]), str(e["card"]))
    )

    by_group: dict[str, list[dict[str, Any]]] = {
        "local-inference": [],
        "desktop": [],
    }
    by_gpu: dict[str, dict[str, Any]] = {}

    def _empty_gpu_bucket() -> dict[str, Any]:
        return {
            "vram_bytes": 0,
            "vram_mib": 0.0,
            "gtt_bytes": 0,
            "gtt_mib": 0.0,
            "process_count": 0,
            "by_group": {
                "local-inference": {
                    "vram_bytes": 0,
                    "vram_mib": 0.0,
                    "gtt_bytes": 0,
                    "gtt_mib": 0.0,
                    "process_count": 0,
                },
                "desktop": {
                    "vram_bytes": 0,
                    "vram_mib": 0.0,
                    "gtt_bytes": 0,
                    "gtt_mib": 0.0,
                    "process_count": 0,
                },
            },
        }

    for g in gpu_list:
        role_k = str(g.get("role") or "unknown")
        by_gpu.setdefault(role_k, _empty_gpu_bucket())

    for e in entries:
        grp = str(e["group"])
        by_group.setdefault(grp, []).append(e)
        role_k = str(e["gpu_role"] or "unknown")
        g_bucket = by_gpu.setdefault(role_k, _empty_gpu_bucket())
        g_bucket["vram_bytes"] += int(e["vram_bytes"])
        g_bucket["gtt_bytes"] += int(e["gtt_bytes"])
        g_bucket["process_count"] += 1
        grp_bucket = g_bucket["by_group"].setdefault(
            grp,
            {
                "vram_bytes": 0,
                "vram_mib": 0.0,
                "gtt_bytes": 0,
                "gtt_mib": 0.0,
                "process_count": 0,
            },
        )
        grp_bucket["vram_bytes"] += int(e["vram_bytes"])
        grp_bucket["gtt_bytes"] += int(e["gtt_bytes"])
        grp_bucket["process_count"] += 1

    for g_bucket in by_gpu.values():
        g_bucket["vram_mib"] = round(g_bucket["vram_bytes"] / (1024 * 1024), 1)
        g_bucket["gtt_mib"] = round(g_bucket["gtt_bytes"] / (1024 * 1024), 1)
        for grp_bucket in g_bucket["by_group"].values():
            grp_bucket["vram_mib"] = round(grp_bucket["vram_bytes"] / (1024 * 1024), 1)
            grp_bucket["gtt_mib"] = round(grp_bucket["gtt_bytes"] / (1024 * 1024), 1)

    total_vram_bytes = sum(int(e["vram_bytes"]) for e in entries)
    total_gtt_bytes = sum(int(e["gtt_bytes"]) for e in entries)
    return {
        "ok": True,
        "processes": entries,
        "by_group": by_group,
        "by_gpu": by_gpu,
        "summary": {
            "total_processes": len(entries),
            "local_inference_processes": len(by_group["local-inference"]),
            "desktop_processes": len(by_group["desktop"]),
            "total_vram_bytes": total_vram_bytes,
            "total_vram_mib": round(total_vram_bytes / (1024 * 1024), 1),
            "total_gtt_bytes": total_gtt_bytes,
            "total_gtt_mib": round(total_gtt_bytes / (1024 * 1024), 1),
        },
    }


def _dropin_disables_freeze(dropin_path: Path) -> bool:
    try:
        content = dropin_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if "SYSTEMD_SLEEP_FREEZE_USER_SESSIONS=false" in line.replace(" ", ""):
            return True
    return False


def collect_s3_hook_status(
    *,
    script_path: Path = S3_SLEEP_HOOK_SCRIPT,
    systemd_system_dir: Path = S3_SYSTEMD_SYSTEM_DIR,
    marker_dir: Path | None = None,
) -> dict[str, Any]:
    """Inspect S3 Strata VRAM-reclaim sleep hook, freeze drop-ins, and reclaim marker status."""
    installed = script_path.is_file()
    executable = bool(installed and os.access(script_path, os.X_OK))

    ok_count = 0
    for svc in S3_FREEZE_DROPIN_SERVICES:
        override = systemd_system_dir / f"{svc}.service.d" / "override.conf"
        if _dropin_disables_freeze(override):
            ok_count += 1
    checked_count = len(S3_FREEZE_DROPIN_SERVICES)

    resolved_marker_dir = marker_dir
    if resolved_marker_dir is None:
        xdg_rt = os.environ.get("XDG_RUNTIME_DIR", "").strip()
        base_rt = Path(xdg_rt) if xdg_rt else Path(f"/run/user/{os.getuid()}")
        resolved_marker_dir = base_rt / "local-inference"

    marker_file = resolved_marker_dir / "strata-reclaimed"
    marker_present = marker_file.is_file()
    last_reclaim_ts: str | None = None
    if marker_present:
        try:
            text = marker_file.read_text(encoding="utf-8", errors="ignore").strip()
            if text and len(text) <= 64 and ("T" in text or text.isdigit()):
                if text.isdigit():
                    last_reclaim_ts = (
                        datetime.fromtimestamp(int(text), tz=timezone.utc)
                        .isoformat()
                        .replace("+00:00", "Z")
                    )
                else:
                    last_reclaim_ts = text
            else:
                mtime = marker_file.stat().st_mtime
                last_reclaim_ts = (
                    datetime.fromtimestamp(mtime, tz=timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z")
                )
        except OSError:
            last_reclaim_ts = None

    return {
        "installed": installed,
        "executable": executable,
        "script_path": str(script_path),
        "freeze_dropin_ok": ok_count == checked_count,
        "freeze_dropin_checked": checked_count,
        "freeze_dropin_ok_count": ok_count,
        "marker_dir": str(resolved_marker_dir),
        "marker_present": marker_present,
        "last_reclaim_ts": last_reclaim_ts,
    }


def collect_inference_host(
    *,
    drm_root: Path = Path("/sys/class/drm"),
    proc_root: Path = Path("/proc"),
    script_path: Path = S3_SLEEP_HOOK_SCRIPT,
    systemd_system_dir: Path = S3_SYSTEMD_SYSTEM_DIR,
    marker_dir: Path | None = None,
) -> dict[str, Any]:
    """Assemble pure-sysfs GPU telemetry, DRM process memory, and S3 sleep hook status for `GET /v1/inference-host`."""
    gpus = collect_gpu_telemetry(drm_root=drm_root)
    return {
        "ok": True,
        "collected_at": _iso_now(),
        "gpus": gpus,
        "drm_processes": collect_drm_process_memory(
            proc_root=proc_root,
            drm_root=drm_root,
            gpus=gpus,
        ),
        "s3_hook": collect_s3_hook_status(
            script_path=script_path,
            systemd_system_dir=systemd_system_dir,
            marker_dir=marker_dir,
        ),
    }


_GIB = 1024**3
_WHOLE_DISK_RE = re.compile(r"^(?:nvme\d+n\d+|sd[a-z]+|vd[a-z]+|hd[a-z]+|mmcblk\d+)$")
_IGNORED_NET_PREFIXES: tuple[str, ...] = ("lo", "veth", "docker", "br-", "virbr")
_CPU_HWMON_DRIVERS: frozenset[str] = frozenset({"k10temp", "coretemp", "zenpower", "cpu_thermal"})
_CPU_STAT_CACHE: dict[str, tuple[int, int]] = {}
_IO_RATE_CACHE: dict[str, tuple[float, int, int]] = {}


def classify_remaining_percent(remaining_pct: float | None) -> str:
    """Classify inverse remaining-% color ramp: >30% calm, <=30% amber, <=10% rose."""
    if remaining_pct is None:
        return "neutral"
    try:
        pct = float(remaining_pct)
    except (TypeError, ValueError):
        return "neutral"
    if pct <= 10.0:
        return "rose"
    if pct <= 30.0:
        return "amber"
    return "calm"


def collect_reclaimable_memory(
    *,
    proc_root: Path = Path("/proc"),
    arcstats_path: Path | None = None,
) -> dict[str, Any]:
    """Compute host reclaimable-free RAM = ``MemAvailable + max(0, arc_size - arc_c_min)``.

    Fail-soft when ZFS is absent (``zfs_arc_reclaimable_bytes = 0``).
    """
    mem_total_bytes = 0
    mem_available_bytes = 0
    mem_free_bytes = 0
    has_available = False

    try:
        meminfo_text = (proc_root / "meminfo").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        meminfo_text = ""

    for raw_line in meminfo_text.splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue
        key, rest = line.split(":", 1)
        tokens = rest.strip().split()
        if not tokens or not tokens[0].isdigit():
            continue
        val_bytes = int(tokens[0]) * 1024
        if key == "MemTotal":
            mem_total_bytes = val_bytes
        elif key == "MemAvailable":
            mem_available_bytes = val_bytes
            has_available = True
        elif key == "MemFree":
            mem_free_bytes = val_bytes

    if not has_available:
        mem_available_bytes = mem_free_bytes

    eff_arcstats = (
        arcstats_path
        if arcstats_path is not None
        else proc_root / "spl" / "kstat" / "zfs" / "arcstats"
    )
    zfs_present = False
    arc_size_bytes = 0
    arc_c_min_bytes = 0
    try:
        arc_text = eff_arcstats.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        arc_text = ""

    for raw_line in arc_text.splitlines():
        parts = raw_line.strip().split()
        if len(parts) < 3 or not parts[2].isdigit():
            continue
        if parts[0] == "size":
            arc_size_bytes = int(parts[2])
            zfs_present = True
        elif parts[0] == "c_min":
            arc_c_min_bytes = int(parts[2])

    zfs_reclaimable_bytes = max(0, arc_size_bytes - arc_c_min_bytes) if zfs_present else 0
    raw_free = mem_available_bytes + zfs_reclaimable_bytes
    reclaimable_free_bytes = min(mem_total_bytes, raw_free) if mem_total_bytes > 0 else raw_free
    remaining_pct = (
        round((reclaimable_free_bytes / mem_total_bytes) * 100.0, 1)
        if mem_total_bytes > 0
        else None
    )

    return {
        "total_bytes": mem_total_bytes,
        "available_bytes": mem_available_bytes,
        "zfs_present": zfs_present,
        "zfs_arc_size_bytes": arc_size_bytes,
        "zfs_arc_c_min_bytes": arc_c_min_bytes,
        "zfs_arc_reclaimable_bytes": zfs_reclaimable_bytes,
        "reclaimable_free_bytes": reclaimable_free_bytes,
        "reclaimable_free_gib": round(reclaimable_free_bytes / _GIB, 2),
        "total_gib": round(mem_total_bytes / _GIB, 2),
        "remaining_pct": remaining_pct,
        "color_class": classify_remaining_percent(remaining_pct),
    }


def _read_cpu_temp_celsius(hwmon_root: Path = Path("/sys/class/hwmon")) -> float | None:
    if not hwmon_root.is_dir():
        return None
    try:
        hdirs = sorted(hwmon_root.iterdir(), key=lambda p: p.name)
    except OSError:
        return None

    for hdir in hdirs:
        if not hdir.is_dir():
            continue
        drv = (_read_sysfs_text(hdir / "name") or "").lower()
        if drv not in _CPU_HWMON_DRIVERS:
            continue
        fallback: float | None = None
        try:
            entries = sorted(hdir.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for entry in entries:
            m = _TEMP_LABEL_RE.match(entry.name)
            if not m:
                continue
            label = (_read_sysfs_text(entry) or "").lower()
            raw = _read_sysfs_int(hdir / f"temp{m.group(1)}_input")
            if raw is None:
                continue
            deg = round(raw / 1000.0, 1)
            if label in ("tctl", "tdie", "package id 0"):
                return deg
            if fallback is None:
                fallback = deg
        if fallback is not None:
            return fallback
        raw_t1 = _read_sysfs_int(hdir / "temp1_input")
        if raw_t1 is not None:
            return round(raw_t1 / 1000.0, 1)
    return None


def collect_cpu_metrics(
    *,
    proc_root: Path = Path("/proc"),
    hwmon_root: Path = Path("/sys/class/hwmon"),
    sample_cache: dict[str, tuple[int, int]] | None = None,
) -> dict[str, Any]:
    """Read host CPU% from ``/proc/stat`` deltas and CPU package temperature from hwmon."""
    cache = _CPU_STAT_CACHE if sample_cache is None else sample_cache
    cpu_percent: float | None = None
    try:
        stat_text = (proc_root / "stat").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        stat_text = ""

    for line in stat_text.splitlines():
        if not line.startswith("cpu "):
            continue
        parts = line.split()[1:]
        if len(parts) >= 4 and all(p.isdigit() for p in parts[:4]):
            vals = [int(p) for p in parts if p.isdigit()]
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
            total = sum(vals)
            key = str(proc_root)
            prev = cache.get(key)
            cache[key] = (total, idle)
            if prev is not None:
                d_total = total - prev[0]
                d_idle = max(0, idle - prev[1])
                if d_total > 0:
                    busy = max(0, min(d_total, d_total - d_idle))
                    cpu_percent = round((busy / d_total) * 100.0, 1)
                else:
                    cpu_percent = 0.0
        break

    return {
        "cpu_percent": cpu_percent,
        "temp_c": _read_cpu_temp_celsius(hwmon_root),
    }


def collect_gpu_remaining_metrics(
    *,
    drm_root: Path = Path("/sys/class/drm"),
    gpus: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute iGPU & dGPU remaining GiB, remaining %, and inverse color ramp class."""
    gpu_list = collect_gpu_telemetry(drm_root=drm_root) if gpus is None else gpus
    by_role: dict[str, dict[str, Any] | None] = {"igpu": None, "dgpu": None}
    entries: list[dict[str, Any]] = []

    for g in gpu_list:
        role = str(g.get("role") or "dgpu")
        vram_total = g.get("vram_total_bytes")
        vram_used = g.get("vram_used_bytes")
        gtt_total = g.get("gtt_total_bytes")
        gtt_used = g.get("gtt_used_bytes")

        use_vram = isinstance(vram_total, int) and vram_total > 0 and isinstance(vram_used, int)
        total_b = vram_total if use_vram else gtt_total
        used_b = vram_used if use_vram else gtt_used

        remaining_bytes: int | None = None
        remaining_gib: float | None = None
        total_gib: float | None = None
        remaining_pct: float | None = None
        if isinstance(total_b, int) and total_b > 0 and isinstance(used_b, int) and used_b >= 0:
            remaining_bytes = max(0, total_b - used_b)
            remaining_gib = round(remaining_bytes / _GIB, 2)
            total_gib = round(total_b / _GIB, 2)
            remaining_pct = round((remaining_bytes / total_b) * 100.0, 1)

        temp_c = g.get("temp_edge_c")
        if temp_c is None:
            temp_c = g.get("temp_junction_c")

        item = {
            "card": g.get("card"),
            "name": g.get("name"),
            "role": role,
            "busy_percent": g.get("gpu_busy_percent"),
            "temp_c": temp_c,
            "total_bytes": total_b,
            "used_bytes": used_b,
            "remaining_bytes": remaining_bytes,
            "remaining_gib": remaining_gib,
            "total_gib": total_gib,
            "remaining_pct": remaining_pct,
            "color_class": classify_remaining_percent(remaining_pct),
        }
        entries.append(item)
        if role in by_role and by_role[role] is None:
            by_role[role] = item

    return {
        "igpu": by_role["igpu"],
        "dgpu": by_role["dgpu"],
        "gpus": entries,
    }


def collect_net_disk_rates(
    *,
    proc_root: Path = Path("/proc"),
    now: float | None = None,
    sample_cache: dict[str, tuple[float, int, int]] | None = None,
) -> dict[str, Any]:
    """Compute host network RX/TX and whole-disk Read/Write throughput (bytes/sec)."""
    cache = _IO_RATE_CACHE if sample_cache is None else sample_cache
    ts = time.monotonic() if now is None else float(now)

    net_rx = 0
    net_tx = 0
    try:
        net_text = (proc_root / "net" / "dev").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        net_text = ""

    for raw_line in net_text.splitlines():
        if ":" not in raw_line:
            continue
        iface, rest = raw_line.split(":", 1)
        iface = iface.strip()
        if not iface or any(iface == p or iface.startswith(p) for p in _IGNORED_NET_PREFIXES):
            continue
        fields = rest.split()
        if len(fields) >= 9 and fields[0].isdigit() and fields[8].isdigit():
            net_rx += int(fields[0])
            net_tx += int(fields[8])

    disk_read = 0
    disk_write = 0
    try:
        disk_text = (proc_root / "diskstats").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        disk_text = ""

    for raw_line in disk_text.splitlines():
        fields = raw_line.split()
        if len(fields) < 10:
            continue
        if not _WHOLE_DISK_RE.match(fields[2]):
            continue
        if fields[5].isdigit() and fields[9].isdigit():
            disk_read += int(fields[5]) * 512
            disk_write += int(fields[9]) * 512

    net_key = f"net:{proc_root}"
    disk_key = f"disk:{proc_root}"

    net_rx_bps = 0.0
    net_tx_bps = 0.0
    prev_net = cache.get(net_key)
    cache[net_key] = (ts, net_rx, net_tx)
    if prev_net is not None:
        dt = ts - prev_net[0]
        if dt > 0.0:
            net_rx_bps = round(max(0, net_rx - prev_net[1]) / dt, 1)
            net_tx_bps = round(max(0, net_tx - prev_net[2]) / dt, 1)

    disk_read_bps = 0.0
    disk_write_bps = 0.0
    prev_disk = cache.get(disk_key)
    cache[disk_key] = (ts, disk_read, disk_write)
    if prev_disk is not None:
        dt = ts - prev_disk[0]
        if dt > 0.0:
            disk_read_bps = round(max(0, disk_read - prev_disk[1]) / dt, 1)
            disk_write_bps = round(max(0, disk_write - prev_disk[2]) / dt, 1)

    return {
        "net_rx_bytes": net_rx,
        "net_tx_bytes": net_tx,
        "net_rx_bps": net_rx_bps,
        "net_tx_bps": net_tx_bps,
        "disk_read_bytes": disk_read,
        "disk_write_bytes": disk_write,
        "disk_read_bps": disk_read_bps,
        "disk_write_bps": disk_write_bps,
    }


def collect_host_metrics(
    *,
    proc_root: Path = Path("/proc"),
    drm_root: Path = Path("/sys/class/drm"),
    hwmon_root: Path = Path("/sys/class/hwmon"),
    arcstats_path: Path | None = None,
    now: float | None = None,
    cpu_sample_cache: dict[str, tuple[int, int]] | None = None,
    io_sample_cache: dict[str, tuple[float, int, int]] | None = None,
) -> dict[str, Any]:
    """Assemble strictly non-PII numeric host hardware telemetry (RAM+ZFS ARC, CPU, iGPU/dGPU, Net/Disk)."""
    cpu = collect_cpu_metrics(
        proc_root=proc_root,
        hwmon_root=hwmon_root,
        sample_cache=cpu_sample_cache,
    )
    ram = collect_reclaimable_memory(proc_root=proc_root, arcstats_path=arcstats_path)
    gpu_rem = collect_gpu_remaining_metrics(drm_root=drm_root)
    io = collect_net_disk_rates(proc_root=proc_root, now=now, sample_cache=io_sample_cache)
    return {
        "ok": True,
        "collected_at": _iso_now(),
        "cpu": cpu,
        "ram": ram,
        "igpu": gpu_rem["igpu"],
        "dgpu": gpu_rem["dgpu"],
        "gpus": gpu_rem["gpus"],
        "io": io,
    }
