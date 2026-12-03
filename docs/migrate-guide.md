# Migration Guide: Unified `mypai` Sandbox (`omp` + `agy` + `antigravity`)

Step-by-step host-side migration from the separate `omp` (`omp.env`) and `antigravity` (`antigravity-launcher.sh`) sandboxes into the unified **`mypai`** sandbox configured by [`mypai.yml`](../mypai.yml).

Run all commands below from a **plain host terminal** (outside any sandbox) with Antigravity GUI closed.

---

## 1. Close Antigravity & Stop Old `omp.service`

1. Close all **Antigravity** GUI windows.
2. Stop the old `omp.service` (Pulse) and confirm `pulse.ts` has exited:
   ```bash
   systemctl --user stop omp.service
   pgrep -af pulse.ts || true
   ```
   *(If `pulse.ts` is still running because it ignores `SIGTERM`, kill it with `pkill -9 -f pulse.ts`.)*

---

## 2. Back Up Existing Sandbox Homes

```bash
cp -a ~/.local/sandbox/omp ~/.local/sandbox/omp.bak
cp -a ~/.local/sandbox/antigravity ~/.local/sandbox/antigravity.bak
```

---

## 3. Install `sandbox-ctl` & Create `mypai` Without Starting (`--no-start`)

From `/home/wuxxin/agent-shared/code/mypai`:

```bash
./submodules/agents-shared/scripts/sandbox-ctl scriptcopy
./submodules/agents-shared/scripts/sandbox-ctl secret install
./submodules/agents-shared/scripts/sandbox-ctl system sandbox-sudo.rules install
./submodules/agents-shared/scripts/sandbox-ctl install mypai --new-config-from . --no-start
```

This creates:
- `~/.local/sandbox/mypai` (new unified sandbox home)
- `~/.config/systemd/user/mypai.yml` & `mypai.service` (stopped)
- `~/.local/bin/{omp,agy,antigravity}` stubs
- `~/.local/share/applications/mypai-antigravity*.desktop` (incl. `Antigravity HotShell`)

---

## 4. Inspect & Handpick-Merge State into `~/.local/sandbox/mypai`

Inspect what exists in both backups first:

```bash
ls -la ~/.local/sandbox/omp.bak
ls -la ~/.local/sandbox/antigravity.bak ~/.local/sandbox/antigravity.bak/.config
```

Copy only the state you want to preserve (skipping stale `.local/bin/sandbox-ctl`, `.local/bin/sudo`, and transient caches):

```bash
# 1. From old omp sandbox (sessions, Mnemopi memory, LifeOS ~/.claude symlink, bun/npm state)
cp -a ~/.local/sandbox/omp.bak/.omp ~/.local/sandbox/mypai/
cp -a ~/.local/sandbox/omp.bak/.claude ~/.local/sandbox/mypai/

# 2. From old antigravity sandbox (Antigravity auth, Gemini/agy state, Electron config)
cp -a ~/.local/sandbox/antigravity.bak/.gemini ~/.local/sandbox/mypai/
mkdir -p ~/.local/sandbox/mypai/.config
cp -a ~/.local/sandbox/antigravity.bak/.config/Antigravity ~/.local/sandbox/mypai/.config/

# 3. Optional: KeePassXC pairing config if present
[ -f ~/.local/sandbox/antigravity.bak/.config/git-credential-keepassxc ] && \
  cp -a ~/.local/sandbox/antigravity.bak/.config/git-credential-keepassxc ~/.local/sandbox/mypai/.config/
```

*(Note: `~/agent-private/lifeos` is already mounted via `general.mounts.private: [lifeos]` in `mypai.yml`. If you have files in `~/agent-private/antigravity` or `~/agent-private/omp`, either move them into `~/agent-private/mypai` or add them under `general.mounts.private` in `mypai.yml`.)*

---

## 5. Verify Before Enabling `mypai.service`

```bash
# Test both bwrap and systemd engines
sandbox-ctl selftest mypai

# Verify CLI stubs and KeePassXC secret injection
omp --version
agy --version
sandbox-ctl run mypai -- env | grep -E 'SANDBOX|GH_TOKEN|HF_TOKEN' || true

# Verify LifeOS hooks bridge
make bridge-test
make bridge-smoke

# Launch Antigravity GUI and verify login & workspaces
antigravity
```

---

## 6. Activate `mypai.service` & Retire Old Units

Once verified:

```bash
systemctl --user disable omp.service
sandbox-ctl start mypai
sandbox-ctl status mypai
```

*(Keep `~/.local/sandbox/omp.bak` and `~/.local/sandbox/antigravity.bak` until you are confident everything works, then remove them manually.)*

---

## Rollback (If Needed)

```bash
sandbox-ctl stop mypai
sandbox-ctl uninstall mypai
systemctl --user enable --now omp.service
```
