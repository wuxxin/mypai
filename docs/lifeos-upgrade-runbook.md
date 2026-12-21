# LifeOS Distribution Upgrade Runbook

Repeatable procedure for upgrading the **LifeOS payload** (`~/.claude/LIFEOS`) on this Linux `omp` host (proven on `v7.40.4 → v8.761.0` and prepared for `v8.761.0 → v10.0.311.1`). For `omp` harness upgrades, see `submodules/aur-packages/oh-my-pi-git/README.md` and [`lifeos-omp-architecture.md`](lifeos-omp-architecture.md); for the full map of host-installed binaries, configs, and symlinks, see the Installed-Files Map in [Host Topology](host-topology.md).

---

## 1. Version Semantics (Never Conflate)

- **Distribution version:** GitHub release tag / `~/.claude/LIFEOS/VERSION` (4-part `Major.Minor.Feature.Patch` since v10; `8.761.0` maps to `8.0.761.0`).
- **Constitution / Algorithm:** `LIFEOS/CONSTITUTION.md` (replaced `LIFEOS_SYSTEM_PROMPT.md` + `CLAUDE.md` in v10) and `LIFEOS/ALGORITHM/LATEST`.
- **Skill frontmatter `version:`:** Individual component version.

---

## 2. Step-by-Step Upgrade Procedure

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
    - Migrates `USER/CONFIG/OPERATIONAL_PREFERENCES.md` → `USER/CONFIG/PREFERENCES.md` when absent; inspect `USER/CONFIG/PREFERENCES.md` afterwards to confirm any personal rules and `§ Routing` carried over cleanly.
    - Rewrites `settings.system.json`; personal `{ "__merge": "append", "values": [...] }` entries in `USER/CONFIG/settings.user.json` survive on top. Never place a plain `.hooks` array in any user layer.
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

    - Rebuild the Pulse Observability static export so signed `±3` UI changes (`src/app/today/strip.tsx` and `src/app/health/TrendBoard.tsx`) are served by Pulse:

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
    - `make overlay-test` (runs `State.signed.test.ts`, `transcribe.test.ts`, and `overlay-tools.test.ts`; set `LIFEOS_OVERLAY_TEST_LIVE=1` to also verify live `State.ts`).
    - `make bridge-test && make bridge-smoke` (always verify `bridge_init` with non-zero hook count and real dispatches in `OMP_BRIDGE_LOG`).

---

## 3. Stock Invariants to Preserve

- Setup before Interview; additive overlay only (`existsSync` guards); backup before hook install.
- `LIFEOS/CONSTITUTION.md` + `LIFEOS/TOOLS/StartupContext.ts` own startup doctrine (`CLAUDE.md` is no longer shipped by LifeOS); `USER/CONFIG/PREFERENCES.md` is the canonical principal preferences file.
- `.toml` config for Pulse/LifeOS, never `.yaml`; Pulse on `localhost:31337`.
- Migration ledger lives at `USER/CONFIG/migrations.json`.

---

## 4. Private User Data Repo Ignore Rules (`USER_DATA_GITIGNORE`)

[`src/omp-lifeos-overlay/skills/LifeOS/Tools/lib/DataHomeGitignore.ts`](../src/omp-lifeos-overlay/skills/LifeOS/Tools/lib/DataHomeGitignore.ts) + [`InstallEngine.ts`](../src/omp-lifeos-overlay/skills/LifeOS/Tools/InstallEngine.ts) are the control of record for `~/agent-private/lifeos/.gitignore`:

- `USER_DATA_GITIGNORE` merges stock v10 rules (including `MEMORY/STATVS/` for the Replay record, `CONFIG/CREDENTIALS/`, `*.env`, `MEMORY/STATE/*` except `!MEMORY/STATE/work.json`, and `MEMORY/WORK/*/*` except `!MEMORY/WORK/*/ISA.md`) with host-specific runtime/log exclusions in `MYPAI_USER_DATA_EXTRA_RULES`.
- `renderDataHomeGitignore()` prefixes `USER/` onto those rules (keeping global patterns unprefixed and ignoring `.omp/`) to render the data-home-rooted `~/agent-private/lifeos/.gitignore`.
