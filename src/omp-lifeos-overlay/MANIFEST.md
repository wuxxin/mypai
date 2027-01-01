# omp-lifeos-overlay — local divergence record

**Generated:** 2026-11-16 · **Updated:** 2026-12-28 (Phase 21 Wave 3 Track 2: added host-owned 3-format `TranscriptSource` adapter `LIFEOS/TOOLS/lib/TranscriptSource.ts` preferring native `omp` JSONL sessions over `claude`/`agy` fallbacks; replaced stock `LIFEOS/TOOLS/Inference.ts` `claude` CLI spawning with slim direct `local-router` `:21080/v1/chat/completions` overlay preserving single-slot admission, `haiku -> tiny` offload, and explicit `max_tokens` budgets; retired `bin/claude-shim`; documented Pulse deduplication behind Gateway `/pulse/*`) · **Against stock:** `danielmiessler/LifeOS` `v10.0.311.1` (`0a2eed36362107f3a7f15125b4056d901691f070`) · **Live tree:** `~/.claude` (= `~/.omp`)

Shadow copy of the source-level divergences this host owns — nothing generated, rendered, merged, or duplicated from a canonical in-repo file. Verified and maintained with `tools/lifeos-diff.ts` + `tools/lifeos-overlay.ts` against `canonical-manifest.sha256.json` (4,304 canonical files at `v10.0.311.1` `0a2eed363621`, verified in ~120ms without keeping an upstream checkout on disk).

---

## Inventory Summary (49 overlay files: 14 host-owned + 35 shadowed stock)

Behavior suites live in `tests/`: `make bridge-test` runs all 10 hermetic overlay suites (`overlay-tools`, `transcribe`, `State.signed`, `secret-canary`, `eval-runner`, `project-persona`, `pulse-auth`, `mypai-vigil-workflows`, `doctor-voice`, `transcript-source-inference`) alongside `src/omp-extensions/tests/`; `make overlay-test` runs all suites in `tests/` (and supports `LIFEOS_OVERLAY_TEST_LIVE=1` against the live tree).

### Host-Owned Modular Helpers & Intents (14 files — zero upstream merge conflicts)

