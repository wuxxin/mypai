---
metadata:
  short-description: "Log mood and state shorthand such as M+2 or e+2 cf+1, workouts, walks, and affirmations. Use Telos for life-gap scores and Vitals for host performance."
name: StateLog
evals:
  suites: [state-shorthand]
version: 1.3.0-overlay
description: State journaling from shorthand like M+2, H-1, CF+3 (signed rating scale -3..+3 with zero refused across all rated dims: mood-tracking protocol E energy, MT motivation, UR inner calm, TP temperament, AN fearlessness, FK focus, M gluecklichkeit, AU outlook, SE self-worth, ST stability, SZ social drive, PR productivity, SC sleep quality; core dims H overall, R relationships, F financial, C creativity, CF creative freedom; freshness resets W workout, K walk, A affirmation). USE WHEN a message is only dimension shorthand (M+2, mt-2, e+1 cf+3, W, K, A), log my state, log my mood, state check-in, how am I tracking, morning review, evening review, ask me my mood questions, just worked out, went for a walk, did my affirmations. NOT FOR life-goal percentages (use `Telos`), health imports, host stats (Vitals).
---

# StateLog

**Contents:** Ideal State · Intent Routing · The grammar · Data & Config · Tool contract · Gotchas · Examples

Two keystrokes to a durable journal entry. The user sends `M+2` on any channel; it lands timestamped in the state log and the statusline reflects it. The point is zero-friction capture of mood and state so correlations (mood vs sleep vs workouts) become computable later.

## Ideal State

- Every entry the user states lands in the log in one tool call and gets one short acknowledgment, with no follow-up questions or analysis.
- Ratings come only from the user's own words; inferred events reset freshness counters and never write a rating.
- A status read shows each dimension's latest value and age, and names what is stale or never logged in one line.
- The journal stays the user's: it lives under `LIFEOS/USER/STATE/` and never enters this skill or any public artifact.

## Intent Routing

| Intent | Trigger | File |
|--------|---------|------|
| **Log** | A shorthand entry, "log my state/mood", "just worked out", "went for a walk" | `Intents/Log.md` |
| **Morning Review** | "morgen-review", "wie war der schlaf", "mach das morgen-Review", start before the first work block | `Intents/MorningReview.md` |
| **Evening Review** | "evening review", "ask me my mood questions", "mach das Abendreview" | `Intents/EveningReview.md` |
| **Status** | "current state", "state check-in", "how am I tracking" | `Intents/Status.md` |

| File | Read when |
|------|-----------|
| `Setup.md` | first-time setup, or `Config.md` is missing |
| `EvalState.md` | checking the `state-shorthand` eval suite's latest scores (machine-owned, never hand-edited) |

## The grammar

`<Letter><Value>` plus optional note (`M-2 slept badly`, `mt-2 schiebe alles auf`). Bare `W` resets that freshness counter. A walk is `K` alongside another entry (`K M+2`) or "went for a walk"; a message that is only `k` or `K` is a stray launch keystroke and is never logged. One signed scale (−3 −2 −1 +1 +2 +3, **zero refused**), one direction — higher is better on every rated dimension; nothing is inverted.

Core dimensions and freshness counters:

| Letter | Dimension | Kind |
|--------|-----------|------|
| H | overall | rating (−3..+3) |
| R | relationships | rating (−3..+3) |
| F | financial | rating (−3..+3) |
| C | overall creativity | rating (−3..+3) |
| CF | creative freedom | rating (−3..+3) |
| W | workout | freshness (days-since) |
| K | walk | freshness (days-since) |
| A | affirmation | freshness (days-since) |

Signed mood-tracking rating (−3 −2 −1 +1 +2 +3, **zero refused** — a directed choice, never a midpoint): the principal's protocol, questions and anchor descriptions live in `LIFEOS/USER/CUSTOMIZATIONS/SKILLS/Interview/MoodProtocol.md` (`LIFEOS/USER/KNOWLEDGE/mood_tracking.md` is a pointer). Mild ±1 · moderate ±2 · extreme ±3.

