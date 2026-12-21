# System `llama-cpp` & `ggml` Usage (Arch 1.x Migration)

Operational guide for running `llama.cpp` and `whisper.cpp` on official Arch Linux `extra` packages (`ggml` 1.x, `llama-cpp` 1.x, `whisper-cpp` 1.9.x), GPU notes for `gfx1100` (RDNA3) and future `gfx1030` (RDNA2) re-enablement, and restoration notes for packages removed when retiring the custom `submodules/aur-packages/libggml-git-hip` split package.

> **Release tracking:** Run `python scripts/update-llama-status.py --days 14 --write` from `submodules/aur-packages/` to compare installed vs. latest official Arch `ggml` / `llama-cpp` / `whisper-cpp` releases and upstream changelogs (`research/llama-status.md` and `research/llama-status-summary.md`).

---

## 1. Why We Switched to Standard Arch Packages

Previously, `submodules/aur-packages/libggml-git-hip` built a single monolithic split package (`libggml-git-hip`, `llama.cpp-git-ggml-hip`, `whisper.cpp-git-ggml-hip`, `python-llama-cpp-git-ggml-hip`, `stable-diffusion.cpp-git-ggml-hip`, `qwen3-tts.cpp-git-ggml-hip`, `parakeet.cpp-git-ggml-hip`, `acestep.cpp-git-ggml-hip`) to get dynamic GGML backends (`CPU`, `BLAS`, `HIP`, `Vulkan`) before Arch packaged them cleanly.

Official Arch `extra` now ships the exact same dynamic-backend architecture (under `/usr/lib/ggml/`) on current 1.x releases:

| Official Arch Package | Role | Key Build Flags / Notes |
| :--- | :--- | :--- |
| `ggml` | Core `libggml.so.1`, `libggml-base.so.1`, and CPU variants (`libggml-cpu-*.so` including `zen4`) | `-DGGML_BACKEND_DL=ON -DGGML_BACKEND_DIR=/usr/lib/ggml -DGGML_CPU_ALL_VARIANTS=ON` |
| `ggml-hip` | `/usr/lib/ggml/libggml-hip.so` (ROCm / AMD HIP backend) | Targets `gfx11*` and `gfx12*` (includes `gfx1100`; drops `gfx9*`/`gfx10*` from `1.3.0-1` onward) |
| `ggml-vulkan` | `/usr/lib/ggml/libggml-vulkan.so` (Vulkan backend via Mesa RADV) | Works across iGPU, `gfx1100`, and `gfx1030`; **required** for `mypai` iGPU services |
| `ggml-blas` | `/usr/lib/ggml/libggml-blas.so` (OpenBLAS CPU backend) | `-DGGML_BLAS=ON -DGGML_BLAS_VENDOR=OpenBLAS` |
| `llama-cpp` | `/usr/bin/llama-server`, `llama-cli`, `llama-bench`, `llama-mtmd-cli`, `llama-quantize`, etc. | `-DLLAMA_USE_SYSTEM_GGML=ON -DLLAMA_BUILD_SERVER=ON -DLLAMA_BUILD_TOOLS=ON -DLLAMA_BUILD_UI=ON` |
| `whisper-cpp` | `/usr/bin/whisper-server`, `whisper-cli`, `whisper-bench`, plus `parakeet-cli` / `libparakeet.so` | `-DWHISPER_USE_SYSTEM_GGML=ON -DWHISPER_BUILD_SERVER=ON -DWHISPER_COMMON_FFMPEG=ON` (`--convert` enabled) |

Official packages such as `digikam` now depend on `extra/llama-cpp` → `extra/ggml`, which conflicted with our older `libggml-git-hip` files. Because `libggml-git-hip` also compiled with `-DGGML_MAX_NAME=160` (changing `sizeof(struct ggml_tensor)` vs. upstream `64`), **all 8** `-git-ggml-hip` packages must be removed together rather than mixed with `extra/ggml`.

### Migration Command Reference

```bash
# 1. Remove all 8 custom libggml-git-hip split packages (use -R so shared ROCm/ffmpeg/openblas deps stay installed)
sudo pacman -R \
  libggml-git-hip \
  llama.cpp-git-ggml-hip \
  whisper.cpp-git-ggml-hip \
  python-llama-cpp-git-ggml-hip \
  stable-diffusion.cpp-git-ggml-hip \
  qwen3-tts.cpp-git-ggml-hip \
  parakeet.cpp-git-ggml-hip \
  acestep.cpp-git-ggml-hip

# 2. Install official Arch ggml backends, llama-cpp, whisper-cpp, and finish system update
sudo pacman -Syu ggml ggml-hip ggml-vulkan ggml-blas llama-cpp whisper-cpp
```

