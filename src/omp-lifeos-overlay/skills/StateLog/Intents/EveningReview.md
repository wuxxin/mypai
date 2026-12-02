# Evening Review

Ask the principal's own mood-tracking catalog and log the answers as signed journal entries. The questions, anchors, and scale are owned by `LIFEOS/USER/CUSTOMIZATIONS/SKILLS/Interview/MoodProtocol.md` (pointer: `LIFEOS/USER/KNOWLEDGE/mood_tracking.md`) — read it before the first question; this file owns only the ritual shape.

## Ideal State

- All twelve questions reach the principal's screen grouped in three blocks of four (Energie/Motivation/Fokus/Produktivität · Glücklichkeit/Innere Unruhe/Temperament/Angstfreiheit · Ausblick/Selbstwert/Stabilität/Soziale Verbindung), each with its − and + anchors, before the first question is asked.
- Each block is asked **interactively as a form** (the harness `ask` tool): one radio group per dimension carrying exactly the six scale values (-3 -2 -1 +1 +2 +3, never 0, no preselection), plus one shared free-text field for notes; the answer arrives as structured form data.
- The review proceeds block by block; while one block is being answered, the full grouped list stays visible above in the conversation.
- Every answer lands as `log "<CODE><±N> [note]" --source interview` — notes verbatim from his words; a zero answer means re-ask that single question, never record 0, never clamp.
- The close shows today's generated row (the tail of `State.ts mood-md`) and nothing else: no analysis, no chart, no lecture about the numbers.

## Anti-criteria

- Never invent, infer, or average a value he did not state; skipping a question is allowed — say which stayed unanswered.
- No mid-review interpretation ("that correlates with your sleep"); the journal's consumers do that later.
- The table in `USER/HEALTH/mood-tracker-log.md` is never hand-edited during the review — it is generated from the journal.

## Tool contract

- Answers arrive as a line of twelve signed values in protocol order (`Ene Mot Unr Tem Ang Fok Glü Aus Sel Sta Soz Pro`) or per-question messages; map to codes `E MT UR TP AN FK M AU SE ST SZ PR`.
- One tool call per dimension: `bun ~/.claude/LIFEOS/TOOLS/State.ts log "MT-2 schiebe auf" --source interview` (one foreground bash per turn — chain with `&&`).
- Counters reported alongside ("walked", "did affirmations") go through the Log intent (`reset K`, bare `A`) in the same run.
- Close: `bun ~/.claude/LIFEOS/TOOLS/State.ts mood-md | tail -2` → show header + today's row.

## Output format

- Ask one block at a time with its four questions numbered; after each answered block, acknowledge in one line and move to the next block without commentary.
- The final reply is the generated row plus one closing line. No scores, no trends, no advice — unless he asks.
