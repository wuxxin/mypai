# MyPAI Architecture — Unified Sandbox, Control Plane, Principal Gateway & Workflow Engine

Authoritative architecture reference for **MyPAI** on bare-metal Linux (Manjaro/Arch x86_64, AMD RX 7900 XTX 24 GiB dGPU + Radeon iGPU, 117 GiB RAM with ~4.4 GiB free headroom alongside Strata `qwen3.8-flash-next`).

---

## 1. Architectural Pillars & Design Constraints

1. **RAM Budget (~170–220 MiB total for new plane):** Strata holds `qwen3.8-flash-next` MoE weights in RAM/page cache. Every new daemon must be slim (Go/Rust/minimal Node/Python, zero Docker, zero JVM, zero duplicate databases).
2. **Existing Host Dependencies (Already Running):**
   - `local-router` (`:21080`) → Strata `:20080` (**strict `concurrency = 1`**), Embeddings `:20082`, STT `:20090`, TTS `:20095`, ImageGen `:20100`
   - **PostgreSQL (`:5432`)** with `pgvector` + `pgroonga` (already provisioned; reused for principal gateway state, audit logs, and hybrid RRF recall)
   - **`signal-cli`** (`:20887` TCP / `:20888` HTTP SSE & JSON-RPC / `:20889` Go REST API)
   - **Syncthing** (`:8384` / `:22000`) — syncs principal phone folders (future additional principal I/O channel)
   - **LifeOS Pulse** (`:31337`)
