# Phase 19 Design Spec — Unified Feedback & Voice Loops, Generalized `(Bio)-Feedback`, Conversational Rituals, Harness Parity & Ops Hygiene

> **Status:** Locked via `/grill-me` (2026-12-24, baseline HEAD `c5c8d9b`) · **Execution Profile:** High-Throughput Swarm (`Wave 0` FigCraft Visual Design Gate for 3 new/updated UI surfaces + `M0` Clean Baseline, Shared Schemas/Config & `feedback_queue` Skeleton → `Wave 1` six strictly disjoint parallel `workspace: "share"` tracks `T1`–`T6` → Coordinator integration (`mypai.yml`, `pyproject.toml`, `make web-build`) → **Tier 2** read-only `security-arch-auditor` gate → Principal-approved live upgrade via `gateway_system_upgrade` → `Wave 2` Live GUI Polish Pass using `mypai-ui-reviewer`, `lifeos-ops` `USER`/`MEMORY`/`.gitignore` hygiene, German TTS A/B listening gate, Live Realtime Audio & `antigravity-gui` sandbox tests, SSOT Docs Sync & Cumulative `Phases 0 → 19` live regression gate).

---

## 1. Objective & Scope

Phase 19 remixes the post-Phase-18 backlog and Phase 17/18 architectural unlocks around **three shared primitives** instead of legacy track silos, executing as a full-spectrum **2-wave sprint** under the active High-Throughput Swarm profile:

1. **Shared Primitive #1 — Unified Visual Feedback / Wish-Queue (`FB-<uuidv7>`):**

    - One shared local queue store under `~/agent-shared/ui-feedback/` (`src/mypai/feedback_queue.py` + `bin/mypai-feedback`), keeping ephemeral UI wishes cleanly outside Gateway Postgres and accessible across host GTK4, `mypai-gateway`, `omp`, and `antigravity-gui`.
    - Uniform producers: native GTK4 `mypai-attention` **"Wish"** button + SNI tray action (reusing host `mypai-capture` portal screenshot + typed or `Ctrl+Alt+Space`-dictated note), Voice-Note inbound routing (`"add to wish queue"`), and direct drop/paste inside the dev-only Antigravity `aux_pane` plugin.
    - Dev-only Antigravity MCP App plugin (`gemini/config/plugins/mypai-ui-reviewer/`, `aux_pane` title `"MyPAI UI Reviewer"`): renders queued wishes + PNG screenshots, provides canvas bounding-box/arrow callout annotations, opens `:22085/ui` / `:21080/ui` in Antigravity's native `browserView` tab (preserving `:22085/ui`'s strict `X-Frame-Options: DENY` and `frame-ancestors 'none'` headers — zero DOM proxy hacks), and flushes accumulated batches into chat via `app.updateModelContext()` / `app.sendMessage()` or promotes items to `non_private` Work Board ideas (`board_create`).