### Post-Switch Verification

```bash
# Confirm ROCm0 (gfx1100 HIP), Vulkan0/Vulkan1, BLAS, and CPU backends all load from /usr/lib/ggml/
llama-cli --list-devices

# Restart and verify the active mypai services backed by llama-server and whisper-server
systemctl --user restart local-tiny.service local-embedding.service local-stt.service
systemctl --user status --no-pager local-tiny.service local-embedding.service local-stt.service
```

---

## 2. Daily `llama.cpp` & `whisper.cpp` Usage

Because `extra/ggml` loads every installed backend plugin dynamically from `/usr/lib/ggml/`, a single `llama-server`, `llama-cli`, `llama-bench`, or `whisper-server` binary can target **HIP**, **Vulkan**, or **CPU/BLAS** at runtime.

### Active `mypai` Services (`local-inference.yml`)

| Service | Port | Binary | Device Selection | Notes |
| :--- | :--- | :--- | :--- | :--- |
| `local-tiny` | `:20081` | `/usr/bin/llama-server` | `--device Vulkan0` (`ROCR_VISIBLE_DEVICES=""`, `HIP_VISIBLE_DEVICES=""`, `GGML_VK_VISIBLE_DEVICES="0"`) | `Nanbeige4.3-3B-Q4_K_M.gguf`, `q4_0`/`q4_0` KV cache, `--kv-unified --flash-attn on --no-jinja --reasoning-budget 0` |
| `local-embedding` | `:20082` | `/usr/bin/llama-server` | `--device Vulkan0` (ROCm hidden, `GGML_VK_VISIBLE_DEVICES="0"`) | `Qwen3-Embedding-0.6B-Q8_0.gguf`, `--embeddings --pooling last --kv-unified --flash-attn on`, `q4_0`/`q4_0` KV cache |
| `local-stt` | `:20090` | `/usr/bin/whisper-server` | `--device 0` (ROCm hidden, `GGML_VK_VISIBLE_DEVICES="0"`) | `ggml-large-v3-turbo-q5_0.bin`, `--convert --flash-attn` |
| `local-rerank` *(disabled)* | `:20086` | `/usr/bin/llama-server` | `--device Vulkan0` | `Qwen3-Reranker-0.6B.Q4_K_M.gguf`, `--reranking` |

> **Unrelated services:** `local-chat-strata` (`:20080`, `strata-engine-git-hip` on `gfx1100`) and `local-tts` (`:20095`, `kokoro-ctl` / ONNX Runtime CPU) do not link `libggml` or `libllama`.

### Selecting HIP, Vulkan, or CPU for Ad-Hoc `llama.cpp` Runs

First inspect visible device IDs:

```bash
llama-cli --list-devices
```

Common invocation patterns:

```bash
# Run on RX 7900 XTX (gfx1100) via HIP / ROCm
llama-server -m /path/to/model.gguf --device ROCm0 -ngl 999 -fa on -ctk q8_0 -ctv q8_0

# Run via Vulkan (select the matching Vulkan index from --list-devices; hide ROCm to avoid HIP init overhead)
ROCR_VISIBLE_DEVICES="" HIP_VISIBLE_DEVICES="" \
  llama-server -m /path/to/model.gguf --device Vulkan0 -ngl 999 -fa on -ctk q8_0 -ctv q8_0

# Run CPU-only (uses auto-selected libggml-cpu-zen4.so / AVX variant + optional OpenBLAS)
ROCR_VISIBLE_DEVICES="" HIP_VISIBLE_DEVICES="" GGML_VK_VISIBLE_DEVICES="" \
  llama-cli -m /path/to/model.gguf --device none -ngl 0 -p "Hello"

# Compare HIP vs. Vulkan throughput directly on the same model
llama-bench -m /path/to/model.gguf -dev ROCm0 -fa 1
llama-bench -m /path/to/model.gguf -dev Vulkan0 -fa 1
```

On consumer RDNA3 (`gfx1100`), **HIP** is typically faster for heavy prompt processing (prefill), while **Vulkan** (RADV) is often competitive or faster on single-stream decode — benchmark both per model before pinning a backend.

---

## 3. GPU Architecture Notes (`gfx1100` & `gfx1030`)

### `gfx1100` (RDNA3 — Primary GPU)

Arch's `extra/ggml-hip` (`1.2.0-3` / `1.3.0-1`) has **no practical regressions** on `gfx1100` compared to our former `libggml-git-hip` build:

