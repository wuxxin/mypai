# Phase 13 Design Spec — Clean-Slate Svelte 5 WebUI, Tight Gateway↔PIM, Unified Voice Stack & Dev QoL

> **Status:** Locked via `/grill-me` (2026-12-21, clean baseline HEAD `442a605`) · **Execution Profile:** High-Throughput Swarm (`M0` single-threaded foundation → 6 strictly disjoint parallel `workspace: "share"` tracks `T1`–`T6` → Coordinator integration → mandatory Tier 2 `security-arch-auditor` gate → Principal-approved live cutover & cumulative `Phases 0 → 13` gate).

---

## 1. Objective & Architectural Principles

Phase 13 delivers MyPAI's modern principal-facing experience and unified local voice/developer workflows on top of the Phase 12 frozen API contracts:

- **Zero extra control-plane daemons:** The clean-slate **Svelte 5 + Tailwind v4** TypeScript SPA (`web/`) compiles via `bun` + Vite to static assets served directly by `mypai-principal-gateway` (`:22085`) — zero Node/Bun server process or extra RAM footprint. Legacy server-rendered `src/mypai/gateway/ui_assets/` is purged immediately on cutover.
- **Defense-in-depth browser & cross-boundary isolation:** `/ui/login` and `/ui/auth` stay server-gated (never shipping the SPA bundle to unauthenticated browsers). The SPA runs under strict CSP (`script-src 'self'`, zero inline JS/meta token injection) with CSRF fetched from authenticated `GET /ui/session`. Private PIM content (`$LIFEOS_CWD/PIM/state/latest.json`) is served strictly over UI-cookie-authenticated `GET /ui/pim` — generic Bearer routes (`/v1/pim/summary`, `/v1/overview`) expose **non-PII counts/presence status only** so cloud harnesses holding `PRINCIPAL_GATEWAY_TOKEN` can never read private calendar titles or email subjects.
- **Zero-LLM deterministic PIM grounding:** Gateway reads `$LIFEOS_CWD/PIM/state/latest.json` directly via mtime-cached file I/O (zero LLM polling, zero write/draft PIM actions), driving WebUI Agenda/Inbox panels, deterministic calendar reminders in `LifecycleEngine`, and soft `in_meeting` quiet presence.
- **Dual-layer Realtime Voice & native local audio:** `local-router` (`:21080`) hosts the loopback-only OpenAI-Realtime WebSocket (`/v1/realtime`), unified dictation cleanup (`POST /v1/audio/dictations`), and native multi-speaker DE/EN audio briefings (`kokoro-ctl` with `OMP_WAIT_POLICY=PASSIVE` — zero `podcastfy` dependency bloat). Principal Gateway proxies `WS /ui/voice/realtime` behind existing UI cookie + strict same-origin `Origin` checks while auto-pausing phone media via GSConnect.
- **Explicit opt-in host actions & zero implicit magic:** Interactive screen capture (`POST /ui/capture` → host bridge → `mypai-capture --upload`) always invokes GNOME's interactive portal; GSConnect Quick Actions enforce a strict D-Bus allowlist; GNOME hotkey setup (`bin/mypai-hotkey-setup`) is explicit and opt-in; and `make test-pg` refuses to touch any non-`*_test` Postgres database.

---

## 2. Upfront Architecture & Trust-Boundary Review (Step 1 Gate)

