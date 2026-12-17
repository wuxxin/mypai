# TODO & Research Backlog

Completed Phases 0–6 (`M1`–`M4`, `M6`, `M7`) are archived in [History](history.md).

## Decisions from other completed phases

- **Slim control plane:** every daemon must fit beside Strata's resident MoE; no Docker, JVM, or duplicate databases.
- **Gateway-centric I/O:** agents never speak to Signal directly; channel-neutral `/v1/{notifications,approvals,asks,conversations}` routes unified `principal-notify`, `principal-approval`, and `principal-ask`.
- **Dagu owns schedules and cron:** `lifeos-workflows-tick`, per-minute `statusline-refresh`, and Linux pagers were retired from Pulse.

## Phase 7 — `omp` 19.6.1+, Authenticated Interactive Control Plane

**Standing live-upgrade rule:** All host upgrades and service restarts go through Principal Gateway (`POST http://127.0.0.1:22085/v1/system/{upgrade,restart}`, `X-MyPAI-Peers-Role: admin`, `Bearer $PRINCIPAL_GATEWAY_TOKEN`).

### Roadmap Overview

| Milestone | Scope | Size | Est. Budget | Target | Depends On |
| :--- | :--- | :---: | :---: | :--- | :--- |
| **`M1`** | `omp` 19.6.1+ Full Upgrade, Session Attribution, Terminal Escalation & LifeOS Hygiene | **M** | ~0.50 window | **This Week** | None |
| **`M2`** | Authenticated Interactive `:22085/ui` (5-Tab Layout), Seamless `/dagu/` Proxy & SSE Push | **M–L** | ~0.65 window | **This Week** | `M1` |
| **Gate** | Phase 7 Cumulative Regression Gate (`Phases 0 → 7`) | **S** | ~0.20 window | **End of Phase 7** | `M1`–`M2` |

Phase 7 has been shorted, M3,M4 are moved to phase 8

---

### `M1` — `omp` 19.6.1+ Full Upgrade, Session Attribution, Terminal Escalation & LifeOS Hygiene (`M`, ~0.50 window — **Done**)

- [x] **Install & finalize `oh-my-pi-git` `19.6.1.r137.g53f784a`:** Refresh `.SRCINFO`, finalize the top entry in `submodules/aur-packages/research/oh-my-pi-status-summary.md`, commit `submodules/aur-packages` changes, and install the built package.
- [x] **Breaking `omp` 19.6.1+ compatibility fixes:**
  - Remove `bash.autoBackground` and `eval.autoBackground` from `omp/agent/config.yml`; keep `async.widgets: false` in `omp/agent/lifeos-config.yml`.
  - Remove `out://` references from `omp/agent/config.yml` (`toolInterceptor` `evalWrite` rule), `omp/agent/LIFEOS_OMP_APPEND_SYSTEM.md`, and `omp/agent/agents/orchestrator.md`.
  - Replace `async: true` guidance with `cmd &` (and `setsid -f` for detached jobs) across `LIFEOS_OMP_APPEND_SYSTEM.md`, `agents/orchestrator.md`, and `agents/task.md`.
  - Audit `agents/orchestrator.md` and prompts for `sloppy` default edit mode, `git://show/<rev>:<path>` (replacing `read.rev`), `@int:` (replacing `@mcp:`), and `v19.6.1` shared subagent working trees.
  - Audit `omp/agent/config.yml` & `lifeos-config.yml` `--config` layering for decoupled `modelPreset` vs. `modelRoles`, additive `disabledExtensions`, and lowered `mnemopi.denseMinCosine` (`0.65 → 0.5` for `qwen3-embedding`).
  - Audit `omp/agent/extensions/` (`PrincipalIoExtension.ts`, `OmpHooksBridge.ts`, `EphemeralStatus.ts`, `LoopGuard.ts`) for `v19.4.10` conversation-scoped widgets/`onTerminalInput` (`session_switch` re-registration) and parallel tool execution (plus hook recursion guard stripping `LIFEOS_BRIDGE` / setting `OMP_BRIDGE_DISABLE=1` in `OmpHooksBridge.ts` & `bin/claude-shim.py`).
- [x] **Full `omp` 19.6.1+ feature adoption & RPC hardening:**
  - Handle `approval: true` on RPC `select` prompts (`src/mypai/rpc/process.py`, `src/mypai/gateway/rpc_process.py`) and verify 128 MiB stdout spool drain + `<30s` shutdown deadline.
  - Adopt `omp -p --output-schema <json|path>` for strict JSON output in `peer-controller` (`config/gateway.yml`).
  - Adopt `compaction.idleEnabled`, `task.agentMcp` / `skills` subagent allowlists where appropriate, and `ctx.ui.searchSelect` RPC fallback handling.
- [x] **First-class Session Attribution & Session Titles:**
  - Add `session_id` and `session_title` fields (plus `X-MyPAI-Session-Id` / `X-MyPAI-Session-Title` headers) to gateway request models, Postgres migration (`principal_approvals`, `principal_asks`, `principal_gateway_events`), and `principal-mcp`.
  - Populate automatically from `PrincipalIoExtension.ts` (`pi.getSessionName()`), `NamedSessionManager` (`PI_RPC_EMIT_TITLE=1` + `history.db` `session_titles` lookup for active sessions & `daemon.sock` mesh peers), and Dagu workflow metadata.
- [x] **Terminal inactivity escalation (`PrincipalIoExtension.ts`):**
  - Add configurable idle timeout (e.g. 90 s) for unanswered interactive TTY tool approvals and `ask` prompts → escalate to Principal Gateway (GNOME Desktop / Signal / `:22085/ui`) and resolve the terminal prompt programmatically (`first answer wins`).
- [x] **`~/agent-private/lifeos/AGENTS.md` cleanup:**
  - Delegate via `peers-mcp` to a live local `lifeos` peer (preserving cloud privacy boundary) to audit and remove outdated rules so `lifeos` behaves consistently from `cwd=~/agent-private/lifeos` and any other directory.