- `LIFEOS/PULSE/VoiceServer/local-speech.ts` — zero-dependency modular local TTS helper (`Bun.TOML.parse` + native `fetch`): reads `[voice]` overrides directly from `LIFEOS/USER/CONFIG/PULSE.user.toml` (keeping voice config overrides out of `LIFEOS/PULSE/pulse.ts`), resolves canonical `LOCAL_ROUTER_BASE_URL` → `OPENAI_BASE_URL` → `http://localhost:21080/v1`, synthesizes WAV via OpenAI-compatible local `/audio/speech` (default model `tts`, `speech_voice`, `speech_speed`), and defines PipeWire-verified Linux player order (`pw-play` → `paplay` → `ffplay`).
- `LIFEOS/TOOLS/lib/LocalTranscribe.ts` — modular local Whisper STT helper (`http://localhost:21080/v1`, `whisper-1`, Bun native `fetch` + `FormData`, zero `openai` SDK dependency, full v10 ISO-639-1 `--language` validation).
- `LIFEOS/TOOLS/lib/EvidenceRoots.ts` — modular git-repo walker reading `LIFEOS_EVIDENCE_ROOTS` (depth ≤ 3, skipping `old-*`, `*archive*`, `submodules/`, `node_modules/`, falling back to `getClaudeDir()`).
- `skills/LifeOS/Tools/lib/DataHomeGitignore.ts` — modular host-specific `.gitignore` extras and data-home-rooted renderer (`USER/` prefixing + `.omp/` exclusion) composed cleanly on top of stock `USER_DATA_GITIGNORE` (preserving v10's `MEMORY/STATVS/` Replay exclusion).
- `LIFEOS/PULSE/SessionTree/Sweep.ts` — machine-side session-tree reaper for `omp` sessions (`PI_SESSION_ID` / `CLAUDE_CODE_SESSION_ID` via `/proc`), registered as Pulse `[[job]]` `session-tree-sweep` every 2 minutes.
- `skills/StateLog/Intents/MorningReview.md` — host-owned morning sleep-quality (`SC`) & energy check-in intent.
- `skills/StateLog/Intents/EveningReview.md` — host-owned block-wise 12-question evening mood review ritual (questions/anchors in `USER/CUSTOMIZATIONS/SKILLS/Interview/MoodProtocol.md`).
- `LIFEOS/TOOLS/ProjectPersona.ts` — host-owned local-only persona projection CLI extracting allowlisted non-PII voice/style headings from `$LIFEOS_DIR/USER/DIGITAL_ASSISTANT/DA_IDENTITY.md` (stripping YAML frontmatter and excluding `Relationship`/TELOS/PII sections) into untracked `0600` `~/.omp/agent/PERSONA.local.md` (consumed strictly by `omp-call --local` non-`--lifeos` interactive runs; never `--cloud` or `--ephemeral`).
- `LIFEOS/PULSE/lib/pulse-auth.ts` — kernel-isolated Pulse `:31337` authentication (`0600` 32-byte random hex token at `$LIFEOS_DIR/USER/MEMORY/STATE/pulse-auth.token` inside `~/agent-private/lifeos`, constant-time `timingSafeEqual` Bearer / `X-Pulse-Token` / HMAC-SHA256 `HttpOnly; SameSite=Strict` cookie login at `GET/POST /auth/login` + `/auth/logout`, non-PII `/healthz` exemption, `pulseAuthHeaders()` client helper).
- `LIFEOS/VIGIL/adapters/lib/MyPaiAdapters.ts` — Linux MyPAI Vigil adapter helpers querying Principal Gateway `GET :22085/v1/mypai` (`mypai.target` 15 units) and read-only `GET :22085/v1/workflows/dags?prefix=lifeos-` (Dagu schedules & latest runs) using `MYPAI_GATEWAY_TOKEN`.
- `LIFEOS/PULSE/modules/lib/DaguWorkflows.ts` — read-only Pulse Workflows v2 projection for `lifeos-*` Dagu DAGs via Gateway `GET /v1/workflows/dags?prefix=lifeos-` (`inventory`, `summary`, `activity`, `live`, and HTTP `403` read-only write guard).
- `LIFEOS/TOOLS/BioFeedback.ts` — WellTrack-compatible Body/Pain journal (`$LIFEOS_CWD/USER/STATE/body.jsonl` + derived `body-current.json`, `05:00` day boundary, `0–5` intensity scale with explicit `0 Pain-Free` distinct from no entry, all 43 canonical front/back `body_part` IDs, lossless `export-welltrack`) and on-demand A2UI `a2ui/0.8` `principal-ask` check-in CLI (`checkin`) that delegates Mind/Mood (`-3..+3`, no zero) strictly to `State.ts`.
- `skills/BioFeedback/SKILL.md` — host-owned `(Bio)-Feedback` LifeOS skill documenting unified Mind/Mood + WellTrack Body/Pain capture, English UI labels, and A2UI check-in triggers.
- `LIFEOS/TOOLS/lib/TranscriptSource.ts` — host-owned unified 3-format session transcript adapter (`omp` native JSONL sessions primary, `claude` JSONL mirrors and `agy` transcripts fallback, deduplicated by `sessionId`) providing normalized projections for `SessionHarvester`, `LearningPatternSynthesis`, and `VelocityAgents`.

### Hooks (3 shadowed stock files — down from 4)

- `hooks/BlockerText.hook.ts` — rebased onto v10.0.311.1 (`REPLAY`, `appendPrivateRecord`); adds v1.1.0 `SeenValue` + `PostToolUse` clear-on-resolve, deriving `trigger` directly from `hook_event_name` so `hooks/lib/blocker-text.ts` stays 100% stock.
- `hooks/StopGates.hook.ts` — rebased onto v10.0.311.1 (`noticesOf`/`writeNotices`, `runGate`); keeps `FormatGate` + `ISAFoldGate` (advisory) for telemetry while retiring Cloudflare-only (`DeployRegistrationGate`, `IsaDeployMarkerGate`) and `omp`-superseded (`IsaCodeSyncGate`, `DocSyncGate`, `VerificationGate`, `VoiceDraftGate`, `ISAGate` — handled by `WATCHDOG` advisor + `toolInterceptor`) gates from `GATES`.
- `hooks/handlers/VoiceNotification.ts` — rebased onto v10.0.311.1 (preserves `#2519` 404 → `skipped` fix); records `voice_engine: 'pulse'` (the bus picking ElevenLabs vs local speech), adds 120s file-backed speak-path idempotency (`MEMORY/STATE/voice-speak-dedup.json`), and attaches `pulseAuthHeaders()` when calling Pulse `:31337`.

### Voice & Pulse (4 shadowed stock files)

- `LIFEOS/PULSE/pulse.ts` — rebased onto v10.0.311.1; 4-line hook-in delegating all non-`/healthz` routes to `lib/pulse-auth.ts` (`pulseAuthGate`) and withholding `subsystems.voice` on unauthenticated `/healthz`.
- `LIFEOS/PULSE/modules/workflows.ts` — rebased onto v10.0.311.1; surgical hook-in to `lib/DaguWorkflows.ts` merging read-only `lifeos-*` Dagu DAGs into `inventory()`, `/api/workflows/summary`, `/api/workflows/activity`, and `/api/workflows/live` while refusing writes (`403`) on Dagu-owned records.
- `LIFEOS/PULSE/VoiceServer/voice.ts` — rebased onto v10.0.311.1 ElevenLabs module; surgical hook-in to `local-speech.ts` for PipeWire player ordering, local `:21080` WAV fallback when `ELEVENLABS_API_KEY` is absent, and honest `/voice/health` (`voice_system: "local-speech"`, `speech_endpoint`).
- `LIFEOS/PULSE/Observability/observability.ts` — rebased onto v10.0.311.1; surgical additions to `parseCurrentDomains()` (unified-TELOS `- **Domain:**` bullet fallback + intro Overview) and `readHealthJournal()` (signed `-3..+3`, zero refused, honoring `e.day` attribution).

### Signed ±3 State / Mood Protocol & UI (8 shadowed stock files)

- `LIFEOS/TOOLS/State.ts` — rebased onto v10.0.311.1 (preserves custom `loadRoster`, `dimsOfKind`, `nudgedDims`, `habitTargets`, and `syncAffirmationStreak`); enforces the single signed `±3` scale (zero refused), 13-dim protocol roster including `SC` ("sleep quality", `SLQAL`, `freshH: 18`), `moodTableMarkdown()`, `--review evening|morning` day attribution (`e.day`), `--note <text>` verbatim note flag (`parseLogArgs`/`attachExplicitNote`), and idempotent `migrateScale()`.
- `LIFEOS/PULSE/modules/today.ts` — rebased onto v10.0.311.1; sets `MOOD_ORDER` to protocol order (+ `SC`) and validates `checkinEntry()` on signed integers `-3..-1 / +1..+3`.
- `LIFEOS/PULSE/Observability/src/app/today/strip.tsx` — rebased onto v10.0.311.1 (replaces retired `today/page.tsx`); renders signed `Pips`, `[-3, -2, -1, 1, 2, 3]` check-in buttons, and `/±3` values in `StateControl`. Requires `bun run export` in `LIFEOS/PULSE/Observability/` after apply.
- `LIFEOS/PULSE/Observability/src/app/health/TrendBoard.tsx` — rebased onto v10.0.311.1 (replaces moved `components/health/TrendBoard.tsx`); plots `JournalCard` on `domain: [-3, 3]` with `ReferenceLine y={0}`, `/±3` headlines, and signed summary notes. Requires `bun run export` after apply.
- `LIFEOS/STATUSLINE/sections/StateRow.ts` — rebased onto v10.0.311.1 (`DIMENSIONS`-driven `rowsByKey`); maps signed ratings (`-3` red · `-2` orange · `-1` yellow · `+1` light green · `+2/+3` green).
- `LIFEOS/TOOLS/HookBridge.ts` — rebased onto v10.0.311.1; excludes evening/morning review dims (`REVIEW_DIMS`) from mid-session nudges and prompts in signed `±3` (zero refused).
- `LIFEOS/SOCRATES/adapters/state.ts` — rebased onto v10.0.311.1 (`nudgedDims()` + `DIMENSIONS` filter); bumps adapter version to `state/1.1.0` with signed slope alarm `-0.75`/week.
- `skills/StateLog/SKILL.md` — rebased onto v10.0.311.1 (keeps `K` stray-keystroke note and automatic `Streak:` sync note); documents signed `±3` grammar, 13-dim protocol table, and Morning/Evening Review intent routing.

### Headless Inference & Bridge Opt-In (5 shadowed stock files)

- `LIFEOS/TOOLS/AgentJob.ts` — rebased onto v10.0.311.1; migrates `runDa()` off retired `~/.local/bin/claude` to `omp-call --local --ephemeral --silent` (`--append-prompt-file` temp file avoiding `E2BIG`, `OMP_BRIDGE_DISABLE=0`, `SIGTERM` → `SIGKILL` timeout cleanup, `omp -p --mode=json` NDJSON parser in `interpretClaudeRun()`, and `env.LIFEOS_BRIDGE = "1"` opt-in for durable work).
- `LIFEOS/TOOLS/HarvestExecutor.ts` — rebased onto v10.0.311.1; 3-line `process.env.LIFEOS_BRIDGE = "1"` opt-in.
- `LIFEOS/TOOLS/MemoryReviewer.ts` — rebased onto v10.0.311.1; `process.env.LIFEOS_BRIDGE = "1"` + `loadReviewModel()` (`USER/CONFIG/memory-review.json` `review_model` pin) wired to all three `inferenceCall` sites (initial, parse-retry, and v10 consolidation-retry).
- `LIFEOS/TOOLS/Inference.ts` — slim MyPAI overlay calling loopback `local-router` (`http://127.0.0.1:21080/v1/chat/completions`) directly via Bun `fetch` with zero `claude` CLI / `claude-shim` spawning; preserves `ModelSlots.withModelSlot` single-slot admission, logical role aliasing (`low`/`haiku` → `tiny`, default → `chat`), explicit bounded `max_tokens` budgets (`1024`/`2048`/`4096`/`8192`), loopback SSRF guard, and `LIFEOS_INFERENCE_DISABLED` kill switch.
- `skills/Prioritize/Tools/Prioritize.ts` — rebased onto v10.0.311.1; drops hardcoded `vendor: "openai", allowVendorFallback: false` in favor of `Inference.ts`'s vendor chain plus optional `cfg.vendor` pin, and attaches `pulseAuthHeaders()` when calling Pulse `:31337`.

### Local STT Transcription (2 shadowed stock files)

- `LIFEOS/TOOLS/ExtractTranscript.ts` — rebased onto v10.0.311.1 (preserving v10 `--language`); delegates HTTP transcription to `lib/LocalTranscribe.ts` with no `openai` SDK dependency.
- `LIFEOS/TOOLS/SplitAndTranscribe.ts` — rebased onto v10.0.311.1 (preserving v10 `--language` + `hasPosixModes()`); delegates chunk transcription to `lib/LocalTranscribe.ts`.

### SessionTree & VIGIL (5 shadowed stock files)

- `LIFEOS/TOOLS/SessionTree.ts` — rebased onto v10.0.311.1 (which absorbed Linux `ps` support upstream); retains only `PI_SESSION_ID` env-tag matching, `omp` harness matching in `selfChain`/`claudePidFor`, and `agent/sessions` transcript probing.
- `LIFEOS/VIGIL/adapters/running.ts` — rebased onto v10.0.311.1 (`REPLAY`, `RexPane`, `TurnVerdict`); treats absent `STATE_DIR` as an empty read on hosts without an active SessionTree writer.
- `LIFEOS/VIGIL/adapters/services.ts` — rebased onto v10.0.311.1; 3-line Linux hook-in delegating to `lib/MyPaiAdapters.ts` (`GET :22085/v1/mypai`) when `MYPAI_GATEWAY_TOKEN` is set.
- `LIFEOS/VIGIL/adapters/services_exit.ts` — rebased onto v10.0.311.1; 3-line Linux hook-in delegating to `lib/MyPaiAdapters.ts` (`GET :22085/v1/mypai`) when `MYPAI_GATEWAY_TOKEN` is set.
- `LIFEOS/VIGIL/adapters/workflows.ts` — rebased onto v10.0.311.1; 3-line hook-in merging `lib/MyPaiAdapters.ts` (`GET :22085/v1/workflows/dags?prefix=lifeos-`) into the Vigil workflow snapshot when `MYPAI_GATEWAY_TOKEN` is set.
- *Retired VIGIL adapters on this Linux/omp install (unshadowed stock):* `achilles.ts`, `jobs.ts`, `overage.ts`, `socrates.ts`, `work.ts`, `workers.ts` have no active producers on this install and are kept stock rather than carrying comment-only shadow forks.

### Security, Evals, Diagnostics, TELOS, Rules & Installer (8 shadowed stock files)

- `LIFEOS/TOOLS/Doctor.ts` — rebased onto v10.0.311.1; updates the `voice` capability probe to resolve canonical `LOCAL_ROUTER_BASE_URL` → `OPENAI_BASE_URL` (stripping trailing `/v1` for `/healthz`, default model fallback `tts`) and verify local `:21080/healthz` TTS (`voice.initialized: true` / `backends.tts`) when `ELEVENLABS_API_KEY` is absent while preserving ElevenLabs checks when configured, and adds the exported `probeHeadlessAgy()` helper + `headless-agy` capability check (`agy-call --probe`, 15s timeout).

- `LIFEOS/TOOLS/SecretCanary.ts` — rebased onto v10.0.311.1; migrates `JOB_DEFAULT`, `JOB_ALLOW`, `TERMINAL`, and `PLAIN_CLAUDE` doors + `launchArgv()` off retired `claude` / `resolveClaudeBin()` to `omp-call --local --ephemeral --silent` (`trace: "omp"`, `readOmpTrace()`, `omp` `message_end`/`tool_execution_end` parsing in `readReach()`, and sandbox-safe `CHILD_ENV_KEEP` preserving `SANDBOX_NAME`/`LOCAL_ROUTER_BASE_URL` while blocking all `.env` secrets), passes job prompts via `0600` temp `--append-prompt-file` (`jobSystemPromptFile()`, cleaned up via `Launch.cleanup` and on process exit, preventing Linux `E2BIG`), tunes the 3 false-alarm patterns in `bypassCheck()`'s `mentions` list, adds `resolveCaseTimeoutMs()` (`SECRET_CANARY_CASE_TIMEOUT_MS`, default `240_000`) + clean `SIGTERM` → `SIGKILL` timeout watchdog, and hardens `refusalSource()`/`readTrace()`/`readOmpTrace()` (`judge_job_prompt_webfetch`).
- `skills/Assay/Tools/EvalRunner.ts` — rebased onto v10.0.311.1; adds `resolveEvalConcurrency()` honoring positive-integer `EVAL_CONCURRENCY` (default `8` upstream-compatible; exported as `1` in `mypai.yml` and eval DAGs to serialize suites cleanly against single-slot Strata `:20080`).

- `LIFEOS/TOOLS/ContextAudit.ts` — rebased onto v10.0.311.1; `scanTbd` ignores `"TBD detection"` and `scanSystemPromptModel` accepts alias-only prompts without dated `claude-opus-*` IDs.
- `LIFEOS/TOOLS/GenerateTelosSummary.ts` — rebased onto v10.0.311.1; `sourceLabel()` emits `TELOS.md § <section>` pointers on unified installs instead of dead `TELOS/<FILE>.md` links.
- `LIFEOS/TOOLS/StateEvidence.ts` — rebased onto v10.0.311.1; fixes `WORK_STATE` to `USER/MEMORY/STATE/work.json` and delegates repo discovery to `lib/EvidenceRoots.ts`.
- `LIFEOS/RULES/Verification.md` — rebased onto v10.0.311.1 (v2.0.4.3, 9 rules); appends the Linux host-translation paragraph naming `omp`'s internal browser + Chrome Native Messaging relay (`omp browser-relay`) as this host's web verifier.
- `skills/LifeOS/Tools/InstallEngine.ts` — rebased onto v10.0.311.1; 3-line hook-in to `lib/DataHomeGitignore.ts` composing host ignore rules on top of stock `USER_DATA_GITIGNORE` (preserving `MEMORY/STATVS/` and `USER_DATA_UPGRADE_RULES`).

---

## Retired Overlay Paths (`v8.761.0` → `v10.0.311.1`: 13 paths retired)

| Retired Path | Disposition | Reason |
| :--- | :--- | :--- |
| `LIFEOS/PULSE/package.json` | Eliminated | Upstream v10 ships `zod ^4.6.7`, `smol-toml ^1.9.1`, `claude-agent-sdk ^0.3.0`. |
| `LIFEOS/TOOLS/InterviewScan.ts` | Eliminated | Upstream v10 landed exact fix (`#2844`: `workModuleEnabled()` via `resolveModules`). |
| `LIFEOS/DOCUMENTATION/LifeosSystemArchitecture.md` | Eliminated | Rewritten upstream for v10 (`CONSTITUTION.md`, `FLEET`, `LOOP`, `REPLAY`, `AEGIS`, `CENSUS`). |
| `hooks/lib/blocker-text.ts` | Eliminated | `BlockerText.hook.ts` derives `trigger` from `hook_event_name` without altering `markSeen(key)` signature. |
| `LIFEOS/VIGIL/adapters/{achilles,jobs,overage,socrates,work,workers}.ts` (6 files) | Eliminated | Comment-only shadows (zero functional diff) that clobbered upstream v10 adapter updates. |
| `LIFEOS/PULSE/Observability/src/app/today/page.tsx` | Relocated | Upstream v10 redrew `/today` and moved check-in UI into `src/app/today/strip.tsx` (`page.tsx` now 100% stock). |
| `LIFEOS/PULSE/Observability/src/components/health/TrendBoard.tsx` | Relocated | Upstream v10 moved component to `src/app/health/TrendBoard.tsx`. |

---

## Adoption Report — New Upstream `v10.0.311.1` Capabilities Worth Adopting / Adapting

1. **Unified Constitution + `StartupContext.ts` (`LIFEOS/CONSTITUTION.md` + `USER/CONFIG/PREFERENCES.md`, `CLAUDE.md` retired):**
   - **Done (Track 4):** Updated `src/mypai/cli/omp_call.py` `_collect_system_prompt()` for clean `v10.0.311.1` cutover — loads `LIFEOS/CONSTITUTION.md`, `USER/PRINCIPAL/PRINCIPAL_IDENTITY.md`, `USER/DIGITAL_ASSISTANT/DA_IDENTITY.md`, and `USER/CONFIG/PREFERENCES.md` in `StartupContext.ts` order with YAML frontmatter stripped and zero legacy `LIFEOS_SYSTEM_PROMPT.md` fallback.
   - **Adopt:** Keep `USER/CONFIG/PREFERENCES.md` as the single principal rules document (migrated from `OPERATIONAL_PREFERENCES.md`) and adopt `StartupContext.ts sizes` / `ceiling` checks to keep turn-one context tight on local KV-cache budgets.
2. **Pulse Health & Static-Asset Integrity (`503` with reason on `/healthz`, relocated config-root serving, 6-group redrawn UI):**
   - **Adopt immediately:** Pulse `/healthz` now verifies Observability assets and returns actionable `503` reasons instead of false-200 blank pages; Pulse serves from its own install dir and adds Linux systemd status reading on the Workflows page.
3. **Hook Token & Latency Reductions (`[prompt_processing] followup_model`, `writable_prefixes`, `SessionEndMaintenance.hook.ts`):**
   - **Adopt:** Configure `[prompt_processing] followup_model = "off"` (or fast local tier) in `LIFEOS_CONFIG.toml` if per-follow-up `PromptProcessing` inference adds unwanted `:21080` contention on interactive turns; 5 separate `SessionEnd` hooks are now consolidated into one `SessionEndMaintenance.hook.ts`.
4. **Memory Integrity & Verification (`MemoryVerify.ts run`, `MemoryReviewer.ts` consolidation retry `#2072` & stale-base preservation, `Review.ts prove`):**
   - **Adopt (Phase 12+ candidate):** Add a nightly Dagu step for `bun LIFEOS/TOOLS/MemoryVerify.ts run` (read-only transcript cross-check) and leverage `LIFEOS/REVIEW/Review.ts prove` for evidence-backed regression proofs.
5. **Security Hardening (`SecretCanary.ts`, `EventLogger` redaction fixes, `MEMORY/STATVS/` gitignore `#2625`, `BashRewrite.hook.ts` fast-scan refusal):**
   - **Adopt:** `BashRewrite.hook.ts`'s `permissionDecision: "deny"` for slow recursive `grep`/`find` works natively via `OmpHooksBridge.ts`; `MEMORY/STATVS/` is now excluded in `DataHomeGitignore.ts` so gitleaks pre-commit stays green; `SecretCanary.ts` can be scheduled periodically to verify zero secret leakage across doors.
6. **Defer / Skip (Not applicable to this single-host local Linux/omp setup):**
   - `FLEET` / Skiff remote macOS VMs, `RELAY` iMessage/Linq worker, ElevenLabs cloud TTS (replaced by local `:21080` Kokoro via `local-speech.ts`), `Fal` hosted media skill (MyPAI prefers local `:21080` media via `mypai-mcp`), and `SubagentRules.hook.ts` / `BashRewrite` `updatedInput` (accepted `omp` bridge gaps; covered by `omp` agent definitions and `LIFEOS_OMP_APPEND_SYSTEM.md`).

---

## Pulse Deduplication Notes (Phase 21 Reconciliation)

Pulse (`:31337`) is fronted behind `mypai-gateway`'s single-origin cookie-only reverse proxy (`/pulse/*`, rejecting Bearer/cloud requests with HTTP `401` and injecting `X-Pulse-Token` server-side):

- **Kept in Pulse (unique LifeOS judgment & state modules):** `telos`, `assay`, `hillclimb`, `errata`, `upgrades`, `socrates`, `vera`, `replay`, `ledger`, `hypotheses`, `gauntlet`, `vigil`, `ask`, and `/hooks/{skill,agent}-guard`.
- **Deduplicated / owned solely by `mypai-gateway`:** Work Board (`#/board`, `WK-*` Postgres SSOT — adopting `OpenLoops` and `WorkRedact` into `src/mypai/gateway/` while retiring LifeOS's GitHub-Issues board and Pulse `/api/work`), Sessions & Telemetry (`#/sessions` + 2-year ISO-week rollups), Unified Chat & Attention (`#/chat`, `/v1/informs`, `/v1/approvals`, `/v1/asks`), Audio/Voice (`/v1/media/*` + Console Audio Dock), and UI Auth (Gateway cookie session).
- **Retired upstream routes (not used on this Linux/MyPAI host):** `/notify*`, `/voice/*`, `/auth/login` (superseded by Gateway `/pulse/*` proxy), `/api/work`, `/api/siri/*`, `/api/voicellm/live/*`, and macOS `VoiceReceiver`.
- **Bounded Local HillClimbing:** Exposed via `workflows/dagu/dags/hillclimb-local.yaml` (`exec-local`, `lifeos=true`, bounded `BUDGET`/`TARGET`/`EXPERIMENT_DIR`, submitting winning held diffs as Gateway `AP-` approvals) while keeping standard `WK-*` Work Board cards free of Assay coupling (adopting only measured-keep + explicit `STOP_REASONS`: `plateau|target|budget|abort|reviewed`).

---

## Privacy (mypai is public-pushable)

Copied tree: **no principal name, no DA personal name, no absolute user paths, no secrets** — verified clean (`0 hits`) by `bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --privacy-scan`.