- **Native target & WMMA FlashAttention:** `gfx1100` is compiled natively into `libggml-hip.so`. Upstream `ggml 1.3.0` removed the legacy `GGML_HIP_ROCWMMA_FATTN` flag and enables native compiler-intrinsic AMD WMMA (`AMD_WMMA_256B_AVAILABLE`) plus the RDNA3/4 quantized tile FA kernel (`BEST_FATTN_KERNEL_TILE`) automatically without needing `rocwmma`.
- **Quantized KV FlashAttention caveat (`GGML_CUDA_FA_ALL_QUANTS=OFF`):** Arch uses upstream's default `GGML_CUDA_FA_QUANTS="q4_0-q4_0;q8_0-q8_0;f16-f16;bf16-bf16;f8_e4m3-f8_e4m3"`.
  - Symmetric KV caches (`f16`/`f16`, `bf16`/`bf16`, `q8_0`/`q8_0`, `q4_0`/`q4_0`, `f8_e4m3`/`f8_e4m3`) run native FlashAttention kernels at full speed.
  - Asymmetric or non-default KV pairs on **HIP** (e.g., `-ctk q8_0 -ctv q4_0`, or `q4_1`/`q5_0`/`q5_1`) fall back to converting K/V to `f16` (slower, with a runtime warning). Use symmetric KV pairs on HIP or switch to `Vulkan` if you need asymmetric KV quants.
- **HIP Graphs & VMM:** Arch keeps upstream defaults (`GGML_HIP_GRAPHS=ON`, `GGML_HIP_NO_VMM=ON`), matching our previous build. If a specific model triggers a HIP graph hang on ROCm, pass `GGML_CUDA_DISABLE_GRAPHS=1` at runtime.
- **Link flags & libraries:** Arch's `-DCMAKE_HIP_FLAGS=-mcmodel=large` applies only to x86_64 host stubs (needed for multi-arch fatbinary linking) with negligible GPU impact. Upstream `ggml-hip` links `rocblas` + `hipblas` only (`hipblaslt` is unused by `ggml-hip`).

### `gfx1030` (RDNA2 — Future Re-Enablement Guide)

The `gfx1030` card is currently not installed in the machine (physical slot clearance). **When `gfx1030` is installed again, note one major Arch packaging change:**

Starting in Arch **`ggml 1.3.0-1`** (commit `899e5b22`, 2026-12-18), Arch explicitly dropped all `gfx9*` and `gfx10*` targets from `ggml-hip`:

```bash
_amdgpu_targets=$(rocm-supported-gfx | tr ' ;,' '\n' | grep -Ev '^gfx(9|10)' | paste -sd';')
```

This was done because `libggml-hip.so` exceeded the ±2 GiB PC-relative relocation reach at link time when compiling all ROCm targets together. Consequently, **official Arch `ggml-hip` contains no `gfx1030` device code** (while `strata-engine-git-hip` is unaffected and still builds `gfx1030;gfx1100` directly).

When `gfx1030` returns to the machine, choose one of two paths:

#### Option A: Use Official `ggml-vulkan` on `gfx1030` (Recommended First Step)

`extra/ggml-vulkan` (Mesa RADV via `vulkan-radeon`) has no GPU architecture filter and supports `gfx1030` out of the box, often matching or beating HIP on RDNA2 token generation without maintaining any custom packages.

1. Run `llama-cli --list-devices` to find the `VulkanN` index assigned to the `gfx1030` card.
2. Hide ROCm for processes pinned to `gfx1030` so `ggml-hip` does not initialize on it, and target `VulkanN`:

```bash
ROCR_VISIBLE_DEVICES="" HIP_VISIBLE_DEVICES="" \
  llama-server -m /path/to/model.gguf --device Vulkan1 -ngl 999 -fa on -ctk q8_0 -ctv q8_0
```

3. For multi-GPU HIP (`gfx1100`) + Vulkan (`gfx1030`) on the same host, keep `HIP_VISIBLE_DEVICES` pointed only at `gfx1100` for HIP services (like `local-chat-strata`), and pin `GGML_VK_VISIBLE_DEVICES` per Vulkan service.

#### Option B: Rebuild Only `ggml-hip` Locally for `gfx1030;gfx1100`

If you specifically need **HIP/ROCm** on `gfx1030` (for example, dual-GPU ROCm tensor split with `gfx1100` + `gfx1030` in `llama.cpp`), build a narrow-target `ggml-hip` directly from Arch's official `ggml` PKGBUILD so it stays 100% ABI-compatible with installed `extra/ggml`, `extra/llama-cpp`, and `extra/whisper-cpp`:

