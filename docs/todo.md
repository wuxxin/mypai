# TODO & Research Backlog

Completed Phases 0–5 (including post-Phase-5 polish) are archived in [History](history.md).

## Phase 6 Roadmap — Hardening, Unification & Local-Inference Migration

### Locked-In Architecture Decisions

#### Security Boundaries & Local-vs-Cloud Matrix

Every boundary is explicitly classified as **Real** (kernel/auth enforced), **Convention** (policy/prompt), or **Irrelevant** (accepted low risk):

| Boundary | Kind | Enforcement Mechanism (Phase 6) |
| :--- | :---: | :--- |
| Host files outside `~/agent-shared`, `/data/download`, `~/public` | **Real** | `sandbox-ctl` bwrap/systemd mounts |
| Private LifeOS files (`~/agent-private/lifeos`) vs. interactive cloud (`antigravity`, `agy-call`, `omp-call --cloud`/DeepSeek) & plain `omp` | **Real** | Removed from `general.mounts`; mounted **only** in `profiles.local-lifeos` (`omp-call --local --lifeos`), `mypai-gateway`, `mypai-pulse`, and `mypai-dagu-local` |
| Private LifeOS files vs. Dagu cloud steps | **Real** | `mypai-dagu` (`dagu start-all` + coordinator `127.0.0.1:50055`) has **no** `lifeos` mount; `mypai-dagu-local` (`dagu worker --worker.labels=lane=local,lifeos=true`, conc=1) mounts `lifeos` and has **no** `dbus-secrets-proxy` |
| Write-secret & KeePassXC exfiltration | **Real** | KeePassXC never mounted in sandbox; Signal secrets gateway-only; `GH_TOKEN`/`HF_TOKEN` in `general.secrets` are strictly **read-only** tokens (write tokens stay outside `mypai.yml`) |
| Loopback service tokens (`PRINCIPAL_GATEWAY_TOKEN`, `DAGU_AUTH_BASIC_PASSWORD`) in interactive agent env | **Irrelevant** | `127.0.0.1`-only tokens; useless off-host, required by MCP subprocesses |
| Cloud agents editing DAG YAML (`workflow-mcp:dagu_change`) | **Convention** | Full `workflow-mcp` kept for supervised interactive `antigravity` GUI; unattended cloud workers use `--only-mcp=local-tools` (no `workflow-mcp`) |
| Cloud ↔ local `lifeos` collaboration via `peers-mcp` | **Convention** | Cloud cannot read private files directly; collaborates by messaging live local `lifeos` peers, which return sanitized answers |
| Host-side `/system upgrade` & `/system restart` | **Real** | `desktop-bridge.sock` mounted only in `mypai-gateway`; bridge opt-in flag (`--enable-system-ops`, default OFF); mandatory host preflight + `HIGH-RISK` (`cc_both` Desktop + Signal) approval |

#### Simplified `peers-mcp` 4-Tier Monotonic Role Ladder

Drop `--scope` and `--allow-lifeos-delegate`; use a single `--role` (`PEERS_ROLE`) ladder:

| Tier | Inspect & `~/agent-shared` | Talk to `lifeos` / `session:*` & spawn in mounted `cwd` | Graceful lifecycle of managed peers (gateway `session:*`, running workflows) | Raw OS `SIGINT`/`SIGTERM` on external terminals / Pulse / GUI |
| :--- | :---: | :---: | :---: | :---: |
| `limited` | Yes | No | No | No |
| `peer` | Yes | Yes | No | No |
| `coordinator` | Yes | Yes | Yes | No |
| `admin` | Yes | Yes | Yes | Yes |

- **Assignments:** Interactive `antigravity` GUI & interactive `omp`/`lifeos` terminals = `admin`; `principal-chat` = `coordinator`.

#### Naming Contract & Unified Event / Status Model

- **Engine-neutral user/agent/API surfaces:**
  - Gateway API: `/v1/notifications`, `/v1/approvals`, `/v1/asks`, `/v1/conversations` (retire `/v1/polls*` and `/v1/notify`; DB migration `005` renames `principal_polls` → `principal_asks`).
  - CLI consolidation: Python `omp-call` & `agy-call` (`src/mypai/cli/`), outer `omp` (`omp-call --local`), `agy` (`agy-call`), `lifeos` (1-line alias for `omp-call --local --lifeos`); `--workflow` flag + `workflow-{approval,notify}`; retire `ephemeral-{omp,lifeos,agy}` and `dagu-{omp,lifeos,agy}`.
