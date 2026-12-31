#!/usr/bin/env python3
"""Strata Service Launcher — runtime wrapper for local-chat-strata.

Responsibilities:
- Applies RX 7900 XTX (gfx1100) ROCm/HIP engine tuning environment defaults
  without setting removed upstream flags (v0.2.29+ dropped
  ``STRATA_PREFILL_ROUTED_STREAM``).
- Resolves declarative config (``~/.config/mypai/inference/strata.json`` or
  ``--config`` / ``$STRATA_CONFIG``) and hipBLASLt tuning table
  (``~/.config/mypai/inference/strata-hipblaslt.txt`` or
  ``$STRATA_HIPBLASLT_TUNING`` / ``$HIPBLASLT_TENSILE_LIBPATH``).
- Expands portable path placeholders (``~``, ``$HOME``, ``$XDG_STATE_HOME``,
  ``$XDG_CACHE_HOME``) in config path arguments and ensures writable runtime
  state/spill directories exist before spawning the Strata engine.
- Raises host memory limits (``RLIMIT_MEMLOCK``, ``RLIMIT_AS``, ``RLIMIT_DATA``)
  to unlimited for the HIP allocator.
- Supervises the engine: stderr streaming + conversation-cache state hooks,
  idle RAM cache flush to Strata's persistent SSD spill tier, and S3 pre-sleep
  flush + unload on ``SIGUSR1`` with barrier file
  ``$XDG_RUNTIME_DIR/local-inference/strata-reclaimed`` (overridable via
  ``$STRATA_RECLAIM_MARKER``). ``SIGUSR2`` on resume is an explicit no-op.
"""

from __future__ import annotations

import importlib
import os
import resource
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

DEFAULT_CONFIG_PATH = "~/.config/mypai/inference/strata.json"
DEFAULT_HIPBLASLT_TUNING_PATH = "~/.config/mypai/inference/strata-hipblaslt.txt"
DEFAULT_STRATA_TERMINAL_DIR = "/usr/share/strata/terminal"

# Hardware, ROCm, and Strata execution tuning defaults (AMD Navi 31 / RX 7900 XTX).
# Note: STRATA_PREFILL_ROUTED_STREAM was removed in Strata v0.2.29 and MUST NOT be set.
ENGINE_ENV_DEFAULTS: dict[str, str] = {
    "STRATA_SCORES_THREAD": "1",
    "STRATA_WMMA_GEMM": "1",
    "STRATA_PF_GEMM": "1",
    "STRATA_PF_PAD": "1",
    "STRATA_PF_FUSED": "1",
    "STRATA_PF_F16": "1",
    "STRATA_PF_DM16": "1",
    "STRATA_HC_UPMIX": "1",
    "STRATA_PF_HCDOWN": "1",
    "STRATA_CVEC_FUSE": "1",
    "STRATA_PF_HC_REGION": "1",
    "STRATA_PLE_COMPACT": "1",
    "STRATA_PLE_COPY_STREAM": "1",
    "STRATA_PREFILL_WARM": "1",
    "STRATA_PREFILL_AUTO_MAX": "24576",
    "STRATA_PREFILL_RING": "512",
    "STRATA_EMB_REUSE_ACCOUNT": "1",
    "STRATA_GDN_HEAD": "1",
    "STRATA_GDN_PP": "2",
    "STRATA_GDN_CONVL2": "2",
    "STRATA_GDN_NOY": "1",
    "STRATA_HIP_WMMA": "1",
    "STRATA_PA_FAST": "1",
    "STRATA_SELECT_WMMA": "1",
    "STRATA_Q8_PACKED": "1",
    "STRATA_MMVF_ROWS": "1",
    "STRATA_ATTN_LANECELL": "1",
    "STRATA_ATTN_MERGE_V2": "1",
    "STRATA_EXPERT_V2": "1",
    "STRATA_TSUM": "1",
    "STRATA_LFUSE": "1",
    "STRATA_GDN_SPLIT": "1",
    "STRATA_QFUSE": "1",
    "STRATA_PLE_BATCH": "1",
    "STRATA_SMALL_UNR": "3",
    "STRATA_GR_Q32_G": "2",
    "STRATA_GR_Q8_PFS": "1",
    "STRATA_GR_FUSED": "1",
    "STRATA_HEAD_MIX_MULTI": "1",
    "STRATA_FUSE_HITS": "1",
    "STRATA_FUSE_WAIT": "1",
    "STRATA_VERIFY_QDEDUP": "1",
    "STRATA_SPEC_COST": "1",
    "STRATA_FUSE_HEAD_GR": "1",
    "STRATA_NORM_ROPE": "1",
    "HSA_USERPTR_FOR_PAGED_MEM": "1",
    "ROCM_PATH": "/opt/rocm",
    "HIP_PATH": "/opt/rocm",
    "PYTHONUNBUFFERED": "1",
    "STRATA_REQUEST_LINES": "1",
    "STRATA_MEMORY_LIMIT_MIB": "0",
    "STRATA_SLOT_RAM_RESERVE_GIB": "8",
    "STRATA_RESIDENT_HEADROOM_GIB": "0",
    "STRATA_SH_STREAM": "0",
    "STRATA_ARENA_RELEASE": "0",
}

