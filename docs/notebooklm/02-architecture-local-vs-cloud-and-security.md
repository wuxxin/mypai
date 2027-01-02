# MyPAI Architecture: Local-First Sovereignty & Security Plane

## Why Lightweight `systemd --user` Beats Heavy Containers

Many self-hosted agent platforms wrap every service inside Docker containers, creating daily friction: UID/GID mismatches, duplicated toolchains, slow rebuilds, and fragile GPU/Wayland/PipeWire passthrough.

MyPAI takes a cleaner Linux-native path built on **`systemd --user` + declarative `sandbox-ctl` v2 mount-namespace confinement**:

- **Effortless human + agent co-editing:** Source code, configs, docs, and approved workspaces stay **normal user-owned files**. Humans edit them in any IDE while local and cloud agents work directly on them — zero root daemons, zero UID remapping.
- **Real kernel protection:** Declarative manifests (`mypai.yml`, `local-inference.yml`, `signal.yml`, `syncthing.yml`) confine every service and agent profile inside deny-by-default Linux mount namespaces with `xdg_runtime: false`, `dbus: false`, `audio: false`, and `ProtectProc=invisible`.
- **Hidden real `$HOME`:** Sandboxed services never see the user's real home directory, SSH keys, browser profiles, or KeePassXC database. They see only an isolated sandbox home plus explicitly allowlisted, path-symmetric mounts.

```mermaid
flowchart LR
    Local["Local Private Tier<br/>(lifeos, pim, workboard, device)"] -->|"admin / coordinator / peer"| GW["mypai-gateway (:22085)<br/>8-Token Middleware &<br/>Sole PIM Secret Vault"]
    Cloud["Cloud / Shared Tier<br/>(0 private mounts)"] -->|"admin-cloud / peer-cloud"| GW
    GW -.->|"403 on PIM / private cards"| Cloud
    GW <-->|"desktop-bridge (principal_verified)"| Host["Host mypai-desktop-bridge<br/>Bauchbinde, MPRIS+, Ephemeral Workers"]
    Dagu["Dagu v2.32.1<br/>(0 PIM secrets)"] -->|"dagu-internal"| GW
```

---

## Cryptographic 8-Token Local-vs-Cloud Split

Every caller authenticates to `mypai-gateway` (`127.0.0.1:22085`, PostgreSQL 18 with `pgvector` and `pgroonga`) with its own KeePassXC-backed Bearer credential. Gateway derives identity strictly by constant-time SHA-256 digest lookup against `principal_role_tokens` — zero spoofable role headers exist.

In Milestone 23, `RoleBearerAuthMiddleware` enforces a **central declarative `ROUTE_POLICIES` table** across **8 cryptographically role-bound tokens**, explicitly separating local and cloud callers with `cloud_restricted = true`:

| Token ID | Assigned To | `cloud_restricted` | `principal_verified` | MCP Tools | Scope |
| :--- | :--- | :---: | :---: | :---: | :--- |
| **`token:admin`** | Local `local-lifeos`, host CLI | `false` | `false` | **47** | Full local MCP + PIM + `HIGH-RISK` host upgrade/restart requests |
| **`token:admin-cloud`** | `antigravity-gui` (cloud admin) | **`true`** | `false` | **36** | Cloud admin minus all 11 `pim_*` tools; `403` on private routes/cards |
| **`token:coordinator`** | `session:principal-chat` | `false` | `false` | **45** | Peer coordination, PIM, workflows, Board, media/MPRIS; no `/v1/system/*` |
| **`token:peer`** | `session:lifeos-ops`, local workers | `false` | `false` | **38** | Inform/ask/approval, PIM, Board, media, read-only peers |
| **`token:peer-cloud`** | `session:agy-ops`, cloud Dagu workers | **`true`** | `false` | **27** | Non-private cloud peer minus all 11 `pim_*` tools; `403` on private data |
| **`token:dagu-internal`** | `mypai-dagu`, `dagu-local`, `dagu-cron` | `false` | `false` | **31** | Internal workflow/Board/HITL callbacks & privileged-worker requests |
| **`token:limited`** | `AGY_EPHEMERAL=1`, ephemeral workers | **`true`** | `false` | **9** | Minimal inform/ask/media only; `403` on `/v1/overview` & `/v1/pim/*` |
| **`token:desktop-bridge`** | Host `mypai-desktop-bridge` only | `false` | **`true`** | **9** | Sole identity minting `/v1/ui/tickets`, resolving approvals, and brokering host ops |

**Fail-closed cloud isolation:** Cloud-restricted tokens (`admin-cloud`, `peer-cloud`, `limited`) receive HTTP `403` before handlers run on `/v1/pim/*`, `/v1/biofeedback/{checkin,log}`, `/v1/chat/{turns,stream,starters}`, `/v1/voice-notes`, presence mutations, private session management, private attachments, private media input roots, private approval plans, private Dagu DAG metadata, and `private_required` Board cards. Mixed endpoints (`/v1/overview`, `/v1/board/{cards,summary}`) apply row-level filtering and redaction.

Browser tabs and `mypai-console` (running an ephemeral in-memory `WebKit.NetworkSession`) never touch any Bearer token. They authenticate strictly via `HttpOnly; SameSite=Strict` cookies + constant-time `X-CSRF-Token` + Same-Origin checks (with `POST /ui/login` brute-force backoff: 5 failures → 30s `429`). Sensitive UI routes — live session traces, `/pulse/*`, and `/dagu/*` single-origin proxies — reject Bearer tokens with HTTP `401`.

