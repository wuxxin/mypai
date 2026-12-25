# NotebookLM Video Overview Prompt

Copy and paste the block below into Google NotebookLM → **Studio → Video Overview → Customize**:

```text
Create a crisp, engaging, step-by-step introductory video explaining **MyPAI** — a private, local-first Personal AI Assistant built on bare-metal Linux.

Audience: Technically curious engineers, builders, and privacy-conscious power users who understand APIs, GPUs, and AI agents, seeing MyPAI for the first time.

Tone: Clear, grounded, confident, and practical — zero marketing fluff, zero sci-fi hype. Speak like a sharp systems architect giving a guided tour of a real, running system.

Structure the video into 6 clear chapters (follow this exact story arc):

1. **The Vision & Problem** (~1 min)
   Why bolt-on cloud assistants break down for personal life: private notes, mail, and calendars shouldn't leak to cloud APIs, and every tiny click or reminder shouldn't wake a huge LLM. Introduce MyPAI's core promise: local-first privacy, deterministic control planes, and optional cloud muscle strictly behind a kernel-enforced firewall.

2. **A Day in the Life — Four Seamless Surfaces** (~1.5 min)
   Walk through how one human talks to MyPAI across Signal (mobile approvals, reactions, voice notes), the Control Plane WebUI (Unified Inbox, Work Board with search/quick-actions/reorder, fullscreen 100dvh Chat with `/` autocomplete, read-only PIM, Sessions & Telemetry), the streaming TTY chat client (`principal-chat`), and GNOME Desktop (symbolic tray icon, QWERTZ hotkeys, media-muting Ctrl+Alt+Space dictation). Highlight the unified slash-command registry (`/help`, `/status`, `/mode`, `/board`, `/ps`, `/steer`, `/run`, `/system`) working identically everywhere.

3. **The Deterministic Control Plane — Principal Gateway** (~1.5 min)
   Explain why the Gateway handles reactions, swipe-replies, slash commands, presence routing (Auto / Desktop / Mobile / DND + meeting quiet presence), and read-only PIM projections in pure Python + PostgreSQL with ZERO LLM calls. Show the unified `DecisionEngine` (hard non-overridable floor keeping HIGH-RISK actions strictly human-approved) and how live steering (`POST /ui/sessions/steer` and `"Steer…"` popovers) stays cleanly separated from strictly read-only live trace modals.

4. **The Kernel-Enforced Local-vs-Cloud Firewall & 4-Server MCP Spine** (~1.5 min)
   Visualize the split: private LifeOS, memory, and PIM files are kernel-unmounted from cloud coding agents and cloud workflow coordinators. Cloud agents can still collaborate by sending concise messages through `peers-mcp` to the local `lifeos-ops` privacy airlock — never reading raw private files. Introduce the 4 service-aligned MCP servers (`principal`, `peers`, `workflow`, `local-tools`) and the monotonic 4-tier role ladder (`limited < peer < coordinator < admin`).

5. **The Local Hardware Engine — dGPU, iGPU & CPU Working in Harmony** (~1.5 min)
   Explain how one bare-metal workstation runs everything smoothly with zero VRAM contention: Strata MoE on the 24 GiB dGPU (strict concurrency=1 + S3 sleep reclaim + NVMe conversation spill), lightweight `tiny`, 1024-dim embeddings, and `f16` KV FIM code completion isolated on the iGPU, and German/English speech-to-text (`sherpa-onnx`) plus text-to-speech (`kokoro-onnx`) running 100% on CPU. Emphasize offloading lightweight LifeOS hooks to `tiny` (cutting stalls from ~18s to under 2s) and SSOT `config/pricing.yml` showing "Estimated API Price" vs. $0.00 actual local spend.

6. **Automating Life & Code — Dagu Workflows & The 20-Phase Story Arc** (~1.5 min)
   Walk through Dagu's 7 queues and 23 DAGs: morning/evening rituals using read-only PIM recaps, least-privilege PIM sync secrets scoped to a single DAG, monthly pricing drift checks that propose diffs without auto-overwriting, and the Work Board's end-to-end card lifecycle (`ideas` -> `plan` -> `build` -> `verify` -> `review` -> `ship`) with 6-class failure recovery. Close with the payoff of the 20-phase build arc: a calm, inspectable, self-hosted assistant where you always stay in charge.

Visual cues: Use clean architecture diagrams showing (a) the 4 user surfaces feeding the Gateway, (b) the wall between Local Private and Cloud Isolated lanes, (c) the dGPU / iGPU / CPU hardware lanes, and (d) the Work Board card pipeline.
```
