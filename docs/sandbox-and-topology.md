# Sandbox, Services, Host Topology & Upgrades

Authoritative reference for **`sandbox-ctl` v2** (including `run --secret` transient privileged workers & `hotrun-omp-real-home`), the **4 declarative sandbox manifests** (`mypai.yml`, `signal.yml`, `syncthing.yml`, `local-inference.yml`), **path-symmetric Private/Cloud/Host mount tiers**, the **3-layer systemd `--user` split** & **3 host helpers**, **Dagu `v2.32.1` 7-queue topology & 27 canonical DAGs**, host ports/VRAM/performance envelopes, the **Installed-Files Single Source of Truth Map**, and the **Core-Technology Upgrade Flow**.

> For contracts and identifiers, see [Naming & Contracts SSOT](naming-and-contracts.md). For live verification and troubleshooting, see [Operations & E2E](operations.md).

---

## Installed-Files Single Source of Truth Map

Every config, script, prompt, and DAG has **one** canonical home in the repository. Live `~/.omp`, `~/.gemini`, `~/.config/{mypai,dagu,systemd/user}`, `~/.local/share/mypai/src`, and `~/.local/bin` are strictly derived copies. MyPAI supports two explicit install modes with zero runtime repo-path lookups or implicit magic:

- **Dev-repo mode (`LAUNCHER_INSTALL_SOURCE=<repo>`):** `sandbox-ctl scriptcopy` and `sandbox-ctl install <manifest> --new-config-from .` (or `/system upgrade`) deploy code, compiled `web-dist`, `diff-renderer`, GNOME extension, and binaries into `~/.local/{bin,share/mypai}` alongside user configs in `~/.config/{mypai,dagu,systemd/user}`. Dev-repo paths under `~/.local/` take explicit precedence over system paths (`_bootstrap_src()` prepends `~/.local/share/mypai/src`).
- **AUR `mypai-git` system-package mode (`LAUNCHER_INSTALL_SOURCE=/usr/share/mypai`):** `pacman` installs `/usr/bin/*` (excluding `omp`/`agy`/`codex`), `/usr/lib/python*/site-packages/mypai/`, and `/usr/share/mypai/*`, while `sandbox-ctl install <app> --new-config-from /usr/share/mypai/manifests` deploys only user-scoped configs, skills, workflows, and user PATH wrappers (`~/.local/bin/{omp,agy,codex}`), expanding `${LAUNCHER_BIN_DIR}` to `/usr/bin`.

