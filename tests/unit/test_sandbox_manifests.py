"""Regression tests verifying mypai.yml, signal.yml, syncthing.yml, and local-inference.yml against sandbox-ctl v2."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SANDBOX_CTL_PATH = REPO_ROOT / "bin" / "sandbox-ctl"


def _load_sandbox_ctl() -> ModuleType:
    loader = importlib.machinery.SourceFileLoader("mypai_test_sandbox_ctl", str(SANDBOX_CTL_PATH))
    spec = importlib.util.spec_from_loader("mypai_test_sandbox_ctl", loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mypai_test_sandbox_ctl"] = mod
    spec.loader.exec_module(mod)
    return mod


sctl = _load_sandbox_ctl()


def test_mypai_signal_syncthing_v2_manifests_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validate all 3 production v2 manifests parse cleanly and enforce strict least-privilege."""
    home = tmp_path / "home"
    xdg_cfg = home / ".config"
    xdg_run = tmp_path / "run"
    home.mkdir()
    xdg_cfg.mkdir()
    xdg_run.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_cfg))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_run))
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin")

    u_dir = xdg_cfg / "systemd" / "user"

    # 1. mypai.yml
    mypai_raw = sctl._yaml_load((REPO_ROOT / "mypai.yml").read_text(encoding="utf-8"))
    mypai_raw["install_source"] = str(REPO_ROOT)
    mypai_cfg = sctl.parse_yaml_config(mypai_raw, "mypai")
    assert mypai_cfg.schema_version == 2
    mypai_units = set(sctl.write_units_and_desktops(mypai_cfg))

    expected_mypai = {
        "mypai.slice",
        "mypai-io.slice",
        "mypai-core.slice",
        "mypai-workflows.slice",
        "mypai.target",
        "mypai.timer",
        "mypai-io.target",
        "mypai-core.target",
        "mypai-workflows.target",
        "mypai-desktop-bridge.service",
        "mypai-desktop-bridge-secrets.service",
        "mypai-console.service",
        "mypai-console-secrets.service",
        "mypai-dbus-secrets-proxy.service",
        "mypai-gateway.service",
        "mypai-gateway-secrets.service",
        "mypai-pulse.service",
        "mypai-pulse-secrets.service",
        "mypai-agy-ops.service",
        "mypai-agy-ops-secrets.service",
        "mypai-dagu.service",
        "mypai-dagu-secrets.service",
        "mypai-dagu-local.service",
        "mypai-dagu-local-secrets.service",
        "mypai-dagu-cron.service",
        "mypai-dagu-cron-secrets.service",
    }
    assert expected_mypai == mypai_units

    # Least-privilege helper socket directory check (per-helper subdir avoids socket-file startup/restart inode races)
    gw_text = (u_dir / "mypai-gateway.service").read_text(encoding="utf-8")
    pulse_text = (u_dir / "mypai-pulse.service").read_text(encoding="utf-8")
    agy_ops_text = (u_dir / "mypai-agy-ops.service").read_text(encoding="utf-8")
    dagu_text = (u_dir / "mypai-dagu.service").read_text(encoding="utf-8")
    dagu_local_text = (u_dir / "mypai-dagu-local.service").read_text(encoding="utf-8")
    dagu_cron_text = (u_dir / "mypai-dagu-cron.service").read_text(encoding="utf-8")
    assert "mypai/desktop-bridge" in gw_text
    assert "mypai/agy-ops" in gw_text
    assert "mypai/dbus-secrets" not in gw_text
    assert "mypai/dbus-secrets" not in pulse_text
    assert "mypai/desktop-bridge" not in pulse_text
    assert "mypai/dbus-secrets" in agy_ops_text
    assert "mypai/agy-ops" in agy_ops_text
    assert "mypai/desktop-bridge" not in agy_ops_text
    assert "DBUS_SESSION_BUS_ADDRESS=unix:path=" in agy_ops_text
    assert "MYPAI_ROUTER_CLIENT_ID=agy" in agy_ops_text
    assert "mypai/dbus-secrets" in dagu_text
    assert "DBUS_SESSION_BUS_ADDRESS=unix:path=" in dagu_text
    assert "--coordinator.host 127.0.0.1" in dagu_text
    assert "--coordinator.port 50055" in dagu_text
    assert "--peer.insecure" in dagu_text
    assert "MYPAI_ROUTER_CLIENT_ID=dagu" in dagu_text
    assert "mypai/dbus-secrets" not in dagu_local_text
    assert "mypai/desktop-bridge" not in dagu_local_text
    assert "--worker.labels lane=local,lifeos=true,tier=exec" in dagu_local_text
    assert "--worker.max-active-runs 1" in dagu_local_text
    assert "MYPAI_ROUTER_CLIENT_ID=dagu" in dagu_local_text
    assert "mypai/dbus-secrets" not in dagu_cron_text
    assert "mypai/desktop-bridge" not in dagu_cron_text
    assert "--worker.id local-cron" in dagu_cron_text
    assert "--worker.labels lane=local,lifeos=true,tier=cron" in dagu_cron_text
    assert "--worker.max-active-runs 2" in dagu_cron_text
    assert "MYPAI_ROUTER_CLIENT_ID=dagu" in dagu_cron_text

    # Kernel mount isolation: symmetric private tier ONLY in local-lifeos, gateway, pulse, dagu-local, dagu-cron
    for priv_sub in ("lifeos", "pim", "workboard"):
        priv_bind = f"BindPaths={home}/agent-private/{priv_sub}:{home}/agent-private/{priv_sub}"
        assert priv_bind in gw_text
        assert priv_bind in pulse_text
        assert priv_bind in dagu_local_text
        assert priv_bind in dagu_cron_text
        assert priv_bind not in dagu_text
        assert priv_bind not in agy_ops_text
    for sym_dir in ("private", "public", "picture", "document", "download", "device"):
        sym_bind = f"BindPaths={home}/{sym_dir}:{home}/{sym_dir}"
        assert sym_bind in gw_text
        assert sym_bind in pulse_text
        assert sym_bind in dagu_local_text
        assert sym_bind in dagu_cron_text
        if sym_dir != "public":
            assert sym_bind not in dagu_text
            assert sym_bind not in agy_ops_text
    assert f"BindReadOnlyPaths={home}/public:{home}/public" in dagu_text
    assert f"BindReadOnlyPaths={home}/public:{home}/public" in agy_ops_text
    assert "LIFEOS_CWD=" not in dagu_text
    assert "LIFEOS_CWD=" not in agy_ops_text

    # Default & cloud profiles must NOT get private mounts or dbus-secrets (except headless-agy gets dbus-secrets)
    prof_default = sctl.build_effective_profile(mypai_cfg)
    assert prof_default.expose_sockets == []
    assert prof_default.mounts.private == []
    assert prof_default.env.get("MYPAI_ROUTER_CLIENT_ID") == "omp"
    prof_gui = sctl.build_effective_profile(mypai_cfg, profile_name="antigravity-gui")
    assert prof_gui.mounts.private == []
    assert "~/public:public:ro" in prof_gui.mounts.extra
    prof_headless = sctl.build_effective_profile(mypai_cfg, profile_name="headless-agy")
    assert [Path(s.dst).name for s in prof_headless.expose_sockets] == ["dbus-secrets"]
    assert prof_headless.mounts.private == []
    assert "~/public:public:ro" in prof_headless.mounts.extra
    prof_lifeos = sctl.build_effective_profile(mypai_cfg, profile_name="local-lifeos")
    assert prof_lifeos.mounts.private == ["lifeos", "pim", "workboard"]
    assert prof_lifeos.expose_sockets == []

    # Desktop entries include org.mypai.Console (matching GTK app_id for GNOME icon lookup)
    console_desktop = home / ".local" / "share" / "applications" / "org.mypai.Console.desktop"
    assert console_desktop.is_file(), "org.mypai.Console.desktop must be generated by mypai.yml"
    console_text = console_desktop.read_text(encoding="utf-8")
    assert f"Exec={home}/.local/bin/mypai-console --toggle" in console_text
    assert "Icon=mypai\n" in console_text
    assert "StartupWMClass=org.mypai.Console\n" in console_text
    assert not (home / ".local" / "share" / "applications" / "org.mypai.Dropdown.desktop").exists()
    assert not (home / ".local" / "share" / "applications" / "mypai-dropdown.desktop").exists()
    assert not (home / ".local" / "share" / "applications" / "mypai-attention.desktop").exists()

    # Timer delay & slice resource weights
    assert "OnActiveSec=60s" in (u_dir / "mypai.timer").read_text(encoding="utf-8")
    assert "CPUWeight=200" in (u_dir / "mypai-io.slice").read_text(encoding="utf-8")
    wf_slice = (u_dir / "mypai-workflows.slice").read_text(encoding="utf-8")
    assert "CPUWeight=50" in wf_slice and "MemoryMax=8G" in wf_slice

    # 2. signal.yml
    sig_raw = sctl._yaml_load((REPO_ROOT / "signal.yml").read_text(encoding="utf-8"))
    sig_cfg = sctl.parse_yaml_config(sig_raw, "signal")
    assert sig_cfg.schema_version == 2
    sig_units = set(sctl.write_units_and_desktops(sig_cfg))
    assert sig_units == {"mypai-signal-cli.service"}
    assert "mypai-signal-rest-api.service" not in gw_text
    assert "SIGNAL_REST_TOKEN" not in (u_dir / "mypai-gateway-secrets.service").read_text(
        encoding="utf-8"
    )
    sc_text = (u_dir / "mypai-signal-cli.service").read_text(encoding="utf-8")
    assert "Slice=mypai-io.slice" in sc_text
    assert "PartOf=mypai-io.target" in sc_text
    assert "signal-cli daemon" in sc_text
    assert ".local/sandbox/signal-cli:" in sc_text

    # 3. syncthing.yml
    st_raw = sctl._yaml_load((REPO_ROOT / "syncthing.yml").read_text(encoding="utf-8"))
    st_cfg = sctl.parse_yaml_config(st_raw, "syncthing")
    assert st_cfg.schema_version == 2
    st_units = set(sctl.write_units_and_desktops(st_cfg))
    assert st_units == {"syncthing.service"}
    st_text = (u_dir / "syncthing.service").read_text(encoding="utf-8")
    assert "Slice=mypai-io.slice" in st_text
    assert "SuccessExitStatus=3 4" in st_text
    assert "RestartForceExitStatus=3 4" in st_text
    assert "SyslogIdentifier=syncthing" in st_text
    assert f"BindPaths={home}/.local/sandbox/syncthing:{home}" in st_text
    assert f"BindPaths={home}/.config/syncthing:{home}/.config/syncthing" not in st_text
    assert f"BindPaths={home}/.local/state/syncthing:{home}/.local/state/syncthing" not in st_text

    # 4. Dagu config: preserve DBUS_SESSION_BUS_ADDRESS, disable experimental_connections, 7 queues, no LIFEOS_ passthrough
    dagu_cfg = sctl._yaml_load(
        (REPO_ROOT / "config" / "workflows" / "config.yaml").read_text("utf-8")
    )
    assert dagu_cfg.get("experimental_connections") is False
    passthrough = set(dagu_cfg.get("env_passthrough") or [])
    assert "DBUS_SESSION_BUS_ADDRESS" in passthrough
    assert "XDG_RUNTIME_DIR" in passthrough
    # sandbox identity must reach steps so omp-call/agy-call detect they are
    # already inside the mypai sandbox (no nested sandbox-ctl dispatch)
    assert "SANDBOX" in passthrough
    assert "SANDBOX_NAME" in passthrough
    assert "MYPAI_ROUTER_CLIENT_ID" in passthrough
    assert "MYPAI_PARENT_CALL_ID" in passthrough
    assert "LIFEOS_" not in (dagu_cfg.get("env_passthrough_prefixes") or [])
    assert (dagu_cfg.get("coordinator") or {}).get("port") == 50055
    assert (dagu_cfg.get("peer") or {}).get("insecure") is True
    queue_cfg = {
        q["name"]: q["max_concurrency"] for q in (dagu_cfg.get("queues") or {}).get("config") or []
    }
    assert queue_cfg == {
        "cron-local": 2,
        "intake-local": 1,
        "exec-local": 1,
        "plan-cloud": 3,
        "build-cloud": 3,
        "verify-cloud": 3,
        "ship-serial": 1,
    }

    # 5. D4-6, D4-9 & Phase 10 M2 uniform hardening assertions across generated units
    for svc_text in (gw_text, pulse_text, agy_ops_text, dagu_text, dagu_local_text, dagu_cron_text):
        assert "ProtectProc=invisible" in svc_text
        assert "RestrictNamespaces=yes" in svc_text
        assert "RestrictSUIDSGID=yes" in svc_text
        assert "SystemCallArchitectures=native" in svc_text
        assert "UnsetEnvironment=XDG_RUNTIME_DIR" in svc_text
        assert "InaccessiblePaths=-/run/dbus/system_bus_socket" in svc_text

    assert "ProtectProc=invisible" in st_text
    assert "RestrictNamespaces=yes" in st_text
    assert "UnsetEnvironment=XDG_RUNTIME_DIR" in st_text
    assert f"InaccessiblePaths=-{xdg_run}" in st_text

    # signal.yml must NOT mount ~/agent-shared and must mask XDG_RUNTIME_DIR & system D-Bus
    assert "agent-shared" not in sc_text
    assert "UnsetEnvironment=XDG_RUNTIME_DIR" in sc_text
    assert f"InaccessiblePaths=-{xdg_run}" in sc_text
    assert "InaccessiblePaths=-/run/dbus/system_bus_socket" in sc_text
    assert sctl.build_effective_profile(sig_cfg).mounts.extra == []

    # 6. local-inference.yml (confined inference stack)
    inf_raw = sctl._yaml_load((REPO_ROOT / "local-inference.yml").read_text(encoding="utf-8"))
    inf_raw["install_source"] = str(REPO_ROOT)
    inf_cfg = sctl.parse_yaml_config(inf_raw, "local-inference")
    assert inf_cfg.schema_version == 2
    assert inf_cfg.capabilities["network"] is True
    for cap_name, cap_val in inf_cfg.capabilities.items():
        if cap_name != "network":
            assert cap_val is False, f"local-inference general capability {cap_name} must be False"
    assert set(inf_cfg.services.keys()) == {
        "local-router",
        "local-chat-strata",
        "local-tiny",
        "local-embedding",
        "local-fim",
        "local-stt",
        "local-tts",
        "local-rerank",
        "local-image",
    }
    assert inf_cfg.services["local-tiny"].enabled is True
    assert inf_cfg.services["local-fim"].enabled is False
    assert inf_cfg.services["local-rerank"].enabled is False
    assert inf_cfg.services["local-image"].enabled is False

    inf_units = set(sctl.write_units_and_desktops(inf_cfg))
    assert inf_units == {
        "local-inference.slice",
        "local-inference.target",
        "local-router.service",
        "local-chat-strata.service",
        "local-tiny.service",
        "local-embedding.service",
        "local-stt.service",
        "local-tts.service",
    }

    router_text = (u_dir / "local-router.service").read_text(encoding="utf-8")
    strata_text = (u_dir / "local-chat-strata.service").read_text(encoding="utf-8")
    emb_text = (u_dir / "local-embedding.service").read_text(encoding="utf-8")
    stt_text = (u_dir / "local-stt.service").read_text(encoding="utf-8")
    tts_text = (u_dir / "local-tts.service").read_text(encoding="utf-8")

    # CPU-only confinement on router, stt & tts
    for cpu_svc in (router_text, stt_text, tts_text):
        assert "Slice=local-inference.slice" in cpu_svc
        assert "PrivateDevices=yes" in cpu_svc
        assert "PrivateIPC=yes" in cpu_svc
        assert "UnsetEnvironment=XDG_RUNTIME_DIR" in cpu_svc
        assert f"InaccessiblePaths=-{xdg_run}" in cpu_svc
        assert "InaccessiblePaths=-/run/dbus/system_bus_socket" in cpu_svc

    assert (
        f"BindReadOnlyPaths={home}/.local/sandbox/local-inference/.config/mypai/inference:{home}/.config/mypai/inference"
        in router_text
    )
    assert (
        "BindReadOnlyPaths=/data/public/machine-learning:/data/public/machine-learning" in stt_text
    )
    assert (
        "BindReadOnlyPaths=/data/public/machine-learning:/data/public/machine-learning" in tts_text
    )
    assert f"{home}/.local/bin/local-stt" in stt_text
    assert "sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8" in stt_text
    assert "/usr/bin/whisper-server" not in stt_text
    assert "GGML_VK_VISIBLE_DEVICES" not in stt_text
    assert "Environment=OMP_NUM_THREADS=6" in stt_text
    assert "Environment=OMP_WAIT_POLICY=PASSIVE" in stt_text

    # GPU + IPC + all 9 infinity limits + isolated marker mount on local-chat-strata
    assert "PrivateDevices=no" in strata_text
    assert "PrivateIPC=no" in strata_text
    assert "UnsetEnvironment=XDG_RUNTIME_DIR" in strata_text
    assert f"TemporaryFileSystem={xdg_run}" in strata_text
    assert f"BindPaths={xdg_run}/local-inference:{xdg_run}/local-inference" in strata_text
    assert "RuntimeDirectory=local-inference" in strata_text
    assert "BindReadOnlyPaths=/opt/rocm:/opt/rocm" in strata_text
    assert (
        "BindReadOnlyPaths=/data/public/machine-learning:/data/public/machine-learning"
        in strata_text
    )
    for directive in (
        "LimitMEMLOCK=infinity",
        "LimitAS=infinity",
        "LimitDATA=infinity",
        "LimitRSS=infinity",
        "LimitSTACK=infinity",
        "MemoryMax=infinity",
        "MemoryHigh=infinity",
        "MemorySwapMax=infinity",
        "TasksMax=infinity",
    ):
        assert directive in strata_text

    # GPU without IPC on embedding (iGPU Vulkan0)
    assert "PrivateDevices=no" in emb_text
    assert "PrivateIPC=yes" in emb_text
    assert "UnsetEnvironment=XDG_RUNTIME_DIR" in emb_text
    assert f"InaccessiblePaths=-{xdg_run}" in emb_text
    assert (
        "BindReadOnlyPaths=/data/public/machine-learning:/data/public/machine-learning" in emb_text
    )
    assert "--device Vulkan0" in emb_text


