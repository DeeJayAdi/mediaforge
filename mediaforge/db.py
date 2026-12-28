"""Trwały stan w SQLite. Kolejka i daty wygaśnięcia żyją tutaj, nie w pamięci."""
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  size INTEGER NOT NULL,
  received INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL,              -- uploading | ready | invalid
  info TEXT,                         -- JSON z ffprobe
  error TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  expires_at REAL,
  source_deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  file_id TEXT NOT NULL REFERENCES files(id) ON DELETE CASCADE,
  format TEXT NOT NULL,
  quality TEXT NOT NULL,
  resolution INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL,              -- queued | running | done | failed
  progress REAL,
  attempts INTEGER NOT NULL DEFAULT 0,
  encoder TEXT,
  error TEXT,
  size INTEGER,
  created_at REAL NOT NULL,
  finished_at REAL,
  expires_at REAL
);
CREATE INDEX IF NOT EXISTS jobs_by_file ON jobs(file_id);
CREATE INDEX IF NOT EXISTS jobs_by_status ON jobs(status, created_at);
"""


class Database:
    def __init__(self, path: Path):
        self._lock = threading.RLock()
        self._con = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self._con.row_factory = sqlite3.Row
        # Jedno połączenie na wyłączność: WAL nie potrzebuje wtedy pamięci współdzielonej,
        # więc baza działa też na wolumenie sieciowym (NFS).
        self._con.execute("PRAGMA locking_mode=EXCLUSIVE")
        self._con.execute("PRAGMA journal_mode=WAL")
        # FULL: zatwierdzony zapis przetrwa także nagły zanik zasilania.
        self._con.execute("PRAGMA synchronous=FULL")
        self._con.execute("PRAGMA foreign_keys=ON")
        self._con.executescript(SCHEMA)

    def all(self, sql: str, *args) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._con.execute(sql, args).fetchall()]

    def one(self, sql: str, *args) -> dict | None:
        rows = self.all(sql, *args)
        return rows[0] if rows else None

    def run(self, sql: str, *args) -> int:
        """Wykonuje zapis i zwraca liczbę zmienionych wierszy."""
        with self._lock:
            return self._con.execute(sql, args).rowcount

    def close(self):
        with self._lock:
            self._con.close()