| Canonical Source / Owner | Dev-Repo Derived Path | AUR `mypai-git` FHS Path | Notes |
| :--- | :--- | :--- | :--- |
| `src/mypai/` | `~/.local/share/mypai/src/mypai/` | `/usr/lib/python*/site-packages/mypai/` | Python package (`gateway`, `desktop`, `inference`, `ingest`, `mcp/unified.py`, `cli`, `rpc`, `ids.py`, `iso_week.py`, `privacy.py`, `privileged_profiles.py`, `pricing.py`, `media_client.py`, `omp_mesh.py`); mirrored into `~/.local/sandbox/local-inference/.local/share/mypai/src/mypai/` |
| `src/diff-renderer/` | `~/.local/share/mypai/diff-renderer/` | `/usr/share/mypai/diff-renderer/` | Pure-JS Bun package (`diff2html` + `highlight.js`) for `render-diff-html` |
| `src/webui/` | `~/.local/share/mypai/web-dist/` | `/usr/share/mypai/web-dist/` | Zero-top-chrome OKLCH 2D Spatial Console Svelte 5 + Tailwind v4 SPA built via Vite 8 Rolldown (`bun run build`; keeps `src/webui/tests/` colocated) |
| `src/gnome-extension/` + `assets/icons/` | `~/.local/share/gnome-shell/extensions/mypai@mypai/` | Same (user-scoped) | Unified GNOME Shell 51 extension (`extension.js` + hot-reload `runtime.js`, left `myinfo`, right zero-PII `mypai-symbolic.svg` + LED/tok/s/badge cluster + 3-way Half-GUI dock, click-through `BauchbindeOverlay`, native `Main.messageTray` call detector, sole SSOT for 7 locked global hotkeys), schema-compiled (`glib-compile-schemas --strict`) and icon-copied from SSOT `assets/icons/` by `mypai.yml` `host_install` |
| `bin/*` (26 binaries) | `~/.local/bin/*` | `/usr/bin/*` *(except `omp`/`agy`/`codex`)* | Unified `mypai`, `sandbox-ctl`, `mypai-mcp`, `mypai-{gateway,agy-ops,desktop-bridge,console,dbus-secrets-proxy,capture}`, `omp-call`, `agy-call`, `agy-hook`, `llm-call`, `local-media`, `render-diff-html`, `signal-ctl`, `local-router`, `strata-launcher`, `local-stt`, `local-tts`, `local-download`, `strata-sleep-hook` *(12 retired M23 binaries purged by `host_uninstall` / `uninstall` hooks)* |
| `bin/{omp,agy,lifeos,codex-shim}` | `~/.local/bin/{omp,agy,lifeos,codex}` | `/usr/share/mypai/wrappers/{omp,agy}` -> `~/.local/bin/{omp,agy,codex}` | User-scoped PATH wrappers (`codex` -> `codex-shim`); never installed in `/usr/bin/` |
| `mypai.yml` (`install` / `host_install`) | `~/.codex/auth.json` & `~/.local/share/applications/` | Same (user-scoped) | Synthetic `0600` `~/.codex/auth.json`, `antigravity` & `org.mypai.Console.desktop` (`StartupWMClass=org.mypai.Console`; retired `mypai-control-plane.desktop` & `org.mypai.Dropdown.desktop` deleted), and `hicolor` SVG icons |
| `config/gateway.yml` | `~/.config/mypai/gateway.yml` | `/usr/share/mypai/config/gateway.yml` -> `~/.config/mypai/gateway.yml` | Runtime config for `mypai-gateway` (`:22085`) |
| `config/pricing.yml` | `~/.config/mypai/pricing.yml` | `/usr/share/mypai/config/pricing.yml` -> `~/.config/mypai/pricing.yml` | SSOT pricing registry mounted read-only into both `mypai-gateway` and `local-router` |
| `config/inference/`, `config/shell/zshrc` & `config/zed/` | `~/.config/mypai/inference/` | `/usr/share/mypai/config/` -> `~/.config/mypai/inference/` | `router.yml`, `strata.json`, `strata-hipblaslt.txt` + `config/zed/settings.example.json` (Local Chat + Agent + optional `"mode": "manual"` FIM) |
| `config/workflows/` | `~/.config/dagu/` | `/usr/share/mypai/config/workflows/` -> `~/.config/dagu/` | `config.yaml`, `base.yaml` (exports `PRINCIPAL_GATEWAY_URL` once), and **27 canonical `dags/*.yaml`** (incl. `personal-signal-ingest`, `personal-checklist-hitl`, zero raw HTTP calls) |
| `mypai.yml`, `signal.yml`, `syncthing.yml`, `local-inference.yml` | `~/.config/systemd/user/` | `/usr/share/mypai/manifests/` -> `~/.config/systemd/user/` | Installed manifests and generated `*.slice`, `*.target`, `*.timer`, `*.service` units |
| `omp/agent/` + `src/omp-extensions/` + `skills/`, `plugins/` | `~/.omp/agent/` | `/usr/share/mypai/{omp/agent,omp-extensions,skills,plugins}` -> `~/.omp/agent/` | `omp` configs, single `mypai` MCP `mcp.json`, `agents/`, `extensions/`, `prompts/`, `rules/`, host-local `0600` `PERSONA.local.md` & `LOCAL_ADDITIONS.local.md`, `omp`-only `skills/{local-pim,chat-history-recall}/SKILL.md`, shared skills (incl. `ui-design-system`) & plugins |
| `gemini/` + `skills/`, `plugins/` | `~/.gemini/` | `/usr/share/mypai/{gemini,skills,plugins}` -> `~/.gemini/` | Antigravity `GEMINI.md`, `hooks.json` (`SessionStart`/`PreInvocation`/`Stop` -> `agy-hook`), `mcp_config.json` (single `mypai` MCP server), seed-only `config.json`, shared skills (incl. `ui-design-system`) & plugins |
| LifeOS upstream + `src/omp-lifeos-overlay/` | `~/.omp/LIFEOS/` | Same (user-scoped) | Vendor tree + modular overlay (`TranscriptSource.ts`, direct `Inference.ts`, `LocalTranscribe.ts`, thin `BioFeedback.ts`, `AgentJob.ts`, `SecretCanary.ts`) |
| `benchmarks/` & `tests/` | Repo-local dev/CI utilities | N/A *(stripped from `mypai-git`)* | `benchmarks/` (`bench_{working_spec,fim,tts_de,audio_igpu,pipeline_cost}.py`); `tests/{unit,contracts,pg,e2e,ts}/` + `tests/test-pg.sh` (legacy top-level `web/`, `workflows/`, `desktop/`, `tools/`, `types/`, `.zshrc` deleted) |
| Host local git repo (no remote) | `~/agent-private/{lifeos,pim,workboard}/` | Same (user-scoped) | Path-symmetric Private Tier: `lifeos/` (`USER/`, `MEMORY/`, `WORK/`), `pim/` (sole Gateway PIM vault `state/latest.json`), `workboard/` (`private_required`) |
| `non_private` Work Board root | `~/.local/state/mypai/work/<card_id>/` | Same | `$XDG_STATE_HOME/mypai/work/<card_id>/` (`plans/`, `worktree/`, `evidence/`) |
| Sandbox persistent homes | `~/.local/sandbox/*` | Same | Per-sandbox container homes (`mypai`, `signal-cli`, `syncthing`, `local-inference`) |
| Host companion runtime dir | `$XDG_RUNTIME_DIR/{mypai,local-inference}/` | Same | `desktop-bridge.sock` (`mypai-gateway` only); `dbus-secrets.sock` (`mypai-dagu` & `headless-agy` only); `local-inference/strata-reclaimed` (`local-chat-strata` only) |
| Transient unit secrets | `%t/sandbox-ctl/*.env` | Same | `0600` RAM-only env files populated from KeePassXC by `*-secrets.service` (`RemainAfterExit=yes`) |

---

## 1. Filesystem Topology & OS Translation (LifeOS v10)

```mermaid
flowchart LR
    Claude["$HOME/.claude (symlink)"] --> Omp["$HOME/.omp (config root)"]
    Omp --> LifeOS["$HOME/.omp/LIFEOS"]
    Omp --> Skills["$HOME/.omp/skills"]
    LifeOS -- "USER symlink" --> UserDir["agent-private/lifeos/USER"]
    LifeOS -- "MEMORY symlink" --> MemDir["agent-private/lifeos/USER/MEMORY"]
    Private["agent-private/lifeos (no remote)"] --> UserDir
    UserDir --> MemDir
```

- **`$HOME/.claude` -> `$HOME/.omp`:** Keeps stock LifeOS paths resolving inside the sandbox; `~/.omp/settings.json` is the merged hook registry (`settings.system.json ⊕ settings.user.json`, never hand-edit).
- **`LIFEOS_CONFIG_DIR=$HOME/agent-private/lifeos`:** Exported by `mypai.yml` (`general.env`) and `bin/lifeos`. Without it, LifeOS tools default to `~/.config/LIFEOS`.
- **Two process-visibility domains:** Interactive `omp`/`agy` sessions run in transient units while persistent services run in the 3-layer systemd `--user` split plus `local-inference.slice`. They share files and loopback ports, while `/proc/<pid>/environ` returns `EACCES` across sandboxes (so `SessionTree.ts` runs in-process inside `OmpHooksBridge.ts`).
- **No `launchd`, no `cron` daemon, no Keychain:** Replaced by Dagu (`:22080`), host-side KeePassXC injection (`sandbox-ctl secret` + `%t/sandbox-ctl/*.env`), and `omp` `secrets.enabled` SIMD redaction.
- **Root `node_modules`:** `mypai.yml` runs `bun install` inside `$HOME/.claude` on apply when `package.json` exists.

---

## 2. `sandbox-ctl` v2 Engine & Privileged Ephemeral Workers

### Session Self-Check (For Agents)

```bash
echo "sandbox=${SANDBOX:-none} name=${SANDBOX_NAME:-} engine=${SANDBOX_ENGINE:-} caps=${SANDBOX_CAPS:-}"
```

- **Set:** You run inside sandbox `<name>` (`engine`: `systemd` transient unit or `bwrap` fallback). `$HOME` is `~/.local/sandbox/<name>` (host `~/.config` and `~/.local` are invisible).
- **Unset:** Plain host shell.

