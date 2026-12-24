# ruff: noqa: E301, E302, E303, E305, E306
"""Single-writer SQLite store matching docs/architecture-redesign.md §4.3."""
from __future__ import annotations
import json
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from autofluid.core.models import JobStatus, validate_transition
_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, pipeline_id TEXT NOT NULL, pipeline_snapshot TEXT NOT NULL, table_hash TEXT NOT NULL, created_at REAL NOT NULL, status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS configs (run_id TEXT NOT NULL, config_key TEXT NOT NULL, params TEXT NOT NULL, PRIMARY KEY (run_id, config_key));
CREATE TABLE IF NOT EXISTS jobs (job_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, config_key TEXT NOT NULL, stage TEXT NOT NULL, status TEXT NOT NULL, attempt_no INTEGER NOT NULL DEFAULT 0, generation INTEGER NOT NULL DEFAULT 0, lease_owner TEXT, lease_expires_at REAL, available_at REAL NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '', result_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL, updated_at REAL NOT NULL, UNIQUE (run_id, config_key, stage));
CREATE TABLE IF NOT EXISTS attempts (attempt_id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, attempt_no INTEGER NOT NULL, worker_id TEXT, started_at REAL, finished_at REAL, exit_code INTEGER, error TEXT NOT NULL DEFAULT '', expected_json TEXT NOT NULL DEFAULT '{}', result_json TEXT NOT NULL DEFAULT '{}', UNIQUE (job_id, attempt_no));
CREATE TABLE IF NOT EXISTS artifacts (artifact_id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, attempt_no INTEGER NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', location TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS workers (worker_id TEXT PRIMARY KEY, hostname TEXT NOT NULL, capabilities TEXT NOT NULL, version TEXT NOT NULL, last_seen_at REAL NOT NULL, connected INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS events (event_id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, type TEXT NOT NULL, job_id TEXT, worker_id TEXT, from_status TEXT, to_status TEXT, payload TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS engine_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_jobs_run_status ON jobs(run_id, status);
CREATE INDEX IF NOT EXISTS idx_jobs_lease_owner ON jobs(lease_owner);
CREATE INDEX IF NOT EXISTS idx_attempts_job ON attempts(job_id);
CREATE INDEX IF NOT EXISTS idx_artifacts_job ON artifacts(job_id);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(type, event_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_one_open_attempt ON attempts(job_id) WHERE finished_at IS NULL;
"""
def _loads(value: Any, fallback: Any) -> Any:
    try:
        return json.loads(value or json.dumps(fallback))
    except json.JSONDecodeError:
        return fallback
class ConcurrentModificationError(RuntimeError):
    pass
class SQLiteStore:
    def __init__(self, db_path: str) -> None:
        self.db_path = os.path.abspath(db_path)
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        for pragma in ("journal_mode=WAL", "synchronous=NORMAL", "busy_timeout=5000", "foreign_keys=ON"):
            self._conn.execute(f"PRAGMA {pragma}")
        self._init_schema()
    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")
    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.execute("INSERT OR IGNORE INTO engine_state (key, value) VALUES ('engine_status', 'idle')")
    def _one(self, sql: str, params: Any = ()) -> sqlite3.Row | None:
        with self._lock:
            row: sqlite3.Row | None = self._conn.execute(sql, params).fetchone()
        return row
    def _all(self, sql: str, params: Any = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()
    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None
    @staticmethod
    def _job(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["result_json"] = data.get("result_json") or "{}"
        return data
    @staticmethod
    def _worker(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["capabilities"] = _loads(data.get("capabilities"), [])
        data["connected"] = bool(data.get("connected"))
        return data
    @staticmethod
    def _event(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["payload"] = _loads(data.get("payload"), {})
        return data
    @staticmethod
    def _attempt(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        for key in ("expected_json", "result_json"):
            data[key] = _loads(data.get(key), {})
        return data
    @staticmethod
    def _fetch_job(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row:
        row: sqlite3.Row | None = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(f"未知任务: {job_id}")
        return row
    def create_run(self, *, pipeline_id: str, pipeline_snapshot: str, table_hash: str, configs: dict[str, dict[str, Any]], stage_names: list[str], now: float | None = None) -> dict[str, Any]:
        timestamp = time.time() if now is None else now
        run_id = uuid.uuid4().hex[:16]
        jobs: list[dict[str, Any]] = []
        with self._write() as conn:
            conn.execute(
                "INSERT INTO runs (run_id, pipeline_id, pipeline_snapshot, table_hash, created_at, status) VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, pipeline_id, pipeline_snapshot, table_hash, timestamp, "active"),
            )
            for config_key, params in configs.items():
                conn.execute("INSERT INTO configs (run_id, config_key, params) VALUES (?, ?, ?)", (run_id, config_key, json.dumps(params, ensure_ascii=False)))
                for stage in stage_names:
                    job_id = uuid.uuid4().hex[:16]
                    conn.execute(
                        "INSERT INTO jobs (job_id, run_id, config_key, stage, status, created_at, updated_at) VALUES (?, ?, ?, ?, 'pending', ?, ?)",
                        (job_id, run_id, config_key, stage, timestamp, timestamp),
                    )
                    jobs.append({
                        "job_id": job_id, "run_id": run_id, "config_key": config_key, "stage": stage,
                        "status": "pending", "attempt_no": 0, "generation": 0, "lease_owner": None,
                        "lease_expires_at": None, "available_at": 0, "error": "", "result_json": "{}",
                        "created_at": timestamp, "updated_at": timestamp,
                    })
        run = self.get_run(run_id)
        assert run is not None
        return {"run": run, "jobs": jobs}
    def get_latest_run(self) -> dict[str, Any] | None:
        return self._row(self._one("SELECT * FROM runs ORDER BY created_at DESC, rowid DESC LIMIT 1"))
    def get_run(self, run_id: str) -> dict[str, Any] | None:
        return self._row(self._one("SELECT * FROM runs WHERE run_id = ?", (run_id,)))
    def list_runs(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._all("SELECT * FROM runs ORDER BY created_at DESC, rowid DESC")]
    def update_run_status(self, run_id: str, status: str) -> None:
        with self._write() as conn:
            conn.execute("UPDATE runs SET status = ? WHERE run_id = ?", (status, run_id))
    def get_configs(self, run_id: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for row in self._all("SELECT * FROM configs WHERE run_id = ? ORDER BY rowid", (run_id,)):
            data = dict(row)
            data["params"] = _loads(data.get("params"), {})
            result.append(data)
        return result
    def get_jobs(self, *, run_id: str | None = None, status: str | None = None, stage: str | None = None, config_key: str | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (("run_id", run_id), ("status", status), ("stage", stage), ("config_key", config_key)):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        return [self._job(row) for row in self._all(f"SELECT * FROM jobs{where} ORDER BY rowid", params)]
    def get_job(self, job_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM jobs WHERE job_id = ?", (job_id,))
        return self._job(row) if row is not None else None
    def get_job_by_key(self, run_id: str, config_key: str, stage: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM jobs WHERE run_id = ? AND config_key = ? AND stage = ?", (run_id, config_key, stage))
        return self._job(row) if row is not None else None
    def lease_job(self, job_id: str, *, worker_id: str, lease_expires_at: float, expected_outputs: dict[str, str], now: float | None = None) -> dict[str, Any]:
        timestamp = time.time() if now is None else now
        with self._write() as conn:
            row = self._fetch_job(conn, job_id)
            validate_transition(job_id, row["status"], "running")
            attempt_no = int(row["attempt_no"]) + 1
            conn.execute(
                "UPDATE jobs SET status = 'running', attempt_no = ?, lease_owner = ?, lease_expires_at = ?, error = '', updated_at = ? WHERE job_id = ?",
                (attempt_no, worker_id, lease_expires_at, timestamp, job_id),
            )
            conn.execute(
                "INSERT INTO attempts (job_id, attempt_no, worker_id, started_at, expected_json) VALUES (?, ?, ?, ?, ?)",
                (job_id, attempt_no, worker_id, timestamp, json.dumps(expected_outputs, ensure_ascii=False)),
            )
            updated = self._fetch_job(conn, job_id)
        return self._job(updated)
    def transition(self, job_id: str, to_status: str, *, error: str | None = None, result_json: str | None = None, now: float | None = None) -> dict[str, Any]:
        timestamp = time.time() if now is None else now
        with self._write() as conn:
            row = self._fetch_job(conn, job_id)
            validate_transition(job_id, row["status"], to_status)
            new_error = row["error"] if error is None else error
            new_result = row["result_json"] if result_json is None else result_json
            lease_owner, lease_expires_at = row["lease_owner"], row["lease_expires_at"]
            if to_status != "running":
                lease_owner, lease_expires_at = None, None
            if row["status"] == "running" and to_status != "running":
                conn.execute(
                    "UPDATE attempts SET finished_at = ?, error = ?, result_json = ? WHERE job_id = ? AND finished_at IS NULL",
                    (timestamp, new_error, new_result, job_id),
                )
            conn.execute(
                "UPDATE jobs SET status = ?, error = ?, result_json = ?, lease_owner = ?, lease_expires_at = ?, updated_at = ? WHERE job_id = ?",
                (to_status, new_error, new_result, lease_owner, lease_expires_at, timestamp, job_id),
            )
            updated = self._fetch_job(conn, job_id)
        return self._job(updated)
    def migrate_job_status(self, job_id: str, status: str, *, error: str = "", result_json: str = "{}", now: float | None = None) -> dict[str, Any]:
        if status not in {item.value for item in JobStatus}:
            raise ValueError(f"无效状态: {status}")
        timestamp = time.time() if now is None else now
        with self._write() as conn:
            row = self._fetch_job(conn, job_id)
            from_status = str(row["status"])
            conn.execute(
                "UPDATE jobs SET status = ?, error = ?, result_json = ?, lease_owner = NULL, lease_expires_at = NULL, updated_at = ? WHERE job_id = ?",
                (status, error, result_json, timestamp, job_id),
            )
            updated = self._fetch_job(conn, job_id)
        self.append_event("job.migrated", job_id=job_id, from_status=from_status, to_status=status, payload={"error": error}, now=timestamp)
        return self._job(updated)
    def bump_generation(self, job_id: str, now: float | None = None) -> int:
        timestamp = time.time() if now is None else now
        with self._write() as conn:
            conn.execute("UPDATE jobs SET generation = generation + 1, updated_at = ? WHERE job_id = ?", (timestamp, job_id))
            row = self._fetch_job(conn, job_id)
        return int(row["generation"])
    def set_job_available(self, job_id: str, available_at: float, now: float | None = None) -> None:
        timestamp = time.time() if now is None else now
        with self._write() as conn:
            conn.execute("UPDATE jobs SET available_at = ?, updated_at = ? WHERE job_id = ?", (available_at, timestamp, job_id))
    def clear_available(self, job_id: str, now: float | None = None) -> None:
        self.set_job_available(job_id, 0.0, now=now)
    def finish_open_attempt(self, job_id: str, *, exit_code: int | None = None, error: str = "", result_json: str = "{}", now: float | None = None) -> int:
        timestamp = time.time() if now is None else now
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE attempts SET finished_at = ?, exit_code = ?, error = ?, result_json = ? WHERE job_id = ? AND finished_at IS NULL",
                (timestamp, exit_code, error, result_json, job_id),
            )
            return int(cursor.rowcount)
    def get_attempts(self, job_id: str) -> list[dict[str, Any]]:
        return [self._attempt(row) for row in self._all("SELECT * FROM attempts WHERE job_id = ? ORDER BY attempt_no", (job_id,))]
    def get_open_attempt(self, job_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM attempts WHERE job_id = ? AND finished_at IS NULL ORDER BY attempt_no DESC LIMIT 1", (job_id,))
        return self._attempt(row) if row is not None else None
    def add_artifact(self, job_id: str, attempt_no: int, *, kind: str, name: str, location: str, size: int, sha256: str, now: float | None = None) -> dict[str, Any]:
        timestamp = time.time() if now is None else now
        with self._write() as conn:
            cursor = conn.execute(
                "INSERT INTO artifacts (job_id, attempt_no, kind, name, location, size, sha256, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (job_id, attempt_no, kind, name, location, size, sha256, timestamp),
            )
            row = conn.execute("SELECT * FROM artifacts WHERE artifact_id = ?", (int(cursor.lastrowid or 0),)).fetchone()
        assert row is not None
        return dict(row)
    def get_artifacts(self, job_id: str, attempt_no: int | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM artifacts WHERE job_id = ?"
        params: list[Any] = [job_id]
        if attempt_no is not None:
            sql += " AND attempt_no = ?"
            params.append(attempt_no)
        return [dict(row) for row in self._all(sql + " ORDER BY artifact_id", params)]
    def find_artifact(self, run_id: str, config_key: str, kind: str) -> dict[str, Any] | None:
        row = self._one(
            "SELECT a.* FROM artifacts a JOIN jobs j ON j.job_id = a.job_id WHERE j.run_id = ? AND j.config_key = ? AND a.kind = ? ORDER BY a.artifact_id DESC LIMIT 1",
            (run_id, config_key, kind),
        )
        return dict(row) if row is not None else None
    def list_expired_leases(self, now: float | None = None) -> list[dict[str, Any]]:
        timestamp = time.time() if now is None else now
        rows = self._all("SELECT * FROM jobs WHERE status = 'running' AND lease_expires_at IS NOT NULL AND lease_expires_at < ? ORDER BY rowid", (timestamp,))
        return [self._job(row) for row in rows]
    def list_running_jobs_for_worker(self, worker_id: str) -> list[dict[str, Any]]:
        rows = self._all("SELECT * FROM jobs WHERE status = 'running' AND lease_owner = ? ORDER BY rowid", (worker_id,))
        return [self._job(row) for row in rows]
    def count_running_for_worker(self, worker_id: str) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM jobs WHERE status = 'running' AND lease_owner = ?", (worker_id,))
        return int(row["n"]) if row is not None else 0
    def extend_leases(self, worker_id: str, lease_expires_at: float, now: float | None = None) -> list[str]:
        timestamp = time.time() if now is None else now
        with self._write() as conn:
            rows = conn.execute("SELECT job_id FROM jobs WHERE status = 'running' AND lease_owner = ?", (worker_id,)).fetchall()
            job_ids = [str(row["job_id"]) for row in rows]
            if job_ids:
                conn.execute(
                    "UPDATE jobs SET lease_expires_at = ?, updated_at = ? WHERE status = 'running' AND lease_owner = ?",
                    (lease_expires_at, timestamp, worker_id),
                )
            conn.execute("UPDATE workers SET last_seen_at = ?, connected = 1 WHERE worker_id = ?", (timestamp, worker_id))
        return job_ids
    def upsert_worker(self, worker_id: str, *, hostname: str, version: str, capabilities: list[str], connected: bool, now: float | None = None) -> dict[str, Any]:
        timestamp = time.time() if now is None else now
        with self._write() as conn:
            conn.execute(
                "INSERT INTO workers (worker_id, hostname, capabilities, version, last_seen_at, connected) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(worker_id) DO UPDATE SET hostname = excluded.hostname, capabilities = excluded.capabilities, "
                "version = excluded.version, last_seen_at = excluded.last_seen_at, connected = excluded.connected",
                (worker_id, hostname, json.dumps(capabilities, ensure_ascii=False), version, timestamp, 1 if connected else 0),
            )
            row = conn.execute("SELECT * FROM workers WHERE worker_id = ?", (worker_id,)).fetchone()
        assert row is not None
        return self._worker(row)
    def set_worker_connected(self, worker_id: str, connected: bool, now: float | None = None) -> None:
        timestamp = time.time() if now is None else now
        with self._write() as conn:
            conn.execute("UPDATE workers SET connected = ?, last_seen_at = ? WHERE worker_id = ?", (1 if connected else 0, timestamp, worker_id))
    def touch_worker(self, worker_id: str, now: float | None = None) -> None:
        timestamp = time.time() if now is None else now
        with self._write() as conn:
            conn.execute("UPDATE workers SET last_seen_at = ?, connected = 1 WHERE worker_id = ?", (timestamp, worker_id))
    def get_worker(self, worker_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM workers WHERE worker_id = ?", (worker_id,))
        return self._worker(row) if row is not None else None
    def list_workers(self) -> list[dict[str, Any]]:
        return [self._worker(row) for row in self._all("SELECT * FROM workers ORDER BY worker_id")]
    def append_event(self, event_type: str, *, job_id: str | None = None, worker_id: str | None = None, from_status: str | None = None, to_status: str | None = None, payload: dict[str, Any] | None = None, now: float | None = None, max_events: int | None = None) -> dict[str, Any]:
        timestamp = time.time() if now is None else now
        payload_json = json.dumps(payload or {}, ensure_ascii=False)
        with self._write() as conn:
            cursor = conn.execute(
                "INSERT INTO events (ts, type, job_id, worker_id, from_status, to_status, payload) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (timestamp, event_type, job_id, worker_id, from_status, to_status, payload_json),
            )
            event_id = int(cursor.lastrowid or 0)
            if max_events and event_id % 200 == 0:
                conn.execute(
                    "DELETE FROM events WHERE event_id NOT IN (SELECT event_id FROM events ORDER BY event_id DESC LIMIT ?)",
                    (max_events,),
                )
        return {
            "event_id": event_id, "ts": timestamp, "type": event_type, "job_id": job_id, "worker_id": worker_id,
            "from_status": from_status, "to_status": to_status, "payload": payload or {},
        }
    def get_events(self, *, after_id: int = 0, types: tuple[str, ...] | None = None, job_id: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
        clauses = ["event_id > ?"]
        params: list[Any] = [after_id]
        if types:
            clauses.append(f"type IN ({','.join('?' for _ in types)})")
            params.extend(types)
        if job_id is not None:
            clauses.append("job_id = ?")
            params.append(job_id)
        params.append(limit)
        rows = self._all(f"SELECT * FROM events WHERE {' AND '.join(clauses)} ORDER BY event_id LIMIT ?", params)
        return [self._event(row) for row in rows]
    def max_event_id(self) -> int:
        row = self._one("SELECT MAX(event_id) AS m FROM events")
        return int(row["m"]) if row is not None and row["m"] is not None else 0
    def get_engine_state(self, key: str, default: str = "") -> str:
        row = self._one("SELECT value FROM engine_state WHERE key = ?", (key,))
        return str(row["value"]) if row is not None else default
    def set_engine_state(self, key: str, value: str) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO engine_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
    def get_engine_status(self) -> str:
        return self.get_engine_state("engine_status", "idle")
    def set_engine_status(self, status: str) -> None:
        self.set_engine_state("engine_status", status)
    def status_counts(self, run_id: str) -> dict[str, dict[str, int]]:
        rows = self._all("SELECT stage, status, COUNT(*) AS n FROM jobs WHERE run_id = ? GROUP BY stage, status ORDER BY stage", (run_id,))
        counts: dict[str, dict[str, int]] = {}
        for row in rows:
            counts.setdefault(str(row["stage"]), {})[str(row["status"])] = int(row["n"])
        return counts
    def count_configs(self, run_id: str) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM configs WHERE run_id = ?", (run_id,))
        return int(row["n"]) if row is not None else 0
