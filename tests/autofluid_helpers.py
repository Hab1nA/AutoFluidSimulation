"""Shared builders/fakes for the autofluid test suite."""
from __future__ import annotations
import hashlib
from pathlib import Path
from typing import Any
from autofluid.core.config import AutoFluidConfig
from autofluid.orchestrator.blobs import BlobStore
from autofluid.orchestrator.orchestrator import Orchestrator
from autofluid.store.database import SQLiteStore
class Clock:
    def __init__(self, start: float = 1000.0): self.now = start
    def __call__(self): return self.now
    def advance(self, seconds: float): self.now += seconds
class FakeWorker:
    def __init__(self, worker_id: str = "w1"): self.worker_id, self.messages, self.consumed = worker_id, [], 0
    def sender(self, message): return self.messages.append(message) or True
    def assignments(self): return [m for m in self.messages if m.get("type") == "assign"]
    def cancels(self): return [m for m in self.messages if m.get("type") == "cancel"]
def stage(name: str, deps=(), *, executor: str = "calc", outputs=None, **kw) -> dict[str, Any]:
    return {"name": name, "executor": executor, "capabilities": [executor], "depends_on": list(deps), "outputs": outputs or {"out": "{paths.out}/{config}.out"}, **kw}
def chain(*names: str, **kw) -> list[dict[str, Any]]: return [stage(name, names[:index], **kw) for index, name in enumerate(names)]
def job_by_key(store: SQLiteStore, key: str, stage_name: str): return store.get_job_by_key(store.get_latest_run()["run_id"], key, stage_name)
def worker_cfg(tmp_path: Path, wid: str = "w1", caps=("calc",), max_jobs: int = 1, token: str = "", **paths) -> dict[str, Any]:
    return {"id": wid, "capabilities": list(caps), "max_jobs": max_jobs, "token": token, "paths": {"out": str(tmp_path / f"out_{wid}"), **{k: str(v) for k, v in paths.items()}}}
def make_config(tmp_path: Path, *, stages=None, workers=None, table_rows=None) -> AutoFluidConfig:
    rows = table_rows or [("1", 1.0, 2.0), ("2", 3.0, 4.0)]
    table_path = tmp_path / "table.csv"
    table_path.write_text("key,p1,p2\n" + "".join(f"{k},{a},{b}\n" for k, a, b in rows), encoding="utf-8")
    return AutoFluidConfig.model_validate({
        "daemon": {"data_dir": str(tmp_path / "data"), "log_dir": str(tmp_path / "logs"), "listen": "127.0.0.1:0", "dispatch_interval_seconds": 0.05, "lease_ttl_seconds": 30.0, "heartbeat_interval_seconds": 5.0, "lease_reap_interval_seconds": 1.0},
        "table": {"source": str(table_path), "header_rows": 1, "key_column": 1, "columns": [{"name": "p1", "column": 2}, {"name": "p2", "column": 3}]},
        "workers": workers or [worker_cfg(tmp_path)],
        "pipeline": {"id": "test", "stages": stages or [stage("s1")]},
    })
def make_orchestrator(tmp_path: Path, *, config=None, clock=None):
    store, blobs = SQLiteStore(str(tmp_path / "state.db")), BlobStore(str(tmp_path / "blobs"))
    kwargs = {"clock": clock} if clock is not None else {}
    return Orchestrator(store, blobs, config or make_config(tmp_path), config_path=str(tmp_path / "autofluid_config.toml"), **kwargs), store, blobs
def register(orch: Orchestrator, worker_id: str = "w1", **kwargs: Any) -> FakeWorker:
    worker = FakeWorker(worker_id)
    orch.register_worker(worker_id, hostname=worker_id, version="test", capabilities=kwargs.pop("capabilities", []), sender=worker.sender, **kwargs)
    return worker
def artifact_for(path: Path, *, kind: str, worker_id: str = "w1", blobs: BlobStore | None = None, blob: bool = False) -> dict[str, Any]:
    data = path.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    if blob:
        blobs.put_bytes(data)
    return {"kind": kind, "name": path.name, "location": f"blob://{sha}" if blob else f"agent://{worker_id}/{path}", "size": len(data), "sha256": sha}
def result_message(assignment: dict[str, Any], *, status: str = "succeeded", artifacts=None, error: str = "", exit_code=None) -> dict[str, Any]:
    return {"type": "result", "job_id": assignment["job_id"], "attempt_no": assignment["attempt_no"], "generation": assignment["generation"], "status": status, "exit_code": exit_code if exit_code is not None else (0 if status == "succeeded" else 1), "error": error, "artifacts": artifacts or []}
def complete_next(orch: Orchestrator, worker: FakeWorker, *, blobs=None, status: str = "succeeded") -> dict[str, Any]:
    assignment = worker.assignments()[worker.consumed]
    worker.consumed += 1
    artifacts = []
    if status == "succeeded":
        for kind, target in assignment["expected_outputs"].items():
            path = Path(target)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{assignment['job_id']}:{kind}", encoding="utf-8")
            artifacts.append(artifact_for(path, kind=kind, worker_id=worker.worker_id, blobs=blobs, blob=kind in set(assignment.get("blob_outputs") or [])))
    orch.handle_agent_message(worker.worker_id, result_message(assignment, status=status, artifacts=artifacts, error="" if status == "succeeded" else f"{status} for test"))
    return assignment
