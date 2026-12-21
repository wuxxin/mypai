# LifeOS Fresh Install & Upgrade Runbook

Canonical, repeatable procedures for both a **fresh host install** and an **in-place distribution upgrade** of **MyPAI + LifeOS** (`~/.claude/LIFEOS`, proven on `v7.40.4 → v8.761.0 → v10.0.311.1` + Phase 11) on this Linux `omp` host. For `omp` harness upgrades, see `submodules/aur-packages/oh-my-pi-git/README.md` and [`lifeos-omp-architecture.md`](lifeos-omp-architecture.md); for the full map of host-installed binaries, configs, and symlinks, see the Installed-Files Map in [Host Topology](host-topology.md).

---

## 1. Version Semantics (Never Conflate)

- **Distribution version:** GitHub release tag / `~/.claude/LIFEOS/VERSION` (4-part `Major.Minor.Feature.Patch` since v10; `8.761.0` maps to `8.0.761.0`).
- **Constitution / Algorithm:** `LIFEOS/CONSTITUTION.md` (replaced `LIFEOS_SYSTEM_PROMPT.md` + `CLAUDE.md` in v10) and `LIFEOS/ALGORITHM/LATEST`.
- **Skill frontmatter `version:`:** Individual component version.

---

## 2. Fresh Install Workflow (`v10.0.311.1` + Phase 11)

Canonical end-to-end procedure for provisioning a new Linux host from scratch (referenced from `README.md`).

### Step 2.1 — Model & Sandbox Bootstrap

Clone the repository, fetch all 14 active production model artifacts using the Phase 11 SSOT downloader (`bin/local-download active-models`, covering `qwen3.8-flash-next`, `Nanbeige4.3-3B`, `Qwen3-Embedding-0.6B`, CPU `sherpa-onnx` `parakeet-tdt-0.6b-v3-int8`, and CPU `kokoro-onnx`), install the Strata S3 sleep hook, and deploy all four declarative `sandbox-ctl` v2 sandboxes:

```bash
git clone --recursive https://github.com/wuxxin/mypai.git
cd mypai

# 1. Active local models (14 artifacts derived from local-inference.yml) & Strata S3 sleep hook
./bin/local-download active-models --dry-run   # optional plan inspection (--models-dir <dir>, --only <role>)
./bin/local-download active-models
sudo ./bin/strata-sleep-hook install

# 2. Sandbox engine, sudoers, KeePassXC secrets & all four declarative sandboxes
./bin/sandbox-ctl scriptcopy
./bin/sandbox-ctl system sandbox-sudo.rules install
./bin/sandbox-ctl secret install
./bin/sandbox-ctl install local-inference --new-config-from .
./bin/sandbox-ctl install mypai --new-config-from .
./bin/sandbox-ctl install signal --new-config-from .
./bin/sandbox-ctl install syncthing --new-config-from .
```

- `sandbox-ctl install mypai --new-config-from .` creates `~/.omp`, the `~/.claude -> .omp` symlink, `~/.local/bin/*`, `~/.codex/auth.json`, and the 3-layer systemd units (`mypai-{io,core,workflows}.target`) so LifeOS installs straight into `~/.omp` through `~/.claude`.
- **Optional GNOME mobile integration (GSConnect):** On GNOME desktops, enable `gnome-shell-extension-gsconnect` (never install `kdeconnectd`, which conflicts on ports `1714–1764`) and verify read-only D-Bus reachability (zero re-pairing across upgrades):

    ```bash
    sudo pacman -S --needed gnome-shell-extension-gsconnect
    gnome-extensions enable gsconnect@andyholmes.github.io
    python3 -m mypai.desktop.gsconnect --check
    ```

### Step 2.2 — Install LifeOS `v10.0.311.1` into `~/.claude` (`-> ~/.omp`) & `~/agent-private/lifeos`

1. **Verify symlink & private data home:**

    Confirm `~/.claude` is a symlink to `~/.omp` (`ls -ld ~/.claude`) and create the local-only private data home `~/agent-private/lifeos` (local git repository with **no remote**):

    ```bash
    mkdir -p "$HOME/.omp" "$HOME/agent-private/lifeos"
    [ -L "$HOME/.claude" ] || ln -sfn .omp "$HOME/.claude"
    ```

