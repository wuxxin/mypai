# LifeOS Distribution Upgrade Runbook

Repeatable procedure for upgrading the **LifeOS payload** (`~/.claude/LIFEOS`) on this Linux `omp` host (proven on v7.40.4 → v8.761.0). For `omp` harness upgrades, see `submodules/aur-packages/oh-my-pi-git/README.md` and [`lifeos-omp-architecture.md`](lifeos-omp-architecture.md); for the full map of host-installed binaries, configs, and symlinks, see the Installed-Files Map in [Host Topology](host-topology.md).

---

## 1. Version Semantics (Never Conflate)

- **Distribution version:** GitHub release tag / `~/.claude/LIFEOS/VERSION`.
- **Algorithm doc line:** `LIFEOS/ALGORITHM/LATEST`.
- **Skill frontmatter `version:`:** Individual component version.

---

## 2. Step-by-Step Upgrade Procedure

1. **Backup FIRST (must dereference symlink):**

    ```bash
    mkdir -p "$HOME/lifeos-update/backup"
    tar -hzcf "$HOME/lifeos-update/backup/claude-$(date +%F-%H%M).tar.gz" -C "$HOME" .claude
    ```

    > **Critical:** `~/.claude` is a symlink to `~/.omp`; omitting `-h` archives a 127-byte symlink. Exit code 1 on live sockets/volatile daemon files is benign.

2. **Fetch & stage the release tarball:**

    `gh` CLI may be unauthenticated; use the GitHub tarball API directly and unpack to `/tmp/lifeos-v<VER>`:

    ```bash
    curl -L "https://api.github.com/repos/danielmiessler/LifeOS/tarball/v<VER>" -o "/tmp/lifeos-v<VER>.tar.gz"
    mkdir -p "/tmp/lifeos-v<VER>"
    tar -xzf "/tmp/lifeos-v<VER>.tar.gz" --strip-components=1 -C "/tmp/lifeos-v<VER>"
    ```

3. **Bootstrap (from staged release dir):**

    ```bash
    LIFEOS_NO_LAUNCH=1 LIFEOS_SKIP_ALIAS=1 bash install/install.sh
    ```

    *(Backs up the prior skill to `.lifeos-skill-backups/`.)*

4. **Apply additive overlay:**

    ```bash
    bun Tools/InstallAll.ts --yes --json --config-root ~/.claude \
      --decline-services com.lifeos.pulse,com.lifeos.pulse-menubar
    ```

    - Backs diffs to `.lifeos-overlay-backups/<ts>/` and moves retirements to `.retired-<ts>/`.
    - Rewrites `settings.system.json`; personal `{ "__merge": "append", "values": [...] }` entries in `USER/CONFIG/settings.user.json` survive on top. Never place a plain `.hooks` array in any user layer.

5. **Restore the data-home contract immediately:**

    ```bash
    bun ~/.claude/LIFEOS/TOOLS/LinkUser.ts --config-dir "$HOME/agent-private/lifeos" --apply
    bun ~/.claude/LIFEOS/TOOLS/ScaffoldUser.ts --config-dir "$HOME/agent-private/lifeos"
    bun ~/.claude/LIFEOS/TOOLS/Migrate.ts --config-dir "$HOME/agent-private/lifeos"
    ```

    *(Without `--config-dir` / `LIFEOS_CONFIG_DIR`, these default to `~/.config/LIFEOS`.)*

6. **Re-apply `mypai` profile & shared `node_modules`:**

    From the `mypai` repo root:

    ```bash
    ./submodules/agents-shared/scripts/sandbox-ctl install mypai --new-config-from .
    ```

    *(Deploys `omp/agent/*`, `bin/*`, `skills/`, `plugins/`, and runs `cd "$HOME/.claude" && bun install`.)*