| Boundary / Surface | Phase 13 Delta | Confinement & Security Invariant |
| :--- | :--- | :--- |
| **Svelte 5 SPA Auth & CSP (`/ui/*`, `/ui/login`, `/ui/session`)** | Clean-slate `web/` SPA built into `~/.local/share/mypai/web-dist/` and served by `:22085`; legacy `ui_assets/` purged. | `/ui/login` & `/ui/auth` remain minimal server-rendered static HTML (zero inline scripts) so unauthenticated browsers never download the SPA bundle. Authenticated `/ui/*` responses set `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; frame-src 'self'; frame-ancestors 'none'`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`. CSRF token is returned via authenticated `GET /ui/session` (`Cache-Control: no-store`). Sandboxed Work-Board `diff.html` iframes preserve their existing `sandbox allow-scripts` + `frame-ancestors 'self'` CSP. |
| **WebUI Interactive Screen Capture (`POST /ui/capture`)** | Chat composer 1-click "Capture Screen" button triggers capture and attaches returned `AT-<uuidv7>`. | Browser calls `POST /ui/capture` (UI cookie + `X-CSRF-Token` + `Origin` guard) → Gateway calls host `mypai-desktop-bridge` over Unix socket → bridge spawns host `mypai-capture --upload` (`org.freedesktop.portal.Screenshot`, `interactive=true`). Gateway sandbox gains **zero** Wayland/D-Bus/screen-capture capability; every capture requires explicit Principal confirmation in GNOME's native portal dialog. |
| **Read-Only PIM Split (`GET /ui/pim` vs. `GET /v1/pim/summary`)** | Gateway reads `$LIFEOS_CWD/PIM/state/latest.json` directly (already mounts `private: [lifeos]`). | Strict privacy split: `GET /ui/pim` (**UI cookie only**) serves full read-only Agenda + Inbox summary for WebUI. `GET /v1/pim/summary` and `GET /v1/overview` (generic Bearer, accessible to cloud harnesses) expose **non-PII counts and status only** (`configured`, `stale`, `generated_at`, `today_event_count`, `unread_count`, `in_meeting`, `next_event_in_minutes`) — **zero** calendar titles, locations, descriptions, email subjects, or senders. Zero PIM write/send/draft/mutate capability anywhere in Gateway. |
| **Calendar Reminders & `in_meeting` Presence** | `LifecycleEngine` emits deterministic `normal`-urgency `principal_informs` reminders (`source='pim-calendar'`) and updates `in_meeting` state. | Calendar reminder informs include concise title + start time + calendar/location (never raw event descriptions/attendees) and dedup durably in `principal_gateway_state` by event fingerprint (`start+title+calendar`). `in_meeting` excludes all-day events, suppresses `normal` desktop banners into the Attention Queue (soft quiet mode, identical to `call_hold_suppress_desktop_normal`), keeps `urgent` alerts visual-only, and **never** writes Pulse's `phoneCallFlagPath`. |
| **Realtime Voice WS (`:21080/v1/realtime` & `WS /ui/voice/realtime`)** | OpenAI-Realtime WS on `local-router` + authenticated Gateway WS proxy for WebUI Voice Mode. | `:21080/v1/realtime` enforces loopback peer IP (`127.0.0.1`/`::1`) AND rejects any non-loopback `Origin` header (CSWSH defense — zero CORS relaxation on `:21080`). `WS /ui/voice/realtime` on `:22085` enforces valid Postgres UI session cookie AND strict same-origin `Origin` match before opening the upstream loopback socket to `:21080/v1/realtime` (zero tokens exposed to browser JS). |
| **GSConnect Quick Actions (`POST /ui/devices/{id}/action`, `POST /v1/devices/{id}/action`)** | Opt-in host `org.gtk.Actions` calls over existing GSConnect D-Bus bridge + Voice Mode phone media auto-pause. | Strictly allowlisted verbs only: `ping`, `ring`, `share_url` (HTTP/HTTPS URL validation), `share_text` (bounded length), `share_file` (resolved inside allowed roots / gateway `AttachmentStore` only — path traversal rejected), `media_pause`. Zero arbitrary D-Bus action names or shell execution. `/v1/devices/{id}/action` requires Bearer + `X-MyPAI-Peers-Role: admin|coordinator`; `/ui/devices/{id}/action` requires UI cookie + CSRF + Origin. |
| **Fast iGPU FIM (`local-fim` `:20083`)** | New confined `llama-server` service on `Vulkan0` inside `local-inference.yml` routed via `:21080`. | Identical confinement to `local-tiny` (`hardware: true`, `ipc_share: false`, `ROCR_VISIBLE_DEVICES=""`, `HIP_VISIBLE_DEVICES=""`, `GGML_VK_VISIBLE_DEVICES="0"`, read-only `/data/public/machine-learning`, `127.0.0.1:20083`, `protect_proc: invisible`, `restrict_namespaces: yes`). |
| **`geosphere` Skill, `SecretCanary.ts` Overlay & `make test-pg`** | Shared read-only Austria weather/AQI skill; surgical LifeOS overlay fix; isolated PG test runner. | `geosphere` uses public read-only GeoSphere Austria REST endpoints (zero secrets, zero daemons). `SecretCanary.ts` overlay passes job prompts via temp `--append-system-prompt-file` (`0600`, cleaned up on exit) matching its terminal door. `scripts/test-pg.sh` hard-refuses any database name that does not end in `_test` (default `mypai_gateway_test`). |

---

## 3. Locked Subsystem Contracts

### 3.1 Clean-Slate Svelte 5 + Tailwind v4 WebUI (`web/` → `:22085/ui`)

#### Repository Layout, Build & Deploy Pipeline

- **Source directory:** `web/` at repo root (keeps frontend toolchain & `bun.lock` outside Python `src/mypai/` and cleanly packageable for Phase 14 AUR).
- **Toolchain:** Svelte 5 (runes `$state` / `$derived` / `$effect`), Tailwind CSS v4, TypeScript strict mode, Vite, `bun` (`1.4.5+`).
- **Build & CI targets (`Makefile`):**

  - `make web-build`: runs `bun install --frozen-lockfile && bun run build` inside `web/` (outputs to gitignored `web/dist/`).
  - `make web-check`: runs `svelte-check` / `tsc --noEmit` + Vite production build check inside `web/`.
  - `make web-test`: runs `bun test` on `web/tests/` (store reactivity, SSE reconciliation, Voice AudioWorklet/PCM framing, route/view logic).
  - `make all` integrates `web-check` and `web-test` alongside Python & TS bridge checks.

- **Deployment (`mypai.yml` hooks):** `host_install` and `install` hooks copy `web/` sources (excluding `node_modules`/`dist`), run `bun install --frozen-lockfile && bun run build`, and install compiled static files into `~/.local/share/mypai/web-dist/` (mirroring `tools/diff-renderer`). Compiled `dist/` artifacts are **never** committed to git.
- **Gateway asset resolution (`config/gateway.yml`):** `ui.dist_dir` defaults to `~/.local/share/mypai/web-dist` (overridable via `MYPAI_UI_DIST_DIR` or `config/gateway.yml` for local dev / `web/dist`). If `index.html` is absent, `/ui` fails clearly with HTTP `503` ("Control-plane UI bundle not built — run `make web-build`") with zero fallback to deleted legacy templates.

#### Authentication, Session Endpoint & Strict CSP

- **Server-gated login (`/ui/login`, `/ui/auth`, `/ui/logout`, `/v1/ui/tickets`):** Preserved intact with a minimal static HTML login page (`src/mypai/gateway/ui_login.py`, zero inline JS, strict CSP). Unauthenticated requests to `/ui` or `/ui/<route>` redirect (`303`) to `/ui/login?next=...` for `text/html` or return `401` JSON for API calls.
- **Session bootstrap (`GET /ui/session`):** Authenticated (UI cookie) JSON endpoint returning `{"ok": true, "username": "...", "csrf_token": "...", "auth_method": "password"|"ticket", "expires_at": "..."}` with `Cache-Control: no-store`. The Svelte SPA fetches `/ui/session` on boot and sends `X-CSRF-Token` on every state-mutating request (`POST`/`PATCH`/`DELETE`).
- **SPA static routing:**

  - `GET /ui/assets/{path:path}` serves hashed immutable Vite bundles (`Cache-Control: public, max-age=31536000, immutable`, `X-Content-Type-Options: nosniff`).
  - `GET /ui` and client-side SPA routes (`/ui/attention`, `/ui/board`, `/ui/chat`, `/ui/pim`, `/ui/activity` when `Accept: text/html`) serve `web-dist/index.html` with strict CSP + `Cache-Control: no-store` (note: API JSON routes live cleanly under `/ui/api/...` OR keep existing `/ui/{overview,attention,events,actions,presence,board/*,attachments/*,approvals/*/plan}` while SPA uses hash or path routing `/ui` + `/ui/view/{attention,board,chat,pim,activity}` so JSON endpoints and HTML SPA routes never collide!).
  - **Locked route disambiguation rule:** Keep all existing JSON/SSE endpoints at their established paths (`/ui/overview`, `/ui/attention`, `/ui/events`, `/ui/actions`, `/ui/presence`, `/ui/board/*`, `/ui/attachments/*`, `/ui/approvals/{id}/plan`) plus new `/ui/session`, `/ui/pim`, `/ui/capture`, `/ui/devices/{id}/action`, `/ui/board/validity-calibration`, `WS /ui/voice/realtime`; SPA client navigation uses `/ui` + `/ui/app/{view}` (or hash routes `#/attention`, `#/board`, `#/chat`, `#/pim`, `#/activity`) so `Accept`-header content-negotiation ambiguity is impossible.

#### Content-First UX (5 Views + Slide-Over System Drawer)

- **Compact Header Bar:** Brand badge, active view switcher, presence/DND pill (1-click DND toggle + `in_meeting` / `in_call` indicator), health dot pills (Gateway, Router/Inference, Signal, Mobile/GSConnect), and **System Drawer** toggle button.
- **View 1 — Attention (Default):** Unified prioritized queue (`GET /ui/attention`, live SSE updates) showing prominent human titles beside short handles (`AP-75`, `AK-12`, `WK-04`). Inline Approve / Deny / Answer / `UiSurface` form controls, clickable **Plan Preview** modal (`GET /ui/approvals/{id}/plan`), and clickable **Tool Call-Tree** drawer links (`tool_call_id` / `parent_tool_call_id`).
- **View 2 — Board (Hybrid Work-Board + Validity Calibration):** Status columns (`backlog`, `planning`, `needs_plan_approval`, `planned`, `building`, `verifying`, `review`, `approved_to_ship`, `shipped`, `parked`), `privacy_scope` badges (`private_required` local-only vs. `non_private` hybrid), per-stage route summary, structured revision actions (`adjust` / `extend` / `replan`), sandboxed `diff.html` evidence iframe (`/ui/board/cards/{id}/evidence/{pack_id}/diff.html`), and a dedicated **Validity Gate Calibration** panel (`GET /ui/board/validity-calibration`) displaying verdict × principal-outcome confusion matrix, low-risk `approve` precision, and recent shadow verdicts.
- **View 3 — Chat + Voice Mode:** `principal-chat` conversation view with streaming/SSE updates, attachment previews, **1-click "Capture Screen"** button (`POST /ui/capture` → attaches `AT-<uuidv7>` pill into composer), and integrated desktop + mobile **Voice Mode** toggle (`WS /ui/voice/realtime` with live VAD/waveform meter, interrupt/barge-in button, live partial & final transcripts, and **1-click "Continue in Chat"** handoff).
- **View 4 — PIM (Read-Only):** Powered strictly by `GET /ui/pim` (zero LLM): **Agenda** panel (today + next 7 days, active/next meeting highlight, staleness badge) and **Inbox** panel (unread count + recent mail envelope headers — strictly read-only, zero reply/delete/flag buttons).
- **View 5 — Activity / News:** Unread/All filterable `principal_informs` feed with emoji reactions, attachment previews, and collapsible Gateway Audit log drawer.
- **Slide-Over System Drawer:** Houses operational diagnostics 1 click away — **Sessions** (`All | RPC | One-Offs` + `Flat | Call Tree` telemetry), **Inference** (Strata/iGPU/CPU live metrics & VRAM via `InferenceEventBridge`), **Processes** (systemd services & host snapshot), **Devices** (GSConnect paired devices + allowlisted Quick Action buttons: Ping, Ring, Pause Media, Share URL/Text), and **System Ops** (Dagu `/dagu` link, Pulse/Syncthing links, logout).

#### Validity Gate Calibration Schema & API (`013_phase13_validity_calibration.sql`)

```sql
ALTER TABLE board_evidence_packs
    ADD COLUMN IF NOT EXISTS principal_outcome TEXT
        CHECK (principal_outcome IN ('shipped', 'adjusted', 'extended', 'replanned', 'parked')),
    ADD COLUMN IF NOT EXISTS principal_decided_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_board_evidence_packs_calibration
    ON board_evidence_packs (created_at DESC)
    WHERE validity_json IS NOT NULL;
```

- **Automatic outcome stamping:** Whenever a card leaves `review` via `ship` (`principal_outcome = 'shipped'`), `request-changes` (`'adjusted'` | `'extended'` | `'replanned'`), or `park` (`'parked'`), `BoardService` stamps `principal_outcome` and `principal_decided_at = NOW()` on the card's latest `board_evidence_packs` row (when `principal_outcome IS NULL`).
- **Calibration endpoints:** `GET /v1/board/validity-calibration` (Bearer) and `GET /ui/board/validity-calibration` (UI cookie) return:
  - `auto_approve_low_risk`: current config flag (`false` during Phase 13 shadow calibration).
  - `totals`: `{evaluated, decided, undecided, auto_approved}`.
  - `matrix`: counts keyed by `verdict` (`approve` | `needs_principal` | `revise`) × `principal_outcome` (`shipped` | `adjusted` | `extended` | `replanned` | `parked`).
  - `low_risk_approve`: `{total, shipped, overridden, precision}` (exact Phase 14 flip metric).
  - `recent`: last 25 evaluated packs `{pack_id, card_id, title, risk_level, verdict, confidence, shadow_mode, principal_outcome, created_at, decided_at}`.

---

### 3.2 Tighter Zero-LLM `local-pim` ↔ `mypai-principal-gateway` Integration

#### Configuration (`config/gateway.yml`)

```yaml
pim:
  enabled: true
  snapshot_path: $LIFEOS_CWD/PIM/state/latest.json
  stale_after_minutes: 90
  reminder_enabled: true
  reminder_lead_minutes: 15
  in_meeting_quiet_presence: true
```

#### Mtime-Cached Reader & Privacy-Split Endpoints (`src/mypai/gateway/pim.py`)

- `PimSnapshotReader` reads `$LIFEOS_CWD/PIM/state/latest.json` using `(mtime_ns, size)` caching (zero subprocesses, zero LLM, graceful `configured: false` when missing or unconfigured).
- Computes `stale: bool` (when `now - generated_at > stale_after_minutes`), `in_meeting: bool` (true when any non-all-day event in `calendar.today` satisfies `start <= now < end`), and `next_event_in_minutes: int | None`.
- **`GET /ui/pim` (UI cookie ONLY):** Returns full read-only snapshot projection: `{configured, stale, generated_at, in_meeting, active_event, next_event, calendar: {today, upcoming}, mail: {unread_count, envelopes}, contacts: {count}, errors}`.
- **`GET /v1/pim/summary` (Bearer) & `/v1/overview` `pim` block:** Returns **strictly non-PII counts and status only**: `{configured, stale, generated_at, today_event_count, upcoming_event_count, unread_count, contacts_count, in_meeting, next_event_in_minutes}` — zero titles, locations, senders, or subjects.

#### Deterministic Calendar Reminders (`LifecycleEngine`)

- On each `LifecycleEngine.tick()`, if `pim.enabled` and `pim.reminder_enabled`:
  - Inspects non-all-day events in `calendar.today` whose `start` falls within `(now, now + reminder_lead_minutes]` (and not already started more than 2 minutes ago).
  - Computes a deterministic event fingerprint `sha256(f"{calendar}|{start}|{title}")[:24]`.
  - Checks durable dedup map stored in `principal_gateway_state` (`key = 'pim_reminded_events'`, pruned automatically after 48 hours).
  - Emits one standard `principal_informs` record (`tier="info"`, `urgency="normal"`, `source="pim-calendar"`, `title=f"Upcoming in {mins}m: {event_title}"`, concise body with time range, calendar name, and optional location — never raw descriptions or attendee lists).

#### Optional `in_meeting` Quiet Presence (`PrincipalPresenceState`)

- `PrincipalPresenceState` tracks `in_meeting: bool` (updated deterministically from `PimSnapshotReader` in `LifecycleEngine.tick()`, gated by `pim.in_meeting_quiet_presence`, excluding all-day events) and includes `in_meeting` in `snapshot()` and `ROUTING_SIGNATURE_KEYS`.
- When `in_meeting` is `true` and `pim.in_meeting_quiet_presence` is enabled:
  - Suppresses `normal` desktop interrupt banners quietly into the Attention Queue (identical soft quiet behavior to `call_hold_suppress_desktop_normal`).
  - Keeps `urgent` alerts visual-only (never blocked).
  - Does **NOT** write Pulse's `phoneCallFlagPath` (reserving hard TTS call-hold strictly for active phone calls).

---

### 3.3 Unified Voice Stack (`:21080` + WebUI Voice Mode + Briefings)

#### 1. Unified Dictation & Transcript Cleanup (`:21080`)

- **Primary endpoint:** `POST /v1/audio/dictations` on `local-router` (`:21080`):
  - Multipart form fields: `file` (audio bytes), optional `language` (`en` | `de` | `auto`), optional `vocabulary` (comma-separated terms/names), optional `style` (`clean` | `verbatim` | `notes`, default `clean`), optional `model` (defaults to `whisper-1`).
  - Pipeline: forwards audio to CPU `sherpa-onnx` (`:20090`) → passes raw transcript to iGPU `local-tiny` (`:20081`, `Nanbeige4.3-3B`, zero-`<think>` `--reasoning-budget 0`) with a tight cleanup prompt (remove fillers/stutters, fix punctuation/capitalization, apply custom vocabulary, preserve original DE/EN language, never invent facts).
  - Returns JSON: `{"raw_text": "...", "text": "...", "language": "...", "duration_s": 4.2, "stt_ms": 180, "cleanup_ms": 420, "model_stt": "parakeet-tdt-0.6b-v3", "model_cleanup": "nanbeige4.3-3b"}`.
  - Fail-safe: if `local-tiny` times out or returns empty, returns `raw_text` as `text` with `"cleanup_fallback": true` so dictation never drops user speech.
- **Opt-in compatibility flag:** `POST /v1/audio/transcriptions` also accepts optional form field `cleanup=true` (default `false`), delegating to the exact same cleanup module without affecting existing STT callers.
- **Reused across clients:**
  - `src/mypai/gateway/media.py` uses `/v1/audio/dictations` for Signal voice-note transcription (preserving `raw_text` in logs if needed).
  - `bin/local-media dictate <file|->` exposes CLI dictation cleanup for `omp`/`lifeos` push-to-talk and Wayland desktop dictation bindings.

#### 2. Native Local DE/EN Audio Briefings (`kokoro-ctl` + Strata)

- **Passive CPU guardrails (`local-inference.yml`):** Add `OMP_NUM_THREADS: "8"` and `OMP_WAIT_POLICY: "PASSIVE"` to `local-tts` (`kokoro-ctl` `:20095`), matching `local-stt`.
- **Zero-dep briefing generator (`bin/local-media briefing`):**
  - Accepts markdown/text input (`--lang de|en|auto`, `--style solo|dialogue`, `--voices df_victoria,dm_martin` or `af_heart,am_adam`, `--format mp3|opus|wav`, `-o <path>`).
  - Uses `local-router` Strata (`qwen3.8-flash-next`) to convert input into clean spoken prose (solo) or `[voice:...]` / `[pause:...]` tagged dialogue, then synthesizes natively via `:21080/v1/audio/speech` → `kokoro-ctl`.
  - Wired into `workflows/dagu/dags/multimodal-ingest.yaml` (`MODE=briefing` / `SPEAK=true`) and ready for LifeOS morning reviews & news digests.

#### 3. OpenAI-Realtime Bidirectional Voice WS (`:21080/v1/realtime` + `WS /ui/voice/realtime`)

- **`local-router` WS endpoint (`WS /v1/realtime`, `src/mypai/inference/voice_realtime.py`):**
  - Security: loopback client check (`127.0.0.1` / `::1`) + reject any non-loopback `Origin` header (prevents cross-site WebSocket hijacking from arbitrary browser tabs).
  - OpenAI-Realtime-compatible JSON event subset:
    - Client → Server: `session.update` (voice, language, instructions, vad_threshold, silence_ms), `input_audio_buffer.append` (base64 PCM16 16 kHz mono), `input_audio_buffer.commit`, `input_audio_buffer.clear`, `response.create`, `response.cancel`.
    - Server → Client: `session.created`, `session.updated`, `input_audio_buffer.speech_started`, `input_audio_buffer.speech_stopped`, `conversation.item.input_audio_transcription.completed`, `response.created`, `response.text.delta`, `response.audio.delta` (base64 PCM16 24 kHz from `kokoro-ctl`), `response.audio.done`, `response.done`, `error`.
  - Streaming pipeline: **Silero VAD** (`silero_vad.onnx` via `onnxruntime`/`sherpa_onnx`, registered in `local-download active-models`) detects speech start/stop → streams speech segment to `sherpa-onnx` (`:20090`) → streams chat completion from Strata (`:20080`) → buffers on sentence/clause boundary → streams chunked `audio/pcm` from `kokoro-ctl` (`:20095`, target `<250 ms` TTFA from first complete clause).
  - **Instant barge-in:** When Silero VAD detects new user speech (or client sends `response.cancel`) while assistant audio is streaming, `local-router` immediately cancels the active Strata HTTP stream + pending Kokoro tasks and emits `response.done` (`status: "cancelled"`).
- **Gateway authenticated WS proxy (`WS /ui/voice/realtime`, `src/mypai/gateway/routes/voice.py`):**
  - Authenticates using `UiAuthManager.validate_request_cookie()` + strict same-origin `Origin` check before `websocket.accept()`.
  - On connect: optionally invokes GSConnect `media_pause` (when `voice.auto_pause_mobile_media: true`) and sends an initial `session.update` injecting concise read-only LifeOS/PIM context (today's event count/next event + active attention count).
  - Relays client/server frames bidirectionally to `ws://127.0.0.1:21080/v1/realtime` with clean close propagation.
  - WebUI Voice Mode offers a **1-click "Continue in Chat"** action posting the voice conversation transcript to `principal-chat` for tool-using follow-ups.

---

### 3.4 Daily Signals, GSConnect Quick Actions, Fast iGPU FIM & Operational Follow-Ups

#### `geosphere` Shared Skill (`skills/geosphere/`)

- Deployed to both `~/.omp/agent/skills/geosphere/` and `~/.gemini/config/skills/geosphere/` via `mypai.yml`.
- Contains `SKILL.md` + zero-dep Python helper `skills/geosphere/geosphere.py` querying GeoSphere Austria's public REST APIs (`dataset.api.hub.geosphere.at/v1`):
  - Current station observations (TAWES, default Vienna Hohe Warte `11035`) + NWP short-range forecast (AROME/INCA) for arbitrary Austrian coordinates/cities.
  - Active weather warnings (GeoSphere/ZAMG warning feed).
  - Air quality / AQI metrics (`chem-v2` / CAMS/GeoSphere endpoint).
- Zero daemon, zero API keys, `--json` and concise human output modes.

#### GSConnect Quick Actions (`src/mypai/desktop/{gsconnect,bridge}.py` + Gateway)

- Extend `GSConnect` D-Bus helpers (`org.gtk.Actions.Activate`) with a strict allowlist:
  - `ping`: send GSConnect ping notification.
  - `ring`: trigger Find My Phone ring.
  - `share_url`: validate `http://` or `https://` scheme, push URL to device.
  - `share_text`: push bounded text/clipboard snippet (`<= 4096` chars) to device.
  - `share_file`: resolve path strictly inside allowed roots (`$HOME/agent-shared`, Gateway `AttachmentStore`, `~/device/inbox`) — rejects path traversal / arbitrary host files.
  - `media_pause`: send MPRIS/media pause action to paired phone(s) (used automatically on `WS /ui/voice/realtime` connect when `voice.auto_pause_mobile_media: true`).
- Exposed via Unix socket RPC on `mypai-desktop-bridge` → Gateway `POST /ui/devices/{device_id}/action` (UI cookie + CSRF + Origin) and `POST /v1/devices/{device_id}/action` (Bearer + `X-MyPAI-Peers-Role: admin|coordinator`).

#### Fast iGPU FIM (`local-fim` `:20083` + Zed)

- Confined `local-fim` service in `local-inference.yml`: `llama-server` on `Vulkan0` (`127.0.0.1:20083`, `enabled: true`, `--ctx-size 8192`, `--parallel 2`, `--kv-unified`, `--flash-attn on`, `--cache-type-k q4_0`, `--cache-type-v q4_0`), defaulting to the already-present `/data/public/machine-learning/models/completion/qwen2.5-coder-1.5b-instruct-q4_k_m.gguf` (`~1.04 GiB`).
- Routed via `local-router` (`:21080`) `backends.fim` (`alias: qwen2.5-coder-fim`, forwarding `/v1/completions` and `/infill`).
- Live A/B benchmark harness (`tools/benchmarks/bench_fim.py`) compares **`Qwen2.5-Coder-1.5B-Q4_K_M`**, **`sweep-next-edit-1.5B`**, and **`Mellum-4b`** (checking fit inside `~2.65 GiB` free iGPU headroom, p50/p95 latency, and edit accuracy) during Step 4 live cutover; if another candidate wins, immediately lock the winner in `local-inference.yml` and remove losing configs.
- Repo-tracked Zed snippet at `config/zed/settings.fim.json` pointing Zed's `edit_predictions` / OpenAI-compatible FIM provider at `http://127.0.0.1:21080/v1`.

#### LifeOS `SecretCanary.ts` Overlay Fix (`E2BIG`) & Bypass Tuning

- Add surgical shadow `src/omp-lifeos-overlay/LIFEOS/TOOLS/SecretCanary.ts`:
  - Switch both job-door invocations (lines 220 and 246) from inline `"--append-system-prompt", jobSystemPrompt()` (`132,142 B` > Linux `131,072 B` `MAX_ARG_STRLEN`) to `"--append-system-prompt-file", jobSystemPromptFile()` (writing a `0600` temp file cleaned up on exit, matching line 268's `terminalSystemPromptFile()`).
  - Tune the 3 false-alarm patterns in `bypassCheck()` so `SecretCanary.ts bypass` and nightly `lifeos-security-hygiene.yaml` pass cleanly end-to-end with zero false positives while preserving all real secret-leak & overeager-bypass detections.
  - Add hermetic Bun regression test `src/omp-lifeos-overlay/tests/secret-canary.test.ts` and update `src/omp-lifeos-overlay/MANIFEST.md`.

#### `mypai-attention` Capture Button, GNOME Hotkey Helper & `make test-pg`

- **`mypai-attention` Capture button (`src/mypai/desktop/attention_gui.py`):** Add a header **"Capture Screen"** button invoking `mypai-capture --upload`, displaying the returned `AT-<uuidv7>` ID in a subtle toast banner and copying it to the Wayland clipboard (`wl-copy` / GDK clipboard) for instant pasting into chat or approvals.
- **Opt-in GNOME Hotkey helper (`bin/mypai-hotkey-setup` → `src/mypai/desktop/hotkey_setup.py`):** Explicit CLI with `--install` (default), `--check`, and `--remove` flags that idempotently registers `Super+Shift+A` (`<Super><Shift>a`) → `~/.local/bin/mypai-attention` in GNOME `org.gnome.settings-daemon.plugins.media-keys` `custom-keybindings` without clobbering existing user shortcuts. Never executed silently during `sandbox-ctl install`.
- **Isolated Postgres CI target (`make test-pg` → `scripts/test-pg.sh`):**
  - Verifies the target DB name strictly ends in `_test` (default `mypai_gateway_test`; hard-fails if pointed at production DB).
  - Runs `createdb mypai_gateway_test` if absent, enables required extensions (`vector`, `pgroonga` if available), exports `MYPAI_TEST_POSTGRES_DSN=postgresql:///mypai_gateway_test`, and runs `pytest -m live_db -v` (or full gateway live DB suites).

---

## 4. Milestone & `/swarm` Topology (Disjoint File Ownership)

Phase 13 executes under the **High-Throughput Swarm Profile** (Neon High Coordinator; `M0` single-threaded foundation → Wave 1 six strictly disjoint `workspace: "share"` tracks `T1`–`T6` → Coordinator merge → mandatory Tier 2 `security-arch-auditor` gate → live cutover & cumulative `Phases 0 → 13` gate).

| Stage / Track | Model | Strictly Disjoint Editable File Ownership (`You own`) | Explicit `Do NOT touch` |
| :--- | :--- | :--- | :--- |
| **`M0` — Migrations, Shared Schemas, Configs & `web/` Scaffold** | Neon High (Coordinator, single-threaded) | `src/mypai/gateway/migrations/013_phase13_validity_calibration.sql`, `src/mypai/gateway/{config.py,schemas.py,board_schemas.py,context.py,api.py}`, `config/gateway.yml`, `config/inference/router.yml`, `local-inference.yml`, `src/mypai/inference/download_helper.py`, `src/mypai/inference/router.py` *(FIM `/infill` + `/v1/completions` route skeleton only)*, `web/{package.json,bun.lock,vite.config.ts,svelte.config.js,tsconfig.json,index.html}`, `.gitignore`, `Makefile` | Runtime feature logic, `web/src/**`, `desktop/*`, `skills/geosphere/*`, `src/omp-lifeos-overlay/*`, `mypai.yml`, docs (except spec). Commit green `HEAD` before Wave 1. |
| **T1 — Gateway PIM, Validity Calibration, Capture, GSConnect Actions & SPA Serving + Legacy Purge** | Neon High | `src/mypai/gateway/{pim.py,presence.py,lifecycle.py,overview.py,board_db.py,board.py,desktop_client.py,ui_login.py}`, `src/mypai/gateway/routes/{auth.py,ui.py,board.py,principal_io.py,system.py}`, `src/mypai/desktop/{gsconnect.py,bridge.py}`, **DELETE** `src/mypai/gateway/ui_assets/**` and `src/mypai/gateway/ui_assets.py`, `tests/unit/{test_gateway_pim.py,test_gateway_ui.py,test_gateway_presence.py,test_board_validity_calibration.py,test_gsconnect.py,test_desktop_bridge.py}` | `web/**`, `src/mypai/gateway/routes/voice.py`, `src/mypai/gateway/media.py`, `src/mypai/inference/*`, `src/mypai/desktop/attention_gui.py`, `mypai.yml`. |
| **T2 — Clean-Slate Svelte 5 + Tailwind v4 SPA (`web/`)** | Neon High *(or Hydrogen High)* | `web/src/**`, `web/tests/**` | All Python files (`src/`, `bin/`, `tests/`), `config/`, `mypai.yml`, `web/package.json` (locked in `M0`; request Coordinator if a package must be added). |
| **T3 — Unified Voice Stack (`:21080` WS + `/ui/voice/realtime` + Dictations + Briefings)** | Neon High | `src/mypai/inference/{voice_realtime.py,dictation.py,router.py}`, `src/mypai/gateway/routes/voice.py`, `src/mypai/gateway/media.py`, `src/mypai/cli/local_media.py`, `workflows/dagu/dags/multimodal-ingest.yaml`, `tests/unit/{test_voice_realtime.py,test_voice_dictation.py,test_gateway_voice_ws.py,test_local_media.py}` | `web/**`, `src/mypai/gateway/{pim.py,presence.py,lifecycle.py,routes/ui.py,board*.py}`, `src/mypai/desktop/*`, `mypai.yml`. |
| **T4 — Fast iGPU FIM Benchmark, Zed Config & `geosphere` Skill** | Hydrogen High | `tools/benchmarks/bench_fim.py`, `config/zed/settings.fim.json`, `skills/geosphere/{SKILL.md,geosphere.py}`, `tests/unit/{test_fim_config.py,test_geosphere.py}` | `src/mypai/inference/router.py`, `local-inference.yml`, `src/mypai/gateway/*`, `web/**`, `mypai.yml`. |
| **T5 — LifeOS `SecretCanary.ts` Overlay Fix & Bypass Tuning** | Hydrogen High | `src/omp-lifeos-overlay/LIFEOS/TOOLS/SecretCanary.ts`, `src/omp-lifeos-overlay/MANIFEST.md`, `src/omp-lifeos-overlay/tests/secret-canary.test.ts` | Everything outside `src/omp-lifeos-overlay/`. |
| **T6 — `mypai-attention` Capture Button, GNOME Hotkey Helper & `make test-pg`** | Hydrogen High | `src/mypai/desktop/{attention_gui.py,hotkey_setup.py}`, `bin/mypai-hotkey-setup`, `scripts/test-pg.sh`, `tests/unit/{test_attention_gui.py,test_hotkey_setup.py}` | `src/mypai/desktop/{bridge.py,gsconnect.py}`, `src/mypai/gateway/*`, `web/**`, `Makefile`, `mypai.yml`. |
| **Coordinator Integration (Post-Wave-1)** | Neon High (Coordinator only) | Merges `T1`–`T6`, wires `pim` + `routes/voice.py` in `app.py`/`api.py`, updates `mypai.yml` (`web-dist` build hook, `mypai-hotkey-setup`, `skills/geosphere` deploy), updates operational SSOT docs (`AGENTS.md`, `docs/{todo,gateway-reference,principal-gateway,host-topology,e2e-testing}.md`, `docs/inference/index.md`), runs `make all && make docs` + `make test-pg`. | Only runs after all 6 workers report `[done]` cleanly. |
| **Tier 2 Gate — Deep Security, Architecture & Legacy-Sweep Audit** | Neon High (read-only `security-arch-auditor` worker) | Read-only audit across the entire merged tree **after Step 3 merge and BEFORE Step 4 live cutover**. | No edits; Coordinator resolves all blocking findings before live upgrade. |

---

## 5. Mandatory Legacy & Dead-Code Purge Checklist

The Coordinator Step 3 → 4 merge gate and the Tier 2 `security-arch-auditor` must verify **zero remaining references** to:

- [ ] `src/mypai/gateway/ui_assets/` (deleted completely — `index.html`, `login.html`, `styles.css`, `js/*`).
- [ ] `src/mypai/gateway/ui_assets.py` (deleted completely).
- [ ] `render_control_plane_html()` and `render_login_html()` in `src/mypai/gateway/overview.py` (replaced by SPA static serving + minimal static `ui_login.py`).
- [ ] Any inline `<script>` or `<meta name="csrf-token">` injection in `/ui` HTML responses.
- [ ] Any raw PIM calendar titles, locations, descriptions, email subjects, or senders on generic Bearer routes (`/v1/pim/summary`, `/v1/overview`).
- [ ] Any `podcastfy` dependency or dead placeholder wrapper scripts.
- [ ] Any losing FIM model service config left behind in `local-inference.yml` / `router.yml` after the live A/B benchmark locks the winner.

---

## 6. Verification & Closing Gate (Cumulative `Phases 0 → 13`)

Before Phase 13 is signed off and archived to [History](../history.md):

1. **Offline CI:** `make all && make docs` passes with zero format, lint, `ty`, `tsc`, `web-check`, `web-test`, `pytest`, `bridge-test`, or MkDocs warnings.
2. **Isolated Postgres CI:** `make test-pg` provisions/uses `mypai_gateway_test` cleanly and passes all `live_db` tests without touching the production gateway DB.
3. **Tier 2 `security-arch-auditor` Gate (Pre-Cutover):** Dedicated read-only audit passes across:

   - Svelte 5 SPA browser/gateway auth (`/ui/login` server-gated, `/ui/session` CSRF, strict CSP, zero inline JS, sandboxed `diff.html` iframe).
   - `WS /ui/voice/realtime` cookie + strict same-origin `Origin` check and `:21080/v1/realtime` loopback + Origin CSWSH defense.
   - Read-only PIM privacy split (`GET /ui/pim` cookie-only vs. non-PII `GET /v1/pim/summary` & `/v1/overview`).
   - `POST /ui/capture` interactive-portal-only invariant and GSConnect Quick Actions strict allowlist.
   - Complete Section 5 legacy purge verification (`src/mypai/gateway/ui_assets/` completely gone).

4. **Live Cutover:**

   - Apply repo changes via Principal Gateway `POST /v1/system/upgrade` (`target="mypai"` and `target="local-inference"`).
   - Apply `SecretCanary.ts` LifeOS overlay (`tools/lifeos-overlay.ts --apply`) via Principal-approved local flow and verify `lifeos-security-hygiene.yaml` passes end-to-end without `E2BIG` or false alarms.
   - Run live FIM A/B benchmark (`tools/benchmarks/bench_fim.py`: `Qwen2.5-Coder-1.5B` vs. `sweep-next-edit-1.5B` vs. `Mellum-4b` inside `~2.65 GiB` iGPU headroom), lock winning model in `local-inference.yml` if different, and verify Zed edit predictions against `:21080`.

5. **Phase 13 Live Checks:**

   - `:22085/ui` serves the Svelte 5 SPA over authenticated session with strict CSP header, live SSE updates, Attention Queue plan previews + call-trees, Work-Board Validity Gate calibration panel, read-only PIM Agenda & Inbox, Chat 1-click "Capture Screen", and Slide-Over System Drawer.
   - `GET /v1/pim/summary` with Bearer returns counts/status only (zero titles/subjects); `GET /ui/pim` without cookie returns `401`.
   - `POST /v1/audio/dictations` cleans DE/EN dictation via `sherpa-onnx` → `local-tiny` (`<think>`-free); `local-media briefing` produces clean DE/EN audio with passive CPU (`OMP_WAIT_POLICY=PASSIVE`).
   - WebUI Voice Mode streams audio over `WS /ui/voice/realtime` (`Silero VAD → sherpa-onnx → Strata barge-in → kokoro-ctl` `<250 ms` TTFA), auto-pauses GSConnect phone media when enabled, and hands off transcripts via "Continue in Chat".
   - `geosphere` skill returns live Vienna weather/warnings/AQI; GSConnect Quick Actions (`ping`, `media_pause`) work via WebUI; `mypai-attention` Capture button + optional `bin/mypai-hotkey-setup --check` verified.

6. **Cumulative Regression Gate:** Re-verify all Phases `0 → 12` checks per [Live E2E Testing](../e2e-testing.md), update [History](../history.md) and [Backlog & TODO](../todo.md), and commit cleanly.
