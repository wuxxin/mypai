# TODO & Research Backlog

## Phase 5 Status (Complete — Milestones 1–5)

- **Implemented in M1–M4:**

  - Unified MCP binary/key naming (`local-tools-mcp`, `peers-mcp`, `principal-mcp`, `workflow-mcp`), 4-tier `PEERS_ROLE`, arbitrary-CWD `bin/lifeos`, shared `src/mypai/rpc/` engine, and LifeOS `v8.761.0` SHA-256 recanonicalization (`tools/lifeos-{diff,overlay}.ts`).
  - `config/gateway.yml`, generic named sessions (`principal-chat`, `peer-controller`), Track 2 unified routing (`PrincipalPresenceState`, `HIGH-RISK` CC, 30s fail-safe `approver:` delegation, `PARKED` paused-TTL queue, deferred digest), read-only Control Plane Web UI (`:22085/ui`), `PrincipalIoExtension.ts` split, and 5 scheduled LifeOS Dagu DAGs.
  - `sandbox-ctl` schema v2, 3-layer systemd `--user` split (`mypai.yml`, `signal.yml`, `syncthing.yml` + `mypai.timer` `60s`), `mypai-desktop-bridge`, `mypai-dbus-secrets-proxy`, and `signal-cli-rest-api` v0.102 (`AUTH_TOKEN` enforced).

- **Implemented in M5 (Sign-Off Complete — see [`docs/phase5-handoff.md`](phase5-handoff.md)):**

  - Syncthing `python-watchfiles` drop-folder watcher (`src/mypai/gateway/channels/syncthing.py`, `~/device/inbox`, startup `mtime_ns` watermark, 4s debounce, >5-file resync-storm cap).
  - Signal `Last-Event-ID` SSE resume + clean-EOF backoff, `poll_cleanup: remote_delete`, multi-select `👍`/`👎` finalization, split outcome UX, v0.102 `/v1/accounts` object auto-discovery, opt-in `presence.mobile_burst_dnd`, and thin host `bin/signal-ctl` wrapper.
  - `omp` `formDialog` (`extension_ui_request` `method="form"`) RPC bridge (`src/mypai/gateway/form_bridge.py` + `LifeOSChatController`).
  - Live Trace Gate #2, 6-part Live E2E Battery, and Cumulative Phases 0–5 Regression Gate verified green.

## Post-Phase-5 Follow-Ups & Polish

### Naming & Gateway-Centric Terminology

- **Rename CLI `bin/principal-poll` → `bin/principal-ask`** (and align MCP tool `principal_ask_poll` → `principal_ask_question` / `ask_question`, since "poll" is a Signal-specific transport detail while the concept mimics harness `ask`).
- **Fix misleading "Signal" comments/help text** across `principal-notify`, `principal-approval`, `principal-ask`, `principal-mcp`, and `gateway/` source/prompts — these all talk to `mypai-principal-gateway` (`:22085`), which routes to Desktop, Signal, or both depending on presence and risk.

### `peers-mcp` API Surface

- Evaluate unifying `spawn_peer` and `start_peer` (or keeping distinct verbs with clear semantics — see architecture analysis).

### Desktop Bridge & Control Plane Web UI (`:22085/ui`)

- **Extend `mypai-desktop-bridge` with systemd/process visibility for `mypai.target`:**

  - `GET /v1/mypai`: status of `mypai.target` group slices, sub-targets (`mypai-{io,core,workflows}.target`), services, helpers, and `mypai.timer`.
  - `GET /v1/proc`: process tree of all MyPAI-related processes inside `mypai.slice` / `mypai.target` cgroups (memory, CPU, uptime, PIDs).

- **Control Plane Web UI (`:22085/ui`) improvements:**

  - Render `mypai.target` services/timers and process tree from `/v1/mypai` and `/v1/proc` (kept reusable later for bridging health signals into LifeOS).
  - Add a Light / Dark / System theme toggle (defaulting to system `prefers-color-scheme`).
  - Polish header & status ribbon with friendly human-readable labels, e.g. `🏠 MyPAI Control Plane (:22085)` · `Local Inference :21080 · 15 models` · `Principal Gateway :22085 · SSE ok` · `Files Sync :8384` · `Workflows :22080 · N active` · `LifeOS-Pulse :31337` · `Presence: Active on Desktop`.
  - Improve readability and formatting of event, approval, ask, and session cards.

### Prompts, Chat Controller & Runtime Cleanup

- **Externalize remaining hardcoded prompts out of `src/mypai/gateway/chat.py`** (remove redundant `SIGNAL_CHAT_PREAMBLE` fallback once `omp/agent/prompts/principal-chat.md` is authoritative, and move `SUMMARY_PROMPT` + future session preambles into `omp/agent/prompts/`).
- **Review `principal-chat` notify-first vs. final-assistant-message fallback** (clarify/tighten when raw assistant text is sent vs. `principal_notify`, and avoid stray Signal typing indicators on Desktop/peer-invoked turns).
- **Review `bin/sandboxed-omp`** (currently unused legacy host wrapper superseded by `sandbox-ctl`-generated wrappers — retire or fold into `sandbox-ctl`).
- **Re-evaluate skills policy for `principal-chat`** (currently `skills.enabled: false` + `--no-skills` to avoid 189 KiB skill-command churn; consider selective/curated skills allowlist vs. keeping `peer-controller` strictly skills-off).

### Secrets UX & Systemd Resilience