7. **Diff & re-apply local overlay via the canonical SHA-256 manifest:**

    Phase 5 Milestone 2 replaces the 554 MB `scratch/LifeOS` git clone with a committed SHA-256 canonical manifest ([`src/omp-lifeos-overlay/canonical-manifest.sha256.json`](../src/omp-lifeos-overlay/canonical-manifest.sha256.json)) and millisecond CLI tooling (`src/omp-lifeos-overlay/tools/lifeos-{diff,overlay}.ts`) — zero upstream git checkout is kept on disk.

    During an upgrade (from the `mypai` repo root):

    - Regenerate the canonical manifest from the staged release directory (`/tmp/lifeos-v<VER>`):

        ```bash
        bun src/omp-lifeos-overlay/tools/lifeos-diff.ts --generate-manifest /tmp/lifeos-v<VER> --commit <sha>
        ```

    - Diff the live tree against the manifest and staged stock directory (accurate rendered-placeholder classification and upstream delta audit):

        ```bash
        bun src/omp-lifeos-overlay/tools/lifeos-diff.ts --check --stock /tmp/lifeos-v<VER>
        ```

    - Re-apply host-owned overlay patches (e.g. `BlockerText` v1.1.0, `StopGates` v1.3.3, `VoiceServer/voice.ts`, `LIFEOS_BRIDGE=1` in `AgentJob`/`HarvestExecutor`/`MemoryReviewer`, `SessionTree` v2.1.0, `ExtractTranscript`/`SplitAndTranscribe`, `InstallEngine.ts`), capture intentional live edits back into `src/omp-lifeos-overlay/`, and run the privacy scan:

        ```bash
        bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --apply
        bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --capture <relpath...>
        bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --privacy-scan
        ```

    - For daily or CI verification without a stock directory (~120ms manifest-only check):

        ```bash
        bun src/omp-lifeos-overlay/tools/lifeos-diff.ts --check
        ```

    Update [`src/omp-lifeos-overlay/MANIFEST.md`](../src/omp-lifeos-overlay/MANIFEST.md) for any newly diverged, absorbed, or retired files, then remove `/tmp/lifeos-v<VER>*`.

8. **Verify end-to-end:**

    - `bun ~/.claude/LIFEOS/TOOLS/Doctor.ts` (confirm `DetectEnv` reports `claude-code / detected` through `~/.claude → ~/.omp`).
    - `curl -sf http://localhost:31337/healthz` (Pulse healthy).
    - `bun src/omp-lifeos-overlay/tools/lifeos-diff.ts --check` (zero untracked drift or overlay mismatch).
    - `make overlay-test` (runs `State.signed.test.ts`, `transcribe.test.ts`, and `overlay-tools.test.ts`).
    - `make bridge-test && make bridge-smoke` (never rely on a direct stdin smoke alone — always verify `bridge_init` with non-zero hook count and real dispatches in `OMP_BRIDGE_LOG`).

---

## 3. Stock Invariants to Preserve

- Setup before Interview; additive overlay only (`existsSync` guards); backup before hook install.
- Keep canonical config filenames (renaming breaks `@`-imports in `CLAUDE.md`; `ActivateImports` re-enables them).
- `.toml` config for Pulse/LifeOS, never `.yaml`; Pulse on `localhost:31337`.
- Migration ledger lives at `USER/CONFIG/migrations.json`.

---

## 4. Private User Data Repo Ignore Rules (`USER_DATA_GITIGNORE`)

[`src/omp-lifeos-overlay/skills/LifeOS/Tools/InstallEngine.ts`](../src/omp-lifeos-overlay/skills/LifeOS/Tools/InstallEngine.ts) is the control of record for `~/agent-private/lifeos/.gitignore`:

- `USER_DATA_GITIGNORE` defines the durable/ephemeral split for `USER/` (excluding secrets under `CONFIG/CREDENTIALS/` and `*.env`, runtime caches/logs, `MEMORY/STATE/*` except `!MEMORY/STATE/work.json`, and `MEMORY/WORK/*/*` except `!MEMORY/WORK/*/ISA.md`).
- `renderDataHomeGitignore()` prefixes `USER/` onto those rules (while keeping global patterns unprefixed and ignoring `.omp/`) to render the data-home-rooted `~/agent-private/lifeos/.gitignore`.