| Suffix | Started by | Grants beyond default hardened session |
| :--- | :--- | :--- |
| (none) | `run` / `shell` | Hardened defaults (`network: true`, SSH agent forwarded in shell) |
| `🟣` | `hotrun` / `hotshell` | `systemctl --user`, D-Bus, SSH agent, rootless Podman, nested `bwrap`, KVM, KeePassXC socket |
| `⚡` | `hotrun --sudo` / `hotshell --sudo` | `sudo` / `pkexec` -> host PID 1 via Polkit (desktop modal password prompt) |
| `🎨` | `--gui` | Wayland/X11, audio, DRI/GPU, IPC |
| `🚨` | `hotrun --all-access` / `hotshell --all-access` | Host `$HOME` RW at `~/real_home`, host `/run/user/<id>` (containment intentionally bypassed) |

### Core Subcommands, `run --secret` & Engines

```bash
sandbox-ctl scriptcopy                                   # copy sandbox-ctl to ~/.local/bin/
sandbox-ctl install <app> --new-config-from <dir|file>   # install manifest, units, wrappers, hooks (--no-seeds, --refresh-seeds, --no-start)
sandbox-ctl render <manifest.yml|app>                    # validate & print rendered units without writing disk
sandbox-ctl run|hotrun [--profile P] [--gui] [--mount H:S:ro] [--secret K=kpxc://...] <app> <cmd>
sandbox-ctl shell|hotshell|guishell [--profile P] [--gui] [--sudo] [--all-access] <app>
sandbox-ctl start|stop|restart|status|enable|disable <app|unit>
sandbox-ctl logs <app> [journalctl args...]
sandbox-ctl edit|cat|selftest|uninstall|destroy <app>
sandbox-ctl system sandbox-sudo.rules install|uninstall|status|cat
```

- **Host-brokered Privileged Ephemeral Workers (`sandbox-ctl run --secret KEY=kpxc://...`):** Launches a transient `mypai-priv-<uuid>.service` unit via valueless `systemd-run --user --setenv=KEY` (never on argv, never on disk) with `ProtectProc=invisible`, `PrivateTmp=yes`, `NoNewPrivileges=yes`, `ProtectSystem=strict`, and output secret scrubbing. Used by `mypai-desktop-bridge` to execute pre-declared capability profiles from `src/mypai/privileged_profiles.py` (`git-push`, `gh-pr-merge`, `web-task`, **`hotrun-omp-real-home`**) after SHA-256 TOCTOU + `HIGH-RISK` Principal approval. `hotrun-omp-real-home` spawns a detached 100% local Strata `omp` session (`sandbox-ctl hotrun --all-access`) steerable via `daemon.sock` / `#/sessions` (blocked for `cloud_restricted` callers).
- **Dual execution engines (`engine: auto | systemd | bwrap`):** `systemd` uses `systemd-run --user` (cgroups v2, journald); `bwrap` provides namespace isolation fallback. Nested `bwrap` works out of the box (`RestrictSUIDSGID=no` in transient units preserves `openat2(2)`).
- **Dual-mode resolution (`LAUNCHER_INSTALL_SOURCE` / `${LAUNCHER_BIN_DIR}`):** Normalizes `--new-config-from /usr/share/mypai/manifests` to `/usr/share/mypai` and expands `${LAUNCHER_BIN_DIR}` to `/usr/bin` (AUR) or `$HOME/.local/bin` (dev-repo).
- **Podman integration (`capabilities.user_podman: true` or `hotshell`):** Forwards host rootless `$XDG_RUNTIME_DIR/podman/podman.sock`, exports `CONTAINER_HOST`, auto-creates `containers.conf` (`remote = true`), and keeps `NoNewPrivileges=yes` + empty `CapabilityBoundingSet`.
- **Privilege escalation (`sudo`/`pkexec`) audit note:** In-container setuid is kernel-blocked; `cmd_sudo()` routes via `/run/dbus/system_bus_socket` to host PID 1 (`sandbox-sudo.slice`, `SYSTEMD_BUS_TIMEOUT=infinity`), failing closed unless `SANDBOX_SUDO_ENABLED="true"` (`hotshell --sudo`).

### Schema v2 Key Reference & Resource Limits

Shared keys across `general`, `services.*`, `helpers.*`, and `profiles.*`: `capabilities`, `mounts` (`private`, `sandbox`, `extra`), `env`, `env_files`, `secrets`. Top-level v2 keys: `schema_version: 2`, `name`, `engine`, `private_basepath`, `persistent_home`, `init_default_project`, `secrets_wait_unlock` (`120`), `host_seeds`, `slices`, `targets` (incl. `startup_delay`), `helpers` (with `expose_sockets`), `services`, `profiles`, `hooks` (`host_install`, `host_uninstall`, `install`, `uninstall`), `wrapper`, `desktop`.

All 9 validated `systemd:` resource-limit directives:

| Manifest Key | Systemd Directive | Accepted Syntax |
| :--- | :--- | :--- |
| `limit_memlock`, `limit_as`, `limit_data`, `limit_rss`, `limit_stack` | `LimitMEMLOCK=`, `LimitAS=`, `LimitDATA=`, `LimitRSS=`, `LimitSTACK=` | `infinity`, integer bytes + optional `B/K/M/G/T/P/E`, or `soft:hard` |
| `memory_max`, `memory_high`, `memory_swap_max` | `MemoryMax=`, `MemoryHigh=`, `MemorySwapMax=` | `infinity`, integer bytes + optional suffix, or `0%`–`100%` |
| `tasks_max` | `TasksMax=` | `infinity`, non-negative integer, or `0%`–`100%` |

### KeePassXC Native Secret Integration (`PyNaCl`, `kpxc://`)

`sandbox-ctl secret` speaks the encrypted **KeePassXC Browser Integration protocol** natively over `BrowserServer` using `PyNaCl` (`0600` `~/.config/sandbox-ctl/keepassxc-association.json`, override `KPXC_CONFIG`):

```bash
sandbox-ctl secret setup | status | groups
sandbox-ctl secret add "kpxc://mypai/mypai@dagu.localhost" --generate 32
sandbox-ctl secret get "kpxc://mypai/mypai@dagu.localhost" >/dev/null   # trigger KeePassXC first-access prompt & tick Remember before systemd *-secrets.service resolves it
sandbox-ctl secret get "kpxc://browser/important/github.com:test"
sandbox-ctl secret run --secret TOKEN="kpxc://mypai/mypai@dagu.localhost" -- env
sandbox-ctl secret-export mypai --all [--refresh]
```

