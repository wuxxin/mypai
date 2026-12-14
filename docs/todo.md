# TODO & Research Backlog

## Phase 5 Status (Complete — Milestones 1–5)

- **Implemented in M1–M4:**

  - Unified MCP binary/key naming (`local-tools-mcp`, `peers-mcp`, `principal-mcp`, `workflow-mcp`), 4-tier `PEERS_ROLE`, arbitrary-CWD `bin/lifeos`, shared `src/mypai/rpc/` engine, and LifeOS `v8.761.0` SHA-256 recanonicalization (`tools/lifeos-{diff,overlay}.ts`).
  - `config/gateway.yml`, generic named sessions (`principal-chat`, `peer-controller`), Track 2 unified routing (`PrincipalPresenceState`, `HIGH-RISK` CC, 30s fail-safe `approver:` delegation, `PARKED` paused-TTL queue, deferred digest), read-only Control Plane Web UI (`:22085/ui`), `PrincipalIoExtension.ts` split, and 5 scheduled LifeOS Dagu DAGs.
  - `sandbox-ctl` schema v2, 3-layer systemd `--user` split (`mypai.yml`, `signal.yml`, `syncthing.yml` + `mypai.timer` `60s`), `mypai-desktop-bridge`, `mypai-dbus-secrets-proxy`, and `signal-cli-rest-api` v0.102 (`AUTH_TOKEN` enforced).

- **Implemented in M5 (Sign-Off Complete — see [History](history.md)):**

  - Syncthing `python-watchfiles` drop-folder watcher (`src/mypai/gateway/channels/syncthing.py`, `~/device/inbox`, startup `mtime_ns` watermark, 4s debounce, >5-file resync-storm cap).
  - Signal `Last-Event-ID` SSE resume + clean-EOF backoff, `poll_cleanup: remote_delete`, multi-select `👍`/`👎` finalization, split outcome UX, v0.102 `/v1/accounts` object auto-discovery, opt-in `presence.mobile_burst_dnd`, and thin host `bin/signal-ctl` wrapper.
  - `omp` `formDialog` (`extension_ui_request` `method="form"`) RPC bridge (`src/mypai/gateway/form_bridge.py` + `LifeOSChatController`).
  - Live Trace Gate #2, 6-part Live E2E Battery, and Cumulative Phases 0–5 Regression Gate verified green.

### Post-Phase-5 Polish (Implemented)