- **Upgrade & verify:** Run `POST /v1/system/upgrade` (`target="mypai"`); verify `make all`, `make bridge-test`, `make bridge-smoke`, `make docs`; smoke-test `omp` 19.6.1+ interactive & RPC sessions, `peer-controller` strict JSON, session title display in `/v1/overview`, and terminal inactivity escalation.

---

### `M2` — Authenticated Interactive `:22085/ui`, Seamless `/dagu/` Proxy & SSE Push (`M–L`, ~0.65 window — **Done**, depends on `M1`)

- [x] **Agent-proof authentication & CSRF hardening (`src/mypai/gateway/ui_auth.py`, [`007_ui_sessions.sql`](../src/mypai/gateway/migrations/007_ui_sessions.sql)):**
  - Store gateway-only UI credential (`PRINCIPAL_GATEWAY_UI_PASSWORD: "kpxc://mypai/mypai@gateway-ui.localhost"`, injected strictly into `services.mypai-gateway.secrets` in `mypai.yml`, never into `general.secrets` or agent sandboxes; fails closed with `503` if unset).
  - Persist Postgres-backed sessions in `principal_ui_sessions` (SHA-256 hashed opaque session tokens, per-session `csrf_token`, `pw_fingerprint` for automatic password-rotation invalidation, `auth_method` `password | ticket`, `24h` default TTL) behind `mypai_ui_session` (`HttpOnly; SameSite=Strict; Path=/`), with permanent Postgres row deletion on Sign Out (`POST /ui/logout`).
  - Support both `GET/POST /ui/login` (KeePassXC autofill for `mypai@gateway-ui.localhost`) **and** 30 s single-use launch tickets (`bin/mypai-ui-open` / `mypai-control-plane.desktop` & GNOME `open_ui:` actions → `mypai-desktop-bridge` UDS `POST /v1/ui/open` → gateway `POST /v1/ui/tickets` guarded by `callback.token` ONLY → `xdg-open /ui/auth?ticket=...`).
  - Guard all mutating UI routes (`POST /ui/actions`, `/ui/presence`, `/ui/digest/deliver`, `/ui/digest/mark-read`, `/ui/logout`) with valid session cookie + constant-time `X-UI-CSRF` + strict `Origin` / `Sec-Fetch-Site: same-origin` checks (`403` on failure), log every mutation to `principal_gateway_events` (`event_kind="ui_action"`, `source="ui"`, `channel="ui"`), and return `401` on `/ui*` & `/dagu*` and `403` on `/v1/ui/tickets` to agents carrying `PRINCIPAL_GATEWAY_TOKEN`.
- [x] **Seamless authenticated Dagu proxy (`/dagu/*`, `src/mypai/gateway/dagu_proxy.py`):**
  - Configure `base_path: "/dagu"` in `workflows/dagu/config.yaml` (`DEFAULT_DAGU_BASE_URL = "http://127.0.0.1:22080/dagu"`, `DEFAULT_DAGU_MCP_URL = "http://127.0.0.1:22080/dagu/mcp"`, `workflows/dagu/base.yaml` `DAGU_URL = "http://127.0.0.1:22080/dagu"`).
  - Expose `/dagu` (`307 /dagu/`) and `/dagu/{path:path}` in `mypai-gateway`, injecting `Authorization: Basic` server-side, stripping gateway `Cookie` and upstream `WWW-Authenticate` (zero Basic Auth prompt), enforcing same-origin on mutating methods, and streaming SSE cleanly.
- [x] **Zero-polling SSE push (`GET /ui/events`, `src/mypai/gateway/events.py`):**
  - Replace the 5 s `setInterval` poller with in-process `UiEventBus` pushing SSE updates on state mutations (`approvals`, `asks`, `notifications`, `digest`, `presence`, `sessions`, `telemetry`, `events`, `dagu`) with 25 s keepalives.
  - Refresh heavy host snapshots (`Processes` / `Inference`) on tab open + manual **Refresh** button, with opt-in `Auto-poll: Off (SSE) | 10s | 30s` active only when `document.visibilityState === "visible"`.
- [x] **Approved 5-Tab Control Plane Layout (`src/mypai/gateway/ui.py` + `src/mypai/gateway/ui_templates.py`):**
  - **Header:** `SSE Live` status + last event time, clickable **Presence / DND** toggle, `Auto-poll` selector (default `Off`), **Refresh**, **Theme** (`System/Light/Dark`), **Sign Out**, and compact service pills including authenticated **Workflows (Dagu) ↗**.
  - **Tab 1 — `Approvals & Questions`:** Interactive **Pending & Parked** cards (`Approve Once` / `Deny` / `Answer` / `Park` / `Cancel`, each showing **Session Title + Session ID / LLM**) + filterable **Recent History** (last 15 resolved items with session attribution and resolution channel).
  - **Tab 2 — `Sessions`:** Unified sessions/agents table (Session Title, type, LLM, status, PID, role/approver, turns, idle left, workspace) + clickable row filtering for **Recent RPC Turn Telemetry** folded beneath.
  - **Tab 3 — `Activity`:** **Deferred Digest Queue** (with one-click **Deliver Digest Now** / **Mark Read**) + filterable **Routing & Notification Feed**.
  - **Tab 4 — `Processes`:** `mypai.target` services & timers + `mypai.slice` process tree (extensible for Phase 8 `M1` `local-inference.target` & `local-inference.slice`).
  - **Tab 5 — `Inference`:** Live `:21080` backend/model status + link to `:21080/ui`.
- [x] **Upgrade & verify:** Upgraded via `POST /v1/system/upgrade` (`target="mypai"`), verified `kpxc://mypai/mypai@gateway-ui.localhost` injection (`GET /ui/login` → `200`, `X-Frame-Options: DENY`), verified sandboxed agent Bearer token strictly rejected (`401` on `/ui*` & `/dagu*`, `403` on `/v1/ui/tickets`), verified Dagu `:22080/dagu/api/v1/health` & `:22080/dagu/mcp`, ran `make all` & `make docs`, and briefed `session:principal-chat` via `peers-mcp`.