2. **Download & unpack the `danielmiessler/LifeOS` release tarball:**

    ```bash
    VER="10.0.311.1"
    curl -L "https://api.github.com/repos/danielmiessler/LifeOS/tarball/v${VER}" -o "/tmp/lifeos-v${VER}.tar.gz"
    mkdir -p "/tmp/lifeos-v${VER}"
    tar -xzf "/tmp/lifeos-v${VER}.tar.gz" --strip-components=1 -C "/tmp/lifeos-v${VER}"
    ```

3. **Run the LifeOS installer bootstrap:**

    ```bash
    cd "/tmp/lifeos-v${VER}/LifeOS"
    LIFEOS_NO_LAUNCH=1 LIFEOS_SKIP_ALIAS=1 bash install/install.sh
    ```

4. **Run `InstallAll.ts` against `~/.claude` & `~/agent-private/lifeos`:**

    Run from `/tmp/lifeos-v${VER}/LifeOS/install/skills/LifeOS` (or `~/.claude/skills/LifeOS`), declining upstream macOS/core services managed by MyPAI (`com.lifeos.pulse`, `com.lifeos.pulse-menubar`, `com.lifeos.modelsync`):

    ```bash
    cd "/tmp/lifeos-v${VER}/LifeOS/install/skills/LifeOS"
    LIFEOS_CONFIG_DIR="$HOME/agent-private/lifeos" \
      bun Tools/InstallAll.ts --yes --json --config-root ~/.claude \
      --decline-services com.lifeos.pulse,com.lifeos.pulse-menubar,com.lifeos.modelsync
    ```

    - Fresh installs place **Core skills** by default — optional non-Core skills (such as `DJSet` or `Fal`) are omitted unless explicitly added later.

5. **Wire and verify the private data-home symlinks:**

    Run the data-home setup scripts under **`skills/LifeOS/Tools/`** (note: `skills/LifeOS/Tools/`, **not** `LIFEOS/TOOLS/`):

    ```bash
    bun ~/.claude/skills/LifeOS/Tools/LinkUser.ts --config-root ~/.claude --config-dir "$HOME/agent-private/lifeos" --apply
    bun ~/.claude/skills/LifeOS/Tools/ScaffoldUser.ts --config-root ~/.claude --config-dir "$HOME/agent-private/lifeos" --apply
    bun ~/.claude/skills/LifeOS/Tools/Migrate.ts --config-root ~/.claude --apply
    ls -ld ~/.claude/LIFEOS/USER ~/.claude/LIFEOS/MEMORY
    ```

    Verify that both `~/.claude/LIFEOS/USER` and `~/.claude/LIFEOS/MEMORY` symlink into `~/agent-private/lifeos/` before continuing.

### Step 2.3 — Mandatory v10 User-Config Invariants

Enforce these v10 requirements immediately after scaffolding `~/agent-private/lifeos/USER/CONFIG/` (each caught live during the `v10.0.311.1` cutover):

- **`USER/CONFIG/PREFERENCES.md` (`subagentDigest` headings):** MUST contain all three required section headings — `## Repo conventions`, `## Environment`, and `## Code invariants` — or `LIFEOS/TOOLS/StartupContext.ts` fails with `DigestHeadingMissing` on every subagent digest path.
- **`USER/CONFIG/settings.user.json` (`MergeSettings` array rule):** MUST use `{ "__merge": "append", "values": [...] }` for all array keys (including `hooks`, `permissions.deny`, and `permissions.ask`) — never place plain arrays in user layers, and **never** hand-edit `~/.claude/settings.json` directly, otherwise `MergeSettings` on `SessionStart` refuses to overwrite `settings.json` with a backport verification error.
- **Optional secret pre-commit hook:** If `~/.claude/.git` is initialized, install the upstream secret guard hook:

    ```bash
    bun ~/.claude/LIFEOS/TOOLS/Secrets.ts install-hook
    ```

### Step 2.4 — MyPAI Overlay, Pulse Observability Export & Full Verification

