---
name: sandbox-ctl
description: Inspect active sandbox capabilities via SANDBOX_CAPS / SANDBOX / SANDBOX_ENGINE and operate cleanly inside sandbox-ctl containers (mypai). Use when checking permissions, systemd/sudo availability, mounts, or KeePassXC secrets.
---

# `sandbox-ctl` Agent Self-Check & Capability Rules

Run one command to inspect your sandbox boundary without parsing emojis:

```bash
echo "sandbox=${SANDBOX:-none} engine=${SANDBOX_ENGINE:-} caps=${SANDBOX_CAPS:-}"
```

- **If `SANDBOX` is unset:** you are on the host with no sandbox containment.
- **If `SANDBOX` is set:** `$HOME` is `~/.local/sandbox/$SANDBOX`. Parse **`SANDBOX_CAPS`** (comma-separated tokens):
  - **Session mode token:** `run` | `hotrun` | `shell` | `hotshell` | `service`
  - **Elevation tokens:** `sudo` (Polkit escalation via `hotrun --sudo` / `hotshell --sudo`), `all_access` (host `$HOME` at `~/real_home`)
  - **Capability tokens:** `xdg_runtime`, `ssh_auth`, `wayland`, `x11`, `audio`, `dbus`, `systemd`, `hardware`, `ipc_share`, `pid_share`, `keepassxc_browser_socket`, `user_podman`, `kvm`

## Rules by `SANDBOX_CAPS`

1. **`systemd` absent:** Do **not** run `systemctl --user start/stop/restart`. Inspect via `journalctl --user`, `ps`, `pgrep`, or `/proc`.
2. **`sudo` absent:** `sudo` / `pkexec` fail closed (`exit 1`). Do not retry in a loop.
3. **`wayland` / `x11` absent:** No GUI display forwarding (Polkit password dialogs still work on the host when `sudo` is present).
4. **Canonical config:** Edit `./mypai.yml` in the `mypai` repo (never only `~/.config/systemd/user/mypai.yml`) and sync from the host with `sandbox-ctl install mypai --new-config-from .`.
5. **CLI invocation (host):**
   - `sandbox-ctl run|shell [--profile <name>] [--gui] [--mount host:sandbox[:ro]] [--secret "VAR=kpxc://..."] <sandboxid> [binary args...]`
   - `sandbox-ctl hotrun|hotshell [--profile <name>] [--gui] [--sudo] [--all-access] [--mount ...] [--secret ...] <sandboxid> [binary args...]`
