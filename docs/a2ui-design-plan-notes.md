# A2UI Interactive Surface Design Note (Phase 7 Spec)

This note specifies the architecture, security model, and channel fallback contract for rendering declarative **A2UI** (`ui_surface` / `a2ui`) interactive payloads inside the MyPAI Control Plane (`mypai-principal-gateway` at `http://127.0.0.1:22085/ui`).

Phase 6 M3 reserves the schema hooks on the gateway API and PostgreSQL without introducing any unhardened interactive HTML rendering yet. Phase 7 implements the full client renderer and authenticated action dispatch on top of these hooks.

## Reserved M3 Hooks

Phase 6 M3 adds optional `ui_surface` (and alias `a2ui`) JSON object fields across the channel-neutral gateway API and storage layer:

- `POST /v1/notifications`: accepts optional `ui_surface` / `a2ui` (stored in `principal_gateway_events.payload.ui_surface` and `principal_deferred_notifications.payload.ui_surface`, and echoed in the response when present).
- `POST /v1/asks`: accepts optional `ui_surface` / `a2ui` (persisted in `principal_asks.ui_surface JSONB` via migration `005_neutral_asks.sql` and mirrored in `metadata.ui_surface`).
- `principal-mcp`: `principal_notify` and `principal_ask_question` expose optional `ui_surface: dict[str, Any] | None`.

Callers MUST always provide plain-text `text` / `question` (and `options` when applicable) alongside `ui_surface` so non-A2UI channels degrade cleanly with zero information loss.

## Payload Envelope (Target v0.8+ Schema)

```json
{
  "version": "a2ui/0.8",
  "surface_id": "deploy-review-01",
  "title": "Release Verification",
  "components": [
    { "id": "summary", "type": "text", "text": "Ready to promote v2.4.1." },
    { "id": "metrics", "type": "kv_table", "rows": [["Tests", "124/124"], ["Diff", "+42/-11"]] },
    {
      "id": "choice",
      "type": "choice_group",
      "name": "target",
      "multiple": false,
      "options": ["Canary", "Production", "Abort"]
    }
  ],
  "actions": [
    { "id": "submit", "label": "Confirm", "style": "primary" },
    { "id": "cancel", "label": "Cancel", "style": "secondary" }
  ]
}
```

### Strict Component Allowlist (Zero XSS)

Phase 7 renders A2UI surfaces using a strict client-side component registry inside `:22085/ui`:

- Allowed primitives: `card`, `section`, `text` (plain text / safe inline subset), `badge`, `kv_table`, `list`, `choice_group`, `text_input`, `toggle`, `action_bar`, `divider`.
- Forbidden: raw HTML injection (`innerHTML` on untrusted strings), `<script>`, `<iframe>`, `javascript:` URLs, external remote assets, and inline event handlers.
- Unknown component types fail closed to a compact read-only JSON preview block or the plain-text fallback.

## Security & Action Dispatch (`:22085/ui`)

Today `:22085/ui` is strictly read-only (`GET /ui` + `GET /ui/overview` guarded by per-process `X-UI-Token`). When Phase 7 enables interactive A2UI actions:

1. **Loopback-only binding:** Keep `127.0.0.1:22085` exclusively bound to loopback.
2. **Authenticated action endpoint (`POST /ui/actions`):**
   - Require the per-process `X-UI-Token` header (constant-time `hmac.compare_digest`).
   - Enforce strict `Origin` / `Sec-Fetch-Site: same-origin` checks to block cross-site request forgery from other localhost tabs or browser extensions.
   - Validate action payloads against the stored `principal_asks` / `principal_approvals` record and reject already-resolved or expired items with `409 Conflict`.
3. **Audit trail:** Every UI action writes a `principal_gateway_events` record with `source="ui"`, `channel="ui"`, and the resolved payload.

## Channel Fallback Matrix

Because the principal switches fluidly between Desktop, Signal, and DND/AFK, every `ui_surface` item degrades deterministically:

| Channel | Behavior when `ui_surface` is present |
| :--- | :--- |
| **Control Plane (`:22085/ui`, Phase 7)** | Full declarative A2UI card / form renderer with `POST /ui/actions` submission. |
| **GNOME Desktop (`mypai-desktop-bridge`)** | Renders summary notification + optional Libadwaita dialog (`options`, `free_text`, or multi-question form); includes a link/hint to `:22085/ui` for complex surfaces. |
| **Signal (`channels/signal.py`)** | Renders styled Markdown card (for notifications) or native Signal poll / text prompt (for asks) from the required plain-text fields. |
| **Deferred Digest / Parked Queue** | Preserves `ui_surface` in PostgreSQL so unparking onto Desktop or opening `:22085/ui` restores the rich surface intact. |