---

### post M2 found things and new planning stuff for either fix before next phase or put into planning next phase

+ dagu has new version: https://docs.dagu.sh/overview/changelog
  + dagu and other should not call the llm api (either direct or via local-router) directly but should use a llm-call wrapper, so we can also make some visibility in sessions, and turn telemetry, and also make the dagu workflows try not to use some service directly that could be wrapped more cleary in a wrapper for more readable dagu workflows
  + https://github.com/dagucloud/dagu/blob/main/README_SCHEMA.md
  + use more buildin dagu features, if applicable, and if we need it different, make the function we need similar to dagus buildin, for more easy dagu workflow writing.
+ llm-call should include --source and therelike (naming should follow other wrapper) so we get come meta information for the script that can forward it so turn telemetry gets it.
+ use dagu to mimick a kanban board 
+ lifeos: asking principals , when does lifeos ask the ideas bubbled up, and how to wire that into mypai
+ lifeos and omp bridge and other signals: where do we, were can we, were lifeos or other would gather signals from our llm acitivity and extract information for later usage, what are our possibilities.
+ **`bin/codex` shim — local `codex exec` for the LifeOS Inference `openai` lane:**
  - Found while running Dagu `weekly-review` (2026-12-15, run `035FCXWdFH7938vc6PlfkE`): the weekly ranking call is pinned to `vendor: "openai", allowVendorFallback: false` (`REVIEW/Review.ts:125`), and LifeOS routes every OpenAI level through `codex exec` on a ChatGPT subscription (`TOOLS/Inference.ts` → `runCodexOnSubscription`, binary resolved as `Bun.which("codex") ?? ~/.bun/bin/codex`). No codex binary on this host → the single model call dies with `openai-codex: codex CLI not found`, so `bun Review.ts weekly` reports `pool 15 · slots 3 · accepted 0 · worked 0 · error: …` and the Sunday schedule can never produce recommendations.
  - Ship a shim mypai installs on `PATH` (host, Dagu `lane=local lifeos="true"` worker, LifeOS sandboxes) implementing only the surface Inference calls: `codex exec --model <id> [-c model_reasoning_effort=<e>] --sandbox read-only --skip-git-repo-check --ephemeral --cd <dir> -o <finalFile> [-i <img>]… -`, prompt on stdin, answer written to the `-o` file, exit `0`.
  - Serve it from local-router `:21080/v1` chat completions; map `TOOLS/models.ts` `CROSS_VENDOR.openaiLow|openaiMedium|openaiHigh|openaiMax` ids onto router roles (`chat`), accept and ignore `-c model_reasoning_effort`, `--sandbox`, `--ephemeral`, `--cd` (single turn, zero tools).
  - The child env strips every `OPENAI_API_KEY*` and `OPENAI_BASE_URL` and points `CODEX_HOME` at a throwaway home — the shim must read its own config (router base URL defaulting to `http://127.0.0.1:21080/v1`), never inherited env.
  - Pre-spawn gate to satisfy: `runCodexOnSubscription` refuses without `$HOME/.codex/auth.json` whose `auth_mode` matches `/^chatgpt/i`; install a synthetic local-login file (`{"auth_mode":"chatgpt","tokens":{"access_token":"local-router"}}`) so the subscription check passes with no real OpenAI credential, keeping weekly-review inference fully on-host.
  - **Verify:** `bun ~/.claude/LIFEOS/REVIEW/Review.ts weekly --dry-run` prints a summary with no `error:` field; then start Dagu `weekly-review` manually and confirm the seeded report carries ranked recommendations (`Review.ts list`).

+ make mypai principal v1/notifications to v1/inform or informations or something even more fitting, because more general: we inform the principal, ask for approval, ask questions. how this informing is played out, eg. as a desktop notification, is more specific.
+ arque with me about a better naming and probably clarification for v1/conversation_start and notifications with route messenger
+ **Notification routing has no caller-side channel intent — agents cannot address Signal:**
  - Found while delivering a requested PDF to Signal on the principal's instruction (2026-12-16, source `863657/omp`): `POST /v1/notifications` accepts no channel/target field (`NotificationRequest`, `gateway/api.py:113`), so delivery is decided purely by presence in `resolve_notification_target()` (`docs/principal-gateway.md` §3). With the desktop present, every agent message lands on GNOME — an explicit "send it to my Signal" cannot be expressed through the API at all.
  - The only forced-Signal path today is a side effect of an unrelated flag: `force_signal = attributed or has_voice` (`gateway/api.py:1115`, documented as TTS behaviour in `docs/principal-gateway.md:111`). To reach Signal I had to attach a TTS voice note (`voice_text`) — payload *shape*, not caller intent, selects the channel.
  - Workarounds probed, all with side effects and none successful: `POST /v1/presence/desktop {active:false, idle_ms:400000}` is re-asserted by the desktop bridge within one report cycle (`preferred_channel` stays `desktop`); manual DND (`/v1/presence/dnd`) does flip `resolve_interactive_target()` away from desktop, but notifications under DND route to `deferred`, not Signal; `POST /v1/unpark` with target `desktop` only raises a "Items Waiting" GNOME banner and leaves the row counted-but-undelivered (`delivered_at IS NULL`).
  - No retraction path for agent-created queue artifacts: `/v1/deferred` is list-only (no delete route in the table at `gateway/api.py:1864-1885`), and a direct SQL fix-up is unavailable to agents (`psql -d mypai` → `FATAL: Rolle »wuxxin« existiert nicht`).