2. **Shared Primitive #2 — Contextual Voice-Note Inbound Queue (`VoiceNoteRouter`):**

    - Reuses Phase 18's decoupled `DictationTranscriptionClient` (`/v1/audio/dictations`: `audio → STT → tiny cleanup`) plus a structured `tiny` JSON classifier (`omp/agent/prompts/voice-note-router.md`) across three producers:
        - **Syncthing mobile flash-sync:** processes **all** audio files dropped into `~/device/inbox` (fixing the single `voice_atts[0]` limit; recursive subfolders such as `~/device/inbox/voice/` supported automatically).
        - **Desktop voice-note capture:** host SNI tray `"Record Voice Note"` / `mypai-attention` action reusing `PipeWireAudioRecorder` + `MediaMuteController` + `DictationTranscriptionClient` and posting to `POST /{v1,ui}/voice-notes` (instead of `Ctrl+V` paste).
        - **Signal voice notes:** remain direct-to-`principal-chat` by default, routing through `VoiceNoteRouter` **only** when an explicit spoken routing cue matches with `confidence: high`.
    - Four canonical target routes: `board` (Work Board `ideas`), `wish` (Shared Primitive #1 `~/agent-shared/ui-feedback/`), `note` (private LifeOS note delegated locally to `session:lifeos-ops`), and `chat` (`principal-chat`, default fallback on low confidence or no cue).
    - Execution policy: **high-confidence auto-file + quiet `low`-urgency `principal-inform` receipt**; low-confidence or ambiguous transcripts fall back cleanly to `principal-chat`.

3. **Shared Primitive #3 — Generalized `(Bio)-Feedback` (Mind/Mood & Body/Pain) + Conversational Rituals:**

    - **Hybrid `$LIFEOS_CWD/USER/STATE/` Storage:** Mind/Mood continues writing exclusively via intact `State.ts` (`log.jsonl` + `current.json`, preserving `-3..+3` no-zero shorthand, statusline, Pulse, and `State.ts mood-md`). Body/Pain writes to sibling `$LIFEOS_CWD/USER/STATE/body.jsonl` (+ derived `body-current.json`) using **WellTrack's exact domain model** (`0–5` intensity scale, explicit `0 = Schmerz Frei` positive state distinct from "no entry", canonical 43 front/back `body_part` IDs such as `back_neck`/HWS, `back_upper_back_middle`/BWS, `back_lower_back_middle`/LWS, `front_head`, optional note, and `05:00` day boundary) for lossless future WellTrack JSON import/export.
    - **Trigger & Viewer UX:** Bind reserved `Left Super + Left Shift + Y` (`SHORTCUT_ID_BIOFEEDBACK = "mypai-biofeedback"`) to trigger an instant on-demand A2UI `(Bio)-Feedback` check-in (`principal-ask`) opening native GTK4 `mypai-attention` directly (also answerable in WebUI `#/attention`). Add cookie-only read-only `BioFeedbackSnapshotReader` (`GET /ui/biofeedback`, `POST /ui/biofeedback/checkin`, non-PII `GET /v1/biofeedback/summary`) surfaced as a sub-tab under `PIM` (`Agenda & Mail | Bio-Feedback`, deep-linkable `#/bio`), keeping `HeaderBar` at **4 clean center nav items**.
    - **Conversational Morning Brief & Evening Review:** Retire & delete static `daily-digest.yaml`. Ship two local DAGs (`morning-brief.yaml` at `08:30` and `evening-review.yaml` at `21:30`, `exec-local`, `lifeos=true`) that gather deterministic + LifeOS context first (`local-pim recap`, `State.ts` + `body-current.json`, pending Work Board ideas, recent `USER/`/`MEMORY/` threads) and hand the assembled context bundle to `session:principal-chat` as the final step so `principal-chat` crafts the natural opener, asks 2–4 morning mood/outlook/self-worth prompts (`SC, E, AU, SE`) or evening reflective prompts curated from `@PsychToonsHQ` YouTube subtitle transcripts, and spawns an on-demand `(Bio)-Feedback` A2UI widget when helpful.

4. **Harness Parity, Total MyPAI Usage Telemetry & Skill Discovery:**

    - **Unified `bin/agy-hook` + Legacy Scraper Purge:** Replace `bin/agy-telemetry-hook` with unified fail-silent `bin/agy-hook` (`SessionStart` + `PreInvocation` → `running`, `Stop` → `completed` token/cost/model upsert + optional AFK long-turn inform) and **retire & delete** `bin/agy-telemetry-hook`, `src/mypai/cli/agy_telemetry.py`, and `ps`-based `antigravity-gui` scraping in `src/mypai/mcp/peers/discovery.py`.
    - **Total MyPAI Token Usage Buckets (`#/sessions`):** Extend `principal_turn_telemetry` retention from `7d` → `30d`, add cookie-only `GET /ui/telemetry/summary?range=24h|7d|30d` (aggregating harness → model → agent input/output/cache tokens, turn counts, and cost), and render a compact `:21080/ui`-style **Total MyPAI Usage** stats bucket strip in `#/sessions`.
    - **Zero-MCP Skill Discovery vs. Hot Skills (`omp`):** Ship `src/omp-extensions/SkillCatalogExtension.ts` using `omp`'s native `ctx.hideSkill()` / `ctx.unhideSkill()` with a declarative `skills.hotSkills` allowlist in `omp/agent/{config,lifeos-config}.yml` (so newly added LifeOS skills default to cold automatically) and one `<2 ms` in-process `find_skills(query)` tool (zero extra MCP servers, automatic subagent propagation).

5. **Phase 17 Automation Unlocks, Voice Expansion & Ops Hygiene:**

    - **Presence-Gated `DecisionEngine`:** Add optional `when_presence: [afk, dnd]` matcher to `DecisionPolicyRule`, enabling `policy-judge` `delegate` (`require_high_confidence: true`) for `low`/`normal` `terminal_escalate` only while AFK/DND, and `advisory` mode for `dagu_hitl` (`risk == high` hard Python floor untouched).
    - **Advisory Work Board `board_merge` Dedup:** Add `board-stage dedup-ideas` (using `local-embedding` cosine similarity + `tiny` confirmation via `omp/agent/prompts/board-dedup.md`) surfacing 1-click duplicate-merge proposals in `#/attention` (never silently auto-merging).
    - **Ops Hygiene & Voice/Sandbox Live Gates:** Idle `journald` spam audit & quiet-default logging fixes across all MyPAI + local-inference units; F-Droid **Marmalade TTS / Thorsten** German voice research & A/B benchmark behind logical `tts` alias (swift cutover only if clear winner over Kokoro, deleting loser); live Wave 2 **GUI Polish Pass** eating our own `mypai-ui-reviewer` dogfood; local `session:lifeos-ops` `USER/`/`MEMORY/`/`.gitignore` hygiene pass; live Realtime Audio (`WS /ui/voice/realtime` + VAD + barge-in) test; and gated live `antigravity-gui` sandbox + auto-approval test.

**Explicitly Deferred to Phase 20 / Parked:** `storytold/craft-anything` (pure optional R&D), A2A protocol, MkDocs → Zensical migration, `Cloudflare/clef-2`, optional AUR builds (`parakeet.cpp`, `pocket-tts.cpp-git`, model benchmarks).

---

## 2. Upfront Architecture & Trust-Boundary Review (Step 1 Gate)

Phase 19 adds **zero** new systemd services, **zero** new network listeners, and **zero** new sandbox capabilities for confined runtime services. Because it touches six trust-sensitive surfaces, every invariant below is locked upfront and verified by a mandatory **Tier 2 read-only `security-arch-auditor` gate** after Wave 1 merge and **before** Step 4 live cutover:

| Boundary / Surface | Phase 19 Delta | Confinement & Security Invariant |
| :--- | :--- | :--- |
| **Shared Visual Wish-Queue (`~/agent-shared/ui-feedback/`) & `mypai-ui-reviewer` (`T2`)** | Local JSON + PNG queue shared across host GTK4, `mypai-gateway`, `omp`, and dev-only Antigravity `aux_pane` plugin (`gemini/config/plugins/mypai-ui-reviewer/`). | **Zero CSP weakening:** `:22085/ui` keeps `X-Frame-Options: DENY` and `frame-ancestors 'none'` untouched — `mypai-ui-reviewer` never embeds `:22085/ui` in an iframe and never runs a header-stripping proxy (opens live URLs only via Antigravity's native `toggle-aux-pane` `browserView`). Queue root is strictly contained to `~/agent-shared/ui-feedback/` with `realpath()` traversal rejection, `0700`/`0600` modes, and size/format validation on PNG crops. Never store private `USER`/`MEMORY`/`PIM` data in the shared wish queue. `mypai-ui-reviewer` stays dev-only under `gemini/config/plugins/` (never added to `omp/agent/mcp.json` or the 4 core runtime MCP servers). |
| **Contextual Voice-Note Inbound Queue (`T1`, `T2`)** | `POST /{v1,ui}/voice-notes`, Syncthing multi-audio ingestion, and desktop `"Record Voice Note"` action. | **Same host-only dictation invariant as Phase 18:** Desktop microphone capture (`PipeWireAudioRecorder` + `MediaMuteController`) MUST ONLY be initiated locally from host SNI tray / GTK4 `mypai-attention` — never callable over `desktop-bridge.sock` or `/v1/*` by sandboxed agents; temp WAV files live strictly in `0700` `$XDG_RUNTIME_DIR/mypai/dictation/` and unlink in `finally:`. **Privacy-safe routing:** `board` cards created from voice notes default to `privacy_scope: private_required` until `intake-local` classifies them; `note` writes route strictly locally via `session:lifeos-ops` (never cloud); `wish` route strips/refuses private LifeOS path cues and logs an audit event. Prompt injection guard: `tiny` classifier parses strict JSON schema with allowlisted enum `route in {board, wish, note, chat}` and `confidence in {high, medium, low}`; any parse failure or non-`high` confidence falls back safely to `chat`. |
| **Cookie-Only `(Bio)-Feedback` Snapshot Reader (`T1`, `T3`, `T4`)** | `BioFeedbackSnapshotReader` reading `$LIFEOS_CWD/USER/STATE/{current.json,log.jsonl,body-current.json,body.jsonl}` for `GET /ui/biofeedback` and `POST /ui/biofeedback/checkin`. | **Strict `PimSnapshotReader` privacy split:** `GET /ui/biofeedback` and `POST /ui/biofeedback/checkin` MUST require an authenticated UI session cookie + CSRF/same-origin check (returning `401` on Bearer tokens — cloud `PRINCIPAL_GATEWAY_TOKEN` holders can NEVER read mood/pain ratings or notes). `GET /v1/biofeedback/summary` returns strictly non-PII staleness/last-checkin counts only. Reader is strictly read-only (`(st_mtime_ns, st_size)` cache, zero subprocesses, zero writes); all state mutations happen locally through LifeOS (`State.ts` / `BioFeedback.ts`) after Principal submits the A2UI `principal-ask` form. |
| **Presence-Gated `DecisionEngine` & `board_merge` Dedup (`T1`)** | Adds `when_presence: [afk, dnd]` policy matcher (`terminal_escalate` `low`/`normal` delegate, `dagu_hitl` advisory) and `board-stage dedup-ideas`. | **Hard Python floor unchanged:** `risk_level == "high"` can NEVER run in `delegate` mode regardless of presence or YAML config. `when_presence` fails closed: if presence state is unknown/stale, `when_presence` does NOT match (`human_only` fallback). `policy-judge` remains strictly local (`read,grep,glob` only, `require_high_confidence: true`). `board-stage dedup-ideas` is strictly advisory — NEVER executes `board_merge` automatically; every merge requires explicit Principal approval and enforces existing atomic same-lane + `409` privacy guards. |
| **Unified `bin/agy-hook` & Total Telemetry (`T1`, `T5`)** | Wires `SessionStart`, `PreInvocation`, and `Stop` in `gemini/config/hooks.json`; adds `GET /ui/telemetry/summary`. | **Zero prompt/text exfiltration:** `bin/agy-hook` reads strictly numeric token/size/model/timing fields and short non-secret titles — never prompt text, tool outputs, or transcripts — and fails silent (`exit 0`) when `AGY_EPHEMERAL=1` or Gateway is unreachable. `GET /ui/telemetry/summary` is strictly cookie-only (`401` on Bearer) and uses parameterized SQL queries with allowlisted `range in {24h, 7d, 30d}`. |
| **Skill Discovery & LifeOS Hygiene (`T5`, Wave 2)** | `SkillCatalogExtension.ts` (`omp`) and Wave 2 `lifeos-ops` `USER`/`MEMORY`/`.gitignore` cleanup. | `SkillCatalogExtension.ts` runs strictly in-process inside `omp` over already-discovered local skill metadata (zero network, zero shell execution). LifeOS `USER/`/`MEMORY/` hygiene executes strictly through local `session:lifeos-ops` via `peers-mcp` with Principal approval and dereferenced backup per [LifeOS Upgrade Runbook](../lifeos-upgrade-runbook.md) (`~/agent-private/lifeos` stays kernel-unmounted in cloud harnesses). |

---

## 3. Locked Subsystem Contracts

### 3.1 Wave 0 FigCraft Visual Design Gate (`scratch/phase19-wireframes/`)

Before launching Wave 1 UI implementation (`T2` / `T3`), generate `.figcraft` wireframes and 2× PNG renders via `/usr/bin/figcraft-cli` for Principal visual sign-off covering all 3 new/updated UI surfaces:

1. **PIM + `(Bio)-Feedback` Sub-Tabs (`#/pim` / `#/bio`, Light + Dark):** Segmented sub-tab header (`Agenda & Mail | Bio-Feedback`), 1-click **"Start Check-In"** button, compact Mind/Mood freshness & `-3..+3` trend ramp, WellTrack Body/Pain `0–5` / `Schmerz Frei` summary cards + recent chronological log (zero bespoke Mood DB clutter, `HeaderBar` stays at 4 center items).
2. **Sessions & Total MyPAI Usage Strip (`#/sessions`, Light + Dark):** Compact top bucket bar (`24h | 7d | 30d` toggle, Total Tokens / Cache Read / Turns / Est. Cost cards, grouped `Harness → Model → Agent` breakdown matching `:21080/ui` visual grammar) above the existing active/finished sessions and Flat/Call-Tree table.
3. **`mypai-ui-reviewer` `aux_pane` MCP App (Light + Dark):** Docked side-pane layout showing accumulated `FB-` wish list + thumbnails, interactive canvas screenshot viewer with rectangle/arrow callout drawing & note editor, `"Open in Browser Pane"` button (`browserView`), and bottom batch action bar (`Attach Context Pills` / `Send Batch to Chat` / `Create Board Idea` / `Clear Resolved`).

---

### 3.2 `M0` Clean Baseline & Shared Foundations (Single-Threaded)

Landed cleanly on `c5c8d9b` before launching Wave 1 parallel `/swarm` workers:

1. **Shared Wish-Queue Schema & Store (`src/mypai/feedback_queue.py`, `bin/mypai-feedback`):**

    - Canonical root: `~/agent-shared/ui-feedback/` (overrideable via `MYPAI_FEEDBACK_DIR` for hermetic tests), containing `items.json` (atomic temp-file + `os.replace`, `0600`) and `images/<id>.png` (`0600`, directory `0700`).
    - Entity ID prefix: **`FB-<uuidv7>`** (`new_feedback_id()` in `src/mypai/ids.py`).
    - Item schema (`FeedbackItem`): `id`, `created_at`, `source` (`gtk4 | tray | voice | reviewer | cli`), `surface` (`webui | router-ui | gtk4 | tray | desktop | other`), `route` (optional hash/URL hint), `theme` (`light | dark | unknown`), `title`, `note`, `image_path` (relative `images/<id>.png`, traversal-checked), `annotations` (list of `{kind: "rect" | "arrow", x, y, w, h, label}` normalized `0..1` coordinates), `status` (`open | sent | promoted`), `board_card_id` (optional `WK-*`).

2. **Shared Gateway Config & Schemas (`config/gateway.yml`, `src/mypai/gateway/config.py`, `src/mypai/gateway/schemas.py`):**

    - `telemetry.retention_days: 30` (replacing hardcoded 7-day prune TTL).
    - `biofeedback:` (`enabled: true`, `state_dir: $LIFEOS_CWD/USER/STATE`, `day_start: "05:00"`).
    - `voice_notes:` (`enabled: true`, `auto_file_min_confidence: high`, `signal_explicit_cue_only: true`, `default_board_privacy: private_required`).
    - `decisions.policies[].when_presence: list[Literal["active", "afk", "dnd", "mobile"]] | null` (optional presence predicate, default `null` = any presence).
    - Shared Pydantic response/request models: `VoiceNoteIngestRequest`, `VoiceNoteIngestResponse`, `BioFeedbackSummaryResponse`, `BioFeedbackUiSnapshotResponse`, `TelemetrySummaryResponse`, `TelemetryUsageBucket`, `BoardDedupProposal`.

3. **Prompt SSOT Skeletons (`omp/agent/prompts/`):**

    - `voice-note-router.md` — strict JSON schema prompt classifying `{route, confidence, title, cleaned_body, project_hint}` and stripping trailing spoken routing cues.
    - `morning-brief.md` — conversational Morning Brief opener template (includes `SC, E, AU, SE` prompts + optional A2UI check-in trigger guidance).
    - `evening-review.md` — conversational Evening Review opener template (populated with `@PsychToonsHQ`-curated reflective prompts in `T4`).
    - `board-dedup.md` — structured JSON duplicate-idea verifier (`is_duplicate`, `confidence`, `recommended_target_id`, `reason`).

---

### 3.3 Shared Primitive #1 — Unified Visual Feedback / Wish-Queue (`T2`)

1. **GTK4 `mypai-attention` & SNI Tray Integration (`src/mypai/desktop/attention_gui.py`, `tray.py`, `bridge.py`):**

    - Add a compact **"Wish"** header button in GTK4 `mypai-attention` and a **"Capture UI Wish"** action in the SNI symbolic tray menu.
    - Flow: invokes host `mypai-capture` (`org.freedesktop.portal.Screenshot`, interactive region/window grab) → opens a lightweight GTK4 Wish dialog showing the captured thumbnail, surface selector (`webui | router-ui | gtk4 | tray | desktop`), and compact note entry supporting both typing and `Ctrl+Alt+Space` dictation → atomically saves `FB-<uuidv7>` + PNG into `~/agent-shared/ui-feedback/` with a quiet confirmation toast.
    - Also add **"Record Voice Note"** in the SNI tray menu (and compact mic button in `mypai-attention`) reusing `PipeWireAudioRecorder` + `MediaMuteController` + `DictationTranscriptionClient` and posting to `POST /v1/voice-notes` (authenticated via host `callback.token` / Gateway token, strictly local-initiated).

2. **Dev-Only Antigravity MCP App Plugin (`gemini/config/plugins/mypai-ui-reviewer/`):**

    - Standard plugin layout: `plugin.json`, `mcp_config.json`, `bin/mypai-ui-reviewer` (Python MCP server over `mcp` SDK + bundled single-file HTML/TS UI resource `ui://mypai-ui-reviewer/app.html` with MIME `text/html;profile=mcp-app`).
    - Entrypoint: `aux_pane` (`title: "MyPAI UI Reviewer"`, `hideFloatingComposer: true`), zero `frameDomains` needed (uses `com.google.antigravity/toggle-aux-pane` with `tabType: "browserView"` to open `:22085/ui`, `:21080/ui`, or `:5173/ui` cleanly in Antigravity's native browser tab!).
    - App-only tools (`visibility: ["app"]`): `list_wishes`, `get_wish_image` (returns base64 PNG for canvas rendering), `save_annotations`, `add_wish_from_drop`, `delete_wish`, `mark_wishes_sent`, `promote_to_board` (calls Gateway `POST /v1/board/cards` as `non_private` idea and stamps `board_card_id`).
    - Batch flush: formats all selected open wishes into structured Markdown + `resource_link`s to the annotated PNG files (rendering flattened annotated PNGs on demand so the model sees drawn boxes/arrows directly!) and pushes them via `app.updateModelContext()` (labelled context pills) or `app.sendMessage()`.

---

### 3.4 Shared Primitive #2 — Contextual Voice-Note Inbound Queue (`T1`)

1. **Unified `VoiceNoteRouter` (`src/mypai/gateway/voice_notes.py`):**

    - Accepts either raw audio (transcribed via `local-router` `POST /v1/audio/dictations`, reusing the exact Phase 18 seam) or an already-cleaned transcript from desktop capture (`POST /{v1,ui}/voice-notes`).
    - Calls `local-router` `tiny` model with strict JSON schema (`omp/agent/prompts/voice-note-router.md`) returning `{route: "board"|"wish"|"note"|"chat", confidence: "high"|"medium"|"low", title: str, cleaned_body: str, project_hint: str | null}`.
    - Dispatch rules:
        - `confidence == "high"` and `route == "board"`: creates a Work Board `idea` (`privacy_scope: private_required`, `source: "voice-note"`), sends quiet `low`-urgency inform (`🎙️ Voice note → Work Board (WK-xxxx): <title>`).
        - `confidence == "high"` and `route == "wish"`: appends text-only `FB-<uuidv7>` item (`source: "voice"`) to `~/agent-shared/ui-feedback/` (refusing private path tokens), sends quiet `low`-urgency inform (`🎙️ Voice note → UI Wish Queue (FB-xxxx): <title>`).
        - `confidence == "high"` and `route == "note"`: dispatches asynchronously to local `session:lifeos-ops` to file under LifeOS `USER/`/`MEMORY/`/project note (`project_hint`), sends quiet `low`-urgency inform.
        - Otherwise (`route == "chat"` or `confidence != "high"` or classifier error): forwards `cleaned_body` straight to `principal-chat`.

2. **Syncthing & Signal Integration (`src/mypai/gateway/inbound.py`):**

    - `_handle_syncthing_files`: iterates over **all** `voice_atts` (no longer dropping `voice_atts[1:]`) and routes each through `VoiceNoteRouter` (preserving `~/device/inbox` and any subfolder like `~/device/inbox/voice/`).
    - Signal `_handle_voice_note`: passes through `VoiceNoteRouter(signal_explicit_cue_only=True)` — only diverts to `board`/`wish`/`note` when an explicit routing cue matches with `confidence == "high"`; all normal conversational voice notes continue straight into `principal-chat`.

---

### 3.5 Shared Primitive #3 — Generalized `(Bio)-Feedback` & Conversational Rituals (`T1`, `T2`, `T3`, `T4`)

1. **WellTrack-Compatible Body/Pain Journal & Unified LifeOS Skill (`T4`):**

    - Canonical WellTrack pain taxonomy embedded in `src/omp-lifeos-overlay/LIFEOS/TOOLS/BioFeedback.ts` (and mirrored in `src/mypai/gateway/biofeedback.py` for read-only display):
        - **Intensity scale (`0–5`):** `0` = *Schmerz Frei* (explicit positive entry), `1` = *Leicht*, `2` = *Unangenehm*, `3` = *Stark*, `4` = *Fürchterlich*, `5` = *Vernichtend*.
        - **Canonical `body_part` IDs:** all 43 front/back IDs from WellTrack (`front_head`, `back_neck`/HWS, `back_upper_back_middle`/BWS, `back_lower_back_middle`/LWS, shoulders, limbs, etc.) grouped cleanly into quick-pick anatomical regions for A2UI forms.
        - **Storage:** append-only `$LIFEOS_CWD/USER/STATE/body.jsonl` (each line: `{ts, day, kind: "pain_free" | "pain", entries: [{body_part, label, level}], note, source}`) + derived `$LIFEOS_CWD/USER/STATE/body-current.json` (using `05:00` WellTrack day boundary) + `BioFeedback.ts export-welltrack` helper for lossless WellTrack JSON compatibility.
        - **Mind/Mood:** delegates strictly to existing `State.ts log` / `State.ts reset` (`log.jsonl` + `current.json` untouched).
    - **On-demand A2UI Check-In (`BioFeedback.ts checkin` + `src/omp-lifeos-overlay/skills/BioFeedback/SKILL.md`):**
        - Generates a compact `UiSurface` (`a2ui/0.8`) check-in card via `principal-ask` offering Mind/Mood quick ratings (`-3..+3`, zero excluded), Body **"Schmerz Frei"** toggle or region + `1–5` pain intensity picker, and optional verbatim note.
        - Commits Mind ratings via `State.ts log` and Body entries via `BioFeedback.ts log-body` cleanly on response.

2. **Gateway Read-Only Reader & Shortcut (`T1`, `T2`, `T3`):**

    - `src/mypai/gateway/biofeedback.py` (`BioFeedbackSnapshotReader`): zero-LLM, mtime-cached read-only reader of `$LIFEOS_CWD/USER/STATE/{current.json,log.jsonl,body-current.json,body.jsonl}` mirroring `PimSnapshotReader`:
        - `GET /ui/biofeedback` (cookie-only, `401` on Bearer): latest Mind/Mood freshness & 14-day history + Body/Pain `0–5` / `Schmerz Frei` 14-day log & active regions.
        - `POST /ui/biofeedback/checkin` (cookie + CSRF): triggers local `BioFeedback.ts checkin` asynchronously (non-blocking) to post an A2UI `principal-ask`.
        - `GET /v1/biofeedback/summary` (Bearer-safe): strictly non-PII `available`, `last_mind_at`, `last_body_at`, `stale_dimensions_count`.
    - `shortcuts.py` / `hotkey_setup.py` / `bridge.py`: register `SHORTCUT_ID_BIOFEEDBACK = "mypai-biofeedback"` on **`Left Super + Left Shift + Y`** (`LOGO+SHIFT+y` / `<Super><Shift>y`), triggering an instant on-demand `(Bio)-Feedback` A2UI check-in and focusing GTK4 `mypai-attention` directly.
    - `web/src/components/PimView.svelte` + `BioFeedbackPanel.svelte`: segmented top sub-tabs (`Agenda & Mail | Bio-Feedback`, deep-linkable via `#/bio` and `#/pim`), keeping `HeaderBar` at **4 center items**. Use consistent **English** UI labels (`0 Pain-Free`, `1 Mild`, `2 Uncomfortable`, `3 Severe`, `4 Horrible`, `5 Excruciating`; English region titles alongside canonical WellTrack `body_part` IDs) across WebUI and A2UI while preserving lossless WellTrack JSON schema compatibility underneath.

3. **Conversational Morning Brief & Evening Review + `@PsychToonsHQ` Prep (`T4`):**

    - **Prep task (`@PsychToonsHQ`):** During `T4`, use a subagent (`yt-dlp` / transcript extraction) to extract and analyze subtitle transcripts from `https://www.youtube.com/@PsychToonsHQ`, distilling a curated set of warm, grounded, non-preachy reflection prompts into `omp/agent/prompts/evening-review.md` (and LifeOS reference notes).
    - **Morning Brief (`workflows/dagu/dags/morning-brief.yaml`, `08:30`, `exec-local`, `lifeos=true` — retiring & deleting `daily-digest.yaml`):**
        1. `fetch_pim_context`: deterministic `local-pim recap --style detailed --mail-limit 10` (0 LLM).
        2. `fetch_state_and_ideas`: deterministic `State.ts current --json` + `BioFeedback.ts current --json` + `board-stage list-ideas` (0 LLM).
        3. `open_morning_conversation`: hands the assembled context bundle + `omp/agent/prompts/morning-brief.md` directly to `session:principal-chat` (`POST /v1/chat/turns` with `source="workflow:morning-brief"`) so `principal-chat` opens the morning conversation, includes 2–4 morning mood/outlook/self-worth prompts (`SC, E, AU, SE`), and offers an on-demand `(Bio)-Feedback` A2UI widget when helpful.
    - **Evening Review (`workflows/dagu/dags/evening-review.yaml`, `21:30`, `exec-local`, `lifeos=true`):**
        1. `gather_day_context`: deterministic daily summary (`State.ts current --json`, `BioFeedback.ts current --json`, today's completed Board cards / gateway activity summary, `local-pim recap --style brief`).
        2. `open_evening_conversation`: hands the assembled day context + `@PsychToonsHQ`-curated `omp/agent/prompts/evening-review.md` directly to `session:principal-chat` (`POST /v1/chat/turns` with `source="workflow:evening-review"`), which opens a warm reflective conversation, asks engaging evening reflection prompts (e.g. good moments), and triggers an on-demand `(Bio)-Feedback` A2UI check-in when appropriate.

---

### 3.6 Harness Parity (`bin/agy-hook`), Total Telemetry Stats & Skill Discovery (`T1`, `T3`, `T5`)

1. **Unified `bin/agy-hook` & Legacy Scraper Retirement (`T5`):**

    - Replace `bin/agy-telemetry-hook` + `src/mypai/cli/agy_telemetry.py` with **`bin/agy-hook`** + **`src/mypai/cli/agy_hook.py`**, wired in `gemini/config/hooks.json` across three events:
        - `SessionStart`: upserts `CL-<conversation_id>` (`status: "running"`, `harness_call: "agy:interactive"`, `title`, `resolved_model`).
        - `PreInvocation`: refreshes `CL-<conversation_id>` to `status: "running"` at the start of every interactive turn so multi-turn conversations accurately light up green in `#/sessions` and `HeaderBar`.
        - `Stop`: reads strictly numeric token/size/model/cost fields from `transcriptPath` (`PLANNER_RESPONSE` sums, zero prompt/text reads), upserts `status: "completed"`, and optionally emits a `low`-urgency `principal-inform` when a turn ran longer than a configurable threshold (`>= 60 s`) while the Principal is AFK/mobile.
    - **Immediate legacy deletion:** Delete `bin/agy-telemetry-hook`, `src/mypai/cli/agy_telemetry.py`, and remove `ps`-based `/opt/Antigravity/antigravity` scraping (`antigravity-gui` synthetic host process entry) from `src/mypai/mcp/peers/discovery.py` and `src/mypai/mcp/peers/policy.py` (keeping `lifeos-pulse` health probe intact; live Antigravity bridge stays registered natively via `daemon.sock`).

2. **Total MyPAI Token Usage Buckets (`T1`, `T3`):**

    - Extend `principal_turn_telemetry` retention prune TTL from `7d` → `30d` (`config/gateway.yml` `telemetry.retention_days: 30`).
    - Add cookie-only `GET /ui/telemetry/summary?range=24h|7d|30d` aggregating `principal_turn_telemetry` into:
        - Global totals (`turns`, `input_tokens`, `output_tokens`, `cache_read_tokens`, `total_tokens`, `cost_usd`, `avg_duration_ms`).
        - Hierarchical buckets (`harness` → `model` → `agent/source`), sorted descending by total tokens.
    - Render a compact **Total MyPAI Usage** strip (`24h | 7d | 30d` segmented switch + KPI pills + collapsible `Harness → Model → Agent` table matching `:21080/ui` visual grammar) at the top of `#/sessions` (`web/src/components/SessionsView.svelte`).

3. **Zero-MCP Skill Discovery vs. Hot Skills (`T5`):**

    - Add `src/omp-extensions/SkillCatalogExtension.ts` (plus unit tests in `src/omp-extensions/tests/`):
        - Reads declarative `skills.hotSkills` allowlist from `~/.omp/agent/config.yml` / `lifeos-config.yml` (e.g., `mypai`, `sandbox-ctl`, `local-pim`, `StateLog`, `BioFeedback`, `chat-history-recall`, `german`, `review-work`, `systematic-debugging`, `system-prompts`).
        - On `session_start`, hides every discovered skill not in `hotSkills` via `ctx.hideSkill(name)` (so new LifeOS skills default to cold automatically on upgrades and subagents inherit `hiddenSkills` cleanly).
        - Registers one `<2 ms` in-process tool **`find_skills(query, limit=8)`** searching all loaded skill names, descriptions, and trigger phrases, returning matching `skill://<name>` handles and optionally unhiding the top match via `ctx.unhideSkill(name)`.

---

### 3.7 Phase 17 Automation Unlocks, Voice Benchmark & `journald` Hygiene (`T1`, `T3`, `T6`)

1. **Presence-Gated `DecisionEngine` (`T1`):**

    - Add optional `when_presence: list[str] | null` field on `DecisionPolicyRule` (`src/mypai/gateway/config.py` + `decisions.py`), evaluated fail-closed against live `PresenceSnapshot` (`afk`, `dnd`, `mobile`, `active`).
    - Update `config/gateway.yml` `decisions.policies`:
        - `terminal_escalate` (`approval` & `ask`, `risk_levels: [low, normal]`): add AFK/DND rule (`when_presence: [afk, dnd]`, `mode: delegate`, `judge: policy-judge`, `require_high_confidence: true`, `require_cited_rule_for_ask: true` on `ask`) ahead of the default `human_only` fallback when active at keyboard.
        - `dagu_hitl` (`dag_name: "*"`, `risk_levels: [low, normal]`): switch to `mode: advisory`, `judge: policy-judge` (attaches structured advisory note without auto-completing).
        - Hard Python floor (`risk_level == "high"` → `human_only`) remains inviolable.

2. **Advisory Work Board `board_merge` Dedup (`T1`, `T3`):**

    - Add `board-stage dedup-ideas` (callable from `morning-brief.yaml` or on demand): fetches open same-lane `ideas`, computes cosine similarity via `local-router` `embedding` alias, confirms candidate pairs (`>= 0.84` cosine) with `tiny` JSON verifier (`omp/agent/prompts/board-dedup.md`), and posts an actionable `principal-ask` (`source: "board:dedup"`, metadata `{source_id, target_id}`) so clicking **Approve Merge** in `#/attention` executes atomic `POST /ui/board/cards/{target_id}/merge` (with existing `409` privacy guard).

3. **Idle `journald` Spam Audit & Quiet Defaults (`T6`):**

    - Audit every MyPAI & local-inference service (`mypai-gateway`, `mypai-desktop-bridge`, `mypai-dagu*`, `mypai-signal-cli`, `local-router`, `local-*`) for noisy idle `INFO` logs (periodic polls, SSE keepalives, benign reconnects, routine HTTP health checks).
    - Demote routine idle chatter to `DEBUG`, ensure `LOG_LEVEL=INFO` (or `--debug` / `MYPAI_DEBUG=1`) is cleanly opt-in across units, and add a unit/regression assertion verifying quiet-state log hygiene.

4. **German TTS Evaluation — F-Droid Marmalade TTS / Thorsten vs. Kokoro (`T6` + Wave 2 A/B Gate):**

    - Inspect F-Droid **Marmalade TTS** (and its **Thorsten** German voice architecture/models — e.g. Piper/Sherpa-ONNX Thorsten VITS/medium/emotional variants) and build a reproducible benchmark script (`tools/benchmarks/bench_tts_de.py`) evaluating RTF, CPU/RAM footprint, and German prosody/WER against current `kokoro-onnx` behind Phase 17's logical `tts` alias.
    - **Wave 2 Decision Gate:** Present rendered German audio samples + metrics to the Principal. Per Playbook swift-cutover rule, cut over to the winner cleanly if it beats Kokoro decisively (retiring any losing wrapper/config immediately), or keep Kokoro and drop prototype configs cleanly.

---

## 4. Wave Topology & Strictly Disjoint File Ownership

### Execution Sequence

```mermaid
flowchart LR
    W0["Wave 0<br/>FigCraft Wireframes<br/>3 UI surfaces -> Sign-off"] --> M0["M0 Baseline<br/>Schemas, config, feedback_queue<br/>& prompt skeletons -> Commit"]
    M0 --> W1["Wave 1 (/swarm)<br/>T1–T6 Disjoint Parallel<br/>workspace: share"]
    W1 --> T2G["Coordinator Merge<br/>mypai.yml, web-build<br/>+ Tier 2 Security Audit"]
    T2G --> W2["Wave 2 Live Cutover<br/>/v1/system/upgrade, GUI Polish,<br/>lifeos-ops Hygiene, TTS/RT/Sandbox,<br/>Docs & Phases 0->19 Gate"]
```

### Strictly Disjoint Ownership Table (Wave 1)

Every editable file belongs to **at most one** worker in Wave 1. Shared integration files (`mypai.yml`, `local-inference.yml`, `pyproject.toml`, `mkdocs.yml`, `AGENTS.md`, `docs/todo.md`, `docs/history.md`, `docs/naming-and-contracts.md`, `web-dist/`) are **Coordinator-only** between waves.

| Track | Model | Owns (`You own`) | Explicitly Forbidden (`Do NOT touch`) |
| :--- | :--- | :--- | :--- |
| **`M0` (Pre-Wave, Single-Threaded)** | **Neon High** | `src/mypai/ids.py`, `src/mypai/feedback_queue.py`, `bin/mypai-feedback`, `config/gateway.yml`, `src/mypai/gateway/config.py`, `src/mypai/gateway/schemas.py`, `omp/agent/prompts/{voice-note-router,morning-brief,evening-review,board-dedup}.md`, `tests/unit/test_feedback_queue.py` | Wave 1 feature implementations |
| **`T1` — Gateway Core (`VoiceNoteRouter`, `BioFeedbackSnapshotReader`, `DecisionEngine`, `board_merge` Dedup, Telemetry Summary)** | **Neon High** | `src/mypai/gateway/{voice_notes,biofeedback,decisions,inbound,telemetry,board_db,app,context}.py`, `src/mypai/gateway/routes/{ui,voice,telemetry,principal_io}.py`, `src/mypai/cli/board_stage.py`, `tests/test_voice_notes.py`, `tests/test_biofeedback_reader.py`, `tests/test_decisions*.py`, `tests/test_telemetry_summary.py`, `tests/test_board_dedup.py` | `src/mypai/desktop/*`, `web/*`, `workflows/dagu/*`, `src/omp-extensions/*`, `gemini/*`, `src/mypai/mcp/peers/*`, `mypai.yml` |
| **`T2` — Desktop UX, `Super+Shift+Y` & `mypai-ui-reviewer` `aux_pane` Plugin** | **Neon High** | `src/mypai/desktop/{attention_gui,tray,shortcuts,hotkey_setup,bridge}.py`, `gemini/config/plugins/mypai-ui-reviewer/**`, `tests/unit/test_{attention_gui,tray,shortcuts,hotkey_setup,mypai_ui_reviewer}.py` | `src/mypai/gateway/*`, `web/*`, `workflows/dagu/*`, `src/omp-extensions/*`, `gemini/config/hooks.json`, `mypai.yml` |
| **`T3` — Svelte 5 WebUI (`PIM \| Bio-Feedback`, `#/sessions` Total Usage, Dedup UX, Collapsible Board Queues)** | **Helium High / Flash** | `web/src/**`, `web/tests/**` (incl. per-queue collapse/expand toggle on every Work Board Kanban column) | `src/mypai/*`, `workflows/dagu/*`, `src/omp-extensions/*`, `gemini/*`, `mypai.yml` |
| **`T4` — Conversational Rituals, `(Bio)-Feedback` LifeOS Skill & `@PsychToonsHQ` Prep** | **Neon High** | `src/omp-lifeos-overlay/LIFEOS/TOOLS/BioFeedback.ts`, `src/omp-lifeos-overlay/skills/BioFeedback/**`, `src/omp-lifeos-overlay/MANIFEST.md`, `workflows/dagu/dags/{morning-brief,evening-review}.yaml` (and deleting `daily-digest.yaml`), `omp/agent/prompts/{morning-brief,evening-review}.md`, `src/mypai/mcp/workflow.py` (private DAG list update), `tests/test_biofeedback_skill.py`, `tests/test_workflow_mcp.py` | `src/mypai/gateway/*`, `src/mypai/desktop/*`, `web/*`, `src/omp-extensions/*`, `gemini/*`, `mypai.yml` |
| **`T5` — `SkillCatalogExtension`, Unified `bin/agy-hook` & Legacy Scraper Retirement** | **Neon High** | `src/omp-extensions/SkillCatalogExtension.ts`, `src/omp-extensions/tests/SkillCatalogExtension.test.ts`, `omp/agent/{config,lifeos-config}.yml`, `bin/agy-hook`, `src/mypai/cli/agy_hook.py` (and deleting `bin/agy-telemetry-hook`, `src/mypai/cli/agy_telemetry.py`), `gemini/config/hooks.json`, `src/mypai/mcp/peers/{discovery,policy}.py`, `tests/test_agy_hook.py`, `tests/unit/test_peers_discovery.py` | `src/mypai/gateway/*`, `src/mypai/desktop/*`, `web/*`, `workflows/dagu/*`, `mypai.yml` |
| **`T6` — Idle `journald` Hygiene & Marmalade/Thorsten German TTS Benchmark** | **Helium High / Flash** | `src/mypai/inference/{router,voice_realtime}.py` (logging levels only), `src/mypai/desktop/dbus_backend.py` (logging levels only), `src/mypai/gateway/channels/{signal,syncthing}.py` (logging levels only), `tools/benchmarks/bench_tts_de.py`, `docs/inference/voice-audio.md` (TTS eval notes), `tests/unit/test_log_hygiene.py` | `src/mypai/gateway/{voice_notes,biofeedback,decisions,inbound,telemetry,routes/*}`, `src/mypai/desktop/{attention_gui,tray,shortcuts,bridge}.py`, `web/*`, `mypai.yml`, `local-inference.yml` |
| **Coordinator (Integration + Wave 2)** | **Neon High** | `mypai.yml` (`bin/mypai-feedback`, `bin/agy-hook`, retiring `bin/agy-telemetry-hook`, `gemini/config/plugins/mypai-ui-reviewer/` install), `pyproject.toml`, `submodules/aur-packages/mypai-git/PKGBUILD`, `mkdocs.yml`, `docs/{naming-and-contracts,principal-gateway,gateway-reference,services,omp-runtime,e2e-testing,history,todo}.md`, Wave 2 live GUI polish pass, `lifeos-ops` hygiene coordination, TTS/Realtime/Sandbox live gates | Runs `make all && make docs` at every merge boundary; spawns Tier 2 `security-arch-auditor` before live cutover |

---

## 5. Legacy & Dead-Code Purge Checklist (Step 3 → 4 Merge Gate)

The Coordinator rejects any Wave 1 merge that leaves any retired path or shim behind:

- [ ] `bin/agy-telemetry-hook` and `src/mypai/cli/agy_telemetry.py` deleted (replaced 1:1 by `bin/agy-hook` + `src/mypai/cli/agy_hook.py`; `mypai.yml` and `pyproject.toml` updated).
- [ ] `ps`-based `/opt/Antigravity/antigravity` host-process scraping deleted from `src/mypai/mcp/peers/discovery.py` and `policy.py` (no duplicate synthetic `antigravity-gui` peer entries).
- [ ] `workflows/dagu/dags/daily-digest.yaml` deleted (replaced cleanly by `morning-brief.yaml` + `evening-review.yaml`, DAG count `21 → 22`; `src/mypai/mcp/workflow.py` private-DAG allowlist updated).
- [ ] Single-attachment `voice_atts[0]` Syncthing shortcut removed in `src/mypai/gateway/inbound.py` (replaced by full multi-attachment `VoiceNoteRouter` dispatch).
- [ ] Hardcoded 7-day `principal_turn_telemetry` retention constant replaced by `config.telemetry.retention_days` (`30`).
- [ ] `RESERVED_PHASE19_TRIGGER` placeholder in `src/mypai/desktop/shortcuts.py` promoted into `LOCKED_SHORTCUTS` (`SHORTCUT_ID_BIOFEEDBACK`).
- [ ] Any losing German TTS prototype config/script deleted immediately after the Wave 2 A/B listening decision.

---

## 6. Verification & Closing Gate Criteria (`Phases 0 → 19`)

### Offline Verification (Every Merge Boundary)

- `make all` (`format`, `lint`, `typecheck`, `ts-typecheck`, `web-check`, `web-test`, `test`, `bridge-test`) passes with `0` errors.
- `make docs` (`mkdocs build --strict`) passes with `0` warnings.
- Hermetic unit & regression tests cover:
    - `feedback_queue` atomic writes, `FB-` UUIDv7 IDs, `realpath()` containment, and `mypai-ui-reviewer` tool handlers.
    - `VoiceNoteRouter` JSON classification (`board`, `wish`, `note`, `chat`), low-confidence `chat` fallback, multi-file Syncthing audio batches, and Signal explicit-cue gating.
    - `BioFeedbackSnapshotReader` cookie-only (`401` on Bearer `/ui/biofeedback`), non-PII `/v1/biofeedback/summary`, WellTrack `0–5` / `Schmerz Frei` / `05:00` day boundary parsing, and `BioFeedback.ts` logging without mutating `State.ts` invariants.
    - `DecisionEngine` `when_presence: [afk, dnd]` fail-closed matching + inviolable `risk == high` floor + `board-stage dedup-ideas` advisory proposals.
    - `bin/agy-hook` `SessionStart` / `PreInvocation` / `Stop` zero-prompt numeric upserts + `GET /ui/telemetry/summary` (`24h | 7d | 30d`, cookie-only) + `SkillCatalogExtension.ts` allowlist hiding & `find_skills` matching.
    - Quiet-state `journald` logging defaults (`INFO` zero idle spam).

### Pre-Cutover Tier 2 Security Gate

- Dedicated read-only `security-arch-auditor` worker inspects the fully merged tree across all six Phase 19 trust boundaries (Section 2) and issues `PASS` with `0` blocking findings prior to `POST /v1/system/upgrade`.

### Wave 2 Live Cutover & Cumulative `Phases 0 → 19` Regression Gate

1. **Live Upgrade:** Principal-approved `gateway_system_upgrade` (`target="mypai"` + `"local-inference"` if TTS/logging touched) cleanly deploys all scripts, `web-dist/`, DAGs, `gemini/config/hooks.json`, and `gemini/config/plugins/mypai-ui-reviewer/`.
2. **Dogfood Live GUI Polish Pass:** Capture real Phase 18/19 polish wishes via GTK4 `mypai-attention` "Wish" + `mypai-ui-reviewer` `aux_pane`, flush the annotated batch into Antigravity chat, and land the resulting polish fixes cleanly.
3. **Live Personal & Voice Verification:**
    - Press `Left Super + Left Shift + Y` → confirm instant A2UI `(Bio)-Feedback` check-in in GTK4 `mypai-attention` → log a Mind rating + WellTrack `Schmerz Frei` / body entry → confirm live update in `#/bio` (cookie-only; Bearer returns `401`).
    - Drop a test voice note in `~/device/inbox` and trigger desktop `"Record Voice Note"` → confirm `/v1/audio/dictations` → `VoiceNoteRouter` auto-filing + quiet inform receipt.
    - Trigger manual runs of `morning-brief.yaml` and `evening-review.yaml` → confirm natural conversational openers in `principal-chat` (including `@PsychToonsHQ` prompts).
    - Run live interactive Realtime Audio test (`WS /ui/voice/realtime` + Silero VAD + barge-in) with Principal.
    - Complete German TTS (Marmalade/Thorsten vs. Kokoro) live A/B listening gate and execute swift cutover or loser deletion.
4. **Live Harness, LifeOS Hygiene & Sandbox Verification:**
    - Verify interactive Antigravity turn flips `running` (`PreInvocation`) → `completed` (`Stop`) in `#/sessions`, Total MyPAI Usage buckets render accurately, and `peers-mcp` has zero duplicate `ps`-scraped `antigravity-gui` entries.
    - Verify `omp` / `lifeos` prompt shows only `hotSkills` and `find_skills` locates cold LifeOS skills in `<2 ms`.
    - Run Principal-approved local `session:lifeos-ops` pass verifying `USER/`, `MEMORY/`, and `.gitignore` hygiene.
    - Run gated live trial of `antigravity-gui` sandbox + auto-approval and record findings/config decision.
    - Verify idle `journald` quiet-state check across all MyPAI + local-inference units (`0` spam lines/min at idle).
5. **Cumulative `Phases 0 → 19` E2E & Closeout:** Re-run full [Live E2E Testing](../e2e-testing.md) battery (`Phases 0 → 19`), update SSOT docs (`naming-and-contracts.md`, `e2e-testing.md`, `history.md`, `todo.md`), record newly unlocked Phase 20 possibilities in `docs/todo.md`, verify `make all && make docs` green, and commit cleanly.
