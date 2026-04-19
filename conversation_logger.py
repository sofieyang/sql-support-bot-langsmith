"""
Session-based local conversation logger for the SQL support bot CLI.

One file per CLI session, keyed by the same ``thread_id`` that gets sent to
LangSmith. The file is rewritten atomically after every turn so a crash
mid-conversation leaves a coherent (if short) log on disk.

See ``conversation_logs/README.md`` for the file format and the
local-vs-LangSmith cross-checking workflow this enables.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

LOGS_DIR = Path(__file__).resolve().parent / "conversation_logs"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _atomic_write_json(path: Path, payload: dict) -> None:
    """Write JSON via tmpfile + rename so a crash never leaves a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


class ConversationLogger:
    """Owns the JSON file for a single CLI session.

    Usage::

        log = ConversationLogger(thread_id, prompt_version, project, org_id)
        log.add_turn("user", "Hi")
        log.add_turn("assistant", "Hello!")
        log.close()  # stamps session_ended_at
    """

    def __init__(
        self,
        thread_id: str,
        prompt_version: str,
        langsmith_project: str,
        langsmith_org_id: str | None = None,
    ) -> None:
        ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        self.path = LOGS_DIR / f"{ts}_{thread_id[:8]}.json"
        threads_url = (
            f"https://smith.langchain.com/o/{langsmith_org_id}/projects/p/{langsmith_project}/threads"
            if langsmith_org_id
            else f"https://smith.langchain.com/  →  Projects → {langsmith_project} → Threads tab"
        )
        self._payload: dict = {
            "thread_id": thread_id,
            "session_started_at": _now_iso(),
            "session_ended_at": None,
            "prompt_version": prompt_version,
            "langsmith_project": langsmith_project,
            "langsmith_threads_url": threads_url,
            "turns": [],
        }
        self._flush()

    def add_turn(self, role: str, content: str) -> None:
        self._payload["turns"].append(
            {"role": role, "content": content, "ts": _now_iso()}
        )
        self._flush()

    def close(self) -> None:
        self._payload["session_ended_at"] = _now_iso()
        self._flush()

    def _flush(self) -> None:
        _atomic_write_json(self.path, self._payload)