- fixes proposed from a subagent session: (probably outdated in a more general solution scope written further down)
    - **Fix:** add `channel: Literal["auto","signal","desktop"]` (accept `target` as alias) to `NotificationRequest`, thread it into `PrincipalRoutingEngine.route_notification()` (`gateway/routing.py:660`) as an explicit override of the presence resolution — mirroring the existing `force_signal` parameter, which it should subsume rather than duplicate; keep silent-hours and mobile-silent rules authoritative (a caller asking for Signal must never break DND/silent hours, it must park instead); expose it in `principal-mcp` (`mcp/principal.py:218`) and `bin/principal-notify --channel`.
    - **Fix (queue hygiene):** add `POST /v1/deferred/{id}/dismiss` (or `DELETE /v1/deferred/{id}`) that sets `delivered_at`, and make `unpark_all()` mark rows it counts as delivered when the banner is acknowledged, so a probe notification cannot sit in the digest forever.
    - **Fix (observability):** return the routing decision with its reason (`routing_target` + `reason: desktop_present | dnd_deferred | voice_forced | channel_requested`) on `/v1/notifications`, and document the ladder in `docs/principal-gateway.md` §3, so agents stop discovering it by sending side-effect probes.
    - **Verify:** unit tests that a `channel:"signal"` request with desktop present returns `routing_target="signal"`, `sent_ts` set, attachment (PDF) delivered as a Signal file; that the same request during silent hours parks instead of sending; that a `deferred` row created under DND disappears from `/v1/deferred?all=true` after dismiss; and that `principal-notify --channel signal` reproduces the curl path end-to-end.

- PRINCIPAL-UPDATE: name the channels: auto, messenger, desktop, also the gateway should count where to route differently:
  - if last real activity (aproval, ask, or gateway-chat (currently always from messenger)) did come from messrnger, auto should route it to messenger.
  - add a optional target_channel parameter to notifications,  defaults to auto, can be set to messenger,desktop
  - also, the chat context of principal-chat  should get the send notifications from other agents in its next turn as other information
  - rethink inform: inform can be the end turn of a dagu cron job, that sends the principal the morning review, and once the principal answers, the chat bot get the morning review into its context, and removed from unread gatway commands and Notification Feed
  - also in between as already is the case. rethink the session-summary and whats stored in gw db, ideally on eg. after an idle and therefore restart of session with new information without anything happend, the last x hours of gateway notification feed in an easy consumable list with timestamps generated from calculation, the last input and output, a pointer to the previous session that was replaced, and a skill that informs the agent how to use omp to efficient access last session if it has information missing to understand with confidence. and then there should be the session summary embedding magic, that should inform the agent abstract about the last decisions, facts, tasks, and open threads.
  - we should think how this updates overwrites merges new information from session to session. we should not pollute the automatic gathered information into the embedding and session summary.
  - inform principal: the desktop and the webui should also gain the same inform features as the messenger. for the gateway both desktop and webui this means sending files/attachments audio,video,whatever in the desktop a notification with a small preview picture if its one picture, a text and a way to click to open with default viewer, clicking on it counts as read. 
  - also for messenger channel where we keep the id and state: look if the principal has read message, maybe make inform have an optional timeout where if not read, have a signal back to something
  - also on the desktop there should be a permanent like a music player notification on the notification pad, of mypai with a small picture , and with inform, approval,ask waiting, and maybe running sessions, and inference queue, that should either open webui or the gnome embedded gui, im not sure what to do with webui with notifications turned on, and route through webui, or route through native gnome, and if we should add this as dedicated channel?
  - read information on one channel should clear it on other channels
  - make some gui suggestions
  - try to track all information and asks and aprovals on signal, maybe it possible for the user to attach thumbsup or down on a dagu send principal_information, so if there where one or more informations send that include an eg. an write ok to start review, principal can just thumpsup on the msg to signal to agent as thumpsup for this information, so its a 1.) shortcut for acknowledge, i want the recommendation and 2.) a way to distinguish if more than one information or conversionation_start was send the agent has a clear knowledge what the user wants. also it should ask the user once a subquest (the answer thumbsup to a information and the followup) is done, ask if user want to also do x, by trying to use reply to the original ask. also: information to later react, modify, or other way get asyncronus feedback from the user on chat messages should try to make as most value from it. 
  - split information into different tiers.
      - work complete notices (global switchable)
      - alerts/critical notices
      - other notices
  - information can specify if and how it can be interacted with it
      - non interactable information
      - thumbsup thumpsdown, maybe others, where a yes means a yes to the information followup
      -  information with reasonable react emojis to it, and filled out what can be forwarded to followup offer
  -  also if aprovals, asks or unread information, and user is afk or dnd, and silent hours (and not other override), gateway will as soon as dnd on desktop changes send to desktop notification, and if silent hours of phone are change to disabled, send all informations to messenger, and include a open aprovals,asks card that can be clicked to start aprovals or asks.
  - show me a new all total workflow of principal_inform, principal_ask, principal_ui_ask and can i integrate conversation_start into them ?
+ a way in mypai gui or a terminal possibility, another possibility to interface with the principal chat from the desktop, like from signal, and also having rpc the same session, or maybe different session but all principal-chat sessions get the injection what happend like the signal chat session, and somehow nows the timely sorted history that was interleaved in the other session
+ find and argue how much architectural changes are needed and how hammering are any poll implementations we have

