# omp-lifeos-overlay — local divergence record

**Generated:** 2026-11-16 · **Updated by hand:** 2026-12-07 (Phase 5 M2 recanonicalization: replaced 554 MB `scratch/LifeOS` git clone with `canonical-manifest.sha256.json` covering 3,593 canonical files at `v8.761.0` `fb9aef4`, verified in ~120ms; restored `LIFEOS/RINGS/*` from stock `v8.761.0` so 0 missing files remain; added `LIFEOS/PULSE/SessionTree/Sweep.ts`, `LIFEOS/PULSE/package.json`, `LIFEOS/TOOLS/ExtractTranscript.ts`, `LIFEOS/TOOLS/SplitAndTranscribe.ts`, and `skills/LifeOS/Tools/InstallEngine.ts`; retired byte-identical `skills/LifeOS/SKILL.md`; synced `StopGates.hook.ts`, `BlockerText.hook.ts`, and `lib/blocker-text.ts` with live; added `transcribe.test.ts` and `overlay-tools.test.ts`), 2026-12-02 (rating scale unified: one signed ±3 journal with zero refused, classic 1–5 retired — State.ts v1.2.0 + `migrate-scale`, today.ts, Observability today page, StateRow.ts, HookBridge.ts, TrendBoard.tsx, SOCRATES/adapters/state.ts; ContextAudit audit-noise guards), 2026-11-30 (voice.ts speed knob, pulse.ts voice merge; mood-tracking signed roster; StateLog evening-review skill; VoiceNotification speak-path idempotency guard; Prioritize vendor routing; InterviewScan work-pipeline opt-out; GenerateTelosSummary U1 label fix; StateEvidence.ts v8 work-registry path + evidence roots; SessionTree omp/Linux port; VIGIL adapter adaptation+retirements; architecture doc subsystem rows) · **Against stock:** danielmiessler/LifeOS v8.761.0 (commit `fb9aef4`). Baseline note (verified per file against tag `v8.761.0` = installed `VERSION`): true local source drift vs the installed release is exactly this record's 41 copied files. `LIFEOS/VERSION` differs from the tag only by a trailing newline (install artifact, not an edit). · **Live tree:** `~/.claude` (= `~/.omp`)

Shadow copy of the source-level divergences this host owns — nothing generated, rendered, merged, or duplicated from a canonical in-repo file. Verified and maintained with `tools/lifeos-diff.ts` + `tools/lifeos-overlay.ts` against `canonical-manifest.sha256.json` (3,593 canonical files at `v8.761.0` `fb9aef4`, verified in ~120ms without keeping `scratch/LifeOS`); the classifier detects both placeholder shapes (`{{PRINCIPAL_NAME}}`, `{DA_IDENTITY.NAME}`).

## Categories (copied: 41 files)