- **URI format:** `kpxc://[<group>/][<user>@]<target>[:<field>]` (`?kpxc://...` optional secret syntax; `password` default, `username`/`login`, `url`, `totp`, or custom `KPH: ` string fields when enabled).
- **RAM-only reuse:** `*-secrets.service` (`Type=oneshot`, `RemainAfterExit=yes`) writes `0600` `%t/sandbox-ctl/<unit>.env`. `secret-export` reuses matching RAM files (`--refresh` forces re-resolution), preventing post-resume restart failures.

---

## 3. 4-Manifest Fleet & Capability Matrix

| Manifest | `persistent_home` | Slice / Target | Services / Helpers / Profiles |
| :--- | :--- | :--- | :--- |
| `mypai.yml` | `~/.local/sandbox/mypai` | `mypai.{slice,target}` + `mypai.timer` (`60s`) -> `mypai-{io,core,workflows}` | Helpers: `mypai-desktop-bridge`, `mypai-console`, `mypai-dbus-secrets-proxy`. Services: `mypai-gateway`, `mypai-agy-ops` (`mypai-core`), `mypai-pulse`, `mypai-dagu`, `mypai-dagu-local`, `mypai-dagu-cron`. Profiles: `antigravity-gui`, `headless-agy`, `local-lifeos`. |
| `signal.yml` | `~/.local/sandbox/signal-cli` | `mypai-io.{slice,target}` | `mypai-signal-cli` (`:20888`). No `private_basepath` or `secrets_wait_unlock`. |
| `syncthing.yml` | `~/.local/sandbox/syncthing` | `mypai-io.{slice,target}` | `syncthing` (`:8384`/`22000`; exact unit name for GNOME applet). Device-first shares (`~/device/dot/{audionotes,camera,documents}`, `~/device/flash/{camera,documents}`, `~/device/inbox/`). *(Clean up any accidental whole-`~/device` parent share in `:8384` so no conflict copies occur.)* |
| `local-inference.yml` | `~/.local/sandbox/local-inference` | `local-inference.{slice,target}` | Enabled: `local-router` (`:21080`), `local-chat-strata` (`:20080`), `local-tiny` (`:20081`), `local-embedding` (`:20082`), `local-stt` (`:20090`), `local-tts` (`:20095`). Disabled: `local-fim` (`:20083`, paused M23 for iGPU audio headroom), `local-rerank` (`:20086`), `local-image` (`:20100`). |

All four manifests set **only `network: true`** under `general.capabilities`; every other capability defaults to `false`:

| Unit / Profile | `audio` | `hardware` | `ipc_share` | `pid_share` | `xdg_runtime` | `dbus`/`wayland`/`x11` | Real-`$HOME` Config/State Mounts |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| `general` (all 4) | `false` | `false` | `false` | `false` | `false` | `false` | **0** |
| `mypai-gateway` | `false` | `false` | `false` | `false` | `false` *(bridge + agy-ops sockets)* | `false` | **0** (`private: [lifeos]`, `~/device:device`, RO `pricing.yml`) |
| `mypai-agy-ops` | `false` | `false` | `false` | `false` | `false` *(secrets proxy + `agy-ops.sock`)* | `false` | **0** (zero `mounts.private`, `token:peer`) |
| `mypai-pulse` | **`true`** | `false` | `false` | `false` | `false` *(PipeWire only)* | `false` | **0** (`private: [lifeos]`) |
| `mypai-dagu` / `-local` / `-cron` | `false` | `false` | `false` | `false` | `false` *(secrets proxy on `dagu` only)* | `false` | **0** (`private: [lifeos]` on `-local`/`-cron` only) |
| `profiles.headless-agy` | `false` | `false` | `false` | `false` | `false` *(secrets proxy)* | `false` | **0** |
| `profiles.local-lifeos` | **`true`** | `false` | `false` | **`true`** | `false` | `false` | **0** (`private: [lifeos]`) |
| `profiles.antigravity-gui` | **`true`** | **`true`** | **`true`** | **`true`** | **`true`** | **`true`** | **0** |
| `signal.yml` / `syncthing.yml` | `false` | `false` | `false` | `false` | `false` | `false` | **0** |
| `local-router` / `local-tts` / `local-stt` | `false` | `false` | `false` | `false` | `false` | `false` | **0** (RO `pricing.yml` on `local-router`) |
| `local-chat-strata` | `false` | **`true`** | **`true`** | `false` | `false` *(marker dir only)* | `false` | **0** (RO `/opt/rocm` + model tree) |
| `local-tiny` / `-embedding` / `-fim` | `false` | **`true`** | `false` | `false` | `false` | `false` | **0** (iGPU `Vulkan0`, ROCm/KFD hidden) |

### Confinement & Hardening Guarantees

- **Symmetric host ↔ sandbox mount tiers (`mypai.yml`):**

  - **Private Tier (5 entries only: `local-lifeos`, `mypai-gateway`, `mypai-pulse`, `mypai-dagu-local`, `mypai-dagu-cron`):** Path-identical `~/agent-private/{lifeos,pim,workboard}`, `~/private`, `~/public`, `~/picture`, `~/document`, `~/download`, and `~/device`.
  - **Cloud / Shared Tier (`mypai-agy-ops`, `mypai-dagu`, `antigravity-gui`, `headless-agy`):** Zero private mounts (`~/agent-private` masked with `TemporaryFileSystem=...:ro` / `--tmpfs`), plus read-only `~/public:public:ro`, `~/agent-shared`, and `/data/public/machine-learning:ro`.
