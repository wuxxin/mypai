# TODO & Research Backlog

- Think for all signals that Signal and Pulse later gather, that we have an easy overlay implementation that doesn't hamper performance or burn unneeded CPU with ineffective polling.

## Phase 5 / Service Split, Syncthing Watcher & `isolated_helper`

- **Syncthing Drop-Folder Watcher (Option A, Deferred from Phase 4):** Implement a Linux `inotify` watcher in `mypai-principal-gateway` for synced principal drop folders reusing `ChannelAdapter`, `MediaPipeline`, and `principal_inbound_dedup`.
  - **Resync-storm hazard:** When a phone reconnects or Syncthing re-indexes, synced files can pile up rapidly. Phase 5 **must** implement a startup watermark, event coalescing/batching, and rate-limited summary notifications rather than 1-notify-per-file.
- **Headless `agy` OAuth in `mypai.service` (`dbus: false`):** `agy` CLI reads its JSON OAuth token from GNOME Keyring over D-Bus (`/run/user/1000/bus`), with a `composite_token_storage.go` file-based fallback when logged in without D-Bus. During Phase 5 service-split / `isolated_helper`, decide whether headless cloud `agy` workflows should use a dedicated credential/file store or scoped secret-service access while keeping `mypai.service` `dbus: false`.
- **Finer `PEERS_ROLE` coordinator/role split:** Replace `principal-chat`'s Phase 4 `PEERS_ROLE=admin` flag with a finer coordinator/role split once service boundaries settle.
- **Phase 4 → Phase 5 gateway & RPC ownership cleanup:**

    - **Systemd sidecar supervision for `principal-controller`:** Move always-on non-chat daemons out of gateway-hosted `NamedSessionManager` into dedicated `systemd` / `sandbox-ctl` sidecar units for native `journald` logs, cgroups, and restart backoff (while keeping `principal-chat` in `mypai-principal-gateway`).
    - **Authenticated named-session wake/stop in `peers-mcp`:** Route `peers-mcp` wake/stop operations for gateway-managed sessions through authenticated `POST /v1/sessions/{name}/start` and `/stop` instead of raw `SIGTERM`.
    - **Dedicated `gateway.yml` evaluation:** Decide whether `gateway.sessions` should move into a standalone `gateway.yml` or remain under `mypai.yml`.
    - **Async `peers-mcp:list_peers` & shared RPC helper:** Switch `peers-mcp:list_peers` gateway queries to non-blocking async HTTP and unify `peers.py`'s `ManagedPeerManager` onto the shared `OmpRpcProcess` helper (and separate gateway operational events from `principal_chat_turns` if needed).
- **Phase 5 optimization & regression targets (from Phase 4 verification):**

    - **Cold-wake prompt bloat (~18.9k tokens):** Audit LifeOS `SessionStart` hooks, system prompt, and skill catalog for `principal-chat` to trim cold prefill latency (currently `12.7s` on Turn 1).
    - **Direct MCP tool invocation vs. `bash` CLI in `omp --mode=rpc`:** `principal-chat` currently invokes MCP servers via `bash` CLI rounds instead of direct native MCP tool schemas, adding multi-round latency and schema friction.
    - **Eager `antigravity-bridge` mesh connect (or graceful empty-bridge handling):** `peers-mcp` currently connects to `daemon.sock` lazily on its first tool call after an Antigravity GUI restart; evaluate eager connect on startup and clear guidance when `antigravity-bridge` is absent.

## Signal / Principal Gateway

- **Translate `omp` `ask` tool → native Signal polls (headless/RPC bridge):** Design a clean feature-level bridge (not replacing TUI `ask`) that translates `omp` multiple-choice `ask` prompts into native Signal polls (`principal_ask_poll`) with auto-close and structured vote return (plus optional anti-clutter delete evaluation).
- Investigate missing cookie handling in our current Signal (`signal-cli` / `signal-cli-rest-api`) implementation.

## Submodules / Strata
- Review and incorporate uncommitted `strata-engine-git-hip` updates (and `research/strata-status*`, `scripts/update-strata-status.py`) in `submodules/aur-packages` in a dedicated follow-up.

