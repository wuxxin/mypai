---
name: sandbox-ctl
description: Inspect active sandbox capabilities via SANDBOX_CAPS / SANDBOX / SANDBOX_ENGINE and operate cleanly inside sandbox-ctl v2 containers across mypai, local-inference, signal, and syncthing. Use when checking permissions, systemd/sudo availability, mounts, resource limits, KeePassXC secrets, sandbox-ctl run --secret privileged ephemeral runner, or deploying manifest changes.
---

# `sandbox-ctl` Agent Self-Check & Manifest Contract

<system-conventions>
RFC 2119 applies to MUST, REQUIRED, SHOULD, RECOMMENDED, MAY, OPTIONAL. `NEVER` and `AVOID` MUST be interpreted as aliases for `MUST NOT` and `SHOULD NOT` respectively.
</system-conventions>

<critical>
- **Deploy via Principal Gateway, not manual host commands:** NEVER ask the principal to run manual host `sandbox-ctl install` or `systemctl --user restart` when `mypai-gateway` (`:22085`) is available. Prefer `mypai` MCP `gateway_system_upgrade` / `gateway_system_restart` (or `POST http://127.0.0.1:22085/v1/system/{upgrade,restart}` with `token:admin` `MYPAI_GATEWAY_TOKEN`).
- **Canonical repo manifests:** Edit `./{mypai,local-inference,signal,syncthing}.yml` in the `mypai` repo — NEVER edit only `~/.config/systemd/user/*.yml`.
- **Fail-closed escalation:** When `sudo` is absent from `SANDBOX_CAPS`, `sudo`/`pkexec` exit `1` — NEVER retry in a loop.
</critical>

## Session Self-Check

Run one command to inspect your active sandbox boundary without parsing emojis on `SANDBOX_NAME`:

```bash
echo "sandbox=${SANDBOX:-none} name=${SANDBOX_NAME:-} engine=${SANDBOX_ENGINE:-} caps=${SANDBOX_CAPS:-}"
```

- **`SANDBOX` unset:** Host shell; no sandbox containment applies.
- **`SANDBOX` set:** `$HOME` is the relocated persistent sandbox home (default `~/.local/sandbox/$SANDBOX`, overridable via `persistent_home` — e.g. `signal-cli`, `syncthing`, `local-inference`); real host `~/.config` and `~/.local` are invisible.
- **Parse `SANDBOX_CAPS` (comma-separated tokens):**
  - **Session mode:** `exec` | `run` | `hotrun` | `shell` | `hotshell` | `guishell` | `service`
  - **Elevation:** `sudo` (Polkit escalation via `hotrun --sudo` / `hotshell --sudo`), `all_access` (host `$HOME` mounted R/W at `~/real_home`)
  - **Capabilities:** `network`, `xdg_runtime`, `ssh_auth`, `wayland`, `x11`, `audio`, `dbus`, `systemd`, `hardware`, `ipc_share`, `pid_share`, `keepassxc_browser_socket`, `user_podman`, `kvm`

## Rules by `SANDBOX_CAPS`

1. **`systemd` absent:** NEVER run `systemctl --user start|stop|restart`. Request restarts/upgrades via `gateway_system_restart` / `gateway_system_upgrade` MCP (or `POST http://127.0.0.1:22085/v1/system/{restart,upgrade}` authenticated with `token:admin` `MYPAI_GATEWAY_TOKEN`). Inspect via `journalctl --user`, `ps`, `pgrep`, `/proc`, or Gateway `GET /v1/{mypai,proc}`.
2. **`sudo` absent:** `sudo` and `pkexec` fail closed (`exit 1`). NEVER retry in a loop.
3. **`wayland` / `x11` absent:** No GUI display forwarding (host Polkit password dialogs still work when `sudo` is present).
4. **`network` absent:** Network namespace is isolated (`PrivateNetwork=yes` / `--unshare-net`).
5. **`xdg_runtime: false` with `audio: true` or `helpers:`:** Daemon services mask `/run/user/<uid>` with a private tmpfs (`xdg_runtime: false`); setting `audio: true` still exposes ONLY PipeWire/PulseAudio sockets (`mypai-pulse`, `local-lifeos`), and opting into `helpers: [<name>]` mounts ONLY that helper's `RuntimeDirectory` (`desktop-bridge` → `mypai-gateway`; `dbus-secrets` → `mypai-dagu` & `headless-agy`).

## Schema v2 Manifests (4 Repo Manifests)

| Manifest | `persistent_home` | Layers / Scope |
| :--- | :--- | :--- |
| `mypai.yml` | `~/.local/sandbox/mypai` | `mypai.{slice,target}` (`60s` `mypai.timer`), `mypai-{io,core,workflows}`, host helpers (`mypai-desktop-bridge` incl. SNI tray, XDG `GlobalShortcuts`, `Ctrl+Alt+Space` dictation & privileged ephemeral runner; `mypai-dropdown` GNOME Quake console; `mypai-dbus-secrets-proxy`), services (`mypai-{gateway,pulse,dagu,dagu-local,dagu-cron}`), profiles (`antigravity-gui`, `headless-agy`, `local-lifeos`) |
| `local-inference.yml` | `~/.local/sandbox/local-inference` | `local-inference.{slice,target}` (`local-{router,chat-strata,tiny,embedding,fim,stt,tts}` + disabled `local-{rerank,image}`) |
| `signal.yml` | `~/.local/sandbox/signal-cli` | `mypai-signal-cli.service` (`:20888` pure JSON-RPC + SSE, `mypai-io.slice`) |
| `syncthing.yml` | `~/.local/sandbox/syncthing` | `syncthing.service` (`:8384` / `:22000`, `mypai-io.slice`, exact unit name preserved for GNOME applet) |

