# MyPAI — Milestone 21 Catch-Up / Delta Pack (NotebookLM)

This folder is a dedicated, **zero-secret, zero-personal-data** delta pack designed specifically for the Principal to generate a concise **review & verification video** covering **strictly what changed in Milestone 21** — making it effortless to audit every architectural, security, dev-infra, bug-fix, and UX change against the locked Milestone 21 plan.

> **Looking for the full system introduction for newcomers?** Use the main **[NotebookLM Intro Video Pack (Round 2)](../README.md)** in `docs/notebooklm/`.

---

## What Is Inside

| File | Purpose |
| :--- | :--- |
| **[VIDEO_PROMPT.md](VIDEO_PROMPT.md)** | Ready-to-paste prompt for NotebookLM's **Video Overview → Customize** box (tuned specifically for a Principal delta review) |
| **[01-architecture-and-security-changes.md](01-architecture-and-security-changes.md)** | Delta Source 1: Core Tech upgrade sweep & holds, 6 Role-Bound Gateway Tokens (dropping `X-MyPAI-Peers-Role`), single role-gated `mypai` MCP, `/pulse/*` & `/dagu/*` single-origin proxies, ephemeral `sandbox-ctl run --secret` privileged workers, formal Session Lifecycle + Stall Watchdog + `session:agy-ops`, and 2-year ISO-week rollups |
| **[02-dev-infra-and-bug-fixes.md](02-dev-infra-and-bug-fixes.md)** | Delta Source 2: Gateway-owned `daemon.sock` mesh, `local-router` 504/499/FIM fast-shed + Zed `"subtle"`, `review-judge` token budget & schema relax, unified turn timeouts & graceful shutdown, LifeOS reconciliation (`OpenLoops`, `WorkRedact`, `hillclimb-local`, `TranscriptSource`, direct `Inference.ts`, `claude-shim` retirement), harness parity & cost profiler, and the legacy deletion sweep |
| **[03-user-and-ux-changes.md](03-user-and-ux-changes.md)** | Delta Source 3: Zero-top-chrome Whole-WebUI 50/50 consolidation, GNOME 51 Quake Dropdown + non-PII top-bar LED extension + left-hand German QWERTZ shortcuts, Signal companion upgrades (`✓✓` receipts, all-message reactions, `1,2,4` multi-select, `xxx` purge-stop, parity commands), `ConversationStarter` + Friction Capture, and retired legacy UIs |

---

## Step-by-Step Instructions

1. Open [Google NotebookLM](https://notebooklm.google.com/) and create a **new notebook** titled `MyPAI — Milestone 21 Catch-Up`.
2. Upload **only** these three curated delta source files from `docs/notebooklm/milestone21-catchup/`:

   - `01-architecture-and-security-changes.md`
   - `02-dev-infra-and-bug-fixes.md`
   - `03-user-and-ux-changes.md`

3. Open the **Studio** panel, select **Video Overview**, and click **Customize**.
4. Copy the entire prompt block from **[VIDEO_PROMPT.md](VIDEO_PROMPT.md)** and paste it into the customization box.
5. Generate and watch as a rapid end-to-end verification walkthrough of Milestone 21.

---

## Privacy & Hygiene Guarantee

Every file in `docs/notebooklm/milestone21-catchup/` is public-safe narrative documentation:

- Zero credentials, live token values, KeePassXC entries, API keys, or UUIDs.
- Zero personal emails, calendars, contacts, private journal notes, or host usernames/phone numbers.
- Scoped strictly to Milestone 21 deltas (no generic background filler).
