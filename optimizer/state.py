"""SQLite-backed state, used for resume and for the final report."""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .source import Entry
from .util import OptimizerError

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
"""

# Exact column shape as PRAGMA table_info reports it:
# (name, declared type, notnull, primary-key position).  Anything else --
# extra columns, different types/nullability, extra tables, views,
# triggers or named indexes -- means the DB is not (only) ours and must
# not be adopted silently: a planted trigger would run on every save.
_EXPECTED_COLUMNS = {
    "runs": [
        ("run_id", "TEXT", 0, 1),
        ("started_at", "TEXT", 1, 0),
        ("finished_at", "TEXT", 0, 0),
        ("input", "TEXT", 1, 0),
        ("output", "TEXT", 1, 0),
        ("params_json", "TEXT", 1, 0),
        ("status", "TEXT", 1, 0),
    ],
    "files": [
        ("run_id", "TEXT", 1, 1),
        ("key", "TEXT", 1, 2),
        ("rel", "TEXT", 1, 0),
        ("kind", "TEXT", 1, 0),
        ("src_size", "INTEGER", 1, 0),
        ("src_fingerprint", "TEXT", 1, 0),
        ("src_sha256", "TEXT", 0, 0),
        ("dest_rel", "TEXT", 1, 0),
        ("operation", "TEXT", 1, 0),
        ("status", "TEXT", 1, 0),
        ("dest_size", "INTEGER", 0, 0),
        ("dest_sha256", "TEXT", 0, 0),
        ("params_json", "TEXT", 1, 0),
        ("verification", "TEXT", 0, 0),
        ("reason", "TEXT", 0, 0),
        ("error", "TEXT", 0, 0),
        ("updated_at", "TEXT", 1, 0),
    ],
}
# The one named index older versions created; it is dropped on open.
# Only this exact definition is tolerated, nothing else.
_LEGACY_INDEX_SQL = "create index files_run_idx on files(run_id)"

# Filenames that are not valid UTF-8 arrive as surrogateescape strings and
# sqlite3 refuses to store surrogates.  Such values are stored reversibly as
# base64 behind a marker that cannot occur in a real path (it contains NUL);
# every public read decodes them back, so callers never see the encoding.
_ENCODED_PREFIX = "\x00archive-optimizer:surrogatepass:"


def _encode_text(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raw = value.encode("utf-8", "surrogatepass")
        return _ENCODED_PREFIX + base64.b64encode(raw).decode("ascii")
    return value


def _decode_text(value: object) -> object:
    if isinstance(value, str) and value.startswith(_ENCODED_PREFIX):
        try:
            raw = base64.b64decode(
                value[len(_ENCODED_PREFIX):], validate=True
            )
            return raw.decode("utf-8", "surrogatepass")
        except (ValueError, UnicodeDecodeError):
            return value
    return value


def _decoded_row(row: sqlite3.Row) -> dict:
    return {key: _decode_text(row[key]) for key in row.keys()}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_run_id() -> str:
    return uuid.uuid4().hex


class State:
    def __init__(self, path: Path):
        self.path = path
        parent_existed = path.parent.exists()
        path.parent.mkdir(parents=True, exist_ok=True)
        if not parent_existed:
            try:
                os.chmod(path.parent, 0o700)
            except OSError:
                pass
        if not os.path.lexists(path):
            # Create the DB file private from the start instead of relying
            # on the process umask; sqlite then opens the existing file.
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
        try:
            self.conn = sqlite3.connect(path, timeout=30)
        except sqlite3.Error as exc:
            raise OptimizerError(f"state DB non apribile ({path}): {exc}") from exc
        self.conn.row_factory = sqlite3.Row
        try:
            self._validate_existing_schema()
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.executescript(_SCHEMA)
            # Redundant with the (run_id, key) primary key; drop the index
            # older versions created.  Safe: it holds no data.
            self.conn.execute("DROP INDEX IF EXISTS files_run_idx")
            self.conn.commit()
        except BaseException:
            self.conn.close()
            raise
        for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
            try:
                os.chmod(candidate, 0o600)
            except OSError:
                pass

    def _validate_existing_schema(self) -> None:
        """Refuse to write our tables into somebody else's database.

        An empty/new DB is fine.  A DB that already has objects must be
        exactly our ``runs``/``files`` schema -- no extra tables, views,
        triggers, named indexes or columns -- otherwise it is left
        untouched and reported clearly instead of being silently adopted
        (a trigger in a copied/restored DB would run on every save).
        """
        try:
            objects = self.conn.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master "
                "WHERE name NOT LIKE 'sqlite_%'"
            ).fetchall()
        except sqlite3.DatabaseError as exc:
            raise OptimizerError(
                f"il file di state non è un database SQLite valido "
                f"({self.path}): {exc}"
            ) from exc
        if not objects:
            return

        def refuse(detail: str) -> OptimizerError:
            return OptimizerError(
                f"schema del database di state non riconosciuto "
                f"({detail}): {self.path}; "
                "scegliere un altro percorso --state-db"
            )

        tables = set()
        for obj_type, name, tbl_name, sql in objects:
            if obj_type == "table" and name in _EXPECTED_COLUMNS \
                    and tbl_name == name:
                tables.add(name)
            elif obj_type == "index" and name == "files_run_idx" \
                    and tbl_name == "files" and isinstance(sql, str) \
                    and " ".join(sql.split()).rstrip(";").lower() \
                    == _LEGACY_INDEX_SQL:
                continue  # ours, dropped right after validation
            else:
                raise refuse(f"{obj_type} {name}")
        if tables != set(_EXPECTED_COLUMNS):
            raise refuse(
                "tabelle " + (", ".join(sorted(tables)) or "nessuna")
            )
        for table, expected in _EXPECTED_COLUMNS.items():
            info = self.conn.execute(f"PRAGMA table_info({table})").fetchall()
            columns = [
                (row[1], (row[2] or "").upper(), row[3], row[5])
                for row in info
            ]
            if columns != expected:
                raise refuse(f"colonne tabella {table}")
        # The files -> runs foreign key is part of the shape too.
        fks = self.conn.execute("PRAGMA foreign_key_list(files)").fetchall()
        if len(fks) != 1 or fks[0][2] != "runs" or fks[0][3] != "run_id" \
                or fks[0][4] != "run_id":
            raise refuse("foreign key tabella files")
        if self.conn.execute("PRAGMA foreign_key_list(runs)").fetchall():
            raise refuse("foreign key tabella runs")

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
            (run_id, now_iso(), _encode_text(input_path),
             _encode_text(output_path),
             json.dumps(params, sort_keys=True, ensure_ascii=True)),
        )
        self.conn.commit()

    def find_resume_run(self, input_path: str, output_path: str) -> dict | None:
        # Prefer a run that actually recorded files over a newer empty one
        # (e.g. created by a concurrent process that then lost the output
        # lock): resuming the empty run would lose the real records.
        row = self.conn.execute(
            "SELECT * FROM runs WHERE input=? AND output=? "
            "ORDER BY EXISTS (SELECT 1 FROM files "
            "                 WHERE files.run_id = runs.run_id) DESC, "
            "started_at DESC, rowid DESC LIMIT 1",
            (_encode_text(input_path), _encode_text(output_path)),
        ).fetchone()
        return _decoded_row(row) if row else None

    def set_run_params(self, run_id: str, params: dict) -> None:
        self.conn.execute(
            "UPDATE runs SET params_json=?, status='running' WHERE run_id=?",
            (json.dumps(params, sort_keys=True, ensure_ascii=True), run_id),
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
        decoded = [_decoded_row(row) for row in rows]
        return {row["key"]: row for row in decoded}

    def owned_records(self, run_id: str) -> dict[str, dict]:
        """Destinations this run produced, with their recorded identity.

        Maps ``dest_rel`` to ``{"dest_size": ..., "dest_sha256": ...}`` so
        callers can authorise replacing a file only while it still matches
        what the run wrote, instead of trusting the path alone.
        """
        rows = self.conn.execute(
            "SELECT dest_rel, dest_size, dest_sha256 FROM files "
            "WHERE run_id=? AND status IN ('converted','copied') "
            "ORDER BY updated_at, rowid",
            (run_id,),
        ).fetchall()
        return {
            _decode_text(row["dest_rel"]): {
                "dest_size": row["dest_size"],
                "dest_sha256": row["dest_sha256"],
            }
            for row in rows
        }

    def owned_paths(self, run_id: str) -> set[str]:
        return set(self.owned_records(run_id))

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
                run_id, _encode_text(entry.key), _encode_text(entry.rel),
                entry.kind, entry.size,
                _encode_text(src_fingerprint), src_sha256,
                _encode_text(dest_rel), operation, status,
                dest_size, dest_sha256,
                json.dumps(params or {}, sort_keys=True, ensure_ascii=True),
                _encode_text(verification), _encode_text(reason),
                _encode_text(error), now_iso(),
            ),
        )
        self.conn.commit()

    def report_rows(self, run_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM files WHERE run_id=?", (run_id,),
        ).fetchall()
        decoded = [_decoded_row(row) for row in rows]
        decoded.sort(key=lambda row: (row["rel"], row["key"]))
        return decoded

    def close(self) -> None:
        self.conn.close()
