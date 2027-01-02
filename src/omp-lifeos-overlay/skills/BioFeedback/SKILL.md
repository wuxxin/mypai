---
metadata:
  short-description: "Unified (Bio)-Feedback check-ins for Mind/Mood (-3..+3 via State.ts) and WellTrack-compatible Body/Pain (0 Pain-Free to 5 Excruciating across 43 canonical body_part IDs)."
name: BioFeedback
version: 1.0.0-overlay
description: Unified Mind/Mood and WellTrack-compatible Body/Pain journaling and on-demand A2UI check-ins (`a2ui/0.8` via `mypai ask`). Tracks localized physical pain on a 0–5 scale (0 Pain-Free distinct from no entry, 1 Mild, 2 Uncomfortable, 3 Severe, 4 Horrible, 5 Excruciating) across 43 canonical front/back `body_part` IDs with a 05:00 day boundary in `$LIFEOS_CWD/USER/STATE/body.jsonl` + `body-current.json` (delegated through Principal Gateway `POST /v1/biofeedback/log` when `MYPAI_GATEWAY_TOKEN` is set), while strictly delegating all Mind/Mood writes to `State.ts` (`log.jsonl` + `current.json`). USE WHEN user mentions pain, headache, neck/back tension, pain-free day, bio-feedback check-in, body check-in, WellTrack export, or asks to open a Mind + Body check-in form. NOT FOR life-goal percentages (use `Telos`) or host telemetry (use `Vitals`).
---

# BioFeedback

Unified Mind/Mood + WellTrack-compatible Body/Pain journaling with zero-friction on-demand A2UI check-ins.

## Invariants

- **Mind/Mood single writer:** NEVER write directly to `$LIFEOS_CWD/USER/STATE/log.jsonl` or `current.json`. Always delegate Mind/Mood ratings (`-3..+3`, zero excluded) to `bun ~/.claude/LIFEOS/TOOLS/State.ts log ...` and reads to `State.ts current --json`.
- **WellTrack Body/Pain storage:** Append-only `$LIFEOS_CWD/USER/STATE/body.jsonl` + derived `$LIFEOS_CWD/USER/STATE/body-current.json` using the `05:00` local day boundary.
- **Explicit Pain-Free vs. No Entry:** Logging `0 Pain-Free` (`--pain-free`, `kind: "pain_free"`) records an explicit positive pain-free state (`pain_free_today: true`), distinct from not having logged yet today (`pain_free_today: null`).
- **Pure-English UI labels, lossless WellTrack schema underneath:**
  - `0 Pain-Free` (WellTrack DE: *Schmerz Frei*)
  - `1 Mild` (*Leicht*)
  - `2 Uncomfortable` (*Unangenehm*)
  - `3 Severe` (*Stark*)
  - `4 Horrible` (*Fürchterlich*)
  - `5 Excruciating` (*Vernichtend*)
- **Privacy:** State files live strictly under `$LIFEOS_CWD/USER/STATE/` (`~/agent-private/lifeos`), never in public repositories or cloud prompts.

## Tool Contract (`~/.claude/LIFEOS/TOOLS/BioFeedback.ts`)

```bash
# Current Body/Pain snapshot (05:00 day boundary + 14-day pain-free summary)
bun ~/.claude/LIFEOS/TOOLS/BioFeedback.ts current [--json]

# Log explicit 0 Pain-Free day/check-in
bun ~/.claude/LIFEOS/TOOLS/BioFeedback.ts log-body --pain-free [--note "feeling loose"] [--source manual]

# Log localized pain across one or more of the 43 canonical body_part IDs
bun ~/.claude/LIFEOS/TOOLS/BioFeedback.ts log-body \
  --part back_neck --level 2 \
  --part back_lower_back_middle --level 3 \
  --note "long desk session" --source manual

# Shorthand entry syntax
bun ~/.claude/LIFEOS/TOOLS/BioFeedback.ts log-body --entry front_head:1 --source manual

# Open compact on-demand A2UI (a2ui/0.8) Mind + Body check-in via mypai ask
bun ~/.claude/LIFEOS/TOOLS/BioFeedback.ts checkin [--source manual|ui|hotkey|morning|evening] [--review morning|evening]

# Inspect the generated A2UI surface offline without posting to Gateway
bun ~/.claude/LIFEOS/TOOLS/BioFeedback.ts checkin --print-surface

# Lossless WellTrack JSON export
bun ~/.claude/LIFEOS/TOOLS/BioFeedback.ts export-welltrack [--output welltrack-export.json]

# List all 43 canonical front/back body_part IDs + English labels
bun ~/.claude/LIFEOS/TOOLS/BioFeedback.ts parts [--json]
```

## Canonical `body_part` Regions (43 Total)

- **Front (23):** `front_head`, `front_face`, `front_neck`, `front_left_shoulder`, `front_right_shoulder`, `front_chest`, `front_upper_abdomen`, `front_lower_abdomen`, `front_pelvis`, `front_left_upper_arm`, `front_right_upper_arm`, `front_left_forearm`, `front_right_forearm`, `front_left_hand`, `front_right_hand`, `front_left_thigh`, `front_right_thigh`, `front_left_knee`, `front_right_knee`, `front_left_shin`, `front_right_shin`, `front_left_foot`, `front_right_foot`.
- **Back (20):** `back_head`, `back_neck`, `back_left_shoulder`, `back_right_shoulder`, `back_upper_back_left`, `back_upper_back_middle`, `back_upper_back_right`, `back_lower_back_left`, `back_lower_back_middle`, `back_lower_back_right`, `back_left_glute`, `back_right_glute`, `back_left_upper_arm`, `back_right_upper_arm`, `back_left_forearm`, `back_right_forearm`, `back_left_thigh`, `back_right_thigh`, `back_left_calf`, `back_right_calf`.

## Conversational Guidance

- When the Principal describes body sensations casually (e.g., "neck is a 2 today", "completely pain-free today"), map to the exact canonical `body_part` ID(s) and `0–5` level and log via `BioFeedback.ts log-body` in one command, replying with a brief one-line confirmation.
- Never guess or invent a pain level or Mind rating the Principal did not state.
- Offer `BioFeedback.ts checkin` whenever a structured one-tap Mind + Body form is easier than typing (or when triggered via `Left Super + Left Shift + Y` / WebUI `#/bio` **Start Check-In**).
