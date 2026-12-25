# MyPAI Architecture: Local vs. Cloud and Security

## Design Philosophy: Real Boundaries Over Polite Promises

Many agent frameworks rely on system prompts like "please do not read private files." MyPAI treats prompts as convenience hints and enforces sensitive boundaries with **Linux kernel mounts, scoped tokens, and fail-closed code**.

Every trust boundary in the system falls into one of three honest categories:

- **Real:** Enforced by Linux namespaces, read-only bind mounts, separate credentials, or strict middleware checks.
- **Convention:** Enforced by policy config and agent guidelines where cross-layer collaboration is intentionally supervised.
- **Irrelevant:** Explicitly accepted low-risk loopback behavior on `127.0.0.1`.

---

## The Principal Gateway: Deterministic Hub & Safety Floor

The **Principal Gateway** (`mypai-gateway`) sits at the center of MyPAI as a lean, localhost-only Starlette service backed by **PostgreSQL 18** (`pgvector` + `pgroonga`). It isolates external messaging transports, owns the durable timeline and Work Board, and enforces **four distinct authentication tiers**:

1. **Public health probe:** Only `/health` is unauthenticated.
2. **UI session cookies:** Human-only browser sessions backed by PostgreSQL rows. Mutations require cookie + constant-time CSRF token + same-origin verification. Sensitive read-only views (live session traces, router request drill-downs, usage summaries, PIM, and `(Bio)-Feedback`) explicitly reject Bearer tokens with HTTP `401`.
3. **Gateway Bearer token:** Used by local agent harnesses, CLIs, and workflows on `/v1/*` and internal Work Board endpoints (which add transactional Proof-of-Dispatch checks verifying lane, active run ID, and stage token).
4. **Desktop-bridge callback token:** A per-launch `0600` secret written beside the Unix socket connecting the unsandboxed GNOME host bridge. Approval resolutions, ask answers, presence updates, and launch-ticket minting strictly reject the general agent Bearer token with HTTP `403`, preventing any sandboxed agent from forging human approval.

### The Unified `DecisionEngine`

Instead of scattering ad-hoc approval rules across scripts, every decision (`approval`, `ask`, workflow HITL step, or Work Board triage) flows through a single `DecisionEngine` with a full PostgreSQL audit trail (`decision_audit`).

- **Hard non-overridable floor:** Any `high`-risk operation — system upgrades, service restarts, secret access, destructive changes, or privacy downgrades — can **never** run in automated delegate mode. Python enforces human review unconditionally.
- **Fail-closed by design:** Any LLM timeout, malformed JSON, uncertain confidence, or ask lacking a cited policy rule escalates automatically to the human principal.
- **Two specialized local judge profiles:** A zero-tool direct reviewer (`review-judge`) scores Work Board plans and diffs on the main local chat model, while a read-only tool agent (`policy-judge`) handles scoped operational checks for the local LifeOS airlock and AFK terminal escalations.

### Steering vs. Read-Only Live Traces

Observability and intervention stay deliberately separated:

- **Live trace modals** (inspecting an active `omp` RPC session or running Dagu DAG log tail) are **100% read-only** — zero send, retry, or abort controls inside trace endpoints, and strictly redacted previews.
- **Explicit steering** uses a dedicated CSRF-protected endpoint (`POST /ui/sessions/steer`) shared with the `/steer` slash command. It accepts only live steerable targets (`session:*` or `omp` `pid:*`), rejects cloud/pulse/unknown targets, bounds message length, and records an audit event every time the principal intervenes.

---

## Four Deny-by-Default Sandboxes (`sandbox-ctl` v2)

Rather than running heavy containers or granting agents broad home-directory access, MyPAI compiles declarative manifests into tight Linux sandboxes (`bubblewrap` and systemd hardening) with `network: true` only, masked runtime directories (`xdg_runtime: false`), disabled D-Bus (`dbus: false`), and hidden foreign processes (`protect_proc: invisible`):