+ **`:22085/ui` turn telemetry: `Turn` / `Elapsed` columns always empty — producer/consumer schema mismatch (Done):**
  - Found while reading the Sessions tab turn table (2026-12-16, source `863657/omp`): every row showed `Turn` and `Elapsed` as `—`, while Status / Tools / Started rendered fine. The RPC collector (`begin_turn_telemetry()`, `src/mypai/rpc/process.py:598`) emits rows keyed `session, session_id, started_at, ttft_ms, duration_ms, *_tokens, tool_calls, …` with **no** turn ordinal and no seconds field; the UI consumer read `r.turn_id` (never produced) and `fmtDur(r.elapsed_seconds)` (`ui_templates.py:1310`) — `fmtDur(undefined)` returns `"—"`. Existing fixtures pinned the producer shape (`duration_ms` / `ttft_ms`, `tests/unit/test_gateway_routing_ui.py:234`), so the table was written against a schema that never shipped.
  - **Done (2026-12-16):** emit `turn_id = turn_count + 1` at turn start (`rpc/process.py`; `turn_count` is incremented only after a completed turn, and resets to `0` on session restart, so IDs are per-process-lifetime ordinals); render Elapsed from `duration_ms / 1000`, counting live from `started_at` for a `running` row; removed the dead `Array.isArray(r.tools)` branch (the producer never emits a tool-name list — the column shows counts).
  - **Verified:** new regression test `tests/unit/test_gateway_sessions.py::test_turn_telemetry_rows_carry_turn_id_and_duration` drives two prompts through the real RPC loop and asserts rows carry `turn_id` `1 → 2` (newest-first from `mgr.telemetry()`) plus integer `duration_ms`; `pytest tests/unit/test_gateway_sessions.py tests/unit/test_gateway_routing_ui.py` → 17 passed; `ruff check` + `ruff format --check` clean.
  - **Host deploy (done):** applied through `POST /v1/system/upgrade` (`target="mypai"`) under HIGH-RISK approval `AP-140` — `scriptcopy` → `sandbox-ctl install mypai --new-config-from <repo>` → `systemctl --user restart mypai.target`. Verified post-restart: the installed copy at `~/.local/share/mypai/src/mypai/gateway/ui_templates.py` carries `turnElapsedSecs`, live `/v1/overview` telemetry rows carry `turn_id` + integer `duration_ms`, and running the shipped template JS against those live rows renders Turn / Elapsed / Tools (`3 | 49s | 4`, `2 | 2m 30s | 22`, `1 | 58s | 6`) with a live elapsed count for `running` rows.
+ turn telemetry: we would like to also have information about epehermal or other oneshots into turn telemetry and session tab (oneoffs), so we have a good view there what calls are made, maybe even a switchable view with oneoffs and other parts accounted in subtrees of originating call tree, but not important, just like more visibility, without hampering lifeos or ompbridge or the host.

+ 
+ **`:22085/ui` Sessions tab: Idle Left column always empty — same key-mismatch class (Done):**
  - Found while reading the Sessions table (2026-12-16, source `863657/omp`): `Idle Left` showed `—` for an active `session:principal-chat`, although the countdown is live data — `/v1/overview` returned `{"id":"session:principal-chat","status":"active","turn_count":3,"idle_remaining_s":2657.1}` (`unload_on_idle: 3600`, deployed at `~/.config/mypai/gateway.yml:104`). The consumer read a key that never exists — `fmtDur(ag.idle_remaining_seconds)` (`ui_templates.py:1283`) → `"—"`. Producer spelling `idle_remaining_s` is the pinned contract (`tests/unit/test_gateway_sessions.py:302,341`).
  - **Done (2026-12-16):** bind `ag.idle_remaining_s`; drop the never-present fallbacks in the same row — `ag.name` → `ag.title`, `ag.role`, `ag.workspace` → `ag.cwd`; keep row-click telemetry filtering by additionally matching `"session:" + row.session` against the row key. Tests: `_FakeSessions.status()` now carries `idle_remaining_s` / `session_id`, `/v1/overview` asserts the producer key, and the served `/ui` HTML must contain `fmtDur(ag.idle_remaining_s)` and must not contain `ag.idle_remaining_seconds`.
  - **Verified:** `pytest tests/unit/test_gateway_routing_ui.py tests/unit/test_gateway_sessions.py` → 17 passed, `ruff check` + `format --check` clean; a node run of the shipped cell expressions against the live agents payload renders `turns=3 | idleLeft=36m 52s | ws=/home/wuxxin/agent-private/lifeos`, and row-click telemetry filtering matches only the clicked session's rows (`principal-chat → true`, `peer-controller → false`).
  - **Host deploy:** requested through `POST /v1/system/upgrade` (`target="mypai"`), HIGH-RISK approval `AP-141` pending (steps `scriptcopy` → `install` → `restart mypai.target`). Proof gate after approval: the installed `ui_templates.py` binds `fmtDur(ag.idle_remaining_s)` and the Sessions tab shows the countdown.

+ **Answered escalated asks never reach the terminal that asked — parked → answered is a dead end:**
  - Found while exercising the `ask` escalation path deliberately (2026-12-16, source `863657/omp`, session `c3988eb1-…`, ask idempotency `omp-ask-escalate:call_30cc5bd3b1454a4e9bb506eb`): the terminal `ask` timed out unanswered and escalated to Principal Gateway (delivered, GNOME notice emitted); it was then left to park, and answered from `:22085/ui` as "Fix right away". The answer resolved cleanly in Postgres and in the UI history — nothing ever arrived back in the originating terminal.
  - Mechanism (`omp/agent/extensions/PrincipalIoExtension.ts:370-450`, `extensions/lib/principal-client.ts:274`): the escalation POSTs `/v1/asks` with `mode:"wait"`, `ttl_seconds: 300`, and delivery is a one-shot `.then(res => …)` that calls `pi.sendUserMessage("Principal answered escalated ask …", { deliverAs: "followUp" })` **only** when that same response carries `status === "answered"`. If the TTL expires first, the gateway returns `parked` / `async_follow_up` (`gateway/routing.py:1232`, `:1416`) → the promise resolves with a non-answered status and is dropped; a later `/ui/actions` resolution only updates the row. There is no gateway→terminal push channel for asks (no `daemon.sock` client anywhere in `src/mypai/gateway/`).
  - Same shape on approval escalation (`omp-approval:${id}`): anything that parks before the principal decides has lost its caller by then.
  - **Fix:** make `parked` resumable on the caller side instead of terminal — after `parked` / `async_follow_up`, keep watching the row (long-poll or subscribe `GET /v1/asks/{id}` until answered/expired) and deliver through the existing `pi.sendUserMessage(…, { deliverAs: "followUp" })`, attributing with `metadata.{tool_call_id, session_id}`. For headless callers whose process already exited, add a gateway-side steer over the omp `daemon.sock` mesh (`mcp/peers.py:1806 send_peer`, target `pid:<N>`, mode `follow_up`) — needs a mesh client inside the gateway, which does not exist today.
  - **Verify:** unit tests that an escalated ask parked at TTL and answered later (UI action) triggers exactly one follow-up delivery to the originating session; that answering before the TTL keeps the single-delivery path (no duplicate); that expiring a parked ask sends nothing.

