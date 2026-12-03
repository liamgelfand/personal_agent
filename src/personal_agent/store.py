"""SQLite persistence: conversations, their event history, agent tasks, reviews, and run costs."""

from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from .config import DATA_DIR

DB_PATH = DATA_DIR / "agent.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    repo TEXT,                 -- NULL: not linked to a repo
    mode TEXT NOT NULL DEFAULT 'agent',  -- 'agent' (can change code) or 'chat' (discussion only)
    projects TEXT NOT NULL DEFAULT '[]', -- JSON list of projects the chat has worked in (titles only)
    title_locked INTEGER NOT NULL DEFAULT 0,  -- 1 once the user renamed it: titles stay theirs
    model TEXT,                -- the model this chat runs on; NULL: models.orchestrator from config
    session_id TEXT,           -- Claude session to resume; cleared when the repo changes
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT,
    task_id TEXT,
    ts REAL NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_conversation ON events (conversation_id, id);
CREATE INDEX IF NOT EXISTS events_task ON events (task_id, id);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    conversation_id TEXT,
    repo TEXT NOT NULL,
    title TEXT NOT NULL,
    spec TEXT NOT NULL,
    branch TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    worktree TEXT NOT NULL,
    status TEXT NOT NULL,      -- queued, implementing, reviewing, fixing, ready, failed, stopped, discarded, merged
    review_rounds INTEGER NOT NULL DEFAULT 0,
    session_id TEXT,           -- implementer's Claude session, resumed after a server restart
    phase TEXT,                -- implementing, reviewing, fixing: where to resume after a restart
    resume_attempts INTEGER NOT NULL DEFAULT 0,
    timing TEXT,               -- per-phase durations once finished, e.g. "implement 9m, review 5m"
    pr_url TEXT,
    pr_state TEXT,             -- open, compare (pr_url is GitHub's compare page), merged or closed (on GitHub)
    pr_checks TEXT,            -- JSON {state: passing|failing|pending, failed: [check names]}, from PR sync
    pr_review TEXT,            -- GitHub's review decision: APPROVED, CHANGES_REQUESTED, REVIEW_REQUIRED
    pr_comments INTEGER NOT NULL DEFAULT 0,  -- review feedback on the PR (comments and reviews)
    finish_error TEXT,         -- why the push/PR after review failed; the task stays ready
    follow_up TEXT,            -- the follow-up instruction being worked on (see TaskManager.follow_up)
    group_id TEXT,             -- best-of-N: the attempts at one task share this
    attempt INTEGER,           -- best-of-N: which attempt (1, 2, 3)
    chosen INTEGER,            -- best-of-N: 1 for the attempt the judge kept, 0 for the others
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS reviews (
    root TEXT PRIMARY KEY,     -- "repo" or "repo@task"
    payload TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,        -- chat, task, review, title
    ref TEXT,
    started_at REAL NOT NULL,
    ended_at REAL,
    num_turns INTEGER,
    cost_usd REAL,
    is_error INTEGER
);
CREATE TABLE IF NOT EXISTS schedule_runs (
    name TEXT PRIMARY KEY,     -- a schedule from config.yaml
    last_run REAL NOT NULL     -- the due time (epoch seconds) of its latest run
);
CREATE TABLE IF NOT EXISTS approval_rules (
    reason TEXT PRIMARY KEY,   -- a kind of call the user chose to always allow, e.g. "create a commit"
    created_at REAL NOT NULL
);
-- Full-text index of what was said (user messages and replies), for History search.
CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(text);
CREATE TRIGGER IF NOT EXISTS events_fts_insert AFTER INSERT ON events
WHEN json_extract(new.payload, '$.type') IN ('user', 'text') BEGIN
    INSERT INTO events_fts (rowid, text) VALUES (new.id, json_extract(new.payload, '$.text'));
END;
CREATE TRIGGER IF NOT EXISTS events_fts_update AFTER UPDATE OF payload ON events BEGIN
    DELETE FROM events_fts WHERE rowid = old.id;
    INSERT INTO events_fts (rowid, text) SELECT new.id, json_extract(new.payload, '$.text')
    WHERE json_extract(new.payload, '$.type') IN ('user', 'text');
END;
CREATE TRIGGER IF NOT EXISTS events_fts_delete AFTER DELETE ON events BEGIN
    DELETE FROM events_fts WHERE rowid = old.id;
END;
"""


def _unlink_conversations(db: sqlite3.Connection) -> None:
    """Version 1: chats stopped being linked to a repo and all run in the workspace folder.

    Claude sessions are tied to the folder they ran in, so old ones can't be resumed; their next
    turn starts a fresh session with a recap of the conversation instead.
    """
    db.execute("UPDATE conversations SET repo = NULL, session_id = NULL")


def _index_event_text(db: sqlite3.Connection) -> None:
    """Version 2: index the text of events written before History search used full-text search."""
    db.execute(
        "INSERT INTO events_fts (rowid, text) SELECT id, json_extract(payload, '$.text') FROM events "
        "WHERE json_extract(payload, '$.type') IN ('user', 'text')"
    )


# Data migrations, applied once each in order; PRAGMA user_version counts how many have run.
MIGRATIONS = (_unlink_conversations, _index_event_text)


def _match_query(text: str) -> str | None:
    """An FTS5 query matching every word of `text` as a prefix, or None when it has no words.

    Each word is quoted, so FTS5 operators typed into the search box are searched for, not applied.
    """
    words = re.findall(r"\w+", text)
    return " ".join(f'"{w}"*' for w in words) or None


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row else None


# Task columns stored as JSON text and handed out decoded.
TASK_JSON_COLUMNS = ("pr_checks",)


def _task(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if not row:
        return None
    task = dict(row)
    for column in TASK_JSON_COLUMNS:
        if task[column] is not None:
            task[column] = json.loads(task[column])
    return task


class Store:
    def __init__(self, path: Path = DB_PATH):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        # WAL: reads never wait for a write (the UI keeps reading while agents write events).
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA busy_timeout = 5000")
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        columns = {r["name"] for r in self.db.execute("PRAGMA table_info(conversations)")}
        for name, ddl in (
            ("mode", "TEXT NOT NULL DEFAULT 'agent'"),
            ("projects", "TEXT NOT NULL DEFAULT '[]'"),  # JSON list: projects the chat has worked in
            ("title_locked", "INTEGER NOT NULL DEFAULT 0"),  # 1 once the user renames it: no auto titles
            ("model", "TEXT"),  # NULL: the configured orchestrator model
        ):
            if name not in columns:
                with self.db:
                    self.db.execute(f"ALTER TABLE conversations ADD COLUMN {name} {ddl}")
        task_columns = {r["name"] for r in self.db.execute("PRAGMA table_info(tasks)")}
        for name, ddl in (
            ("session_id", "TEXT"),
            ("phase", "TEXT"),
            ("resume_attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("timing", "TEXT"),
            ("pr_state", "TEXT"),
            ("finish_error", "TEXT"),
            ("follow_up", "TEXT"),  # the follow-up instruction a running pipeline is working on
            ("pr_checks", "TEXT"),
            ("pr_review", "TEXT"),
            ("pr_comments", "INTEGER NOT NULL DEFAULT 0"),
            ("group_id", "TEXT"),
            ("attempt", "INTEGER"),
            ("chosen", "INTEGER"),
        ):
            if name not in task_columns:
                with self.db:
                    self.db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {ddl}")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        for number, migration in enumerate(MIGRATIONS, 1):
            if version < number:
                with self.db:
                    migration(self.db)
                    self.db.execute(f"PRAGMA user_version = {number}")

    # conversations

    def create_conversation(self, repo: str | None, mode: str = "agent", title: str = "New chat") -> dict[str, Any]:
        now = time.time()
        conv_id = uuid.uuid4().hex
        with self.db:
            self.db.execute(
                "INSERT INTO conversations (id, title, repo, mode, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (conv_id, title, repo, mode, now, now),
            )
        return self.conversation(conv_id)

    def conversation(self, conv_id: str) -> dict[str, Any] | None:
        return _row(self.db.execute("SELECT * FROM conversations WHERE id = ?", (conv_id,)).fetchone())

    def conversations(self, repo: str | None = None, query: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM conversations WHERE 1=1", []
        if repo == "":
            sql += " AND repo IS NULL"
        elif repo:
            sql += " AND repo = ?"
            args.append(repo)
        if query:
            sql += " AND (title LIKE ?"
            args.append(f"%{query}%")
            if match := _match_query(query):
                sql += (" OR id IN (SELECT e.conversation_id FROM events_fts f JOIN events e ON e.id = f.rowid"
                        " WHERE events_fts MATCH ?)")
                args.append(match)
            sql += ")"
        rows = self.db.execute(sql + " ORDER BY updated_at DESC LIMIT 200", args).fetchall()
        return [dict(r) for r in rows]

    def update_conversation(self, conv_id: str, **fields: Any) -> dict[str, Any] | None:
        if fields:
            fields["updated_at"] = time.time()
            cols = ", ".join(f"{k} = ?" for k in fields)
            with self.db:
                self.db.execute(f"UPDATE conversations SET {cols} WHERE id = ?", (*fields.values(), conv_id))
        return self.conversation(conv_id)

    def delete_conversation(self, conv_id: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM events WHERE conversation_id = ?", (conv_id,))
            self.db.execute("DELETE FROM conversations WHERE id = ?", (conv_id,))

    # events

    def add_event(self, payload: dict[str, Any], conversation_id: str | None = None, task_id: str | None = None) -> int:
        with self.db:
            cur = self.db.execute(
                "INSERT INTO events (conversation_id, task_id, ts, payload) VALUES (?, ?, ?, ?)",
                (conversation_id, task_id, time.time(), json.dumps(payload)),
            )
            if conversation_id:
                self.db.execute(
                    "UPDATE conversations SET updated_at = ? WHERE id = ?", (time.time(), conversation_id)
                )
        return cur.lastrowid

    def update_event(self, event_id: int, payload: dict[str, Any]) -> None:
        with self.db:
            self.db.execute("UPDATE events SET payload = ? WHERE id = ?", (json.dumps(payload), event_id))

    def event_rows(self, conversation_id: str) -> list[tuple[int, dict[str, Any]]]:
        """A conversation's events with their row ids, oldest first."""
        rows = self.db.execute(
            "SELECT id, payload FROM events WHERE conversation_id = ? ORDER BY id", (conversation_id,)
        )
        return [(r["id"], json.loads(r["payload"])) for r in rows]

    def delete_events_from(self, conversation_id: str, event_id: int) -> None:
        """Delete a conversation's events from event_id (inclusive) onward."""
        with self.db:
            self.db.execute("DELETE FROM events WHERE conversation_id = ? AND id >= ?", (conversation_id, event_id))

    def events(self, conversation_id: str | None = None, task_id: str | None = None) -> list[dict[str, Any]]:
        if conversation_id:
            rows = self.db.execute(
                "SELECT payload FROM events WHERE conversation_id = ? ORDER BY id", (conversation_id,)
            )
        else:
            rows = self.db.execute("SELECT payload FROM events WHERE task_id = ? ORDER BY id", (task_id,))
        return [json.loads(r["payload"]) for r in rows]

    # tasks

    def create_task(self, **fields: Any) -> dict[str, Any]:
        now = time.time()
        fields |= {"status": "queued", "created_at": now, "updated_at": now}
        cols = ", ".join(fields)
        with self.db:
            self.db.execute(
                f"INSERT INTO tasks ({cols}) VALUES ({', '.join('?' * len(fields))})", tuple(fields.values())
            )
        return self.task(fields["id"])

    def task(self, task_id: str) -> dict[str, Any] | None:
        return _task(self.db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())

    def tasks(self, repo: str | None = None) -> list[dict[str, Any]]:
        if repo:
            rows = self.db.execute(
                "SELECT * FROM tasks WHERE repo = ? AND status != 'discarded' ORDER BY created_at DESC", (repo,)
            )
        else:
            rows = self.db.execute("SELECT * FROM tasks WHERE status != 'discarded' ORDER BY created_at DESC")
        return [_task(r) for r in rows]

    def group_tasks(self, group_id: str) -> list[dict[str, Any]]:
        """Best-of-N: the attempts sharing group_id, by attempt number (discarded ones included)."""
        rows = self.db.execute("SELECT * FROM tasks WHERE group_id = ? ORDER BY attempt", (group_id,))
        return [_task(r) for r in rows]

    def update_task(self, task_id: str, **fields: Any) -> dict[str, Any] | None:
        for column in TASK_JSON_COLUMNS:
            if fields.get(column) is not None:
                fields[column] = json.dumps(fields[column])
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self.db:
            self.db.execute(f"UPDATE tasks SET {cols} WHERE id = ?", (*fields.values(), task_id))
        return self.task(task_id)

    # reviews

    def save_review(self, root: str, review: dict[str, Any]) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO reviews VALUES (?, ?, ?) ON CONFLICT(root) DO UPDATE SET "
                "payload = excluded.payload, created_at = excluded.created_at",
                (root, json.dumps(review), time.time()),
            )

    def review(self, root: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT payload, created_at FROM reviews WHERE root = ?", (root,)).fetchone()
        return {**json.loads(row["payload"]), "created_at": row["created_at"]} if row else None

    # schedules

    def schedule_last_run(self, name: str) -> float | None:
        row = self.db.execute("SELECT last_run FROM schedule_runs WHERE name = ?", (name,)).fetchone()
        return row["last_run"] if row else None

    def set_schedule_last_run(self, name: str, when: float) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO schedule_runs VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET last_run = excluded.last_run",
                (name, when),
            )

    # approval rules

    def approval_rules(self) -> list[str]:
        return [r["reason"] for r in self.db.execute("SELECT reason FROM approval_rules ORDER BY created_at")]

    def add_approval_rule(self, reason: str) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO approval_rules VALUES (?, ?)", (reason, time.time()))

    def remove_approval_rule(self, reason: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM approval_rules WHERE reason = ?", (reason,))

    # runs (cost accounting)

    def start_run(self, kind: str, ref: str | None) -> int:
        with self.db:
            cur = self.db.execute(
                "INSERT INTO runs (kind, ref, started_at) VALUES (?, ?, ?)", (kind, ref, time.time())
            )
        return cur.lastrowid

    def finish_run(self, run_id: int, num_turns: int, cost_usd: float | None, is_error: bool) -> None:
        with self.db:
            self.db.execute(
                "UPDATE runs SET ended_at = ?, num_turns = ?, cost_usd = ?, is_error = ? WHERE id = ?",
                (time.time(), num_turns, cost_usd, int(is_error), run_id),
            )

    def usage_since(self, since: float) -> dict[str, float]:
        row = self.db.execute(
            "SELECT COUNT(*) AS runs, COALESCE(SUM(cost_usd), 0) AS cost FROM runs WHERE started_at >= ?",
            (since,),
        ).fetchone()
        return {"runs": row["runs"], "cost_usd": row["cost"]}
