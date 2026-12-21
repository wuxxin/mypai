# Local Strata Chat & Vision Service (`local-chat-strata`, `:20080`)

`local-chat-strata.service` (defined in `local-inference.yml`, launched via `bin/strata-launcher` → `src/mypai/inference/strata_launcher.py`, and configured declaratively in `config/inference/strata.json`) runs the **Qwen3.8-Flash-Next (Swift 1.5 GSQ-RCO)** MoE model with LLM chat, multimodal BF16 vision, bilingual MTP speculative drafting, and runtime projective control on AMD RDNA3 (Navi 31 / RX 7900 XTX).

- **Engine Package:** `submodules/aur-packages/strata-engine-git-hip/` (`strata` `v0.2.36.1`, `/usr/lib/strata/engine/strata` + `/usr/share/strata/terminal/serve/server.py`).
- **Vision Subsystem:** `/usr/lib/strata/engine/strata-vision-hip` (`BF16` GPU encoder) with `/usr/lib/strata/engine/strata-vision` CPU fallback.
- **Canonical Configs:** `config/inference/strata.json` and the 48-row `gfx1100` `hipBLASLt 100500` tuning table `config/inference/strata-hipblaslt.txt` (deployed to `~/.config/mypai/inference/` or `/usr/share/mypai/config/inference/`).
- **Concurrency:** Strict `concurrency=1` (`--parallel 1` / single-slot dGPU residency); `local-tiny` (`:20081`), `local-embedding` (`:20082`), and `local-fim` (`:20083`) are offloaded to iGPU `Vulkan0` so routine calls never contend with active Strata turns.

---

## 1. Architecture & Memory Profile

The deployment uses a hybrid dGPU VRAM / Host DDR4 RAM split tuned for RX 7900 XTX (`24,560 MiB` VRAM, `gfx1100`) and `117.76 GiB` host RAM:

- **24 GiB dGPU VRAM (`hip0`, `~23,978 MiB` total):**

  - Dense layers, attention projections, shared embeddings, and elastic HIP VMM KV cache (`--kv k8v4 --kv-grow`, `--vram-reserve-mib 576`).
  - Bilingual (DE + EN) speculative MTP draft head (`--drafting mtp`, `--spec 4 --spec-min-p 0.58 --suffix-draft 3 --lookup-chain 2`).
  - Runtime projective control vector (`--control-vector-scaled ... --control-vector-layer-range 4 44 --cvec-mode project`).
  - `strata-vision-hip` BF16 multimodal projector (`1,244 MiB`, `max_tokens: 1024`).

- **117.76 GiB Host RAM (`~89.0 GiB` engine RSS):**

  - Expert weight arena budgeted at `42,000 MiB` (`STRATA_ARENA_RELEASE=0`, retained permanently without SSD re-reads).
  - PLE n-gram table (Shard 2) locked in RAM (`--ple-io ram`, `LimitMEMLOCK=infinity`, `HSA_USERPTR_FOR_PAGED_MEM=1`).
  - Prompt cache (`6` slots) + in-RAM conversation cache (`8` slots, `16,384 MiB` cap, `6,144 MiB` min-free-RAM guard, `4,096` min-tokens filter keeping Pulse/hook micro-calls out) backed by a `24,576 MiB` persistent NVMe spill tier (`~/.local/state/strata/spill`, `--conversation-spill-persist`).

---

## 2. `strata-launcher` & Tuning Defaults

`src/mypai/inference/strata_launcher.py` (`bin/strata-launcher`) wraps `strata` execution inside `local-inference.slice`:

