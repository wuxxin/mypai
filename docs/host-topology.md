# Linux Host Topology, Ports, VRAM Map & Scheduling

Live host reference for running **MyPAI** (`omp` + LifeOS + confined local inference) on bare-metal Linux (Manjaro/Arch x86_64, AMD RX 7900 XTX 24 GiB dGPU + integrated Radeon iGPU).

---

## Installed Files & Single-Source-of-Truth Map

Every config, script, prompt, and DAG has one canonical home in the repository. MyPAI supports two explicit install modes with zero runtime repo-path lookups or implicit magic:

- **Dev-repo mode (`LAUNCHER_INSTALL_SOURCE=<repo>`):** `sandbox-ctl scriptcopy` and `sandbox-ctl install <manifest> --new-config-from .` (or `/system upgrade`) deploy code, compiled `web-dist`, `diff-renderer`, and binaries into `~/.local/{bin,share/mypai}` alongside user configs in `~/.config/{mypai,dagu,systemd/user}`. Dev-repo paths under `~/.local/` take explicit precedence over system paths (`_bootstrap_src()` prepends `~/.local/share/mypai/src` before site-packages).
- **AUR `mypai-git` system-package mode (`LAUNCHER_INSTALL_SOURCE=/usr/share/mypai`):** `pacman` installs `/usr/bin/*` (excluding `omp`/`agy`/`claude`/`codex`), `/usr/lib/python*/site-packages/mypai/`, and `/usr/share/mypai/*`, while `sandbox-ctl install <app> --new-config-from /usr/share/mypai/manifests` deploys only user-scoped configs, skills, workflows, and user PATH wrappers (`~/.local/bin/{omp,agy,claude,codex}`), expanding `${LAUNCHER_BIN_DIR}` to `/usr/bin`.

| Canonical Source / Owner | Dev-Repo Derived Path | AUR `mypai-git` FHS Path | Notes |
| :--- | :--- | :--- | :--- |
| `src/mypai/` | `~/.local/share/mypai/src/mypai/` | `/usr/lib/python*/site-packages/mypai/` | Python package (`gateway`, `desktop`, `inference`, `mcp`, `cli`, `rpc`, `omp_mesh.py`); dev-repo copies into `~/.local/` take import precedence and mirror into `~/.local/sandbox/local-inference/.local/share/mypai/src/mypai/` |
| `tools/diff-renderer/` | `~/.local/share/mypai/diff-renderer/` | `/usr/share/mypai/diff-renderer/` | Pinned pure-JS Bun package (`diff2html` + `highlight.js`) for `render-diff-html` (resolved `~/.local/share/mypai/diff-renderer` → `/usr/share/mypai/diff-renderer` → repo) |
| `web/` | `~/.local/share/mypai/web-dist/` | `/usr/share/mypai/web-dist/` | Clean-slate Svelte 5 + Tailwind v4 SPA (`bun run build`; resolved `MYPAI_UI_DIST_DIR` → `ui.dist_dir` → `~/.local/share/mypai/web-dist` → `/usr/share/mypai/web-dist`) |
| `bin/*` | `~/.local/bin/*` | `/usr/bin/*` *(except `omp`/`agy`/`claude`/`codex`)* | All launchers (`sandbox-ctl`, `omp-call`, `agy-call`, `agy-telemetry-hook`, `llm-call`, `local-media`, `local-pim`, `board-stage`, `render-diff-html`, `lifeos-signal-harvest`, `lifeos-state-prune`, `*-mcp`, `mypai-{gateway,desktop-bridge,dbus-secrets-proxy,ui-open,attention,capture,hotkey-setup}`, `principal-{inform,approval,ask,chat}`, `signal-ctl`, `local-router`, `strata-launcher`, `sherpa-stt-ctl`, `kokoro-ctl`, `local-download`, `strata-sleep-hook`) |
| `bin/{omp,agy,lifeos,claude-shim,codex-shim}` | `~/.local/bin/{omp,agy,lifeos,claude,codex}` | `/usr/share/mypai/wrappers/{omp,agy}` → `~/.local/bin/{omp,agy,claude,codex}` | User-scoped PATH shadow wrappers (`claude` → `/usr/bin/claude-shim`, `codex` → `/usr/bin/codex-shim`); never installed in `/usr/bin/` to avoid conflicting with `oh-my-pi-git` or Antigravity |
| `mypai.yml` (`install` / `host_install`) | `~/.codex/auth.json` & `~/.local/share/applications/` | Same (user-scoped via `sandbox-ctl install`) | Synthetic `0600` `~/.codex/auth.json` (`{"auth_mode":"chatgpt","tokens":{"access_token":"local-router"}}`) for `codex-shim`, plus `.desktop` entries (`antigravity`, `mypai-control-plane.desktop`, `mypai-attention.desktop`) |
| `config/gateway.yml` | `~/.config/mypai/gateway.yml` | `/usr/share/mypai/config/gateway.yml` → `~/.config/mypai/gateway.yml` | Runtime config for `mypai-gateway` (`:22085`, `presence`, `attention`, `routing`, `decisions`, `notifications.workflows`, `chat.summary_model: tiny`, `system_ops`, `board`, `sessions[]`) |
| `config/inference/` & `config/zed/` | `~/.config/mypai/inference/` | `/usr/share/mypai/config/` → `~/.config/mypai/inference/` | `router.yml`, `strata.json`, `strata-hipblaslt.txt` (mirrored into `local-inference` sandbox) + `zed/settings.fim.json` |
| `workflows/dagu/` | `~/.config/dagu/` | `/usr/share/mypai/workflows/dagu/` → `~/.config/dagu/` | `config.yaml`, `base.yaml` (SSOT `handler_on: failure:` + `LIFEOS_*` env), and 21 canonical `dags/*.yaml` (incl. `hitl-smoke` + 8 Work Board stage DAGs, replaced cleanly on install; `morning-review` and `evening-review` retired in Phase 18) |
| `mypai.yml`, `signal.yml`, `syncthing.yml`, `local-inference.yml` | `~/.config/systemd/user/` | `/usr/share/mypai/manifests/` → `~/.config/systemd/user/` | Installed `<name>.yml` manifests and generated `*.slice`, `*.target`, `*.timer`, `*.service` units |
| `omp/agent/` + `src/omp-extensions/` + `skills/`, `plugins/` | `~/.omp/agent/` | `/usr/share/mypai/{omp/agent,omp-extensions,skills,plugins}` → `~/.omp/agent/` | Deployed `omp` config, overlays (`lifeos-config.yml`, `principal-chat.yml`), `agents/`, `extensions/`, `prompts/`, `rules/`, `omp`-only `skills/{local-pim,chat-history-recall}/SKILL.md` + `PERSONA.local.md` (`0600`), shared skills (`mypai` + `references/http-api.md`, `sandbox-ctl`)/plugins (`~/.claude` → `~/.omp`) |
| `gemini/` + `skills/`, `plugins/` | `~/.gemini/` | `/usr/share/mypai/{gemini,skills,plugins}` → `~/.gemini/` | Deployed Antigravity/Gemini config (`~/.gemini/config/`), `GEMINI.md`, `hooks.json` (`Stop` telemetry hook `agy-telemetry-hook`), shared skills (`mypai` + `references/http-api.md`, `sandbox-ctl`)/plugins (never receives `local-pim` or `chat-history-recall`), symlinked `mcp_config.json` (incl. dev-only repo-confined `figcraft` MCP) |
| LifeOS upstream + `src/omp-lifeos-overlay/` | `~/.omp/LIFEOS/` | Same (user-scoped) | LifeOS vendor tree (`$HOME/.claude/LIFEOS`, untracked in `~/.omp` git; overlay drift checked via `tools/lifeos-diff.ts`) |
| Host local git repo (no remote) | `~/agent-private/lifeos/` | Same (user-scoped) | Private `USER/`, `MEMORY/`, `PIM/` (`config/`, `status/`, `calendars/`, `contacts/`), `TELOS.md`, `AGENTS.md`, `WORK/<card_id>/` (`private_required`); kernel-mounted only into `local-lifeos`, `mypai-gateway`, `mypai-pulse`, `mypai-dagu-local`, `mypai-dagu-cron` |
| `non_private` Work Board storage root | `~/.local/state/mypai/work/<card_id>/` | Same | `$XDG_STATE_HOME/mypai/work/<card_id>/` (`plans/`, `worktree/`, `evidence/`) |
| Sandbox persistent homes | `~/.local/sandbox/*` | Same | Per-sandbox container homes (`mypai`, `signal-cli`, `syncthing`, `local-inference`) |
| Host companion runtime dir | `$XDG_RUNTIME_DIR/{mypai,local-inference}/` | Same | `desktop-bridge.sock` + `0600` `callback.token` (`mypai-gateway` only); `dbus-secrets.sock` (`mypai-dagu` & `headless-agy` only); `local-inference/strata-reclaimed` (`local-chat-strata` S3 marker only) |
| Transient unit secrets | `%t/sandbox-ctl/*.env` | Same | `0600` RAM-only env files populated from KeePassXC by `*-secrets.service` (`RemainAfterExit=yes`) |

