# History and Decisions

Condensed record of how MyPAI was built (Phases 0–5). The per-phase plans and handoff documents were retired; their durable content now lives in the topic pages linked below. Git history holds the originals (`docs/phase*-handoff.md`, `docs/phase-plan-*.md`).

| Phase | Delivered | Durable home |
| :--- | :--- | :--- |
| 0 | Python `sandbox-ctl` with YAML manifests, unified `mypai` sandbox for `omp`, `agy`, `antigravity`; native KeePassXC secrets | [Sandbox Manifests](sandbox-manifests.md) |
| 1 | `local-tools` and `peers` MCP servers over `daemon.sock`; Paseo and `lifeos-mcp` dropped (RAM cost, blind to terminals and GUI, no FS privacy enforcement) | [MCP Servers](mcp-servers.md) |
| 2 | `mypai-principal-gateway` (`:22085`), PostgreSQL, Signal, `principal` MCP, bidirectional `OmpHooksBridge` approvals | [Principal Gateway](principal-gateway.md) |
| 3 | Dagu (`:22080`), `workflow` MCP, `local`/`cloud` queues, approval gates, Tier B `ephemeral-*` wrappers | [Execution Tiers](execution-tiers.md), [Services](services.md) |
| 4 | On-demand `principal-chat` over `omp --mode rpc` with hybrid RRF recall and 60 min idle close | [Principal Gateway](principal-gateway.md), [Diagrams](diagrams.md) |
| 5 | LifeOS `v8.761.0` recanonicalization, `config/gateway.yml`, unified routing, Control Plane UI, `sandbox-ctl` v2 layered systemd split, Syncthing watcher, `formDialog` bridge | [Architecture](architecture.md), [Services](services.md), [LifeOS Upgrade Runbook](lifeos-upgrade-runbook.md) |

## Key Decisions

- **Slim control plane:** every daemon must fit beside Strata's resident MoE; no Docker, JVM, or duplicate databases.
- **MCP naming:** binaries end in `-mcp`, config keys drop the suffix (`local-tools`, `peers`, `principal`, `workflow`), commands resolve via `PATH`.
- **Gateway-centric I/O:** agents never speak to Signal directly; `principal-ask` replaced `principal-poll`.
- **Dagu owns schedules:** `lifeos-workflows-tick`, per-minute `statusline-refresh`, and Linux pagers were retired from Pulse.
- **KeePassXC:** a native `PyNaCl` browser-protocol client replaced `git-credential-keepassxc`.
- **Strata sleep safety:** `SIGUSR1` spills the KV cache to SSD and unloads VRAM/RAM before suspend (`submodules/agents-shared`).

## Live Observations Worth Keeping

- Boot race: KeePassXC may still be locked when services start; `mypai.timer` delays startup by 60 s and `secrets_wait_unlock` waits for unlock.
- Pulse inside the sandbox cannot show desktop notifications directly; use the gateway and `mypai-desktop-bridge`.
- Cold `principal-chat` wake is dominated by prompt prefill; warm turns are far faster (see baselines in [E2E Testing](e2e-testing.md#recording-results)).