1. Clone Arch's official `ggml` packaging repo into a scratch directory (match the exact installed `pacman -Q ggml` version!):

```bash
git clone https://gitlab.archlinux.org/archlinux/packaging/packages/ggml.git ~/scratch/arch-ggml
cd ~/scratch/arch-ggml
# Check installed version and checkout the matching tag if HEAD is ahead:
pacman -Q ggml
git log --oneline -n 5
```

2. Edit `PKGBUILD` to narrow `_amdgpu_targets` to only the installed AMD cards (which keeps `libggml-hip.so` well under the ±2 GiB relocation limit) and strip unused non-AMD backends if you only want to rebuild `ggml-hip` fast:
   - Set `_amdgpu_targets="gfx1030;gfx1100"`.
   - Optionally add `-DGGML_CUDA_FA_QUANTS=all` if you also want asymmetric KV cache quants (`q8_0-q4_0`, etc.) on HIP.
   - If building only `ggml-hip` locally, you can disable CUDA/OpenVINO/SYCL/Vulkan in that local build, **as long as `pkgver` and `pkgrel` match the installed `extra/ggml`** and you install **only** the resulting `ggml-hip-*.pkg.tar.zst` (keeping official `extra/ggml`, `extra/ggml-vulkan`, `extra/ggml-blas`, `extra/llama-cpp`, and `extra/whisper-cpp`).
3. Build and install `ggml-hip`:

```bash
makepkg -s
sudo pacman -U ggml-hip-*.pkg.tar.zst
```

4. Verify both cards appear under HIP (`ROCm0` and `ROCm1`):

```bash
llama-cli --list-devices
```

5. **Maintenance note:** Whenever `pacman -Syu` upgrades `extra/ggml`, either re-run steps 1–3 for the new `ggml` version (keeping `ggml-hip` in sync with `libggml-base.so`) or let `pacman -Syu` replace `ggml-hip` with official `extra/ggml-hip` and fall back to Option A (Vulkan) on `gfx1030`.

---

## 4. Removed / Retired Packages from `libggml-git-hip`

All archived PKGBUILDs, patches, and historical notes remain preserved in `submodules/aur-packages/libggml-git-hip/` for reference. None of the items below are needed by active `mypai` services today.

### Summary Matrix

| Removed Package | Status in `mypai` | Official Arch? | How to Restore Later |
| :--- | :--- | :--- | :--- |
| `stable-diffusion.cpp-git-ggml-hip` (`sd-server`, `sd-cli`) | **Disabled** (`local-image` `:20100` has `enabled: false` in `local-inference.yml` & `router.yml`; wired into router/MCP/CLI) | No | AUR `stable-diffusion.cpp-vulkan-git` or `stable-diffusion.cpp-{rocm,vulkan}-bin`, or standalone PKGBUILD against `extra/ggml` |
| `acestep.cpp-git-ggml-hip` (`ace-lm`, `ace-synth`, `ace-server`, etc.) | **Unused** (zero `mypai` references) | No | AUR `acestep.cpp-bin`, or standalone PKGBUILD using archived `acestep-system-ggml.patch` |
| `qwen3-tts.cpp-git-ggml-hip` (`qwen3-tts-server`, `qwen3-tts-cli`) | **Retired** (`local-tts` uses `kokoro-ctl` / `kokoro-onnx` CPU since Phase 10 M3) | No | AUR `qwen3-tts.cpp` (Vulkan-only), or standalone PKGBUILD with archived hybrid/device patches |
| `parakeet.cpp-git-ggml-hip` (`parakeet-server`, `parakeet-cli`) | **Retired** (lost Phase 10 M3 STT A/B to `whisper-server`) | Partial (`parakeet-cli` is included in `extra/whisper-cpp`) | Use `parakeet-cli` from `extra/whisper-cpp`; only rebuild `mudler/parakeet.cpp` if `parakeet-server` is needed |
| `python-llama-cpp-git-ggml-hip` (`llama_cpp`) | **Unused** (`mypai` only uses standalone `gguf`) | No | Project `uv` venv or standalone build with `CMAKE_ARGS="-DLLAMA_BUILD=OFF"` + `llama-cpp-system.patch` |

### Detailed Restoration Notes

#### `stable-diffusion.cpp` (`local-image`, `:20100`)

