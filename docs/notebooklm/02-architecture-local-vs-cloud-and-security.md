# MyPAI Architecture: Lightweight `systemd --user`, Security & Control Plane

## Why Lightweight `systemd --user` Beats Heavy Containers

Many self-hosted agent stacks wrap every tool inside Docker containers. For a personal daily workstation, containers create constant friction: UID/GID ownership mismatches, stale bind volumes, duplicated toolchains, slow rebuild loops, and awkward GPU/Wayland/PipeWire passthrough.

MyPAI takes a cleaner Linux-native approach built on **`systemd --user` + declarative `sandbox-ctl` v2 mount-namespace confinement**:

- **Effortless human + agent co-editing:** All source code, configs, docs, and approved workspaces stay **normal user-owned files** on the host filesystem. Humans open them in an IDE or terminal while local and cloud agents edit them directly — zero root daemons, zero UID remapping, zero container copy overhead.
- **Real kernel protection for everything sensitive:** Declarative manifests (`mypai.yml`, `local-inference.yml`, `signal.yml`, `syncthing.yml`) wrap each service and agent profile in deny-by-default Linux mount namespaces (`bubblewrap` + systemd hardening) with `xdg_runtime: false`, `dbus: false`, `audio: false`, and `ProtectProc=invisible`.
- **Real `$HOME` stays hidden:** Sandboxed services never see the user's real home directory, browser profiles, SSH keys, or KeePassXC database file. They see only an isolated persistent sandbox home plus explicitly allowlisted workspace mounts.

Every trust boundary in MyPAI is classified honestly as **Real** (kernel namespace, separate role credential, or fail-closed middleware), **Convention** (explicitly supervised policy), or **Irrelevant** (accepted low-risk loopback behavior).

---

## Six Cryptographically Role-Bound Gateway Tokens

In Milestone 21, MyPAI eliminated shared Bearer tokens, ad-hoc callback files, and every trace of spoofable role headers (`X-MyPAI-Peers-Role` is permanently deleted).

Every caller authenticates to the **Principal Gateway** (`mypai-gateway` on `127.0.0.1:22085`, backed by PostgreSQL 18 with `pgvector` and `pgroonga`) with its own **KeePassXC-backed, role-bound Bearer credential**. Gateway derives `(caller_role, principal_verified)` strictly by constant-time SHA-256 digest lookup against `principal_role_tokens`:

| Role Identity | Assigned To | `principal_verified` | Scope |
| :--- | :--- | :---: | :--- |
| **`admin`** | Interactive admin harnesses | `false` | Full role-allowed MCP tools + `HIGH-RISK` approval-gated host upgrade/restart requests |
| **`coordinator`** | `session:principal-chat` | `false` | Peer coordination, workflows, Work Board, devices, media/MPRIS; zero `/v1/system/*` access |
| **`peer`** | `session:lifeos-ops`, `session:agy-ops`, standard workers | `false` | Inform/ask/approval, board, media, read-only peers; cannot start/stop peers or request system ops |
| **`limited`** | Ephemeral one-shot workers | `false` | Minimal inform/ask/media only; zero workflow or peer mutations |
| **`dagu-internal`** | Dagu coordinator and workers | `false` | Internal Work Board/HITL callbacks and structured privileged-worker requests |
| **`desktop-bridge`** | Host `mypai-desktop-bridge` only | **`true`** | Sole Bearer identity allowed to mint single-use `/v1/ui/tickets` for `mypai-dropdown`, resolve approvals/asks, post presence, and broker approved host ops |

Browser sessions and the preloaded GNOME Quake Dropdown (`mypai-dropdown`, running an **ephemeral in-memory `WebKit.NetworkSession`**) never hold any Bearer credential in DOM or JS. They authenticate strictly via `HttpOnly; SameSite=Strict` cookies + constant-time `X-CSRF-Token` + Same-Origin checks. Sensitive read-only routes (live session traces, telemetry drill-downs, PIM, Bio-Feedback) and single-origin backhatch proxies explicitly reject Bearer credentials with HTTP `401`.

---

## Single Role-Gated `mypai` MCP & Gateway-Unified Control Plane

Instead of wiring four separate MCP servers into every harness with uneven permissions, Milestone 21 unified all agent control-plane access through **one role-gated `mypai` MCP (`bin/mypai-mcp`)** talking exclusively to `mypai-gateway`:

