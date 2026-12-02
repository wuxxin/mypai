---
metadata:
  short-description: "Log mood and state shorthand such as M4 or e4 cf3, workouts, walks, and affirmations. Use Telos for life-gap scores and Vitals for Mac performance."
name: StateLog
evals:
  suites: [state-shorthand]
version: 1.3.0
description: State journaling from shorthand like M4, H2, CF5 (classic dims 1-5: H overall, S sleep, R relationships, F financial, C creativity, CF creative freedom; signed mood-tracking dims -3..+3 with zero refused: E energy, MT motivation, UR inner calm, TP temperament, AN fearlessness, FK focus, M gluecklichkeit, AU outlook, SE self-worth, ST stability, SZ social drive, PR productivity; freshness resets W workout, K walk, A affirmation). USE WHEN a message is only dimension shorthand (M4, mt-2, e+1 cf3, W, K, A), log my state, log my mood, state check-in, how am I tracking, evening review, ask me my mood questions, just worked out, went for a walk, did my affirmations. NOT FOR life-goal percentages (use `Telos`), health imports, macOS stats (Vitals).
---

# StateLog

**Contents:** Ideal State · Intent Routing · The grammar · Data & Config · Tool contract · Gotchas · Examples

Two keystrokes to a durable journal entry. The user sends `M2` on any channel; it lands timestamped in the state log and the statusline reflects it. The point is zero-friction capture of mood and state so correlations (mood vs sleep vs workouts) become computable later.

## Ideal State

- Every entry the user states lands in the log in one tool call and gets one short acknowledgment, with no follow-up questions or analysis.
- Ratings come only from the user's own words; inferred events reset freshness counters and never write a rating.
- A status read shows each dimension's latest value and age, and names what is stale or never logged in one line.
- The journal stays the user's: it lives under `LIFEOS/USER/STATE/` and never enters this skill or any public artifact.

## Intent Routing

| Intent | Trigger | File |
|--------|---------|------|
| **Log** | A shorthand entry, "log my state/mood", "just worked out", "went for a walk" | `Intents/Log.md` |
| **Morning Review** | "morgen-review", "wie war der schlaf", "mach das morgen-Review", ein Start vor dem ersten Arbeitsblock | `Intents/MorningReview.md` |
| **Evening Review** | "evening review", "ask me my mood questions", the 22:00 job (P1) opening it, "mach das Abendreview" | `Intents/EveningReview.md` |
| **Status** | "current state", "state check-in", "how am I tracking" | `Intents/Status.md` |

| File | Read when |
|------|-----------|
| `Setup.md` | first-time setup, or `Config.md` is missing |
| `EvalState.md` | checking the `state-shorthand` eval suite's latest scores (machine-owned, never hand-edited) |

## The grammar

`<Letter><Value>` plus optional note (`M2 slept badly`, `mt-2 schiebe alles auf`). Bare `W` or `K` resets that freshness counter. Two scales, one direction — higher is better on every rated dimension; nothing is inverted.

Classic rating (1–5): 1 really bad · 2 bad · 3 fine (shown yellow, never treated as a crisis) · 4 and 5 the preferred range (shown green). The parser clamps 0/6-9 into range and preserves the raw value.

| Letter | Dimension | Kind |
|--------|-----------|------|
| H | overall | rating 1-5 |
| S | sleep | rating 1-5 |
| R | relationships | rating 1-5 |
| F | financial | rating 1-5 |
| C | overall creativity | rating 1-5 |
| CF | creative freedom | rating 1-5 |
| W | workout | freshness (days-since) |
| K | walk | freshness (days-since) |
| A | affirmation | freshness (days-since) |

Signed mood-tracking rating (−3 −2 −1 +1 +2 +3, **zero refused** — a directed choice, never a midpoint): the principal's protocol, questions and anchor descriptions in `LIFEOS/USER/CUSTOMIZATIONS/SKILLS/Interview/MoodProtocol.md` (`LIFEOS/USER/KNOWLEDGE/mood_tracking.md` is a pointer). Mild ±1 · moderate ±2 · extreme ±3.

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

