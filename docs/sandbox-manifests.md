# Sandbox Manifests & `sandbox-ctl`

Reference for the four declarative `sandbox-ctl` v2 manifests (`mypai.yml`, `signal.yml`, `syncthing.yml`, and `local-inference.yml`) that define the confined MyPAI runtime, systemd `--user` services, host helpers, wrapper binaries, and desktop entries.

Typed **Python 3** `bin/sandbox-ctl` reads YAML manifests (`~/.config/systemd/user/<name>.yml`, canonical sources `mypai.yml`, `signal.yml`, `syncthing.yml`, `local-inference.yml`, or `/usr/share/mypai/manifests/<name>.yml` when installed via AUR `mypai-git`).

## 1. Live v2 Manifest Layout (4-Manifest Fleet)

The full schema reference (every key, systemd knobs, resource limits, secrets, KeePassXC) is canonical in [`sandbox-ctl`](sandbox-ctl.md#schema-v2-multi-service-layered-slicestargets-scoped-helpers); this page documents how the four MyPAI manifests apply it.

| Manifest | `persistent_home` | Slice / Target | Services / Profiles |
| :--- | :--- | :--- | :--- |
| `mypai.yml` | `~/.local/sandbox/mypai` | `mypai.{slice,target}` + `mypai.timer` (`60s`) → `mypai-{io,core,workflows}` | Helpers: `mypai-desktop-bridge`, `mypai-dbus-secrets-proxy`. Services: `mypai-gateway`, `mypai-pulse`, `mypai-dagu`, `mypai-dagu-local`, `mypai-dagu-cron`. Profiles: `antigravity-gui`, `headless-agy`, `local-lifeos`. |
| `signal.yml` | `~/.local/sandbox/signal-cli` | `mypai-io.{slice,target}` | `mypai-signal-cli` (`:20888` JSON-RPC + SSE). Zero extra host mounts; no `private_basepath` or `secrets_wait_unlock`. |
| `syncthing.yml` | `~/.local/sandbox/syncthing` | `mypai-io.{slice,target}` | `syncthing` (`:8384` UI / `22000` sync; keeps exact unit name `syncthing.service` for GNOME `syncthing@gnome.2nv2u.com` compatibility). Config and state live inside `persistent_home` (`STCONFDIR=$HOME/.config/syncthing`, `STDATADIR=$HOME/.local/state/syncthing`); mounts **only** sync roots (`~/agent-shared`, `~/device`, `~/public`). |
| `local-inference.yml` | `~/.local/sandbox/local-inference` | `local-inference.{slice,target}` | Enabled: `local-router` (`:21080`), `local-chat-strata` (`:20080`), `local-tiny` (`:20081`, `Nanbeige4.3-3B` on iGPU `Vulkan0`), `local-embedding` (`:20082`), `local-fim` (`:20083`, `Qwen2.5-Coder-1.5B` `f16` KV on `Vulkan0`), `local-stt` (`:20090`, CPU `sherpa-onnx`), `local-tts` (`:20095`, CPU `kokoro-onnx`). Disabled by default: `local-rerank` (`:20086`), `local-image` (`:20100`). |

Top-level keys used by `mypai.yml`:

| Key | Purpose in mypai |
| :--- | :--- |
| `schema_version: 2`, `name`, `engine`, `private_basepath`, `init_default_project` | Identity and private workspace root (`~/agent-private`). Manifests without `mounts.private` (`signal.yml`, `syncthing.yml`, `local-inference.yml`) omit `private_basepath`. |
| `secrets_wait_unlock: 120` | Seconds to poll the KeePassXC BrowserServer socket for unlock before failing (present only on manifests declaring `secrets:`). |
| `host_seeds` | Host files copied into the sandbox home (preserve or overwrite); `[]` on dedicated daemon manifests. |
| `slices` | `mypai` parent plus `mypai-io`, `mypai-core`, `mypai-workflows` envelopes (`cpu_weight`, `memory_high`, `memory_max`). |
| `targets` | `mypai.target` plus per-layer targets; `startup_delay: 60s` generates `mypai.timer` so KeePassXC unlocks first. |
| `general` | Deny-by-default baseline inherited by services, profiles, and wrappers: `capabilities` (only `network: true`), `mounts` (`~/agent-shared`, `/data/download`, `~/public`; **no** `private: [lifeos]` and **no** real-`$HOME` config/state mounts), `env`, `secrets`. |
| `helpers` | Unsandboxed host companions (`mypai-desktop-bridge`, `mypai-dbus-secrets-proxy`) running from `${LAUNCHER_BIN_DIR}` (`/usr/bin` in system-package mode or `~/.local/bin` in dev-repo mode) with `expose_sockets`; sockets reach a consumer only if it lists the helper in `helpers: [...]`. |
| `services` | Sandboxed daemons (`mypai-gateway`, `mypai-pulse`, `mypai-dagu`, `mypai-dagu-local`, `mypai-dagu-cron`). |
| `profiles` | Named run profiles (`antigravity-gui`, `headless-agy`, `local-lifeos` — where `local-lifeos` explicitly adds `mounts.private: [lifeos]`). |
| `hooks` | Host-side (`host_install` / `host_uninstall`) and sandboxed (`install` / `uninstall`) deployment hooks supporting both dev-repo (`~/.local/share/mypai/src/mypai`, `~/.local/bin/*` incl. `agy-telemetry-hook`, `~/.gemini/config/hooks.json`, fail-fast `bun` `web-dist` build) and system-package (`/usr/share/mypai`, user-scoped `~/.local/bin/{omp,agy,claude,codex}` wrappers only) modes. |
| `wrapper` | Binaries replaced by `~/.local/bin/<name>` symlinks to `sandbox-ctl` (`antigravity`; while `omp-call`, `agy-call`, `llm-call`, `local-media`, thin outer wrappers `omp` / `agy` / `lifeos`, and `principal-{inform,approval,ask,chat,mood}` are deployed to `~/.local/bin/` via hooks). |
| `desktop` | Generated `.desktop` entries. |

Uniform keys: `capabilities`, `mounts`, `env`, `env_files`, and `secrets` have identical names in `general`, `services.*`, `helpers.*`, and `profiles.*` (no `additional_*` prefixes). All four manifests follow the same v2 schema.

Layering detail (units, sockets, sleep/ordering) is in [Services](services.md).

## 2. Deny-by-Default 4-Manifest Capability Matrix

All four manifests explicitly declare every `sandbox-ctl` capability under `general.capabilities` with **only `network: true`** and every other capability (`audio`, `hardware`, `ipc_share`, `pid_share`, `xdg_runtime`, `dbus`, `wayland`, `x11`, `ssh_auth`, `systemd`, `keepassxc_browser_socket`, `user_podman`, `kvm`) set to `false`. Elevated capabilities are granted strictly per-service or per-profile only where required:

| Manifest / Unit or Profile | `audio` | `hardware` | `ipc_share` | `pid_share` | `xdg_runtime` | `dbus`/`wayland`/`x11` | Real-`$HOME` Config/State Mounts |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **`general` (all 4 manifests)** | `false` | `false` | `false` | `false` | `false` | `false` | **0** |
| `mypai-gateway` | `false` | `false` | `false` | `false` | `false` *(bridge via `expose_sockets`)* | `false` | **0** (`~/agent-shared`, `~/device`, `~/public`, `private: [lifeos]`) |
| `mypai-pulse` | **`true`** *(PipeWire voice)* | `false` | `false` | `false` | `false` *(only PipeWire/Pulse sockets + `PIPEWIRE_RUNTIME_DIR`/`PULSE_RUNTIME_PATH`)* | `false` | **0** (`private: [lifeos]`) |
| `mypai-dagu` / `mypai-dagu-local` / `mypai-dagu-cron` | `false` | `false` | `false` | `false` | `false` *(secrets proxy via `expose_sockets` on `mypai-dagu`)* | `false` | **0** |
| `profiles.headless-agy` | `false` | `false` | `false` | `false` | `false` *(secrets proxy via `expose_sockets`)* | `false` | **0** |
| `profiles.local-lifeos` | **`true`** | `false` | `false` | **`true`** *(live `omp` mesh)* | `false` | `false` | **0** (`private: [lifeos]`) |
| `profiles.antigravity-gui` | **`true`** | **`true`** | **`true`** | **`true`** | **`true`** | **`true`** | **0** |
| **`signal.yml` (`mypai-signal-cli`)** | `false` | `false` | `false` | `false` | `false` | `false` | **0** (`persistent_home: ~/.local/sandbox/signal-cli`) |
| **`syncthing.yml` (`syncthing`)** | `false` | `false` | `false` | `false` | `false` | `false` | **0** (`persistent_home: ~/.local/sandbox/syncthing`; sync roots `~/agent-shared`, `~/device`, `~/public` only) |
| **`local-inference.yml` (`local-router`, `local-tts`)** | `false` | `false` | `false` | `false` | `false` | `false` | **0** (CPU-only; RO config / model tree) |
| **`local-inference.yml` (`local-chat-strata`)** | `false` | **`true`** | **`true`** | `false` | `false` *(marker dir `$XDG_RUNTIME_DIR/local-inference` only)* | `false` | **0** (RO `/opt/rocm` + `/data/public/machine-learning`) |
| **`local-inference.yml` (`local-tiny`, `local-embedding`, `local-fim`, `local-rerank`, `local-image`)** | `false` | **`true`** | `false` | `false` | `false` | `false` | **0** (RO `/data/public/machine-learning`) |

### Confined iGPU `Vulkan0` Services (`:20081`–`:20083`)

`local-inference.yml` runs three auxiliary `llama-server` services pinned strictly to iGPU `Vulkan0` (`hardware: true`, `ipc_share: false`, `xdg_runtime: false`, `ROCR_VISIBLE_DEVICES=""`, `HIP_VISIBLE_DEVICES=""`, `GGML_VK_VISIBLE_DEVICES="0"`, `0 MiB` dGPU, RO `/data/public/machine-learning`, uniform systemd hardening):

- **`local-tiny` (`:20081`):** `Nanbeige4.3-3B-Q4_K_M.gguf` (`--ctx-size 16384 --parallel 2 --kv-unified --flash-attn on --cache-type-k q4_0 --cache-type-v q4_0 --jinja --reasoning-format deepseek --reasoning auto --reasoning-budget 0`).
- **`local-embedding` (`:20082`):** `Qwen3-Embedding-0.6B-Q8_0.gguf` (`--embeddings --pooling last --embd-normalize 2 --ctx-size 8192 --parallel 1 --cache-type-k q4_0 --cache-type-v q4_0`).
- **`local-fim` (`:20083`):** `qwen2.5-coder-1.5b-instruct-q4_k_m.gguf` (`--alias qwen2.5-coder-fim --ctx-size 8192 --parallel 2 --kv-unified --flash-attn on --cache-type-k f16 --cache-type-v f16`).

## 3. Kernel Mount Isolation, `syncthing` `persistent_home` & Hardening

### Explicit `private: [lifeos]` Mounting

`private: [lifeos]` (`~/agent-private/lifeos`) is **removed from `general.mounts`** in `mypai.yml` so interactive cloud harnesses (`antigravity`, `agy-call`, `omp-call --cloud`), plain `omp`, and Dagu cloud steps never have `~/agent-private/lifeos` mounted in their container namespace.

It is mounted **explicitly and exclusively** on five entries:

1. `profiles.local-lifeos` — selected on the host by `omp-call --local --lifeos` / `lifeos` (inside the sandbox, `omp-call` verifies `$LIFEOS_CONFIG_DIR` exists and fails closed otherwise, and hard-rejects `--cloud --lifeos`).
2. `services.mypai-gateway` — mounts `private: [lifeos]` and `~/device:device`, plus `mypai-desktop-bridge` (`desktop-bridge.sock`) for `principal-chat` / `lifeos-ops` RPC sessions and unified `DecisionEngine` policy evaluation.
3. `services.mypai-pulse` — mounts `private: [lifeos]` for LifeOS hooks and `:31337` observability.
4. `services.mypai-dagu-local` — dedicated local/LifeOS Dagu exec worker (`tier=exec`, `max-active-runs=1`) in `mypai-workflows.slice` with `workdir: $LIFEOS_CWD`, `mounts.private: [lifeos]`, and **no** `helpers:` (`mypai-dbus-secrets-proxy` absent).
5. `services.mypai-dagu-cron` — dedicated local/LifeOS Dagu cron & serial ship worker (`tier=cron`, `max-active-runs=2`) in `mypai-workflows.slice` with `workdir: $LIFEOS_CWD`, `mounts.private: [lifeos]`, and **no** `helpers:`.

By contrast, `services.mypai-dagu` (`dagu start-all` + gRPC coordinator `127.0.0.1:50055`, `--peer.insecure`) runs with `workdir: $HOME/agent-shared`, has **no** `private: [lifeos]` mount, explicitly sets `LIFEOS_*` env vars to `null`, and mounts `mypai-dbus-secrets-proxy` (`dbus-secrets.sock`) so cloud `agy-call --workflow` steps work without touching private LifeOS data.

The canonical classification of every Real, Convention, and Irrelevant boundary lives in [Architecture — Security Boundaries & Local-vs-Cloud Matrix](architecture.md#4-security-boundaries-local-vs-cloud-matrix).

### `syncthing.yml` `persistent_home` Isolation

`syncthing.yml` stores Syncthing's configuration (`$HOME/.config/syncthing`) and database/state (`$HOME/.local/state/syncthing`) directly inside `persistent_home: ~/.local/sandbox/syncthing` with **zero** real-`$HOME` `~/.config/syncthing` or `~/.local/state/syncthing` bind mounts. Only the three explicit sync roots (`~/agent-shared`, `~/device`, `~/public`) are bind-mounted into the container.

### `sandbox-ctl` & Manifest Hardening

- **`xdg_runtime: false` runtime masking across all daemons:** Every daemon service across all four manifests sets `xdg_runtime: false`. `sandbox-ctl` emits `UnsetEnvironment=XDG_RUNTIME_DIR` and masks `/run/user/<uid>` with `InaccessiblePaths` (systemd) or `--tmpfs` (bwrap), falling back to an empty `TemporaryFileSystem` only when explicit `expose_sockets`, `audio: true` PipeWire sockets, or `mounts.extra` targets (such as `local-chat-strata`'s `$XDG_RUNTIME_DIR/local-inference` reclaim marker dir) reside under it.
- **Scoped audio without full `xdg_runtime`:** When a service or profile grants `audio: true` with `xdg_runtime: false` (`mypai-pulse`, `profiles.local-lifeos`), `sandbox-ctl` bind-mounts only the PipeWire/PulseAudio sockets over a private `TemporaryFileSystem=/run/user/<uid>` and exports `PIPEWIRE_RUNTIME_DIR` and `PULSE_RUNTIME_PATH` so `pw-play`/`paplay` work with `XDG_RUNTIME_DIR` unset and zero exposure of other session sockets.
- **Uniform systemd service hardening:** Every daemon service across `mypai.yml`, `signal.yml`, `syncthing.yml`, and `local-inference.yml` enforces `ProtectProc=invisible` (compatible with `omp` `SECCOMP_RET_USER_NOTIF`; never `noaccess`), `RestrictNamespaces=yes`, `RestrictSUIDSGID=yes`, `SystemCallArchitectures=native`, and `InaccessiblePaths=-/run/dbus/system_bus_socket`.
- **`persistent_home` symlink-escape guards:** `_ensure_mount_target`, `_validate_and_mkdir_under`, and `_safe_target_under` reject `..` components and symlink targets pointing outside `persistent_home` before creating mount points or copying `host_seeds`.
- **Atomic executable updates & fail-closed install:** `_atomic_copy_exec` writes via temporary file + `fsync` + `os.replace` (`0755`, no-op when `src.resolve() == dst.resolve()`) across `scriptcopy`, `cmd_install`, and `initialize_sandbox`. `cmd_install` aborts immediately (returning non-zero) if any `host_install` or `install` hook fails.
- **Automated confinement regression suite:** `tests/unit/test_sandbox_confinement.py` parses all four manifests via `bin/sandbox-ctl` on every CI run (`make all`) and enforces deny-by-default `general.capabilities`, zero real-`$HOME` config/state bind mounts, per-service/profile capability boundaries, zero `xdg_runtime: true` on daemons, uniform systemd hardening, zero unused `private_basepath`/`secrets_wait_unlock`, and zero legacy ghosts.

## 4. CLI Extensions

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
  - For static service and helper units, `sandbox-ctl secret-export mypai --all [--refresh]` writes RAM-only `0600` `%t/sandbox-ctl/<unit>.env` files (reused when keys match) loaded via `EnvironmentFile=`, so secrets never sit on disk in `~/.config/systemd/user/*.service`. Generated `*-secrets.service` units set `RemainAfterExit=yes`, and v2 services/helpers default to exponential restart backoff (`RestartMaxDelaySec=120`, `RestartSteps=5`, `StartLimitIntervalSec=600`, `StartLimitBurst=10`). Legacy `schema_version: 1` and `.env` manifest fallbacks have been removed.

## 5. Audit of `system sandbox-sudo.rules` & `--sudo`

- **Current mechanism (`cmd_sudo()`):** `$HOME/.local/bin/{sudo,pkexec}` inside the sandbox symlink to `sandbox-ctl`, fail closed unless `hotshell --sudo` sets `SANDBOX_SUDO_ENABLED="true"`, and invoke host PID 1 via `systemd-run --unit="sandbox-sudo-<ns>.service" --slice="sandbox-sudo.slice"` over `/run/dbus/system_bus_socket`.
- **Security bug in `40-sandbox-sudo.rules` (`sandbox-ctl`):** Currently arms `sandbox_sudo_cache[sessionKey] = now + 300000` *before* returning `AUTH_ADMIN_KEEP`, allowing a post-Cancel second call within 5 minutes to bypass auth.
- **Design decision:** Remove the broken pre-armed JS timer. Default `hotshell --sudo` to clean per-command `AUTH_ADMIN` (or verified caching via a host helper only after exit-0 authentication).

## 6. Antigravity GUI: Inner Sandbox (`Auto` vs. `Turbo`)

Because the `antigravity-gui` profile already runs Antigravity inside `sandbox-ctl`'s `mypai` container (restricting host access to `~/agent-shared`, `/data/download`, and `~/public`), Antigravity's own inner Terminal Sandbox preset (**Auto** vs. **Turbo**) is a second, inner layer with the following practical trade-offs:

- **Token overhead of `Auto` vs. `Turbo`:**

  - **~0%–2%** on normal workspace coding/test sessions (`git`, `make all`, `pytest`, `ruff`, `ty` succeed inside the inner sandbox on the first try; the local policy check itself does not consume conversation tokens).
  - **+1 extra LLM turn** (mostly cached input tokens) only when a shell command hits an inner-sandbox restriction (network, localhost ports, outside-workspace paths) and must retry with `BypassSandbox: true` — reaching **~10%–20%+** only in sessions dominated by unsandboxed localhost/network shell calls.

- **Delay overhead of `Auto` vs. `Turbo`:** ~50–200 ms per sandboxed command, plus human approval click time + ~2–5 s retry latency whenever a command requires `BypassSandbox: true`.
- **Recommendation:** Keep **Auto** for normal coding milestones if you want an extra confirmation guard on network calls and edits inside `~/agent-shared`; switch to **Turbo** for heavy localhost/network sessions where you want zero approval clicks (host isolation is still enforced by `sandbox-ctl`).

---