_PATH_VALUE_FLAGS: frozenset[str] = frozenset(
    {
        "--conversation-spill-dir",
        "--expert-profile",
        "--expert-profile-save",
        "--slot-save-path",
    }
)
_ENSURE_DIR_FLAGS: frozenset[str] = frozenset({"--conversation-spill-dir", "--slot-save-path"})
_ENSURE_PARENT_DIR_FLAGS: frozenset[str] = frozenset({"--expert-profile-save"})

_clear_lock = threading.Lock()
_reclaim_lock = threading.Lock()
_strata_server: Any = None
_active_idle_timer: IdleCacheClearTimer | None = None


class IdleCacheClearTimer:
    """Resettable ``threading.Timer`` flushing parked Strata RAM caches on idle (zero polling)."""

    def __init__(
        self,
        idle_seconds: float,
        *,
        get_service: Callable[[], Any],
        clear_fn: Callable[[str], bool],
    ) -> None:
        self._idle_s = max(0.0, float(idle_seconds))
        self._get_service = get_service
        self._clear_fn = clear_fn
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._last_cleared_req: float = -1.0
        self._last_armed_req: float = 0.0

    @property
    def idle_seconds(self) -> float:
        return self._idle_s

    @property
    def armed(self) -> bool:
        with self._lock:
            return self._timer is not None

    def arm(self, request_ts: float | None = None) -> None:
        """Reset the one-shot idle timer on request activity."""
        if self._idle_s <= 0:
            return
        ts = float(request_ts) if request_ts is not None else time.time()
        with self._lock:
            self._last_armed_req = max(self._last_armed_req, ts)
            if self._timer is not None:
                self._timer.cancel()
            timer = threading.Timer(self._idle_s, self._on_timeout)
            timer.daemon = True
            timer.name = "strata-idle-clear-timer"
            self._timer = timer
            timer.start()

    def cancel(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None

    def _on_timeout(self) -> None:
        with self._lock:
            self._timer = None
            last_cleared = self._last_cleared_req
        svc = self._get_service()
        if not svc or not svc.loaded():
            return
        with svc.status_lock:
            if svc.status.get("busy") or svc.status.get("queued"):
                self.arm(time.time())
                return
        last_req = float(getattr(svc, "last_request_at", 0.0) or self._last_armed_req or 0.0)
        if last_req <= 0.0 or last_req <= last_cleared:
            return
        elapsed = time.time() - last_req
        if elapsed < self._idle_s:
            remaining = max(0.05, self._idle_s - elapsed)
            with self._lock:
                if self._timer is None:
                    timer = threading.Timer(remaining, self._on_timeout)
                    timer.daemon = True
                    timer.name = "strata-idle-clear-timer"
                    self._timer = timer
                    timer.start()
            return
        if not svc.fifo.acquire(blocking=False):
            self.arm(time.time())
            return
        try:
            with svc.status_lock:
                if svc.status.get("busy") or svc.status.get("queued"):
                    self.arm(time.time())
                    return
            if self._clear_fn(f"idle {self._idle_s:.0f}s"):
                with self._lock:
                    self._last_cleared_req = last_req
        finally:
            svc.fifo.release()


def default_config_path() -> str:
    """Return the default declarative Strata JSON config path."""
    override = os.environ.get("STRATA_CONFIG", "").strip()
    if override:
        return os.path.expanduser(os.path.expandvars(override))
    return os.path.expanduser(DEFAULT_CONFIG_PATH)


def default_hipblaslt_tuning_path() -> str:
    """Resolve the gfx1100 hipBLASLt tuning table path with package fallback."""
    explicit = os.environ.get("STRATA_HIPBLASLT_TUNING", "").strip()
    tuned_lt = os.path.expanduser(os.path.expandvars(explicit or DEFAULT_HIPBLASLT_TUNING_PATH))
    fallback_lt = os.path.join(
        os.environ.get("STRATA_TOOLS_DIR", f"{DEFAULT_STRATA_TERMINAL_DIR}/tools"),
        "hip/gfx1100-hipblaslt-100500.txt",
    )
    if os.path.exists(tuned_lt):
        return tuned_lt
    if explicit:
        return tuned_lt
    return fallback_lt


def apply_env_defaults() -> None:
    """Export engine tuning defaults into ``os.environ`` without clobbering caller overrides."""
    for key, value in ENGINE_ENV_DEFAULTS.items():
        os.environ.setdefault(key, value)

    if not os.environ.get("HIPBLASLT_TENSILE_LIBPATH", "").strip():
        os.environ.setdefault("STRATA_HIPBLASLT_TUNING", default_hipblaslt_tuning_path())
    elif not os.environ.get("STRATA_HIPBLASLT_TUNING", "").strip():
        candidate = os.path.expanduser(DEFAULT_HIPBLASLT_TUNING_PATH)
        if os.path.exists(candidate):
            os.environ["STRATA_HIPBLASLT_TUNING"] = candidate

    if "LCHAT_STRATA_DEVICE" in os.environ:
        os.environ.setdefault("HIP_VISIBLE_DEVICES", os.environ["LCHAT_STRATA_DEVICE"])
    if os.environ.get("LCHAT_STRATA_BATCH_MTP_FUSED", "").strip().lower() in ("1", "true", "yes"):
        os.environ.setdefault("STRATA_BATCH_MTP", "1")
        os.environ.setdefault("STRATA_BATCH_MTP_FUSED", "1")


def apply_memory_limits() -> None:
    """Raise host memory RLIMITs to unlimited for the HIP allocator."""
    for limit in (resource.RLIMIT_MEMLOCK, resource.RLIMIT_AS, resource.RLIMIT_DATA):
        try:
            resource.setrlimit(limit, (resource.RLIM_INFINITY, resource.RLIM_INFINITY))
        except (ValueError, OSError):
            pass


def _expand_config_path(raw: str) -> str:
    expanded = os.path.expanduser(os.path.expandvars(raw))
    if expanded.startswith("%h/"):
        expanded = os.path.join(os.path.expanduser("~"), expanded[3:])
    return expanded


def expand_config_paths(cfg: dict[str, Any], *, create_dirs: bool = True) -> dict[str, Any]:
    """Expand ``~``/``$HOME`` in portable config path entries and prepare writable state dirs."""
    args = cfg.get("args")
    if isinstance(args, list):
        new_args = list(args)
        i = 0
        while i < len(new_args):
            flag = new_args[i]
            if isinstance(flag, str) and flag in _PATH_VALUE_FLAGS and i + 1 < len(new_args):
                val = new_args[i + 1]
                if isinstance(val, str) and val.strip():
                    resolved = _expand_config_path(val)
                    new_args[i + 1] = resolved
                    if create_dirs:
                        try:
                            if flag in _ENSURE_DIR_FLAGS:
                                os.makedirs(resolved, mode=0o700, exist_ok=True)
                            elif flag in _ENSURE_PARENT_DIR_FLAGS:
                                parent = os.path.dirname(resolved)
                                if parent:
                                    os.makedirs(parent, mode=0o700, exist_ok=True)
                        except OSError as exc:
                            sys.stderr.write(
                                f"[strata-launcher] failed to create dir for {flag}={resolved}: {exc}\n"
                            )
                i += 2
                continue
            i += 1
        cfg["args"] = new_args

    slot_save = cfg.get("slot_save_path")
    if isinstance(slot_save, str) and slot_save.strip():
        resolved_slot = _expand_config_path(slot_save)
        cfg["slot_save_path"] = resolved_slot
        if create_dirs:
            try:
                os.makedirs(resolved_slot, mode=0o700, exist_ok=True)
            except OSError:
                pass
    return cfg


def reclaim_marker_path() -> str:
    """Return the runtime barrier path shared between the launcher and ``bin/strata-sleep-hook``."""
    override = os.environ.get("STRATA_RECLAIM_MARKER", "").strip()
    if override:
        return os.path.expanduser(os.path.expandvars(override))
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.join(runtime_dir, "local-inference", "strata-reclaimed")


def _write_reclaim_marker() -> None:
    """Write the pre-sleep reclaim barrier file so systemd-sleep can proceed."""
    marker = reclaim_marker_path()
    try:
        parent = os.path.dirname(marker)
        if parent:
            os.makedirs(parent, mode=0o700, exist_ok=True)
        with open(marker, "w", encoding="utf-8") as f:
            f.write("ok\n")
    except OSError as exc:
        sys.stderr.write(f"[strata-launcher] SIGUSR1: failed to write {marker}: {exc}\n")


def _load_strata_modules() -> tuple[Any, Any]:
    """Import Strata's ``serve.server`` and ``serve.lifeline`` from ``/usr/share/strata/terminal``."""
    terminal_dir = os.environ.get("STRATA_TERMINAL_DIR", DEFAULT_STRATA_TERMINAL_DIR)
    if terminal_dir not in sys.path:
        sys.path.insert(0, terminal_dir)
    strata_server = importlib.import_module("serve.server")
    lifeline = importlib.import_module("serve.lifeline")
    return strata_server, lifeline


def _clear_ram_cache(reason: str) -> bool:
    """Flush parked RAM conversations to Strata's persistent SSD spill tier and trim host heap.

    Leaves the model weights warm in VRAM when called from the idle timer; ``SIGUSR1``
    follows this with ``svc.unload_waiting(...)`` before S3 sleep.
    """
    if _strata_server is None:
        return False
    svc = getattr(_strata_server, "_active_svc", None)
    if not svc or not svc.loaded():
        return False
    engine = getattr(svc, "engine", None)
    if not engine or not getattr(engine, "proc", None) or not engine.proc.stdin:
        return False
    if not _clear_lock.acquire(blocking=False):
        return False
    try:
        with engine._exclusive_control():
            engine.proc.stdin.write("CLEAR_CACHE\n")
            engine.proc.stdin.flush()
            try:
                resp = engine.lines.get(timeout=30.0)
                if resp is None:
                    sys.stderr.write(
                        f"[strata-launcher] {reason}: engine closed before answering CLEAR_CACHE\n"
                    )
                    return False
                sys.stderr.write(
                    f"[strata-launcher] {reason}: CLEAR_CACHE response: {resp.strip()!r}\n"
                )
                return True
            except Exception as exc:
                sys.stderr.write(f"[strata-launcher] {reason}: lines.get error: {exc}\n")
                return False
    except Exception as exc:
        sys.stderr.write(f"[strata-launcher] {reason}: CLEAR_CACHE error: {exc}\n")
        return False
    finally:
        _clear_lock.release()


def _start_idle_cache_clear_timer() -> IdleCacheClearTimer | None:
    global _active_idle_timer
    try:
        idle_s = float(os.environ.get("LCHAT_STRATA_IDLE_CACHE_CLEAR", "3600") or "0")
    except ValueError:
        idle_s = 0.0
    if _active_idle_timer is not None:
        _active_idle_timer.cancel()
        _active_idle_timer = None
    if idle_s <= 0:
        return None
    sys.stderr.write(
        f"[strata-launcher] idle RAM cache clear armed: {idle_s:.0f} s "
        "(event-driven threading.Timer; flushes parked RAM -> persistent SSD spill)\n"
    )
    timer = IdleCacheClearTimer(
        idle_s,
        get_service=lambda: (
            getattr(_strata_server, "_active_svc", None) if _strata_server is not None else None
        ),
        clear_fn=_clear_ram_cache,
    )
    _active_idle_timer = timer
    return timer


def _reclaim_for_sleep() -> None:
    """Flush parked RAM caches to NVMe spill and unload engine/vision before S3 sleep."""
    with _reclaim_lock:
        try:
            svc = getattr(_strata_server, "_active_svc", None) if _strata_server else None
            if not svc:
                sys.stderr.write(
                    "[strata-launcher] SIGUSR1: service not initialized; skipping unload\n"
                )
                return
            if not svc.loaded():
                sys.stderr.write("[strata-launcher] SIGUSR1: model already unloaded\n")
                return

            idle_deadline = time.monotonic() + 8.0
            cleared = False
            while svc.loaded():
                if svc.fifo.acquire(blocking=False):
                    try:
                        with svc.status_lock:
                            busy = bool(svc.status.get("busy") or svc.status.get("queued"))
                        if not busy:
                            cleared = _clear_ram_cache("SIGUSR1")
                            break
                    finally:
                        svc.fifo.release()
                if time.monotonic() >= idle_deadline:
                    break
                time.sleep(0.25)

            if not svc.loaded():
                sys.stderr.write("[strata-launcher] SIGUSR1: model unloaded before reclaim\n")
                return

            if not cleared:
                sys.stderr.write(
                    "[strata-launcher] SIGUSR1: RAM cache flush skipped or failed before unload\n"
                )

            status = svc.unload_waiting(5.0)
            if status == "unloaded":
                sys.stderr.write(
                    "[strata-launcher] SIGUSR1: unloaded engine + vision "
                    "(VRAM and pinned RAM released)\n"
                )
            elif status == "not loaded":
                sys.stderr.write("[strata-launcher] SIGUSR1: engine already unloaded\n")
            elif status == "busy":
                sys.stderr.write(
                    "[strata-launcher] SIGUSR1: engine busy, could not unload before sleep\n"
                )
            else:
                sys.stderr.write(f"[strata-launcher] SIGUSR1: unload returned {status!r}\n")
        except Exception as exc:
            sys.stderr.write(f"[strata-launcher] SIGUSR1: pre-sleep reclaim error: {exc}\n")
        finally:
            _write_reclaim_marker()


def _handle_sigusr1(_signum: int, _frame: Any) -> None:
    threading.Thread(target=_reclaim_for_sleep, daemon=True, name="strata-sigusr1").start()


def _handle_sigusr2(_signum: int, _frame: Any) -> None:
    pass


def _install_runtime_hooks(strata_server: Any, lifeline: Any) -> None:
    """Attach stderr forwarding, config path expansion, and service lifecycle hooks."""
    global _strata_server
    _strata_server = strata_server

    def _forward_stderr(pipe_r: int) -> None:
        with os.fdopen(pipe_r, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                sys.stderr.write(line)
                sys.stderr.flush()
                if "conversation cache:" in line:
                    svc = getattr(strata_server, "_active_svc", None)
                    if svc and hasattr(svc, "conv_log"):
                        m = strata_server.ConvCacheLog.EVENT.search(line)
                        if m:
                            st = svc.conv_log.state
                            st["parked"], st["bytes"] = int(m.group(3)), int(m.group(4))
                            if m.group(5) is not None:
                                st["evictions"] = int(m.group(5))
                            if m.group(1) != "skipped":
                                st["parks" if m.group(1) == "parked" else "restores"] += 1
                                st["last_event"], st["last_tokens"], st["last_at"] = (
                                    m.group(1),
                                    int(m.group(2)),
                                    time.time(),
                                )
                        else:
                            m2 = strata_server.ConvCacheLog.DROPPED.search(line)
                            if m2:
                                svc.conv_log.state["parked"] = int(m2.group(1))

    orig_popen = lifeline.popen

    def _direct_popen(args: Any, role: str = "engine", **kw: Any) -> Any:
        if role == "engine":
            r, w = os.pipe()
            kw["stderr"] = w
            proc = orig_popen(args, role=role, **kw)
            os.close(w)
            threading.Thread(target=_forward_stderr, args=(r,), daemon=True).start()
            return proc
        if kw.get("stderr") in (None, subprocess.DEVNULL):
            kw["stderr"] = sys.stderr
        return orig_popen(args, role=role, **kw)

    lifeline.popen = _direct_popen

    orig_conv_poll = strata_server.ConvCacheLog.poll

    def _hooked_conv_poll(self: Any, path: Any, start: Any) -> Any:
        if not path or start is None:
            return dict(self.state)
        return orig_conv_poll(self, path, start)

    strata_server.ConvCacheLog.poll = _hooked_conv_poll

    orig_parse_config = getattr(strata_server, "parse_config_text", None)
    if callable(orig_parse_config):

        def _hooked_parse_config_text(text: str, path: Any) -> dict[str, Any]:
            cfg = orig_parse_config(text, path)
            if isinstance(cfg, dict):
                return expand_config_paths(cfg, create_dirs=True)
            return cfg

        strata_server.parse_config_text = _hooked_parse_config_text

    orig_svc_init = strata_server.Service.__init__
    orig_svc_setattr = getattr(strata_server.Service, "__setattr__", object.__setattr__)

    def _hooked_svc_init(self: Any, *a: Any, **kw: Any) -> None:
        orig_svc_init(self, *a, **kw)
        strata_server._active_svc = self
        self._idle_clear_timer = _start_idle_cache_clear_timer()

    def _hooked_svc_setattr(self: Any, name: str, value: Any) -> None:
        orig_svc_setattr(self, name, value)
        if name == "last_request_at" and isinstance(value, (int, float)) and value > 0:
            timer = getattr(self, "_idle_clear_timer", None) or _active_idle_timer
            if timer is not None:
                timer.arm(float(value))

    strata_server.Service.__init__ = _hooked_svc_init
    strata_server.Service.__setattr__ = _hooked_svc_setattr


def build_forward_argv(argv: list[str]) -> list[str]:
    """Construct argv passed to ``serve.server.main()``."""
    prog = argv[0] if argv else "strata-launcher"
    rest = list(argv[1:]) if len(argv) > 1 else []

    if rest:
        if "--engine" not in rest:
            rest = ["--engine", "strata", *rest]
        if "--config" not in rest:
            rest.extend(["--config", default_config_path()])
        if "--port" not in rest:
            rest.extend(["--port", os.environ.get("LCHAT_STRATA_PORT", "20080")])
        if "--host" not in rest:
            rest.extend(["--host", os.environ.get("LCHAT_STRATA_HOST", "127.0.0.1")])
        return [prog, *rest]

    forward_argv = [
        prog,
        "--engine",
        "strata",
        "--config",
        default_config_path(),
        "--port",
        os.environ.get("LCHAT_STRATA_PORT", "20080"),
        "--host",
        os.environ.get("LCHAT_STRATA_HOST", "127.0.0.1"),
    ]
    extra_args = os.environ.get("LCHAT_STRATA_EXTRA_ARGS", "").strip()
    if extra_args:
        forward_argv.extend(shlex.split(extra_args))
    return forward_argv


def main(argv: list[str] | None = None) -> int:
    """Entrypoint for ``bin/strata-launcher`` / ``python3 -m mypai.inference.strata_launcher``."""
    apply_env_defaults()
    apply_memory_limits()
    strata_server, lifeline = _load_strata_modules()
    _install_runtime_hooks(strata_server, lifeline)
    signal.signal(signal.SIGUSR1, _handle_sigusr1)
    signal.signal(signal.SIGUSR2, _handle_sigusr2)
    sys.argv = build_forward_argv(sys.argv if argv is None else argv)
    rc = strata_server.main()
    return int(rc) if isinstance(rc, int) else 0


if __name__ == "__main__":
    raise SystemExit(main())