- **Engine-specific backend / upstream-aligned surfaces:** Keep `dagu_{read,change,execute}` MCP tool names, `dagu://` callback URIs, systemd service names (`mypai-dagu`, `mypai-dagu-local`), `~/.config/dagu/`, `channels/signal.py`, and process `source` (`<pid>/dagu`).
- **Caller & event schema:** Auto-exported by `omp-call`, `agy-call`, and `mypai-gateway` into `principal-mcp`, `peers-mcp`, `principal_gateway_events`, `/v1/overview`, `:22085/ui`, and Signal `/status`: `created_at` (ISO-8601 UTC), `source` (`<pid>/<harness>` e.g. `123/antigravity`, `234/omp`, `345/dagu`), `type` (`workflow | interactive-terminal | headless-harness | interactive-gui`), and `llm` (`cloud | local`).
- **4-bucket compact status ribbon** (identical across `/v1/overview`, `:22085/ui`, and Signal `/status`): `🤖 <running>(<running_workflows>)/<idle> | 🔔 <unread_notifications> · 🟡 <pending/parked_approvals> · ❓ <pending/parked_asks> · 💬 <pending/parked_conversations>`.

### Phase 6 Milestones (M1–M7)

#### M1 — Self-Contained Runtime Packaging, Fallback Audit & `omp-call`/`agy-call`