`local-image` is configured in `local-inference.yml` (`enabled: false`) to run `/usr/bin/sd-server` with `--backend vulkan0,te=cpu` (`z_image_turbo-Q8_0.gguf`, `ae.safetensors`, `Qwen3-4B-Q4_K_M.gguf`).

To re-enable local image generation later:

- **Fastest path (recommended — matches `vulkan0,te=cpu`):** Install `stable-diffusion.cpp-vulkan-git` (or upstream prebuilt `stable-diffusion.cpp-vulkan-bin` / `stable-diffusion.cpp-rocm-bin`) from AUR, verify `/usr/bin/sd-server` is provided, and flip `enabled: true` in `local-inference.yml` and `config/inference/router.yml`.
- **Shared system-`ggml` path (HIP + Vulkan in one binary):** Create a standalone `submodules/aur-packages/stable-diffusion.cpp-git/` PKGBUILD depending on `ggml` (`-DSD_USE_SYSTEM_GGML=ON -DSD_USE_UPSTREAM_GGML=ON`), checking whether the archived `stable-diffusion-system-ggml.patch` and `stable-diffusion-graph-view.patch` in `submodules/aur-packages/libggml-git-hip/` are still required against current upstream `stable-diffusion.cpp` and `extra/ggml` (`GGML_MAX_NAME=64`).

#### `acestep.cpp` (ACE-Step 1.5 Music Generation)

Previously shipped `ace-lm`, `ace-synth`, `ace-server`, `ace-understand`, `neural-codec`, `mp3-codec`, and `quantize` linked dynamically against `libggml`. Not wired into `mypai`.

To restore later:

- **Quickest path:** Install `acestep.cpp-bin` from AUR.
- **Shared system-`ggml` path:** Extract a standalone PKGBUILD from `submodules/aur-packages/libggml-git-hip/` using `acestep-system-ggml.patch` and `-DACESTEP_USE_SYSTEM_GGML=ON` against `extra/ggml` (provides automatic HIP, Vulkan, and CPU backend loading from `/usr/lib/ggml/`).

#### `qwen3-tts.cpp`

Replaced by `kokoro-ctl` (`kokoro-onnx` CPU) for `local-tts` (`:20095`). If Qwen3-TTS is ever revisited:

- AUR's `qwen3-tts.cpp` is Vulkan-only and does **not** include our custom hybrid CPU/GPU split (`QWEN3_TTS_TRANSFORMER_FORCE_CPU`, `QWEN3_TTS_VOCODER_FORCE_CPU`), `--device` flag, or OpenAI voice-name fallback.
- All 9 custom patches (`qwen3-tts-*.patch`) and design notes (`qwen3-tts-modifications.md`) remain archived in `submodules/aur-packages/libggml-git-hip/`.
- **ABI / op caveat:** Verify whether upstream `qwen3-tts.cpp` still calls the removed `GGML_OP_DIAG_MASK_*` ops (previously shimmed by `ggml-diag-mask.patch`) before linking against `extra/ggml` 1.x; if so, either build `qwen3-tts.cpp` with its own vendored `ggml` or update its attention mask ops.

#### `parakeet.cpp` & `python-llama-cpp`

- **`parakeet.cpp`:** `extra/whisper-cpp` already provides `/usr/bin/parakeet-cli` and `/usr/lib/libparakeet.so` linked against `extra/ggml`. Only if an HTTP `parakeet-server` is ever needed again would `mudler/parakeet.cpp` need a standalone PKGBUILD (archived patch: `parakeet-system-ggml.patch`).
- **`python-llama-cpp`:** Completely unused in `mypai`. If needed for an external script, prefer an isolated `uv` virtualenv or rebuild with `CMAKE_ARGS="-DLLAMA_BUILD=OFF"` and `llama-cpp-system.patch` against `extra/llama-cpp`.

#### Retired `libggml` / `llama.cpp` Patches

The following custom patches from `libggml-git-hip` are intentionally retired and should **not** need re-application:

- **`jina-reranker-v3.patch`:** `local-rerank` uses `Qwen3-Reranker-0.6B` with upstream `--reranking`, not Jina's embedding projector.
- **`ggml-diag-mask.patch`:** Only existed to bridge older `whisper.cpp` / `qwen3-tts.cpp` against newer `libggml`; `extra/whisper-cpp` builds cleanly against `extra/ggml` 1.x.
- **`-DGGML_MAX_NAME=160`:** Reverted to upstream standard `GGML_MAX_NAME=64` ABI.
- **`rdna2-optimized-tile.patch`:** Already retired prior to `12550` (and RDNA2 uses Vulkan or upstream kernels).
