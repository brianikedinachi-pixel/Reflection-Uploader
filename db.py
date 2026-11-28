import os
import sqlite3
from datetime import datetime, timedelta

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    target_date   TEXT PRIMARY KEY,   -- the day the reading is for, e.g. 2026-11-28
    weekday       TEXT NOT NULL,
    file_name     TEXT,
    file_modified TEXT,
    posted_at     TEXT,
    status        TEXT NOT NULL,      -- posted | dry-run | waiting | missing
    attempts      INTEGER DEFAULT 1,
    note          TEXT,
    content       TEXT,               -- the cleaned reading text (editable on the dashboard)
    edited_at     TEXT                -- set when someone edits the text by hand
);
CREATE TABLE IF NOT EXISTS logs (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    level   TEXT NOT NULL,
    message TEXT NOT NULL
);
"""

DONE_STATUSES = ("posted", "dry-run")


def _now() -> str:
    return datetime.now(config.TZ).isoformat(timespec="seconds")


def _connect():
    folder = os.path.dirname(config.DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _write(sql: str, params: tuple = ()):
    conn = _connect()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _read(sql: str, params: tuple = ()) -> list:
    conn = _connect()
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def init_db():
    conn = _connect()
    try:
        conn.executescript(SCHEMA)
        # Databases made by the earlier version lack the newer columns; add them.
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(readings)")}
        for column in ("content", "edited_at"):
            if column not in existing:
                conn.execute(f"ALTER TABLE readings ADD COLUMN {column} TEXT")
        conn.commit()
    finally:
        conn.close()


def log(level: str, message: str):
    print(f"[{level}] {message}", flush=True)
    last = _read("SELECT ts, level, message FROM logs ORDER BY id DESC LIMIT 1")
    if last and last[0]["level"] == level and last[0]["message"] == message:
        try:
            age = datetime.now(config.TZ) - datetime.fromisoformat(last[0]["ts"])
            if age < timedelta(minutes=5):
                return  # same line as a moment ago: don't repeat it
        except ValueError:
            pass
    _write("INSERT INTO logs (ts, level, message) VALUES (?, ?, ?)", (_now(), level, message))


def save_reading(target_date, weekday, file_name, file_modified, status, attempts, note="", content=None):
    """Creates or updates a day's row. `content=None` keeps whatever text is already stored."""
    posted_at = _now() if status in DONE_STATUSES else None
    _write(
        """
        INSERT INTO readings (target_date, weekday, file_name, file_modified, posted_at, status, attempts, note, content)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(target_date) DO UPDATE SET
            weekday=excluded.weekday,
            file_name=CASE WHEN excluded.file_name != '' THEN excluded.file_name ELSE readings.file_name END,
            file_modified=CASE WHEN excluded.file_modified != '' THEN excluded.file_modified ELSE readings.file_modified END,
            posted_at=excluded.posted_at,
            status=excluded.status, attempts=excluded.attempts, note=excluded.note,
            content=COALESCE(excluded.content, readings.content),
            edited_at=CASE WHEN excluded.content IS NOT NULL THEN NULL ELSE readings.edited_at END
        """,
        (target_date, weekday, file_name, file_modified, posted_at, status, attempts, note, content),
    )


def get_reading(target_date: str):
    rows = _read("SELECT * FROM readings WHERE target_date=?", (target_date,))
    return rows[0] if rows else None


def update_content(target_date: str, content: str):
    _write("UPDATE readings SET content=?, edited_at=? WHERE target_date=?", (content, _now(), target_date))


def mark_uploaded(target_date: str, status: str):
    _write(
        "UPDATE readings SET status=?, posted_at=?, note='' WHERE target_date=?",
        (status, _now(), target_date),
    )


def set_status(target_date: str, status: str, note: str = "", attempts=None):
    """Changes only the status and note of a day (never its file name or text)."""
    if attempts is None:
        _write("UPDATE readings SET status=?, note=?, posted_at=NULL WHERE target_date=?", (status, note, target_date))
    else:
        _write(
            "UPDATE readings SET status=?, note=?, attempts=?, posted_at=NULL WHERE target_date=?",
            (status, note, attempts, target_date),
        )


def is_done(target_date: str) -> bool:
    row = get_reading(target_date)
    return bool(row and row["status"] in DONE_STATUSES)


def already_posted(target_date: str) -> bool:
    row = get_reading(target_date)
    return bool(row and row["status"] == "posted")


# Once a day's file has been found, searching Drive for that day is over for good.
FOUND_STATUSES = ("uploading", "posted", "dry-run", "failed", "found")


def convert_test_rows():
    """Live mode: rows saved in test mode were never uploaded. Mark them so they get uploaded."""
    _write(
        "UPDATE readings SET status='found', note='Found earlier in test mode. Not uploaded yet.', posted_at=NULL "
        "WHERE status='dry-run'"
    )


def search_finished(target_date: str) -> bool:
    """True when the day's file was already found, so nothing may search for it again (or overwrite its text)."""
    row = get_reading(target_date)
    return bool(row and row["status"] in FOUND_STATUSES)


def readings_with_content(limit: int = 60) -> list:
    return _read(
        "SELECT target_date, weekday, status, edited_at FROM readings "
        "WHERE content IS NOT NULL AND content != '' ORDER BY target_date DESC LIMIT ?",
        (limit,),
    )


def recent_readings(limit: int = 30) -> list:
    return _read("SELECT * FROM readings ORDER BY target_date DESC LIMIT ?", (limit,))


def recent_logs(limit: int = 60) -> list:
    return _read("SELECT * FROM logs ORDER BY id DESC LIMIT ?", (limit,))


def prune_logs(days: int = 3, keep: int = 500):
    """Keeps the activity log short: drops entries older than `days` days and anything past the newest `keep`."""
    cutoff = (datetime.now(config.TZ) - timedelta(days=days)).isoformat(timespec="seconds")
    _write("DELETE FROM logs WHERE ts < ?", (cutoff,))
    _write("DELETE FROM logs WHERE id NOT IN (SELECT id FROM logs ORDER BY id DESC LIMIT ?)", (keep,))


def clear_logs():
    _write("DELETE FROM logs")