Return to the `mypai` repository root and apply the MyPAI runtime layer, shared `node_modules`, modular LifeOS overlay, and Pulse static frontend build:

1. **Re-apply `mypai` profile & install shared `node_modules`:**

    Run on the host (or trigger via Principal Gateway `POST http://127.0.0.1:22085/v1/system/upgrade` with `target="mypai"`):

    ```bash
    ./bin/sandbox-ctl install mypai --new-config-from .
    cd "$HOME/.claude" && bun install
    ```

    *(Note: `mypai.yml` runs `cd "$HOME/.claude" && bun install` automatically whenever `~/.claude/package.json` exists; running it explicitly confirms shared `node_modules` for `hooks/` and `LIFEOS/` are in place.)*

2. **Apply the modular LifeOS overlay & verify privacy:**

    ```bash
    bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --apply
    bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --privacy-scan
    ```

3. **Rebuild the Pulse Observability static export (required for v10 `/healthz`):**

    v10 Pulse `/healthz` returns `503` until the Observability static assets are built and exported (this also compiles the signed `±3` UI overlay):

    ```bash
    cd ~/.claude/LIFEOS/PULSE/Observability && bun install && bun run export
    ```

4. **Clean up staging files and restart `mypai-pulse.service`:**

    Remove `/tmp/lifeos-v${VER}*`, then restart Pulse (`systemctl --user restart mypai-pulse.service` on the host, or via Principal Gateway `POST /v1/system/restart`).

5. **Run the full post-install verification suite:**

    ```bash
    curl -sf http://127.0.0.1:31337/healthz
    curl -sf http://127.0.0.1:31337/voice/health     # confirm voice_system: "local-speech"
    bun ~/.claude/LIFEOS/TOOLS/Doctor.ts
    bun ~/.claude/LIFEOS/TOOLS/StartupContext.ts sizes
    bun src/omp-lifeos-overlay/tools/lifeos-diff.ts --check
    LIFEOS_OVERLAY_TEST_LIVE=1 make overlay-test
    make bridge-test && make bridge-smoke
    ```

---

## 3. Step-by-Step Upgrade Procedure (Existing Host)

1. **Backup FIRST (must dereference symlink):**

    ```bash
    mkdir -p "$HOME/lifeos-update/backup"
    tar -hzcf "$HOME/lifeos-update/backup/claude-$(date +%F-%H%M).tar.gz" -C "$HOME" .claude
    ```

    > **Critical:** `~/.claude` is a symlink to `~/.omp`; omitting `-h` archives a symlink instead of the tree. Exit code 1 on live sockets/volatile daemon files is benign.

2. **Fetch & stage the release tarball:**

    `gh` CLI may be unauthenticated; use the GitHub tarball API directly and unpack to `/tmp/lifeos-v<VER>`:

    ```bash
    curl -L "https://api.github.com/repos/danielmiessler/LifeOS/tarball/v<VER>" -o "/tmp/lifeos-v<VER>.tar.gz"
    mkdir -p "/tmp/lifeos-v<VER>"
    tar -xzf "/tmp/lifeos-v<VER>.tar.gz" --strip-components=1 -C "/tmp/lifeos-v<VER>"
    ```

3. **Bootstrap (from staged release dir):**

    ```bash
    cd "/tmp/lifeos-v<VER>/LifeOS"
    LIFEOS_NO_LAUNCH=1 LIFEOS_SKIP_ALIAS=1 bash install/install.sh
    ```

    *(Backs up the prior skill to `.lifeos-skill-backups/`.)*