- **Server-computed tool surface:** On startup, `bin/mypai-mcp` queries `GET /v1/mcp/capabilities`. Gateway computes and filters the exact advertised tool roster strictly from the caller's role-bound credential and ephemeral flags (35 tools for `admin`, 33 for `coordinator`, 27 for `peer`, 9 for `limited`/ephemeral).
- **Gateway-owned `daemon.sock` mesh:** `mypai-gateway` owns the single persistent connection to the `omp` peer mesh (`GatewayMeshHub`), eliminating per-agent bridge connections and giving `#/sessions` and MCP peer tools one unified source of truth.
- **Gateway-mediated local media & desktop control:** Audio transcription, speech synthesis, embeddings, image generation, document extraction (`xberg`), desktop sound alerts, and MPRIS music playback route cleanly through Gateway `/v1/media/*` (delegating desktop sound/MPRIS over `desktop-bridge.sock` so `mypai-gateway` keeps strict `audio: false` and `dbus: false`).
- **Single-origin proxies (`/pulse/*`, `/dagu/*`):** Both Pulse (`:31337`) and Dagu (`:22080`) sit behind `mypai-gateway` as UI-cookie-only Principal backhatches (`401` on Bearer). Agent sandboxes carry zero Dagu Basic Auth credentials and reach workflows strictly through Gateway `/v1/workflows/*`, where token role and cloud privacy boundaries are enforced fail-closed in one place.

---

## Host-Brokered Ephemeral Privileged Workers (`sandbox-ctl run --secret`)

MyPAI draws a strict line between routine service credentials and high-privilege credentials (write-scoped GitHub credentials, SSH push keys, or authenticated external write credentials):

- **Zero persistent privileged daemons:** Neither persistent Dagu worker class (`local` private vs. `cloud` isolated) nor `mypai-gateway` nor any interactive agent ever holds high-privilege secrets in RAM or on disk.
- **Six-step birth-to-erasure execution:**
  1. An agent (`privileged_run` MCP tool) or Dagu workflow requests a **pre-declared capability profile** (such as `git-push`, `gh-pr-merge`, or `web-task`) with structured arguments — callers never supply arbitrary secret URIs.
  2. Gateway validates policy, runs preflight, computes a canonical SHA-256 TOCTOU digest over `{profile, args, secret_keys}`, and raises a **`HIGH-RISK` (`cc_both` Desktop + Signal) Principal approval**.
  3. Only after human approval does Gateway forward the approval proof + digest over `desktop-bridge.sock` to the host `mypai-desktop-bridge` broker.
  4. The broker verifies the digest and invokes `sandbox-ctl run --secret KEY=kpxc://...`, resolving secrets **strictly in memory** via valueless `systemd-run --user --setenv=KEY` (never on argv, never in `%t/*.env` files, hidden via `ProtectProc=invisible`).
  5. A brand-new transient systemd unit (`mypai-priv-<uuid>.service`, isolated `PrivateTmp`, `NoNewPrivileges=yes`, `ProtectSystem=strict`) runs the single command and returns secret-scrubbed output.
  6. **Instant erasure:** When the command exits, Linux destroys the transient process, cgroup, private `/tmp`, and environment memory pages completely.

---

## Kernel-Enforced Local-vs-Cloud Privacy Firewall

MyPAI's signature privacy property remains physical mount separation:

- **Private LifeOS storage** (user profile, long-term memory, read-only PIM snapshots, Bio-Feedback logs, and private Work Board workspaces) is mounted **only** into local private components (`local-lifeos`, `mypai-gateway`, `mypai-pulse`, and local Dagu workers).
- **Cloud harnesses physically lack the mount:** Interactive cloud coding GUIs, headless cloud runners (`session:agy-ops`), and cloud Dagu queues never mount private storage and scrub private environment variables at launch.
- **Message-passing privacy airlock:** Cloud agents collaborate with private local workflows strictly by sending concise questions through `mypai` MCP to the warm local **`session:lifeos-ops`** runner, which operates locally on private inference and returns a sanitized answer.

---

## Unified `DecisionEngine`, Formal Session Lifecycle & Stall Watchdog

- **Unified `DecisionEngine`:** Every approval, ask, Work Board review, and HITL workflow gate flows through one audited engine with a **hard non-overridable floor**: `high`-risk operations (upgrades, restarts, privileged workers, destructive changes, privacy downgrades) unconditionally require human approval. Any timeout, malformed JSON, or low confidence fails closed to the Principal.
- **Formal Session Lifecycle & Two-Stage Stall Watchdog:** Every session tracks explicit state (`standby | idle | waiting | running | stalled | aborted | finished`) with unified configurable turn timeouts and clean graceful shutdown. If an RPC or workflow session stalls, Stage 1 runs a deterministic zero-LLM liveness and orphan-wait probe; Stage 2 raises a Principal attention alert with 1-click `[Live View] [Steer] [Abort]` actions.
- **Warm Ops Sessions with Caller Isolation:** Both `session:lifeos-ops` (local private) and `session:agy-ops` (cloud non-private) serialize active callers and automatically reset context between unrelated callers or above `32k` tokens — eliminating cold startup latency without cross-task context bleed.
