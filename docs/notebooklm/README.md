# MyPAI — Google NotebookLM Intro Video Pack (Milestone 23)

This folder contains a curated, **zero-secret, zero-personal-data** source pack and ready-to-paste **Video Overview prompt** so Google NotebookLM can generate a crisp, accurate introductory video explaining **MyPAI** as of **Milestone 23** — spotlighting its holistic architecture and three core USPs:

1. **Natural yet structured Principal ↔ Agent communication anywhere:** Unified OKLCH Half/Full WebUI (`<logo> Chat · Board · PIM · Sessions · Host`, `F1–F5`), GNOME Shell 51 Console (`Super+Shift+<`), smooth click-through `Bauchbinde` lower-third banners, Zero-Wait Signal Companion, 6-channel `AudioIntentRouter`, 20 unified slash commands, and the single `bin/mypai` control-plane CLI.
2. **Local-first sovereignty by design:** Lightweight `systemd --user` mount-namespace confinement, a cryptographic 8-token local-vs-cloud split (`token:admin-cloud`, `token:peer-cloud`, `token:limited`), Gateway as the sole PIM secret vault (pure-Python reversible IMAP/CalDAV/CardDAV, 11 local `pim_*` MCP tools out of 47 total), path-symmetric Private Tier storage (`~/agent-private/{lifeos,pim,workboard}`), settle/batch personal signal ingestion (`src/mypai/ingest/` + `LOCAL_ADDITIONS.local.md`), and self-contained local inference (dGPU Strata MoE, iGPU `tiny`/`embedding`, passive CPU `local-stt`/`local-tts`, with `local-fim` paused for iGPU audio headroom).
3. **Automated Judge & Principal Decision Automation:** Constrained-decoding `DecisionEngine` (`llguidance` + `workflow_human_gate`), Auto-Decision Work Board (Verify-Still-Applicable, Verify-Before-Merge, 4-tab Lifecycle Header, `WorkRedact`), Unified Live Visibility (`mypai-gateway` first-class Roster entity, `GatewayLlmRunner`, RAM-only `LiveCallRegistry`, Dagu live-view parity across 27 DAGs & 7 queues), and 4-layer automated GUI/Console/GNOME E2E (`make e2e`).

---

## What Is Inside

| File | Purpose |
| :--- | :--- |
| **[VIDEO_PROMPT.md](VIDEO_PROMPT.md)** | Ready-to-paste prompt for NotebookLM's **Video Overview → Customize** box |
| **[01-mypai-vision-and-daily-experience.md](01-mypai-vision-and-daily-experience.md)** | Narrative Source 1: Why MyPAI exists, the unified OKLCH Half/Full WebUI & GNOME Shell 51 Console (5 views, `F1–F5`, `Bauchbinde`, MPRIS+, 7 locked QWERTZ hotkeys), Zero-Wait Signal Companion, 6-channel `AudioIntentRouter`, 20 slash commands, single `bin/mypai` CLI, and Bio-Feedback + PIM rituals |
| **[02-architecture-local-vs-cloud-and-security.md](02-architecture-local-vs-cloud-and-security.md)** | Narrative Source 2: Lightweight `systemd --user` architecture, cryptographic 8-token local-vs-cloud split, central middleware policy table, unified 47-tool role-gated `mypai` MCP, Gateway as sole PIM secret vault, path-symmetric Private Tier & `hotrun-omp-real-home`, 4 host-brokered ephemeral privileged profiles, and single-origin UI-cookie proxies |
| **[03-local-inference-workflows-and-story-arc.md](03-local-inference-workflows-and-story-arc.md)** | Narrative Source 3: Self-contained local inference (`local-router`, Strata `v0.2.48` + `llguidance`, iGPU `tiny`/`embedding`, `local-fim` paused for audio headroom, CPU `local-stt`/`local-tts`), settle/batch personal signal ingestion (`src/mypai/ingest/` + `LOCAL_ADDITIONS.local.md`), `DecisionEngine` + Auto-Decision Work Board, Unified Live Visibility, Dagu 27-DAG / 7-queue automation, 4-layer E2E (`make e2e`), and the 23-Milestone story arc |

---

## Step-by-Step Instructions

1. Open [Google NotebookLM](https://notebooklm.google.com/) and create a **new notebook** titled `MyPAI — Intro Video (Milestone 23)`.
2. Upload **only** these three curated source files from `docs/notebooklm/`:

   - `01-mypai-vision-and-daily-experience.md`
   - `02-architecture-local-vs-cloud-and-security.md`
   - `03-local-inference-workflows-and-story-arc.md`

3. Open the **Studio** panel, select **Video Overview**, and click **Customize** (pencil/settings icon).
4. Copy the entire prompt block from **[VIDEO_PROMPT.md](VIDEO_PROMPT.md)** and paste it into the customization prompt box.
5. Choose a clean technical visual style (modern dark technical slides, architectural whiteboard, or minimalist engineering diagrams work best) and generate.
6. Optional: Reuse the same three sources in **Audio Overview** for a companion podcast walkthrough.

---

## Privacy & Hygiene Guarantee

Every file in `docs/notebooklm/` is written as standalone public-safe narrative documentation:

- Zero credentials, live tokens, KeePassXC entries, API keys, or UUIDs.
- Zero personal emails, calendars, contacts, private journal/mood notes, or host usernames/phone numbers.
- Grounded strictly in MyPAI's live Milestone 23 architecture (zero legacy shims or superseded milestone figures).