| Letter | Dimension (protocol #) |
|--------|------------------------|
| E | energy (1) |
| MT | motivation (2) |
| UR | inner calm — "innere Unruhe" rated from the good end (3) |
| TP | temperament — gelassen side (4) |
| AN | fearlessness — "Angstfreiheit" (5) |
| FK | focus (6) |
| M | gluecklichkeit (7) |
| AU | outlook (8) |
| SE | self-worth (9) |
| ST | stability (10) |
| SZ | social drive (11) |
| PR | productivity (12) |
| SC | sleep quality (13) |

Every rated dimension uses this single signed scale (higher = better), so statusline colors, GUI ramps, and freshness tiers map from `current.json`'s mirrored per-dimension `scales`; a zero answer is refused by the parser — re-ask that one question, never record 0.

## Data & Config

What each dimension means to the user, where the creativity pair's framing comes from, the affirmation practice file, and the workout signal source: `<configRoot>/LIFEOS/USER/CUSTOMIZATIONS/SKILLS/StateLog/Config.md` (configRoot is `$CLAUDE_CONFIG_DIR` when set, else `~/.claude`). First-time setup is in [Setup.md](Setup.md). Read it when discussing the creativity pair, logging an `A`, or deciding whether an event counts as a workout signal. Logging itself works without it; when Config.md is missing, say so once, point the user at `Setup.md`, skip the signal resets, and still log the entry. The letters and signed scale are the tool's defaults in `State.ts`; Config.md only records what they mean to the user.

## Tool contract

The deterministic engine is `~/.claude/LIFEOS/TOOLS/State.ts` (cross-consumer: statusline, interview, this skill):

```bash
bun ~/.claude/LIFEOS/TOOLS/State.ts log "M+2"               # rate gluecklichkeit +2 (signed -3..+3)
bun ~/.claude/LIFEOS/TOOLS/State.ts log "MT-2 schiebe auf"  # signed rating + note
bun ~/.claude/LIFEOS/TOOLS/State.ts log "SC-2 slept badly"  # sleep quality + note
bun ~/.claude/LIFEOS/TOOLS/State.ts log "W"                 # freshness reset
bun ~/.claude/LIFEOS/TOOLS/State.ts log "H+2" --source interview
bun ~/.claude/LIFEOS/TOOLS/State.ts reset W                 # signal-driven reset
bun ~/.claude/LIFEOS/TOOLS/State.ts current [--json]        # snapshot with freshness tiers
bun ~/.claude/LIFEOS/TOOLS/State.ts statusline              # compact segment
bun ~/.claude/LIFEOS/TOOLS/State.ts mood-md                 # the principal's mood-tracker table, generated from the journal
bun ~/.claude/LIFEOS/TOOLS/State.ts rebuild                 # re-derive current.json from log
```

Data: `LIFEOS/USER/STATE/log.jsonl` (append-only) + `current.json` (derived). The statusline reads `current.json` directly with jq — never spawn the tool from render paths.

## Gotchas

- A bare rating letter with no digit (`M`) is an error, not a default — only W/K/A accept bare-letter resets.
- Signed dimensions refuse `0` by design (the protocol forces a directed choice): the tool errors with the scale in its message; re-ask that one question, never clamp and never record 0.
- Multi-entry messages carry signed tokens too (`mt-2 fk+1 schlechter Tag` = two entries sharing the note). Note words are safe: only letter+digit/letter+±digit tokens parse as entries, so "so produktiv" stays a note.
- Bare `A` = "did today's affirmation reps". Config.md names the practice file (`Affirmation practice file`); `State.ts` keeps the `Streak:` line in that file itself (a view of the log: consecutive local days with an `A` entry), on every `A` log and on `rebuild`, so the Pulse check-in path is covered too. Never edit the streak by hand. With no practice file configured, log the `A` and touch nothing else.
- `--source` records where an entry came from, for later correlation: `manual` (default), `interview`, `signal`. `reset W|K` stamps `signal` itself, so an entry inferred from an event ("just worked out") goes through `reset` (Intents/Log.md), never through `log` with a hand-passed source.
- Freshness is per-dimension, three tiers (fresh/aging/stale) with windows declared in `State.ts` `DIMENSIONS`: mood and energy decay in hours, relationships and financial in days. `State.ts current` computes each tier; a stale dimension is the prompt to log, not an error.
- Entries are case-insensitive, and a message may carry several at once (`e+2 cf+1` = energy +2, creative freedom +1). A message that is nothing but shorthand routes here silently.
- Don't route goal-percentage talk here: "health 68%" is a life-goal gap score, not a journal entry.

## Examples

```
User: "e+2 cf+1"
→ Log intent
→ Energy +2 and creative freedom +1 are in the log; the reply is one acknowledgment line

User: "just worked out"
→ Log intent
→ The workout counter resets with source signal, and no rating is written

User: "how am I tracking"
→ Status intent
→ A snapshot of each dimension's value and age, closing on one line that names what is stale
```