Behavior suites for copied code live in `tests/` (outside the extension loader's reach, like the bridge suite): `make overlay-test` runs `tests/State.signed.test.ts`, `tests/transcribe.test.ts`, and `tests/overlay-tools.test.ts` (`State.signed.test.ts` targets the **live tree** via `LIFEOS_DIR`); `make bridge-test` also runs hermetic `tests/overlay-tools.test.ts`.

### hooks (behavior fixes — 4 files)

- `hooks/BlockerText.hook.ts` — v1.1.0 clear-on-resolve; synced byte-identical to live (2026-12-07).
- `hooks/lib/blocker-text.ts` — blocker-text helper for `BlockerText.hook.ts`; synced byte-identical to live (2026-12-07).
- `hooks/StopGates.hook.ts` — v1.3.3 retires non-blocking/superseded Stop gates for this host (bridge discards `decision:"block"` in favor of `toolInterceptor` / `WATCHDOG`); doc link updated to `docs/lifeos-omp-architecture.md` (2026-12-07).
- `hooks/handlers/VoiceNotification.ts` — record honesty (2026-11-20): the hardcoded `voice_engine:'fish'` literal becomes `'pulse'` (the bus; the server picks Fish vs local endpoint), docstrings updated. Voice is now the single stock chain: OmpHooksBridge's built-in speak block was retired and `OMP_VOICE=0` filters this hook out of the session's Stop set instead. Speak-path idempotency (2026-11-30, voice-repeat incident): identical `(session, message)` speaks within 120 s are recorded as `skipped` in voice-events and stay silent; state is file-backed at `MEMORY/STATE/voice-speak-dedup.json` because the hook runs fresh per dispatch. Root cause fixed upstream (bridge Stop → `agent_end`); this guard covers re-fired Stops on any harness.

### LifeOS tool code & doctrine (32 files)

- `LIFEOS/TOOLS/AgentJob.ts`
- `LIFEOS/TOOLS/HarvestExecutor.ts`
- `LIFEOS/TOOLS/MemoryReviewer.ts` — per-caller lane pin (2026-11-30): `loadReviewModel()` reads `review_model` from `USER/CONFIG/memory-review.json` (same fail-safe loader as the cadence thresholds) and passes it to both inference call sites, so curation can name a concrete local model while every other caller keeps the host lane. Absent key = no pin.
- `LIFEOS/TOOLS/Inference.ts` — executed-model audit trail honors explicit pins (2026-11-30): an air-gapped host calls `inference({model:"provider/<id>"})`, which is not the level's tier family, so the old comparison logged every deliberate pin as `downgraded=true` against `EFFORT_MODEL[level]`. An exact match between the requested concrete id and the envelope's `modelUsage` key now records no downgrade; tier-alias calls (haiku/sonnet/opus) are verified exactly as before.
- `LIFEOS/PULSE/VoiceServer/voice.ts` — local speech provider (2026-11-20): OpenAI-compatible `/audio/speech` engine behind the Fish branch (agents-shared router :21080, WAV-only, tag-strip + pronunciations preprocessing), player list settled by listening tests to pw-play → paplay → ffplay (mpg123/aplay stall on PipeWire; all three decode WAV and MP3), honest `/voice/health` (`local-speech`, `speech_endpoint`). Moved from Appendix A: it is now source-diverged, not rendered-only. **Operational status (2026-12-02): this host has no `FISH_API_KEY` and no `fish_reference_id`, so the local path is always taken; the Fish branch remains live in code and wins when a key + reference id exist (`voice.ts:392-395 fishVoiceFor` → undefined without `moduleConfig.fish_api_key`; :68 "a voice with no clone falls to the local speech endpoint").** The "Speaks on Fish Audio: FISH_API_KEY in .env" comment shipped into `PULSE.user.toml [voice]` is stale vendor text, kept as history only. Personal-name comment mentions are generalized ("Noben" → "the DA") in BOTH trees (copied to live 2026-11-20), so overlay and live are byte-identical. Speed knob (2026-11-30): `VoiceConfig.speech_speed` passes kokoro's native pitch-preserving rate multiplier through in the request body; host sets it via `[voice] speech_speed` in PULSE.user.toml.
- `LIFEOS/PULSE/pulse.ts` — user-tier voice merge (2026-11-30): `loadPulseConfig()` layers the `[voice]` section of `PULSE.user.toml` over `PULSE.toml` exactly like `[syslog]`, so machine-specific speech settings (`speech_voice`, `speech_model`) live in the release-stripped user tier and the shipped template stays stock. Motivated by the German-voice need: code default is an English Kokoro voice; this host sets its own via `USER/CONFIG/PULSE.user.toml`.
- `LIFEOS/TOOLS/State.ts` — **one rating scale for the whole journal** (self-versioned 1.1.7→1.2.0, 2026-12-02; builds on P10's signed roster of 2026-11-30). The principal's mood-tracking protocol (-3 -2 -1 +1 +2 +3, zero refused) is now the scale for every rated dimension: the twelve protocol questions (E MT UR TP AN FK M AU SE ST SZ PR) plus core H/S/R/F/C/CF; stock's 1-5 classic scale is retired on this host. Parser: one signed path — unsigned positives read as positive, beyond ±3 clamps with `raw` kept (`cf4` → +3), zero refused on every rated dim; stored ratings carry `scale:"signed"` and `current.json` mirrors it. New verb `migrate-scale` converts the historical journal by the ratified table (1→−2 2→−1 3→+1 4→+2 5→+3): each converted entry is marked, so a second run converts nothing; untouched lines stay byte-for-byte identical (timestamps included); it writes `USER/STATE/scale-migration.json` with the table and per-dim counts. `mood-md` keeps the protocol's columns and nothing else — core dims share the scale but are not columns. **SC (2026-12-16):** a thirteenth rating dim `SC` ("sleep quality", label `SLQAL`, freshH 18h) was added beside core `S`; `S` stays reserved for the future sleep-tracker feed and the two are never merged — SC is the answer to the morning question, `S` is machine-fed. SC joins `MOOD_COLUMNS` (header `SC`) so the mood table carries subjective sleep quality; `S` stays out of it. **Day attribution (2026-12-18):** `log … --review evening|morning` adds a journal-only `day:"YYYY-MM-DD"` field — an evening review run before 06:00 local attributes to the previous calendar date (the day it reviews; principal rule), morning is always today, and `moodTableMarkdown` prefers `e.day` over the ts-derived date. `ts` stays the true timestamp so freshness windows, statusline and current.json are untouched; invalid `--review` values exit 1. Proven by `make overlay-test` (`tests/State.signed.test.ts`, incl. migration idempotency + attribution).
- `LIFEOS/PULSE/modules/today.ts` — mood probe follows the roster (MOOD_ORDER in protocol order, with `SC` after `PR` since 2026-12-16); check-in validation is signed-only (integers −3…−1 / +1…+3) and `MoodDim` no longer carries a per-dimension scale field.
- `LIFEOS/PULSE/Observability/src/app/today/page.tsx` — Mind-panel check-in buttons are the six signed values, value labels read `/±3`. The static export must be regenerated after this change (`bun run export`).
- `LIFEOS/STATUSLINE/sections/StateRow.ts` — one colour map for ratings: −3 red · −2 orange · −1 yellow (mild, not an alarm) · +1 light green · +2/+3 green. The classic 1–5 ramp and the scale plumbing it needed are gone; readiness keeps Oura's bands on the same five colours.
- `LIFEOS/TOOLS/HookBridge.ts` — mid-session "Log …" nudges skip the twelve evening-review questions by dimension code (`EVENING_REVIEW`), never by a scale flag: with one scale, a flag-based rule would silence every nudge. The nudge prompt asks in signed units and says zero is not an answer.
- `LIFEOS/PULSE/Observability/src/components/health/TrendBoard.tsx` — the journal cards (Overall/Mood/Energy/Sleep) plot the signed range: Y axis −3…+3 with 0 drawn as the refused-value boundary, headline `/±3`, group note "self-rated ±3 (zero refused)" and `M+2 / E-1 / S+1` examples.
- `LIFEOS/SOCRATES/adapters/state.ts` — state/1.0.0→1.1.0: the M/E/S slope alarm is restated in signed units (−0.75 rating-points per week = the same fraction of the range as the retired −0.5 over a span of 4); verdicts recorded by 1.0.0 read as stale and recompute.
- `LIFEOS/TOOLS/InterviewScan.ts` — honor the work-pipeline opt-out (2026-11-30): when `[modules] work = false` is set in `PULSE.user.toml` (the flag pulse.ts gates the work-module import on), the Phase 0 `WORK/work_repo` target is dropped from the scan. Stock scores it on file existence alone, so an install that skipped the repo re-asked a question the principal had already answered by disabling; the interview's Phase 0 gate (`> 0` targets below 80) never cleared.
- `LIFEOS/TOOLS/GenerateTelosSummary.ts` — U1 (2026-11-30, v1.6.6): the summary's "full text in …" / Depth Files pointers resolve per layout via a new `sourceLabel()` helper — legacy `TELOS/<FILE>.md` labels only when those files exist, `TELOS.md § <section>` on unified installs (single-file TELOS since 2026-05-01). Content generation was never broken (the tool is section-aware); the dead pointers sent readers to paths that do not exist. Proven by regeneration: labels now read `TELOS.md § goals/traumas/wrong/wisdom`. Moved from Appendix A: source-diverged, not rendered-only.
- `LIFEOS/PULSE/Observability/observability.ts` — /life home (2026-11-30): `parseCurrentDomains()` grew the unified-TELOS fallback for domain lists. It split only on `### <Name>` blocks, a shape nothing produces since the June 2026 unified-TELOS migration, so a Current State section written as `- **Domain:** text` bullets rendered "No Current State yet" on `/life` while the same section's fields parsed fine for every other consumer. The fallback mirrors `parseGoals()`'s ID-less prose contract (public issue #1609): H3 blocks win, bold-labelled bullets follow, and the section's intro paragraph is surfaced as Overview. Proven live: 8 domains + Overview on `/api/life/home`. Moved from Appendix A: source-diverged, not rendered-only.
- `LIFEOS/PULSE/Observability/observability.ts` — health-board journal gate (2026-12-02): `readHealthJournal()` accepted values with `v >= 1 && v <= 5`, the retired classic range, so after the signed-scale migration every negative rating was dropped and each card kept showing the last **positive** of a day. Proven on this host's data: for 2026-12-02 the old gate renders Energy `+1` while the journal's last value is `-1`. The filter now reads the signed domain (−3…+3); TrendBoard already plots −3…+3 with `/±3`, so no frontend change. Active after a Pulse restart, which is host-side (systemd user unit) and not reachable from the sandbox.

- `LIFEOS/TOOLS/StateEvidence.ts` — v8 layout for the work registry (2026-12-02, against stock v8.761.0/fb9aef4): `WORK_STATE` resolved `<root>/MEMORY/STATE/work.json`; since the v8 relocation MEMORY lives under USER/, and every sibling constant in that block already carries the `USER/` segment. The reader reported "work.json missing or unreadable" forever, so the evidence panel's work domain stayed dead while the registry itself was live (733 sessions). One-line path fix; proven by the panel (`work-registry: live @ 2026-12-02`) and by `tools/lifeos-diff.ts`: the live-vs-stock delta for this file is exactly that one line.

- `LIFEOS/TOOLS/StateEvidence.ts` — commit-cadence source (2026-12-02, against stock v8.761.0/fb9aef4): the git leg measured `getClaudeDir()` (`~/.claude`), a tree that tracks only `.gitignore` by this host's overlay convention — so it reported "no commits in 14d" forever and every interview agenda carried a permanent false `git: stale`. The leg now reads **evidence roots** from `LIFEOS_EVIDENCE_ROOTS`: each root is walked (depth ≤ 3) and every directory holding a `.git` is measured, so new repos need no config edit; copies/vendored history (`old-*`, `*archive*`, `submodules/`, `node_modules/`) are skipped because they double-count work already counted in its own repo. Counts aggregate across repos and add `commits_14d_by_repo` when more than one is active, so a single-repo spike can't read as broad activity. The code keeps stock's `getClaudeDir()` fallback — the roots (`~/agent-shared/{code,health,research}`) live in `mypai/omp.env`, not in the shadowed tool, so an upstream re-shadow carries no personal paths; machine-specific config stays host-side (AGENTS.md). `agent-private/lifeos` is never a root: its commits are largely this machinery's own writes (interview ratifications, memory-review bumps), which would let the interview grade itself. Found while reading the evidence panel against real `git log`.

- `LIFEOS/TOOLS/SessionTree.ts` — omp/Linux session tree (2026-12-02, against stock v8.761.0/fb9aef4; self-versioned 2.0.1→2.1.0): tool shells are tagged `PI_SESSION_ID`, not Claude's key — both env keys are accepted for session identity; process tables come from `ps -ww -eo pid=,ppid=,tty=,etime=,command=` on linux (macOS `ps -E` stays the darwin path); transcript probe reads omp's agent/sessions layout. Undocumented until this sweep: found by live-vs-upstream-main diff.
- `LIFEOS/VIGIL/adapters/{running,jobs,work,socrates,overage,workers,achilles}.ts` — omp/Linux adaptation + honest retirement (2026-12-02): running.ts treats a permanently absent session-tree state dir as an empty read on hosts where nothing calls `SessionTree.ts snapshot` (the process-explosion and workflow legs stand alone); jobs/work/socrates/overage/workers/achilles carry an `@vigil-adapter retired` marker — no producer on this install, kept for their tests. Found by the version-matched tag diff; `grep -rl "@version.*overlay\|@vigil-adapter retired"` over the live tree is the systematic sweep (it catches exactly these plus SessionTree.ts).
- `LIFEOS/DOCUMENTATION/LifeosSystemArchitecture.md` — maintainer-side subsystem documentation (2026-12-02): rows for Router, Bunker, Lockbox, Vigil engine, STATVS, CENSVS, Location and the expanded Security row describe components this release does not ship ("does not ship", "private-only" marked as such); AGENTS.md's reference index points into these sections. Privacy-scanned clean (no host strings). Undocumented until this sweep.

- `LIFEOS/TOOLS/ContextAudit.ts` — two audit-noise guards (2026-12-02, against stock v8.761.0/fb9aef4): `scanTbd` excludes "TBD detection" — the user-index module's feature name at LifeosSystemArchitecture.md:441 was counted as an open item; `scanSystemPromptModel` returns clean for alias-only prompts (no `/claude-opus-\d/` present) — this constitution uses tier aliases by design (models.ts header), so a missing dated ID is not drift. Proven by re-run the same day: all audited files 0 critical / 0 warn / 0 info; positive controls on the exact patterns: bare `TBD` counts 1, "TBD detection" 0, mixed 1 — alias-only body passes, `claude-opus-4-8` fires.
- `LIFEOS/PULSE/SessionTree/Sweep.ts` — machine-side session-tree reaper for `omp` sessions (registered as Pulse `[[job]]` `session-tree-sweep` every 2 minutes, reading `PI_SESSION_ID` / `CLAUDE_CODE_SESSION_ID` from `/proc` and reaping dead-session work stragglers in place of macOS `launchd` `OrphanReaper`).
- `LIFEOS/PULSE/package.json` — pins `"zod": "^4.4.3"` alongside Pulse dependencies.
- `LIFEOS/TOOLS/ExtractTranscript.ts` & `LIFEOS/TOOLS/SplitAndTranscribe.ts` — route Whisper STT to local `:21080` (`http://localhost:21080/v1`, overridable via `LIFEOS_TRANSCRIBE_BASE_URL` / `OPENAI_BASE_URL`) using Bun's native `fetch` + `FormData` with no external `openai` SDK dependency.

### local doctrine (rules)

- `LIFEOS/RULES/Verification.md`

### skill content (5 files)

- `skills/LifeOS/Tools/InstallEngine.ts` — carries updated `USER_DATA_GITIGNORE` and `renderDataHomeGitignore()` (control of record for `~/agent-private/lifeos/.gitignore`; added 2026-12-07, replacing retired byte-identical `skills/LifeOS/SKILL.md`).
- `skills/StateLog/SKILL.md` — signed-roster grammar + evening-review routing (2026-11-30, v1.3.0): the twelve protocol dimensions with their −3…+3 anchors table, zero-refusal gotcha, `mood-md` in the tool contract; frontmatter description and triggers extended. **2026-12-02:** questions/anchors no longer live here — they moved to `USER/CUSTOMIZATIONS/SKILLS/Interview/MoodProtocol.md` (`USER/KNOWLEDGE/mood_tracking.md` is a pointer), and an intent-routing row for the new Morning Review was added.
- `skills/StateLog/Intents/MorningReview.md` — new intent (2026-12-02): the morning shape only — asks last night's sleep as recovery (not duration) and energy, offers the affirmation reset, closes with one line of what was set. No overall rating in the morning, no LifeOS-owned dimensions (R/F/C/CF), no interpretation; **no job wired** (none exists for the evening review either).
- `skills/StateLog/Intents/EveningReview.md` — new intent: the block-wise evening ritual (three blocks of four, full list visible while answering one), per-dimension logging with `--source interview`, verbatim notes, close on the generated table row. **2026-12-02:** questions/anchors are owned by `USER/CUSTOMIZATIONS/SKILLS/Interview/MoodProtocol.md` (the old `USER/KNOWLEDGE/mood_tracking.md` path is a pointer).
- `skills/Prioritize/Tools/Prioritize.ts` — vendor routing (2026-11-30): drops the hardcoded `vendor:"openai"` + `allowVendorFallback:false`; the recommendation call resolves through Inference.ts's chain (`LIFEOS_INFERENCE_VENDOR` → `USER/CONFIG/inference-vendor.json`) and Config.json gains an optional `vendor` pin; the recorded model label names the resolved vendor. On a host without a codex CLI the engine died with "codex CLI not found" and /prioritize stayed empty; it now runs on the host's default lane (verified: 9 grounded recommendations generated).

Earlier baseline decisions (diffed against stock and reviewed 2026-11-16): the TOOLS trio sets `LIFEOS_BRIDGE=1` for durable-work runs (claude-shim § Hook Bridge Opt-In); BlockerText/lib is v1.1.0 clear-on-resolve; StopGates v1.3.3 retires non-blocking/superseded Stop gates for this host (`OmpHooksBridge` discards `decision:"block"` in favor of `toolInterceptor` / `WATCHDOG`); Verification.md adds the Linux host-translation paragraph — probe class updated 2026-11-16 to **omp's internal browser** (`screenshot()`, `diffScreenshot()` proven live on Pulse) after the `openadapt` skill was deleted; `skills/LifeOS/SKILL.md` was retired from the overlay on 2026-12-07 after confirming byte-identity with stock `v8.761.0`.

## Record-only classes (not copied)

|class|count|why not copied|
|---|---|---|
|rendered|74|placeholder personalization (`{{...}}` and `{DA_IDENTITY.*}` filled), byte-identical to stock after substitution — Appendix A lists paths. Includes `skills/Prompting/Templates/Data/Agents.yaml`: a **wrong-place edit** (agent naming hand-filled into the distribution template). **Fixed 2026-11-16:** live file reverted byte-identical to stock; the name is canonical in `USER/DIGITAL_ASSISTANT/DA_IDENTITY.md` (`name: "Noben"`), which RenderIdentity fills from — no move needed. `LIFEOS/PULSE/VoiceServer/voice.ts` moved out of this class 2026-11-20 (source-diverged, copied).|
|bridge duplicates|2|`LIFEOS/TOOLS|DOCUMENTATION/OmpHooksBridge.*` deployed payloads; canonical advanced version is this repo's `src/omp-extensions/OmpHooksBridge.ts`, byte-identical to the live extension.|
|generated / merge output|4|`LIFEOS/VERSION` newline artifact, `settings.system.json` + rendered `CLAUDE.md` (installer outputs), one local lockfile.|
|noise locks & state|~15|worker `bun.lock`s, Pulse runtime state.|
|staging copies|4213|files under `skills/LifeOS/install/**` — release-dir staging inside the skill placement.|

## Missing from disk (0)

`LIFEOS/RINGS/*` (6 files: `Rings.ts`, `policy.ts`, `templates/ring-{0,1,2,3}.yaml`) was restored from stock `v8.761.0` on 2026-12-07 (0 missing files).

## Privacy (mypai is public-pushable)

Copied tree: **no principal name, no absolute user paths, no secrets** (hook comments genericized to "the user"; rendered docs not copied). Push-safe at file content level; P7 judgment still applies before publishing.

## Appendix A — rendered-only paths (74), record, not copied

- `LIFEOS/ASSAY/Report.ts`
- `LIFEOS/ASSAY/ReviewEntry.ts`
- `LIFEOS/CODEX/Bridge.ts`
- `LIFEOS/DOCUMENTATION/Assay/AssaySystem.md`
- `LIFEOS/DOCUMENTATION/Hermes/HermesSidecar.md`
- `LIFEOS/DOCUMENTATION/Hooks/HookSystem.md`
- `LIFEOS/DOCUMENTATION/Notifications/NotificationSystem.md`
- `LIFEOS/DOCUMENTATION/Pulse/DaSubsystem.md`
- `LIFEOS/DOCUMENTATION/Statvs/StatvsSystem.md`
- `LIFEOS/DOCUMENTATION/SystemUserBoundary.md`
- `LIFEOS/HERMES/Policy.ts`
- `LIFEOS/LIFEOS_SYSTEM_PROMPT.md`
- `LIFEOS/PULSE/Observability/src/app/telos/_v7/styles.css`
- `LIFEOS/PULSE/modules/content.ts`
- `LIFEOS/PULSE/modules/siri.ts`
- `LIFEOS/RELAY/bridge/Probe.ts`
- `LIFEOS/RELAY/bridge/call-turns.ts`
- `LIFEOS/RELAY/bridge/handler.ts`
- `LIFEOS/RELAY/bridge/health.ts`
- `LIFEOS/RELAY/bridge/index.ts`
- `LIFEOS/RELAY/bridge/linq.ts`
- `LIFEOS/RELAY/bridge/session.ts`
- `LIFEOS/RELAY/bridge/tapback.ts`
- `LIFEOS/RELAY/context/HeadsUp.ts`
- `LIFEOS/RELAY/context/LooseEnds.ts`
- `LIFEOS/RELAY/context/OnePager.ts`
- `LIFEOS/RELAY/worker/CHANGELOG.md`
- `LIFEOS/RELAY/worker/cloudflare.config.ts`
- `LIFEOS/RELAY/worker/deploy.ts`
- `LIFEOS/RELAY/worker/src/call-core.ts`
- `LIFEOS/RELAY/worker/src/classify.ts`
- `LIFEOS/RELAY/worker/src/inbox-core.ts`
- `LIFEOS/RELAY/worker/src/index.ts`
- `LIFEOS/RELAY/worker/src/voice.ts`
- `LIFEOS/STATUSLINE/sections/Ultracode.ts`
- `LIFEOS/STATUSLINE/sections/WorkQueue.ts`
- `LIFEOS/STATVS/core/tools/erase.ts`
- `LIFEOS/STATVS/core/worker/CHANGELOG.md`
- `LIFEOS/STATVS/core/worker/src/erasure.ts`
- `LIFEOS/STATVS/core/worker/src/index.ts`
- `LIFEOS/TOOLS/CommitmentDetect.ts`
- `LIFEOS/TOOLS/JobGate.ts`
- `LIFEOS/TOOLS/ReleaseRecord.ts`
- `LIFEOS/TOOLS/ReviewCases.ts`
- `LIFEOS/TOOLS/ReviewSuite.ts`
- `LIFEOS/TOOLS/VoiceMaster.ts`
- `LIFEOS/TOOLS/VoiceTags.ts`
- `LIFEOS/TOOLS/lib/DenyHistoryScan.ts`
- `LIFEOS/VIGIL/Advocate.ts`
- `LIFEOS/VIGIL/Handoff.ts`
- `LIFEOS/VIGIL/Outcome.ts`
- `LIFEOS/VIGIL/PaceCheck.ts`
- `LIFEOS/VIGIL/Policy.ts`
- `LIFEOS/VIGIL/WorldWatch.ts`
- `LIFEOS/WORKFLOWS/clock/core.ts`
- `LIFEOS/WORKFLOWS/engine/definitions.ts`
- `hooks/IsaCodeSyncGate.hook.ts`
- `hooks/lib/herdr-tabs.ts`
- `hooks/lib/micro-integrity.ts`
- `hooks/lib/presence-context.ts`
- `hooks/lib/route-label.ts`
- `hooks/lib/work-kind.ts`
- `skills/Fabric/Patterns/create_better_frame/system.md`
- `skills/Fabric/Patterns/extract_article_wisdom/README.md`
- `skills/Fabric/Patterns/extract_product_features/README.md`
- `skills/Fabric/Patterns/extract_wisdom/README.md`
- `skills/Fabric/Patterns/rate_value/README.md`
- `skills/Fabric/Patterns/show_fabric_options_markmap/system.md`
- `skills/HyperFrames/Intents/CapabilityVideo.md`
- `skills/LifeOSHooks/hooks/LifeOSHooks.ts`
- `skills/LifeOSHooks/hooks/lib/route-label.ts`
- `skills/Prompting/Templates/Data/Agents.yaml`
- `skills/VideoEssay/Intents/Explainer.md`
- `skills/VideoEssay/Tools/Theme.ts`