---

## 1. Filesystem Topology & Data-Home Contract (LifeOS v10)

```mermaid
flowchart LR
    Claude["$HOME/.claude\n(symlink → $HOME/.omp)"]
    Omp["$HOME/.omp\n(config root · settings.json)"]
    LifeOS["$HOME/.omp/LIFEOS\n(PULSE · TOOLS · WORKFLOWS · hooks · ALGORITHM)"]
    Skills["$HOME/.omp/skills\n(≡ ~/.claude/skills)"]
    Private["$HOME/agent-private/lifeos\n(TELOS.md · AGENTS.md · WORK/ · local git, NO remote)"]
    UserDir["$HOME/agent-private/lifeos/USER"]
    MemDir["$HOME/agent-private/lifeos/USER/MEMORY\n(v10 layout)"]

    Claude -- "symlink" --> Omp
    Omp --> LifeOS
    Omp --> Skills
    LifeOS -- "USER symlink" --> UserDir
    LifeOS -- "MEMORY symlink" --> MemDir
    Private --> UserDir
    UserDir --> MemDir
```

| Path | Target / Type | Role |
| :--- | :--- | :--- |
| `$HOME/.claude` | Symlink → `$HOME/.omp` | Config root inside `omp` sandbox |
| `$HOME/.omp/LIFEOS/` | Directory (vendor tree, untracked in git) | Framework payload (`PULSE/`, `TOOLS/`, `WORKFLOWS/`, `hooks/`, `ALGORITHM/`, …) |
| `$HOME/.omp/LIFEOS/USER` | Symlink → `$HOME/agent-private/lifeos/USER` | Private user state & configuration |
| `$HOME/.omp/LIFEOS/MEMORY` | Symlink → `$HOME/agent-private/lifeos/USER/MEMORY` | LifeOS v10 memory layout |
| `$HOME/.omp/settings.json` | Merged file | Hook registry (`settings.system.json ⊕ settings.user.json`; never hand-edit) |
| `$HOME/.omp/skills/` | Directory | Shared skills (`workdir .omp/skills → ~/.omp/skills ≡ ~/.claude/skills`) |
| `$HOME/agent-private/lifeos` | Local git repo (no remote) | Private data repo of record (`USER/`, `MEMORY/`, `TELOS.md`, `AGENTS.md`, `WORK/`) |