- [x] **Zero-source-dir deployment (AUR-PKGBUILD-ready):** Deploy `src/mypai/` into `~/.local/share/mypai/src` (or Arch-Python user site-packages via `pyproject.toml`) during `mypai.yml` `hooks.install`; run host helpers (`mypai-desktop-bridge`, `mypai-dbus-secrets-proxy`) from `~/.local/bin/`; remove all runtime `$LAUNCHER_INSTALL_SOURCE` and `~/agent-shared/code/mypai` lookups across `bin/*`, `src/mypai/*`, and `mypai.yml`.
- [x] **Fallback & drift audit:** Audit all Python, TypeScript, YAML, and Shell defaults. Collapse all 3 `session-summary` copies (`omp/agent/prompts/session-summary.md`, `DEFAULT_SUMMARY_PROMPT_FALLBACK`, and `_summarize_transcript_via_router`'s inline prompt) to 1 canonical file; fail closed on missing prompt/config assets (zero prose fallbacks); consolidate scalar operational defaults to one canonical config layer.
- [x] **Unified Python CLIs (`src/mypai/cli/`):** Implement `omp-call --local|--cloud [--lifeos] [--ephemeral] [--silent] [--workflow] [--rpc|--rpc-ui ...]` (host-side `--profile local-lifeos` selection, hard reject `--cloud --lifeos`, inside-sandbox fail-closed mount check) and `agy-call [--ephemeral] [--silent] [--workflow]` (`--profile headless-agy` on host). Auto-export `MYPAI_CALLER_{SOURCE,TYPE,LLM}`. Keep thin outer `omp`, `agy`, and 1-line `lifeos` wrappers; rename `dagu-{approval,notify}` → `workflow-{approval,notify}`; retire `ephemeral-{omp,lifeos,agy}` and `dagu-{omp,lifeos,agy}`; update Dagu DAGs and `OmpRpcProcess`.
- **Upgrade & verify:** Host `sandbox-ctl scriptcopy && sandbox-ctl install mypai --new-config-from . && systemctl --user restart mypai.target`; verify unit tests, zero runtime repo-path lookups, and live CLI/DAG smoke checks.

#### M2 — Security Boundaries, Simplified `peers-mcp` & Dagu `local`/`cloud` Workers

- [x] **Kernel mount isolation (`mypai.yml`):** Remove `private: [lifeos]` from `general.mounts`; add `profiles.local-lifeos` (`mounts.private: [lifeos]`) and explicit service mounts only on `mypai-gateway`, `mypai-pulse`, and `mypai-dagu-local`.
- [x] **Dagu `local`/`cloud` distributed workers:** Run `mypai-dagu` (`dagu start-all` + gRPC coordinator `127.0.0.1:50055`, `--peer.insecure`, no `lifeos` mount, remove global `LIFEOS_*` passthrough, keep `mypai-dbus-secrets-proxy`) and `mypai-dagu-local` (`dagu worker --worker.id=local-lifeos --worker.labels=lane=local,lifeos=true --worker.max-active-runs=1`, mounts `private: [lifeos]`, no `dbus-secrets-proxy`). Update DAGs with `worker_selector` (incl. per-step split in `hybrid-coding.yaml`).
- [x] **Simplified `peers-mcp`:** Replace `--role` + `--scope` + `--allow-lifeos-delegate` with single monotonic `--role=limited|peer|coordinator|admin` (`antigravity` & interactive `omp`/`lifeos` = `admin`; `principal-chat` = `coordinator`).
- [x] **Boundary docs:** Update `docs/architecture.md`, `docs/services.md`, `docs/mcp-servers.md`, and `docs/sandbox-manifests.md` with the explicit Real / Convention / Irrelevant matrix.
- **Upgrade & verify:** Host `sandbox-ctl install mypai --new-config-from . && systemctl --user restart mypai.target`; verify `~/agent-private/lifeos` is absent in `antigravity`, `agy-call`, plain `omp`, `omp-call --cloud`, and Dagu cloud steps, present in `lifeos` & `mypai-dagu-local`, and cloud `antigravity` still messages `principal-chat` via `peers-mcp`.

#### M3 — Neutral Gateway API, Unified Event/Status Model & Stateless `peer-controller`

- [x] **Channel-neutral Gateway API & SQL migration `005`:** Migrate routes to `/v1/notifications`, `/v1/approvals*`, `/v1/asks*`, `/v1/conversations*`; retire `/v1/polls*` and `/v1/notify`; migration `005_neutral_asks.sql` renames `principal_polls` → `principal_asks` (`poll` stays strictly inside `channels/signal.py`). Reserve optional `a2ui`/`ui_surface` field on `/v1/{notifications,asks}` and write `docs/a2ui-design-note.md` (Phase 7 spec). Update `principal-mcp`, `bin/principal-*`, `OmpHooksBridge.ts`, `PrincipalIoExtension.ts`, `desktop/bridge.py`, and tests.
- [x] **Stateless one-shot `peer-controller`:** Remove `peer-controller` from `config/gateway.yml` `sessions[]`, retire `omp/agent/peer-controller.yml`, configure `routing.controller:` to run one-shot `omp-call --local --lifeos --ephemeral --silent --tools read,grep,glob` with fail-safe SLA escalation so it dynamically checks `USER/TELOS/` rules with `0 MiB` retained RAM.
- [x] **Unified event/status model:** Populate `created_at`, `source` (`<pid>/<harness>`), `type`, and `llm` (`cloud|local`) across `principal_gateway_events`, `/v1/overview`, and `peers-mcp:list_peers`; render the 4-bucket compact status ribbon identically in `/v1/overview`, `:22085/ui`, and Signal `/status`.
- **Upgrade & verify:** Host `sandbox-ctl install mypai --new-config-from . && systemctl --user restart mypai-io.target`; verify `make all`, live `/v1/asks`/`/v1/notifications`/`/status`/`:22085/ui`, and stateless `peer-controller` delegation.

#### M4 — Multimodal UX Polish & Gateway-Triggered `/system` Operations

- [x] **Gateway-native TTS (`voice_text`):** Support `voice_text` (alongside optional `text`) on `POST /v1/notifications`, `principal_notify`, `principal-notify --voice`, and `workflow-notify --voice` via `:21080/v1/audio/speech` with Signal-friendly formatting & temp cleanup (audio-only or atomic audio+text). Keep `note_outbound_reply()` suppression + add explicit `SILENT: ANSWERED INLINE` safety-net footer handling in `LifeOSChatController`; update `omp/agent/prompts/principal-chat.md`.
- [x] **Inline vision + removable `👀` reaction:** Inline image attachments from both Signal and Syncthing (`~/device/inbox`) into `principal-chat`; add `remove_reaction()` (`DELETE /v1/reactions/{account}`) to `SignalChannel` and `remove=True` to `POST /v1/reactions` / `principal_react` so `👀` is added during analysis and silently removed when done.
- [x] **GNOME two-state notification formatter (`format_for_gnome()`):** Research exact line-wrapping, truncation, markup, and collapsed-vs-expanded behavior in **GNOME Shell 51.1** and **Signal** (message wrapping, styled Markdown ranges, spoilers, polls, audio/voice notes, reactions) and document the verified findings & limits in `docs/principal-gateway.md`. Then implement `format_for_gnome()` (strip Markdown, XML-escape, place 1 semantic emoji in ≤40-char title, ≤60-char standalone punchline on body line 1 for collapsed banner, and structured details on lines 2+ for expanded view) and verify & tune live on GNOME Shell 51.1.
- [x] **Gateway-triggered `/system restart` & `/system upgrade`:** Add opt-in `--enable-system-ops --upgrade-source <fixed_repo>` (default OFF) to `mypai-desktop-bridge` (`POST /v1/system/{preflight,restart,upgrade}`, allowlisted targets only). Host preflight (`sandbox-ctl validate` + `git status --short` highlighting `*.yml`/`sandbox-ctl` edits) is attached to mandatory **`HIGH-RISK` (`cc_both` Desktop + Signal)** approval cards. Approved upgrades execute inside detached `systemd-run --user` transient units (`sandbox-ctl scriptcopy` → `sandbox-ctl install` → restart → completion `principal-notify`). Expose Signal `/system restart <unit>` & `/system upgrade [target]` plus opt-in `admin`-agent request API (`system_ops.allow_agent_requests`, always `HIGH-RISK` gated — approvable on Desktop or Signal).
- **Upgrade & verify:** Host `sandbox-ctl install mypai --new-config-from . && systemctl --user restart mypai-io.target`; verify live audio-only/audio+text replies, Signal & Syncthing `👀` vision removal, GNOME Shell 51.1 collapsed/expanded banners, and live `/system upgrade` from both Signal and `admin` agent.

#### M5 — `local-inference.yml` Migration, `:22085/ui` Panel, Multilingual TTS & Submodules deferred to Phase 7

#### M6 — Time-Boxed MCP / Skills / Frameworks Triage & Symlink CWD Fix

- [x] **Triage & integration (24 items evaluated, 4 integrated, 5 deferred to Phase 7, 15 dropped):**
  - Integrated `xberg` (`xberg-io/xberg` v1.5.5) as `extract_document` inside `local-tools-mcp` (`src/mypai/mcp/local_tools.py`) + system-linked Arch PKGBUILD (`submodules/aur-packages/xberg/`).
  - Vendored curated Apache-2.0 `google/mantis` security skills (`skills/mantis-{threat-model,architecture,review,critic,advise}/`).
  - Vendored `kesslerio/academic-deep-research-skill` (`skills/academic-deep-research/`, adapted for `omp`/`agy`; kept `deep-research-profiles` mounts in `mypai.yml`).
  - Vendored hardened `mvanhorn/last30days-skill` (`skills/last30days/`, audited Python 3.12+ scripts locked to keyless public sources with `FROM_BROWSER=off BROWSER_CONSENT=false --no-browser-cookies` and prompt-injection framing).
  - Pruned evaluated backlog lists below; moved 5 deferred items to Phase 7.
- [x] **Symlinked RW mount CWD fix (`~/public/music`):** Fixed `resolve_target_cwd()` in `submodules/agents-shared/scripts/sandbox-ctl` (`_map_under()` matching both lexical paths and `os.path.realpath()`, selecting the most specific `extra` mount and preferring RW over RO on ties) + 5 regression tests in `submodules/agents-shared/tests/test_sandbox_ctl.py`.

#### M7 — Closing Gate: 5-Domain Architecture Code Review & Cumulative Regression Gate

- [ ] Run parallel `review-work` P0–P3 subagents across all 5 domains (Gateway/Routing/Security, Desktop Bridge/System Ops/UI, MCP Spine/RPC/CLIs, `sandbox-ctl`/Manifests/Dagu/`local-inference`, TypeScript Extensions/LifeOS Overlay); fix all P0/P1 findings (and straightforward P2s).
- [ ] Sync all docs (restructure so the major mypai knowledge (not side knowledge like agent roles of mypai are explained there. `README.md`, `AGENTS.md`, `docs/*.md`, `docs/history.md`), document where installed files of mypai are, restructure docs to remove any legacy or outdated stuff. restructure diagrams, if possible add some gui screenshots for gui stuff, migrate stuff that fits somewhere else better into each others docs, pass `make all` + `make docs`, and sign off the **Cumulative Phases 0–6 Live E2E & Regression Gate**.

## Phase 7 Backlog (Deferred)

- **A2UI interactive surface:** Build the full interactive A2UI renderer inside `:22085/ui` (authenticated action dispatch, CSRF/origin hardening, Signal/GNOME fallback rendering) based on M3's `docs/a2ui-design-note.md` and reserved `/v1/{notifications,asks}` hooks.
- also, make PrincipalIoExtension that routes back to terminal have an (if easy possible) to escalate a >min inactive terminal question of an omp interactive terminal, so if an interactive terminal asks, and nobody is there, after a while it timesout and escalates to the typical mypai way
- **A2A (Agent-to-Agent protocol):** Evaluate & add Agent Card (`/.well-known/agent.json`) and A2A task bridge once an external A2A peer use case exists.
- ask a lifeos agent to cleanup agent-private/lifeos/AGENTS.md because its probably outdated, and it makes a lifeos calling with cwd lifeos behave potentially different than a lifeos call in another directory.
- **Live bidirectional audio voice streaming:** Add real-time voice streaming support to `local-router.py` (STT + LLM + TTS streaming).
- `local-inference.yml` Migration, `:22085/ui` Panel, Multilingual TTS & Submodules deferred to Phase 7
    - [ ] **`local-inference.yml` (`sandbox-ctl` v2) & code migration:** Move `local-router.py`, `strata-launcher.py`, and active engine configs out of `submodules/agents-shared` into `mypai`; create `local-inference.yml` (`local-inference.{slice,target}`, host `helpers:` for router `:21080`, Strata `:20080`, embed `:20082`, rerank, STT `:20090`, TTS `:20095`, image `:20100`); preserve and re-verify S3 sleep hook (`/usr/lib/systemd/system-sleep/local-chat-strata.sh` + `/run/user/<uid>/strata-reclaimed`).
    - [ ] **`:22085/ui` Local Inference panel:** Extend `mypai-desktop-bridge` inspector & `:22085/ui` to show `local-inference.target` units and live `:21080` backend/model/slot/VRAM status (keeping `:21080` UI linked).
    - [ ] **Multilingual TTS backend swap:** Confirm exact upstream multilingual TTS engine (`Phonon` / `Qwen3-TTS` / `Chatterbox` / `Kokoro-multilingual`) with principal and swap `:20095` in `local-inference.yml` behind `:21080/v1/audio/speech` (German + English verified live via M4 TTS).
    - [ ] **Submodule maintenance:** Review & incorporate uncommitted `strata-engine-git-hip` updates (and `research/strata-status*`, `scripts/update-strata-status.py`) in `submodules/aur-packages`; audit `submodules/aur-packages/oh-my-pi-git` changes from running commit to upstream `HEAD`.
    - **Upgrade & verify:** Stop legacy `local-inference.sh` units, run `sandbox-ctl install local-inference --new-config-from .` and `sandbox-ctl install mypai --new-config-from .`, restart targets, verify all `:21080` endpoints, multilingual TTS, S3 suspend/resume, and `:22085/ui` inference panel.
- **AUR `mypai` PKGBUILD:** Package `mypai` (`pamac build mypai`) on top of M1's self-contained deployment layout.
- **Deferred M6 evaluations (prefer lean skills built from MCP source unless an MCP is genuinely required):**
  - `storytold/figcraft` (`figcraft-cli` / MCP) — only if native vector/UI prototyping beyond `diagram-design-plugin` is needed.
  - `souzatharsis/podcastfy` / `podcastfy-generator-skill` — revisit after Phase 7 multilingual TTS swap (`:20095`) or extend `multimodal-ingest.yaml` locally.
  - `storytold/craft-anything` — opt-in/on-demand reverse-engineering tooling (avoid global 320+ MCP tool bloat).
  - `slettmayer/geosphere-mcp-server` (Vienna / Austria AROME & INCA weather/storm/AQI) — build a lean shared skill using GeoSphere's public API / MCP source unless live MCP state is needed.
  - `Arize-ai/phoenix` — local OTel/OpenInference trace waterfalls & prompt/model regression evals (`:6006`) if needed beyond Pulse (`:31337`).

## Documentation / MkDocs → Zensical Migration
- **Material for MkDocs EOL:** May 5, 2027. Maintained successor: **Zensical** (https://zensical.org/docs/compatibility/mkdocs/migration/).
- **Status (tested `zensical 0.1.3`):** Builds `mkdocs.yml` cleanly in strict mode (`0.21s`, 0 warnings); Mermaid, search, and `docs/stylesheets/extra.css` (hidden right TOC + `90rem` `.md-grid`) all work out of the box.
- **Why staying on MkDocs Material for now:** Zensical `0.1.3`'s built-in `include-markdown` adapter translates tags to `pymdownx.snippets` and ignores `rewrite-relative-urls`, leaving `docs/...` links inside `../README.md` (included by `docs/index.md`) as `href="docs/..."` (404 on the generated homepage). Revisit once Zensical supports relative URL rewriting or if `docs/index.md` is decoupled from `README.md`.
