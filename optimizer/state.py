"""SQLite-backed state, used for resume and for the final report."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .source import Entry

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    input TEXT NOT NULL,
    output TEXT NOT NULL,
    params_json TEXT NOT NULL,
    status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    run_id TEXT NOT NULL,
    key TEXT NOT NULL,
    rel TEXT NOT NULL,
    kind TEXT NOT NULL,
    src_size INTEGER NOT NULL,
    src_fingerprint TEXT NOT NULL,
    src_sha256 TEXT,
    dest_rel TEXT NOT NULL,
    operation TEXT NOT NULL,
    status TEXT NOT NULL,
    dest_size INTEGER,
    dest_sha256 TEXT,
    params_json TEXT NOT NULL,
    verification TEXT,
    reason TEXT,
    error TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, key),
    FOREIGN KEY (run_id) REFERENCES runs(run_id)
);
CREATE INDEX IF NOT EXISTS files_run_idx ON files(run_id);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_run_id() -> str:
    return uuid.uuid4().hex


class State:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def start_run(
        self,
        run_id: str,
        input_path: str,
        output_path: str,
        params: dict,
    ) -> None:
        self.conn.execute(
            "INSERT INTO runs(run_id, started_at, input, output, params_json, status) "
            "VALUES (?, ?, ?, ?, ?, 'running')",
            (run_id, now_iso(), input_path, output_path,
             json.dumps(params, sort_keys=True, ensure_ascii=False)),
        )
        self.conn.commit()

    def find_resume_run(self, input_path: str, output_path: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM runs WHERE input=? AND output=? "
            "ORDER BY started_at DESC, rowid DESC LIMIT 1",
            (input_path, output_path),
        ).fetchone()
        return dict(row) if row else None

    def set_run_params(self, run_id: str, params: dict) -> None:
        self.conn.execute(
            "UPDATE runs SET params_json=?, status='running' WHERE run_id=?",
            (json.dumps(params, sort_keys=True, ensure_ascii=False), run_id),
        )
        self.conn.commit()

    def finish_run(self, run_id: str, status: str) -> None:
        self.conn.execute(
            "UPDATE runs SET status=?, finished_at=? WHERE run_id=?",
            (status, now_iso(), run_id),
        )
        self.conn.commit()

    def records(self, run_id: str) -> dict[str, dict]:
        rows = self.conn.execute(
            "SELECT * FROM files WHERE run_id=?", (run_id,),
        ).fetchall()
        return {row["key"]: dict(row) for row in rows}

    def owned_paths(self, run_id: str) -> set[str]:
        rows = self.conn.execute(
            "SELECT dest_rel FROM files WHERE run_id=? AND status IN ('converted','copied')",
            (run_id,),
        ).fetchall()
        return {row["dest_rel"] for row in rows}

    def save(
        self,
        run_id: str,
        entry: Entry,
        *,
        src_fingerprint: str,
        dest_rel: str,
        operation: str,
        status: str,
        src_sha256: str | None = None,
        dest_size: int | None = None,
        dest_sha256: str | None = None,
        params: dict | None = None,
        verification: str = "",
        reason: str = "",
        error: str = "",
    ) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO files("
            "run_id, key, rel, kind, src_size, src_fingerprint, src_sha256, "
            "dest_rel, operation, status, dest_size, dest_sha256, params_json, "
            "verification, reason, error, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id, entry.key, entry.rel, entry.kind, entry.size,
                src_fingerprint, src_sha256, dest_rel, operation, status,
                dest_size, dest_sha256,
                json.dumps(params or {}, sort_keys=True, ensure_ascii=False),
                verification, reason, error, now_iso(),
            ),
        )
        self.conn.commit()

    def report_rows(self, run_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM files WHERE run_id=? ORDER BY rel, key", (run_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        self.conn.close()