- **27-DAG cloud privacy guard:** `src/mypai/privacy.py` and `routes/workflows.py` deny cloud callers on `lifeos=true`/local-queue DAGs, `personal-*` DAGs, and specs referencing `mypai pim`/`mypai lifeos` or private paths (CI-gated across all 27 DAGs in `test_dagu_workflows.py`).
- **Zero `DAGU_AUTH_BASIC_*` in agent sandboxes:** Only `mypai-gateway` and `mypai-dagu*` carry Dagu loopback credentials; all agents reach Dagu strictly through `bin/mypai-mcp` → `mypai-gateway`.
- **`xdg_runtime: false` on all daemons:** `sandbox-ctl` unsets `XDG_RUNTIME_DIR` and masks `/run/user/<uid>`, using a private `TemporaryFileSystem` only for explicit `expose_sockets`, PipeWire/Pulse sockets (`audio: true`), or `local-chat-strata`'s `$XDG_RUNTIME_DIR/local-inference` reclaim marker dir.
- **Uniform systemd hardening:** `ProtectProc=invisible` (never `noaccess`, preserves `omp` `seccomp`), `RestrictNamespaces=yes`, `RestrictSUIDSGID=yes`, `SystemCallArchitectures=native`, `InaccessiblePaths=-/run/dbus/system_bus_socket`.
- **Regression gate:** `tests/unit/test_sandbox_confinement.py` and `tests/unit/test_sandbox_manifests.py` enforce all invariants across all 4 manifests in CI.

---

## 4. 3-Layer Systemd `--user` Split, Services & 3 Host Helpers

```mermaid
flowchart TD
    Timer["mypai.timer (60s)"] --> Target["mypai.target"]
    Target --> IO["mypai-io.target (gw, signal, syncthing)"]
    Target --> Core["mypai-core.target (pulse :31337)"]
    Target --> WFT["mypai-workflows.target (dagu + workers)"]
    Bridge["mypai-desktop-bridge + mypai-console (host)"] -. "desktop-bridge.sock" .-> IO
    Proxy["mypai-dbus-secrets-proxy (host)"] -. "dbus-secrets.sock" .-> WFT
```

`mypai.timer` (`startup_delay: 60s`) lets KeePassXC unlock before automatic boot; manual `systemctl --user start mypai.target` starts immediately. All services use `restart: always`, `restart_sec: 5`, `timeout_stop_sec: 30`, plus exponential backoff (`RestartMaxDelaySec=120`, `RestartSteps=5`, `StartLimitIntervalSec=600`, `StartLimitBurst=10`).

### Helper Sockets & Least-Privilege Secret Scoping

| Socket / Helper | Provider | Mounted Only Into / Role |
| :--- | :--- | :--- |
| `$XDG_RUNTIME_DIR/mypai/desktop-bridge/desktop-bridge.sock` | `mypai-desktop-bridge` (`token:desktop-bridge`, pre-bound `0600`) | `mypai-gateway` (`/v1/indicator`, `/v1/host-metrics`, `/v1/privileged/run`, `/v1/media/{control,status,sound}`, `/v1/led-state`, notifications, presence) |
| `$XDG_RUNTIME_DIR/mypai/agy-ops/agy-ops.sock` | `mypai-agy-ops` (`token:peer-cloud`, pre-bound `0600`, zero `mounts.private`) | `mypai-gateway` (`RemoteSocketSession` for `session:agy-ops`) |
| `org.mypai.Console` (`mypai-console.service`) | `mypai-console` (`token:desktop-bridge` → `/v1/ui/tickets`) | Host GTK4 + ephemeral `WebKitGTK 6.0` Half/Full Console (`--open-browser [NEXT_PATH]`, `ToggleHalfFull`, `SetGeometryMode`, `FocusConsole`, `GeometryMode`) paired with unified GNOME Shell 51 `mypai@mypai` |
| `$XDG_RUNTIME_DIR/mypai/dbus-secrets/dbus-secrets.sock` | `mypai-dbus-secrets-proxy` | `mypai-dagu`, `mypai-agy-ops`, `profiles.headless-agy` (**never** `-local` or `-cron`) |
| `$XDG_RUNTIME_DIR/local-inference` | `local-chat-strata` | `local-chat-strata` only (`strata-reclaimed` S3 marker) |

- **Role-bound token & PIM secret scoping:** Each sandbox, service, and profile receives strictly its single `MYPAI_GATEWAY_TOKEN` across the **8 tokens** (`antigravity-gui` = `token:admin-cloud`, `mypai-agy-ops`/`headless-agy` = `token:peer-cloud`). **`PIM_{IMAP,CALDAV,CARDDAV}_PASSWORD` live exclusively on `mypai-gateway`** (deleted from `mypai-dagu-local`, `mypai-dagu-cron`, `local-lifeos`, and `pim-sync-local.yaml`).
- **Dagu `env_passthrough` (`config/workflows/config.yaml`):** Strictly `LOCAL_ROUTER_BASE_URL`, `OPENAI_BASE_URL`, `PI_AGY_PATH`, `OMP_PYTHON_VENV`, `DBUS_SESSION_BUS_ADDRESS`, `XDG_RUNTIME_DIR`, `SANDBOX`, `SANDBOX_NAME`, `MYPAI_ROUTER_CLIENT_ID`, and `MYPAI_PARENT_CALL_ID` (zero global `LIFEOS_*` passthrough).

### GSConnect Mobile Integration (`gnome-shell-extension-gsconnect`)

Do **not** install `kdeconnectd` (conflicts on ports `1714–1764`). Enable GSConnect natively on the host (`sudo pacman -S --needed gnome-shell-extension-gsconnect && gnome-extensions enable gsconnect@andyholmes.github.io`). `mypai-desktop-bridge` reads `org.gnome.Shell.Extensions.GSConnect` with `NO_AUTOSTART` (handling `isCancel`, call-end tokens, disconnects, invalidated properties, `muteCall` removals, and authoritative idle refreshes cleanly so stale `IN CALL` states never stick) and posts to `POST /v1/presence/mobile`. Verify with `python3 -m mypai.desktop.gsconnect --check`.

### Gateway-Triggered `/system` Upgrade & Restart

Agents and Signal/WebUI users request restarts/upgrades through `mypai-gateway` (`:22085`) instead of running host `systemctl`/`sandbox-ctl` directly:

- **HTTP / MCP / Chat:** `POST /v1/system/restart` (`{"target": "<unit>"}`), `POST /v1/system/upgrade` (`{"target": "mypai|signal|syncthing|local-inference|all"}`), unified `mypai` MCP `gateway_system_{upgrade,restart}` (`token:admin`), or `/system upgrade|restart ...`. Requires `system_ops.allow_agent_requests: true` and `token:admin` `MYPAI_GATEWAY_TOKEN`.
- **Preflight, TOCTOU digest & `HIGH-RISK` approval:** `mypai-desktop-bridge` (`--enable-system-ops --upgrade-source ...`) runs preflight, validates manifests under `python3 -I`, and computes a SHA-256 `preflight_digest`. Only after `HIGH-RISK` (`cc_both`) Principal approval does it verify the digest and launch a detached `systemd-run --user` transient unit (`mypai-sysop-*`).
- **Allowlisted units (`src/mypai/desktop/system_ops.py`):** `mypai.target`, `mypai-{io,core,workflows}.target`, `mypai-{gateway,agy-ops,pulse,dagu,dagu-local,dagu-cron,desktop-bridge,console,dbus-secrets-proxy,signal-cli}.service`, `syncthing.service`, `local-inference.target`, and `local-{router,chat-strata,tiny,embedding,fim,stt,tts,rerank,image}.service`.

