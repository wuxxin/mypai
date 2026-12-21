# Core-Technology Update & Feature Integration Flow

Repeatable operational workflow for tracking upstream releases of our core runtime technologies (**oh-my-pi**, **Strata**, **Dagu**, system **ggml / llama-cpp / whisper-cpp**, and **Signal `signal-cli` / `libsignal-client`**), rebuilding or upgrading packages safely, and adopting new upstream capabilities into MyPAI workloads without regressions.

---

## Core Technology Tracking Map

| Component | Package / Source | Raw Status Script (`submodules/aur-packages/`) | Curated Summary | Upgrade Path |
| :--- | :--- | :--- | :--- | :--- |
| **oh-my-pi (`omp`)** | Custom PKGBUILD (`submodules/aur-packages/oh-my-pi-git/`, `can1357/oh-my-pi`) | `python scripts/update-oh-my-pi-status.py --days 7 --write` | `research/oh-my-pi-status-summary.md` | Patch check → warm-cache `makepkg` → `namcap` → `pacman -U` → `mypai` gateway upgrade |
| **Strata** | Custom PKGBUILD (`submodules/aur-packages/strata-engine-git-hip/`, `Niko1221/Strata`) | `python scripts/update-strata-status.py --days 7 --write` | `research/strata-status-summary.md` | Snapshot-chain patch regen → `AMDGPU_TARGETS="gfx1030;gfx1100" makepkg -C --nocheck` → `namcap` → `pacman -U` → `local-inference` restart |
| **Dagu** | AUR `dagu` / local `submodules/aur-packages/dagu/` (`dagu-org/dagu`) | `python scripts/update-dagu-status.py --days 14 --write` | `research/dagu-status-summary.md` | AUR `dagu` (or local `makepkg -C`) → verify embedded Tailwind UI → restart `mypai-dagu*` via gateway |
| **`mypai-git` (AUR self-package)** | PKGBUILD (`submodules/aur-packages/mypai-git/`, `wuxxin/mypai`) | `makepkg` + `namcap -i` + isolated FHS staging test | `web-dist` + `diff-renderer` + `/usr/share/mypai` | `makepkg` → `namcap` → `pacman -U` → `sandbox-ctl install <app> --new-config-from /usr/share/mypai/manifests` |
| **`ggml` / `llama-cpp` / `whisper-cpp`** | Official Arch `extra` (`ggml`, `ggml-{hip,vulkan,blas}`, `llama-cpp`, `whisper-cpp`) | `python scripts/update-llama-status.py --days 14 --write` | `research/llama-status-summary.md` & [Inference Overview](inference/index.md#4-system-ggml-llama-cpp-backend-notes) | `sudo pacman -Syu` → verify `llama-cli --list-devices` → restart `local-tiny`, `local-embedding`, `local-fim` |
| **Signal (`signal-cli` & `libsignal-client`)** | AUR `libsignal-client` + `signal-cli` (`AsamK/signal-cli`, `signalapp/libsignal`) | `python scripts/update-signal-status.py --days 30 --write` | `research/signal-status-summary.md` | Upgrade `libsignal-client` first → rebuild/upgrade `signal-cli` against matching JNI JAR → restart `mypai-signal-cli` → `signal-ctl test` |

> **LifeOS overlay updates** follow a separate dedicated procedure in the [LifeOS Upgrade Runbook](lifeos-upgrade-runbook.md).

---

## End-to-End Upgrade & Integration Lifecycle

```mermaid
flowchart TD
    S1["1. Refresh Raw Status Dumps<br/>update-*-status.py --write"] --> S2["2. Curate Preview & Audit Impact<br/>*-status-summary.md + repo grep"]
    S2 --> S3["3. Decide Options & Scope<br/>targets, patches, config toggles"]
    S3 --> S4["4. Build / Upgrade & Offline Gates<br/>makepkg, namcap, ldd, strings, BUILD.json"]
    S4 --> S5["5. Install Binaries & Repo Configs<br/>pacman -U / -Syu + repo edits + make all/docs"]
    S5 --> S6["6. Deploy via Principal Gateway<br/>POST /v1/system/upgrade or /restart"]
    S6 --> S7["7. Live Verification & Finalize<br/>health checks + finalize summary + todo.md"]
    S7 --> S8["8. Integrate New Capabilities<br/>adopt features into omp/Dagu/inference workloads"]
```

---

## Stage 1: Refresh Upstream Status Dumps

Run from `submodules/aur-packages/` before planning any upgrade:

```bash
python scripts/update-oh-my-pi-status.py --days 7 --write
python scripts/update-strata-status.py --days 7 --write
python scripts/update-dagu-status.py --days 14 --write
python scripts/update-llama-status.py --days 14 --write
python scripts/update-signal-status.py --days 30 --write
```

Each script inspects upstream non-destructively (bare makepkg mirror for `-git` packages, or top-level `scratch/<name>.git` blobless bare cache for release-tarball packages), auto-detects the installed baseline version via `pacman -Q`, and writes the raw dump into `submodules/aur-packages/research/<name>-status.md`.

Important baseline caveat:

- If a system upgrade already replaced a binary on disk (for example AUR `dagu`) before the running daemon was restarted, pass `--since <running-tag>` (such as `--since v2.29.2`) so the raw dump captures the full delta between the **running** version and the **newly installed** version.

---

## Stage 2: Curate System-Facing Preview & Impact Audit

Review each raw `<name>-status.md` dump and add an **`Upcoming (preview)`** entry at the top of `<name>-status-summary.md` (append-only, privacy-neutral — no hostnames, usernames, or home paths).

Filter upstream churn into four buckets:

1. **Breaking / architecture — needs action or audit:** Config key removals/renames, default behavior flips (such as `task.capEffortAtParent`), schema/API renames (such as Dagu `projects` → `namespaces`), RPC/extension API breaks, or dropped GPU targets.
2. **Runtime & integration notes:** Changes affecting `OmpHooksBridge.ts`, `PrincipalIoExtension.ts`, `LoopGuard.ts`, `strata_launcher.py`, `:21080` `local-router`, `:22080/dagu/mcp`, `peers-mcp`, or `principal-mcp`.
3. **New workload possibilities:** Upstream capabilities that unlock cleaner or stronger MyPAI workflows (for example, new Strata shape engines like `strata-nemochonk`, Dagu native `omp` `harness.run` / `dagu_watch` / `fail_on`, or `omp` `/reload` and `model-instructions/`).
4. **Package-side pre-build notes:** Local patch touchpoint diffs, removed upstream subpackages (such as `python/robomp`), CMake/Bazel/Tailwind build changes, and dependency updates.

Audit every breaking item directly against canonical repo files (`omp/agent/`, `config/inference/`, `local-inference.yml`, `mypai.yml`, `workflows/dagu/`, `src/omp-extensions/`, `src/mypai/`) before starting a build.

---

## Stage 3: Build / Upgrade & Offline Verification Gates

### Custom `-git` PKGBUILDs (`strata-engine-git-hip`, `oh-my-pi-git`)

1. **Regenerate patches cleanly via snapshot chain (never hand-fix hunk offsets):**
   - Create a clean scratch worktree under top-level `scratch/` at upstream `main`.
   - Apply each patch in `PKGBUILD` `prepare()` order, `git add -A && git commit`, capturing each snapshot SHA with `git rev-parse HEAD` immediately.
   - Export regenerated patches via `git diff <prev-sha> <new-sha>`, and prove that applying all regenerated patches onto clean `main` yields the exact chain-tip `git write-tree` hash.
   - Remove the temporary scratch worktree when done.
2. **Build with package-specific hygiene:**
   - **`strata-engine-git-hip`:** Clean build with `AMDGPU_TARGETS="gfx1030;gfx1100" makepkg -C --nocheck` (ensuring `prepare()` never re-applies onto a patched checkout).
   - **`oh-my-pi-git`:** Preserve warm Bazel caches by surgically resetting only patched files in `src/oh-my-pi` (`git -C src/oh-my-pi checkout -- <files>`, removing patch-created files like `bazel/patches/opusic-sys-dynamic.patch`) and deleting `pkg/` before `makepkg` (never `git clean -fd` inside `src/oh-my-pi`).
3. **Metadata & quality gates (required before install):**
   - Run `updpkgsums` and `makepkg --printsrcinfo > .SRCINFO`.
   - Run `namcap PKGBUILD` and `namcap *.pkg.tar.zst` (0 errors on `oh-my-pi-git`; accepted optional-tooling baseline on `strata-engine-git-hip`).
   - Run binary smoke checks inside `pkg/`:
     - **`strata-engine-git-hip`:** `--version` on `strata` and shipped shape engines; `ldd` across all binaries confirms **zero `libggml`/`libllama` linkage** and zero missing libs; `strings` confirms `CLEAR_CACHE: flushed` and `CLEARED %zu`; `BUILD.json` records expected version, `["gfx1030", "gfx1100"]`, and both vision readers.
     - **`oh-my-pi-git`:** `omp --version`; `ldd pi_natives.linux-x64.node` confirms dynamic links to `/usr/lib/libopus.so.0` and `/usr/lib/libpcre2-8.so.0`; verify `/usr/share/oh-my-pi/python/omp-rpc/dist/*.whl` and `browser-relay-extension.json.zst` are present.

### System & AUR-Tracked Packages (`ggml`, `llama-cpp`, `whisper-cpp`, `dagu`)

- Upgrade with `sudo pacman -Syu` (and AUR helper for `dagu`).
- For `ggml` / `llama-cpp` / `whisper-cpp`, confirm `/usr/lib/ggml/` backends (`ROCm0`, `Vulkan0`, `BLAS`, CPU) with `llama-cli --list-devices` (see [Inference Overview](inference/index.md#4-system-ggml-llama-cpp-backend-notes)).
- For `dagu`, verify AUR's `PKGBUILD` includes the Tailwind v4 `source('..')` fix so embedded Web UI CSS is intact before restarting Dagu services.

### MyPAI AUR Package (`submodules/aur-packages/mypai-git/`)

1. **Build & FHS checks:** From `submodules/aur-packages/mypai-git/`, `makepkg` builds the Python wheel (`pyproject.toml`), compiles `web/` with `bun install --frozen-lockfile && bun run build`, and installs pure-JS `tools/diff-renderer` deps (`--production`), packing `/usr/bin/*` (never `omp`/`agy`/`claude`/`codex`), `/usr/lib/python*/site-packages/mypai/`, and `/usr/share/mypai/{manifests,config,skills,plugins,workflows,omp,gemini,omp-extensions,web-dist,diff-renderer,wrappers}`.
2. **Metadata & lint gates:** Regenerate `.SRCINFO` (`makepkg --printsrcinfo > .SRCINFO`) and verify `namcap -i PKGBUILD` and `namcap -i mypai-git-*.pkg.tar.zst` pass with zero errors.
3. **Dual-mode upgrade behavior:** On AUR-installed hosts (`LAUNCHER_INSTALL_SOURCE=/usr/share/mypai`), `pacman -U` upgrades system binaries/assets and Gateway `POST /v1/system/upgrade` runs manifest-reinstall-only (updating user configs/units cleanly without git preflight or overwriting `~/.local` dev overrides); on dev-repo hosts, `POST /v1/system/upgrade` runs full `scriptcopy -> install -> restart`.

### MyPAI SemVer Release & AUR `mypai-git` Tagging Checklist

- **Versioning invariant (SSOT):** `[project].version` in `pyproject.toml` and annotated SemVer tags (`vX.Y.Z`) on `main` are the canonical release version. `submodules/aur-packages/mypai-git/PKGBUILD` `pkgver()` derives `<tag>.r<commits>.g<short7>` automatically via `git describe --long --tags --abbrev=7` without ever needing `epoch`.
- **Monotonicity rule (`vercmp`):** Always verify `vercmp <new_pkgver> <prev_pkgver> > 0` before tagging or pushing. For example, Phase 14's fallback `pkgver` (`0.3.0.r668.g921aac3`) advances cleanly to Phase 15's tagged **`0.4.0.r0.g...`** via `v0.4.0` (`vercmp 0.4.0.r0.g0000000 0.3.0.r668.g921aac3` returns `> 0`) with zero `epoch` bump.

Step-by-step release procedure:

1. Bump `version` in `pyproject.toml` and the fallback `pkgver=` string in `submodules/aur-packages/mypai-git/PKGBUILD`.
2. Run offline verification gates: `make all && make overlay-test && make docs`, plus the isolated `--no-system-site-packages` CI check (`uv venv scratch/ci-venv && uv pip install --python scratch/ci-venv/bin/python -e ".[test,docs]" && make VENV=scratch/ci-venv ci`, removing `scratch/ci-venv` afterwards).
3. Commit cleanly on `main` and create an annotated SemVer tag: `git tag -a vX.Y.Z -m "Release vX.Y.Z — <phase summary>"`.
4. Rebuild `submodules/aur-packages/mypai-git/` (`makepkg -C`, `makepkg --printsrcinfo > .SRCINFO`, `namcap -i PKGBUILD mypai-git-*.pkg.tar.zst`), verify `vercmp <new_pkgver> <prev_pkgver> > 0`, and commit the updated `PKGBUILD`/`.SRCINFO` plus submodule pointer.

---

## Stage 4: Install Binaries & Deploy Repo Configs

1. Install locally built packages on the host:

```bash
sudo pacman -U submodules/aur-packages/strata-engine-git-hip/strata-engine-git-hip-*.pkg.tar.zst
sudo pacman -U submodules/aur-packages/oh-my-pi-git/oh-my-pi-git-*.pkg.tar.zst
```

2. Apply any required config/profile/DAG/extension updates **in the repository first** (never hand-edit derived copies under `~/.omp`, `~/.gemini`, `~/.config/mypai`, or `~/.config/dagu`).
3. Run offline validation before live rollout:

```bash
make all
make docs
```

4. Deploy updated manifests/configs and restart affected units through **Principal Gateway** (`HIGH-RISK` principal approval runs host preflight → `sandbox-ctl scriptcopy` → `sandbox-ctl install` → unit restarts):

```bash
# Example: deploy local-inference.yml or mypai.yml changes
curl -X POST http://127.0.0.1:22085/v1/system/upgrade \
  -H "Content-Type: application/json" \
  -H "X-MyPAI-Peers-Role: admin" \
  -H "Authorization: Bearer $PRINCIPAL_GATEWAY_TOKEN" \
  -d '{"target":"mypai","source":"cli","caller_type":"interactive-terminal"}'
```

---

## Stage 5: Live Verification & Finalizing Status Logs

After installation and service restarts, run component-specific live checks (see also [Live E2E Testing](e2e-testing.md)):

- **oh-my-pi:** `omp --version`, `make bridge-smoke`, verify extensions load cleanly and specialist thinking levels + shared MCP servers behave as configured.
- **Strata / local inference:** Verify `http://127.0.0.1:21080/health` (`status: "ok"`), Principal Gateway `/v1/overview?include_host=1` GPU VRAM/GTT telemetry, `local-chat-strata` startup logs (`--kv-grow`, `hipBLASLt`), and `SIGUSR1` `CLEAR_CACHE` reclaim.
- **Dagu:** Verify `:22080/dagu` reports the new version (`restartRequired: false`), `:22080/dagu/mcp` responds, both `mypai-dagu-local` and `mypai-dagu-cron` workers register on `:50055`, and a smoke DAG run completes.
- **Signal (`signal-cli` & `libsignal-client`):** Restart `mypai-signal-cli.service` (and `mypai-gateway.service` if needed) and run `signal-ctl test` to verify JSON-RPC (`:20888`), SSE delivery, polls, and reactions.

Once live-verified:

1. Convert the **`Upcoming (preview)`** section in `submodules/aur-packages/research/<name>-status-summary.md` into a dated finalized entry (recording final built artifact details and post-install notes).
2. Update any version references or caveats in `docs/` (and verify with `make docs`).

---

## Stage 6: Integrating New Upstream Capabilities into MyPAI

Not every new upstream feature should be turned on blindly during a binary upgrade. Separate **safe binary upgrade** (Stages 1–5) from **new feature adoption** (Stage 6):

1. **Track candidates in [Backlog & TODO](todo.md)** under `- integrate update core binaries`, linking directly to the relevant `research/*-status-summary.md` entries.
2. **Apply MyPAI architectural filters before adopting:**
   - **Single source of truth & no implicit magic:** Avoid overlapping config layers or silent fallbacks (for example, keep `omp-call`/`llm-call` vs. Dagu native `harness.run` boundaries explicit).
   - **Sandbox & secret boundary preservation:** Confirm new agent/MCP/runner features respect `sandbox-ctl` confinement, KeePassXC secret scoping, and the 4-tier `PEERS_ROLE` policy.
   - **Resource envelope discipline:** Benchmark VRAM/GTT/RAM impact alongside Strata's resident MoE and the 8 GiB iGPU carveout before enabling new resident engines or services.
3. **Roll out incrementally:** Adopt one capability per focused change with unit/regression tests, doc updates (`make docs`), and a Principal Gateway live upgrade.
