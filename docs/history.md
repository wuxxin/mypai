# History and Decisions

Condensed record of how MyPAI was built (Phases 0–6). Per-phase plans and handoff documents were retired; their durable content now lives in the topic pages linked below. Git history holds the originals (`docs/phase*-handoff.md`, `docs/phase-plan-*.md`).

| Phase | Delivered | Durable home |
| :--- | :--- | :--- |
| 0 | Python `sandbox-ctl` with YAML manifests, unified `mypai` sandbox for `omp`, `agy`, `antigravity`; native KeePassXC secrets | [Sandbox Manifests](sandbox-manifests.md) |
| 1 | `local-tools` and `peers` MCP servers over `daemon.sock`; Paseo and `lifeos-mcp` dropped (RAM cost, blind to terminals and GUI, no FS privacy enforcement) | [MCP Servers](mcp-servers.md) |
| 2 | `mypai-principal-gateway` (`:22085`), PostgreSQL, Signal, `principal` MCP, bidirectional `OmpHooksBridge` approvals | [Principal Gateway](principal-gateway.md) |
| 3 | Dagu (`:22080`), `workflow` MCP, `local`/`cloud` queues, approval gates, unified Tier B wrappers | [Execution Tiers](execution-tiers.md), [Services](services.md) |
| 4 | On-demand `principal-chat` over `omp --mode rpc` with hybrid RRF recall and 60 min idle close | [Principal Gateway](principal-gateway.md), [Diagrams](diagrams.md) |
| 5 | LifeOS `v8.761.0` recanonicalization, `config/gateway.yml`, unified routing, Control Plane UI, `sandbox-ctl` v2 layered systemd split, Syncthing watcher, `formDialog` bridge | [Architecture](architecture.md), [Services](services.md), [LifeOS Upgrade Runbook](lifeos-upgrade-runbook.md) |
| 6 | Self-contained runtime & `omp-call`/`agy-call` CLIs (`M1`), kernel `lifeos` mount isolation & Dagu `local`/`cloud` workers (`M2`), neutral gateway API & stateless `peer-controller` (`M3`), gateway TTS, inline vision, GNOME Shell 51.1 formatter & `/system` ops (`M4`), `xberg` `extract_document`, vendored skills & symlink CWD fix (`M6`), 5-domain security hardening & docs restructure (`M7`); `M5` local-inference migration deferred to Phase 7 | [Architecture](architecture.md), [Gateway Reference](gateway-reference.md), [Host Topology](host-topology.md) |

## Phase 6 Highlights (`M1`–`M4`, `M6`, `M7`)

- **M1 — Self-contained packaging & unified CLIs:** Deployed `src/mypai/` into `~/.local/share/mypai/src/mypai`, removed runtime repo-path lookups and prose prompt fallbacks, and consolidated Tier A/B/C invocation into `omp-call` / `agy-call` (thin `omp`/`agy`/`lifeos` wrappers + `workflow-{approval,notify}`, retiring `ephemeral-*` and `dagu-{omp,lifeos,agy}`).
- **M2 — Security boundaries & Dagu workers:** Removed `private: [lifeos]` from `general.mounts` (restricted to `profiles.local-lifeos`, `mypai-gateway`, `mypai-pulse`, and `mypai-dagu-local`), split Dagu into `mypai-dagu` (coordinator, no `lifeos` mount) and `mypai-dagu-local` (`lane=local,lifeos=true`), and simplified `peers-mcp` to the 4-tier monotonic `--role=limited|peer|coordinator|admin` ladder.
- **M3 — Neutral gateway API & stateless `peer-controller`:** Migrated routes to `/v1/{notifications,approvals,asks,conversations}` with DB migration `005_neutral_asks.sql` (retiring `/v1/notify` and `/v1/polls*`), reserved Phase 7 A2UI hooks (`docs/a2ui-design-note.md`), replaced persistent `peer-controller.yml` with stateless one-shot `omp-call` delegation, and unified the caller schema and 4-bucket status ribbon.
- **M4 — Multimodal UX & `/system` ops:** Added gateway-native TTS (`voice_text`), inline image vision with removable `👀` reactions, the GNOME Shell 51.1 two-state `format_for_gnome()` formatter, and opt-in `--enable-system-ops` `/system {restart,upgrade}` behind host preflight and mandatory `HIGH-RISK` (`cc_both`) approvals.
- **M6 — MCP/skills triage & symlink CWD fix:** Evaluated 24 backlog items, integrating `xberg` (`extract_document` in `local-tools-mcp` + Arch PKGBUILD) and vendoring `mantis-*`, `academic-deep-research`, and hardened `last30days` skills; fixed `resolve_target_cwd()` in `sandbox-ctl` for symlinked RW mounts (`~/public/music`).
- **M7 — 5-domain security hardening & docs restructure:** Hardened `mypai-desktop-bridge` (`callback.token` isolation/rotation), gateway inputs (`metadata` stripping and public-verdict validation), `/system` preflight (isolated host `sandbox-ctl` resolution + manifest digest TOCTOU verification), `sandbox-ctl` (`xdg_runtime: false` runtime masking and `persistent_home` symlink guards), `OmpHooksBridge.ts` / `PrincipalIoExtension.ts` fail-closed behaviors, and `State.ts` signed `SC` sleep-quality dimension, alongside a full documentation restructure and cleanup.