### Suspend / Resume Resilience

`*-secrets.service` (`RemainAfterExit=yes`) preserves RAM-only `%t/sandbox-ctl/<unit>.env` across S3 resume, `SecretResolver` retries transient KeePassXC socket drops during `--wait-unlock 120`, and exponential restart backoff prevents start-limit failures.

---

## 5. Dagu `v2.32.1` Workflows (7 Queues, 27 Canonical DAGs)

`config/workflows/config.yaml` sets `experimental_connections: false` and `base_path: "/dagu"` (`:22080/dagu`, MCP `:22080/dagu/mcp`, gRPC coordinator `127.0.0.1:50055`, `peer.insecure: true`; **held strictly on `v2.32.1` before `v3.0`**). `config/workflows/base.yaml` exports **`PRINCIPAL_GATEWAY_URL`** once and uses **`mypai workflow wake`** (`0` raw HTTP / `urllib` / `fetch` calls across all 27 DAGs).

### 7-Queue Topology (Strictly 2 Persistent Worker Classes)

| Queue | `max_concurrency` | Worker / Coordinator | Assigned DAGs |
| :--- | :---: | :--- | :--- |
| `cron-local` | `2` | `mypai-dagu-cron` (`lane=local,lifeos=true,tier=cron`) | `lifeos-vigil-tick`, `lifeos-cost-aggregation`, `lifeos-proposal-gc`, `lifeos-state-log-pruning`, `lifeos-security-hygiene`, `pim-sync-local`, `pricing-check`, **`board-dedup-triage`**, **`personal-signal-ingest`** |
| `intake-local` | `1` | `mypai-dagu-local` (`lane=local,lifeos=true,tier=exec`) | `intake-local` |
| `exec-local` | `1` | `mypai-dagu-local` (`lane=local,lifeos=true,tier=exec`) | `plan-local`, `build-local`, `verify-local`, `morning-brief`, `evening-review`, `weekly-review`, `monthly-review`, `lifeos-memory-consolidation`, `multimodal-ingest`, `assay-evals`, **`hillclimb-local`**, **`personal-checklist-hitl`** |
| `plan-cloud` | `3` | `mypai-dagu` (coordinator, no `lifeos`) | `plan-cloud` |
| `build-cloud` | `3` | `mypai-dagu` (coordinator, no `lifeos`) | `build-cloud` |
| `verify-cloud` | `3` | `mypai-dagu` (coordinator, no `lifeos`) | `verify-cloud` |
| `ship-serial` | `1` | `mypai-dagu-cron` (`lane=local,lifeos=true,tier=cron`) | `ship-serial` |

*(New M23 DAGs: **`personal-signal-ingest.yaml`** (`15 */2 * * *`, `cron-local`, runs `mypai ingest scan --notify --json` for bulk/archive roots + nightly YouTube & GitHub stars) and **`personal-checklist-hitl.yaml`** (`exec-local`, reusable `workflow_human_gate` `human.task` + `mypai chat starter` template). `pim-sync-local.yaml` calls `mypai pim sync` with **zero** `PIM_*` secrets; `morning-brief.yaml` & `evening-review.yaml` use `mypai chat starter` & `mypai board summary`; `lifeos-security-hygiene.yaml` uses `local-media models --quiet`.)*

### Scheduled, On-Demand, Optimization & General HITL DAGs (17 DAGs)

| DAG | Schedule / Queue | Purpose & Key Contract |
| :--- | :--- | :--- |
| `lifeos-vigil-tick` | `*/5 * * * *` · `cron-local` | `bun "$LIFEOS_DIR/VIGIL/Tick.ts"` |
| `lifeos-cost-aggregation` | `15 3 * * *` (nightly / on-demand) · `cron-local` | `cost-aggregator.ts` (moved from `*/15` in Milestone 22) |
| `pim-sync-local` | `*/30 * * * *` · `cron-local` | DAG-level `secrets:` for `PIM_*_PASSWORD`; runs `local-pim sync --skip-missing-secrets --json` + `local-pim snapshot [--sync-error ...]` |
| `pricing-check` | `0 9 1 * *` (`24h`, `latest`) · `cron-local` | Read-only `python3 -m mypai.pricing check --fetch --report-gateway --json` against public vendor URLs; files `non_private` `ideas` card on drift/staleness (`>90d`) |
| **`board-dedup-triage`** | `15 7 * * *` (`6h`, `latest`) · `cron-local` | Verify-Before-Merge: runs `board-stage verify-all` applicability check first, then `board-stage dedup-ideas` to emit non-destructive `AK-` merge proposals for surviving duplicate `ideas` |
| `lifeos-memory-consolidation` | `0 3 * * *` (`3h`, `latest`) · `exec-local` | `SessionHarvester.ts` (`TranscriptSource`) -> `lifeos-signal-harvest` -> `LearningPatternSynthesis.ts` -> `MemoryVerify.ts run` |
| `lifeos-state-log-pruning` | `30 3 * * *` (`3h`, `latest`) · `cron-local` | `bin/lifeos-state-prune --json` |
| `lifeos-proposal-gc` | `45 3 * * *` (`3h`, `latest`) · `cron-local` | `ProposalGC.ts --auto` |
| `lifeos-security-hygiene` | `15 4 * * *` (`3h`, `latest`) · `cron-local` | `EVAL_CONCURRENCY=1`, `SECRET_CANARY_CASE_TIMEOUT_MS=180000`, `timeout_sec: 1800`, fast-fail `local-router` `/v1/models` preflight; urgent failure inform |
| `morning-brief` | `30 8 * * *` (`12h`, `latest`) · `exec-local` | Least-privilege `local-pim recap --style detailed --no-refresh` + `State.ts` + `BioFeedback.ts` + `OpenLoops` + `board-stage list-ideas` -> `POST /v1/chat/starters` (`2h` continuity) |
| `evening-review` | `30 21 * * *` (`6h`, `latest`) · `exec-local` | Least-privilege `local-pim recap --style compact --no-refresh` + `State.ts` + `BioFeedback.ts` + `/v1/board/summary` -> `POST /v1/chat/starters` (`2h` continuity) |
| `weekly-review` | `0 19 * * 0` (`6h`, `latest`) · `exec-local` | `Review.ts weekly` (`codex-shim`) + `Review.ts list` |
| `monthly-review` | `30 19 1 * *` (`12h`, `latest`) · `exec-local` | `Review.ts monthly` |
| `assay-evals` | `30 23 * * 0` · `exec-local` | Weekly evaluation battery (`EVAL_CONCURRENCY=1`) |
| **`hillclimb-local`** | On-demand · `exec-local` | Bounded local `HillClimb.ts` (`survey -> start --budget N -> exp/measure -> plateau -> close`, `lifeos=true`), submitting winning held diffs as Gateway `AP-` approvals |
| `multimodal-ingest` | On-demand · `exec-local` | `local-media transcribe|extract` -> `llm-call --local` -> optional `speak|briefing` + `principal-inform --from-dagu` |
| `hitl-smoke` | On-demand · *(processless gate)* | Pre-gate `board-stage wake` + general-purpose `action: human.task` + `push_back` rewind smoke test for `HitlBridge` |