- [x] **Gateway-centric naming & terminology:** Renamed `bin/principal-poll` → `bin/principal-ask` and `principal_ask_poll` → `principal_ask_question`, and updated descriptions/help/prompts across `principal-{notify,approval,ask}`, `principal-mcp`, and `gateway/` to describe `mypai-principal-gateway` (`:22085`) routing across GNOME Desktop and Signal.
- [x] **Desktop Bridge systemd/process inspection (`GET /v1/mypai`, `GET /v1/proc`):** Added `src/mypai/desktop/inspector.py` on `mypai-desktop-bridge` (`mypai.target` units/timers/slices and `mypai.slice` cgroup process tree), proxied via `:22085/v1/mypai` and `:22085/v1/proc`.
- [x] **Upgraded `🏠 MyPAI Control Plane (:22085)` Web UI (`/ui`):** Added `mypai.target` services/timers and `mypai.slice` process tree panels, Light / Dark / System theme toggle (defaulting to System `prefers-color-scheme`), friendly status ribbon pills, and improved card formatting.
- [x] **Externalized prompts, direct-final-reply contract & curated skills:** Removed hardcoded `SIGNAL_CHAT_PREAMBLE` and `SUMMARY_PROMPT` in favor of `omp/agent/prompts/{principal-chat,session-summary}.md`; inverted `principal-chat` to emit its normal reply as direct final assistant text (placed last after any LifeOS assistant/Noben `🔵` line, reserving `principal_notify` for structured cards/spoilers/attachments/out-of-band notices); scoped typing indicators to `turn.channel == "signal"`; enabled curated on-demand skills (`skills.enabled: true`, `enableSkillCommands: false`, `includeSkills: [...]`) in `omp/agent/principal-chat.yml` while keeping `peer-controller.yml` skills-off; retired unused `bin/sandboxed-omp`.
- [x] **Dagu workflow helpers (`bin/dagu-*`):** Added `bin/dagu-omp`, `bin/dagu-lifeos`, `bin/dagu-agy`, `bin/dagu-approval`, and `bin/dagu-notify` and migrated `hybrid-coding.yaml`, `daily-digest.yaml`, and `multimodal-ingest.yaml` off inline `jq` / callback boilerplate.
- [x] **`sandbox-ctl` unit-suffix forwarding & env-file caching:** Forwarded explicit `.{target,service,timer,slice,socket}` suffixes in `sandbox-ctl {start,stop,restart,status,enable,disable}` directly to `systemctl --user`, and added `secret-export --all` + valid RAM-env reuse (`--refresh` to force) + per-run `SecretResolver` caching.
- [x] **Native Python `PyNaCl` KeePassXC Browser Protocol client (`sandbox-ctl`):** Replaced `git-credential-keepassxc` completely with a native `nacl.public` UNIX-socket client (`KeePassXCClient` + `0600` `~/.config/sandbox-ctl/keepassxc-association.json`, single persistent socket reuse, `triggerUnlock`, `set-login`, `get-totp`, and offline mock-server tests).
- [x] **Desktop `Later` label + Signal read receipts & 5s delayed typing:** Renamed Desktop dialog `Defer` button to `Later`, added silent Signal read receipts (`POST /v1/receipts/{account}`) on inbound messages, and delayed Signal typing indicator start by `5s` (`chat_typing_delay_seconds`).
- [x] **Strata pre-sleep KV flush + full VRAM/RAM unload (`submodules/agents-shared`):** Updated `scripts/strata-launcher.py` (`SIGUSR1` runs `CLEAR_CACHE` to SSD `conv-spill` then `svc.unload_waiting(5.0)` on a daemon thread, releasing ~23.8 GiB RX 7900 XTX VRAM + ~74 GiB pinned host RAM while keeping `:20080` up for transparent reload) and `/usr/lib/systemd/system-sleep/local-chat-strata.sh` (moved barrier from `/tmp/strata-reclaimed` to `/run/user/<uid>/strata-reclaimed`, raised wait to `30s`), fixing S3 `amdgpu`/`ttm_pool_alloc` suspend deadlocks; also expanded host `rpool/data/user-cache` quota to `60G`, disabled all `com.sun:auto-snapshot*` labels, and cleared stale cache files so Strata's SSD spill tier stays active.

- [x] **Docs consolidation (done):** retired `docs/phase*.md`, folded durable content into `architecture.md`, `execution-tiers.md`, `sandbox-manifests.md`, `principal-gateway.md` (design contract), added `mcp-servers.md`, `services.md`, `e2e-testing.md`, `history.md`, and redrew `diagrams.md` plus the whole-system flow in `architecture.md`. Claims were checked against source (`src/mypai/mcp/*`, `config/gateway.yml`, `mypai.yml`, Dagu config and DAGs).

### Remaining Post-Phase-5 Backlog / Cleanup

- [x] **Emoji docs sync:** Updated `docs/principal-gateway.md`, `docs/e2e-testing.md`, and `docs/diagrams.md` to match the live reaction/status emojis (`🎵` for voice transcription, `💭` for `principal_react` long thinking, `👀` for in-flight `steer` while busy, silent read receipt + 5s delayed native typing for normal turns).
- [x] **Suspend/resume secret-unlock resilience:** Hardened `sandbox-ctl` (`SecretResolver` retries transient `ConnectionError`/`OSError`/socket resets and re-discovers recreated sockets; `*-secrets.service` uses `RemainAfterExit=yes` so post-resume restarts reuse tmpfs env files instead of failing `Requires=`; v2 services and helpers default to `RestartMaxDelaySec=120`, `RestartSteps=5`, `StartLimitIntervalSec=600`, `StartLimitBurst=10`).
- [x] **Remove legacy migration code and v1 compatibility shims:** Removed `schema_version: 1`, singular `service:`/`isolated_helper:`/`sidecars:`, `binaries:`/`gui_entries:`/`sandbox-launcher` aliases, and `parse_legacy_env` `.env` fallback from `sandbox-ctl` (migrated `test_sandbox_ctl.py` to v2), and removed retired wrapper cleanup lists from `mypai.yml`.
- [x] **Interactive `~/agent-private/lifeos` git cleanup** (delegated to local `lifeos` peer via `peers-mcp`; committed `7514335`, working tree clean).
- [ ] **5-Domain Architecture Code Review** (`review-work` P0–P3 subagents across Gateway/Routing/Security, Desktop Bridge/Inspector/UI, MCP Spine + RPC, sandbox-ctl/Manifests/Dagu, and TypeScript Extensions + LifeOS Overlay) — **deferred to after Phase 6**.