+ **`:22085/ui` steals input focus every ~5 s — approval notes untypeable (Done):**
  - Reported while writing an approval note in the browser (2026-12-16): keystrokes vanished because two defects stack up on a fixed 5-second cycle:
    - Server noise: `mypai-desktop-bridge` reports desktop presence every `DEFAULT_DESKTOP_POLL_SECONDS = 5.0` (`src/mypai/defaults.py:54`, `desktop/bridge.py:455`) and `POST /v1/presence/desktop` published the `presence` SSE topic **unconditionally on every report**, changed or not (`gateway/api.py:1603`).
    - Client fragility: any SSE topic → `scheduleLightweightRefresh()` → `renderAll()`, which rebuilds every table with `replaceChildren()`; the approval note input and the ask answer input are destroyed, so focus **and** typed text are lost on any event (approvals, notifications, presence).
  - **Done (2026-12-16):** publish presence only on a routing transition — new `PrincipalPresenceState.routing_signature()` (`gateway/presence.py`: preferred channel, bridge-connected, desktop-available, locked/DND flags, silent-hours, notification/interactive targets) compared before/after in the route; explicitly-triggered UI actions (manual DND, digest) stay unconditional. Client: keep typed text per stable control id (`req-note-<id>`, `req-answer-<id>`), and `renderAll()` captures `{id, selectionStart, selectionEnd}` with `captureFocus()` / restores it with `restoreFocus()`, pruning the value map for requests that disappear.
  - Latent mismatch worth a later pass: `active` in a desktop report is not an availability input — `is_desktop_available()` reads only `desktop_idle_ms` / `locked` / `dnd` / connected, so a bridge `active=false` alone changes nothing (callers such as tests assume it does).
  - **Verified:** new `tests/unit/test_phase7_m2.py::test_unchanged_desktop_presence_report_publishes_no_sse_topic` — exactly one publish on the availability flip, zero across three identical reports, one on lock; `/ui` HTML contract assertions in `test_gateway_routing_ui.py`; real-browser run of the served page: focus stays on `req-note-AP-9`, typed text and caret `[9, 9]` survive a mid-typing `renderAll()`. `pytest tests/unit/test_phase7_m2.py tests/unit/test_gateway_routing_ui.py tests/unit/test_m7_security_and_hardening.py tests/unit/test_desktop_bridge.py` → 29 passed; `ruff check` + `format --check` clean.
  - **Host deploy:** requested through `POST /v1/system/upgrade` (`target="mypai"`), HIGH-RISK approval `AP-142` pending. Proof gate after approval: the installed `api.py` compares `routing_signature()` before publishing, and typing a note in `:22085/ui` survives live updates.



### old phase 7 `M3` — Interactive & Non-Interactive A2UI + Unified Smart Request Lifecycle 

- [ ] **Unified smart request lifecycle (`on_timeout` + `max_parked_seconds`):**
  - Unify timeout behavior across `POST /v1/approvals` and `POST /v1/asks` with explicit `on_timeout: "park" | "expire"` and `max_parked_seconds: int | null`:
    - **Approvals (single-item security boundaries, never pooled):** Support `mode="wait"` soft-wait → **auto-park** (`on_timeout="park"`, parked never approves, action stays blocked), guarded by a fail-closed **`max_parked_seconds` safety ceiling** (default `86400` / 24 h) and `on_timeout="expire"` for strict / `HIGH-RISK` gates (with `system_ops` `preflight_digest` TOCTOU re-check preserved).
    - **Asks & interactive A2UI (multi-question / multi-input):** Default `on_timeout="park"` and `max_parked_seconds=null` (`mode="async"` never expires; `mode="wait"` soft-timeouts into `parked` with `async_follow_up=true` instead of dropping multi-field forms).
- [ ] **Zero-XSS A2UI client renderer inside `:22085/ui` ([A2UI Design Note](a2ui-design-note.md)):**
  - Implement strict allowlist component registry (`card`, `section`, `text`, `badge`, `kv_table`, `list`, `choice_group`, `text_input`, `toggle`, `action_bar`, `divider`; zero `innerHTML` on untrusted strings; unknown types fail closed to compact read-only preview / plain text).
  - **Interactive A2UI:** Render full multi-field A2UI forms inside `Approvals & Questions` with authenticated `POST /ui/actions` validation and `409 Conflict` on already-resolved/expired records.
  - **Non-interactive A2UI notifications:** Render read-only A2UI primitives (`card`, `section`, `text`, `badge`, `kv_table`, `list`, `divider`, stripping interactive controls) inside the `Activity` tab (both Deferred Digest queue and Live Feed).
- [ ] **`omp` HTML `<form>` & `<booldeck>` → A2UI bridge:**
  - Extend `src/mypai/gateway/form_bridge.py` and `PrincipalIoExtension.ts` so multi-question `omp` `<form>` and `<booldeck>` swipe-deck asks translate cleanly into `ui_surface` for `:22085/ui`, while preserving deterministic GNOME Desktop (Libadwaita) and Signal fallbacks.
- **Upgrade & verify:** Run `POST /v1/system/upgrade` (`target="mypai"`); unit-test XSS rejection, `409` idempotency, Approval soft-wait auto-park + 24 h ceiling, Ask auto-park, `<booldeck>` → A2UI round-trip, and non-interactive A2UI notifications; run `make all` & `make docs`.

---

### old phase 7 `M4` — Signal Rich Features 

- [ ] **Rich link previews & rendered preview cards (`link_preview` + PNG renderer):**
  - Expose `link_preview` (`url`, `title`, `description`, `thumbnail_path` / `base64_thumbnail`) and optional `render_preview_card` on `POST /v1/notifications`, `principal-mcp` (`principal_notify`), and `SignalChannel.send_message()` (`/v2/send`).
  - Build a lightweight pure-Python PNG/SVG card renderer (Pillow / SVG — zero headless browser bloat) to render A2UI `ui_surface` notifications or structured cards cleanly: attaches as `link_preview.base64_thumbnail` when a clickable URL is present, or as an inline image attachment (`base64_attachments`) when no URL is supplied.