---

## Single Role-Gated `mypai` MCP (47 Tools)

One stdio MCP server (`bin/mypai-mcp`) queries `GET /v1/mcp/capabilities` at startup and exposes strictly the tool subset allowed by the caller's token and ephemeral flag:

- **Peers (7):** `peers_policy`, `list_peers`, `send_peer`, `read_inbox`, `start_peer`, `abort_peer`, `stop_peer` over Gateway's single persistent `daemon.sock` hub.
- **Principal I/O (6) & Work Board (7):** `principal_{inform,request_approval,list_approvals,ask_question,react,gateway_health}` and `board_{list,get,create,update,action,merge,plan}`.
- **Local-Only PIM Vault (11):** `pim_summary`, `pim_sync`, `pim_mail_list`, `pim_mail_read`, `pim_mail_draft`, `pim_mail_move`, `pim_mail_flag`, `pim_cal_list`, `pim_cal_upsert`, `pim_contacts_list`, `pim_contacts_upsert` — automatically stripped from `admin-cloud`, `peer-cloud`, `limited`, and ephemeral callers.
- **Media, Documents & Desktop Control (9):** `list_media_models`, `transcribe_audio`, `speak_text`, `embed_text`, `generate_image`, `extract_document` (via shared `src/mypai/media_client.py` with `os.killpg` cleanup), host-bridged `desktop_play_sound`, multi-player `desktop_mpris` (`players | select_player | launch_default`), and `desktop_banner` (`Bauchbinde` inserts).
- **Workflows (4):** `dagu_read`, `dagu_change`, `dagu_execute`, `dagu_watch` — fronted by Gateway with `src/mypai/privacy.py` (single canonical private-path guard SSOT) blocking private paths and `mypai pim`/`mypai lifeos` commands from cloud specs.
- **Privileged Profiles & Host Ops (3):** `privileged_run` plus `admin`/`admin-cloud`-gated `gateway_system_upgrade` and `gateway_system_restart` (always requiring `HIGH-RISK` human approval).

---

## Gateway as Sole PIM Secret Vault (Reversible-Only)

In Milestone 23, `PIM_{IMAP,CALDAV,CARDDAV}_PASSWORD` live **exclusively inside `mypai-gateway`**. Zero PIM credentials and zero mail/calendar CLI binaries exist inside `mypai-dagu-local`, `mypai-dagu-cron`, or `local-lifeos` sandboxes.

- **Pure-Python runtime (`src/mypai/gateway/{pim_backend,pim}.py`):** Built-in `ImapBackend`, `CalDavBackend`, and `CardDavBackend` own `~/agent-private/pim/state/latest.json` plus PostgreSQL `pim_audit_log` and `pim_cache_state` metadata tables.
- **Strictly reversible & read-only surface:** Local roles can sync, list/read mail, create IMAP drafts, move or flag folders, and read/upsert slim CardDAV/CalDAV records. External SMTP sending and permanent `EXPUNGE`/deletes are **not wired** — saving outbound email for a future Judge/Approval pipeline.
- **Thin client:** `mypai pim` is strictly a lightweight Gateway client with zero direct credentials.

---

## Path-Symmetric Storage Tiers & Ephemeral Privileged Workers

Real-`$HOME` ZFS mounts follow **identical host ↔ sandbox paths** across the entire Private Tier:

- **Private Tier (local-only services & profiles):** `~/agent-private/{lifeos,pim,workboard}`, `~/private`, `~/public`, `~/picture` (including screenshots), `~/document`, `~/download`, and `~/device` (device-first Syncthing roots for camera, documents, audio notes, and inbox drops).
- **Cloud / Shared Tier (zero private mounts):** `~/agent-shared`, read-only `~/public:ro` where needed, and `/data/public/machine-learning:ro`. Cloud agents collaborate with private local workflows strictly through the warm **`session:lifeos-ops`** message-passing airlock (isolated from cloud **`session:agy-ops`**).
- **Host-Only Tier (`mypai-desktop-bridge` exclusively):** GNOME/Mutter D-Bus, `Bauchbinde`, MPRIS+ (restricted to explicit allowlisted `.desktop` launchers), XDG portal capture, host preference proxy, and privileged ephemeral workers.

### Four Host-Brokered Ephemeral Privileged Profiles (`sandbox-ctl run --secret`)

Zero persistent privileged daemons exist. Four pre-declared profiles run only after preflight, SHA-256 TOCTOU digest binding, and **`HIGH-RISK` (`cc_both` Desktop + Signal) human approval**:

1. **`git-push`:** Authenticated repository push via ephemeral RAM-only credentials.
2. **`gh-pr-merge`:** Scoped pull-request merge via transient unit.
3. **`web-task`:** Isolated authenticated external web task.
4. **`hotrun-omp-real-home`:** Detached, 100% local Strata `omp` session with full real-`$HOME` access (`sandbox-ctl hotrun --all-access`), registered on `daemon.sock` / `#/sessions` for local steering with `$HOME` path scrubbing for cloud callers.

Every `run --secret` job injects KeePassXC secrets strictly in memory via valueless `systemd-run --user --setenv=KEY` inside a fresh transient unit (`PrivateTmp`, `NoNewPrivileges=yes`, `ProtectSystem=strict`, `ProtectProc=invisible`) and erases the process, cgroup, and memory pages immediately on exit.
