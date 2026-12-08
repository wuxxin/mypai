"""Host systemd --user (`mypai.target`) and cgroup process tree inspector for mypai-desktop-bridge."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_TARGET = "mypai.target"
DEFAULT_SLICE = "mypai.slice"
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


async def collect_mypai_units(
    *,
    target: str = DEFAULT_TARGET,
    runner: Any = None,
) -> dict[str, Any]:
    """Collect status for `mypai.target`, its sub-targets, slices, timers, and services."""
    exec_fn = runner or _run_systemctl
    rc_dep, out_dep, err_dep = await exec_fn(
        "list-dependencies",
        target,
        "--all",
        "--plain",
        "--no-legend",
    )
    discovered = parse_dependencies_output(out_dep) if rc_dep == 0 else []

    ordered_ids: list[str] = []
    seen: set[str] = set()
    for uid in (*CORE_EXTRA_UNITS, *discovered):
        if uid not in seen:
            seen.add(uid)
            ordered_ids.append(uid)

    if not ordered_ids:
        return {
            "ok": False,
            "collected_at": _iso_now(),
            "target": target,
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
            "target": target,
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
        "target": target,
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


def _find_mypai_slice_cgroup_dir(
    *,
    slice_name: str = DEFAULT_SLICE,
    proc_root: Path = Path("/proc"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
) -> Path | None:
    """Locate `/sys/fs/cgroup/.../mypai.slice` for the current user session."""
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
        if slice_name in rel:
            idx = rel.find(slice_name)
            candidate = cgroup_root / rel[: idx + len(slice_name)]
            if candidate.is_dir():
                return candidate
        # Derive user@<uid>.service parent and check sibling slice_name
        m = re.search(r"(user\.slice/user-\d+\.slice/user@\d+\.service)", rel)
        if m:
            candidate = cgroup_root / m.group(1) / slice_name
            if candidate.is_dir():
                return candidate

    uid = os.getuid()
    fallback = cgroup_root / "user.slice" / f"user-{uid}.slice" / f"user@{uid}.service" / slice_name
    return fallback if fallback.is_dir() else None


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


def _read_proc_entry(pid: int, *, proc_root: Path = Path("/proc")) -> dict[str, Any] | None:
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
    cpu_seconds = round((utime + stime) / max(1, _CLK_TCK), 2)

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
) -> dict[str, Any]:
    """Collect the live process tree for all processes inside `mypai.slice` cgroups."""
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
            "summary": {"total_processes": 0, "total_rss_mib": 0.0, "unit_count": 0},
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

    processes: list[dict[str, Any]] = []
    for pid in sorted(pids):
        entry = _read_proc_entry(pid, proc_root=proc_root)
        if entry is not None:
            processes.append(entry)

    processes.sort(key=lambda p: (str(p["unit"]), int(p["pid"])))
    by_unit: dict[str, dict[str, Any]] = {}
    for p in processes:
        u = str(p["unit"])
        bucket = by_unit.setdefault(u, {"count": 0, "rss_mib": 0.0, "pids": []})
        bucket["count"] += 1
        bucket["rss_mib"] = round(bucket["rss_mib"] + float(p["rss_mib"]), 1)
        bucket["pids"].append(int(p["pid"]))

    total_rss = round(sum(float(p["rss_mib"]) for p in processes), 1)
    return {
        "ok": True,
        "collected_at": _iso_now(),
        "slice": slice_name,
        "cgroup_path": str(slice_dir),
        "summary": {
            "total_processes": len(processes),
            "total_rss_mib": total_rss,
            "unit_count": len(by_unit),
        },
        "processes": processes,
        "tree": build_process_tree(processes),
        "by_unit": by_unit,
    }
