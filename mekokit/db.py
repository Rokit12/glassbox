"""Tiny SQL helper: YugabyteDB / Postgres when DATABASE_URL is set, SQLite otherwise.

Write SQL with `?` placeholders; they are translated for psycopg.
"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable


class DB:
    def __init__(self, database_url: str, sqlite_path: str, schema: str = ""):
        self.lock = threading.RLock()
        self.pg = database_url.startswith(("postgres://", "postgresql://"))
        if self.pg:
            import psycopg
            from psycopg.rows import dict_row

            self.conn = psycopg.connect(database_url, autocommit=True, row_factory=dict_row)
            self.backend = "yugabytedb" if ":5433" in database_url else "postgres"
        else:
            Path(sqlite_path).parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(sqlite_path, check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            self.backend = "sqlite"
        for stmt in filter(str.strip, schema.split(";")):
            self.execute(stmt)

    def _q(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.pg else sql

    def execute(self, sql: str, params: Iterable[Any] = ()) -> None:
        with self.lock:
            self.conn.cursor().execute(self._q(sql), tuple(params))
            if not self.pg:
                self.conn.commit()

    def executemany(self, sql: str, rows: list[tuple]) -> None:
        with self.lock:
            self.conn.cursor().executemany(self._q(sql), rows)
            if not self.pg:
                self.conn.commit()

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        with self.lock:
            cur = self.conn.cursor()
            cur.execute(self._q(sql), tuple(params))
            return [dict(r) for r in cur.fetchall()]

    def one(self, sql: str, params: Iterable[Any] = ()) -> dict | None:
        r = self.query(sql, params)
        return r[0] if r else None