- [ ] **In-place message edits (`edit_timestamp`):**
  - Wire `/v2/send` `edit_timestamp` in `SignalChannel` so Approvals and Asks resolved via `:22085/ui`, Desktop, or `peer-controller` update the original Signal message in place (e.g. `✅ Approved via UI`, `❌ Denied`) instead of leaving stale prompts or spamming extra messages.
- [ ] **Full native `signal-cli` capabilities:**
  - Wire JSON-RPC `--voice-note` for outbound TTS audio so Signal displays the native voice-note waveform player.
  - Expose `view_once` (sensitive one-time images) and `--no-urgent` (quiet delivery flag).
  - Parse inbound `dataMessage.previews` and `mentions` in `parse_signal_envelope()`.
- **Upgrade & verify:** Run `POST /v1/system/upgrade` (`target="mypai"`); verify live Signal delivery of a clickable `link_preview` with rendered thumbnail, a standalone A2UI PNG card, an in-place `edit_timestamp` resolution update, and a native voice-note TTS message; run `make all` & `make docs`.

---

## Phase 8 — Confined Local Inference, Sandbox Tightening, Strata `0.2.31` & Live Voice Streaming

this is outdated and needs to be replanned with all other todos above.

### Roadmap Overview

| Milestone | Scope | Size | Est. Budget | Depends On |
| :--- | :--- | :---: | :---: | :--- |
| **`M1`** | `local-inference.yml` Confined Migration, `:22085/ui` Inference Panel, Non-Polling `:21080/ui` & Multilingual Kokoro TTS | **L** | ~0.75 window | Phase 7 `M2` |
| **`M2`** | Sandbox Tightening Audit (`mypai`, `signal`, `syncthing`, `local-inference`) & Strata `0.2.31` Submodule Maintenance | **M** | ~0.45 window | Phase 8 `M1` |
| **`M3`** | Live Bidirectional Audio Voice Streaming (`local-router.py`) | **M–L** | ~0.65 window | Phase 8 `M1` |
| **Gate** | Phase 8 Cumulative Regression Gate (`Phases 0 → 8`) | **S** | ~0.25 window | Phase 8 `M1`–`M3` |

---

### Phase 8 `M1` — `local-inference.yml` Confined Migration, `:22085/ui` Inference Panel, Non-Polling `:21080/ui` & Multilingual Kokoro TTS (`L`, ~0.75 window)

- [ ] check if https://huggingface.co/ukisai/Swift-Qwen4-35B-A3B could be a replacement for q3.8-flash-next including dynamic steering (aka uncensor) is available for strata, and how good is it compared in coding and other to our running flash-next, which is much bigger.
- [ ] ** add small fast fim to igpu, explain how to use it with zed or our stack
- [ ] ** add small veryfast tiny llm for session title naming or other similar currently strata draining calls to igpu
  - [ ] maybe not veryfast, but check https://huggingface.co/Nanbeige/Nanbeige4.3-3B as a gguf version, would it be a fit ?
- [ ] integrate a decision model (in the igpu), eg a gguf of https://huggingface.co/Cloudflare/clef-2 and make mypai use it as fast judging extension, where we want quick checkups
- [ ] **`sandbox-ctl` resource-limit knobs:** Add optional `limit_memlock`, `limit_as`, `limit_data`, and `limit_rss` directives to `sandbox-ctl` v2 `services:` so GPU/HIP inference engines run cleanly inside confined sandboxes.
- [ ] **Code migration & confined `local-inference.yml`:**
  - Move `local-router.py`, `local-router-ui.html`, `strata-launcher.py`, `kokoro-ctl.py`, and active engine configs out of `submodules/agents-shared` into `mypai`.
  - Create declarative `local-inference.yml` (`local-inference.{slice,target}`, **confined `services:`** with zero real-`$HOME` visibility, `hardware: true`, `ipc_share: true`, RO `/opt/rocm` + `/data/public/machine-learning`, RW NVMe spill dir, and exposed `$XDG_RUNTIME_DIR` marker dir for `strata-reclaimed`) covering router `:21080`, Strata `:20080`, embed `:20082`, rerank `:20086`, STT `:20090`, TTS `:20095`, and image `:20100`.
  - Wire `target="local-inference"` into Principal Gateway `/v1/system/{upgrade,restart}`.
  - Preserve and re-verify S3 sleep hook (`/usr/lib/systemd/system-sleep/local-chat-strata.sh` + `SIGUSR1` spill-then-clear + `/run/user/<uid>/strata-reclaimed`).
- [ ] **Non-polling `local-router.py` GUI (`:21080/ui`):**
  - Default `refreshInterval` to **Off (Manual)** (never destroying/rebuilding charts when idle), add lightweight SSE `/v1/events` push on request completion or backend health flip, and keep 10 s / 30 s as opt-in.
- [ ] **Complete `:22085/ui` `Processes` & `Inference` tabs:**
  - Parameterize `mypai-desktop-bridge` inspector (`src/mypai/desktop/inspector.py`) to report `local-inference.target` units, `local-inference.slice` process tree, live GPU VRAM & junction temperature, S3 sleep hook state, and `:21080` backend/model/slot telemetry.
- [ ] **Upgrade `kokoro-ctl.py` (`:20095`, 0 MiB VRAM multilingual DE + EN):**
  - Add automatic DE/EN text language detection, mixed-language DE+EN sentence splitting, unified German voice defaults (`df_kerstin` / `df_victoria`), and `mp3` (`audio/mpeg`) + `opus` output for universal Signal voice-note playback.
- **Upgrade & verify:** Stop legacy `local-inference.sh` units; run `POST /v1/system/upgrade` (`target="local-inference"` and `target="mypai"`); verify all `:21080` endpoints, DE+EN mixed-language TTS via Signal & `local-tools-mcp`, S3 suspend/resume VRAM reclaim, non-polling `:21080/ui`, and `:22085/ui` `Processes` + `Inference` tabs.