1. **`mypai` sandbox:** Hosts interactive harnesses, the Gateway, Pulse observability, and Dagu coordinator/workers.
2. **`local-inference` sandbox:** Confines the OpenAI-compatible router and every GPU/iGPU/CPU inference server with read-only model storage.
3. **`signal` sandbox:** Isolates the encrypted messaging daemon on loopback JSON-RPC and SSE.
4. **`syncthing` sandbox:** Confines file sync to shared drop directories inside a persistent sandbox home.

Only two slim host helpers remain unsandboxed: the **desktop bridge** (GNOME notifications, tray icon, Wayland shortcuts, dictation, GSConnect, and host preflight — with zero keyring access) and a **filtered secrets proxy** that exposes strictly secret-storage lookups to headless cloud auth without exposing the broader desktop session bus.

Secrets are never baked into config files or mounted from KeePassXC databases. `sandbox-ctl` injects only RAM-only runtime environment files scoped per service — for example, read-only mail/calendar credentials are attached **only** to the dedicated PIM sync workflow, never to global worker environments.

---

## The Kernel-Enforced Local-vs-Cloud Privacy Firewall

MyPAI's signature security property is physical separation of private personal data from cloud harnesses:

- **Private LifeOS storage** (user profile, long-term memory, read-only PIM configs/snapshots, and private Work Board workspaces) is excluded from shared sandbox mounts.
- **Only local private components mount it:** the interactive local LifeOS profile, `mypai-gateway`, `mypai-pulse`, and the two local Dagu workers (`dagu-local` and `dagu-cron`).
- **Cloud harnesses cannot touch it:** interactive cloud GUIs, headless cloud runners, and the Dagu cloud coordinator physically lack the mount and explicitly scrub LifeOS environment variables. Attempting to launch a LifeOS session on a cloud model fails immediately at argument parsing.
- **Safe collaboration through a privacy airlock:** Cloud agents can still coordinate with private personal workflows without reading private files. They send a concise question through `peers-mcp` to the warm local **`session:lifeos-ops`** agent, which executes locally on private inference and replies with a sanitized answer.

---

## The Four-Server MCP Spine & Role Ladder

Every agent capability maps 1-to-1 onto four lightweight stdio MCP servers with zero overlap and strict recursion prevention:

| MCP Server | Talks To | Responsibility |
| :--- | :--- | :--- |
| **`principal`** (15 tools) | Principal Gateway | Human informs, approvals, asks, reactions, Work Board actions, and admin-only host upgrades/restarts |
| **`peers`** (7 tools) | Live agent mesh + Gateway sessions | Discover, message, start, abort, and stop live conversational peers (deduplicating managed child processes so each session appears once) |
| **`workflow`** (4 tools) | Dagu built-in MCP | Read, preview-before-apply change, execute named or inline specs, and long-poll watch workflows |
| **`local-tools`** (6 tools) | Local router + `xberg` CLI | Speech-to-text, text-to-speech, embeddings, image generation, model list, and local document extraction |

A single monotonic **4-tier role ladder** governs permissions across `peers`, `workflow`, and admin host ops:

- **`limited` (default fail-closed):** Inspect/message shared local peers and read/watch workflows only.
- **`peer`:** Message managed sessions (`session:lifeos-ops`) and trigger non-admin named workflows.
- **`coordinator`:** Manage managed session lifecycles, preview/edit workflows, and submit inline specs (still blocked by the cloud privacy guard from targeting private LifeOS workers or paths).
- **`admin`:** Full supervised coordination including admin-only workflow operations and host upgrade/restart requests (which still require isolated host preflight and `HIGH-RISK` human approval).

To prevent infinite delegation loops, ephemeral one-shot workers pin **only `local-tools`** on local runners and hard-disable `peers`, `workflow`, and `principal` inside headless cloud runners.

---

## Clean Telemetry & Safe Observability

When hooks, sub-agents, and workflows call local models, every request carries sanitized ASCII correlation identifiers (`call_id` and `parent_call_id`). Parent RPC sessions propagate parentage directly into child hook executions, shims strip leaked interactive caller tags so headless hooks never masquerade as GUI sessions, and tool-failure hooks truncate and redact secrets before logging real error strings instead of swallowing failures as "unknown error." Interactive cloud telemetry hooks read strictly numeric token counters — never prompt, thinking, or response text.