### Work Board Stage DAGs (8 DAGs)

Orchestrated by `BoardDispatcher` + `BoardService` (Path A; all 8 emit `handler_on.{success,exit}` `board-stage wake` callbacks — zero raw `curl`; retries/rewinds report structured `--error-class` + `--error-file` with zero alert spam):

| DAG | Queue | Worker | Purpose |
| :--- | :---: | :--- | :--- |
| `intake-local` | `intake-local` | `mypai-dagu-local` | Classifies `privacy_scope` via `tiny` (`:20081`); writes `WorkRedact`-sanitized spec to `~/.local/state/mypai/work/<id>` when `non_private` |
| `plan-local` / `plan-cloud` | `exec-local` / `plan-cloud` | `-local` / `mypai-dagu` | Generates `plans/<PL-uuidv7>.json` |
| `build-local` / `build-cloud` | `exec-local` / `build-cloud` | `-local` / `mypai-dagu` | Idempotent `_ensure_build_worktree()`; `build-cloud` runs `agy-call --probe` + `--heartbeat-seconds` (`60`) and structured error classification |
| `verify-local` / `verify-cloud` | `exec-local` / `verify-cloud` | `-local` / `mypai-dagu` | Deterministic tests (`verify-local` runs read-only `bun run "${REVIEW_TS}" proofs`) + `changes.patch`/`diff.html` + measured-keep `verify-audit` (`VERIFY_STOP_REASONS`) |
| `ship-serial` | `ship-serial` | `mypai-dagu-cron` | 0-LLM serialized merge, worktree cleanup, and optional local LifeOS memory note |

---

## 6. Canonical Port Map & Hardware Envelope

All local services bind loopback `127.0.0.1` in **`20000`–`29000`** (plus Pulse `31337` and PostgreSQL `5432`). Always use `http://127.0.0.1:<port>/...` in Signal/Desktop links.

| Port | Service | Status | Role |
| ---: | :--- | :--- | :--- |
| `22085` | `mypai-gateway` (`mypai-io.slice`) | Active | Principal Gateway, 8 role-bound tokens, sole PIM vault, unified MCP control plane (47 tools max), `LiveCallRegistry`, Work Board, `DecisionEngine`, `HitlBridge`, Watchdog, OKLCH SPA (`/ui`), `/ui/preferences`, cookie-only `/dagu/*` & `/pulse/*` proxies |
| `22080` | `mypai-dagu` (`mypai-workflows.slice`) | Active | Dagu `v2.32.1` UI (`/dagu`), REST `/dagu/api/v1`, `/dagu/mcp`, gRPC `:50055` |
| `31337` | `mypai-pulse` (`mypai-core.slice`) | Active | LifeOS HTTP guard hooks (`/hooks/*`), Observability & VoiceServer (proxied at `:22085/pulse/*`) |
| `21080` | `local-router` (`local-inference.slice`) | Active | OpenAI-compatible router, SSOT `pricing.yml`, `/v1/usage/{requests,audit,weekly}`, `/v1/events` SSE, `/v1/audio/{speech,dictations}`, `WS /v1/realtime`, `/infill` |
| `20080` | `local-chat-strata` | Active | Resident dGPU MoE (`chat`, `Strata v0.2.48` + `python-llguidance 1.11.0`, `concurrency=1`, S3 sleep `SIGUSR1`) |
| `20081` | `local-tiny` | Active | iGPU `Vulkan0` `tiny` (`16K` ctx, `parallel=2`, `--reasoning-budget 0`, `ggml 1.3.0` / `llama-cpp 1.2.0`; hooks, summaries, dictation cleanup, `intake-local`) |
| `20082` | `local-embedding` | Active | iGPU `Vulkan0` `embedding` (`Q8_0`, 8K ctx, `parallel=1`) |
| `20083` | `local-fim` | Disabled (M23) | iGPU `Vulkan0` `fim` (paused for audio headroom; manual Zed snippet in `config/zed/settings.example.json`) |
| `20086` | `local-rerank` | Disabled | `Qwen3-Reranker-0.6B` |
| `20090` | `local-stt` | Active | CPU `sherpa-onnx` `parakeet-tdt-0.6b-v3-int8` (`0 MiB` VRAM) |
| `20095` | `local-tts` | Active | CPU `kokoro-onnx` (DE `df_victoria`, EN `af_heart`, `0 MiB` VRAM) |
| `20100` | `local-image` | Disabled | `sd-server` (`z_image_turbo-Q8_0`, `vulkan0,te=cpu`) |
| `20888` | `mypai-signal-cli` (`signal.yml`) | Active | Signal JSON-RPC + SSE daemon (`signal-cli master` + `libsignal-client 0.109.2`) |
| `8384` / `22000` | `syncthing` (`syncthing.yml`) | Active | P2P sync (`~/device/inbox`) |
| `5432` | PostgreSQL 18 (`pgvector` + `pgroonga`) | Active | `mypai_gateway` durable state (`mypai_gateway_test` via `tests/test-pg.sh`) |

