# MyPAI — Google NotebookLM Intro Video Pack (Round 2)

This folder contains a curated, **zero-secret, zero-personal-data** source pack and ready-to-paste **Video Overview prompt** so Google NotebookLM can generate a crisp, accurate introductory video explaining **MyPAI** as of **Milestone 21** — spotlighting its three defining pillars:

1. **Unified Chat & Attention:** Zero-top-chrome 50/50 WebUI, `<30ms` GNOME 51 Quake Dropdown, and zero-clutter Signal Companion (`✓✓` receipts, actionable reactions, `1,2,4` multi-select, Priority-0 `xxx` purge-stop).
2. **Local-First Modern Hybrid Stack:** Dedicated dGPU Strata MoE + isolated iGPU `tiny`/`embedding`/`fim` + passive CPU voice (`sherpa-onnx`/`kokoro-onnx`), seamlessly paired with isolated cloud frontier agents.
3. **Lightweight `systemd --user` Architecture:** All project files stay normal user-owned files for effortless human + agent co-editing (zero Docker/UID friction), while tokens, KeePassXC secrets, and real `$HOME` data stay strictly protected via mount-namespace confinement, 6 cryptographically role-bound tokens, a single role-gated `mypai` MCP, and host-brokered ephemeral privileged workers.

> **Looking for just the Milestone 21 delta?** Use the companion **[Milestone 21 Catch-Up Pack](milestone21-catchup/README.md)** (`docs/notebooklm/milestone21-catchup/`) to generate a concise review video covering strictly what changed in Milestone 21.

---

## What Is Inside

| File | Purpose |
| :--- | :--- |
| **[VIDEO_PROMPT.md](VIDEO_PROMPT.md)** | Ready-to-paste prompt for NotebookLM's **Video Overview → Customize** box |
| **[01-mypai-vision-and-daily-experience.md](01-mypai-vision-and-daily-experience.md)** | Narrative Source 1: Why MyPAI exists, the 3 consolidated daily surfaces (50/50 WebUI, GNOME 51 Quake Dropdown, Signal Companion), QWERTZ keyboard ergonomics, unified slash commands, voice/dictation, and PIM + Bio-Feedback rituals |
| **[02-architecture-local-vs-cloud-and-security.md](02-architecture-local-vs-cloud-and-security.md)** | Narrative Source 2: Lightweight `systemd --user` user-owned architecture vs. Docker friction, 6 cryptographically role-bound tokens, single role-gated `mypai` MCP, host-brokered ephemeral privileged workers, single-origin proxies, formal session lifecycle + Stall Watchdog, and kernel-enforced privacy firewall |
| **[03-local-inference-workflows-and-story-arc.md](03-local-inference-workflows-and-story-arc.md)** | Narrative Source 3: Local-first hybrid dGPU/iGPU/CPU inference stack (`Strata`, `llama.cpp`, `sherpa-onnx`, `kokoro-onnx`), 2-year ISO-week rollups, SSOT pricing, Dagu 7-queue automation + `hillclimb-local`, and the 21-Milestone evolution arc |

---

## Step-by-Step Instructions

1. Open [Google NotebookLM](https://notebooklm.google.com/) and create a **new notebook** titled `MyPAI — Intro Video (Round 2)`.
2. Upload **only** these three curated source files from `docs/notebooklm/`:

   - `01-mypai-vision-and-daily-experience.md`
   - `02-architecture-local-vs-cloud-and-security.md`
   - `03-local-inference-workflows-and-story-arc.md`

3. Open the **Studio** panel, select **Video Overview**, and click **Customize** (pencil/settings icon).
4. Copy the entire prompt block from **[VIDEO_PROMPT.md](VIDEO_PROMPT.md)** and paste it into the customization prompt box.
5. Choose a clean technical visual style (modern dark technical slides / architectural whiteboard / minimalist engineering diagrams work best) and generate.
6. Optional: Reuse the same three sources in **Audio Overview** for a companion podcast walkthrough.

---

## Privacy & Hygiene Guarantee

Every file in `docs/notebooklm/` is written as standalone public-safe narrative documentation:

- Zero credentials, live tokens, KeePassXC entries, API keys, or UUIDs.
- Zero personal emails, calendars, contacts, private journal/mood notes, or host usernames/phone numbers.
- Grounded strictly in MyPAI's live Milestone 21 architecture.
