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
    base_branch TEXT,          -- the branch it started from and its PR targets; NULL: the repo's
    hold_merge INTEGER NOT NULL DEFAULT 0,  -- 1: the user wants to merge its PR, so never automatically
    model TEXT,                -- the implementer's model when not models.implementer (important tasks)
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
-- Plan limit readings, one per window each time Claude Code reports them (at the start of a run).
CREATE TABLE IF NOT EXISTS limit_readings (
    ts REAL NOT NULL,
    window TEXT NOT NULL,      -- five_hour, seven_day, ...
    utilization REAL NOT NULL, -- 0-1
    resets_at REAL
);
CREATE INDEX IF NOT EXISTS limit_readings_ts ON limit_readings (window, ts);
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


def _split_session_costs(db: sqlite3.Connection) -> None:
    """Version 3: costs recorded for resumed sessions were the session's running total.

    Claude Code reports total_cost_usd for the whole session, earlier turns included, so every
    resumed chat turn and every resumed task run counted all the runs before it again. Keep each
    run's own share instead.
    """
    # Chats: a turn whose message went to an existing session resumed it, so its total includes
    # the previous turn's. A compaction starts a new session.
    owners = db.execute(
        "SELECT DISTINCT conversation_id FROM events WHERE conversation_id IS NOT NULL "
        "AND json_extract(payload, '$.type') = 'result'"
    ).fetchall()
    for (conv_id,) in owners:
        before: float | None = None
        resumed = False
        for row in db.execute(
            "SELECT id, ts, payload FROM events WHERE conversation_id = ? ORDER BY id", (conv_id,)
        ).fetchall():
            event = json.loads(row["payload"])
            if event["type"] == "user":
                resumed = bool(event.get("session_id"))
            elif event["type"] == "compacted":
                before = None
            elif event["type"] == "result" and (total := event.get("cost_usd")) is not None:
                if resumed and before is not None and total >= before:
                    event["cost_usd"], event["session_cost_usd"] = total - before, total
                    db.execute("UPDATE events SET payload = ? WHERE id = ?", (json.dumps(event), row["id"]))
                    db.execute(
                        "UPDATE runs SET cost_usd = ?, session_cost = ? WHERE kind = 'chat' AND ref = ? "
                        "AND ABS(cost_usd - ?) < 1e-9 AND ABS(COALESCE(ended_at, started_at) - ?) < 30",
                        (total - before, total, conv_id, total, row["ts"]),
                    )
                before = total
    # Tasks: each run after the first resumes the implementer's session (fix rounds, follow-ups,
    # restarts), so a total at or above the run before it includes that run.
    before_by_task: dict[str, float] = {}
    for row in db.execute("SELECT id, ref, cost_usd FROM runs WHERE kind = 'task' ORDER BY id").fetchall():
        total = row["cost_usd"]
        if total is None:
            continue
        before = before_by_task.get(row["ref"])
        if before and total >= before:
            db.execute(
                "UPDATE runs SET cost_usd = ?, session_cost = ? WHERE id = ?", (total - before, total, row["id"])
            )
        before_by_task[row["ref"]] = total


def _split_first_tracked_costs(db: sqlite3.Connection) -> None:
    """Version 4: the first run of a chat or task after version 3 resumed a session whose earlier
    runs had no session recorded, so it kept the session's running total. Take off the total the
    run before it had reached."""
    for conv_id, in db.execute(
        "SELECT DISTINCT conversation_id FROM events WHERE conversation_id IS NOT NULL "
        "AND payload LIKE '%session_cost_usd%'"
    ).fetchall():
        before: float | None = None
        resumed = False
        for row in db.execute(
            "SELECT id, ts, payload FROM events WHERE conversation_id = ? ORDER BY id", (conv_id,)
        ).fetchall():
            event = json.loads(row["payload"])
            if event["type"] == "user":
                resumed = bool(event.get("session_id"))
            elif event["type"] == "compacted":
                before = None
            elif event["type"] == "result" and (cost := event.get("cost_usd")) is not None:
                total = event.get("session_cost_usd", cost)
                if "tokens" in event:  # the first run with tracked usage: fix it if needed, then stop
                    if resumed and before is not None and cost == total and total >= before:
                        event["cost_usd"] = total - before
                        db.execute("UPDATE events SET payload = ? WHERE id = ?", (json.dumps(event), row["id"]))
                        db.execute(
                            "UPDATE runs SET cost_usd = ? WHERE kind = 'chat' AND ref = ? AND ABS(cost_usd - ?) < 1e-9 "
                            "AND ABS(COALESCE(ended_at, started_at) - ?) < 30",
                            (total - before, conv_id, total, row["ts"]),
                        )
                    break
                before = total
    for ref, in db.execute("SELECT DISTINCT ref FROM runs WHERE kind = 'task' AND session_id IS NOT NULL").fetchall():
        runs = db.execute(
            "SELECT id, cost_usd, session_cost, session_id FROM runs WHERE kind = 'task' AND ref = ? ORDER BY id",
            (ref,),
        ).fetchall()
        first = next((i for i, r in enumerate(runs) if r["session_id"]), None)
        if not first:
            continue
        run, prev = runs[first], runs[first - 1]
        before = prev["session_cost"] if prev["session_cost"] is not None else prev["cost_usd"]
        cost = run["cost_usd"]
        if before and cost is not None and cost == run["session_cost"] and cost >= before:
            db.execute("UPDATE runs SET cost_usd = ? WHERE id = ?", (cost - before, run["id"]))


