# NotebookLM Video Overview Prompt (Round 2)

Copy and paste the block below into Google NotebookLM → **Studio → Video Overview → Customize**:

```text
Create a crisp, engaging, step-by-step introductory video explaining **MyPAI** — a private, local-first Personal AI Assistant built on bare-metal Linux.

Audience: Technically curious engineers, builders, and privacy-conscious power users who understand APIs, Linux, GPUs, and AI agents, seeing MyPAI for the first time.

Tone: Clear, grounded, confident, and practical — zero marketing fluff, zero sci-fi hype. Speak like a sharp systems architect giving a guided tour of a real, running daily system.

Spotlight MyPAI's three signature design pillars throughout the video:
1. **Unified Chat & Attention:** Zero-top-chrome 50/50 WebUI across every view, a `<30ms` GNOME 51 Quake Dropdown WebView, and a zero-clutter Signal Companion (`✓✓` read receipts, all-message reactions, `1,2,4` multi-select swipe-replies, Priority-0 `xxx` purge-stop).
2. **Local-First Modern Hybrid Stack:** Dedicated dGPU Strata MoE + isolated iGPU tiny/embedding/FIM + passive CPU voice (`sherpa-onnx` / `kokoro-onnx`) seamlessly paired with isolated cloud frontier agents when heavy coding power helps.
3. **Lightweight `systemd --user` Architecture:** All workspace files stay normal user-owned files for effortless human + agent co-editing (zero Docker/UID friction), while real `$HOME` files, KeePassXC secrets, and credentials stay strictly protected via mount-namespace confinement, 6 cryptographically role-bound tokens, one role-gated `mypai` MCP, and host-brokered ephemeral privileged workers.

Structure the video into 6 clear chapters (follow this exact story arc):

1. **The Vision & Three Core Pillars** (~1 min)
   Why bolt-on cloud assistants break down for personal life: private mail, calendars, and notes shouldn't leak to cloud APIs, and trivial clicks shouldn't wake a huge LLM. Introduce MyPAI's promise: deterministic control planes first, local-first hybrid inference second, and real Linux kernel boundaries everywhere — without container/UID friction.

2. **Unified Chat, GNOME 51 Quake Dropdown & Whole-WebUI 50/50** (~1.5 min)
   Walk through the consolidated daily experience: one keyboard-first Unified Chat rendered identically in the full browser and a preloaded `<30ms` full-width GNOME 51 Quake Dropdown (`Super+Shift+Y`, left-hand German QWERTZ shortcuts, non-PII top-bar LED/badge). Show how zero-top-chrome 50/50 layout extends across every view: Unified Chat (asymmetric bubbles, auto-collapsing `Tools (4) | Thinking`, fused Command Deck), Work Board (vertical pipeline queue + live 5-tab Inspector), Unified PIM & Bio-Feedback (Mail/Agenda left, 14-day Mind/Body right), Sessions & Telemetry (live view + optional inline Steer + 2-year ISO-week charts), and the Right-50% Host & Presence panel.

3. **Zero-Clutter Signal Companion & Deterministic Control Plane** (~1.5 min)
   Show how mobile stays effortless without waking an LLM: `✓✓` read receipts automatically cancelling unread escalation timers, zero-typing `/approve` and `/askme` steppers with `✅` reaction-acks, deterministic `1,2,4 <note>` multi-select swipe-replies, all-message reactions (`📌` save to ideas, `❓` elaborate, `👀` silent mark-read), Priority-0 `xxx` instant queue-purge emergency stop, and `ConversationStarter` continuity across surfaces. Tie it to the Gateway's `DecisionEngine` hard non-overridable floor keeping HIGH-RISK actions strictly human-approved.

4. **Lightweight `systemd --user` Security, 6 Role-Bound Tokens & Ephemeral Workers** (~1.5 min)
   Explain why MyPAI skips Docker: keeping repo and data files user-owned makes human + agent co-editing seamless, while `sandbox-ctl` v2 mount namespaces hide real `$HOME` and private LifeOS directories from cloud agents. Walk through the Milestone 21 security plane: 6 cryptographically role-bound tokens (zero spoofable role headers), one unified role-gated `mypai` MCP server, single-origin cookie-only `/pulse/*` and `/dagu/*` proxies, formal Session Lifecycle + Two-Stage Stall Watchdog, and host-brokered ephemeral privileged workers (`sandbox-ctl run --secret`) that inject high-privilege secrets into transient systemd units in RAM only and erase them on exit.

5. **The Local-First Hybrid Stack — dGPU, iGPU, CPU & Isolated Cloud Muscle** (~1.5 min)
   Visualize the three zero-contention hardware lanes behind `local-router`: Strata MoE (`v0.2.44`) on the 24 GiB dGPU (concurrency=1, NVMe conversation spill, S3 sleep reclaim), isolated iGPU `tiny` + `embedding` + `fim` (`Vulkan0`, offloading LifeOS hooks from ~18s to <2s and fast-shedding saturated IDE bursts), and 100% CPU bilingual `sherpa-onnx` STT + `kokoro-onnx` TTS powering media-muting desktop dictation and voice notes — paired cleanly with isolated cloud coding agents (`session:agy-ops`) that collaborate with private local `session:lifeos-ops` strictly via message-passing airlock. Highlight 2-year ISO-week rollups and `$0.00` actual local spend vs. Estimated API Price.

6. **Automating Life & Code — Dagu Workflows & The 21-Milestone Story Arc** (~1 min)
   Highlight Dagu `v2.32.1`'s 7 queues across strictly 2 persistent worker classes (`local` private vs. `cloud` isolated — never needing privileged daemons thanks to ephemeral workers), daily PIM/Morning/Evening rituals, Work Board end-to-end pipelines (`ideas` -> `plan` -> `build` -> `verify` -> `review` -> `ship`), and bounded local `hillclimb-local` optimization. Close on the payoff of 21 disciplined Milestones: a calm, fast, user-owned personal AI where you always stay in control.

Visual cues: Use clean architecture diagrams showing (a) the 3 daily surfaces (GNOME Quake Dropdown, 50/50 WebUI, Signal Companion) feeding one Gateway timeline, (b) the `systemd --user` mount-namespace firewall + 6 role-bound tokens + ephemeral privileged worker lifecycle, (c) the dGPU / iGPU / CPU hardware lanes + isolated cloud lane, and (d) the Work Board card pipeline.
```