## Voice / Audio
- Use Parakeet with Phonon multilingual.


## Candidate Models & Chat Templates
- https://huggingface.co/froggeric/Qwen-Fixed-Chat-Templates
- https://huggingface.co/peculiar-ragdoll/Qwen-Sharp-Chat-Templates
- https://huggingface.co/zgcagi/ZGCM-1-7B
- https://huggingface.co/Edge0/Edge0-35B-A3B-preview (https://github.com/Edge0-AI/edge0#documentation)
- https://huggingface.co/ISTA-DASLab/Qwen3.8-27B-GSQ-RCO-GGUF
- https://huggingface.co/TokenRhythm/NeoHorse-1-4B
- https://huggingface.co/google/timesfm-3.0-pytorch
- https://huggingface.co/agentionai/Signal-3.8-27B-GGUF
- https://huggingface.co/rumik-ai/rumik-oss-1
- https://huggingface.co/tencent/AuK-Flash
- https://huggingface.co/huawei-bayerlab/marigold-v2-0
- https://huggingface.co/DavidAU/Qwen3.8-27B-TWIN-TURBO-Fable-Cold-Fusion-709-L-Uncensored-NM-DAU-NEO-MTP-GGUF

## MCP Servers & Skills to Evaluate
- Replace `fig` with `figcraft` (AUR: `figcraft-git`, `figcraft-cli`, MCP)
- Replace NotebookLM audio podcasts: https://github.com/kesslerio/podcastfy-generator-skill / https://github.com/souzatharsis/podcastfy
- Slim deep-research replacement: https://github.com/kesslerio/academic-deep-research-skill
- Finance MCP: https://github.com/JerBouma/FinanceToolkit
- Tech news skill: https://github.com/kesslerio/technews-skill
- Clean-room design MCP: https://github.com/storytold/craft-anything
- https://github.com/thenameisdevair/timesfm3-mcp
- https://github.com/nihalxkumar/arch-mcp
- https://github.com/ourongxing/newsnow
- https://github.com/slettmayer/geosphere-mcp-server
- https://github.com/xberg-io/xberg
- https://github.com/lucasjinreal/Crane
- https://github.com/memvid/memvid

## Agent Frameworks & Tooling to Look Into
- https://github.com/RUC-NLPIR/DeepAgent
- https://github.com/google/mantis/
- https://github.com/simonucl/PolySkill
- https://github.com/itigges22/ATLAS
- https://github.com/router-for-me/CLIProxyAPI
- https://github.com/Arize-ai/phoenix
- https://github.com/davidwynter/HiVA
- https://github.com/garrytan/gbrain
- https://github.com/mvanhorn/last30days-skill
- `printing-press-library` skills: `amazon-orders`, `archive-is`, `booking-com`, `domain-goat`, `trendhunter`, `wikipedia`

## Documentation / MkDocs → Zensical Migration
- **Material for MkDocs EOL:** May 5, 2027. Maintained successor: **Zensical** (https://zensical.org/docs/compatibility/mkdocs/migration/).
- **Status (tested `zensical 0.1.3`):** Builds `mkdocs.yml` cleanly in strict mode (`0.21s`, 0 warnings); Mermaid, search, and `docs/stylesheets/extra.css` (hidden right TOC + `90rem` `.md-grid`) all work out of the box.
- **Why staying on MkDocs Material for now:** Zensical `0.1.3`'s built-in `include-markdown` adapter translates tags to `pymdownx.snippets` and ignores `rewrite-relative-urls`, leaving `docs/...` links inside `../README.md` (included by `docs/index.md`) as `href="docs/..."` (404 on the generated homepage). Revisit once Zensical supports relative URL rewriting or if `docs/index.md` is decoupled from `README.md`.

## Plugin Marketplace Notes

- `/plugin marketplace add anthropics/claude-plugins-official`
- `/plugin marketplace add cathrynlavery/diagram-design`
- `/plugin install diagram-design@diagram-design`
