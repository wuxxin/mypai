---
name: chat-history-recall
description: Look up prior principal-chat conversation turns across restarts using GET /v1/chat/turns (primary) and optional previous_session_file JSONL fallback when raw prior tool outputs are required.
---

# Chat History Recall (`principal-chat`)

On idle restart, the gateway injects an ephemeral `<gateway-context>` block containing a compact summary, recent informs/events, the last turn pair, and `previous_session_id` (plus `previous_session_file` when available). Use this skill whenever you need earlier details beyond that compact window.

## Primary Lookup: Gateway Chat History API

Query `mypai-principal-gateway` (`:22085`) directly using `$PRINCIPAL_GATEWAY_TOKEN`:

```bash
curl -sS -H "Authorization: Bearer ${PRINCIPAL_GATEWAY_TOKEN}" \
  "http://127.0.0.1:22085/v1/chat/turns?session_id=${PREV_SESSION_ID}&limit=50"
```

Filter by keyword across a specific session or across all sessions (`messenger`, `ui`, `terminal` interleaved):

```bash
curl -sS -G -H "Authorization: Bearer ${PRINCIPAL_GATEWAY_TOKEN}" \
  --data-urlencode "session_id=${PREV_SESSION_ID}" \
  --data-urlencode "q=invoice" \
  --data-urlencode "limit=50" \
  "http://127.0.0.1:22085/v1/chat/turns"
```

Paginate backwards using `next_before_id` from the JSON response (`{turns, has_more, next_before_id}`):

```bash
curl -sS -H "Authorization: Bearer ${PRINCIPAL_GATEWAY_TOKEN}" \
  "http://127.0.0.1:22085/v1/chat/turns?before_id=${NEXT_BEFORE_ID}&limit=50"
```

- Always prefer `GET /v1/chat/turns` first: it is fast, indexed, interleaved across `messenger`, `ui`, and `terminal`, and contains clean principal/assistant dialogue without raw tool bloat.

## Secondary Fallback: `previous_session_file` JSONL (Tool Outputs Only)

Only read `previous_session_file` (when provided in `<gateway-context>`) if you specifically need **raw prior tool outputs, bash stdout, or full tool call arguments** that are not stored in `principal_chat_turns`.

- Use `grep` or targeted `read` (with line offsets) on `previous_session_file` — never dump an entire session JSONL into context.
- Never copy `<gateway-context>` blocks or raw JSONL noise into your reply to the principal.