- **`LIFEOS_CONFIG_DIR=$HOME/agent-private/lifeos`** is exported by `mypai.yml` (`general.env`) and `bin/lifeos`. Without it, LifeOS tools (`LinkUser`, `ScaffoldUser`, `Migrate`, `Doctor`) default to `~/.config/LIFEOS` and report the real mounts as broken. For the end-to-end fresh install and upgrade procedure, see [LifeOS Fresh Install & Upgrade Runbook](lifeos-upgrade-runbook.md).
- The `env` block inside `~/.claude/settings.json` is **not** applied to `omp` tool shells; treat it as decorative.
- **Git reality of `~/.claude`:** tracks only `.gitignore`. Never commit vendor payload files there; source-owned divergences live in `src/omp-lifeos-overlay/` (`MANIFEST.md`).
- **Root `node_modules`:** `<configRoot>/package.json` is the shared dependency root for `hooks/` and `LIFEOS/`. `mypai.yml` runs `bun install` inside `$HOME/.claude` on every apply (when `package.json` exists) so `yaml` and other shared deps never go missing.

---

## 2. OS Translation (macOS Stock LifeOS → Linux Sandbox)

- **No `launchd`, no `cron` daemon, no macOS APIs** (`osascript`, `pbcopy`, Keychain, Seatbelt, iMessage, HealthKit, menubar).
- **Systemd user bus boundary:** `sandbox-ctl` mounts a private `TemporaryFileSystem=/run/user/1000` exposing only named sockets (PipeWire, PulseAudio, Podman) — `/run/user/1000/bus` is absent *inside* interactive sessions, so `systemctl --user` fails there by design. Daemon services across all 4 manifests set `xdg_runtime: false` (masking `/run/user/<uid>` completely, while `audio: true` exposes only PipeWire/PulseAudio sockets with `PIPEWIRE_RUNTIME_DIR`/`PULSE_RUNTIME_PATH`).
- **Two process-visibility domains:** Every interactive `omp`/`agy` session runs in its own sandboxed transient unit, while persistent background services run in a **3-layer systemd `--user` split** plus a confined **local-inference** slice managed by four declarative `sandbox-ctl` v2 YAML configs at the repo root (`mypai.yml`, `signal.yml` paired with thin host wrapper `bin/signal-ctl`, `syncthing.yml`, and `local-inference.yml`). Interactive sandboxes and service units share files, logs, and localhost ports, but `/proc/<pid>/environ` returns `EACCES` across sandboxes. Anything keyed on `PI_SESSION_ID` env tags therefore runs **in-process** inside `OmpHooksBridge.ts` (the 120 s `SessionTree.ts` reaper loop).
- **Secrets:** macOS Keychain is replaced by host-side KeePassXC injection (`sandbox-ctl secret` + per-unit `<unit>-secrets.service` with `--wait-unlock 120` → RAM-only `0600` `%t/sandbox-ctl/<unit>.env`, non-cmdline `--setenv=KEY` / child env for transient runs, never touching disk and never exposing KeePassXC inside sandboxes) + `omp` native `secrets.enabled` SIMD value redaction. Zero raw keys sit in `<configRoot>/.env`.
- **Linux `seccomp` file-change tracking (`omp >=19.4.1.r122`):** Works out of the box under both `sandbox-ctl` engines (`systemd` and `bwrap`); keep `seccomp`/`process_vm_readv`/`ioctl` unblocked, avoid `ProtectProc=noaccess`/`ProcSubset=pid`, and keep host `kernel.yama.ptrace_scope <= 1`. See [`docs/omp-runtime.md`](omp-runtime.md#4-linux-seccomp-file-change-tracking-sandbox-requirements) for the full contract.

### 3-Layer systemd `--user` Split & Least-Privilege Sockets

`mypai.slice` / `mypai.target` coordinates three resource-isolated layers (`wants: [mypai-io.target, mypai-core.target, mypai-workflows.target]`):

- **Boot delay vs. manual start/restart:** `mypai.timer` (`startup_delay: 60s`, `OnActiveSec=60s`) delays automatic login startup so KeePassXC unlocks cleanly before secret-bearing services initialize, while manual `systemctl --user start mypai.target` starts immediately (use `systemctl --user restart mypai.target`, `mypai-{io,core,workflows}.target`, `mypai-gateway.service`, or `mypai-dagu-cron.service` to restart layers or services, and `bin/signal-ctl` for Signal health checks, logs, or device linking).
- **`mypai-io.{slice,target}` (`CPUWeight=200`):** `mypai-gateway` (`mypai-gateway --config $HOME/.config/mypai/gateway.yml`), `mypai-desktop-bridge` (host companion helper), `mypai-signal-cli` (`:20888`, `signal.yml`), and `syncthing` (`syncthing.yml`, keeping the exact unit name `syncthing.service` for GNOME `syncthing@gnome.2nv2u.com` applet compatibility).
- **`mypai-core.{slice,target}` (`CPUWeight=100`):** `mypai-pulse` (Pulse `:31337`, hooks/observability HTTP server) and `mypai-dbus-secrets-proxy` (host companion helper).
- **`mypai-workflows.{slice,target}` (`CPUWeight=50`, `MemoryHigh=4G`, `MemoryMax=8G`):** `mypai-dagu` (`dagu start-all --config $HOME/.config/dagu/config.yaml`, `:22080`), `mypai-dagu-local` (`tier=exec`, `max-active-runs=1` single-GPU mutex), and `mypai-dagu-cron` (`tier=cron`, `max-active-runs=2` for 0-LLM `cron-local` & `ship-serial`).

Least-privilege socket mounting keeps helper sockets strictly scoped to the consumers that need them (`helpers:` opt-in):

- **`desktop-bridge.sock` (`$XDG_RUNTIME_DIR/mypai/desktop-bridge/desktop-bridge.sock`):** Exposed by `mypai-desktop-bridge` (which has zero keyring or `org.freedesktop.secrets` access) inside a dedicated `RuntimeDirectory=mypai/desktop-bridge` directory (`expose_sockets` mounts `$XDG_RUNTIME_DIR/mypai/desktop-bridge` rather than the socket file directly, avoiding file-level `BindPaths` startup/restart races) and mounted **only** into `mypai-gateway`. In addition to GNOME presence and `Urgency.CRITICAL` / GTK4 interactive UI, it serves `GET /v1/mypai` (`mypai.target` / `local-inference.target` units, timers, and slices), `GET /v1/proc` (`mypai.slice` / `local-inference.slice` cgroup process trees), `GET /v1/inference-host` (pure-`sysfs` GPU VRAM/temp/busy + S3 sleep hook status), and `GET /v1/devices` (read-only GSConnect mobile device reachability and battery over host session D-Bus), proxied at `:22085/v1/{mypai,proc,inference-host,devices}` and rendered in the `🏠 MyPAI Control Plane (:22085)` Web UI (including `host.mobile_devices` on `/v1/overview`).
- **`dbus-secrets.sock` (`$XDG_RUNTIME_DIR/mypai/dbus-secrets/dbus-secrets.sock`):** Exposed by `mypai-dbus-secrets-proxy` inside `RuntimeDirectory=mypai/dbus-secrets` (`expose_sockets` mounts `$XDG_RUNTIME_DIR/mypai/dbus-secrets`) using upstream `xdg-dbus-proxy` strictly filtered to `org.freedesktop.Secret.*` (and `org.freedesktop.DBus.{Properties,Introspectable}.*` on `org.freedesktop.secrets`, blocking `org.gnome.keyring.*` and all other session bus services), and mounted **only** into `mypai-dagu` and `profiles.headless-agy` (**never** `mypai-dagu-local` or `mypai-dagu-cron`). `workflows/dagu/config.yaml` passes `DBUS_SESSION_BUS_ADDRESS`, `XDG_RUNTIME_DIR`, `MYPAI_ROUTER_CLIENT_ID`, and `MYPAI_PARENT_CALL_ID` in `env_passthrough` so Dagu steps executing `agy-call --workflow` inherit the `mypai-dbus-secrets-proxy` socket address.

### GSConnect Mobile Integration (`gnome-shell-extension-gsconnect`)

Host mobile reachability and battery telemetry run natively through GNOME Shell's **GSConnect** extension (`gsconnect@andyholmes.github.io`, Arch package `gnome-shell-extension-gsconnect`) rather than standalone `kdeconnectd` (do **not** install or enable `kdeconnectd`, which conflicts on UDP/TCP `1714–1764`).

- **Declarative host setup (zero re-pairing):**

  ```bash
  sudo pacman -S --needed gnome-shell-extension-gsconnect
  gnome-extensions enable gsconnect@andyholmes.github.io
  ```

- **Zero re-pairing guarantee:** GSConnect persists paired device TLS certificates and trust state in host dconf (`/org/gnome/shell/extensions/gsconnect/`) and `~/.config/gsconnect/`, completely outside MyPAI's sandboxes. Upgrading or reinstalling MyPAI manifests never touches GSConnect pairing state.
- **Event-driven host D-Bus contract (`src/mypai/desktop/gsconnect.py`):** `mypai-desktop-bridge` monitors `org.gnome.Shell.Extensions.GSConnect` over host session D-Bus (`org.freedesktop.DBus.ObjectManager.GetManagedObjects` at `/org/gnome/Shell/Extensions/GSConnect`, `PropertiesChanged` signals, and `org.gtk.Actions.Describe("battery")` / telephony state) with `NO_AUTOSTART` so disabled GSConnect is never spawned and `org.freedesktop.secrets` is never touched. It pushes mobile state (`lan_reachable`, `battery_level`, `battery_charging`, `phone_call_active`, `call_state`, `device_name`) to Gateway `POST /v1/presence/mobile`, synchronizing Pulse v10's native `phoneCallFlagPath` (`LIFEOS/RELAY/bridge/call-active`, 45-minute staleness guard) and muting `voice_text` TTS during active calls. If GSConnect is disabled or no devices are paired, `GET /v1/devices` fails safely with `available: false` or an empty `devices: []` list.
- **Verification helper (host session):**

  ```bash
  python3 -m mypai.desktop.gsconnect --check
  ```

  Exits `0` when `gsconnect@andyholmes.github.io` is enabled and `org.gnome.Shell.Extensions.GSConnect` is reachable on the host session bus (reporting paired/connected device counts and live D-Bus metadata). Through Principal Gateway, verify the proxied endpoint with:

  ```bash
  curl -sf -H "Authorization: Bearer $PRINCIPAL_GATEWAY_TOKEN" \
      http://127.0.0.1:22085/v1/devices | jq
  ```

---

## 3. Canonical Port Map (Unified Host + MyPAI Plane)

All local services use unprivileged ports in **`20000`–`29000`** (below Linux's `32768–60999` ephemeral socket range) plus Pulse on `31337` and PostgreSQL on `5432`. Host inference ports are defined declaratively in `local-inference.yml` and `config/inference/router.yml` (see [`docs/inference/index.md`](inference/index.md)); this table is the **complete unified map** including MyPAI's own control & workflow plane.

### MyPAI Control, Gateway & Workflow Plane (`mypai-{io,core,workflows}.target` + PostgreSQL)

| Port | Service | Status | Role |
| ---: | :--- | :--- | :--- |
| [`31337`](http://localhost:31337) | Pulse (`bun`, `mypai-pulse.service`, `mypai-core.slice`) | Active | Strictly hooks/observability HTTP server (`observability.ts`, VoiceServer, telemetry; job clocks retired to Dagu) |
| [`22085`](http://localhost:22085/health) | `mypai-gateway` (`mypai-gateway.service`, `mypai-io.slice`) | Active | Deterministic Principal I/O (GNOME Desktop + single-purpose GTK4 `mypai-attention` + native SNI tray + XDG `GlobalShortcuts` + `Ctrl+Alt+Space` dictation + Signal), 4-mode routing (`POST /{v1,ui}/presence/routing`), unified `DecisionEngine` (`decisions:` + `decision_audit`), bidirectional Dagu `HitlBridge` (`human.task`), desktop bridge client (`/v1/{mypai,proc,inference-host,devices}` + GSConnect Quick Actions + interactive `POST /ui/capture`), `InferenceEventBridge` (`:21080/v1/events` → `"inference"` SSE), unified Attention Queue (`GET /v1/attention`), zero-LLM read-only PIM split (`GET /ui/pim` vs non-PII `GET /v1/pim/summary`), `phone_call_hold`, Hybrid Work-Board (`privacy_scope` + `stage_routes` + `plan`/`artifacts`/`run`/`merge`/`diff.html` + 6-class error router + JIT dispatcher), authenticated `WS /ui/voice/realtime` proxy, unified turn telemetry (`principal_turn_telemetry` + `finished_agents` + cookie-only `/ui/sessions/live/*` & router drill-down), redesigned Svelte 5 SPA (`:22085/ui`, unified Inbox `#/attention`, `#/sessions`, 4-tab `HostDrawer`), `principal-chat` & `lifeos-ops` (`TN-` async turns, `0 MiB` when `idle`) |
| [`22080`](http://localhost:22080/dagu) | `Dagu` `v2.31.1` (`mypai-dagu.service`, `mypai-dagu-local.service`, `mypai-dagu-cron.service`, `mypai-workflows.slice`) | Active | Workflow engine (`experimental_connections: false`) with native `base_path: "/dagu"` (Web UI, REST `/dagu/api/v1`, built-in `/dagu/mcp`), 7 queues (`cron-local`, `intake-local`, `exec-local`, `plan-cloud`, `build-cloud`, `verify-cloud`, `ship-serial`) across 21 canonical DAGs (incl. `hitl-smoke` + 8 Work Board stage DAGs); proxied with gateway UI auth at `:22085/dagu/` |
| `5432` | PostgreSQL 18 (`pgvector` + `pgroonga`) | Active | `mypai_gateway` state (`001`–`016`: approvals, asks, informs, Attention Queue, dedup, hybrid RRF chat recall, UI sessions, unified turn telemetry incl. Phase 18 metadata columns, Hybrid Work-Board cards/evidence/events + reliability/HITL/merge columns, `workflow_failure_cooldowns`, `decision_audit`; `mood_reviews` dropped in `016`; isolated `mypai_gateway_test` via `make test-pg`) |

### Confined Local Inference & Integration Plane (`local-inference.yml`, `signal.yml`, `syncthing.yml`)

| Port | Service | Status | Role |
| ---: | :--- | :--- | :--- |
| [`21080`](http://localhost:21080) | `local-router` | Active | Confined OpenAI-compatible gateway + `/v1/events` SSE + non-polling Off/Manual `/ui` + DE/EN `/v1/audio/speech` (`wav`/`mp3`/`opus`) + `/v1/audio/dictations` cleanup + loopback `WS /v1/realtime` + FIM `/infill` & `/v1/completions` + per-request `tiny` `reasoning_budget` |
| [`20080`](http://localhost:20080) | `local-chat-strata` (`strata` `v0.2.36.1`) | Active | Chat & vision MoE (logical alias `chat`, Strata HIP, strict `concurrency=1`, S3 sleep `SIGUSR1`; used by `DecisionEngine` `review-judge` & `policy-judge` at `medium` reasoning) |
| [`20081`](http://localhost:20081) | `local-tiny` (`llama-server` `1.1.1-dev`) | Active | Logical alias `tiny` (`16K` ctx, `parallel=2`, `--jinja --reasoning-format deepseek --reasoning auto --reasoning-budget 0`, iGPU `Vulkan0` with ROCm/KFD hidden; `tiny`/`commit`/`widget`/`judge`, dictation cleanup, `chat.summary_model: tiny`, `intake-local`) |
| [`20082`](http://localhost:20082) | `local-embedding` (`llama-server`) | Active | Logical alias `embedding` (`Q8_0`, 8K ctx, `parallel=1`, iGPU `Vulkan0` with ROCm/KFD hidden) |
| [`20083`](http://localhost:20083) | `local-fim` (`llama-server`) | Active | Logical alias `fim` (fast iGPU FIM, 8K ctx, `parallel=2`, `kv-unified`, `f16` KV cache, iGPU `Vulkan0` with ROCm/KFD hidden; routed via `:21080` `fim` for Zed) |
| [`20086`](http://localhost:20086) | `local-rerank` (`llama-server`/TEI) | Disabled | `Qwen3-Reranker-0.6B` (`Vulkan0`, inactive by default) |
| [`20090`](http://localhost:20090) | `local-stt` (`sherpa-stt-ctl`) | Active | `sherpa-onnx` `parakeet-tdt-0.6b-v3-int8` (`CPU` `hardware: false`, `OMP_NUM_THREADS=6`, `OMP_WAIT_POLICY=PASSIVE`, `0 MiB` VRAM) |
| [`20095`](http://localhost:20095) | `local-tts` (`kokoro-ctl` / `kokoro-onnx`) | Active | Kokoro-82M (`CPU` `OMP_NUM_THREADS=8`, `OMP_WAIT_POLICY=PASSIVE`, 0 MiB VRAM; DE `df_victoria`, EN `af_heart`, auto DE/EN routing + `wav`/`mp3`/`opus` + native DE/EN briefings) |
| [`20100`](http://localhost:20100) | `local-image` (`sd-server`) | Disabled | `z_image_turbo-Q8_0` + `ae.safetensors` + `Qwen3-4B` (on-demand `vulkan0,te=cpu`) |
| `20887` / [`20888`](http://localhost:20888) | `signal-cli` (`mypai-signal-cli`, `signal.yml`) | Active | Pure Signal JSON-RPC + SSE daemon (`:20888` HTTP JSON-RPC/SSE, `mypai-io.slice`) |
| [`8384`](http://localhost:8384) / `22000` | Syncthing UI / Sync (`syncthing.service`, `syncthing.yml`) | Active | Peer-to-peer phone/host file sync (`:8384` Web UI, `22000` sync, `~/device/inbox` watched by `SyncthingInboxWatcher`, `mypai-io.slice`) |
| [`28888`](http://localhost:28888) / [`28889`](http://localhost:28889) | Hindsight / Worker | Inactive | Retired memory plane fallback |

*(Retired Gen-2 ports: `28080`/`28081` `aoe`, `28823`/`28824` `amux-server`, `9810` `cc-connect`.)*

---

## 4. VRAM & RAM Co-Running Allocation Map

Hardware: AMD Radeon RX 7900 XTX (**24,560 MiB / 24 GiB** dGPU VRAM, `gfx1100` / `hip0` / `vulkan1`) + integrated AMD Radeon Graphics (**8,192 MiB / 8 GiB** UMA iGPU VRAM + GTT shared RAM, `CEZANNE` / `vulkan0`) + **117.76 GiB** DDR4-2666 ECC host RAM.

| Service | Backend / Device | dGPU VRAM (`hip0`/`vulkan1`) | iGPU (`vulkan0`) | System RAM (RSS) |
| :--- | :--- | ---: | ---: | ---: |
| **Chat + Vision** (`local-chat-strata`, `:20080`) | `strata` `v0.2.36.1` (`qwen3.8-flash-next` Swift 1.5 `IQ3_S`) + `strata-vision-hip` (`BF16`) on `hip0` (`concurrency=1`, `k8v4` `--kv-grow`, 240K ctx) | ~23,978 MiB *(22,734 engine + 1,244 vision)* | 0 MiB | ~89.0 GiB *(42,000 MiB expert arena + `mlock`ed PLE + up to 16 GiB conv cache)* |
| **Tiny / Judge** (`local-tiny`, `:20081`) | `llama-server` `1.1.1-dev` (`Nanbeige4.3-3B-Q4_K_M`, 16K ctx, `parallel=2`, `--jinja --reasoning-format deepseek --reasoning auto --reasoning-budget 0`, `cache-type-k/v q4_0`) on `Vulkan0` (ROCm/KFD hidden) | 0 MiB | iGPU UMA | — |
| **Embedding** (`local-embedding`, `:20082`) | `llama-server` (`Qwen3-Embedding-0.6B-Q8_0`, 8K ctx, `parallel=1`, `cache-type-k/v q4_0`) on `Vulkan0` (ROCm/KFD hidden) | 0 MiB | ~2,010 MiB | ~37 MiB |
| **FIM Autocomplete** (`local-fim`, `:20083`) | `llama-server` (`Qwen2.5-Coder-1.5B-Q4_K_M`, 8K ctx, `parallel=2`, `cache-type-k/v f16`) on `Vulkan0` (ROCm/KFD hidden) | 0 MiB | ~1,475 MiB | — |
| **Speech-to-Text** (`local-stt`, `:20090`) | `sherpa-stt-ctl` (`parakeet-tdt-0.6b-v3-int8`) on CPU (`hardware: false`, `OMP_NUM_THREADS=6`) | 0 MiB | 0 MiB | ~350 MiB |
| **Text-to-Speech** (`local-tts`, `:20095`) | `kokoro-ctl` (`kokoro-onnx` 82M) on CPU (`0 MiB` VRAM, DE RTF 0.313 / EN RTF 0.320) | 0 MiB | 0 MiB | ~84 MiB |
| **Router** (`local-router`, `:21080`) | `uvicorn local-router:app` on CPU | 0 MiB | 0 MiB | ~39 MiB |
| **Desktop Compositor & GUI** | GNOME / Mutter Wayland + Xwayland + Electron on `vulkan0` | 0 MiB | ~1,120 MiB | — |
| **Rerank** (`local-rerank`, `:20086`, *Disabled*) | `Qwen3-Reranker-0.6B` (inactive by default) | 0 MiB *(~1.0–1.3 GiB if enabled)* | 0 MiB | 0 MiB |
| **Image** (`local-image`, `:20100`, *Disabled*) | `sd-server` (`z_image_turbo-Q8_0`, `vulkan0,te=cpu`, on-demand only) | 0 MiB | 0 MiB *(~6,368 MiB if enabled)* | 0 MiB *(~3,812 MiB if enabled)* |
| **Live Total (Active)** | Measured via `rocm-smi` / `sysfs` | **~24,116 MiB** *(23.55 GiB, 98%; ~444 MiB free, `--vram-reserve-mib 576`)* | **~3.8 GiB used** *(~3,937–3,970 MiB of 8,192 MiB UMA: compositor + active iGPU inference)* | **~89.2 GiB inference RSS** *(~113 GiB host used / ~4–4.6 GiB headroom + 24 GiB NVMe spill)* |

### Working Specification & Performance Envelope

Measured live via `python3 tools/benchmarks/bench_working_spec.py --mode live` (`2026-12-22`, loopback `:21080` → Strata `:20080` + iGPU `:20081–:20083` + CPU `:20095`, `64` max output tokens per scaling turn):

#### Context-Size Scaling & Cold vs. Hot-Turn Rate (`local-chat-strata` `:20080`)

| Tier | Profile | Cold Tokens | Cold TTFT (ms) | `pp` (tok/s) | Hot TTFT p50/p95 (ms) | Hot E2E (s) | `tg` (tok/s) | Hot Rate (turns/min) | Budget |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| `2k` | Light / Workflow | 2,243 | 2,517.7 | 890.9 | 464.4 / 483.7 | 1.12 | 96.1 | 53.6 | PASS |
| `8k` | Light / Workflow | 8,917 | 4,028.4 | 2,213.5 | 399.9 / 466.4 | 1.07 | 96.8 | 56.3 | PASS |
| `12k` | Typical Chat | 13,367 | 5,345.9 | 2,500.4 | 414.0 / 480.4 | 1.11 | 93.1 | 54.1 | PASS |
| `16k` | Typical Chat | 17,816 | 6,953.6 | 2,562.1 | 401.5 / 462.9 | 1.11 | 92.6 | 54.3 | PASS |
| `32k` | Interactive Coding | 35,614 | 13,575.7 | 2,623.4 | 447.5 / 492.5 | 1.13 | 92.2 | 53.0 | PASS |
| `48k` | Interactive Coding | 53,406 | 20,447.9 | 2,611.8 | 426.6 / 536.7 | 1.20 | 86.8 | 50.1 | OVER |
| `64k` | High-Fill / Pre-Compaction | 71,205 | 26,863.2 | 2,650.7 | 490.4 / 502.0 | 1.31 | 79.2 | 45.8 | OVER |

- **Empirical recommended context ceiling:** **`32k`** for interactive `<15 s` cold-prefill budgets (`cold_ttft_ms <= 15000`, `hot_ttft_p95 <= 3000`, `tg >= 10 tok/s`). Hot KV-cache reuse stays sub-500 ms TTFT (`45.8–56.3 turns/min`, `79.2–96.8 tok/s`) all the way through `64k` (`71k` tokens).

#### Representative MyPAI Workflow Profiles & Parallel Contention

| Workload / Concurrent Stream | Backend / Device | Runs | p50 (ms) | p95 (ms) | Sustained / Notes |
| :--- | :--- | ---: | ---: | ---: | :--- |
| `workflow_json_chat` | `chat` (dGPU `:20080`) | 3/3 | 1,580.2 | 2,746.9 | `30.0 runs/min` |
| `tiny_judge_haiku` | `tiny` (iGPU `:20081`) | 3/3 | 5,885.6 | 6,014.2 | `10.1 runs/min` |
| `fim_inline_edit` | `fim` (iGPU `:20083`) | 3/3 | 146.7 | 153.5 | `406.1 runs/min` |
| Parallel `dgpu_strata` | `hip0` (`:20080`) | 2/2 | 1,446.8 | 1,892.4 | `0.0 MiB` dGPU VRAM delta (`24,392.5 / 24,560.0 MiB`) |
| Parallel `igpu_tiny` | `Vulkan0` (`:20081`) | 4/4 | 2,413.5 | 4,104.5 | Concurrent with dGPU + iGPU + CPU |
| Parallel `igpu_embedding` | `Vulkan0` (`:20082`) | 4/4 | 232.3 | 258.1 | Concurrent with dGPU + iGPU + CPU |
| Parallel `igpu_fim` | `Vulkan0` (`:20083`) | 4/4 | 1,324.9 | 2,031.9 | Concurrent with dGPU + iGPU + CPU |
| Parallel `cpu_tts` | CPU (`:20095`) | 2/2 | 1,149.6 | 1,247.3 | iGPU UMA `6,745.4 / 8,192.0 MiB` (within budget) |

- **Strata queue envelope (`concurrency=1` vs. `2`):** `concurrency=1` achieves `538.1 ms` p50 / `610.1 ms` p95 (`110.4 runs/min`), while `concurrency=2` inflates p95 latency by **`1.52x`** (`+316.8 ms` queue wait), confirming `EVAL_CONCURRENCY=1`, Dagu `exec-local` `maxConcurrency=1`, and `task.maxConcurrency=2`.

---

## 5. Model & Voice Plumbing

- **Base `omp` role split (`tiny` vs. `smol`) & Gateway model routing:** Callers request capability-aligned **logical aliases** (`chat`, `tiny`, `embedding`, `fim`, `stt`, `tts`, `image`, `rerank`) — physical model names live only in `config/inference/{router.yml,strata.json}`, `local-inference.yml`, and response header `X-MyPAI-Resolved-Model`. `omp/agent/config.yml` routes `tiny`, `commit`, `widget`, and `judge` (plus Gateway `chat.summary_model: tiny` / `intake-local` privacy classification) to `llama.cpp/tiny` (`:20081` on iGPU `Vulkan0` with `--jinja --reasoning-format deepseek --reasoning auto --reasoning-budget 0`), offloading routine tasks without touching `concurrency=1` dGPU Strata (`:20080`), while keeping `smol` (`scout`, `patcher`, `librarian`) on `llama.cpp/chat:low` and `DecisionEngine` review/policy judgment (`review-judge`, `policy-judge`) strictly on `chat` (`medium` reasoning).
- **LifeOS config pin (arbitrary-CWD):** `omp/agent/lifeos-config.yml` (deployed to `$HOME/.omp/agent/lifeos-config.yml` alongside `WATCHDOG.{yml,md}` and passed by `bin/lifeos` via `--config ~/.omp/agent/lifeos-config.yml`) deep-merges over `~/.omp/agent/config.yml` from any caller `--cwd` or `$PWD`. It enables `advisor.enabled: true` + `skills.customDirectories: ["~/.omp/skills"]` and pins **all** `modelRoles` and `task.agentModelOverrides` (including `librarian`) plus retry fallback chains to local `llama.cpp/chat` / `llama.cpp/tiny`, guaranteeing zero `/USER` data or secret leakage to cloud models.
- **STT (live):** `stt.provider: local` → `:21080/v1/audio/transcriptions` → `:20090` (`sherpa-stt-ctl` `parakeet-tdt-0.6b-v3-int8` on CPU, `0 MiB` VRAM). Built-in `omp` STT forwards `model.headers` (`x-client-id`).
- **TTS (live):**

  - `tts` tool command → `modelRoles.speech: llama.cpp/kokoro` → `:21080/v1/audio/speech` → `:20095` (`kokoro-onnx` CPU, DE `df_victoria`, EN `af_heart`, DE WER 0.050; `router.py` supports `wav`/`mp3`/`opus` pipe-only transcoding and automatic DE/EN voice routing).
  - `say` builtin v2 (`omp >= 19.0.0`) resolves the `speech` role chain (with bundled Phonon 31M as fallback), though `say -v` is not plumbed for `openai-speech` — use the `tts` tool command when selecting German voices.
  - `LIFEOS/PULSE/VoiceServer/voice.ts` (overlay) routes local speech via `:21080` (with `X-Client-Id: pulse`) and plays via `pw-play → paplay → ffplay` (`VoiceCompletion.hook.ts` reads the bridge transcript mirror; `OMP_VOICE=0` disables it per launch, and `OMP_EPHEMERAL=1` automatically silences unattended ephemeral/Dagu/Pulse runs).

---

## 6. Scheduling: Dagu (`:22080`) & Pulse Retirement

Scheduled LifeOS clocks, maintenance pipelines, and Work Board stage DAGs run in **Dagu `v2.31.1` (`:22080`)** (`workflows/dagu/dags/`, 7 queues dispatched via `worker_selector` to `mypai-dagu-local` `tier=exec`, `mypai-dagu-cron` `tier=cron`, or `mypai-dagu`), while **Pulse (`:31337`)** serves strictly as the hooks/observability HTTP server (`observability.ts`, VoiceServer, telemetry APIs).

### Retired Background Poll & Pager Loops

- **`workflows-dispatcher` & `lifeos-workflows-tick`:** Retired in Phase 5 M3 (`bin/lifeos-workflows-tick.ts` removed); Dagu evaluates cron schedules and run history natively.
- **Per-minute `statusline-refresh`:** Retired; the compiled Rust `statusline-fast` binary (`LIFEOS/STATUSLINE/fast/`) is built and `.proven` for low-overhead statusline rendering.
- **Linux `SchedulerWatch` / `CloudPager` pagers:** Retired in `LIFEOS/PULSE/pulse.ts` on Linux (macOS `launchd` freeze/cloud pagers run only on `darwin` or when `LIFEOS_PULSE_PAGER=1` is explicitly set).

The canonical 21-DAG roster (13 scheduled/on-demand/HITL DAGs incl. `hitl-smoke` + 8 Work Board stage DAGs orchestrated by `BoardDispatcher` + `BoardService`) and workflow helpers (`omp-call --workflow`, `agy-call --probe|--workflow`, `llm-call`, `local-media`, `local-pim recap`, `principal-{inform,approval,ask} --from-dagu`, `codex-shim`, `board-stage`, `render-diff-html`, `lifeos-signal-harvest`) are documented in [Services — Dagu Worker Routing & DAGs](services.md#dagu-v2311-worker-routing-7-queue-topology-23-canonical-dags). *(Phase 18 retired `morning-review.yaml`, `evening-review.yaml`, and `bin/principal-mood`.)*

---

## 7. Doctor Declines & LifeOS Capability Status

Declined in `USER/MEMORY/STATE/capabilities.json` (gitignored, disk-local):

- `cloudflare` (no `CLOUDFLARE_API_TOKEN`), `fabric` (`-y` fixCmd is macOS-only; patterns run natively via bun), `interceptor` (macOS `.pkg` only; replaced by `omp` internal `browser` + Chrome native messaging host).
- **Local `codex` capability (`codex-shim`):** `codex` is backed 100% locally on-host by `bin/codex-shim` (`~/.local/bin/codex`) and synthetic `~/.codex/auth.json` (`0600`), mapping LifeOS `codex exec` calls (`REVIEW/Review.ts` `weekly-review` / `monthly-review`) onto isolated fail-local `omp -p` (`$LIFEOS_TOOLS_MODEL_NAME`, `MYPAI_ROUTER_CLIENT_ID=lifeos`) with zero OpenAI login or cloud egress.
- Active subsystems: Pulse, Conduit, Vigil (records only, `VIGIL_SEND=off`), Observability, Hooks (`OmpHooksBridge`), Memory (Mnemopi), Router (`:21080`), Algorithm/ISA/Assay, Skills, Config/Sessions.
- Inactive/macOS-only: `pulse-menubar`, iMessage/Tex, HealthKit, Conduit `appFocus` (requires X11/Wayland socket pass-through), Bunker monitor (maintainer-private; `DeployRegistrationGate` ported).
