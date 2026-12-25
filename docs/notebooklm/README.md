# MyPAI — Google NotebookLM Intro Video Pack

This folder contains a curated, **zero-secret, zero-personal-data** source pack and ready-to-paste **Video Overview prompt** so Google NotebookLM can generate a compelling, accurate, step-by-step introductory video explaining **MyPAI** — its vision, daily experience, local-vs-cloud security firewall, local GPU/iGPU/CPU inference stack, workflows, and architecture story arc.

---

## What Is Inside

| File | Purpose |
| :--- | :--- |
| **[VIDEO_PROMPT.md](VIDEO_PROMPT.md)** | Ready-to-paste prompt for NotebookLM's **Video Overview → Customize** box |
| **[01-mypai-vision-and-daily-experience.md](01-mypai-vision-and-daily-experience.md)** | Narrative Source 1: Why MyPAI exists, the four daily surfaces, unified slash commands, voice/dictation, PIM rituals, and Work Board |
| **[02-architecture-local-vs-cloud-and-security.md](02-architecture-local-vs-cloud-and-security.md)** | Narrative Source 2: Principal Gateway, deterministic zero-LLM fast paths, `DecisionEngine`, kernel-enforced privacy firewall, 4-server MCP spine, and steering vs. read-only traces |
| **[03-local-inference-workflows-and-story-arc.md](03-local-inference-workflows-and-story-arc.md)** | Narrative Source 3: Single-slot dGPU + iGPU + CPU hardware architecture, voice pipeline, Dagu 7-queue / 23-DAG automation, SSOT pricing, and the 20-phase evolution story arc |

---

## Step-by-Step Instructions

1. Open [Google NotebookLM](https://notebooklm.google.com/) and create a **new notebook** titled `MyPAI — Intro Video`.
2. Upload **only** these three curated source files from `docs/notebooklm/`:

   - `01-mypai-vision-and-daily-experience.md`
   - `02-architecture-local-vs-cloud-and-security.md`
   - `03-local-inference-workflows-and-story-arc.md`

3. Open the **Studio** panel, select **Video Overview**, and click **Customize** (pencil/settings icon).
4. Copy the entire prompt block from **[VIDEO_PROMPT.md](VIDEO_PROMPT.md)** and paste it into the customization prompt box.
5. Choose your preferred visual style (clean technical diagram / whiteboard / modern minimalist slides work best) and generate.
6. Optional: Reuse the same three sources in **Audio Overview** for a companion podcast walkthrough.

---

## Privacy & Hygiene Guarantee

Every file in `docs/notebooklm/` is written as standalone public-safe narrative documentation:

- Zero credentials, tokens, KeePassXC paths, API keys, or UUIDs.
- Zero personal emails, calendars, contacts, mood/journal entries, or host usernames.
- Grounded strictly in MyPAI's settled post-Phase-20 architecture.