## Phase 6 Backlog

- gateway api looks unclear, also get rid of poll where our more ask and ask_question is not missleading (so except real signal related code), but the gateway api should be neutral, harness similar to notification, approval, ask, or ask-.question 

- consolidate dagu-agy, dagu-lifeos, dagu-omp, ephermeral-agy epehermal-lifeos, ephemeral-omp, lifeos into
  omp-call --local --cloud --ephemeral --silent --dagu --lifeos (only on --local)
  agy-call --ephemeral --silent --dagu
  make the outer layerwrap omp to omp-call agy to agy-call 

- mypai-desktop-bridge: add a switch configurable feature: initiate a sandbox-ctl scriptcopy, sandbox-ctl install mypai from ... 
make it callable from the principal gateway only, and make the principal gateway to take /system upgrade as signal command, which will need an additional high-risk aprove if triggered, 

- migrate local-inference stack into a sandboxctl structure, and rewrite into mypai and local-inference.yml configuration type to slowly deprecated the inference part of agents-shared, add the local inference parts into the mypai gui

- explain the lot fallbacks of session-summary, i count three times similar text, also search all fallback defaults of all files, where we add drift possibilities, and where we really should default something.

- add image inline chat and syncthing incoming, add to chat bot to make "👀" reaction to a picture that gets analysed (and remove it when done, because removing react is silent, but visible), if not already inlined so if another analyse of the picture is needed, or it was not inlined .

- also make sending voice via tts from the principal-chat working, so if i just say send me whatever content as audio, it doesnt have to do a lot, maybe local-tools tts and then send to principal, and set the last message with a footer that the principal gateway knows not to copy last send text to signal over, because its the "SILENT: ANSWERED INLINE", or not if it wants to send a audio and a text.

- rethink security boundaries, make them either real, or a convention, or irrelevant, but document it everywhere it makes sense.
  mostly its a dont accidently delete my host files, dont exfiltrate my secrets, and we want to keep lifeos files really on local inference only,
  it doesnt make sense if we make cloud agents read private data, we can let the agents talk to each other so it doesnt have to be and should not accidently habben

+ look at gnome notifications, how much text usually fits and make use of the big emoji, (keep it to one), thats eiterh in the middle or right end of very short text, estimate no emotion Characters, and with emojis, maybe they are more or less same, we should always try to hit the first characters plus emojis with a real user valuable information

+ once scope is decided and feature paths are done, split into fitting milestones, for smoth development and upgrade path

+ revisit all default path finding for scripts, or other source, or wrapper, that somehow need to find a mypai config file, we should not need the sourcedir files for normal operation, check if all files needed for operation are copied /synced to local locations, that meet our dir structure.

+ controller should not be a always on session, but a controller call, that just returns the controllers judgement back to the principal
+ 
+ add a2ui like discussed in ai studio session 
+ add a2a features

<AgentsEmoji> <running>(<running workflow>)/<idle-waiting-or-suspended> | <unread notification> <pending approvals/parked approvals> <pending conversations/parked conversations>

- Notifications
- Approvals
- Conversation

event: creationdt, source: processid/type (eg. 123/antigravity 234/omp 345/dagu )
type: workflow, interactive-terminal, headless-harness, interactive-gui,
llmmodel: cloud, local

### Submodules / Strata

- Review and incorporate uncommitted `strata-engine-git-hip` updates (and `research/strata-status*`, `scripts/update-strata-status.py`) in `submodules/aur-packages` in a dedicated follow-up.

### submodules / oh-my-pi

- review changes of running to head, and look what we could use, what we need to adapt.

### Voice / Audio
- Use Parakeet with Phonon multilingual as our tts engine, for better multilingual support, and maybe live audio voice streaming with local-router.py support

### MCP/SKILLS/AGENT-FRAMEWORKS/TOOLING reEvaluation

revisit MCP Servers & Skills to evaluate and Agents Frameworks & Tooling to evaluation, what could be integrated in this phase

## MCP Servers & Skills to Evaluate
- `/plugin marketplace add anthropics/claude-plugins-official`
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

## Agent Frameworks & Tooling to Evaluate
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
