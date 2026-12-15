# TODO & Research Backlog

Completed Phases 0–6 (`M1`–`M4`, `M6`, `M7`; `M5` deferred below) are archived in [History](history.md).

## Phase 7 Backlog (Deferred)

- **A2UI interactive surface:** Build the full interactive A2UI renderer inside `:22085/ui` (authenticated action dispatch, CSRF/origin hardening, Signal/GNOME fallback rendering) based on [A2UI Design Note](a2ui-design-note.md) and reserved `/v1/{notifications,asks}` hooks.
- **Terminal inactivity escalation (`PrincipalIoExtension`):** Escalate an unanswered interactive `omp` terminal question to the gateway (GNOME Desktop / Signal) after a configurable inactivity timeout when no user is present at the TTY.
- **A2A (Agent-to-Agent protocol):** Evaluate & add Agent Card (`/.well-known/agent.json`) and A2A task bridge once an external A2A peer use case exists.
- **`~/agent-private/lifeos/AGENTS.md` cleanup:** Have a `lifeos` agent audit and clean up outdated rules in `~/agent-private/lifeos/AGENTS.md` so calling `lifeos` with `cwd=~/agent-private/lifeos` behaves consistently with calls from any other directory.
- **Live bidirectional audio voice streaming:** Add real-time voice streaming support to `local-router.py` (STT + LLM + TTS streaming).
- **`local-inference.yml` migration, `:22085/ui` inference panel, multilingual TTS & submodules (deferred Phase 6 M5):**

  - [ ] **`local-inference.yml` (`sandbox-ctl` v2) & code migration:** Move `local-router.py`, `strata-launcher.py`, and active engine configs out of `submodules/agents-shared` into `mypai`; create `local-inference.yml` (`local-inference.{slice,target}`, host `helpers:` for router `:21080`, Strata `:20080`, embed `:20082`, rerank, STT `:20090`, TTS `:20095`, image `:20100`); preserve and re-verify S3 sleep hook (`/usr/lib/systemd/system-sleep/local-chat-strata.sh` + `/run/user/<uid>/strata-reclaimed`).
  - [ ] **`:22085/ui` Local Inference panel:** Extend `mypai-desktop-bridge` inspector & `:22085/ui` to show `local-inference.target` units and live `:21080` backend/model/slot/VRAM status (keeping `:21080` UI linked).
  - [ ] **Multilingual TTS backend swap:** Confirm exact upstream multilingual TTS engine (`Phonon` / `Qwen3-TTS` / `Chatterbox` / `Kokoro-multilingual`) with principal and swap `:20095` in `local-inference.yml` behind `:21080/v1/audio/speech` (German + English verified live via M4 TTS).
  - [ ] **Submodule maintenance:** Review & incorporate uncommitted `strata-engine-git-hip` updates (and `research/strata-status*`, `scripts/update-strata-status.py`) in `submodules/aur-packages`; audit `submodules/aur-packages/oh-my-pi-git` changes from running commit to upstream `HEAD`.
  - **Upgrade & verify:** Stop legacy `local-inference.sh` units, run `sandbox-ctl install local-inference --new-config-from .` and `sandbox-ctl install mypai --new-config-from .`, restart targets, verify all `:21080` endpoints, multilingual TTS, S3 suspend/resume, and `:22085/ui` inference panel.

- **AUR `mypai` PKGBUILD:** Package `mypai` (`pamac build mypai`) on top of the self-contained deployment layout.
- **Deferred M6 evaluations (prefer lean skills built from MCP source unless an MCP is genuinely required):**

  - `storytold/figcraft` (`figcraft-cli` / MCP) — only if native vector/UI prototyping beyond `diagram-design-plugin` is needed.
  - `souzatharsis/podcastfy` / `podcastfy-generator-skill` — revisit after Phase 7 multilingual TTS swap (`:20095`) or extend `multimodal-ingest.yaml` locally.
  - `storytold/craft-anything` — opt-in/on-demand reverse-engineering tooling (avoid global 320+ MCP tool bloat).
  - `slettmayer/geosphere-mcp-server` (Vienna / Austria AROME & INCA weather/storm/AQI) — build a lean shared skill using GeoSphere's public API / MCP source unless live MCP state is needed.
  - `Arize-ai/phoenix` — local OTel/OpenInference trace waterfalls & prompt/model regression evals (`:6006`) if needed beyond Pulse (`:31337`).

## Documentation / MkDocs → Zensical Migration

- **Material for MkDocs EOL:** May 5, 2027. Maintained successor: **Zensical** (https://zensical.org/docs/compatibility/mkdocs/migration/).
- **Status (tested `zensical 0.1.3`):** Builds `mkdocs.yml` cleanly in strict mode (`0.21s`, 0 warnings); Mermaid, search, and `docs/stylesheets/extra.css` (hidden right TOC + `90rem` `.md-grid`) all work out of the box.
- **Current state:** `docs/index.md` is now decoupled from `README.md`, eliminating the `include-markdown` relative-URL rewriting blocker. We are keeping MkDocs Material intentionally for now; switch to Zensical whenever desired (can drop `include-markdown` from `mkdocs.yml` when doing so).