def test_dagu_dags_worker_selector_and_no_retired_wrappers() -> None:
    """D4-8 / Phase 9 M1: Validate 7-queue worker_selector boundaries, failure alerts, and zero retired wrappers."""
    dags_dir = REPO_ROOT / "config" / "workflows" / "dags"
    assert not (dags_dir / "hybrid-coding.yaml").exists()
    dag_files = sorted(dags_dir.glob("*.yaml"))
    assert dag_files, "Expected at least one DAG YAML in workflows/dagu/dags/"

    retired_tokens = (
        "dagu-omp",
        "dagu-agy",
        "dagu-lifeos",
        "dagu-approval",
        "dagu-notify",
        "ephemeral-omp",
        "ephemeral-agy",
        "ephemeral-lifeos",
    )

    cron_dags = {
        "board-dedup-triage.yaml",
        "lifeos-vigil-tick.yaml",
        "lifeos-cost-aggregation.yaml",
        "lifeos-proposal-gc.yaml",
        "lifeos-state-log-pruning.yaml",
        "lifeos-security-hygiene.yaml",
        "personal-signal-ingest.yaml",
        "pim-sync-local.yaml",
        "pricing-check.yaml",
    }
    exec_dags = {
        "assay-evals.yaml",
        "hillclimb-local.yaml",
        "morning-brief.yaml",
        "evening-review.yaml",
        "weekly-review.yaml",
        "monthly-review.yaml",
        "lifeos-memory-consolidation.yaml",
        "multimodal-ingest.yaml",
        "personal-checklist-hitl.yaml",
        "plan-local.yaml",
        "build-local.yaml",
        "verify-local.yaml",
    }
    intake_dags = {"intake-local.yaml"}
    ship_dags = {"ship-serial.yaml"}
    cloud_stage_dags = {
        "plan-cloud.yaml": "plan-cloud",
        "build-cloud.yaml": "build-cloud",
        "verify-cloud.yaml": "verify-cloud",
    }
    orchestrator_dags = {"hitl-smoke.yaml"}

    for dag_path in dag_files:
        raw_text = dag_path.read_text(encoding="utf-8")
        for token in retired_tokens:
            assert token not in raw_text, f"Retired wrapper '{token}' found in {dag_path.name}"

        docs = [d for d in sctl.yaml.safe_load_all(raw_text) if isinstance(d, dict)]
        assert docs, f"Expected at least one YAML document in {dag_path.name}"
        doc = docs[0]
        queue = doc.get("queue")
        ws = doc.get("worker_selector") or {}

        if dag_path.name in cron_dags:
            assert queue == "cron-local", f"{dag_path.name} must use queue: cron-local"
            assert ws.get("lane") == "local"
            assert str(ws.get("lifeos")).lower() == "true"
            assert ws.get("tier") == "cron"
        elif dag_path.name in exec_dags:
            assert queue == "exec-local", f"{dag_path.name} must use queue: exec-local"
            assert ws.get("lane") == "local"
            assert str(ws.get("lifeos")).lower() == "true"
            assert ws.get("tier") == "exec"
        elif dag_path.name in intake_dags:
            assert queue == "intake-local", f"{dag_path.name} must use queue: intake-local"
            assert ws.get("lane") == "local"
            assert str(ws.get("lifeos")).lower() == "true"
            assert ws.get("tier") == "exec"
        elif dag_path.name in ship_dags:
            assert queue == "ship-serial", f"{dag_path.name} must use queue: ship-serial"
            assert ws.get("lane") == "local"
            assert str(ws.get("lifeos")).lower() == "true"
            assert ws.get("tier") == "cron"
        elif dag_path.name in cloud_stage_dags:
            assert queue == cloud_stage_dags[dag_path.name]
            assert ws == {}, f"Cloud DAG {dag_path.name} must not select lifeos local workers"
        elif dag_path.name in orchestrator_dags:
            assert ws == {}, (
                f"Coordinator HITL DAG {dag_path.name} must not select lifeos local workers"
            )
        else:
            pytest.fail(f"Unclassified DAG file: {dag_path.name}")

        if doc.get("schedule") and dag_path.name == "lifeos-security-hygiene.yaml":
            failure_run = ((doc.get("handler_on") or {}).get("failure") or {}).get("run") or ""
            assert "mypai inform" in failure_run and "--urgency urgent" in failure_run
        elif doc.get("schedule"):
            # General scheduled DAGs inherit handler_on.failure from base.yaml (Phase 17 SSOT)
            assert "handler_on" not in doc, (
                f"Scheduled DAG {dag_path.name} duplicates base.yaml handler_on"
            )

    # D4-9 & Phase 9 M1: multimodal-ingest.yaml validates INPUT_FILE preconditions and cleans up TTS audio via EXIT trap
    mm_doc = sctl._yaml_load((dags_dir / "multimodal-ingest.yaml").read_text(encoding="utf-8"))
    assert mm_doc.get("preconditions"), "multimodal-ingest.yaml must define preconditions"
    mm_text = (dags_dir / "multimodal-ingest.yaml").read_text(encoding="utf-8")
    assert "trap 'rm -f \"${audio_out:-}\"' EXIT" in mm_text


