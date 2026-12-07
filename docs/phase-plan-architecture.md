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
3. **Unified Sandbox (`mypai`, Phase 0):** All three interactive harnesses — **`omp` (19.4.3)**, **`agy` (1.5.13)**, and **`antigravity` (GUI/Electron)** — share a single unified `sandbox-ctl` sandbox (`mypai`, `~/.local/sandbox/mypai`) configured declaratively via `mypai.yml`, with KeePassXC in-memory secret injection (`sandbox-ctl secret` + `mypai-secrets.service`) and an optional host-side `isolated_helper` (auto-started with the main service) for host-only capabilities (e.g., AFK/idle state over a narrow Unix socket).
4. **Cross-Session Visibility (`omp` Mesh + `peers-mcp` — Paseo & `lifeos-mcp` Dropped):**
   - `omp 19.4.3`'s per-user daemon socket lives in `~/.omp/run/daemon/daemon.sock` (shared across sandboxes); runs the global `agents/room` v3 switchboard and exposes `agent://peers?json` (`#21567`).
   - `omp` joins `agent://peers` / `agent://<pid>` in **interactive** and **`--mode rpc`** modes (not `--mode acp` or `-p`), supports caller-chosen `--session-id` / RPC `open_session(sessionId)` (`19.4.2`), and merges lagged RPC streaming deltas (`#16139`).
   - **`peers-mcp`** (Arch Python 3.14 stdio MCP, ~20 MiB, replacing Paseo's ~350–525 MiB Node tree) attaches directly to `daemon.sock` for real-time visibility (including running Dagu LLM steps as `<run_id>/workflow:<dag>:<step>` with `actable: false`) and live steering into running `omp`/`lifeos` terminals, spawns persistent `omp --mode rpc` & `agy acp` workers (with role-gated `abort_peer`/`stop_peer`), and runs clean JSON `run_once` tasks under explicit `--role=peer|resident|admin` policy (`gemini`=`peer`, `omp`/`lifeos`=`resident`, `admin`=unrestricted opt-in).
5. **Privacy Firewall:** `~/agent-private/lifeos/USER` and `MEMORY` stay local (`qwen3.8-flash-next` via `:21080`). Cloud `agy`/`gemini` sessions run with `peers-mcp --role=peer --scope=sanitized` (which hides local paths/content and gates `~/agent-private` behind `--allow-lifeos-delegate` / `PEERS_ALLOW_LIFEOS_DELEGATE=1`), while local `omp`/`lifeos` sessions run with `--role=resident --scope=local` (full `~/agent-private` visibility without external peer kill control) and `admin` is an unrestricted opt-in role.
6. **Python App Governance Rule:** Before implementing any Python component (`sandbox-ctl`, `mypai-principal-gateway`, MCP servers, `isolated_helper`), confirm architecture and libraries with the principal and check whether dependencies are available in **Arch official repos / AUR** vs. requiring a `uv` venv.

---

## 2. System Topology

High-level overview of the MyPAI control, workflow, gateway, and local inference stack (see [diagrams.md](diagrams.md) for detailed Mermaid schematics covering end-to-end host/sandbox topology, gateway inbound routing & `OmpRpcProcess` / `principal-chat` lifecycle, hybrid RRF memory & crash recovery, and cross-harness MCP roles & approvals).

```mermaid
flowchart TD
    Principal["Principal\n(Terminal · Desktop · Signal Phone)"]
    Harnesses["Harnesses & Pulse\n(omp · lifeos · agy · antigravity · :31337)"]
    MCP["4-Server MCP Spine\n(local-tools · peers · principal · workflow)"]
    Gateway["mypai-principal-gateway (:22085)\n(0-LLM router · approvals · voice STT)"]
    Dagu["Dagu Workflow Engine (:22080)\n(YAML DAGs · local/cloud queues · Web UI)"]
    Channels["Signal & Syncthing\n(:20888 SSE / :20889 REST · :8384)"]
    PG["PostgreSQL 18 (:5432)\n(pgvector + pgroonga + LISTEN/NOTIFY)"]
    Router["local-router (:21080)\n(Strata :20080 · Embed :20082 · STT/TTS)"]
    Secrets["KeePassXC & sandbox-ctl\n(mypai-secrets.service → RAM-only env)"]

    Principal --> Harnesses
    Principal --> Dagu
    Principal <--> Channels
    Harnesses <--> MCP
    MCP --> Router
    MCP --> Gateway
    MCP --> Dagu
    Channels <--> Gateway
    Gateway <--> PG
    Gateway --> Router
    Gateway <--> Dagu
    Dagu --> Router
    Dagu -- "Tier B ephemeral-*" --> Harnesses
    Secrets -. "0600 RAM env" .-> Harnesses
    Secrets -. "tokens & Basic Auth" .-> Gateway
    Secrets -. "Basic Auth" .-> Dagu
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
  # Global KeePassXC -> env secrets (resolved in-memory via sandbox-ctl secret / mypai-secrets.service; never written to disk)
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

  - Secrets are resolved in-memory via `sandbox-ctl secret` before launching the transient unit / `bwrap` and injected via `systemd-run --setenv` / `bwrap --setenv` — never written to unit files or `.env` on disk.
  - For static `service` / `isolated_helper` units: `mypai-secrets.service` (host `Type=oneshot`) writes RAM-only `0600` `%t/sandbox-ctl/mypai.env` loaded via `EnvironmentFile=` so secrets never sit on disk in `~/.config/systemd/user/*.service`.

### 3.3 Audit of `system sandbox-sudo.rules` & `--sudo`
- **Current mechanism (`cmd_sudo()`):** `$HOME/.local/bin/{sudo,pkexec}` inside the sandbox symlink to `sandbox-ctl`, fail closed unless `hotshell --sudo` sets `SANDBOX_SUDO_ENABLED="true"`, and invoke host PID 1 via `systemd-run --unit="sandbox-sudo-<ns>.service" --slice="sandbox-sudo.slice"` over `/run/dbus/system_bus_socket`.
- **Security bug in `40-sandbox-sudo.rules` (`sandbox-ctl:1965`):** Currently arms `sandbox_sudo_cache[sessionKey] = now + 300000` *before* returning `AUTH_ADMIN_KEEP`, allowing a post-Cancel second call within 5 minutes to bypass auth.
- **Phase 0 decision:** Remove the broken pre-armed JS timer. Default `hotshell --sudo` to clean per-command `AUTH_ADMIN` (or verified caching via `isolated_helper` only after exit-0 authentication).

---

## 4. Phase 1 — Shared Capability Spine (`local-tools` & `peers-mcp`)

Two local Arch-Python stdio MCP servers connect `omp`, `agy`, `LifeOS`, and `Dagu` over stdin/stdout pipes (zero new venvs, zero Node daemons, zero extra ports; Paseo and redundant `lifeos-mcp` dropped):

1. **`local-tools`** (`src/mypai/mcp/local_tools.py`, `bin/local-tools`) — wraps `local-router` (`:21080`):

   - Tools: `list_media_models`, `transcribe_audio` (Whisper `:20090`), `speak_text` (Kokoro `:20095`), `embed_text` (`qwen3-embedding` `:20082`), `generate_image` (`z-image-turbo` `:20100`).

2. **`peers-mcp`** (`src/mypai/mcp/peers.py`, `bin/peers-mcp`) — Unified Cross-Harness Visibility, Live Steering & Workers:

   - Tools: `peers_policy`, `list_peers` (live `daemon.sock` `agents/room` v3 roster + managed workers + `antigravity-gui` + Pulse `:31337/healthz` + running Dagu LLM steps querying `/api/v1/dag-runs?status=1` as `<run_id>/workflow:<dag>:<step>` with `actable: false` + authenticated `GET :22085/v1/sessions` `named_sessions` via `PRINCIPAL_GATEWAY_TOKEN`), `send_peer` (steers live `omp`/`lifeos` terminals over `daemon.sock` addressing `"Main"` or managed `omp-rpc`/`agy-acp` workers, `wait_reply=True`), `read_inbox`, `spawn_peer` (`omp-rpc` | `agy-acp`), `abort_peer` / `stop_peer`, `run_once` (`omp -p --mode=json` | `agy -p --output-format stream-json`).
   - Explicit role-based privacy & control boundary (`--role=peer|resident|admin`, env `PEERS_ROLE`): `omp/agent/mcp.json` passes `["--scope=local"]` without hardcoding `--role=resident`, so `PEERS_ROLE` (for example `PEERS_ROLE=admin` exported by `bin/lifeos --peers-role admin`) is honored directly and falls back to `resident` for `--scope=local` or `peer` for `--scope=sanitized`. Cloud `gemini`/`agy` defaults to `peer` with `--scope=sanitized` (`~/agent-shared` allowed; `~/agent-private` gated behind `--allow-lifeos-delegate` / `PEERS_ALLOW_LIFEOS_DELEGATE=1`, and `abort_peer`/`stop_peer` ownership-gated to managed workers only), local `omp`/`lifeos` runs as `resident` with `--scope=local` (full `~/agent-private` access, own-worker abort/stop), and `admin` is an unrestricted opt-in allowing control over external peers. Excluded from headless/ephemeral runners (`ephemeral-omp`, `ephemeral-lifeos`, `ephemeral-agy`, `claude-shim.py`, and spawned `omp` children which receive `--only-mcp=local-tools`).

---

## 5. Phase 2 — Airtight `mypai-principal-gateway` Specification (`127.0.0.1:22085`)

The **Principal Gateway** is the single deterministic I/O router between the principal (human) and the `mypai` system — serving **notifications, approvals, file/attachment inbound & outbound, and LifeOS chat** across Signal now and extensible to **Syncthing** principal phone folders later.

### 5.1 Transport, Shared Attachment Path, Auth & Delivery Guarantees
- **Bind & Auth:** `127.0.0.1:22085` only; `Authorization: Bearer $PRINCIPAL_GATEWAY_TOKEN` (injected via `sandbox-ctl secret` / `mypai-secrets.service`).
- **Hard Sender Allowlist:** Accept only `SIGNAL_OWNER_UUID`. Silently drop unknown senders, all group messages, typing/receipt/story envelopes, and gateway self-echoes.
- **Shared Attachment Mount (`signal-cli` ↔ `mypai-principal-gateway` ↔ `mypai`):**
  - Because `signal-cli` / `signal-cli-rest-api` run in their own sandbox (`~/.local/sandbox/signal-cli`), configure an explicit shared bind mount (e.g., `~/agent-shared/inbox/signal`) readable by `mypai-principal-gateway` and `mypai` (`omp`/`agy`), and consider migrating `signal-ctl` and `syncthing` into standard `sandbox-ctl` YAML configs (or `isolated_helper`) so shared mounts are declared uniformly.
- **Inbound (`:20888` SSE):** Single persistent connection to `GET http://127.0.0.1:20888/api/v1/events`, jittered exponential reconnect (`1s → 30s`), deduplicated in Postgres on `(channel, sender_id, envelope_ts, event_kind)`.
- **Outbound (`:20889` Go REST):** Serialized queue (`concurrency = 1`, 250 ms pacing), auto-chunking > 3,500 chars on paragraph/code-fence boundaries (`[1/2]`), `Idempotency-Key` dedup (10 min), 3× retry (`1s, 3s, 9s`). Signal collapses long messages behind a "Weiterlesen" fold at ≈750–800 chars (~18 lines on Desktop/Mobile), does not support hidden hyperlink labels (`[label](url)` renders as `label (url)`), and only linkifies `http://127.0.0.1:<port>/...` (not `http://localhost:<port>/...`) on Signal Desktop (all 8 tested URL forms are clickable on Signal Mobile). Notifications therefore prefer `127.0.0.1:<port>`, put compact lockscreen-friendly badges first (`🟡 **AP-75⚡**`, `🔴 **AP-76🏠**`, `🟢 **AP-78☁️**`, `💎` LifeOS `◆ → 💎`, `/approve <number>` shorthand), and tuck verbose details into `||spoiler||` (`--spoiler` / `<details>` → `||...||`).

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
- `principal_polls` (`002_polls.sql`) — `id`, `source`, `question`, `options`, `allow_multiple`, `default_option`, `selected_options`, `sent_ts`, `channel`, `idempotency_key`, `metadata`, `status`, `resolved_by`, `created_at`, `expires_at`, `resolved_at`.
- `principal_conversation_seeds` — `sent_ts`, `channel`, `source`, `topic`, `message`, `context_ref (jsonb)`, `expires_at`, `consumed_at`.
- `principal_pending_attachments` — `channel`, `envelope_ts`, `file_path`, `mime_type`, `size_bytes`, `expires_at`, `consumed_at`.
- `principal_chat_turns` & `principal_chat_summaries` — indexed with **`pgroonga`** (German + English compound-word full-text, escaping natural-language queries via `pgroonga_query_escape()`) and **`pgvector` HNSW** (`vector(1024)` from `:20082`) for single-query hybrid RRF recall.

### 5.6 HTTP API (`http://127.0.0.1:22085`), `principal-mcp` & CLI Helpers
- `GET /health` — minimal unauthenticated liveness/readiness probe (`{ok, db, channel, sse_connected, chat_state}`, exposing no PIDs, session UUIDs, or roles).
- `POST /v1/notify` — one-way push (Vigil, Pulse, Dagu, `omp`; plain text, `--markdown` Signal styling, `--spoiler` blocks, structured cards with title/icon/fields/footer, and optional file attachments; CLI `bin/principal-notify`).
- `POST /v1/reactions` — emoji reaction on a principal message (optional `target_ts` defaulting to latest inbound message; exposed via `principal_react` in `principal-mcp`).
- `POST /v1/approvals` | `GET /v1/approvals` | `GET /v1/approvals/{id}` | `POST /v1/approvals/{id}/resolve` | `DELETE /v1/approvals/{id}` (CLI `bin/principal-approval`).
- `POST /v1/polls` | `GET /v1/polls` | `GET /v1/polls/{id}` | `DELETE /v1/polls/{id}` — native Signal polls via `signal-cli 0.14.10` JSON-RPC (`sendPollCreate` / `sendPollTerminate` on `:20888/api/v1/rpc` with `no-multi` / `poll-timestamp`), exposed via `principal_ask_poll` (`principal-mcp`) or CLI `bin/principal-poll`, with auto-close on first vote (single-choice) and TTL default fallback (including immediate `reap_expired()` on `wait_for_resolution` timeout).
- `POST /v1/conversations/start` — proactive LifeOS opener (0 `omp` RAM until principal replies; defaults to `--markdown` / `text_mode="styled"`).
- `GET /v1/chat/status` | `POST /v1/chat/close` — active chat session status and graceful close.
- `GET /v1/sessions` | `GET /v1/sessions/{name}` | `POST /v1/sessions/{name}/start` | `POST /v1/sessions/{name}/stop` — Bearer-authenticated lifecycle and peer-roster API for gateway-managed `gateway.sessions` (`NamedSessionManager`), queried by `peers-mcp:list_peers` via `PRINCIPAL_GATEWAY_TOKEN`.
- Exposed to `omp` and `agy` via **`principal-mcp`** (`src/mypai/mcp/principal.py`, `bin/principal-mcp`, 7 tools defaulting `source` to `MYPAI_PRINCIPAL_SOURCE`).

---

## 6. Phase 3 — `Dagu` Workflow Engine (`:22080`) *(Done)*
- Source-built `dagu` v2.28.1 Arch package (`submodules/aur-packages/dagu/`), running as a sidecar inside `mypai.service` on `127.0.0.1:22080` with KeePassXC Basic Auth (`kpxc://mypai/mypai@dagu.localhost`).
- Canonical config (`config.yaml`, shared `base.yaml` exporting `${consts.PRINCIPAL_GATEWAY}`, `${consts.LOCAL_ROUTER}`, `${consts.DAGU_URL}` plus shared `PRINCIPAL_GATEWAY_TOKEN` secret) & starter DAGs (`multimodal-ingest.yaml`, `hybrid-coding.yaml`, `daily-digest.yaml` using HTTPie `http` + `jq` + `principal-{notify,approval}`, all 3 validated via `dagu validate`) in `workflows/dagu/` synced to `~/.config/dagu/`, with global queues `local` (`max_concurrency: 1` for Strata) and `cloud` (`max_concurrency: 2` for `agy`).
- Built-in `/mcp` server (`dagu_read`, `dagu_change`, `dagu_execute`) exposed uniformly via **`workflow-mcp`** (`src/mypai/mcp/workflow.py`, `bin/workflow-mcp`) stdio bridge in both `omp` and `agy`; Gateway Dagu client lives in `src/mypai/gateway/workflow.py`.
- Native Dagu `approval:` gates mirror bidirectionally via `bin/principal-approval` to `POST :22085/v1/approvals` (`mode: "async"`, `callback_url: "dagu://<dag>/<run_id>/<step>"`) so Signal 👍/👎 and Dagu Web UI work in parallel; notifications use `bin/principal-notify` (`--markdown`, `--spoiler`, structured cards), interactive multi-choice prompts use `bin/principal-poll`, and agent steps use canonical Tier B `ephemeral-{omp,lifeos,agy}` wrappers.

### 6.1 Unified 3-Tier Execution Separation (What Calls What)

All agent invocations across MyPAI follow a strict **3-tier calling separation** (plus the interactive TUI/GUI baseline) so flags, memory isolation, Strata slot hygiene, MCP recursion prevention, and visibility/steering rules have a single canonical owner per tier (zero duplicated switches across callers):

```mermaid
flowchart LR
    subgraph Callers["Callers"]
        U["User Terminal"]
        H["LifeOS Hooks / Pulse Judges"]
        P["Pulse / lifeos-workflows-tick"]
        D["Dagu (:22080)"]
        PM["peers-mcp"]
        GW["Gateway (:22085, Phase 4)"]
    end

    subgraph TierA["Tier A: Stateless Micro-Call"]
        CS["bin/claude-shim.py\n(omp -p --no-extensions --profile=isolated, local-only)"]
    end

    subgraph TierB["Tier B: Canonical Ephemeral Wrappers (One-Shot)"]
        EO["bin/ephemeral-omp\n(memory:off, --no-judge/--no-spotlight, local-tools)"]
        EL["bin/ephemeral-lifeos\n(LifeOS prompt, memory:off, OMP_EPHEMERAL=1 silent)"]
        EA["bin/ephemeral-agy\n(agy --disable-slash-commands, AGY_EPHEMERAL=1)"]
    end

    subgraph TierC["Tier C: Steerable Multi-Turn Sessions"]
        OR["omp --mode rpc (joins daemon.sock)"]
        AA["agy acp (mcpServers: [])"]
        TUI["bin/lifeos / omp / agy (Interactive TUI/GUI)"]
    end

    H --> CS
    P --> EL
    D --> EO & EL & EA
    PM -- "run_once" --> EO & EL & EA
    PM -- "spawn_peer" --> OR & AA
    GW -- "Phase 4 chat" --> OR
    U --> TUI
```

#### Caller-Perspective Matrix

| Perspective / Tier | Entrypoints & Callers | Context & Prompting | Exact Flags, Env & Isolation | MCP Spine, Voice & Steering |
| :--- | :--- | :--- | :--- | :--- |
| **Interactive TUI / GUI** | `omp`, `bin/lifeos`, `antigravity` / `agy` (user terminal & IDE) | Persistent session, repo/LifeOS `cwd`, Mnemopi active on `omp` (disabled on `lifeos` via `lifeos-config.yml` / LifeOS `USER/MEMORY`) | Normal config (`~/.omp/agent` or `~/.gemini`); `bin/lifeos` passes `--cwd "$LIFEOS_CWD" --append-system-prompt <(cat LIFEOS_SYSTEM_PROMPT.md LIFEOS_OMP_APPEND_SYSTEM.md)` | Full MCP spine (`local-tools`, `peers-mcp --role=resident\|peer`, `principal-mcp`, `workflow-mcp`); `OmpHooksBridge.ts` & voice active on `lifeos` (`OMP_VOICE=0` opts out); `omp`/`lifeos` join `daemon.sock` |
| **Tier A — Single-Shot Shim** | `bin/claude-shim.py` (`claude`), called by LifeOS Pulse / judges / hooks (`Inference.ts`) | Minimal (`Follow the user prompt.` or caller `--system-prompt` / `--append-system-prompt`), `--input-format` / `--output-format` (`json\|text\|stream-json`, inline base64 images) | `omp -p --no-session --no-skills --no-rules --no-title --no-judge --no-spotlight --only-mcp=local-tools --no-extensions --no-context-files --profile=isolated --mode=json`; `OMP_EPHEMERAL=1`; fresh `OMP_SESSION_ID` UUID; **local-only** (`CLOUD_PROVIDERS` blocked); default `--no-tools` unless requested; opt-in non-inheriting `-e OmpHooksBridge.ts` via `LIFEOS_BRIDGE=1` (stripped from child env) | `local-tools` only when tools enabled (`--no-tools` disables all MCPs; when `LIFEOS_BRIDGE=1` with no tools, shim swaps `--no-tools` for `--tools=`); silenced automatically via `OMP_EPHEMERAL=1`; stateless (no `daemon.sock`) |
| **Tier B — Ephemeral Full-Agent (`ephemeral-omp`)** | `bin/ephemeral-omp`, called by **Dagu** steps & **`peers-mcp:run_once`** | Coding: `~/.omp/agent` + caller `--cwd` | Copies `config.yml` into temp `PI_CODING_AGENT_DIR` with `memory.backend: off`; `HISTFILE=/dev/null`; `OMP_EPHEMERAL=1`; runs `omp --no-session --no-title --no-judge --no-spotlight --only-mcp=local-tools` | `local-tools` only (zero MCP recursion); voice silenced by `OMP_EPHEMERAL=1`; orchestrator-owned visibility (`peers-mcp:list_peers` `<run_id>/workflow:<dag>:<step>`, `actable: false`, Dagu Web UI, no `daemon.sock` steering) |
| **Tier B — Ephemeral Full-Agent (`ephemeral-lifeos`)** | `bin/ephemeral-lifeos`, called by **Dagu** steps & Pulse jobs | LifeOS: `LIFEOS_SYSTEM_PROMPT.md` + `LIFEOS_OMP_APPEND_SYSTEM.md` + `--cwd "$LIFEOS_CWD"` (`~/agent-private/lifeos`) | Copies `config.yml` into temp `PI_CODING_AGENT_DIR` with `memory.backend: off`; `HISTFILE=/dev/null`; `OMP_EPHEMERAL=1`; runs `omp --no-session --no-title --no-judge --no-spotlight --only-mcp=local-tools --cwd "$LIFEOS_CWD" --append-system-prompt ...` | Same as `ephemeral-omp` (`local-tools` only, `OmpHooksBridge.ts` voice silenced automatically by `OMP_EPHEMERAL=1`) |
| **Tier B — Ephemeral Full-Agent (`ephemeral-agy`)** | `bin/ephemeral-agy`, called by **Dagu** cloud steps & **`peers-mcp:run_once`** | Cloud coding / review in target `working_dir` | `AGY_EPHEMERAL=1`, `HISTFILE=/dev/null`, `agy --disable-slash-commands`. Dagu passes `--output-format stream-json --dangerously-skip-permissions --print-timeout 5m -p "${prompt}"` (only after an explicit `approval:` gate, since `--mode auto` is unavailable on this account); `peers-mcp:run_once` passes `--output-format stream-json [-m <model>] -p <prompt>` | `local-tools` stays available while `AGY_EPHEMERAL=1` makes `bin/{workflow-mcp,peers-mcp,principal-mcp}` fail fast (`exit 1`); orchestrator-owned visibility (Dagu Web UI / `peers-mcp:list_peers`) |
| **Tier C — Persistent Steerable Workers** | `peers-mcp:spawn_peer` (`omp-rpc` & `agy-acp`) and Phase 4 Signal `principal-chat` (`bin/lifeos --rpc`) | `omp-rpc`: `~/.omp/agent` + `cwd`; `principal-chat` loads LifeOS prompt + Postgres RRF recall + gateway `role='system'` ledger (`SessionEnd` on close); `agy-acp`: ACP `session/new` in `cwd` | `omp-rpc`: `omp --mode rpc --no-session --no-title --no-judge --no-spotlight --only-mcp=local-tools --session-id=<uuid> --cwd <cwd>`; `principal-chat`: `bin/lifeos --rpc --name principal-chat --session-id=<uuid> --quiet --peers-role admin`; `agy-acp`: `agy acp` with ACP `session/new` `{"cwd": ..., "mcpServers": []}` | Governed by caller's `peers-mcp --role=peer\|resident\|admin` (`--scope=sanitized\|local`); `omp-rpc` & `principal-chat` join `daemon.sock` (`list_peers`, `send_peer`, `steer`, `follow_up`, `abort`); `agy-acp` steered via JSON-RPC 2.0 `session/prompt` / `session/cancel` |

#### Hard-Won Invariants & Gotchas (Verified Live)

- **No MCP recursion (and the `--only-mcp=` trap):**

  `omp` workers pin `--only-mcp=local-tools` so they keep local media/embed tools without spawning recursive `peers-mcp`/`workflow-mcp`/`principal-mcp` delegations. Note that passing an empty `--only-mcp=` resolves to `[]`, which **disables the allow-list and loads all MCP servers** (`cfgMcpAllowedServers`); to disable all MCPs completely on `omp`, pass `--no-tools`. On `agy`, `--settings` rejects `mcpServers`, so `bin/ephemeral-agy` exports `AGY_EPHEMERAL=1`, causing `bin/workflow-mcp`, `bin/peers-mcp`, and `bin/principal-mcp` to exit `1` immediately — preventing 90 s MCP connect hangs and cross-harness recursion while keeping `local-tools` usable.
- **Slash commands, voice silence, and non-inheriting bridges:**

  `bin/ephemeral-agy` passes `--disable-slash-commands` so prompts with `/...` tokens do not trigger slash/skill expansion in headless runs. On `omp`, `OMP_EPHEMERAL=1` makes `OmpHooksBridge.ts` automatically silence `VoiceCompletion.hook.ts` even when `OMP_VOICE` is unset. In `bin/claude-shim.py`, `LIFEOS_BRIDGE=1` injects `-e OmpHooksBridge.ts` (and swaps `--no-tools` for `--tools=`, because `omp` ignores `-e` under `--no-tools`), then **strips `LIFEOS_BRIDGE*` from the child environment** so nested `Inference.ts` calls never self-amplify into recursive hook storms.
- **Flag ordering (`agy -p`) & `--mode auto` unavailability:**

  `agy -p` consumes the immediately following token as the prompt string. Callers (Dagu, `peers-mcp:run_once`) **must** place all options (`--output-format stream-json`, `--dangerously-skip-permissions`, `--print-timeout 5m`, `--model`) *before* `-p "${prompt}"`. Because `--mode auto` is unavailable on this account, post-approval headless coding steps use `--dangerously-skip-permissions`.
- **Dagu REST `status` filter is numeric (`status=1` for running):**

  Passing `status=running` to `/api/v1/dag-runs` returns HTTP `400`. Both `peers-mcp` (`list_peers`) and `src/mypai/gateway/workflow.py` query `/api/v1/dag-runs?status=1`.
- **Signal "Weiterlesen" (≈750–800 chars), URLs, & `||spoiler||` folding:**

  Keep outbound 3,500-char chunking while placing a short executive abstract above the ≈750–800-char (~18-line) "Weiterlesen" fold and verbose details in `||spoiler||` (`--spoiler` or `<details>` → `||...||`). Prefer `http://127.0.0.1:<port>/...` over `localhost` so links are clickable on both Signal Desktop and Signal Mobile (Mobile linkifies both; Desktop skips `localhost`; Signal intentionally disallows hidden hyperlink labels). Gateway badges use `AP-75<emoji>` (`💎` LifeOS, `🏠` `omp`, `☁️` `agy`, `⚡` workflow) with `/approve <number>` shorthand.
- **Sandbox auth boundary (`agy` inside `mypai.service`):**

  `agy` stores its JSON OAuth token in GNOME Keyring over D-Bus (`org.freedesktop.secrets`), with a `composite_token_storage.go` file-based fallback when logged in without D-Bus. `mypai.service` intentionally remains `dbus: false`; clean headless `agy` credential/keyring handling will be finalized in Phase 5 alongside the service-split and `isolated_helper` design (see [`docs/todo.md`](todo.md)).

---

## 7. Phase 4 — Continuous LifeOS Principal Chat *(Done)*

- **Declarative `gateway.sessions` & `NamedSessionManager`:** `mypai.yml` (synced by `hooks.install` to `~/.config/mypai/mypai.yml`) declares `gateway.sessions` as the single explicit source of truth (no silent fallback to hidden defaults; missing explicit `--config` or invalid YAML/schema fails clearly). `NamedSessionManager` (`src/mypai/gateway/sessions.py`) manages `kind: chat` (`LifeOSChatController`) and `kind: agent` (`ManagedAgentSession`) sessions, starts `start: always` entries at boot, runs a 30 s crash-recovery supervisor (`restart_on_crash` exponential backoff up to `60 s`), pauses auto-restart on `POST /v1/sessions/{name}/stop` until `/start`, and exposes authenticated `/v1/sessions*` routes while keeping `GET /health` minimal and unauthenticated (`{ok, db, channel, sse_connected, chat_state}`).
- **Shared `OmpRpcProcess` engine & `PEERS_ROLE` / `MYPAI_PRINCIPAL_SOURCE` plumbing:** `OmpRpcProcess` (`src/mypai/gateway/rpc_process.py`) handles spawning `--rpc --name <name> --session-id <uuid>`, NDJSON `stdout` parsing with a `16 MiB` (`RPC_STREAM_LIMIT_BYTES`) asyncio stream limit, async `stderr` draining, sliding `unload_on_idle` timers, per-session `turn_timeout_seconds`, and graceful `stdin` EOF shutdown. `OmpRpcProcess.ensure_awake()` exports `MYPAI_PRINCIPAL_SOURCE=<session_name>` so `principal-mcp` defaults `source` to the active session and `LifeOSChatController.note_outbound_reply()` only attributes replies where `source == chat.name`. Removing hardcoded `--role=resident` from `omp/agent/mcp.json` (leaving `["--scope=local"]`) lets `bin/lifeos --peers-role admin` (`PEERS_ROLE=admin`) take effect cleanly (`principal-chat` role split deferred to Phase 5).
- **Single-entrypoint named session (`principal-chat`):** `LifeOSChatController` (`src/mypai/gateway/chat.py`) manages `IDLE` (`0 MiB` `omp` RAM) → `WAKING` → `ACTIVE` → `RETAINING` → `IDLE`, spawning `bin/lifeos --rpc --name principal-chat --session-id <uuid> --quiet --peers-role admin --append-prompt-text <SIGNAL_CHAT_PREAMBLE> --no-title --no-judge --no-spotlight`. Because it joins `daemon.sock` and is exposed via authenticated `GET /v1/sessions` (queried by `peers-mcp:list_peers`), `principal-chat` stays visible in both `peers-mcp:list_peers` and 0-LLM `/status` mesh probes.
- **`principal_notify`-first contract, sparse `principal_react` & typing indicators:** `principal-chat` replies via `principal_notify` (or `principal_ask_poll`) and uses `principal_react` (`POST /v1/reactions`) sparsely (`⏳`/`🔍` for slow turns, since Signal Mobile buzzes on reactions). Regular assistant text stays internal unless `principal_notify` (with `source == chat.name`) was skipped, in which case `LifeOSChatController` delivers `format_markdown_for_signal(raw_text)` as an automatic fallback. Live Signal typing indicators (`PUT`/`DELETE :20889/v1/typing-indicator/{account}`) pulse every `10 s` during generation.
- **Gateway `role='system'` ledger & hybrid RRF recall:** Slash commands, Signal approval/poll resolutions, `POST /v1/notify`, `POST /v1/approvals`, `POST /v1/polls`, and `POST /v1/conversations/start` record `role='system'` events in `principal_chat_turns` (tracked via `last_seen_turn_id`) so `principal-chat` sees `[Gateway activity since last message]` on subsequent turns. On wake, `GatewayDatabase.hybrid_rrf_recall()` fuses `pgvector` HNSW + `pgroonga` (using `pgroonga_query_escape()`) across summaries and turns (with automatic `pgroonga`-only fallback when `:20082` embeddings are unavailable) plus recent turns and quoted seed/approval context.
- **In-flight steering, warm summary & crash recovery:** Extra messages or late attachments react `👀` and `steer` mid-turn (`/queue` → `follow_up`, `/abort` → `abort`). A 60-minute sliding idle timer or `/close` (`/new`) summarizes via `SUMMARY_PROMPT`, embeds/saves to `principal_chat_summaries`, and closes `stdin` cleanly (`SessionEnd` → native LifeOS `USER/MEMORY`); on startup, `reconcile_orphaned_sessions()` summarizes orphaned sessions via `:21080/v1/chat/completions`. *(Syncthing drop-folder watching is deferred to Phase 5.)*

---

## 8. Phase 5 — LifeOS Recanonicalization, TS/Node Structure, Service Splits, Syncthing Watcher & Login-Delayed Secrets

1. **Architectural Possibility-Space Research & Early Naming Audit (Do First):**

    - Research the architectural possibility space first — verifying what can work cleanly and how it works before choosing an architecture (including evaluating a **combined `mypai-desktop-bridge`** vs. a split `mypai-desktop-bridge` + `mypai-dbus-secrets-proxy` topology, principal-I/O service-split boundaries, and `omp --mode=rpc` cold-wake/MCP options).
    - Run an early cheap research audit (`flash` / `flash_lite`) across `bin/`, `src/`, `omp/`, `gemini/`, `workflows/`, `mypai.yml`, and `docs/` to eliminate naming drift.
    - Standardize all MCP binaries on `*-mcp` (`bin/local-tools` → `bin/local-tools-mcp`), drop redundant `-mcp` suffixes from `mcpServers` keys (`local-tools`, `peers`, `principal`, `workflow`) in `omp/agent/mcp.json` and `gemini/config/mcp_config.json`, and switch `gemini/config/mcp_config.json` to bare `PATH`-resolved commands matching `omp/agent/mcp.json`.

2. **Canonical LifeOS Install & Hash-Based Overlay Detection:**

    - Perform a clean canonical LifeOS install and generate/maintain a deterministic **SHA-256 hash manifest** of the canonical upstream LifeOS repository so local drift and custom overlays are detected at near-zero cost (replacing full tree diffs).
    - Interactively review every non-canonical divergence with the principal before deciding whether to keep as a tracked overlay, upstream, or drop.

3. **Interactive User-Repo (`~/agent-private/lifeos`) Cleanup:**

    - Audit and interactively reintegrate user files (`USER/`, `MEMORY/`, `TELOS.md`, configs) while trimming git noise: exclude ephemeral history, session logs, runtime state, and caches via `.gitignore` so the private git repo tracks only durable, meaningful user artifacts.

4. **Runtime Dependency Audit & Clean TS / `node_modules` Architecture:**

    - Map which LifeOS modules, hooks, and Pulse jobs depend on which `node_modules` / Bun / system runtimes.
    - Migrate `mypai` to a clean, reproducible TypeScript + `node_modules` layout (explicit workspace/package boundaries and lockfile hygiene, eliminating ad-hoc installs).

5. **Full Reintegration Across Phases 1–4, `bin/lifeos` CWD Flexibility & Low-Overhead Signal Gathering:**

    - Reintegrate LifeOS and Pulse notification/approval/workflow channels onto the full Phase 1–4 stack: `mypai-principal-gateway` (`:22085`), `Dagu` (`:22080`), `local-router` (`:21080`), and `peers-mcp` (`daemon.sock`), replacing `principal-chat`'s temporary `PEERS_ROLE=admin` with a finer coordinator/role split.
    - Decouple `bin/lifeos` from forcing `--cwd "$LIFEOS_CWD"` into the LifeOS user directory so it runs cleanly from arbitrary caller working directories while preserving LifeOS context, hooks, and skills.
    - Enforce a lightweight, event-driven overlay model for Signal and Pulse signal gathering (disabling per-minute `statusline-refresh` and macOS-only pagers, avoiding polling loops that burn CPU or hamper performance).

6. **Gateway/RPC Ownership Boundaries & Cold-Wake Optimization (Phase 4 Follow-Ups):**

    - Keep interactive `principal-chat` (`LifeOSChatController`) in `mypai-principal-gateway`, while moving always-on non-chat daemons (such as `principal-controller`) to dedicated `systemd` / `sandbox-ctl` sidecar units and evaluating a dedicated `gateway.yml` vs. `mypai.yml` plus separating operational gateway events from `principal_chat_turns`.
    - Unify `peers.py`'s `ManagedPeerManager` onto the shared `OmpRpcProcess` engine, route `peers-mcp` named-session wake/stop through authenticated `POST /v1/sessions/{name}/start` and `/stop` (plus async `list_peers` queries), and add eager `antigravity-bridge` mesh connect (with graceful empty-bridge handling).
    - Trim `principal-chat` cold-wake prompt bloat (~18.9k tokens across `SessionStart` hooks, system prompt, and skill catalog) and evaluate direct native MCP tool invocation vs. `bash` CLI rounds in `omp --mode=rpc`.

7. **Syncthing Principal Drop-Folder Watcher (Deferred from Phase 4):**

    - Implement a Linux `inotify` drop-folder watcher inside `mypai-principal-gateway` reusing `ChannelAdapter`, `MediaPipeline`, and `principal_inbound_dedup`, hardened against **resync storms** (startup watermark, event coalescing/batching, and rate-limited summary notifications when a phone reconnects or Syncthing re-indexes).

8. **Service Split Rethink, Principal-I/O Pairing, Scoped `agy` Secrets Proxy & Login-Delayed Secrets:**

    - Re-evaluate `mypai.service` process boundaries and least-privilege secret/mount scopes per unit, specifically evaluating pairing `signal-cli`, `signal-cli-rest-api`, and `syncthing` with `mypai-principal-gateway` as one cohesive **principal-I/O component/unit boundary**.
    - Make headless `agy` access to `org.freedesktop.secrets` a priority Phase 5 requirement (replacing or complementing the earlier `composite_token_storage.go` fallback question) via a **dedicated, split-out targeted D-Bus proxy** (working name `mypai-dbus-secrets-proxy`, e.g., `xdg-dbus-proxy` or a scoped proxy socket exposing *only* `org.freedesktop.secrets` for headless `agy` OAuth) rather than bundling secret-service access into the desktop UI/presence bridge, while keeping `mypai.service` `dbus: false`.
    - Extend `sandbox-ctl`'s host secret service (`*-secrets.service`) and startup orchestration with a **~1-minute post-login start delay** (e.g., delayed user timer/target + graceful KeePassXC unlock wait/backoff) so `mypai` and dependent services do not abort or stall on desktop login before KeePassXC is unlocked.

9. **Desktop Presence, Notifications & Interactive `ask`/`approve` Bridge (`isolated_helper` / working name `mypai-desktop-helper`, final name TBD):**

    - Activate the host desktop bridge (`isolated_helper` / working name `mypai-desktop-helper`; final component name such as `mypai-desktop-bridge` vs. `mypai-desktop-helper` / `mypai-desktop-channel` to be confirmed with the principal at Phase 5 kickoff) over a slim Unix socket (`$XDG_RUNTIME_DIR/mypai-helper/helper.sock` or final unit socket path) with zero full host D-Bus or `org.freedesktop.secrets` exposure.
    - Expose **principal presence / AFK state** (`active` / `away` / `locked` / `idle_seconds`) and **GNOME desktop notifications** (`org.freedesktop.Notifications`) to `mypai-principal-gateway` (`:22085`), plus investigate/add an optional **desktop `ask`/`approve` API** matching `mypai-principal-gateway`'s approval/poll semantics (e.g., GNOME notification action buttons or a lightweight interactive desktop prompt) so notifications and `ask`/approve prompts route to the desktop when the principal is **not AFK** and fall back to Signal when AFK (or when unanswered).

10. **Signal Investigation (`signal-cli` Cookie Handling) & Poll UX (`harness.structured_ask` Bridge + Anti-Clutter):**

    - **Cookie handling audit:** Investigate missing cookie handling in the current `signal-cli` / `signal-cli-rest-api` integration.
    - **Feature-level bridge (not replacing TUI `ask`):** In headless/RPC `principal-chat` mode, translate `omp`'s multiple-choice `ask` (`harness.structured_ask`) prompts into native Signal polls (`principal_ask_poll`) with structured vote return, while leaving interactive TUI `ask` untouched.
    - **Single-select vs. Multi-select finalization:** Single-select polls finalize immediately on tap; multi-select polls allow tapping multiple options freely and finalizing immediately via a **👍 reaction** on the poll (since Signal has no native multi-select submit button; TTL expiry remains the fallback).
    - **Anti-clutter `remote-delete` + split outcome UX:** Verified live that `signal-cli-rest-api` (`:20889`) supports `DELETE /v1/remote-delete/{number}` (`{"recipient": "<uuid>", "timestamp": <sent_ts>}`). Use `remote-delete` (opt-in/configurable instead of `terminate_poll` to avoid the `"Umfrage beendet"` system banner) paired with split outcome behavior: compact `🟢` gateway outcome bubble for `wait`/Dagu workflow polls vs. direct auto-continue (`follow_up` if busy, new turn if idle) into `principal-chat` for chat polls.