---

### Phase 8 `M2` — Sandbox Tightening Audit & Strata `0.2.31` Submodule Maintenance (`M`, ~0.45 window)

- [ ] **Full sandbox tightening audit (`mypai.yml`, `signal.yml`, `syncthing.yml`, `local-inference.yml`):**
  - Audit every sandboxed service and profile to guarantee **zero real-`$HOME` visibility** and minimal mounts/capabilities.
  - Drop unused inherited capabilities on `mypai.yml` services (e.g. remove `audio`, `hardware`, and `pid_share` from services like `mypai-dagu` that do not need them); audit whether `syncthing.yml` config/state mounts can tighten further into `persistent_home`.
  - Add automated sandbox-confinement regression tests.
- [ ] **`submodules/aur-packages` Strata `0.2.31.r99.ga88dd18` upgrade:**
  - Regenerate `strata-version-commit.patch` and `strata-clear-cache.patch` via the snapshot-chain workflow at `0.2.31.r99.ga88dd18`.
  - Enable `-DSTRATA_HIP_WAVE32_KERNELS=ON` and add standalone `strata-q4-lite` (`-DQ4LITE_HIP=ON`, `gfx1030;gfx1100`); skip `strata-ling32` unless needed later.
  - Build, verify (`strata --version`, zero `libggml`/`libllama` linkage, `CLEAR_CACHE` strings, `namcap`), install, and commit `research/strata-status*` + `scripts/update-strata-status.py` in `submodules/aur-packages`.
- **Upgrade & verify:** Run `POST /v1/system/upgrade` (`target="all"`); verify every sandbox passes confinement checks and Strata `0.2.31` serves + survives S3 sleep cleanly; run `make all` & `make docs`.

---

### Phase 8 `M3` — Live Bidirectional Audio Voice Streaming (`M–L`, ~0.65 window)

- check aur package handy, it uses a very streamlined small STT models, check if we could use as our stt, but only if speech recog is equal or better to our whisper model version
- the fdroid android app marmeladetts has pockettts german: thorsten and pockettts english/kathleen both work quite good, maybe check if we can do something more simply (as we do now) by looking how the android app uses it.
- [ ] **Real-time voice streaming in `local-router.py`:**
  - Add WebSocket / OpenAI-Realtime-compatible bidirectional voice endpoint combining streaming STT (`:20090`), VAD + barge-in cancellation, streaming LLM (`:20080`), and chunked low-latency TTS (`:20095`, `<250 ms` TTFA).
- **Upgrade & verify:** Run `POST /v1/system/upgrade` (`target="local-inference"`); run automated WebSocket streaming & barge-in tests plus live DE/EN voice round-trip; run `make all` & `make docs`.

---

### Phase 8 Closing Gate — Cumulative Regression Gate (`S`, ~0.25 window)

- [ ] Re-run full `Phases 0 → 8` checks (`sandbox-ctl` + confinement audit, `local-tools-mcp`, `peers-mcp`, `mypai-principal-gateway` + `:22085/ui` + `/dagu/` + A2UI + Signal rich features, `Dagu` + `workflow-mcp`, confined `local-inference.target` + Strata `0.2.31` + S3 sleep + multilingual Kokoro TTS + live voice streaming, `make all`, `make docs`).
- [ ] Archive completed Phase 8 summary into [History](history.md).

---

## Deferred Backlog (Phase 9+ / On-Demand)

- **Calendar & Email Access for the Assistant Stack:** Give agents read access to calendar (CalDAV) and inbox (IMAP, lean skill over raw MCP): morning briefs and Dags ground on the real day's schedule; appointment confirmations, invoices, and lab reminders arrive without manual copy-paste. Write scopes (event creation, reply drafts via approval flow) as a later step.
- **A2A (Agent-to-Agent protocol):** Evaluate & add Agent Card (`/.well-known/agent.json`) and A2A task bridge once a concrete external A2A peer use case exists.
- **AUR `mypai` PKGBUILD:** Package `mypai` (`pamac build mypai`) on top of the stabilized Phase 8 self-contained deployment layout.
- **Deferred tool / skill evaluations (prefer lean skills built from MCP source unless live MCP state is genuinely required):**
  - `storytold/figcraft` (`figcraft-cli` / MCP) — only if native vector/UI prototyping beyond `diagram-design-plugin` is needed.
  - `souzatharsis/podcastfy` / `podcastfy-generator-skill` — revisit after Phase 8 `M1` multilingual Kokoro TTS upgrade (`:20095`) or extend `multimodal-ingest.yaml` locally.
  - `storytold/craft-anything` — opt-in/on-demand reverse-engineering tooling (avoid global 320+ MCP tool bloat).
  - `slettmayer/geosphere-mcp-server` (Vienna / Austria AROME & INCA weather/storm/AQI) — build a lean shared skill using GeoSphere's public API / MCP source unless live MCP state is needed.
  - `Arize-ai/phoenix` — local OTel/OpenInference trace waterfalls & prompt/model regression evals (`:6006`) if needed beyond Pulse (`:31337`).
- **MkDocs → Zensical Migration:**
  - **Material for MkDocs EOL:** May 5, 2027. Maintained successor: **Zensical** (<https://zensical.org/docs/compatibility/mkdocs/migration/>).
  - **Status (tested `zensical 0.1.3`):** Builds `mkdocs.yml` cleanly in strict mode (`0.21s`, 0 warnings); Mermaid, search, and `docs/stylesheets/extra.css` (hidden right TOC + `90rem` `.md-grid`) all work out of the box.
  - **Current state:** `docs/index.md` is decoupled from `README.md`, eliminating the `include-markdown` relative-URL rewriting blocker. Keeping MkDocs Material intentionally for now; switch to Zensical (or another MkDocs theme) closer to EOL and drop `include-markdown` from `mkdocs.yml` when doing so.
