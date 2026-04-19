# Conversation logs

This folder is a **local mirror** of every CLI conversation with the agent
(`python agent.py`). One file per session, keyed by `thread_id`, so you can
cross-check what you saw on your terminal against what LangSmith recorded.

Files in this folder are **gitignored** — they may contain customer-style
PII once the agent is in production. Only this README is checked in.

## File format

```
conversation_logs/<YYYY-MM-DD_HH-MM-SS>_<thread_id_short>.json
```

Each file is a single JSON document that grows turn-by-turn:

```json
{
  "thread_id": "019da1d2-7e3b-7c2c-bd5f-6a1234567890",
  "session_started_at": "2026-04-18T18:42:11.034Z",
  "session_ended_at": "2026-04-18T18:48:50.227Z",
  "prompt_version": "65e48f987a0b1234...",
  "langsmith_project": "sql-chinook",
  "langsmith_threads_url": "https://smith.langchain.com/o/<org>/projects/p/sql-chinook/threads",
  "turns": [
    {"role": "user",      "content": "Show me AC/DC albums",      "ts": "..."},
    {"role": "assistant", "content": "AC/DC has two albums...",   "ts": "..."}
  ]
}
```

## Cross-checking against LangSmith

1. Open the JSON file. Copy the `thread_id`.
2. Open `langsmith_threads_url` from the JSON in your browser.
3. Filter the Threads tab by that `thread_id` (or search the page — UUIDs
   are unique enough that Cmd-F works).
4. Click the thread → compare the message-by-message view in LangSmith to
   the `turns` array in the JSON file.

If they diverge, that's evidence of either:
- A tracing bug (turn happened locally but didn't get sent to LangSmith)
- A logging bug (turn made it to LangSmith but our local logger missed it)
- A **silent agent failure** (the model returned an empty response, etc.)

The local file is written **after** every successful `agent.invoke()`, so
if the process crashes mid-turn the JSON file's `turns` will be one short
of what the user actually typed — exactly the kind of thing you want to
catch when comparing against LangSmith.
