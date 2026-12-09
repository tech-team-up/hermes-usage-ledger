"""Per-call usage ledger for Hermes Agent.

Every model call is written as one row to ``$HERMES_HOME/state/usage-ledger.db`` so usage can
be attributed per run, job, helper and account. Hermes' own per-session totals cannot say WHEN
tokens were spent in a long-lived session, nor which pool account served a call. This plugin
records both at the source.

Design rules:
- observer only: never returns a value, never raises (every hook body is wrapped);
- no secrets: the account is the credential pool entry's LABEL (e.g. ``work-account``), never a key;
- cheap: one INSERT per call into a WAL SQLite file, busy timeout 2s, then give up silently;
- no Hermes core change: the pool account is read from the calling agent object found on the
  stack (the hook payload carries no agent), read-only (``entry_id_for_api_key``).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,            -- call end (epoch s)
  duration REAL,
  profile TEXT,
  session_id TEXT,
  platform TEXT,
  task_id TEXT,                -- Hermes task id (cron:<job>:..., subagent ids, ...)
  turn_id TEXT,
  call_n INTEGER,              -- api_call_count within the turn
  kind TEXT NOT NULL,          -- main | background_review | aux
  aux_task TEXT,               -- compression, title_generation, vision, ... (aux only)
  tag TEXT,                    -- HERMES_USAGE_TAG of the process (your own label, e.g. nightly-report)
  model TEXT,
  provider TEXT,
  account TEXT,                -- credential pool entry label ('' = not from a pool / unknown)
  input INTEGER NOT NULL DEFAULT 0,
  output INTEGER NOT NULL DEFAULT 0,
  cache_read INTEGER NOT NULL DEFAULT 0,
  cache_write INTEGER NOT NULL DEFAULT 0,
  reasoning INTEGER NOT NULL DEFAULT 0,
  message_count INTEGER,
  context_length INTEGER,
  finish_reason TEXT,
  tool_calls INTEGER,
  tool_names TEXT,             -- comma list of tool names called in this response
  tool_sig TEXT                -- short hash of (name, args) of every tool call: repeats = loops
);
CREATE INDEX IF NOT EXISTS calls_ts ON calls(ts);
CREATE INDEX IF NOT EXISTS calls_session ON calls(session_id, id);
"""

_lock = threading.Lock()
_conn: Optional[sqlite3.Connection] = None
_conn_pid: Optional[int] = None


def _home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


def ledger_path() -> Path:
    return Path(os.environ.get("HERMES_USAGE_LEDGER") or _home() / "state" / "usage-ledger.db")


