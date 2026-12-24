"""Shared fixtures/builders for the autofluid test suite."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from autofluid.core.config import AutoFluidConfig
from autofluid.orchestrator.blobs import BlobStore
from autofluid.orchestrator.orchestrator import Orchestrator
from autofluid.store.database import SQLiteStore


def write_table_file(
    tmp_path: Path,
    rows: list[tuple[str, float, float]] | None = None,
    name: str = "table.csv",
) -> str:
    rows = rows or [("1", 1.0, 2.0), ("2", 3.0, 4.0)]
    lines = ["key,p1,p2"] + [f"{key},{a},{b}" for key, a, b in rows]
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def make_config(
    tmp_path: Path,
    *,
    stages: list[dict[str, Any]] | None = None,
    workers: list[dict[str, Any]] | None = None,
    table_rows: list[tuple[str, float, float]] | None = None,
) -> AutoFluidConfig:
    table_path = write_table_file(tmp_path, table_rows)
    if stages is None:
        stages = [
            {
                "name": "s1",
                "executor": "calc",
                "capabilities": ["calc"],
                "outputs": {"x": "{paths.out}/{config}.x"},
            }
        ]
    if workers is None:
        workers = [
            {
                "id": "w1",
                "capabilities": ["calc"],
                "max_jobs": 1,
                "paths": {"out": str(tmp_path / "out")},
            }
        ]
    return AutoFluidConfig.model_validate(
        {
            "daemon": {
                "data_dir": str(tmp_path / "data"),
                "log_dir": str(tmp_path / "logs"),
                "listen": "127.0.0.1:0",
                "dispatch_interval_seconds": 0.05,
                "lease_ttl_seconds": 30.0,
                "heartbeat_interval_seconds": 5.0,
                "lease_reap_interval_seconds": 1.0,
            },
            "table": {
                "source": table_path,
                "header_rows": 1,
                "key_column": 1,
                "columns": [
                    {"name": "p1", "column": 2},
                    {"name": "p2", "column": 3},
                ],
            },
            "workers": workers,
            "pipeline": {"id": "test", "stages": stages},
        }
    )


def make_orchestrator(
    tmp_path: Path,
    *,
    config: AutoFluidConfig | None = None,
    clock: Any = None,
) -> tuple[Orchestrator, SQLiteStore, BlobStore]:
    cfg = config or make_config(tmp_path)
    store = SQLiteStore(str(tmp_path / "state.db"))
    blobs = BlobStore(str(tmp_path / "blobs"))
    kwargs: dict[str, Any] = {}
    if clock is not None:
        kwargs["clock"] = clock
    orch = Orchestrator(
        store,
        blobs,
        cfg,
        config_path=str(tmp_path / "autofluid_config.toml"),
        **kwargs,
    )
    return orch, store, blobs


class FakeWorker:
    """Captures outbound messages for one registered worker."""

    def __init__(self, worker_id: str = "w1") -> None:
        self.worker_id = worker_id
        self.messages: list[dict[str, Any]] = []
        self.fail_sends = False

    def sender(self, message: dict[str, Any]) -> bool:
        if self.fail_sends:
            return False
        self.messages.append(message)
        return True

    def assignments(self) -> list[dict[str, Any]]:
        return [msg for msg in self.messages if msg.get("type") == "assign"]

    def cancels(self) -> list[dict[str, Any]]:
        return [msg for msg in self.messages if msg.get("type") == "cancel"]


def artifact_for(
    path: Path,
    *,
    kind: str,
    worker_id: str = "w1",
    blobs: BlobStore | None = None,
    blob: bool = False,
    name: str | None = None,
) -> dict[str, Any]:
    data = path.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    if blob:
        assert blobs is not None
        blobs.put_bytes(data)
        location = f"blob://{sha}"
    else:
        location = f"agent://{worker_id}/{path}"
    return {
        "kind": kind,
        "name": name or path.name,
        "location": location,
        "size": len(data),
        "sha256": sha,
    }


def result_message(
    assignment: dict[str, Any],
    *,
    status: str = "succeeded",
    artifacts: list[dict[str, Any]] | None = None,
    error: str = "",
    exit_code: int | None = None,
) -> dict[str, Any]:
    return {
        "type": "result",
        "job_id": assignment["job_id"],
        "attempt_no": assignment["attempt_no"],
        "generation": assignment["generation"],
        "status": status,
        "exit_code": exit_code if exit_code is not None else (0 if status == "succeeded" else 1),
        "error": error,
        "artifacts": artifacts or [],
    }