RUN_END_SLACK_S = 120
# Token kinds weighted by their price relative to plain input tokens: cache writes (1-hour) cost 2x,
# cache reads 0.1x, output 5x. The same for every current model, so one rate per model scales it.
WEIGHTED_TOKENS = "input_tokens + 2 * cache_write_tokens + 0.1 * cache_read_tokens + 5 * output_tokens"


# Data migrations, applied once each in order; PRAGMA user_version counts how many have run.
MIGRATIONS = (_unlink_conversations, _index_event_text, _split_session_costs, _split_first_tracked_costs)


def _match_query(text: str) -> str | None:
    """An FTS5 query matching every word of `text` as a prefix, or None when it has no words.

    Each word is quoted, so FTS5 operators typed into the search box are searched for, not applied.
    """
    words = re.findall(r"\w+", text)
    return " ".join(f'"{w}"*' for w in words) or None


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row else None


RUN_USAGE_COLUMNS = (
    "session_id", "session_cost", "model", "input_tokens", "cache_write_tokens", "cache_read_tokens",
    "output_tokens", "limit_5h",
)
# The usage figures every usage query returns, summed over the runs it selects.
USAGE_TOTALS = (
    "COUNT(*) AS runs, COALESCE(SUM(cost_usd), 0) AS cost_usd, COALESCE(SUM(num_turns), 0) AS turns, "
    "COALESCE(SUM(input_tokens), 0) AS input_tokens, COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens, "
    "COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens, COALESCE(SUM(output_tokens), 0) AS output_tokens, "
    "COALESCE(SUM(COALESCE(ended_at, started_at) - started_at), 0) AS seconds, "
    "COALESCE(SUM(is_error), 0) AS errors, MIN(started_at) AS first_at, MAX(started_at) AS last_at"
)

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
            ("model", "TEXT"),
            ("base_branch", "TEXT"),
            ("hold_merge", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in task_columns:
                with self.db:
                    self.db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {ddl}")
        run_columns = {r["name"] for r in self.db.execute("PRAGMA table_info(runs)")}
        for name, ddl in (
            ("session_id", "TEXT"),
            ("session_cost", "REAL"),  # the session's running total as Claude Code reports it
            ("model", "TEXT"),
            ("input_tokens", "INTEGER"),
            ("cache_write_tokens", "INTEGER"),
            ("cache_read_tokens", "INTEGER"),
            ("output_tokens", "INTEGER"),
            ("limit_5h", "REAL"),  # the 5-hour limit's utilization (0-1) when the run started
        ):
            if name not in run_columns:
                with self.db:
                    self.db.execute(f"ALTER TABLE runs ADD COLUMN {name} {ddl}")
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

    def finish_run(
        self, run_id: int, num_turns: int, cost_usd: float | None, is_error: bool, **usage: Any,
    ) -> None:
        """usage: any of session_id, session_cost, model, the four token counts, limit_5h."""
        fields = {k: v for k, v in usage.items() if k in RUN_USAGE_COLUMNS}
        sets = "".join(f", {k} = ?" for k in fields)
        with self.db:
            self.db.execute(
                f"UPDATE runs SET ended_at = ?, num_turns = ?, cost_usd = ?, is_error = ?{sets} WHERE id = ?",
                (time.time(), num_turns, cost_usd, int(is_error), *fields.values(), run_id),
            )

    def session_cost(self, session_id: str) -> float | None:
        """The running total Claude Code last reported for a session, to take a resumed run's own share."""
        row = self.db.execute(
            "SELECT session_cost FROM runs WHERE session_id = ? AND session_cost IS NOT NULL ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return row["session_cost"] if row else None

    def legacy_session_cost(self, kind: str, ref: str | None) -> float | None:
        """The running total after a chat's or task's last run recorded before runs kept their session,
        for its first resume after that: that run's session is the one being resumed."""
        if ref is None or self.db.execute(
            "SELECT 1 FROM runs WHERE kind = ? AND ref = ? AND session_id IS NOT NULL LIMIT 1", (kind, ref)
        ).fetchone():
            return None
        row = self.db.execute(
            "SELECT COALESCE(session_cost, cost_usd) AS total FROM runs WHERE kind = ? AND ref = ? "
            "AND ended_at IS NOT NULL ORDER BY id DESC LIMIT 1",
            (kind, ref),
        ).fetchone()
        return row["total"] if row else None

    def add_limit_readings(self, windows: dict[str, Any]) -> None:
        now = time.time()
        rows = [
            (now, name, float(w["utilization"]), w.get("resetsAt"))
            for name, w in windows.items() if isinstance(w, dict) and w.get("utilization") is not None
        ]
        with self.db:
            self.db.executemany(
                "INSERT INTO limit_readings (ts, window, utilization, resets_at) VALUES (?, ?, ?, ?)", rows
            )

    def latest_limits(self) -> dict[str, dict[str, Any]]:
        """Each plan window's last reading, while that window has not reset yet: what the limits were
        before a restart, until the next model call reports them again."""
        now = time.time()
        rows = self.db.execute(
            "SELECT window, utilization, resets_at FROM limit_readings r WHERE ts = "
            "(SELECT MAX(ts) FROM limit_readings WHERE window = r.window)"
        ).fetchall()
        return {
            r["window"]: {"utilization": r["utilization"], "resetsAt": r["resets_at"]}
            for r in rows if r["resets_at"] and r["resets_at"] > now
        }

    def usage_since(self, since: float) -> dict[str, float]:
        row = self.db.execute(
            "SELECT COUNT(*) AS runs, COALESCE(SUM(cost_usd), 0) AS cost FROM runs WHERE started_at >= ?",
            (since,),
        ).fetchone()
        return {"runs": row["runs"], "cost_usd": row["cost"]}

    def limit_per_dollar(self, since: float) -> float | None:
        """How much of the 5-hour limit a dollar of API-equivalent usage has used up lately.

        For each 5-hour window: how far the limit rose from its first reading to its last, against
        what the runs that ended in that stretch cost. Readings come with every model call, so
        comparing neighbouring readings would miss most of the rise. Use of the same plan elsewhere
        (Claude Code in a terminal, claude.ai) also raises the limit, so this errs high.
        """
        rise = cost = 0.0
        for window in self.db.execute(
            "SELECT resets_at, MIN(ts) AS first_ts, MAX(ts) AS last_ts FROM limit_readings "
            "WHERE window = 'five_hour' AND ts >= ? GROUP BY resets_at HAVING COUNT(*) > 1",
            (since,),
        ).fetchall():
            first, last = (
                self.db.execute(
                    "SELECT utilization FROM limit_readings WHERE window = 'five_hour' AND resets_at IS ? AND ts = ? "
                    "ORDER BY rowid LIMIT 1",
                    (window["resets_at"], ts),
                ).fetchone()[0]
                for ts in (window["first_ts"], window["last_ts"])
            )
            # A run's last reading comes as its last model call starts answering, a little before the
            # run ends; but a run that ends after the next window's first reading belongs to that one.
            end = window["last_ts"] + RUN_END_SLACK_S
            following = self.db.execute(
                "SELECT MIN(ts) FROM limit_readings WHERE window = 'five_hour' AND ts > ?", (window["last_ts"],)
            ).fetchone()[0]
            spent = self.db.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM runs WHERE ended_at > ? AND ended_at <= ?",
                (window["first_ts"], min(end, following) if following else end),
            ).fetchone()[0]
            if spent > 0 and last > first:
                rise += last - first
                cost += spent
        return rise / cost if cost >= 1 and rise > 0 else None

    def unit_costs(self) -> dict[str, float]:
        """Dollars per weighted token for each model, from the runs it finished: a live estimate of a
        run's cost while it goes, before its result reports the real one. See WEIGHTED_TOKENS."""
        return {
            r["model"]: r["cost"] / r["weighted"]
            for r in self.db.execute(
                f"SELECT model, SUM(cost_usd) AS cost, SUM({WEIGHTED_TOKENS}) AS weighted FROM runs "
                "WHERE model IS NOT NULL AND cost_usd > 0 AND output_tokens IS NOT NULL GROUP BY model"
            )
            if r["weighted"]
        }

    def usage_groups(self, since: float, by: str) -> list[dict[str, Any]]:
        """Usage totals since a time, grouped by "kind", "model", or "ref" (a chat, task or review)."""
        if by not in ("kind", "model", "ref"):
            raise ValueError(by)
        return [dict(r) for r in self.db.execute(
            f"SELECT {by} AS key, {USAGE_TOTALS}, MIN(kind) AS kind FROM runs WHERE started_at >= ? "
            f"GROUP BY {by} ORDER BY cost_usd DESC",
            (since,),
        )]

    def usage_total(self, since: float) -> dict[str, Any]:
        return dict(self.db.execute(f"SELECT {USAGE_TOTALS} FROM runs WHERE started_at >= ?", (since,)).fetchone())

    def task_usage(self) -> dict[str, dict[str, Any]]:
        """Usage per task, all time: its implementer runs, plus the reviews of its worktree (ref repo@task)."""
        rows = self.db.execute(
            f"SELECT CASE WHEN kind = 'review' THEN substr(ref, instr(ref, '@') + 1) ELSE ref END AS task, "
            f"{USAGE_TOTALS}, SUM(kind = 'review') AS reviews, GROUP_CONCAT(DISTINCT model) AS models "
            "FROM runs WHERE (kind = 'task' OR (kind = 'review' AND ref LIKE '%@%')) GROUP BY task"
        )
        return {r["task"]: dict(r) for r in rows}

    def usage_of(self, ref: str) -> dict[str, Any]:
        return dict(self.db.execute(f"SELECT {USAGE_TOTALS} FROM runs WHERE ref = ?", (ref,)).fetchone())
