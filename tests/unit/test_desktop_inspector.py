"""Offline unit tests for mypai.desktop.inspector (nested slices, GTT, DRM fdinfo)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from mypai.desktop.inspector import (
    _find_mypai_slice_cgroup_dir,
    _parse_drm_size_bytes,
    _slice_hierarchy_relpath,
    collect_drm_process_memory,
    collect_gpu_telemetry,
    collect_inference_host,
    collect_local_inference_procs,
    collect_mypai_procs,
)


def _write_proc_entry(
    proc_root: Path,
    *,
    pid: int,
    ppid: int,
    comm: str,
    cmdline: str,
    cgroup_rel: str,
    utime: int = 100,
    stime: int = 50,
    starttime: int = 1000,
    rss_kb: int = 20480,
    threads: int = 4,
) -> Path:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    # /proc/<pid>/stat: fields[0]=state ... fields[11]=utime fields[12]=stime ... fields[19]=starttime
    (pdir / "stat").write_text(
        f"{pid} ({comm}) S {ppid} {pid} {pid} 0 -1 0 0 0 0 0 {utime} {stime} 0 0 20 0 {threads} 0 {starttime}\n",
        encoding="utf-8",
    )
    (pdir / "status").write_text(
        f"Name:\t{comm}\nVmRSS:\t{rss_kb} kB\nThreads:\t{threads}\n",
        encoding="utf-8",
    )
    (pdir / "comm").write_text(f"{comm}\n", encoding="utf-8")
    (pdir / "cmdline").write_bytes(cmdline.encode("utf-8"))
    (pdir / "cgroup").write_text(f"0::{cgroup_rel}\n", encoding="utf-8")
    return pdir


def _build_mock_drm_root(drm_root: Path) -> None:
    """Create mock /sys/class/drm with dGPU (card1/renderD128) and iGPU (card2/renderD129)."""
    # Connector dir should be ignored by card scanner
    (drm_root / "card1-DP-1" / "device").mkdir(parents=True)

    # dGPU: RX 7900 XTX
    dgpu_dev = drm_root / "card1" / "device"
    dgpu_hwmon = dgpu_dev / "hwmon" / "hwmon3"
    dgpu_hwmon.mkdir(parents=True)
    (dgpu_dev / "vendor").write_text("0x1002\n", encoding="utf-8")
    (dgpu_dev / "device").write_text("0x744c\n", encoding="utf-8")
    (dgpu_dev / "uevent").write_text(
        "DRIVER=amdgpu\nPCI_ID=1002:744C\nPCI_SLOT_NAME=0000:03:00.0\n",
        encoding="utf-8",
    )
    (dgpu_dev / "mem_info_vram_used").write_text(str(20 * 1024**3) + "\n", encoding="utf-8")
    (dgpu_dev / "mem_info_vram_total").write_text(str(24 * 1024**3) + "\n", encoding="utf-8")
    (dgpu_dev / "mem_info_gtt_used").write_text(str(128 * 1024**2) + "\n", encoding="utf-8")
    (dgpu_dev / "mem_info_gtt_total").write_text(str(60 * 1024**3) + "\n", encoding="utf-8")
    (dgpu_dev / "gpu_busy_percent").write_text("37\n", encoding="utf-8")
    (dgpu_hwmon / "temp1_label").write_text("edge\n", encoding="utf-8")
    (dgpu_hwmon / "temp1_input").write_text("52000\n", encoding="utf-8")
    (dgpu_hwmon / "temp2_label").write_text("junction\n", encoding="utf-8")
    (dgpu_hwmon / "temp2_input").write_text("64500\n", encoding="utf-8")

    # renderD128 -> same PCI slot as card1
    r128_dev = drm_root / "renderD128" / "device"
    r128_dev.mkdir(parents=True)
    (r128_dev / "uevent").write_text("PCI_SLOT_NAME=0000:03:00.0\n", encoding="utf-8")

    # iGPU: Raphael
    igpu_dev = drm_root / "card2" / "device"
    igpu_hwmon = igpu_dev / "hwmon" / "hwmon4"
    igpu_hwmon.mkdir(parents=True)
    (igpu_dev / "vendor").write_text("0x1002\n", encoding="utf-8")
    (igpu_dev / "device").write_text("0x164e\n", encoding="utf-8")
    (igpu_dev / "uevent").write_text(
        "DRIVER=amdgpu\nPCI_ID=1002:164E\nPCI_SLOT_NAME=0000:0a:00.0\n",
        encoding="utf-8",
    )
    (igpu_dev / "mem_info_vram_used").write_text(str(2048 * 1024**2) + "\n", encoding="utf-8")
    (igpu_dev / "mem_info_vram_total").write_text(str(8 * 1024**3) + "\n", encoding="utf-8")
    (igpu_dev / "mem_info_gtt_used").write_text(str(768 * 1024**2) + "\n", encoding="utf-8")
    (igpu_dev / "mem_info_gtt_total").write_text(str(60 * 1024**3) + "\n", encoding="utf-8")
    (igpu_dev / "gpu_busy_percent").write_text("5\n", encoding="utf-8")
    (igpu_hwmon / "temp1_label").write_text("edge\n", encoding="utf-8")
    (igpu_hwmon / "temp1_input").write_text("39000\n", encoding="utf-8")

    # renderD129 -> same PCI slot as card2
    r129_dev = drm_root / "renderD129" / "device"
    r129_dev.mkdir(parents=True)
    (r129_dev / "uevent").write_text("PCI_SLOT_NAME=0000:0a:00.0\n", encoding="utf-8")


def test_slice_hierarchy_relpath() -> None:
    assert _slice_hierarchy_relpath("mypai.slice") == Path("mypai.slice")
    assert _slice_hierarchy_relpath("local-inference.slice") == Path(
        "local.slice/local-inference.slice"
    )
    assert _slice_hierarchy_relpath("a-b-c.slice") == Path("a.slice/a-b.slice/a-b-c.slice")
    assert _slice_hierarchy_relpath("custom.scope") == Path("custom.scope")


def test_find_nested_local_inference_slice_and_top_level_mypai(tmp_path: Path) -> None:
    cg_root = tmp_path / "cgroup"
    proc_root = tmp_path / "proc"
    user_svc = cg_root / "user.slice" / "user-1000.slice" / "user@1000.service"
    mypai_slice = user_svc / "mypai.slice"
    inf_slice = user_svc / "local.slice" / "local-inference.slice"
    custom_nested = user_svc / "custom.slice" / "deep.slice" / "weird-target.slice"
    mypai_slice.mkdir(parents=True)
    inf_slice.mkdir(parents=True)
    custom_nested.mkdir(parents=True)

    # Caller process runs inside mypai.slice (like mypai-desktop-bridge)
    (proc_root / "self").mkdir(parents=True)
    (proc_root / "self" / "cgroup").write_text(
        "0::/user.slice/user-1000.slice/user@1000.service/mypai.slice/mypai-io.slice/mypai-desktop-bridge.service\n",
        encoding="utf-8",
    )

    assert (
        _find_mypai_slice_cgroup_dir(
            slice_name="mypai.slice", proc_root=proc_root, cgroup_root=cg_root
        )
        == mypai_slice
    )
    assert (
        _find_mypai_slice_cgroup_dir(
            slice_name="local-inference.slice", proc_root=proc_root, cgroup_root=cg_root
        )
        == inf_slice
    )
    # Bounded BFS also discovers non-standard nested slices
    assert (
        _find_mypai_slice_cgroup_dir(
            slice_name="weird-target.slice", proc_root=proc_root, cgroup_root=cg_root
        )
        == custom_nested
    )
    assert (
        _find_mypai_slice_cgroup_dir(
            slice_name="missing.slice", proc_root=proc_root, cgroup_root=cg_root
        )
        is None
    )

    # Also verify direct segment resolution when caller itself is in local-inference.slice
    (proc_root / "self" / "cgroup").write_text(
        "0::/user.slice/user-1000.slice/user@1000.service/local.slice/local-inference.slice/local-router.service\n",
        encoding="utf-8",
    )
    assert (
        _find_mypai_slice_cgroup_dir(
            slice_name="local-inference.slice", proc_root=proc_root, cgroup_root=cg_root
        )
        == inf_slice
    )


def test_collect_local_inference_procs_nested_slice_and_cpu_metrics(tmp_path: Path) -> None:
    cg_root = tmp_path / "cgroup"
    proc_root = tmp_path / "proc"
    user_svc = cg_root / "user.slice" / "user-1000.slice" / "user@1000.service"
    inf_slice = user_svc / "local.slice" / "local-inference.slice"

    strata_cg = inf_slice / "local-chat-strata.service"
    tiny_cg = inf_slice / "local-tiny.service"
    strata_cg.mkdir(parents=True)
    tiny_cg.mkdir(parents=True)
    (strata_cg / "cgroup.procs").write_text("501\n502\n", encoding="utf-8")
    (tiny_cg / "cgroup.procs").write_text("601\n", encoding="utf-8")

    (proc_root / "self").mkdir(parents=True)
    (proc_root / "self" / "cgroup").write_text(
        "0::/user.slice/user-1000.slice/user@1000.service/mypai.slice/mypai-desktop-bridge.service\n",
        encoding="utf-8",
    )
    # System uptime = 110.0s, starttime = 1000 ticks (10s @ 100Hz) -> elapsed = 100.0s
    (proc_root / "uptime").write_text("110.00 400.00\n", encoding="utf-8")

    _write_proc_entry(
        proc_root,
        pid=501,
        ppid=1,
        comm="python3",
        cmdline="python3\x00strata-launcher\x00",
        cgroup_rel="/user.slice/user-1000.slice/user@1000.service/local.slice/local-inference.slice/local-chat-strata.service",
        utime=200,
        stime=50,
        starttime=1000,
        rss_kb=102400,
        threads=4,
    )
    _write_proc_entry(
        proc_root,
        pid=502,
        ppid=501,
        comm="strata",
        cmdline="/usr/lib/strata/engine/strata\x00--vision\x00",
        cgroup_rel="/user.slice/user-1000.slice/user@1000.service/local.slice/local-inference.slice/local-chat-strata.service",
        utime=1500,
        stime=500,
        starttime=1000,
        rss_kb=409600,
        threads=16,
    )
    _write_proc_entry(
        proc_root,
        pid=601,
        ppid=1,
        comm="llama-server",
        cmdline="/usr/bin/llama-server\x00--port\x0020081\x00",
        cgroup_rel="/user.slice/user-1000.slice/user@1000.service/local.slice/local-inference.slice/local-tiny.service",
        utime=400,
        stime=100,
        starttime=1000,
        rss_kb=204800,
        threads=8,
    )

    sample_cache: dict[tuple[str, int, int], tuple[float, float]] = {}
    snap1 = collect_local_inference_procs(
        proc_root=proc_root,
        cgroup_root=cg_root,
        now=1000.0,
        sample_cache=sample_cache,
    )
    assert snap1["ok"] is True
    assert snap1["slice"] == "local-inference.slice"
    assert snap1["cgroup_path"] == str(inf_slice)
    assert snap1["summary"]["total_processes"] == 3
    assert snap1["summary"]["unit_count"] == 2
    assert snap1["summary"]["total_rss_mib"] == 700.0
    assert snap1["summary"]["total_threads"] == 28
    assert snap1["summary"]["total_cpu_seconds"] == 27.5
    # First sample uses lifetime average over 100s elapsed: (2.5 + 20.0 + 5.0) / 100 * 100 = 27.5%
    assert snap1["summary"]["total_cpu_percent"] == 27.5

    strata_unit = snap1["by_unit"]["local-chat-strata.service"]
    assert strata_unit["count"] == 2
    assert strata_unit["rss_mib"] == 500.0
    assert strata_unit["threads"] == 20
    assert strata_unit["cpu_seconds"] == 22.5
    assert strata_unit["cpu_percent"] == 22.5
    assert strata_unit["pids"] == [501, 502]

    tiny_unit = snap1["by_unit"]["local-tiny.service"]
    assert tiny_unit["count"] == 1
    assert tiny_unit["rss_mib"] == 200.0
    assert tiny_unit["threads"] == 8
    assert tiny_unit["cpu_seconds"] == 5.0
    assert tiny_unit["cpu_percent"] == 5.0

    # Second sample 2.0s later: PID 502 burns +300 ticks (+3.0 CPU-sec -> 150.0% CPU)
    _write_proc_entry(
        proc_root,
        pid=502,
        ppid=501,
        comm="strata",
        cmdline="/usr/lib/strata/engine/strata\x00--vision\x00",
        cgroup_rel="/user.slice/user-1000.slice/user@1000.service/local.slice/local-inference.slice/local-chat-strata.service",
        utime=1750,
        stime=550,
        starttime=1000,
        rss_kb=409600,
        threads=16,
    )
    snap2 = collect_local_inference_procs(
        proc_root=proc_root,
        cgroup_root=cg_root,
        now=1002.0,
        sample_cache=sample_cache,
    )
    by_pid = {p["pid"]: p for p in snap2["processes"]}
    assert by_pid[502]["cpu_percent"] == 150.0
    assert by_pid[501]["cpu_percent"] == 0.0
    assert by_pid[601]["cpu_percent"] == 0.0
    assert snap2["by_unit"]["local-chat-strata.service"]["cpu_percent"] == 150.0
    assert snap2["summary"]["total_cpu_percent"] == 150.0

    # Missing slice returns clean ok: False with zeroed summary keys
    missing = collect_mypai_procs(
        slice_name="nonexistent.slice",
        proc_root=proc_root,
        cgroup_root=cg_root,
    )
    assert missing["ok"] is False
    assert missing["summary"]["total_threads"] == 0
    assert missing["summary"]["total_cpu_percent"] == 0.0


def test_gpu_telemetry_includes_gtt_and_pci_slot(tmp_path: Path) -> None:
    drm_root = tmp_path / "drm"
    _build_mock_drm_root(drm_root)

    gpus = collect_gpu_telemetry(drm_root=drm_root)
    assert len(gpus) == 2

    dgpu, igpu = gpus[0], gpus[1]
    assert dgpu["card"] == "card1"
    assert dgpu["role"] == "dgpu"
    assert dgpu["pci_slot"] == "0000:03:00.0"
    assert dgpu["vram_used_mib"] == 20480.0
    assert dgpu["vram_total_mib"] == 24576.0
    assert dgpu["gtt_used_bytes"] == 128 * 1024**2
    assert dgpu["gtt_total_bytes"] == 60 * 1024**3
    assert dgpu["gtt_used_mib"] == 128.0
    assert dgpu["gtt_total_mib"] == 61440.0

    assert igpu["card"] == "card2"
    assert igpu["role"] == "igpu"
    assert igpu["pci_slot"] == "0000:0a:00.0"
    assert igpu["gtt_used_bytes"] == 768 * 1024**2
    assert igpu["gtt_total_bytes"] == 60 * 1024**3
    assert igpu["gtt_used_mib"] == 768.0
    assert igpu["gtt_total_mib"] == 61440.0

    # Missing GTT sysfs files should gracefully yield None
    (drm_root / "card2" / "device" / "mem_info_gtt_used").unlink()
    (drm_root / "card2" / "device" / "mem_info_gtt_total").unlink()
    gpus_no_gtt = collect_gpu_telemetry(drm_root=drm_root)
    assert gpus_no_gtt[1]["gtt_used_bytes"] is None
    assert gpus_no_gtt[1]["gtt_total_bytes"] is None
    assert gpus_no_gtt[1]["gtt_used_mib"] is None
    assert gpus_no_gtt[1]["gtt_total_mib"] is None


def test_parse_drm_size_bytes() -> None:
    assert _parse_drm_size_bytes("132752 KiB") == 132752 * 1024
    assert _parse_drm_size_bytes("2 MiB") == 2 * 1024**2
    assert _parse_drm_size_bytes("1.5 GiB") == int(round(1.5 * 1024**3))
    assert _parse_drm_size_bytes("4096 B") == 4096
    assert _parse_drm_size_bytes("0 KiB") == 0
    assert _parse_drm_size_bytes("invalid") is None
    assert _parse_drm_size_bytes(None) is None


def test_collect_drm_process_memory_and_inference_host(tmp_path: Path) -> None:
    drm_root = tmp_path / "drm"
    proc_root = tmp_path / "proc"
    _build_mock_drm_root(drm_root)

    # 1. local-chat-strata on dGPU (0000:03:00.0)
    p_strata = _write_proc_entry(
        proc_root,
        pid=1001,
        ppid=1,
        comm="strata",
        cmdline="/usr/lib/strata/engine/strata\x00--vision\x00",
        cgroup_rel="/user.slice/user-1000.slice/user@1000.service/local.slice/local-inference.slice/local-chat-strata.service",
    )
    (p_strata / "fdinfo").mkdir()
    (p_strata / "fdinfo" / "3").write_text("pos:\t0\nflags:\t0100002\n", encoding="utf-8")
    (p_strata / "fdinfo" / "10").write_text(
        "drm-driver:\tamdgpu\n"
        "drm-client-id:\t42\n"
        "drm-pdev:\t0000:03:00.0\n"
        "drm-memory-vram:\t19000 MiB\n"
        "drm-memory-gtt: \t64 MiB\n",
        encoding="utf-8",
    )

    # 2. local-tiny on iGPU (0000:0a:00.0) — attributed via /proc/<pid>/fd symlink when drm-pdev omitted
    p_tiny = _write_proc_entry(
        proc_root,
        pid=1002,
        ppid=1,
        comm="llama-server",
        cmdline="/usr/bin/llama-server\x00--device\x00Vulkan0\x00",
        cgroup_rel="/user.slice/user-1000.slice/user@1000.service/local.slice/local-inference.slice/local-tiny.service",
    )
    (p_tiny / "fdinfo").mkdir()
    (p_tiny / "fd").mkdir()
    os.symlink("/dev/dri/renderD129", p_tiny / "fd" / "8")
    (p_tiny / "fdinfo" / "8").write_text(
        "drm-driver:\tamdgpu\n"
        "drm-client-id:\t55\n"
        "drm-memory-vram:\t1536 MiB\n"
        "drm-memory-gtt: \t256 MiB\n",
        encoding="utf-8",
    )

    # 3. Desktop app (gnome-shell) on iGPU with duplicate FDs for client 186 + distinct client 191
    p_shell = _write_proc_entry(
        proc_root,
        pid=2001,
        ppid=1,
        comm="gnome-shell",
        cmdline="/usr/bin/gnome-shell\x00",
        cgroup_rel="/user.slice/user-1000.slice/user@1000.service/session.slice/org.gnome.Shell@wayland.service",
    )
    (p_shell / "fdinfo").mkdir()
    for fd_num in ("15", "16", "17"):
        (p_shell / "fdinfo" / fd_num).write_text(
            "drm-driver:\tamdgpu\n"
            "drm-client-id:\t186\n"
            "drm-pdev:\t0000:0a:00.0\n"
            "drm-memory-vram:\t200 MiB\n"
            "drm-memory-gtt: \t100 MiB\n",
            encoding="utf-8",
        )
    (p_shell / "fdinfo" / "19").write_text(
        "drm-driver:\tamdgpu\n"
        "drm-client-id:\t191\n"
        "drm-pdev:\t0000:0A:00.0\n"
        "drm-memory-vram:\t50 MiB\n"
        "drm-memory-gtt: \t20 MiB\n",
        encoding="utf-8",
    )

    # 4. Child desktop process inheriting client-id 186 -> must NOT be double-counted!
    p_child = _write_proc_entry(
        proc_root,
        pid=2005,
        ppid=2001,
        comm="electron-child",
        cmdline="/usr/bin/electron\x00--type=renderer\x00",
        cgroup_rel="/user.slice/user-1000.slice/user@1000.service/app.slice/app-electron.scope",
    )
    (p_child / "fdinfo").mkdir()
    (p_child / "fdinfo" / "40").write_text(
        "drm-driver:\tamdgpu\n"
        "drm-client-id:\t186\n"
        "drm-pdev:\t0000:0a:00.0\n"
        "drm-memory-vram:\t200 MiB\n"
        "drm-memory-gtt: \t100 MiB\n",
        encoding="utf-8",
    )

    # 5. Idle DRM client with 0 VRAM + 0 GTT -> excluded from process list
    p_idle = _write_proc_entry(
        proc_root,
        pid=2010,
        ppid=1,
        comm="idle-drm",
        cmdline="idle-drm\x00",
        cgroup_rel="/user.slice/user-1000.slice/user@1000.service/app.slice/idle.scope",
    )
    (p_idle / "fdinfo").mkdir()
    (p_idle / "fdinfo" / "4").write_text(
        "drm-driver:\tamdgpu\n"
        "drm-client-id:\t999\n"
        "drm-pdev:\t0000:0a:00.0\n"
        "drm-memory-vram:\t0 KiB\n"
        "drm-memory-gtt: \t0 KiB\n",
        encoding="utf-8",
    )

    drm_mem = collect_drm_process_memory(proc_root=proc_root, drm_root=drm_root)
    assert drm_mem["ok"] is True
    assert drm_mem["summary"]["total_processes"] == 3
    assert drm_mem["summary"]["local_inference_processes"] == 2
    assert drm_mem["summary"]["desktop_processes"] == 1

    # Verify ordering (highest VRAM+GTT first) and exact deduplicated numbers
    procs = drm_mem["processes"]
    assert [p["pid"] for p in procs] == [1001, 1002, 2001]

    by_pid: dict[int, dict[str, Any]] = {p["pid"]: p for p in procs}
    assert by_pid[1001]["group"] == "local-inference"
    assert by_pid[1001]["gpu_role"] == "dgpu"
    assert by_pid[1001]["card"] == "card1"
    assert by_pid[1001]["vram_mib"] == 19000.0
    assert by_pid[1001]["gtt_mib"] == 64.0

    assert by_pid[1002]["group"] == "local-inference"
    assert by_pid[1002]["gpu_role"] == "igpu"
    assert by_pid[1002]["card"] == "card2"
    assert by_pid[1002]["vram_mib"] == 1536.0
    assert by_pid[1002]["gtt_mib"] == 256.0

    # gnome-shell summed distinct clients 186 (200/100) + 191 (50/20) without triple-counting 186
    assert by_pid[2001]["group"] == "desktop"
    assert by_pid[2001]["gpu_role"] == "igpu"
    assert by_pid[2001]["client_ids"] == ["186", "191"]
    assert by_pid[2001]["vram_mib"] == 250.0
    assert by_pid[2001]["gtt_mib"] == 120.0

    # Per-GPU and per-group breakdown
    assert drm_mem["by_gpu"]["dgpu"]["vram_mib"] == 19000.0
    assert drm_mem["by_gpu"]["dgpu"]["by_group"]["local-inference"]["vram_mib"] == 19000.0
    assert drm_mem["by_gpu"]["dgpu"]["by_group"]["desktop"]["vram_mib"] == 0.0

    assert drm_mem["by_gpu"]["igpu"]["vram_mib"] == 1786.0
    assert drm_mem["by_gpu"]["igpu"]["gtt_mib"] == 376.0
    assert drm_mem["by_gpu"]["igpu"]["by_group"]["local-inference"]["vram_mib"] == 1536.0
    assert drm_mem["by_gpu"]["igpu"]["by_group"]["desktop"]["vram_mib"] == 250.0

    # End-to-end collect_inference_host payload exposes gpus (with GTT) + drm_processes + s3_hook
    host_payload = collect_inference_host(
        drm_root=drm_root,
        proc_root=proc_root,
        script_path=tmp_path / "missing-hook.sh",
        systemd_system_dir=tmp_path / "systemd",
        marker_dir=tmp_path / "marker",
    )
    assert host_payload["ok"] is True
    assert len(host_payload["gpus"]) == 2
    assert host_payload["gpus"][0]["gtt_used_mib"] == 128.0
    assert host_payload["gpus"][1]["gtt_used_mib"] == 768.0
    assert host_payload["drm_processes"]["summary"]["total_processes"] == 3
    assert host_payload["drm_processes"]["summary"]["total_vram_mib"] == 20786.0
    assert host_payload["drm_processes"]["summary"]["total_gtt_mib"] == 440.0
