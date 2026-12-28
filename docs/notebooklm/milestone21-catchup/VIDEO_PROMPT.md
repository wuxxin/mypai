# NotebookLM Video Overview Prompt — Milestone 21 Catch-Up

Copy and paste the block below into Google NotebookLM → **Studio → Video Overview → Customize**:

```text
Create a crisp, high-signal **Milestone 21 Catch-Up & Verification Review** video for the owner/architect of **MyPAI**.

Audience: The Principal who already knows MyPAI's pre-Milestone-21 architecture inside out and wants a fast, concrete delta briefing covering **strictly what changed in Milestone 21** — so they can quickly verify every upgrade, security cutover, bug fix, deletion, and UX shift matches what was planned.

Tone: Direct, structured, zero introductory fluff, zero explaining basic concepts MyPAI already had before Milestone 21. Use crisp "Before -> After" comparisons and concrete component names throughout.

Structure the video into 5 tight chapters (~6–7 minutes total):

1. **Core Tech Sweep & Security Architecture Cutover** (~1.5 min)
   Summarize the Milestone 21 core upgrades and deliberate holds (`omp v19.8.15` with `steeringTarget: steer`, `Dagu v2.32.1` held before `v3.0`, `Strata v0.2.44` with regenerated S3 `CLEAR_CACHE` patch, `signal-cli master` + `libsignal-client 0.109.2` held before `0.110.0` PQ ABI break, `Vite 8.4.6` Rolldown, `LifeOS/Pulse v10.0.311.1`). Then highlight the Pillar 3 security overhaul: deleting shared `PRINCIPAL_GATEWAY_TOKEN` and spoofable `X-MyPAI-Peers-Role` in favor of 6 cryptographically role-bound tokens, collapsing the 4-server MCP spine into one role-gated `bin/mypai-mcp`, putting `/pulse/*` and `/dagu/*` behind UI-cookie-only single-origin proxies, and adding host-brokered ephemeral privileged workers (`sandbox-ctl run --secret`) so persistent workers never hold high-privilege secrets.

2. **Control Plane, Sessions & Long-Horizon Telemetry** (~1 min)
   Cover the formal Session Lifecycle (`standby|idle|waiting|running|stalled|aborted|finished`) and Two-Stage Stall Watchdog (zero-LLM Stage 1 probe -> Stage 2 `[Live View] [Steer] [Abort]` alert), the new warm non-private `session:agy-ops` runner plus automatic caller-isolation resets on ops sessions, Gateway-owned `daemon.sock` peer mesh, and 2-year (`104`-week) ISO-week (`Mo–So`) rollups in both `mypai-gateway` and `local-router`.

3. **Live Bug Fixes, LifeOS Reconciliation & Legacy Deletion Sweep** (~1.5 min)
   Walk rapidly through every concrete bug fixed and legacy layer deleted: `local-router` `504`/`499`/FIM fast-shed (`429`) + Zed `"subtle"` + `/v1/usage/{requests,audit}` service filters eliminating thousands of FIM `500`s; `review-judge` bumped to `>= 8192` tokens with relaxed JSON schema; unified turn timeouts and clean graceful shutdown ending `stop-sigterm` kills; LifeOS reconciliation (`OpenLoops`, `WorkRedact`, bounded local `hillclimb-local` DAG, `TranscriptSource` adapter, direct `local-router` `Inference.ts`, retiring `bin/claude-shim`); harness parity + repeatable cost profiler (`bench_pipeline_cost.py`); and the full deletion tally (9 legacy Svelte components, `mypai-attention`, `principal-chat`, 4 old MCP binaries, shared token & header trust).

4. **Whole-WebUI 50/50 Consolidation & GNOME 51 Quake Dropdown** (~1.5 min)
   Show the Before -> After UX leap: deleting `HeaderBar.svelte` and `~140–170px` of top chrome in favor of one `~28–30px` fused bottom dock across every screen (`#/chat`, `#/board` pipeline + 5-tab Inspector, unified `#/pim` + `#/bio` 50/50, `#/sessions` docked Live View + inline Steer + 2-year SVG charts, and Right-50% `Host & Presence` with all 7 live signals + inline MPRIS controls). Highlight the `<30ms` preloaded GNOME 51 Quake Dropdown (`mypai-dropdown` + non-PII top-bar LED extension `mypai-dropdown@mypai`) and the locked left-hand German QWERTZ shortcut map (`Super+Shift+{Y,A,D,W,S,X,E,C}`, `Ctrl+Alt+Space`).

5. **Signal Companion Parity, Starters & Verification Checklist** (~1 min)
   Recap the Signal upgrades (`✓✓` read receipts auto-cancelling unread timers, all-message reactions `👍`/`👎`/`🔍`/`⏸️`/`⏭️`/`❓`/`📌`/`👀`, deterministic `0`-LLM `1,2,4 <note>` multi-select, Priority-0 `xxx` instant queue-purge stop, and the 6 parity slash commands `/update`, `/approve`, `/askme`, `/wish`, `/bio`, `/friction`), plus `POST /v1/chat/starters` (`2h` surface continuity) and opt-in Friction Capture (`default: off`). Close with a crisp 5-point verification checklist for the Principal.

Visual cues: Use sharp "Before -> After" split cards, architecture delta diagrams (4 MCPs -> 1 role-gated MCP; shared token -> 6 role-bound tokens; 11-column Board -> 50/50 Pipeline + Inspector), and clean checklist visuals.
```