def test_mypai_install_hooks_binary_parity_with_bin_dir() -> None:
    """D4-8 / Phase 10 M1: Every executable in bin/ must be installed by mypai.yml, local-inference.yml, or scriptcopy."""
    mypai_raw = sctl._yaml_load((REPO_ROOT / "mypai.yml").read_text(encoding="utf-8"))
    hooks = mypai_raw.get("hooks") or {}
    install_blob = "\n".join(hooks.get("install") or [])
    host_install_blob = "\n".join(hooks.get("host_install") or [])
    combined_blob = f"{install_blob}\n{host_install_blob}"

    inf_raw = sctl._yaml_load((REPO_ROOT / "local-inference.yml").read_text(encoding="utf-8"))
    inf_hooks = inf_raw.get("hooks") or {}
    inf_host_install_blob = "\n".join(inf_hooks.get("host_install") or [])

    bin_dir = REPO_ROOT / "bin"
    bin_entries = sorted(
        p.name for p in bin_dir.iterdir() if p.is_file() and not p.name.startswith(".")
    )
    assert bin_entries, "Expected executables in bin/"

    # - sandbox-ctl is self-installed via `bin/sandbox-ctl scriptcopy` (and `system_ops.py`).
    # - Inference launchers/helpers are installed by local-inference.yml hooks.host_install.
    # - signal-ctl, mypai-console, and mypai-capture are strictly host-only binaries.
    # - All remaining bin/ entries must appear in mypai.yml hooks.install.
    scriptcopy_bins = {"sandbox-ctl"}
    inference_bins = {
        "local-router",
        "strata-launcher",
        "local-tts",
        "local-stt",
        "local-download",
        "strata-sleep-hook",
    }
    host_only = {"signal-ctl", "mypai-console", "mypai-capture"}
    for name in bin_entries:
        if name in scriptcopy_bins:
            continue
        if name == "principal-chat":
            # Retired in Phase 21 Wave 2 (deleted by chat-signal backend track)
            continue
        if name in inference_bins:
            assert name in inf_host_install_blob, (
                f"bin/{name} missing from local-inference.yml hooks.host_install"
            )
            continue
        assert name in combined_blob, f"bin/{name} missing from mypai.yml hooks"
        if name not in host_only:
            assert name in install_blob, f"bin/{name} missing from mypai.yml hooks.install"

    # D4-9: hooks.install cleans stale DAGs before copying workflows/dagu/dags
    assert 'rm -rf "$HOME/.config/dagu/dags"' in install_blob

    # Phase 10 M2: long-retired binaries purged from all hooks
    uninstall_blob = "\n".join(hooks.get("uninstall") or [])
    host_uninstall_blob = "\n".join(hooks.get("host_uninstall") or [])
    for retired in (
        "principal-notify",
        "workflow-notify",
        "membank-ctl",
        "claude-shim",
    ):
        assert retired not in install_blob, f"Retired {retired} still in hooks.install"
        assert retired not in host_install_blob, f"Retired {retired} still in hooks.host_install"
        assert retired not in uninstall_blob, f"Retired {retired} still in hooks.uninstall"
        assert retired not in host_uninstall_blob, (
            f"Retired {retired} still in hooks.host_uninstall"
        )
    # Phase 21 retired binaries: NEVER installed, ALWAYS purged in both uninstall & host_uninstall
    for retired_p21 in (
        "mypai-attention",
        "principal-chat",
        "principal-mcp",
        "peers-mcp",
        "workflow-mcp",
        "local-tools-mcp",
    ):
        assert retired_p21 not in install_blob, f"Retired {retired_p21} still in hooks.install"
        assert retired_p21 not in host_install_blob, (
            f"Retired {retired_p21} still in hooks.host_install"
        )
        assert retired_p21 in uninstall_blob, (
            f"Retired {retired_p21} missing from hooks.uninstall cleanup"
        )
        assert retired_p21 in host_uninstall_blob, (
            f"Retired {retired_p21} missing from hooks.host_uninstall cleanup"
        )
    assert ".local/bin/claude" not in install_blob
    assert ".local/bin/claude" not in host_install_blob
    assert "{claude," in uninstall_blob or ",claude," in uninstall_blob
    assert "{claude," in host_uninstall_blob or ",claude," in host_uninstall_blob
    # Helpers bind only MYPAI_GATEWAY_TOKEN (no redundant MYPAI_TOKEN_DESKTOP_BRIDGE),
    # and Dagu gRPC workers omit HTTP Basic Auth credentials.
    for helper_name in ("mypai-desktop-bridge", "mypai-console"):
        h_secrets = mypai_raw["helpers"][helper_name].get("secrets", {})
        assert "MYPAI_GATEWAY_TOKEN" in h_secrets
        assert "MYPAI_TOKEN_DESKTOP_BRIDGE" not in h_secrets
    for worker_name in ("mypai-dagu-local", "mypai-dagu-cron"):
        w_env = mypai_raw["services"][worker_name].get("env", {})
        w_secrets = mypai_raw["services"][worker_name].get("secrets", {})
        assert "DAGU_AUTH_BASIC_USERNAME" not in w_env
        assert "DAGU_AUTH_BASIC_PASSWORD" not in w_secrets
    assert not (REPO_ROOT / "bin" / "claude-shim").exists()
    assert not (REPO_ROOT / "src" / "mypai" / "cli" / "claude_shim.py").exists()
    assert "mypai" in install_blob and "mypai" in host_install_blob
    assert "mypai-gateway" in install_blob
    for retired_bin in (
        "workflow-inform",
        "workflow-approval",
        "llm-judge",
        "mypai-principal-gateway",
        "principal-mood",
        "principal-inform",
        "principal-approval",
        "principal-ask",
        "board-stage",
        "lifeos-signal-harvest",
        "lifeos-state-prune",
        "local-pim",
        "mypai-feedback",
        "mypai-hotkey-setup",
        "mypai-ui-open",
    ):
        assert retired_bin not in install_blob, f"Retired {retired_bin} still in hooks.install"
        assert retired_bin not in host_install_blob, (
            f"Retired {retired_bin} still in hooks.host_install"
        )

    # Phase 9 M1 & M2/M3 + M23 M0.5: unified mypai CLI, wrappers, diff-renderer, and uninstall cleanup
    for bin_name in (
        "llm-call",
        "local-media",
        "mypai",
        "codex-shim",
        ".local/bin/codex",
        ".codex/auth.json",
        "render-diff-html",
        "src/diff-renderer",
        ".local/share/mypai/diff-renderer",
        ".local/share/mypai/web-dist",
        "bun install --frozen-lockfile",
    ):
        assert bin_name in install_blob, f"{bin_name} missing from hooks.install"
        assert bin_name in host_install_blob, f"{bin_name} missing from hooks.host_install"
    for host_bin in ("mypai-console", "mypai-capture"):
        assert host_bin in host_install_blob, f"{host_bin} missing from hooks.host_install"
        assert host_bin in host_uninstall_blob, f"{host_bin} missing from hooks.host_uninstall"
        assert host_bin not in install_blob, (
            f"Host-only {host_bin} must NOT be installed in sandbox"
        )
    # Retired mypai-dropdown binary purged in uninstall hooks and never installed
    assert "mypai-dropdown" not in install_blob
    assert "mypai-dropdown" in host_uninstall_blob
    assert "mypai-dropdown" in uninstall_blob
    # Unified GNOME Shell 51 extension (mypai@mypai) is deployed & schema-compiled strictly on host
    assert "mypai@mypai" in host_install_blob
    assert ".local/share/gnome-shell/extensions/mypai@mypai" in host_install_blob
    assert "glib-compile-schemas" in host_install_blob
    assert ".local/share/gnome-shell/extensions/mypai-dropdown@mypai" in host_install_blob
    assert ".local/share/gnome-shell/extensions/mypai@mypai" in host_uninstall_blob
    assert ".local/share/gnome-shell/extensions/mypai-dropdown@mypai" in host_uninstall_blob
    assert "mypai@mypai" not in install_blob
    assert "mypai-dropdown@mypai" not in install_blob
    assert "chmod 0600" in install_blob and "chmod 0600" in host_install_blob
    for cleanup_name in (
        "codex",
        "llm-call",
        "local-media",
        "local-pim",
        "render-diff-html",
        "board-stage",
        "lifeos-signal-harvest",
        ".local/share/mypai/diff-renderer",
        ".local/share/mypai/web-dist",
    ):
        assert cleanup_name in uninstall_blob, f"{cleanup_name} missing from hooks.uninstall"
        assert cleanup_name in host_uninstall_blob, (
            f"{cleanup_name} missing from hooks.host_uninstall"
        )