- **Portable config expansion:** Expands `~`, `$HOME`, `$XDG_STATE_HOME`, and `$XDG_CACHE_HOME` in `--conversation-spill-dir`, `--expert-profile-save`, and `--slot-save-path`, creating state directories automatically inside `~/.local/sandbox/local-inference/`.
- **Calibrated `gfx1100` `hipBLASLt` tuning:** Exports `STRATA_HIPBLASLT_TUNING` pointing to `~/.config/mypai/inference/strata-hipblaslt.txt` (falling back to `/usr/share/strata/terminal/tools/hip/gfx1100-hipblaslt-100500.txt`), eliminating `hipBLASLt` shape-mismatch warnings across `T=4096, 8192, 16384`.
- **RDNA3 kernel environment defaults (`ENGINE_ENV_DEFAULTS`):** Applies verified Navi 31 WMMA/GDN/PLE/fusion flags (`STRATA_WMMA_GEMM=1`, `STRATA_PF_PAD=1`, `STRATA_PLE_COMPACT=1`, `STRATA_HIP_WMMA=1`, `STRATA_SPEC_COST=1`, etc.) without setting removed upstream variables (`STRATA_PREFILL_ROUTED_STREAM` was dropped in Strata `v0.2.29`).
- **Unlimited HIP memory rlimits:** Sets `RLIMIT_MEMLOCK`, `RLIMIT_AS`, and `RLIMIT_DATA` to infinity (`local-inference.yml` also declares `limit_memlock: infinity` etc.) for zero-swap paging under `240,384` context.

---

## 3. Model Acquisition & Verification

Acquire the Strata Shard 1 + Shard 2 GGUFs, native pack, tokenizer runtime, MTP drafter, and BF16 vision `mmproj` declaratively via `bin/local-download`:

```bash
# Inspect or download all Strata chat + vision artifacts derived from strata.json
local-download active-models --only chat --dry-run
local-download active-models --only chat

# Check Strata version and running health
strata --version
curl -sf http://127.0.0.1:20080/v1/models | jq
```

---

## 4. Persistent NVMe Spill & S3 Sleep Reclaim (`bin/strata-sleep-hook`)

### 1. Persistent SSD Conversation Tier (`--conversation-spill-persist`)

When multi-agent runs evict deep contexts from the 8 in-RAM conversation slots, Strata writes compressed snapshots asynchronously to `~/.local/state/strata/spill/fp-<model-fingerprint>/` (inside `~/.local/sandbox/local-inference/.local/state/strata/spill`). A `24,576 MiB` LRU budget is managed directly by Strata with zero external janitor, surviving restarts and reboots.

### 2. S3 Suspend VRAM Reclaim (`SIGUSR1` / `SIGUSR2`)

During host S3 deep suspend, `amdgpu` must evict all 24 GiB of VRAM into system RAM, which would deadlock the kernel page allocator while Strata holds ~89 GiB of host RAM. `bin/strata-sleep-hook` installs `/usr/lib/systemd/system-sleep/local-chat-strata.sh` plus `SYSTEMD_SLEEP_FREEZE_USER_SESSIONS=false` systemd sleep drop-ins:

```bash
sudo bin/strata-sleep-hook install
bin/strata-sleep-hook status
```

1. **Pre-suspend (`SIGUSR1`):** The hook locates the `strata-launcher` PID, sends `SIGUSR1`, and waits up to `30 s` for `$XDG_RUNTIME_DIR/local-inference/strata-reclaimed` (which `local-chat-strata` exposes solely inside its own runtime directory while keeping `xdg_runtime: false`).
2. **Flush & unload:** `strata_launcher.py` flushes parked RAM conversations to NVMe spill via `CLEAR_CACHE`, unloads `strata-host` and `strata-vision-hip`, frees all 24 GiB VRAM + ~74 GiB RAM while keeping `:20080` alive, and touches `strata-reclaimed` so sleep proceeds immediately.
3. **Post-suspend wake (`SIGUSR2`):** Accepted as an explicit no-op; Strata reloads transparently on the next request and re-adopts the spilled NVMe conversations.

### 3. Dedicated ZFS Storage Dataset (`rpool/data/user-cache`)

Host NVMe spill storage uses a dedicated `recordsize=1M` dataset (`quota=30G`, `compression=off`, `sync=disabled`) so 24 GiB LRU snapshots restore at multi-GB/s without contending with the root pool.
