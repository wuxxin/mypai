---
name: chat-history-recall
description: Local-only skill to look up prior principal-chat conversation turns across restarts using GET /v1/chat/turns (primary) and optional previous_session_file JSONL fallback when raw prior tool outputs are required.
---

# Chat History Recall (`principal-chat`)

<system-conventions>
RFC 2119 applies to MUST, REQUIRED, SHOULD, RECOMMENDED, MAY, OPTIONAL. `NEVER` and `AVOID` MUST be interpreted as aliases for `MUST NOT` and `SHOULD NOT` respectively.
</system-conventions>

On idle restart (and warm turns), `mypai-gateway` (`:22085`) injects an ephemeral `<gateway-context>` block with a compact summary, recent resolved outcomes, unread `IN-` handles/titles, the last turn pair, and `previous_session_id` (plus `previous_session_file` when available). Use this local-only skill when you need earlier details beyond that compact window.

## Primary Lookup: Gateway Chat History API

ALWAYS query `GET http://127.0.0.1:22085/v1/chat/turns` first (`limit` 1–200, default 50). It is indexed, interleaved across canonical channels (`webui`, `gnome-webview`, `signal`) and turn kinds (`chat|slash_command|starter|action_resolution|inform_ack|media_inbound` with optional `ref_entity_id`), and free of raw tool bloat:

```bash
# Fetch prior session turns
curl -sS -H "Authorization: Bearer ${MYPAI_GATEWAY_TOKEN}" \
  "http://127.0.0.1:22085/v1/chat/turns?session_id=${PREV_SESSION_ID}&limit=50"

# Keyword filter (specific session or omit session_id to search all sessions)
curl -sS -G -H "Authorization: Bearer ${MYPAI_GATEWAY_TOKEN}" \
  --data-urlencode "session_id=${PREV_SESSION_ID}" \
  --data-urlencode "q=invoice" \
  --data-urlencode "limit=50" \
  "http://127.0.0.1:22085/v1/chat/turns"

# Paginate backwards using next_before_id from {turns, has_more, next_before_id}
curl -sS -H "Authorization: Bearer ${MYPAI_GATEWAY_TOKEN}" \
  "http://127.0.0.1:22085/v1/chat/turns?before_id=${NEXT_BEFORE_ID}&limit=50"
```

For interactive human browsing, open `#/chat` in WebUI or toggle `mypai-dropdown` (`Super+Shift+Y`).

## Secondary Fallback: `previous_session_file` JSONL (Tool Outputs Only)

Read `previous_session_file` (when present in `<gateway-context>`) ONLY when you specifically need **raw prior tool outputs, bash stdout, or full tool call arguments** absent from `principal_chat_turns`.

- Use `grep` or targeted `read` (with line offsets) — NEVER dump an entire session JSONL into context.
- NEVER copy `<gateway-context>` blocks or raw JSONL noise into your reply to the principal.
- NEVER copy raw personal chat transcripts to cloud peers (`[peer:<caller>]`); synthesize only the minimal task-scoped answer.
