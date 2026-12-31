# Milestone 22 Running System-Facing Change Log

> Temporary operational checklist maintained per [Milestone Design Playbook §1 & §2](milestone-playbook.md) across Milestone 22 (`M0` → Waves 1–2). Records **only** doc-relevant system deltas (binaries, units, ports, MCP tools, HTTP routes, slash commands, DB schemas, config keys, core-tech pins, and user-visible UX/workflow changes). Consumed and deleted during Step 4's Deep Documentation Update & Restructure Run once absorbed into canonical docs and [History & Decisions](history.md).

---

## Wave 0 (`M0`)

- **Core-Technology Upgrades & Pins (live-verified, recorded in [Core Technologies](core-technologies.md)):**

    - **`oh-my-pi` (`omp`):** Upgraded live to `v19.9.1` (`a1f4b25`, `oh-my-pi-git 19.9.1.r0.ga1f4b25-1`, 6 snapshot-chain patches, pure-Rust `etude` dropping `libopus`). Migrated `omp/agent/config.yml` and agent prompts from legacy `generate_image`/`speechgen` to `omp v19.9.0+` `media.enabled`.
    - **Strata + `llguidance`:** Upgraded live to `strata-engine-git-hip v0.2.48` (`0ad1f3d`, `0.2.48.r0.g0ad1f3d-1`, `CLEAR_CACHE` `SIGUSR1` patch intact) alongside Arch-installed `python-llguidance 1.11.0-1` (verified live JSON schema constrained decoding).
    - **iGPU / Auxiliary Inference:** Synced Arch `extra` `ggml 1.3.0-1` + `llama-cpp 1.2.0-1` (watching upstream `ggml v1.4.0` + `llama-cpp v1.3.0`).
    - **Holds Preserved:** Dagu held at `v2.32.1` (before breaking `/v3` namespace rewrite); `libsignal-client 0.109.2` + `signal-cli master` (`0.14.11.r25`) held before `0.110.0` `ProvisioningPublicKey` move.

- **Wave 0 Live Quick-Fixes (landed & verified live):**

    - **Slash commands while busy:** `POST /v1/chat/send` / `POST /ui/chat/send` now routes `/` slash commands even when `delivery_mode` is `steer` or `follow_up`.
    - **GSConnect false `ringing` fix:** Fixed stale/false-positive incoming-call state in `src/mypai/desktop/gsconnect.py`.
    - **Event-driven Tauon MPRIS + Desktop media/mic presence:** Replaced the `15s` MPRIS poll in `src/mypai/desktop/bridge.py` with D-Bus `NameOwnerChanged` + `PropertiesChanged` signals prioritizing Tauon, and forwarded `desktop_music` / `mic_recording` through Gateway presence into WebUI `HostPanel`.
    - **Console dropdown focus & retract:** Wired Quake dropdown focus/retract UX in `web/src/components/ChatView.svelte` and `web/src/lib/store.svelte.ts`.

- **Shared PostgreSQL Migration (`src/mypai/gateway/migrations/018_phase22_m0.sql`):**

    - **`principal_turn_telemetry` (Recursive Call-Tree):** Added `root_session_class` (`'interactive-terminal' | 'workflow' | 'chat' | 'realtime-audio'`) plus composite/partial Call-Tree indexes (`idx_turn_telemetry_parent_started`, `idx_turn_telemetry_roots`, `idx_turn_telemetry_root_class`) and `GatewayDatabase.get_turn_telemetry_tree()` (`WITH RECURSIVE` + cycle guard).
    - **`principal_signal_ux_state` & `principal_message_refs`:** Added durable Signal UX state table (`kind IN ('stepper', 'deny_note', 'edit_window', 'pending_notice')`) with expiry index + CRUD/prune methods in `db.py`; extended `principal_message_refs.target_kind` CHECK to include `'board_card'` plus `idx_message_refs_created`.
    - **`board_cards` (Auto-Decision Applicability & Rewind):** Added `applicability_json`, `applicability_checked_at`, and `plan_base_commit_sha` (indexed on `applicability_checked_at`), extended `park_reason` CHECK to allow `'obsolete'`, and extended `resume_status` CHECK to allow `'approved_to_ship'`.
    - **Bounded Retention TTL Indexes & Pruners:** Added `idx_inbound_dedup_received_at`, `idx_outbound_dedup_expires`, and `idx_informs_expires` plus `GatewayDatabase.prune_{inbound_dedup,outbound_dedup,expired_informs}()`.

- **Approved Visual Reference Mockups (`docs/images/phase22/`):**

    - Archived all 4 dark & light Milestone 22 FigCraft boards (`01-m22-console-2d-full-gnome`, `02-m22-console-half-modals-hotkeys`, `03-m22-signal-choreography-steer`, `04-m22-biofeedback-signal-webui`) updated to the locked German ISO QWERTZ keymap (`Super+Shift+<` central Console key, `Alt+Shift+F`/`Alt+Shift+H`, unified `a` Approve/Promote/Ship).