4. **Apply additive overlay (`InstallAll.ts`):**

    Run from the staged skill directory (`/tmp/lifeos-v<VER>/LifeOS/install/skills/LifeOS` or `~/.claude/skills/LifeOS`). Decline upstream core services managed by MyPAI (`com.lifeos.pulse`, `com.lifeos.pulse-menubar`, and `com.lifeos.modelsync` if model catalog updates stay local/manual):

    ```bash
    LIFEOS_CONFIG_DIR="$HOME/agent-private/lifeos" \
      bun Tools/InstallAll.ts --yes --json --config-root ~/.claude \
      --decline-services com.lifeos.pulse,com.lifeos.pulse-menubar,com.lifeos.modelsync
    ```

    - Backs diffs to `.lifeos-overlay-backups/<ts>/` and moves retired files (including `LIFEOS_SYSTEM_PROMPT.md`, `CLAUDE.md` if stock, `STATVS/`, `HERMES/`) to `.retired-<ts>/`.
    - Migrates `USER/CONFIG/OPERATIONAL_PREFERENCES.md` → `USER/CONFIG/PREFERENCES.md` when absent; inspect `USER/CONFIG/PREFERENCES.md` afterwards to confirm personal rules, `§ Routing`, and the three required `subagentDigest` headings (`## Repo conventions`, `## Environment`, `## Code invariants`) are intact.
    - Rewrites `settings.system.json`; personal `{ "__merge": "append", "values": [...] }` entries in `USER/CONFIG/settings.user.json` survive on top (see [Step 2.3](#step-23-mandatory-v10-user-config-invariants)).
    - Keeps all already-placed skills on upgrades (fresh installs default to Core skills).

5. **Verify & restore the data-home contract immediately:**

    Note that `LinkUser.ts`, `ScaffoldUser.ts`, and `Migrate.ts` live under `skills/LifeOS/Tools/` (not `LIFEOS/TOOLS/`):

    ```bash
    bun ~/.claude/skills/LifeOS/Tools/LinkUser.ts --config-root ~/.claude --config-dir "$HOME/agent-private/lifeos" --apply
    bun ~/.claude/skills/LifeOS/Tools/ScaffoldUser.ts --config-root ~/.claude --config-dir "$HOME/agent-private/lifeos" --apply
    bun ~/.claude/skills/LifeOS/Tools/Migrate.ts --config-root ~/.claude --apply
    ```

    Verify `~/.claude/LIFEOS/USER` and `~/.claude/LIFEOS/MEMORY` both symlink into `~/agent-private/lifeos/` before proceeding.

6. **Re-apply `mypai` profile & shared `node_modules`:**

    Trigger via Principal Gateway (`POST http://127.0.0.1:22085/v1/system/upgrade` with `target="mypai"`), or on the host from the `mypai` repo root:

    ```bash
    ./bin/sandbox-ctl install mypai --new-config-from .
    ```

    *(Deploys `omp/agent/*`, `bin/*`, `src/omp-extensions/*`, `skills/`, `plugins/`, and runs `cd "$HOME/.claude" && bun install`.)*

7. **Diff, re-apply modular local overlay, and rebuild Pulse Observability static export:**

    `src/omp-lifeos-overlay/canonical-manifest.sha256.json` tracks all canonical stock files via SHA-256 (~120ms verification via `src/omp-lifeos-overlay/tools/lifeos-{diff,overlay}.ts`) with zero upstream git checkout kept on disk.

    During an upgrade (from the `mypai` repo root):

    - Regenerate the canonical manifest from the staged release directory (`/tmp/lifeos-v<VER>`):

        ```bash
        bun src/omp-lifeos-overlay/tools/lifeos-diff.ts --generate-manifest /tmp/lifeos-v<VER> --commit <sha>
        ```

    - Apply the modular host-owned overlay (7 standalone helpers/intents including `VoiceServer/local-speech.ts`, `TOOLS/lib/LocalTranscribe.ts`, `TOOLS/lib/EvidenceRoots.ts`, `Tools/lib/DataHomeGitignore.ts`, `SessionTree/Sweep.ts`, and 27 minimally-patched stock files) and verify privacy:

        ```bash
        bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --apply
        bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --privacy-scan
        ```

    - Rebuild the Pulse Observability static export so signed `±3` UI changes (`src/app/today/strip.tsx` and `src/app/health/TrendBoard.tsx`) are served by Pulse and `/healthz` returns `200`:

        ```bash
        cd ~/.claude/LIFEOS/PULSE/Observability && bun install && bun run export
        ```

    - Diff the live tree against the manifest and staged stock directory (verifying rendered placeholders including `LIFEOS/CONSTITUTION.md` and zero untracked drift):

        ```bash
        bun src/omp-lifeos-overlay/tools/lifeos-diff.ts --check --stock /tmp/lifeos-v<VER>
        ```

    - Capture any intentional live edits back into `src/omp-lifeos-overlay/` if needed:

        ```bash
        bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --capture <relpath...>
        ```

    - For daily or CI verification without a stock directory (~120ms manifest-only check):

        ```bash
        bun src/omp-lifeos-overlay/tools/lifeos-diff.ts --check
        ```

    Update [`src/omp-lifeos-overlay/MANIFEST.md`](../src/omp-lifeos-overlay/MANIFEST.md) for any newly diverged, absorbed, or retired files, then remove `/tmp/lifeos-v<VER>*`.

8. **Restart Pulse and verify end-to-end:**

    - Restart `mypai-pulse.service` via Principal Gateway (`POST /v1/system/restart` or `mypai` upgrade) and check `curl -sf http://127.0.0.1:31337/healthz` (v10 returns `200` only when the Observability dashboard assets are also servable, else `503` with reason) and `curl -sf http://127.0.0.1:31337/voice/health` (confirm `voice_system: "local-speech"`).
    - `bun ~/.claude/LIFEOS/TOOLS/Doctor.ts` (confirm `DetectEnv` reports `claude-code / detected` through `~/.claude → ~/.omp`).
    - `bun ~/.claude/LIFEOS/TOOLS/StartupContext.ts sizes` (confirm `CONSTITUTION.md`, `PRINCIPAL_IDENTITY.md`, `DA_IDENTITY.md`, and `PREFERENCES.md` assemble cleanly).
    - `bun src/omp-lifeos-overlay/tools/lifeos-diff.ts --check` (zero untracked drift, zero overlay mismatch, zero stale overlays).
    - `LIFEOS_OVERLAY_TEST_LIVE=1 make overlay-test` (runs `State.signed.test.ts`, `transcribe.test.ts`, and `overlay-tools.test.ts` plus live `State.ts` verification).
    - `make bridge-test && make bridge-smoke` (always verify `bridge_init` with non-zero hook count and real dispatches in `OMP_BRIDGE_LOG`).

---

## 4. Stock & User-Config Invariants to Preserve

- Setup before Interview; additive overlay only (`existsSync` guards); backup before hook install.
- `LIFEOS/CONSTITUTION.md` + `LIFEOS/TOOLS/StartupContext.ts` own startup doctrine (`CLAUDE.md` is no longer shipped by LifeOS); `USER/CONFIG/PREFERENCES.md` is the canonical principal preferences file and must retain `## Repo conventions`, `## Environment`, and `## Code invariants`.
- `USER/CONFIG/settings.user.json` must use `{ "__merge": "append", "values": [...] }` for array keys (`hooks`, `permissions.deny`, `permissions.ask`); never edit merged `~/.claude/settings.json` directly.
- `.toml` config for Pulse/LifeOS, never `.yaml`; Pulse on `localhost:31337`.
- Migration ledger lives at `USER/CONFIG/migrations.json`.

---

## 5. Private User Data Repo Ignore Rules (`USER_DATA_GITIGNORE`)

[`src/omp-lifeos-overlay/skills/LifeOS/Tools/lib/DataHomeGitignore.ts`](../src/omp-lifeos-overlay/skills/LifeOS/Tools/lib/DataHomeGitignore.ts) + [`InstallEngine.ts`](../src/omp-lifeos-overlay/skills/LifeOS/Tools/InstallEngine.ts) are the control of record for `~/agent-private/lifeos/.gitignore`:

- `USER_DATA_GITIGNORE` merges stock v10 rules (including `MEMORY/STATVS/` for the Replay record, `CONFIG/CREDENTIALS/`, `*.env`, `MEMORY/STATE/*` except `!MEMORY/STATE/work.json`, and `MEMORY/WORK/*/*` except `!MEMORY/WORK/*/ISA.md`) with host-specific runtime/log exclusions in `MYPAI_USER_DATA_EXTRA_RULES`.
- `renderDataHomeGitignore()` prefixes `USER/` onto those rules (keeping global patterns unprefixed and ignoring `.omp/`) to render the data-home-rooted `~/agent-private/lifeos/.gitignore`.