- **Dual-mode resolution:** `${LAUNCHER_INSTALL_SOURCE}` and `${LAUNCHER_BIN_DIR}` resolve to repo / `~/.local/bin` (dev-repo) or `/usr/share/mypai` / `/usr/bin` (AUR `mypai-git`).
- **Validated `systemd:` resource-limit directives:** `limit_memlock`, `limit_as`, `limit_data`, `limit_rss`, `limit_stack`, `memory_max`, `memory_high`, `memory_swap_max`, `tasks_max`, `cpu_weight`.
- **Offline dry-run validation:** Run `sandbox-ctl render <manifest.yml>` to parse, validate, and print generated `.slice`/`.target`/`.timer`/`.service` units without modifying disk.
- **Host dictation boundary:** PipeWire mic capture, MPRIS/sink mute-restore, `wl-copy`, and XDG `RemoteDesktop` `Ctrl+V` stay strictly inside local keyboard-initiated `mypai-desktop-bridge` — NEVER exposed over HTTP or `desktop-bridge.sock` to sandboxed agents.

## KeePassXC Secrets (`kpxc://`, `?kpxc://`) & Privileged Ephemeral Runner

- **Required URI:** `kpxc://[<group>/][<user>@]<target>[:<field>]` (default field `password`; optional `username`, `url`, `totp`, or `KPH: <attr>`).
- **Optional URI (`?` prefix):** `?kpxc://...` (e.g. `PIM_*_PASSWORD` in `mypai.yml`) — silently omitted when absent in KeePassXC instead of failing unit startup.
- **Runtime delivery:** Persistent units depend on `<unit>-secrets.service` (`Type=oneshot`, `RemainAfterExit=yes`, `secrets_wait_unlock: 120`) writing RAM-only `0600` `%t/sandbox-ctl/<unit>.env`.
- **Privileged ephemeral runner (`sandbox-ctl run --secret`):** Ephemeral secret-bearing runs use valueless `systemd-run --user --setenv=KEY` (inheriting secret values from parent env — zero secrets on argv or disk), hardened with `ProtectProc=invisible`, `PrivateTmp=yes`, `NoNewPrivileges=yes`, `ProtectSystem=strict`, `KeyringMode=private`, `UMask=0077`, secret output scrubbing (raw + URL/base64), and strict profile/args/mount allowlisting rejecting `kpxc://` injection.
- **Secrets confinement:** Keep sensitive secrets scoped to the exact service/profile that needs them:
  - 6 role-bound Gateway tokens (`MYPAI_TOKEN_{ADMIN,COORDINATOR,PEER,LIMITED,DAGU_INTERNAL,DESKTOP_BRIDGE}`) strictly on `mypai-gateway`; clients/helpers/workers receive only their single scoped `MYPAI_GATEWAY_TOKEN`.
  - `PRINCIPAL_GATEWAY_UI_PASSWORD` strictly on `mypai-gateway`.
  - `DAGU_AUTH_BASIC_PASSWORD` strictly on `mypai-dagu` and `mypai-gateway` (never on Dagu workers or agent sandboxes).
  - `PIM_*_PASSWORD` strictly on `local-lifeos`, `mypai-gateway`, `mypai-dagu-local`, and `mypai-dagu-cron`.

## Gateway Deployment & Host CLI Reference

Prefer `gateway_system_upgrade(target="mypai")` via `mypai` MCP (`token:admin`), or raw HTTP:

```bash
curl -sf -X POST http://127.0.0.1:22085/v1/system/upgrade \
  -H "Authorization: Bearer ${MYPAI_GATEWAY_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"target":"mypai"}'   # mypai | signal | syncthing | local-inference | all
```

Direct host CLI (outside sandbox only — e.g. bootstrap or recovery when Gateway is down):

```bash
sandbox-ctl render ./mypai.yml
sandbox-ctl install mypai --new-config-from .
sandbox-ctl selftest mypai
sandbox-ctl secret-export mypai --all [--refresh]
sandbox-ctl run|shell [--profile <name>] [--gui] [--mount host:sandbox[:ro]] [--secret "VAR=kpxc://..."] <app> [cmd...]
sandbox-ctl hotrun|hotshell [--profile <name>] [--gui] [--sudo] [--all-access] [--mount ...] [--secret ...] <app> [cmd...]
```

<critical>
- Check `SANDBOX_CAPS` before assuming `systemd`, `sudo`, GUI, or network access.
- Edit repo `*.yml` manifests, verify with `sandbox-ctl render`, and deploy via `gateway_system_upgrade` (`POST /v1/system/upgrade` with `token:admin`).
</critical>