### VRAM & RAM Co-Running Budget

Hardware: AMD RX 7900 XTX (**24,560 MiB** dGPU, `gfx1100` / `hip0`) + Radeon iGPU (**8,192 MiB** UMA, `vulkan0`) + **117.76 GiB** DDR4 ECC RAM.

- **dGPU active total:** `~24,116 MiB` (`local-chat-strata` `~22,734 MiB` engine + `~1,244 MiB` vision; `--vram-reserve-mib 576`).
- **iGPU UMA active total:** `~3.8–4.0 GiB` used of `8,192 MiB` (GNOME compositor `~1.1 GiB`, `local-embedding` `~2.0 GiB`, `local-fim` `~1.5 GiB`, plus `local-tiny`).
- **Host RAM active total:** `~89.2 GiB` inference RSS (`~42 GiB` expert arena + `mlock`ed PLE + conv cache; CPU STT `~350 MiB`, TTS `~84 MiB`, router `~39 MiB`).

### Working Specification & Performance Envelope

Measured live via `python3 benchmarks/bench_working_spec.py --mode live` (`2026-12-22`, loopback `:21080`):

| Tier | Cold Tokens | Cold TTFT (ms) | Hot TTFT p50/p95 (ms) | `tg` (tok/s) | Hot Rate (turns/min) | Budget |
| :--- | ---: | ---: | ---: | ---: | ---: | :---: |
| `2k` | 2,243 | 2,517.7 | 464.4 / 483.7 | 96.1 | 53.6 | PASS |
| `8k` | 8,917 | 4,028.4 | 399.9 / 466.4 | 96.8 | 56.3 | PASS |
| `16k` | 17,816 | 6,953.6 | 401.5 / 462.9 | 92.6 | 54.3 | PASS |
| `32k` | 35,614 | 13,575.7 | 447.5 / 492.5 | 92.2 | 53.0 | PASS |
| `48k` | 53,406 | 20,447.9 | 426.6 / 536.7 | 86.8 | 50.1 | OVER |
| `64k` | 71,205 | 26,863.2 | 490.4 / 502.0 | 79.2 | 45.8 | OVER |

- **Recommended interactive context ceiling:** **`32k`** (`cold_ttft_ms <= 15000`); hot KV-cache reuse stays sub-500 ms TTFT through `64k`.
- **Strata queue envelope:** `concurrency=1` gives `538.1 ms` p50 / `610.1 ms` p95 (`110.4 runs/min`); `concurrency=2` inflates p95 by **`1.52x`**, confirming `EVAL_CONCURRENCY=1` and `exec-local` `max_concurrency: 1`.
- **Parallel contention:** Concurrent `dgpu_strata` (`0.0 MiB` dGPU delta), `igpu_tiny`, `igpu_embedding`, `igpu_fim`, and `cpu_tts` stay within `8,192 MiB` iGPU UMA.

---

## 7. Core-Technology Update & Feature Integration Flow

Repeatable workflow for tracking upstream releases (`oh-my-pi-git`, `strata-engine-git-hip`, `dagu`, `mypai-git`, official Arch `ggml`/`llama-cpp`/`whisper-cpp`, `libsignal-client`/`signal-cli`). LifeOS overlay updates live in [Runtime & LifeOS](runtime-and-lifeos.md#7-lifeos-fresh-install-upgrade-runbook).

```mermaid
flowchart TD
    S1["1. Refresh Status Dumps"] --> S2["2. Curate Preview & Impact"]
    S2 --> S3["3. Decide Scope & Options"]
    S3 --> S4["4. Build & Offline Gates"]
    S4 --> S5["5. Install Binaries & Repo Edits"]
    S5 --> S6["6. Gateway /v1/system/upgrade"]
    S6 --> S7["7. Live Verify & Finalize"]
    S7 --> S8["8. Adopt New Capabilities"]
```

| Component | Status Script (`submodules/aur-packages/`) | Upgrade Path |
| :--- | :--- | :--- |
| **oh-my-pi (`omp`)** | `python scripts/update-oh-my-pi-status.py --days 7 --write` | Patch snapshot chain -> warm-cache `makepkg` (never `git clean -fd`) -> `namcap` -> `pacman -U` -> Gateway upgrade |
| **Strata** | `python scripts/update-strata-status.py --days 7 --write` | Patch snapshot chain -> `AMDGPU_TARGETS="gfx1030;gfx1100" makepkg -C --nocheck` -> `ldd`/`strings`/`BUILD.json` -> `pacman -U` -> restart `local-inference` |
| **Dagu** | `python scripts/update-dagu-status.py --days 14 --write` | AUR `dagu` (pin `v2.32.x`, hold before `v3.0`) -> Gateway restart `mypai-dagu*` |
| **`mypai-git`** | `makepkg` + `namcap -i` + isolated FHS smoke test | `pyproject.toml` SemVer tag -> `vercmp > 0` -> `makepkg -C` -> `namcap -i` -> `pacman -U` -> manifest-reinstall upgrade |
| **`ggml` / `llama-cpp` / `whisper-cpp`** | `python scripts/update-llama-status.py --days 14 --write` | `sudo pacman -Syu` -> `llama-cli --list-devices` -> restart `local-{tiny,embedding,fim}` |
| **Signal (`signal-cli` / `libsignal-client`)** | `python scripts/update-signal-status.py --days 30 --write` | Upgrade `libsignal-client` (`0.109.2`, hold before `0.110.0`) strictly before `signal-cli` -> restart `mypai-signal-cli` -> `signal-ctl test` |

### Key Release & Build Hygiene Rules

- **Snapshot-chain patch regen:** Never hand-fix hunk offsets; apply patches in `prepare()` order in a clean `scratch/` worktree, export diffs between snapshot SHAs, and verify the chain tip `git write-tree` hash matches.
- **Packaging (`submodules/aur-packages/mypai-git/PKGBUILD`):** Ships `src/gnome-extension/` and `assets/`, strips `tests/` from `/usr/share/mypai/`, adds `webkitgtk-6.0`, and includes `optdepends` `pipewire`, `playerctl`, and `yt-dlp`.
- **Separate upgrades (Stages 1–5) from feature adoption (Stage 8):** Track candidate capabilities in [Core Technologies](core-technologies.md) and [Backlog & TODO](todo.md), verify SSOT/sandbox/VRAM constraints, and roll out one capability per tested change.
