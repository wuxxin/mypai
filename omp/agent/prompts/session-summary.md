Internal maintenance (do NOT call `principal_notify`, `principal_ask_question`, or `principal_react`):
Summarize our conversation so far for long-term recall.
Respond ONLY with valid JSON of the form:

```json
{"summary": "- bullet 1\n- bullet 2\n...", "topics": ["topic1", "topic2"]}
```

Include 5 to 8 concise bullets capturing decisions, facts, tasks, and open threads.
