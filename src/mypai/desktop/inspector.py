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
_TEMP_LABEL_RE = re.compile(r"^temp(\d+)_label$")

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


def collect_local_inference_procs(
    *,
    proc_root: Path = Path("/proc"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
) -> dict[str, Any]:
    """Collect the live cgroup process tree for `local-inference.slice`."""
    return collect_mypai_procs(
        slice_name=LOCAL_INFERENCE_SLICE,
        proc_root=proc_root,
        cgroup_root=cgroup_root,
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


def collect_gpu_telemetry(*, drm_root: Path = Path("/sys/class/drm")) -> list[dict[str, Any]]:
    """Read GPU VRAM, utilization, and temperatures directly from Linux sysfs (<1 ms, zero ioctls)."""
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
        gpus.append(
            {
                "card": card_path.name,
                "name": name,
                "role": role,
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
                "gpu_busy_percent": gpu_busy,
                "temp_edge_c": temp_edge,
                "temp_junction_c": temp_junction,
            }
        )
    return gpus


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
    script_path: Path = S3_SLEEP_HOOK_SCRIPT,
    systemd_system_dir: Path = S3_SYSTEMD_SYSTEM_DIR,
    marker_dir: Path | None = None,
) -> dict[str, Any]:
    """Assemble pure-sysfs GPU telemetry + S3 sleep hook status for `GET /v1/inference-host`."""
    return {
        "ok": True,
        "collected_at": _iso_now(),
        "gpus": collect_gpu_telemetry(drm_root=drm_root),
        "s3_hook": collect_s3_hook_status(
            script_path=script_path,
            systemd_system_dir=systemd_system_dir,
            marker_dir=marker_dir,
        ),
    }
