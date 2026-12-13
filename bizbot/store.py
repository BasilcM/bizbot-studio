"""SQLite storage. One file, no server: easy to run on your own machine."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, chars INTEGER NOT NULL,
  visibility TEXT NOT NULL DEFAULT 'public', created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS chunks (
  id INTEGER PRIMARY KEY, document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  ord INTEGER NOT NULL, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS memory (
  id INTEGER PRIMARY KEY, text TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS conversations (
  id INTEGER PRIMARY KEY, channel TEXT NOT NULL, user_ref TEXT NOT NULL, started_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY, conversation_id INTEGER NOT NULL REFERENCES conversations(id),
  role TEXT NOT NULL, text TEXT NOT NULL, sources TEXT, latency_ms INTEGER, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS feedback (
  id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL REFERENCES messages(id),
  rating INTEGER NOT NULL, note TEXT, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS dataset (
  id INTEGER PRIMARY KEY, question TEXT NOT NULL, answer TEXT NOT NULL, source TEXT,
  origin TEXT NOT NULL, approved INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL, progress REAL NOT NULL,
  detail TEXT, metrics TEXT, created_at REAL NOT NULL, finished_at REAL);
CREATE TABLE IF NOT EXISTS fix_requests (
  id INTEGER PRIMARY KEY, feature TEXT NOT NULL, error_id TEXT, note TEXT,
  status TEXT NOT NULL DEFAULT 'pending', result TEXT, log TEXT, created_at REAL NOT NULL, decided_at REAL);
CREATE TABLE IF NOT EXISTS model_requests (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, provider TEXT NOT NULL, model TEXT,
  note TEXT, status TEXT NOT NULL DEFAULT 'pending', admin_note TEXT,
  created_at REAL NOT NULL, decided_at REAL);
"""


class Store:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        with self.conn() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def conn(self):
        c = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        try:
            yield c
            c.commit()
        finally:
            c.close()

    def rows(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with self.conn() as c:
            return [dict(r) for r in c.execute(sql, params)]

    def one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        r = self.rows(sql, params)
        return r[0] if r else None

    def exec(self, sql: str, params: tuple = ()) -> int:
        with self._lock, self.conn() as c:
            return c.execute(sql, params).lastrowid

    # settings ---------------------------------------------------------------
    def get(self, key: str, default: Any = None) -> Any:
        r = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(r["value"]) if r else default

    def set(self, key: str, value: Any) -> None:
        self.exec("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, json.dumps(value)))

    @staticmethod
    def now() -> float:
        return time.time()