The signed scale is monotonic on the same axis as classic (higher = better), so statusline colors, GUI ramps, and freshness tiers map from `current.json`'s mirrored per-dimension `scales`; a zero answer is refused by the parser — re-ask that one question, never record 0.

## Data & Config

What each dimension means to the user, where the creativity pair's framing comes from, the affirmation practice file, and the workout signal source: `<configRoot>/LIFEOS/USER/CUSTOMIZATIONS/SKILLS/StateLog/Config.md` (configRoot is `$CLAUDE_CONFIG_DIR` when set, else `~/.claude`). First-time setup is in [Setup.md](Setup.md). Read it when discussing the creativity pair, logging an `A`, or deciding whether an event counts as a workout signal. Logging itself works without it; when Config.md is missing, say so once, point the user at `Setup.md`, skip the streak bump and signal resets, and still log the entry. The letters and 1-5 scale are the tool's defaults in `State.ts`; Config.md only records what they mean to the user.

## Tool contract

The deterministic engine is `~/.claude/LIFEOS/TOOLS/State.ts` (cross-consumer: statusline, interview, this skill):

```bash
bun ~/.claude/LIFEOS/TOOLS/State.ts log "M4"              # rate (signed: M is gluecklichkeit, -3..+3)
bun ~/.claude/LIFEOS/TOOLS/State.ts log "MT-2 schiebe auf" # signed rating + note
bun ~/.claude/LIFEOS/TOOLS/State.ts log "M2 slept badly"    # classic rate + note (H/S/R/F/C/CF)
bun ~/.claude/LIFEOS/TOOLS/State.ts log "W"               # freshness reset
bun ~/.claude/LIFEOS/TOOLS/State.ts log "H5" --source interview
bun ~/.claude/LIFEOS/TOOLS/State.ts reset W               # signal-driven reset
bun ~/.claude/LIFEOS/TOOLS/State.ts current [--json]      # snapshot with freshness tiers
bun ~/.claude/LIFEOS/TOOLS/State.ts statusline            # compact segment
bun ~/.claude/LIFEOS/TOOLS/State.ts mood-md               # the principal's mood-tracker table, generated from the journal
bun ~/.claude/LIFEOS/TOOLS/State.ts rebuild               # re-derive current.json from log
```

Data: `LIFEOS/USER/STATE/log.jsonl` (append-only) + `current.json` (derived). The statusline reads `current.json` directly with jq — never spawn the tool from render paths.

## Gotchas

- A bare rating letter with no digit (`M`) is an error, not a default — only W/K/A accept bare-letter resets.
- Signed dimensions refuse `0` by design (the protocol forces a directed choice): the tool errors with the scale in its message; re-ask that one question, never clamp and never record 0.
- Multi-entry messages carry signed tokens too (`mt-2 fk+1 schlechter Tag` = two entries sharing the note). Note words are safe: only letter+digit/letter+±digit tokens parse as entries, so "so produktiv" stays a note.
- Bare `A` = "did today's affirmation reps". Config.md names the practice file (`Affirmation practice file`); on an `A` entry, also bump the streak line in that file's Active section. With no practice file configured, log the `A` and touch nothing else.
- `--source` records where an entry came from, for later correlation: `manual` (default), `interview`, `signal`. `reset W|K` stamps `signal` itself, so an entry inferred from an event ("just worked out") goes through `reset` (Intents/Log.md), never through `log` with a hand-passed source.
- Freshness is per-dimension, three tiers (fresh/aging/stale) with windows declared in `State.ts` `DIMENSIONS`: mood and energy decay in hours, relationships and financial in days. `State.ts current` computes each tier; a stale dimension is the prompt to log, not an error.
- Entries are case-insensitive, and a message may carry several at once (`e4 cf3` = energy 4, creative freedom 3). A message that is nothing but shorthand routes here silently.
- Don't route goal-percentage talk here: "health 68%" is a life-goal gap score, not a journal entry.

## Examples

```
User: "e4 cf3"
→ Log intent
→ Energy 4 and creative freedom 3 are in the log; the reply is one acknowledgment line

User: "just worked out"
→ Log intent
→ The workout counter resets with source signal, and no rating is written

User: "how am I tracking"
→ Status intent
→ A snapshot of each dimension's value and age, closing on one line that names what is stale
```