- **Streamline KeePassXC secret injection (`sandbox-ctl`):** eliminate the ~10–20 unreadable `git-credential-keepassxc` desktop popups on `mypai.target` restart (e.g. native Python KeePassXC Browser Protocol client or single batched per-target secret resolver / short-lived host broker, instead of shelling out to `git-credential-keepassxc` per secret per unit).
- **Suspend/resume secret-unlock resilience:** `mypai-dagu.service` (and other services requiring KeePassXC secrets) can fail on auto-restart right after host wakeup while only GNOME Keyring is unlocked and KeePassXC still awaits unlock; consider waiting/retrying on unlock or deferring restart.
- **`sandbox-ctl restart mypai.target` target-unit handling:** `sandbox-ctl restart mypai.target` currently appends `.service` (`mypai.target.service not found`) instead of honoring `.target` units directly.

### Dagu Workflow Ergonomics & Helpers

- **Add reusable workflow helpers / macros** (e.g. `bin/dagu-omp`, `bin/dagu-agy`, or `bin/omp-extract-text` / `bin/agy-extract-text`, plus shared Dagu sub-DAGs/scripts for `principal-notify`, `principal-approval`, and structured JSONL telemetry logging) to eliminate repeated inline `jq -Rrs` boilerplate and keep DAG YAMLs short and readable as more MyPAI/LifeOS workflows move to Dagu.

### Post-Phase-5 / Cleanup

- Remove legacy migration code and v1 compatibility shims that have already run once the live Phase 5 soak period is verified (e.g., old `.env` / v1 singular `service:` fallbacks and retired unit migration helpers).
- Interactive `~/agent-private/lifeos` git cleanup.

## Submodules / Strata
- Review and incorporate uncommitted `strata-engine-git-hip` updates (and `research/strata-status*`, `scripts/update-strata-status.py`) in `submodules/aur-packages` in a dedicated follow-up.

## Voice / Audio
- Use Parakeet with Phonon multilingual.


## Candidate Models & Chat Templates
- https://huggingface.co/froggeric/Qwen-Fixed-Chat-Templates
- https://huggingface.co/peculiar-ragdoll/Qwen-Sharp-Chat-Templates
- https://huggingface.co/zgcagi/ZGCM-1-7B
- https://huggingface.co/Edge0/Edge0-35B-A3B-preview (https://github.com/Edge0-AI/edge0#documentation)
- https://huggingface.co/ISTA-DASLab/Qwen3.8-27B-GSQ-RCO-GGUF
- https://huggingface.co/TokenRhythm/NeoHorse-1-4B
- https://huggingface.co/google/timesfm-3.0-pytorch
- https://huggingface.co/agentionai/Signal-3.8-27B-GGUF
- https://huggingface.co/rumik-ai/rumik-oss-1
- https://huggingface.co/tencent/AuK-Flash
- https://huggingface.co/huawei-bayerlab/marigold-v2-0
- https://huggingface.co/DavidAU/Qwen3.8-27B-TWIN-TURBO-Fable-Cold-Fusion-709-L-Uncensored-NM-DAU-NEO-MTP-GGUF

## MCP Servers & Skills to Evaluate
- Replace `fig` with `figcraft` (AUR: `figcraft-git`, `figcraft-cli`, MCP)
- Replace NotebookLM audio podcasts: https://github.com/kesslerio/podcastfy-generator-skill / https://github.com/souzatharsis/podcastfy
- Slim deep-research replacement: https://github.com/kesslerio/academic-deep-research-skill
- Finance MCP: https://github.com/JerBouma/FinanceToolkit
- Tech news skill: https://github.com/kesslerio/technews-skill
- Clean-room design MCP: https://github.com/storytold/craft-anything
- https://github.com/thenameisdevair/timesfm3-mcp
- https://github.com/nihalxkumar/arch-mcp
- https://github.com/ourongxing/newsnow
- https://github.com/slettmayer/geosphere-mcp-server
- https://github.com/xberg-io/xberg
- https://github.com/lucasjinreal/Crane
- https://github.com/memvid/memvid

## Agent Frameworks & Tooling to Look Into
- https://github.com/RUC-NLPIR/DeepAgent
- https://github.com/google/mantis/
- https://github.com/simonucl/PolySkill
- https://github.com/itigges22/ATLAS
- https://github.com/router-for-me/CLIProxyAPI
- https://github.com/Arize-ai/phoenix
- https://github.com/davidwynter/HiVA
- https://github.com/garrytan/gbrain
- https://github.com/mvanhorn/last30days-skill
- `printing-press-library` skills: `amazon-orders`, `archive-is`, `booking-com`, `domain-goat`, `trendhunter`, `wikipedia`

## Documentation / MkDocs → Zensical Migration
- **Material for MkDocs EOL:** May 5, 2027. Maintained successor: **Zensical** (https://zensical.org/docs/compatibility/mkdocs/migration/).
- **Status (tested `zensical 0.1.3`):** Builds `mkdocs.yml` cleanly in strict mode (`0.21s`, 0 warnings); Mermaid, search, and `docs/stylesheets/extra.css` (hidden right TOC + `90rem` `.md-grid`) all work out of the box.
- **Why staying on MkDocs Material for now:** Zensical `0.1.3`'s built-in `include-markdown` adapter translates tags to `pymdownx.snippets` and ignores `rewrite-relative-urls`, leaving `docs/...` links inside `../README.md` (included by `docs/index.md`) as `href="docs/..."` (404 on the generated homepage). Revisit once Zensical supports relative URL rewriting or if `docs/index.md` is decoupled from `README.md`.

## Plugin Marketplace Notes

- `/plugin marketplace add anthropics/claude-plugins-official`
- `/plugin marketplace add cathrynlavery/diagram-design`
- `/plugin install diagram-design@diagram-design`
