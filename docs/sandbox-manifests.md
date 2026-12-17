# Sandbox Manifests & `sandbox-ctl` (`mypai.yml`)

Reference for the declarative `sandbox-ctl` manifests (`mypai.yml`, `signal.yml`, `syncthing.yml`) that define the unified `mypai` sandbox, systemd `--user` services, host helpers, wrapper binaries, and desktop entries. 

Typed **Python 3** `sandbox-ctl` reading YAML manifests (`~/.config/systemd/user/<name>.yml`, canonical source `./mypai.yml`, `./signal.yml`, `./syncthing.yml`).

## 1. Live v2 Manifest Layout (`mypai.yml`)

The full schema reference (every key, systemd knobs, secrets, KeePassXC) is canonical in [`sandbox-ctl`](../submodules/agents-shared/docs/tools/sandbox-ctl.md#schema-v2-multi-service-layered-slicestargets-scoped-helpers); this page only describes how the mypai manifests use it.

Top-level keys used by [`mypai.yml`](../mypai.yml):

| Key | Purpose in mypai |
| :--- | :--- |
| `schema_version: 2`, `name`, `engine`, `private_basepath`, `init_default_project` | Identity and workspace root (`~/agent-private`). |
| `secrets_wait_unlock: 120` | Seconds to poll the KeePassXC BrowserServer socket for unlock before failing. |
| `host_seeds` | Host files copied into the sandbox home (preserve or overwrite). |
| `slices` | `mypai` parent plus `mypai-io`, `mypai-core`, `mypai-workflows` envelopes (`cpu_weight`, `memory_high`, `memory_max`). |
| `targets` | `mypai.target` plus per-layer targets; `startup_delay: 60s` generates `mypai.timer` so KeePassXC unlocks first. |
| `general` | Defaults inherited by services, profiles and wrappers: `capabilities`, `mounts` (`sandbox` deep-research dirs + `~/agent-shared`, `/data/download`, `~/public`; **no** `private: [lifeos]`), `env`, `secrets`. |
| `helpers` | Unsandboxed host companions (`mypai-desktop-bridge`, `mypai-dbus-secrets-proxy`) running from `~/.local/bin/` with `expose_sockets`; sockets reach a consumer only if it lists the helper in `helpers: [...]`. |
| `services` | Sandboxed daemons (`mypai-gateway`, `mypai-pulse`, `mypai-dagu`, `mypai-dagu-local`). |
| `profiles` | Named run profiles (`antigravity-gui`, `headless-agy`, `local-lifeos` — where `local-lifeos` explicitly adds `mounts.private: [lifeos]`). |
| `hooks` | Host-side (`host_install` / `host_uninstall`) and sandboxed (`install` / `uninstall`) deployment hooks installing the self-contained runtime (`~/.local/share/mypai/src/mypai`, `~/.local/bin/*`, configs, DAGs) with zero repo-path lookups at runtime. |
| `wrapper` | Binaries replaced by `~/.local/bin/<name>` symlinks to `sandbox-ctl` (`antigravity`; while `omp-call`, `agy-call`, thin outer wrappers `omp` / `agy` / `lifeos`, and `workflow-{approval,notify}` are deployed to `~/.local/bin/` via hooks). |
| `desktop` | Generated `.desktop` entries. |

Uniform keys: `capabilities`, `mounts`, `env`, `env_files` and `secrets` have identical names in `general`, `services.*`, `helpers.*` and `profiles.*` (no `additional_*` prefixes). `signal.yml` and `syncthing.yml` follow the same schema.

Layering detail (units, sockets, sleep/ordering) is in [Services](services.md).

## 2. Kernel Mount Isolation, `mypai-dagu-local` & Hardening

### Explicit `private: [lifeos]` Mounting

`private: [lifeos]` (`~/agent-private/lifeos`) is **removed from `general.mounts`** in [`mypai.yml`](../mypai.yml) so interactive cloud harnesses (`antigravity`, `agy-call`, `omp-call --cloud`), plain `omp`, and Dagu cloud steps never have `~/agent-private/lifeos` mounted in their container namespace.

It is mounted **explicitly and exclusively** on four entries:

1. `profiles.local-lifeos` — selected on the host by `omp-call --local --lifeos` / `lifeos` (inside the sandbox, `omp-call` verifies `$LIFEOS_CONFIG_DIR` exists and fails closed otherwise, and hard-rejects `--cloud --lifeos`).
2. `services.mypai-gateway` — mounts `private: [lifeos]` and `~/device:device`, plus `mypai-desktop-bridge` (`desktop-bridge.sock`) for `principal-chat` / `peer-controller` RPC sessions.
3. `services.mypai-pulse` — mounts `private: [lifeos]` for LifeOS hooks and `:31337` observability.
4. `services.mypai-dagu-local` — dedicated local/LifeOS Dagu worker (`dagu worker --config ~/.config/dagu/config.yaml --worker.coordinators 127.0.0.1:50055 --worker.id local-lifeos --worker.labels lane=local,lifeos=true --worker.max-active-runs 1 --worker.health-port 0 --worker.shutdown-timeout 15s --peer.insecure`) in `mypai-workflows.slice` (`part_of`/`wanted_by: mypai-workflows.target`, `after`/`wants: [mypai-dagu.service, mypai-gateway.service]`), with `workdir: $LIFEOS_CWD`, `mounts.private: [lifeos]`, and **no** `helpers:` (`mypai-dbus-secrets-proxy` absent).

By contrast, `services.mypai-dagu` (`dagu start-all` + gRPC coordinator `127.0.0.1:50055`, `--peer.insecure`) runs with `workdir: $HOME/agent-shared`, has **no** `private: [lifeos]` mount, explicitly sets `LIFEOS_*` env vars to `null`, and mounts `mypai-dbus-secrets-proxy` (`dbus-secrets.sock`) so cloud `agy-call --workflow` steps work without touching private LifeOS data.

The canonical classification of every Real, Convention, and Irrelevant boundary lives in [Architecture — Security Boundaries & Local-vs-Cloud Matrix](architecture.md#4-security-boundaries-local-vs-cloud-matrix).

### `sandbox-ctl` & Manifest Hardening

- **`xdg_runtime: false` runtime masking:** When `capabilities.xdg_runtime: false` (used by [`signal.yml`](../signal.yml) and [`syncthing.yml`](../syncthing.yml)), `sandbox-ctl` unsets `XDG_RUNTIME_DIR` and masks `/run/user/<uid>` with `InaccessiblePaths` (systemd) or `--tmpfs` (bwrap), falling back to an empty `TemporaryFileSystem` only when explicit `expose_sockets` or `mounts.extra` targets reside under it.
- **`dbus: false` socket masking:** When `capabilities.dbus: false` (and not `all_access`), `sandbox-ctl` masks `/run/dbus/system_bus_socket` (`InaccessiblePaths=-/run/dbus/system_bus_socket` in systemd; `--tmpfs /run/dbus` in bwrap).
- **`signal.yml` minimal mounts:** [`signal.yml`](../signal.yml) sets `xdg_runtime: false`, `dbus: false`, `mounts.extra: []`, `protect_proc: invisible`, and `restrict_namespaces: yes` for `mypai-signal-cli` (`:20888` JSON-RPC + SSE; `mypai-signal-rest-api` retired in Phase 8 M3).
- **`persistent_home` symlink-escape guards:** `_ensure_mount_target`, `_validate_and_mkdir_under`, and `_safe_target_under` reject `..` components and symlink targets pointing outside `persistent_home` before creating mount points or copying `host_seeds`.
- **Atomic executable updates & fail-closed install:** `_atomic_copy_exec` writes via temporary file + `fsync` + `os.replace` (`0755`, no-op when `src.resolve() == dst.resolve()`) across `scriptcopy`, `cmd_install`, and `initialize_sandbox`. `cmd_install` aborts immediately (returning non-zero) if any `host_install` or `install` hook fails.
- **Safe `resolve_target_cwd` fallback:** When the host CWD is under `$HOME` but outside every mounted path in `persistent_home`, `resolve_target_cwd` falls back to `$HOME` (or `$HOME/real_home` under `all_access`) instead of passing an unmounted host path.

## 3. CLI Extensions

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

## 4. Audit of `system sandbox-sudo.rules` & `--sudo`

- **Current mechanism (`cmd_sudo()`):** `$HOME/.local/bin/{sudo,pkexec}` inside the sandbox symlink to `sandbox-ctl`, fail closed unless `hotshell --sudo` sets `SANDBOX_SUDO_ENABLED="true"`, and invoke host PID 1 via `systemd-run --unit="sandbox-sudo-<ns>.service" --slice="sandbox-sudo.slice"` over `/run/dbus/system_bus_socket`.
- **Security bug in `40-sandbox-sudo.rules` (`sandbox-ctl:1965`):** Currently arms `sandbox_sudo_cache[sessionKey] = now + 300000` *before* returning `AUTH_ADMIN_KEEP`, allowing a post-Cancel second call within 5 minutes to bypass auth.
- **Design decision:** Remove the broken pre-armed JS timer. Default `hotshell --sudo` to clean per-command `AUTH_ADMIN` (or verified caching via a host helper only after exit-0 authentication).

## 5. Antigravity GUI: Inner Sandbox (`Auto` vs. `Turbo`)

Because the `antigravity-gui` profile already runs Antigravity inside `sandbox-ctl`'s `mypai` container (restricting host access to `~/agent-shared`, `/data/download`, and `~/public`), Antigravity's own inner Terminal Sandbox preset (**Auto** vs. **Turbo**) is a second, inner layer with the following practical trade-offs:

- **Token overhead of `Auto` vs. `Turbo`:**

  - **~0%–2%** on normal workspace coding/test sessions (`git`, `make all`, `pytest`, `ruff`, `ty` succeed inside the inner sandbox on the first try; the local policy check itself does not consume conversation tokens).
  - **+1 extra LLM turn** (mostly cached input tokens) only when a shell command hits an inner-sandbox restriction (network, localhost ports, outside-workspace paths) and must retry with `BypassSandbox: true` — reaching **~10%–20%+** only in sessions dominated by unsandboxed localhost/network shell calls.
- **Delay overhead of `Auto` vs. `Turbo`:** ~50–200 ms per sandboxed command, plus human approval click time + ~2–5 s retry latency whenever a command requires `BypassSandbox: true`.
- **Recommendation:** Keep **Auto** for normal coding milestones if you want an extra confirmation guard on network calls and edits inside `~/agent-shared`; switch to **Turbo** for heavy localhost/network sessions where you want zero approval clicks (host isolation is still enforced by `sandbox-ctl`).

---