3. **Unified Sandbox (`mypai`, Phase 0):** All three interactive harnesses — **`omp` (19.4.3)**, **`agy` (1.5.13)**, and **`antigravity` (GUI/Electron)** — share a single unified `sandbox-ctl` sandbox (`mypai`, `~/.local/sandbox/mypai`) configured declaratively via `mypai.yml`, with KeePassXC in-memory secret injection (`kpxc-secret`) and an optional host-side `isolated_helper` (auto-started with the main service) for host-only capabilities (e.g., AFK/idle state over a narrow Unix socket).
4. **Cross-Session Visibility (`omp` Mesh + `harness-mcp` — Paseo Dropped):**
   - `omp 19.4.3`'s per-user daemon socket lives in `~/.omp/run/daemon` (shared across sandboxes); exposes `agent://peers?json` (`#21567`) for structured peer discovery.
   - `omp` joins `agent://peers` / `agent://<pid>` in **interactive** and **`--mode rpc`** modes (not `--mode acp` or `-p`), supports caller-chosen `--session-id` / RPC `open_session(sessionId)` (`19.4.2`), and merges lagged RPC streaming deltas (`#16139`).
   - **`harness-mcp`** (Arch Python 3.14 stdio MCP, ~20 MiB, replacing Paseo's ~350–525 MiB Node tree) gives both `omp` and `agy` live visibility across **all** running sessions (`lifeos-omp`, `omp` daemon, Antigravity GUI `ConversationService`, Pulse) plus direct `omp` ↔ `agy` delegation with a switchable `allow_lifeos_delegate` privacy boundary.
5. **Privacy Firewall:** `~/agent-private/lifeos/USER` and `MEMORY` stay local (`qwen3.8-flash-next` via `:21080`). Cloud `agy` sessions receive only explicitly permitted/sanitized project specs via `lifeos-mcp --scope=sanitized`.
6. **Python App Governance Rule:** Before implementing any Python component (`sandbox-ctl`, `mypai-principal-gateway`, MCP servers, `isolated_helper`), confirm architecture and libraries with the principal and check whether dependencies are available in **Arch official repos / AUR** vs. requiring a `uv` venv.

---

## 2. System Topology

```mermaid
flowchart TB
    User["Principal (Browser / Terminal / Antigravity GUI / Signal Phone / Syncthing)"]

    subgraph Sandbox["Phase 0: Unified mypai Sandbox (sandbox-ctl Python + mypai.yml)"]
        OMP["omp 19.4.3 (--mode rpc / TUI)\nLifeOS + OmpHooksBridge + agent://peers"]
        AGY["agy 1.5.13 (CLI / ACP)\nAntigravity Abo (ToS-Clean)"]
        AGYGUI["antigravity (GUI / Electron)\nShared sandbox + GUI capabilities"]
        Pulse["LifeOS Pulse (:31337, mypai.service)"]
    end

    subgraph Helper["Host Companion (Auto-Started with Main Service)"]
        IsoHelper["mypai-helper.service (isolated_helper)\nHost-side AFK/Idle Monitor -> narrow Unix socket"]
    end

    subgraph Phase1["Phase 1: Shared Capability Spine & Paseo Cockpit"]
        Paseo["Paseo Daemon (Web-only, ~120 MiB)\nWeb/Mobile Cockpit + paseo run + MCP"]
        MediaMCP["local-media-mcp\nSTT :20090 | TTS :20095 | Embed :20082 | Img :20100"]
        LifeOSMCP["lifeos-mcp (Privacy Firewall)\n--scope=local -> omp (full USER/MEMORY)\n--scope=sanitized -> agy (project specs only)"]
    end

    subgraph Phase2["Phase 2: Deterministic Principal Gateway (~15 MiB, 0 LLM)"]
        PGW["mypai-principal-gateway (:22085)\nNotifications | Approvals | Files/Attachments | Voice STT | Chat\nChannels: Signal (:20888/:20889) + Future Syncthing Folders"]
    end

    subgraph Phase3["Phase 3: Slim Workflow Engine (~30 MiB)"]
        Dagu["Dagu (:22080, Go Single Binary)\nYAML DAGs + Web UI + Built-in MCP + Human Gates"]
    end

    subgraph HostInfra["Existing Host Infrastructure"]
        PG["PostgreSQL (:5432)\npgvector + pgroonga + LISTEN/NOTIFY"]
        Signal["signal-cli (:20888 SSE / :20889 Go REST)\n+ Shared Attachment Mount"]
        Syncthing["Syncthing (:8384 / :22000)\nPrincipal Phone Folder Sync"]
        KPXC["KeePassXC BrowserServer Socket\n(kpxc-secret in-memory injection)"]
        Router["local-router (:21080)\nStrata :20080 (concurrency=1) + Media"]
    end

    User <--> Paseo
    User --> Dagu
    User <--> Signal
    User <--> Syncthing
    User --> AGYGUI

    IsoHelper -- "Narrow Unix socket" --> Sandbox
    KPXC -- "In-memory env at launch" --> Sandbox

    Signal <--> PGW
    Syncthing <-. "Future folder I/O" .-> PGW
    PGW <--> PG
    PGW --> Router
    PGW <--> Dagu
    PGW <--> Paseo

    Dagu -- "paseo run (live in cockpit)" --> Paseo
    Dagu --> Router
    Paseo -- "omp --mode rpc (agent://peers)" --> OMP
    Paseo -- "paseo-agy-acp" --> AGY

    OMP <--> MediaMCP
    OMP <-- "--scope=local" --> LifeOSMCP
    OMP <--> Dagu
    OMP <--> PGW
    AGY <--> MediaMCP
    AGY <-- "--scope=sanitized" --> LifeOSMCP
    AGY <--> Dagu

    MediaMCP --> Router
    LifeOSMCP --> Pulse
    LifeOSMCP --> PG
```

---

## 3. Phase 0 — Unified `sandbox-ctl` (Python + YAML) & `mypai` Harness

Replaces the 2,457-line Bash `submodules/agents-shared/scripts/sandbox-ctl` and the legacy `antigravity-launcher.sh` wrapper with a typed **Python 3** `sandbox-ctl` reading YAML (`~/.config/systemd/user/<name>.yml`, canonical source `./mypai.yml`).

### 3.1 Complete Positive-Capability YAML Schema (`mypai.yml`)
- **No inverted `disable_*` flags:** Uses positive `capabilities:` booleans (`true` = enabled, `false` = isolated).
- **Uniform extendable keys across every scope:** `capabilities`, `mounts`, `env`, and `secrets` use identical names in `general`, `service`, `isolated_helper`, and `binaries[*]` (no `additional_*` prefixes).
- **Merge & Precedence Rules (`defaults → general → (service | binary) → CLI flags`):**
  - **`capabilities`**: dict merge (more-specific key wins).
  - **`mounts.{private,sandbox,extra}`**: **additive list merge** with deduplication (child entries extend `general`; prefix with `-` or set `reset: true` only if you explicitly want to clear inherited entries).
  - **`env` & `secrets`**: dict merge (more-specific key wins; setting a key to empty/null — e.g. `X:` — **deletes/unsets** any value inherited from `general` and prevents it from being exported to that scope).
  - **`isolated_helper`**: runs *unsandboxed* on the host (`<name>-helper.service`), auto-starts with `<name>.service` (`Wants=`/`After=`/`PartOf=`), and uses the same `mounts`/`env`/`secrets` keys plus `expose_sockets` to project narrow Unix sockets into the sandbox.

```yaml
schema_version: 1
name: mypai                     # Sandbox name: ~/.local/sandbox/mypai, mypai.service, mypai-helper.service
engine: auto                    # auto | systemd | bwrap
private_basepath: ~/agent-private
init_default_project: true
install_source: .               # Auto-updated by `sandbox-ctl install --new-config-from <path>`

# 1. General sandbox defaults (inherited & extended by service, binaries, and CLI sessions)
general:
  capabilities:
    xdg_runtime: true           # Expose private tmpfs /run/user/<uid> with selected sockets
    ssh_auth: false             # Forward host SSH_AUTH_SOCK
    wayland: false              # Forward Wayland display socket
    x11: false                  # Forward X11 / Xwayland display & XAUTHORITY
    audio: true                 # Forward PipeWire / PulseAudio sockets
    dbus: false                 # Forward session D-Bus socket
    systemd: false              # Forward systemd --user socket (requires dbus: true)
    hardware: true              # GPU/DRI devices (false => PrivateDevices=yes)
    ipc_share: false            # Share host IPC namespace (false => PrivateIPC=yes)
    pid_share: true             # Share PID namespace (true prevents omp agent://peers PID collisions)
    keepassxc_browser_socket: false # Forward KeePassXC BrowserServer socket into sandbox
    user_podman: true           # Forward rootless Podman socket + containers.conf
    kvm: false                  # Bind /dev/kvm if readable/writable
  mounts:
    private:                    # Subdirs under private_basepath (mounted 1:1)
      - lifeos
    sandbox:                    # Subdirs under ~/.local/sandbox/ (cross-sandbox mounts)
      - deep-research/.cache/deep-research-profiles
      - deep-research/.config/deep-research-profiles
    extra:                      # "host:sandbox[:ro|rw]" or { src, dst, ro: false }
      - ~/agent-shared:agent-shared
      - /data/download:download
      - ~/public:public
  env:
    OPENAI_BASE_URL: http://localhost:21080/v1
    LLAMA_CPP_BASE_URL: http://localhost:21080/v1
    OMP_PYTHON_VENV: $HOME/.omp/python-env
    SHELL: /usr/bin/bash
    PI_AGY_PATH: /usr/bin/agy
    LIFEOS_DIR: $HOME/.claude/LIFEOS
    LIFEOS_CWD: $HOME/agent-private/lifeos
    LIFEOS_CONFIG_DIR: $HOME/agent-private/lifeos
    LIFEOS_EVIDENCE_ROOTS: $HOME/agent-shared/code:$HOME/agent-shared/health:$HOME/agent-shared/research
    LIFEOS_TOOLS_MODEL_NAME: llama.cpp/qwen3.8-flash-next
    LIFEOS_TOOLS_MODEL_EFFORT: medium
  # Global KeePassXC -> env secrets (resolved in-memory via kpxc-secret; never written to disk)
  # Entry attributes in KeePassXC use the "KPH: <FIELD>" convention; referenced via ":<FIELD>".
  # Supported URIs: "kpxc://[Group/]Target[:FIELD]" | "env://VAR" | "cmd://..."
  secrets:
    GH_TOKEN: "kpxc://browser/important/github.com:GH_PUBLIC_READONLY"
    HF_TOKEN: "kpxc://browser/huggingface.co:HF_TOKEN_READONLY"

# 2. Sandboxed lifecycle hooks (executed inside the sandbox on install / uninstall)
hooks:
  run_uninstall_before_install: true
  uninstall:
    - 'rm -f "$HOME/.local/bin/"{arbor,coordinator,executor,openadapt,review-research,run-research,membank-ctl,claude,ephemeral-omp,lifeos,ephemeral-lifeos,lifeos-workflows-tick}'
    - 'rm -rf "$OMP_PYTHON_VENV"'
  install:
    - 'mkdir -p "$HOME/.local/bin" "$HOME/.omp/agent"'
    - '[ ! -L "$HOME/.claude" ] && [ ! -e "$HOME/.claude" ] && ln -sfn .omp "$HOME/.claude" || true'
    - 'for f in config.yml keybindings.yml mcp.json models.yml lsp.json LIFEOS_OMP_APPEND_SYSTEM.md; do src="${LAUNCHER_INSTALL_SOURCE:-.}/omp/agent/$f"; dst="$HOME/.omp/agent/$f"; if [ -f "$src" ]; then [ -f "$dst" ] && mv -f "$dst" "$dst.bak"; cp -f "$src" "$dst"; fi; done'
    - 'for d in agents commands extensions prompts skills rules plugins; do src="${LAUNCHER_INSTALL_SOURCE:-.}/omp/agent/$d"; dst="$HOME/.omp/agent/$d"; if [ -d "$src" ]; then mkdir -p "$dst"; cp -rf "$src/." "$dst/"; fi; done'
    - '[ -f "$HOME/.omp/agent/agents/orchestrator.md" ] && ln -sfn agents/orchestrator.md "$HOME/.omp/agent/APPEND_SYSTEM.md" || true'
    - 'uv venv --no-managed-python --system-site-packages "$OMP_PYTHON_VENV"'
    - 'uv pip install --python "$OMP_PYTHON_VENV/bin/python" /usr/share/oh-my-pi/python/omp-rpc/dist/*.whl 2>/dev/null || true'
    - 'cp -f "${LAUNCHER_INSTALL_SOURCE:-.}/bin/claude-shim.py" "$HOME/.local/bin/claude" && chmod +x "$HOME/.local/bin/claude"'
    - 'for s in lifeos ephemeral-omp ephemeral-lifeos; do cp -f "${LAUNCHER_INSTALL_SOURCE:-.}/bin/$s" "$HOME/.local/bin/$s" && chmod +x "$HOME/.local/bin/$s"; done'
    - 'cp -f "${LAUNCHER_INSTALL_SOURCE:-.}/bin/lifeos-workflows-tick.ts" "$HOME/.local/bin/lifeos-workflows-tick" && chmod +x "$HOME/.local/bin/lifeos-workflows-tick"'
    - 'if [ -f "$HOME/.claude/package.json" ]; then cd "$HOME/.claude" && bun install; fi'

# 3. Main sandboxed systemd user service (<name>.service; extends general with uniform keys)
service:
  enabled: true
  cmd: /usr/bin/bun
  args: ["run", "--cwd", "$LIFEOS_DIR/PULSE", "pulse.ts"]
  workdir: $LIFEOS_CWD          # Optional; defaults to <private_basepath>/<name>
  capabilities: {}              # Overrides general.capabilities for the static service
  mounts: {}                    # Extends general.mounts
  env: {}                       # Extends/overrides general.env (`KEY:` with empty/null value unsets inherited KEY)
  secrets:                      # Extends/overrides general.secrets (`KEY:` unsets inherited secret)
    PRINCIPAL_GATEWAY_TOKEN: "kpxc://Automation/mypai:PRINCIPAL_GATEWAY_TOKEN"
  sidecars: []
  # Example sidecar entry:
  # - name: metrics-exporter
  #   cmd: /usr/bin/metrics-exporter
  #   args: ["--port", "22099"]
  #   env:
  #     LOG_LEVEL: info
  #     GH_TOKEN:                 # Empty/null deletes inherited GH_TOKEN from this sidecar
  #   secrets: {}

# 4. Optional unsandboxed host companion unit (<name>-helper.service)
# Auto-starts with main service (Wants=/After=/PartOf=mypai.service) when enabled.
isolated_helper:
  enabled: true
  cmd: /usr/bin/python3
  args: ["$LAUNCHER_INSTALL_SOURCE/bin/mypai-host-helper.py"]
  # Narrow host sockets/dirs bind-mounted into the sandbox (e.g. host AFK/idle state)
  expose_sockets:
    - src: $XDG_RUNTIME_DIR/mypai-helper/helper.sock
      dst: $XDG_RUNTIME_DIR/mypai-helper/helper.sock
      ro: false
  mounts: {}
  env: {}
  secrets: {}

# 5. Replaced binaries (symlinks created in ~/.local/bin/<name> -> sandbox-ctl)
# Each entry extends general using the exact same keys: capabilities, mounts, env, secrets.
binaries:
  - name: omp
    real_binary: /usr/bin/omp
    default_args: []
  - name: agy
    real_binary: /usr/bin/agy
    default_args: []
  - name: antigravity
    real_binary: /opt/Antigravity/antigravity
    default_args: ["--no-sandbox", "--disable-chromium-sandbox"]
    capabilities:
      wayland: true
      x11: true
      audio: true
      hardware: true
      ipc_share: true
      dbus: true
    mounts: {}
    env: {}
    secrets: {}

# 6. Multiple desktop GUI entries (~/.local/share/applications/<id>.desktop)
gui_entries:
  - id: mypai-antigravity
    name: "Antigravity (mypai)"
    comment: "Sandboxed Antigravity IDE"
    exec: "~/.local/bin/antigravity %F"
    try_exec: "~/.local/bin/antigravity"
    icon: antigravity
    categories: "Development;IDE;"
    terminal: false
    startup_notify: true
  - id: mypai-antigravity-hotshell
    name: "Antigravity HotShell (mypai 🟣🎨)"
    comment: "Elevated GUI HotShell inside mypai sandbox"
    exec: "~/.local/bin/sandbox-ctl hotshell --gui mypai"
    icon: utilities-terminal
    categories: "Development;System;"
    terminal: true
  - id: mypai-antigravity-url-handler
    name: "Antigravity URL Handler (mypai)"
    exec: "~/.local/bin/antigravity --open-url %U"
    mime_types: ["x-scheme-handler/antigravity"]
    no_display: true
```

### 3.2 CLI Extensions
- **Ad-hoc mounts** on `exec`, `run`, `shell`, `hotshell`, `guishell`:
  ```bash
  sandbox-ctl run mypai --mount /data/tmp/sample:sample:ro -- python3 analyze.py
  sandbox-ctl hotshell --gui --mount ~/Documents/tax:tax:ro mypai
  ```
- **Ad-hoc KeePassXC secrets** on `exec`, `run`, `shell`, `hotshell`, `guishell`:
  ```bash
  sandbox-ctl shell mypai --secret "HF_TOKEN=kpxc://browser/huggingface.co:HF_TOKEN_READWRITE"
  sandbox-ctl exec omp --secret "GH_TOKEN=kpxc://browser/important/github.com:GH_PUBLIC_READONLY"
  ```
  - Secrets are resolved in-memory via `kpxc-secret` before launching the transient unit / `bwrap` and injected via `systemd-run --setenv` / `bwrap --setenv` — never written to unit files or `.env` on disk.
  - For static `service` / `isolated_helper` units: `ExecStart` wraps with `kpxc-secret run --secret ... -- <cmd>` so secrets never sit on disk in `~/.config/systemd/user/*.service`.

### 3.3 Audit of `system sandbox-sudo.rules` & `--sudo`
- **Current mechanism (`cmd_sudo()`):** `$HOME/.local/bin/{sudo,pkexec}` inside the sandbox symlink to `sandbox-ctl`, fail closed unless `hotshell --sudo` sets `SANDBOX_SUDO_ENABLED="true"`, and invoke host PID 1 via `systemd-run --unit="sandbox-sudo-<ns>.service" --slice="sandbox-sudo.slice"` over `/run/dbus/system_bus_socket`.
- **Security bug in `40-sandbox-sudo.rules` (`sandbox-ctl:1965`):** Currently arms `sandbox_sudo_cache[sessionKey] = now + 300000` *before* returning `AUTH_ADMIN_KEEP`, allowing a post-Cancel second call within 5 minutes to bypass auth.
- **Phase 0 decision:** Remove the broken pre-armed JS timer. Default `hotshell --sudo` to clean per-command `AUTH_ADMIN` (or verified caching via `isolated_helper` only after exit-0 authentication).

---

## 4. Phase 1 — Shared Capability Spine & `harness-mcp`

Three local Arch-Python stdio MCP servers connect `omp`, `agy`, `LifeOS`, and `Dagu` over stdin/stdout pipes (zero new venvs, zero Node daemons, zero extra ports):

1. **`local-media-mcp`** (`src/mypai/mcp/local_media.py`, `bin/local-media-mcp`) — wraps `local-router` (`:21080`):
   - Tools: `list_media_models`, `transcribe_audio` (Whisper `:20090`), `speak_text` (Kokoro `:20095`), `embed_text` (`qwen3-embedding` `:20082`), `generate_image` (`z-image-turbo` `:20100`).
2. **`lifeos-mcp`** (`src/mypai/mcp/lifeos.py`, `bin/lifeos-mcp`) — Privacy Firewall:
   - `--scope=sanitized` (registered in `agy`): `lifeos_policy`, `list_allowed_files`, `read_allowed_file`, `search_allowed_files`, `pulse_health`. Default allowlist: `~/agent-shared` + sandbox shadow dotfiles (`~/.omp`, `~/.gemini`, `~/.ssh`, `~/.gnupg`); hard-blocks `~/agent-private`, `~/.config/sandbox-ctl`, `USER/`, `MEMORY/`, `TELOS.md`, secret/key files, and Postgres. Optional `--restrict-self-modify` (or `LIFEOS_RESTRICT_SELF_MODIFY=1`) also blocks `~/.omp`, `~/.claude`, and `~/.gemini`.
   - `--scope=local` (registered in `omp` & `ephemeral-lifeos`): adds `read_telos`, `read_lifeos_file`, `search_lifeos_memory`, `pulse_status` (`/healthz` + `/api/menubar`), and read-only `query_postgres` (`:5432`).
3. **`harness-mcp`** (`src/mypai/mcp/harness.py`, `bin/harness-mcp`) — Cross-Harness Visibility & Delegation (Replaces Paseo):
   - Tools: `harness_policy`, `list_active_harnesses` (scans `/proc` + `omp ps --json` over `daemon.sock` + Pulse `:31337/healthz` + Antigravity `ConversationService`), `run_omp` (`omp -p --mode=json --session-id=...`), `run_agy` (`/usr/bin/agy -p --output-format stream-json`), `antigravity_conversations`.
   - Switchable privacy boundary: in `--scope=sanitized`, `run_omp` allows `~/agent-shared` and blocks `~/agent-private` unless `--allow-lifeos-delegate` / `HARNESS_ALLOW_LIFEOS_DELEGATE=1` / `~/.config/mypai/harness-mcp.yml` is enabled. Excluded from headless/ephemeral runners (`ephemeral-omp`, `ephemeral-lifeos`, `claude-shim.py`, and delegated `run_omp` children).

---

## 5. Phase 2 — Airtight `mypai-principal-gateway` Specification (`127.0.0.1:22085`)

The **Principal Gateway** is the single deterministic I/O router between the principal (human) and the `mypai` system — serving **notifications, approvals, file/attachment inbound & outbound, and LifeOS chat** across Signal now and extensible to **Syncthing** principal phone folders later.

### 5.1 Transport, Shared Attachment Path, Auth & Delivery Guarantees
- **Bind & Auth:** `127.0.0.1:22085` only; `Authorization: Bearer $PRINCIPAL_GATEWAY_TOKEN` (injected via `kpxc-secret`).
- **Hard Sender Allowlist:** Accept only `SIGNAL_OWNER_UUID`. Silently drop unknown senders, all group messages, typing/receipt/story envelopes, and gateway self-echoes.
- **Shared Attachment Mount (`signal-cli` ↔ `mypai-principal-gateway` ↔ `mypai`):**
  - Because `signal-cli` / `signal-cli-rest-api` run in their own sandbox (`~/.local/sandbox/signal-cli`), configure an explicit shared bind mount (e.g., `~/agent-shared/inbox/signal`) readable by `mypai-principal-gateway` and `mypai` (`omp`/`agy`), and consider migrating `signal-ctl` and `syncthing` into standard `sandbox-ctl` YAML configs (or `isolated_helper`) so shared mounts are declared uniformly.
- **Inbound (`:20888` SSE):** Single persistent connection to `GET http://127.0.0.1:20888/api/v1/events`, jittered exponential reconnect (`1s → 30s`), deduplicated in Postgres on `(channel, sender_id, envelope_ts, event_kind)`.
- **Outbound (`:20889` Go REST):** Serialized queue (`concurrency = 1`, 250 ms pacing), auto-chunking > 3,500 chars on paragraph/code-fence boundaries (`[1/2]`), `Idempotency-Key` dedup (10 min), 3× retry (`1s, 3s, 9s`).

### 5.2 Inbound Event Priority Ladder (Deterministic, 0 LLM in Steps 1–5)

| Priority | Event | Delay | Behavior |
| :---: | :--- | :---: | :--- |
| **1** | **Emoji Reaction** (`👍`/`👎`/`✅`/`❌`) on pending approval `sent_ts` | **0 ms** | Atomically resolve approval in Postgres. Never wakes LifeOS. |
| **2** | **Swipe-Reply (Quote)** on pending approval `sent_ts` starting with `y/yes/ja/ok/approve` or `n/no/nein/deny` | **0 ms** | Atomically resolve approval; trailing text saved as `note`. |
| **3** | **Slash Command** (`/approve`, `/deny`, `/status`, `/workflow` [alias `/run`], `/abort`, `/stop`, `/close`, `/new`, `/queue`) | **0 ms** | Deterministic handler (0 LLM). `/abort` cancels active `omp` RPC turn immediately; `/workflow <name>` triggers `Dagu`; `/queue <msg>` explicitly queues a `follow_up` instead of steering. |
| **4** | **Bare Single-Approval Shortcut** *(optional, `risk='normal'` only)*: bare `y|yes|ja|n|no|nein` when `count(pending)==1` and `age < 5m` | **0 ms** | Resolve + send confirmation. If `>1` pending or `risk='high'`, refuse to guess and prompt for reaction/swipe-reply/ID. |
| **5** | **Voice Note (`audio/*`)** | **0 ms** | React `🎙️` → download → `POST :21080/v1/audio/transcriptions` (60 s timeout) → prefix `[Dictated via Signal voice note (MM:SS, Whisper transcript)]\n` → re-enter router. On Whisper error, save file and reply with error. |
| **6** | **Non-Voice Attachment-Only** (no caption) | **5 s grace** | Stage to `~/agent-shared/inbox/signal/<ts>_<name>` (max 50 MiB, 15 min TTL). If text/voice arrives within 5 s, bundle together. Else: if `ACTIVE` + `image/*`, forward to `omp` vision; if `IDLE` or non-image (PDF/CSV/doc), reply `📎 Saved <name>. Reply with instructions.` (0 LLM). |
| **7** | **Normal Chat / Quote of LifeOS Seed** | **2.5 s coalesce** | Sliding 2.5 s buffer (**8 s hard cap**) merges multi-bubble mobile messages + any staged `principal_pending_attachments` into one Strata turn. |

### 5.3 Late Attachments & In-Flight Messages (While LifeOS Is Generating)
- Approvals / reactions / `/status` / `/workflow` execute immediately in parallel (never wait on Strata).
- `/abort` / `/stop` sends RPC `abort` to `omp --mode rpc` immediately.
- **Default (`steer`):** Any new chat bubble, voice note, or late-arriving attachment (> 5 s after text) reacts `👀`, stages any file to `~/agent-shared/inbox/signal/`, and sends RPC **`steer`** immediately so LifeOS redirects mid-turn without making the principal wait for a long Strata generation to finish (never spawns a second `omp` or double-hits Strata `:20080`).
- **Opt-in (`/queue <msg>`):** Explicitly sends RPC `follow_up` if the principal wants the current turn to finish first.

### 5.4 Approval State Machine
- **Atomic SQL guard:** `UPDATE principal_approvals SET status=$2, note=$3, resolved_by=$4, resolved_at=now() WHERE id=$1 AND status='pending' AND expires_at > now() RETURNING *;` — prevents double-callbacks.
- **Modes:** `async` (`POST callback_url` with 3× backoff) and `wait` (long-poll unblocked via Postgres `LISTEN principal_approval_resolved`, fail-closed on TTL).
- **TTL Reaper (every 10 s):** Expires overdue `pending` rows, unblocks waiters, notifies principal `"⏱️ Expired [AP-XX]"`.
- **Questions on a pending approval:** Swipe-replying with a question (not `y/n/approve/deny`) keeps `[AP-XX]` pending and forwards the question to LifeOS Chat with `[AP-XX]`'s summary injected.
- **Bidirectional Terminal ↔ Signal Approvals (`omp >= 19.4.3`, `#21356`):** Extensions can answer tool approvals programmatically on the user's behalf (first answer wins and closes the terminal dialog with a notice), enabling `OmpHooksBridge.ts` to mirror interactive `tool_approval_requested` prompts to `:22085/v1/approvals` without blocking keyboard resolution.

### 5.5 PostgreSQL (`:5432`) Schema (`mypai_gateway`)
- `principal_inbound_dedup (channel, sender_id, envelope_ts, event_kind)` — PK dedup for SSE reconnects & future Syncthing file events.
- `principal_approvals` — `id`, `idempotency_key`, `channel`, `source`, `risk`, `title`, `summary`, `action_hash`, `sent_ts`, `mode`, `callback_url`, `status`, `note`, `resolved_by`, `expires_at`, `resolved_at`.
- `principal_conversation_seeds` — `sent_ts`, `channel`, `source`, `topic`, `message`, `context_ref (jsonb)`, `expires_at`, `consumed_at`.
- `principal_pending_attachments` — `channel`, `envelope_ts`, `file_path`, `mime_type`, `size_bytes`, `expires_at`, `consumed_at`.
- `principal_chat_turns` & `principal_chat_summaries` — indexed with **`pgroonga`** (German + English compound-word full-text) and **`pgvector` HNSW** (`vector(1024)` from `:20082`) for single-query hybrid RRF recall.

### 5.6 HTTP API (`http://127.0.0.1:22085`)
- `POST /v1/notify` — one-way push (Vigil, Pulse, Dagu, `omp`; text + optional file attachments)
- `POST /v1/approvals` | `GET /v1/approvals` | `POST /v1/approvals/{id}/resolve` | `DELETE /v1/approvals/{id}`
- `POST /v1/conversations/start` — proactive LifeOS opener (0 `omp` RAM until principal replies)
- `GET /v1/chat/status` | `POST /v1/chat/close` | `GET /health`

---

## 6. Phase 3 — `Dagu` Workflow Engine (`:22080`)
- Single Go binary (~30 MiB RSS), systemd user unit (`dagu.service`), canonical DAGs in `mypai/workflows/dagu/`.
- Built-in MCP server (`dagu_read`, `dagu_change`, `dagu_execute`) registered in both `omp` and `agy`.
- Human approval steps webhook into `POST :22085/v1/approvals` (`mode: "async"`); agent steps invoke `omp` and `agy` directly; multimodal `:21080` steps enforce queue/overlap policies (`concurrency = 1` for Strata).

---

## 7. Phase 4 (Last Milestone) — Continuous LifeOS Principal Chat
- **`IDLE` (0 MiB `omp` RAM)** → principal message/voice/seed reply → **single-query Postgres hybrid RRF recall** (`pgvector` + `pgroonga` over summaries + last 8–10 raw turns + optional seed `context_ref`) → wake `lifeos` (`omp --mode rpc` directly with `--session-id` / `open_session` and RPC delta-merging `#16139`) → **`ACTIVE`** (60-min sliding idle timer, `steer` by default / `/queue` `follow_up` / `/abort` in-flight).
- **60-min silence or `/close`** → **`RETAINING`**: summarize conversation → save + embed (`:20082`) to Postgres → cleanly shut down `omp --mode rpc` → `OmpHooksBridge.ts` fires **`SessionEnd`** into native LifeOS `USER/MEMORY` → back to **`IDLE` (0 MiB)**.