def _connection() -> sqlite3.Connection:
    global _conn, _conn_pid
    if _conn is None or _conn_pid != os.getpid():  # a forked child must not reuse the parent's handle
        path = ledger_path()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Create the ledger 0600 before SQLite opens it. SQLite gives its -wal and -shm files the
        # database file's permissions, so they are private too, without touching the process umask.
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        os.chmod(path, 0o600)
        conn = sqlite3.connect(str(path), timeout=2.0, check_same_thread=False, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(_SCHEMA)
        for suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(str(path) + suffix, 0o600)
            except OSError:
                pass
        _conn, _conn_pid = conn, os.getpid()
    return _conn


def _agent_in(frame: Any, request_id: Any, session_id: str, max_depth: int = 40) -> Any:
    depth = 0
    loose = None
    while frame is not None and depth < max_depth:
        loc = frame.f_locals
        obj = loc.get("agent")
        if obj is not None and hasattr(obj, "_credential_pool"):
            if request_id and loc.get("api_request_id") == request_id:
                return obj  # the exact call that fired this hook
            if loose is None and str(getattr(obj, "session_id", "") or "") == session_id:
                loose = obj
        frame = frame.f_back
        depth += 1
    return loose


def _find_agent(kw: dict) -> Any:
    """The AIAgent whose call fired this hook (None when not found: the account stays blank).

    Hermes runs post_api_request on a short-lived worker thread while the calling thread waits,
    so the caller is found among the live threads by the hook's own ``api_request_id`` (a
    synchronous dispatch is covered by the current stack first)."""
    request_id, session_id = kw.get("api_request_id"), str(kw.get("session_id") or "")
    # With a request ID only the exact call counts: a same-session guess could name the wrong account.
    match_session = "\x00" if request_id else session_id
    try:
        me = threading.get_ident()
        frames = [sys._getframe(1)] + [f for ident, f in sys._current_frames().items() if ident != me]
        for frame in frames:
            obj = _agent_in(frame, request_id, match_session)
            if obj is not None:
                return obj
        return None
    except Exception:
        return None


def _account(agent: Any) -> str:
    try:
        pool = getattr(agent, "_credential_pool", None)
        if pool is None:
            return ""
        eid = pool.entry_id_for_api_key(getattr(agent, "api_key", None))
        if not eid:
            return ""
        for entry in pool.entries():
            if getattr(entry, "id", None) == eid:
                return str(getattr(entry, "label", "") or getattr(entry, "source", "") or eid)
        return str(eid)
    except Exception:
        return ""


def _tool_info(assistant_message: Any) -> tuple[int, str, str]:
    calls = getattr(assistant_message, "tool_calls", None) if assistant_message is not None else None
    if not calls and isinstance(assistant_message, dict):
        calls = assistant_message.get("tool_calls")
    calls = calls or []
    names, parts = [], []
    for tc in calls:
        fn = getattr(tc, "function", None) if not isinstance(tc, dict) else tc.get("function")
        if isinstance(fn, dict):
            name, args = fn.get("name", ""), fn.get("arguments", "")
        else:
            name, args = getattr(fn, "name", "") or "", getattr(fn, "arguments", "") or ""
        if not isinstance(args, str):
            try:
                args = json.dumps(args, sort_keys=True)
            except Exception:
                args = str(args)
        names.append(str(name))
        parts.append(f"{name}\x00{args}")
    sig = hashlib.sha1("\x01".join(parts).encode("utf-8", "replace")).hexdigest()[:16] if parts else ""
    return len(calls), ",".join(names)[:300], sig


def _num(usage: Any, key: str) -> int:
    try:
        return max(int((usage or {}).get(key) or 0), 0)
    except Exception:
        return 0


def _write(row: dict) -> None:
    cols = ",".join(row)
    marks = ",".join("?" for _ in row)
    with _lock:
        try:
            _connection().execute(f"INSERT INTO calls ({cols}) VALUES ({marks})", tuple(row.values()))
        except sqlite3.Error as e:
            logger.debug("usage_ledger: write skipped (%s)", e)


def _common(kw: dict, usage: Any) -> dict:
    return {
        "ts": float(kw.get("ended_at") or time.time()),
        "duration": kw.get("api_duration"),
        "profile": os.environ.get("HERMES_PROFILE") or ("default" if _home().name == ".hermes" else _home().name),
        "session_id": str(kw.get("session_id") or ""),
        "platform": str(kw.get("platform") or ""),
        "task_id": str(kw.get("task_id") or "")[:200],
        "turn_id": str(kw.get("turn_id") or "")[:100],
        "call_n": kw.get("api_call_count"),
        "tag": os.environ.get("HERMES_USAGE_TAG", "")[:60],
        "model": str(kw.get("response_model") or kw.get("model") or ""),
        "provider": str(kw.get("provider") or ""),
        "input": _num(usage, "input_tokens"),
        "output": _num(usage, "output_tokens"),
        "cache_read": _num(usage, "cache_read_tokens"),
        "cache_write": _num(usage, "cache_write_tokens"),
        "reasoning": _num(usage, "reasoning_tokens"),
        "message_count": kw.get("message_count"),
        "finish_reason": str(kw.get("finish_reason") or "")[:40],
    }


def on_post_api_request(**kw: Any) -> None:
    try:
        usage = kw.get("usage")
        if not usage:
            return
        agent = _find_agent(kw)
        origin = getattr(agent, "_memory_write_origin", "") if agent is not None else ""
        n, names, sig = _tool_info(kw.get("assistant_message"))
        row = _common(kw, usage)
        row.update(
            kind="background_review" if origin == "background_review" else "main",
            aux_task=None,
            account=_account(agent) if agent is not None else "",
            context_length=kw.get("context_length"),
            tool_calls=n, tool_names=names, tool_sig=sig,
        )
        # A configured model name beats the provider's echo (e.g. dated snapshot ids).
        row["model"] = str(kw.get("model") or row["model"])
        _write(row)
    except Exception:
        logger.debug("usage_ledger: post_api_request failed", exc_info=True)


def on_post_auxiliary_call(**kw: Any) -> None:
    try:
        usage = kw.get("usage")
        if not usage or kw.get("error") is not None:
            return
        row = _common(kw, usage)
        row.update(kind="aux", aux_task=str(kw.get("aux_task") or "")[:60], account="",
                   context_length=None, tool_calls=kw.get("assistant_tool_call_count") or 0,
                   tool_names="", tool_sig="")
        row["model"] = str(kw.get("model") or row["model"])
        _write(row)
    except Exception:
        logger.debug("usage_ledger: post_auxiliary_call failed", exc_info=True)


def register(ctx) -> None:
    ctx.register_hook("post_api_request", on_post_api_request)
    ctx.register_hook("post_auxiliary_call", on_post_auxiliary_call)
