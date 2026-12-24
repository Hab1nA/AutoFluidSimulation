"""Orchestrator tests: leases, verification, retries, cancel/reset, barrier."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from autofluid.orchestrator.orchestrator import Orchestrator
from tests.autofluid_helpers import (
    FakeWorker,
    artifact_for,
    make_config,
    make_orchestrator,
    result_message,
)


class Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def register(
    orch: Orchestrator, worker_id: str = "w1", **kwargs: Any
) -> FakeWorker:
    worker = FakeWorker(worker_id)
    orch.register_worker(
        worker_id,
        hostname=worker_id,
        version="test",
        capabilities=kwargs.pop("capabilities", []),
        sender=worker.sender,
        **kwargs,
    )
    return worker


def complete_next(
    orch: Orchestrator,
    worker: FakeWorker,
    *,
    blobs: Any = None,
    status: str = "succeeded",
) -> dict[str, Any]:
    """Complete the first unhandled assignment for the fake worker."""
    assignments = worker.assignments()
    consumed = getattr(worker, "_consumed", 0)
    assignment = assignments[consumed]
    worker._consumed = consumed + 1  # type: ignore[attr-defined]
    if status == "succeeded":
        artifacts = []
        blob_outputs = set(assignment.get("blob_outputs") or [])
        for kind, path_text in assignment["expected_outputs"].items():
            path = Path(path_text)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{assignment['job_id']}:{kind}", encoding="utf-8")
            artifacts.append(
                artifact_for(
                    path,
                    kind=kind,
                    worker_id=worker.worker_id,
                    blobs=blobs,
                    blob=kind in blob_outputs,
                )
            )
        message = result_message(assignment, status="succeeded", artifacts=artifacts)
    else:
        message = result_message(
            assignment, status=status, error=f"{status} for test"
        )
    orch.handle_agent_message(worker.worker_id, message)
    return assignment


def drain(orch: Orchestrator, worker: FakeWorker, *, blobs: Any = None, limit: int = 50) -> int:
    """Complete all pending assignments until run finishes."""
    count = 0
    while count < limit:
        if len(worker.assignments()) == getattr(worker, "_consumed", 0):
            orch.dispatch_tick()
            if len(worker.assignments()) == getattr(worker, "_consumed", 0):
                break
        complete_next(orch, worker, blobs=blobs)
        count += 1
    return count


def test_full_pipeline_success_and_audit(tmp_path) -> None:
    config = make_config(
        tmp_path,
        stages=[
            {
                "name": "s1",
                "executor": "calc",
                "capabilities": ["calc"],
                "outputs": {"x": "{paths.out}/{config}.x"},
            },
            {
                "name": "s2",
                "executor": "calc",
                "capabilities": ["calc"],
                "depends_on": ["s1"],
                "outputs": {"y": "{paths.out}/{config}.y"},
            },
        ],
        table_rows=[("1", 1.0, 2.0), ("2", 3.0, 4.0)],
    )
    orch, store, blobs = make_orchestrator(tmp_path, config=config)
    worker = register(orch, "w1")
    state = orch.start(now=100.0)
    assert state["engine_status"] == "running"
    assert state["run"]["config_count"] == 2
    assert len(worker.assignments()) == 1
    first = worker.assignments()[0]
    assert first["config_key"] == "1"
    assert first["stage"]["name"] == "s1"

    drain(orch, worker, blobs=blobs)
    assert orch.store.get_engine_status() == "idle"
    jobs = orch.list_jobs()
    assert {job["status"] for job in jobs} == {"succeeded"}
    run = orch.state()["run"]
    assert run["status"] == "completed"
    artifacts = store.get_artifacts(jobs[0]["job_id"])
    assert artifacts and artifacts[0]["location"].startswith("agent://w1/")
    events = store.get_events(limit=1000)
    types = [event["type"] for event in events]
    assert "pipeline.state_changed" in types
    assert "job.state_changed" in types
    assert "run.completed" in types
    transitions = [
        event
        for event in events
        if event["type"] == "job.state_changed"
    ]
    assert any(
        event["from_status"] == "pending" and event["to_status"] == "running"
        for event in transitions
    )
    assert any(
        event["from_status"] == "running" and event["to_status"] == "succeeded"
        for event in transitions
    )


def test_task_without_capable_worker_stays_pending(tmp_path) -> None:
    config = make_config(
        tmp_path,
        stages=[
            {
                "name": "s1",
                "executor": "calc",
                "capabilities": ["nonexistent"],
                "outputs": {"x": "{paths.out}/{config}.x"},
            }
        ],
    )
    orch, _store, _blobs = make_orchestrator(tmp_path, config=config)
    worker = register(orch, "w1")
    orch.start(now=100.0)
    assert worker.assignments() == []
    assert all(job["status"] == "pending" for job in orch.list_jobs())


def test_artifact_verification_failure_fails_job_and_cancels_downstream(tmp_path) -> None:
    config = make_config(
        tmp_path,
        stages=[
            {
                "name": "s1",
                "executor": "calc",
                "capabilities": ["calc"],
                "outputs": {"x": "{paths.out}/{config}.x"},
            },
            {
                "name": "s2",
                "executor": "calc",
                "capabilities": ["calc"],
                "depends_on": ["s1"],
                "outputs": {"y": "{paths.out}/{config}.y"},
            },
        ],
        table_rows=[("1", 1.0, 2.0)],
    )
    orch, store, _blobs = make_orchestrator(tmp_path, config=config)
    worker = register(orch, "w1")
    orch.start(now=100.0)
    assignment = worker.assignments()[0]
    # Wrong path (not matching expected_outputs) must fail verification.
    wrong = tmp_path / "wrong.x"
    wrong.write_text("data", encoding="utf-8")
    orch.handle_agent_message(
        "w1",
        result_message(
            assignment,
            artifacts=[artifact_for(wrong, kind="x")],
        ),
    )
    job = store.get_job(assignment["job_id"])
    assert job["status"] == "failed"
    assert "产物校验失败" in job["error"]
    jobs = orch.list_jobs()
    assert any(item["stage"] == "s2" and item["status"] == "cancelled" for item in jobs)
    assert orch.state()["engine_status"] == "idle"
    assert orch.state()["run"]["status"] == "failed"


def test_stale_attempt_and_generation_results_are_rejected(tmp_path) -> None:
    config = make_config(tmp_path, table_rows=[("1", 1.0, 2.0)])
    orch, store, _blobs = make_orchestrator(tmp_path, config=config)
    worker = register(orch, "w1")
    orch.start(now=100.0)
    assignment = worker.assignments()[0]
    path = Path(assignment["expected_outputs"]["x"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("ok", encoding="utf-8")

    stale_attempt = result_message(
        assignment,
        artifacts=[artifact_for(path, kind="x")],
    )
    stale_attempt["attempt_no"] = 99
    orch.handle_agent_message("w1", stale_attempt)
    assert store.get_job(assignment["job_id"])["status"] == "running"

    stale_generation = result_message(
        assignment,
        artifacts=[artifact_for(path, kind="x")],
    )
    stale_generation["generation"] = 7
    orch.handle_agent_message("w1", stale_generation)
    assert store.get_job(assignment["job_id"])["status"] == "running"

    accepted = result_message(assignment, artifacts=[artifact_for(path, kind="x")])
    orch.handle_agent_message("w1", accepted)
    assert store.get_job(assignment["job_id"])["status"] == "succeeded"
    rejected = [
        event
        for event in store.get_events(types=("job.result_rejected",))
    ]
    assert len(rejected) == 2


def test_retry_backoff_and_max_attempts(tmp_path) -> None:
    clock = Clock(1000.0)
    config = make_config(
        tmp_path,
        stages=[
            {
                "name": "s1",
                "executor": "calc",
                "capabilities": ["calc"],
                "outputs": {"x": "{paths.out}/{config}.x"},
                "max_attempts": 2,
                "backoff_seconds": [10.0],
            }
        ],
        table_rows=[("1", 1.0, 2.0)],
    )
    orch, store, _blobs = make_orchestrator(tmp_path, config=config, clock=clock)
    worker = register(orch, "w1")
    orch.start()
    first = worker.assignments()[0]
    orch.handle_agent_message("w1", result_message(first, status="failed", error="boom"))
    job = store.get_job(first["job_id"])
    assert job["status"] == "pending"
    assert job["available_at"] == 1010.0
    orch.dispatch_tick()
    assert len(worker.assignments()) == 1  # backoff not elapsed
    clock.advance(10.0)
    orch.dispatch_tick()
    assert len(worker.assignments()) == 1 + 1 or len(worker.assignments()) == 2
    second = worker.assignments()[1]
    assert second["attempt_no"] == 2
    orch.handle_agent_message("w1", result_message(second, status="failed", error="boom2"))
    job = store.get_job(first["job_id"])
    assert job["status"] == "failed"
    assert job["error"] == "boom2"
    assert len(store.get_attempts(first["job_id"])) == 2
    assert orch.state()["run"]["status"] == "failed"


def test_non_retryable_failure_skips_retry(tmp_path) -> None:
    config = make_config(
        tmp_path,
        stages=[
            {
                "name": "s1",
                "executor": "calc",
                "capabilities": ["calc"],
                "outputs": {"x": "{paths.out}/{config}.x"},
                "max_attempts": 3,
                "retryable": False,
            }
        ],
        table_rows=[("1", 1.0, 2.0)],
    )
    orch, store, _blobs = make_orchestrator(tmp_path, config=config)
    worker = register(orch, "w1")
    orch.start(now=100.0)
    first = worker.assignments()[0]
    orch.handle_agent_message("w1", result_message(first, status="failed", error="fatal"))
    assert store.get_job(first["job_id"])["status"] == "failed"


def test_worker_disconnect_requeues_and_reconnect_reconciles(tmp_path) -> None:
    config = make_config(tmp_path, table_rows=[("1", 1.0, 2.0)])
    orch, store, _blobs = make_orchestrator(tmp_path, config=config)
    worker = register(orch, "w1")
    orch.start(now=100.0)
    first = worker.assignments()[0]
    orch.unregister_worker("w1", reason="test disconnect")
    job = store.get_job(first["job_id"])
    assert job["status"] == "pending"
    assert job["lease_owner"] is None
    assert store.get_worker("w1")["connected"] is False
    assert store.get_open_attempt(first["job_id"]) is None

    # Reconnect without the job active -> requeued and redispatched as attempt 2.
    worker2 = register(orch, "w1", active_jobs=[])
    orch.dispatch_tick(now=101.0)
    assignments = worker2.assignments()
    assert assignments and assignments[-1]["attempt_no"] == 2
    second = assignments[-1]

    # Simulate daemon restart: new orchestrator on the same store while the
    # agent still has the job running; register with active_jobs keeps it.
    restarted, store2, _ = make_orchestrator(tmp_path, config=config)
    worker3 = register(restarted, "w1", active_jobs=[second["job_id"]])
    job = store2.get_job(second["job_id"])
    assert job["status"] == "running"
    assert job["attempt_no"] == 2
    path = Path(second["expected_outputs"]["x"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("ok", encoding="utf-8")
    restarted.handle_agent_message(
        "w1",
        result_message(second, artifacts=[artifact_for(path, kind="x")]),
    )
    assert store2.get_job(second["job_id"])["status"] == "succeeded"
    assert worker3.messages == [] or all(m["type"] != "assign" for m in worker3.messages)


def test_lease_expiry_reaps_and_reassigns(tmp_path) -> None:
    clock = Clock(2000.0)
    config = make_config(
        tmp_path,
        table_rows=[("1", 1.0, 2.0)],
    )
    config = config.model_copy(
        update={
            "daemon": config.daemon.model_copy(update={"lease_ttl_seconds": 30.0}),
        }
    )
    orch, store, _blobs = make_orchestrator(tmp_path, config=config, clock=clock)
    worker = register(orch, "w1")
    orch.start()
    first = worker.assignments()[0]
    assert first["attempt_no"] == 1
    clock.advance(31.0)
    assert orch.reap_expired_leases() == 1
    job = store.get_job(first["job_id"])
    assert job["status"] == "pending"
    assert job["error"] == "lease expired"
    orch.dispatch_tick()
    second = worker.assignments()[-1]
    assert second["attempt_no"] == 2
    # Old attempt result must be rejected after reassignment.
    path = Path(second["expected_outputs"]["x"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("ok", encoding="utf-8")
    stale = result_message(first, artifacts=[artifact_for(path, kind="x")])
    orch.handle_agent_message("w1", stale)
    assert store.get_job(first["job_id"])["status"] == "running"


def test_pause_and_stop_semantics(tmp_path) -> None:
    config = make_config(
        tmp_path,
        table_rows=[("1", 1.0, 2.0), ("2", 3.0, 4.0)],
    )
    orch, store, _blobs = make_orchestrator(tmp_path, config=config)
    worker = register(orch, "w1")
    orch.start(now=100.0)
    first = worker.assignments()[0]
    orch.pause()
    assert orch.state()["engine_status"] == "paused"
    path = Path(first["expected_outputs"]["x"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("ok", encoding="utf-8")
    orch.handle_agent_message(
        "w1", result_message(first, artifacts=[artifact_for(path, kind="x")])
    )
    assert store.get_job(first["job_id"])["status"] == "succeeded"
    # Paused: second config must not be dispatched.
    assert len(worker.assignments()) == 1
    assert store.get_engine_status() == "paused"

    orch.start(now=101.0)
    assert len(worker.assignments()) == 2
    second = worker.assignments()[1]
    orch.stop(now=102.0)
    assert store.get_engine_status() == "idle"
    assert store.get_job(second["job_id"])["status"] == "cancelled"
    assert worker.cancels() and worker.cancels()[0]["job_id"] == second["job_id"]
    assert orch.state()["run"]["status"] == "cancelled"


def test_reset_and_retry_propagate_downstream_and_bump_generation(tmp_path) -> None:
    config = make_config(
        tmp_path,
        stages=[
            {
                "name": "s1",
                "executor": "calc",
                "capabilities": ["calc"],
                "outputs": {"x": "{paths.out}/{config}.x"},
            },
            {
                "name": "s2",
                "executor": "calc",
                "capabilities": ["calc"],
                "depends_on": ["s1"],
                "outputs": {"y": "{paths.out}/{config}.y"},
            },
            {
                "name": "s3",
                "executor": "calc",
                "capabilities": ["calc"],
                "depends_on": ["s2"],
                "outputs": {"z": "{paths.out}/{config}.z"},
            },
        ],
        table_rows=[("1", 1.0, 2.0)],
    )
    orch, store, _blobs = make_orchestrator(tmp_path, config=config)
    worker = register(orch, "w1")
    orch.start(now=100.0)
    s1_assign = complete_next(orch, worker)
    s1_job_id = s1_assign["job_id"]
    assert store.get_job(s1_job_id)["status"] == "succeeded"
    # s2 is now assigned (running)
    assert len(worker.assignments()) == 2
    s2_assign = worker.assignments()[1]

    result = orch.reset_job(s1_job_id, now=110.0)
    assert result["generation"] == 1
    assert result["status"] == "running"
    assert result["attempt_no"] == 2
    s2_job = store.get_job(s2_assign["job_id"])
    assert s2_job["status"] == "pending"
    assert s2_job["generation"] == 1
    assert any(msg["job_id"] == s2_assign["job_id"] for msg in worker.cancels())
    s3_job = store.get_job_by_key(
        store.get_latest_run()["run_id"], "1", "s3"
    )
    assert s3_job["status"] == "pending"
    assert s3_job["generation"] == 1

    # Stale s2 result from old generation is rejected.
    stale = result_message(s2_assign, status="succeeded", artifacts=[])
    orch.handle_agent_message("w1", stale)
    assert store.get_job(s2_assign["job_id"])["status"] == "pending"

    # Reset re-dispatched s1 as attempt 2 with generation 1.
    next_assign = worker.assignments()[-1]
    assert next_assign["job_id"] == s1_job_id
    assert next_assign["attempt_no"] == 2
    assert next_assign["generation"] == 1


def test_retry_job_resets_cancelled_downstream(tmp_path) -> None:
    config = make_config(
        tmp_path,
        stages=[
            {
                "name": "s1",
                "executor": "calc",
                "capabilities": ["calc"],
                "outputs": {"x": "{paths.out}/{config}.x"},
            },
            {
                "name": "s2",
                "executor": "calc",
                "capabilities": ["calc"],
                "depends_on": ["s1"],
                "outputs": {"y": "{paths.out}/{config}.y"},
            },
        ],
        table_rows=[("1", 1.0, 2.0)],
    )
    orch, store, _blobs = make_orchestrator(tmp_path, config=config)
    worker = register(orch, "w1")
    orch.start(now=100.0)
    first = worker.assignments()[0]
    orch.handle_agent_message("w1", result_message(first, status="failed", error="x"))
    assert store.get_job(first["job_id"])["status"] == "failed"
    s2 = store.get_job_by_key(store.get_latest_run()["run_id"], "1", "s2")
    assert s2["status"] == "cancelled"

    orch.retry_job(first["job_id"], now=101.0)
    assert store.get_job(first["job_id"])["status"] == "pending"
    assert store.get_job(s2["job_id"])["status"] == "pending"
    assert orch.store.get_engine_status() == "idle"
    orch.start(now=102.0)  # reuse active run? run is failed -> new run created
    # A failed run is terminal; start creates a fresh run instead of reusing.
    runs = store.list_runs()
    assert len(runs) == 2


def test_batch_barrier_waits_for_all_configs(tmp_path) -> None:
    config = make_config(
        tmp_path,
        stages=[
            {
                "name": "meshing",
                "executor": "calc",
                "capabilities": ["calc"],
                "outputs": {"m": "{paths.out}/{config}.m"},
            },
            {
                "name": "solver",
                "executor": "calc",
                "capabilities": ["calc"],
                "depends_on": ["meshing"],
                "batch_barrier": "meshing",
                "outputs": {"c": "{paths.out}/{config}.c"},
            },
        ],
        workers=[
            {
                "id": "w1",
                "capabilities": ["calc"],
                "max_jobs": 2,
                "paths": {"out": str(tmp_path / "out")},
            }
        ],
        table_rows=[("1", 1.0, 2.0), ("2", 3.0, 4.0)],
    )
    orch, store, _blobs = make_orchestrator(tmp_path, config=config)
    worker = register(orch, "w1")
    orch.start(now=100.0)
    assert len(worker.assignments()) == 2  # both meshing jobs dispatched
    assert {a["stage"]["name"] for a in worker.assignments()} == {"meshing"}
    complete_next(orch, worker)  # one meshing done
    # Solver for config 1 must wait until config 2 meshing is terminal.
    assert all(a["stage"]["name"] != "solver" for a in worker.assignments())
    second = complete_next(orch, worker)
    solver_assignments = [
        a for a in worker.assignments() if a["stage"]["name"] == "solver"
    ]
    assert len(solver_assignments) == 2
    assert second["stage"]["name"] == "meshing"


def test_barrier_failed_meshing_blocks_only_that_config(tmp_path) -> None:
    config = make_config(
        tmp_path,
        stages=[
            {
                "name": "meshing",
                "executor": "calc",
                "capabilities": ["calc"],
                "outputs": {"m": "{paths.out}/{config}.m"},
            },
            {
                "name": "solver",
                "executor": "calc",
                "capabilities": ["calc"],
                "depends_on": ["meshing"],
                "batch_barrier": "meshing",
                "outputs": {"c": "{paths.out}/{config}.c"},
            },
        ],
        workers=[
            {
                "id": "w1",
                "capabilities": ["calc"],
                "max_jobs": 2,
                "paths": {"out": str(tmp_path / "out")},
            }
        ],
        table_rows=[("1", 1.0, 2.0), ("2", 3.0, 4.0)],
    )
    orch, store, _blobs = make_orchestrator(tmp_path, config=config)
    worker = register(orch, "w1")
    orch.start(now=100.0)
    # Fail config 1 meshing, succeed config 2 meshing.
    complete_next(orch, worker, status="failed")
    complete_next(orch, worker)
    run_id = store.get_latest_run()["run_id"]
    s1 = store.get_job_by_key(run_id, "1", "solver")
    s2 = store.get_job_by_key(run_id, "2", "solver")
    assert s1["status"] == "cancelled"
    solver_assignments = [
        a
        for a in worker.assignments()
        if a["stage"]["name"] == "solver"
    ]
    assert len(solver_assignments) == 1
    assert solver_assignments[0]["config_key"] == "2"
    assert s2["status"] in ("pending", "running")


def test_blob_output_and_cross_worker_input_materialization(tmp_path) -> None:
    config = make_config(
        tmp_path,
        stages=[
            {
                "name": "s1",
                "executor": "calc",
                "capabilities": ["calc"],
                "outputs": {"x": "{paths.out}/{config}.x"},
                "blob_outputs": ["x"],
            },
            {
                "name": "s2",
                "executor": "calc2",
                "capabilities": ["calc2"],
                "depends_on": ["s1"],
                "inputs": {"x": "{paths.incoming}/{artifact_name}"},
                "outputs": {"y": "{paths.out}/{config}.y"},
            },
        ],
        workers=[
            {
                "id": "w1",
                "capabilities": ["calc"],
                "max_jobs": 1,
                "paths": {"out": str(tmp_path / "out1")},
            },
            {
                "id": "w2",
                "capabilities": ["calc2"],
                "max_jobs": 1,
                "paths": {
                    "out": str(tmp_path / "out2"),
                    "incoming": str(tmp_path / "incoming"),
                },
            },
        ],
        table_rows=[("1", 1.0, 2.0)],
    )
    orch, store, blobs = make_orchestrator(tmp_path, config=config)
    w1 = register(orch, "w1")
    w2 = register(orch, "w2")
    orch.start(now=100.0)
    assert len(w1.assignments()) == 1 and w2.assignments() == []
    first = complete_next(orch, w1, blobs=blobs)
    artifacts = store.get_artifacts(first["job_id"])
    assert artifacts[0]["location"].startswith("blob://")
    # w2 gets s2 assign with blob input target
    assert len(w2.assignments()) == 1
    assign2 = w2.assignments()[0]
    assert assign2["stage"]["name"] == "s2"
    assert assign2["inputs"][0]["kind"] == "x"
    assert assign2["inputs"][0]["source"].startswith("blob://")
    assert assign2["inputs"][0]["target"].endswith("1.x")
    assert assign2["inputs"][0]["target"].replace("\\", "/") == (
        str(tmp_path / "incoming" / "1.x").replace("\\", "/")
    )
    complete_next(orch, w2, blobs=blobs)
    assert all(job["status"] == "succeeded" for job in orch.list_jobs())
    assert orch.state()["run"]["status"] == "completed"


def test_cross_worker_non_blob_input_fails_with_config_error(tmp_path) -> None:
    config = make_config(
        tmp_path,
        stages=[
            {
                "name": "s1",
                "executor": "calc",
                "capabilities": ["calc"],
                "outputs": {"x": "{paths.out}/{config}.x"},
            },
            {
                "name": "s2",
                "executor": "calc2",
                "capabilities": ["calc2"],
                "depends_on": ["s1"],
                "inputs": {"x": "{paths.out}/{artifact_name}"},
                "outputs": {"y": "{paths.out2}/{config}.y"},
            },
        ],
        workers=[
            {
                "id": "w1",
                "capabilities": ["calc"],
                "max_jobs": 1,
                "paths": {"out": str(tmp_path / "out1")},
            },
            {
                "id": "w2",
                "capabilities": ["calc2"],
                "max_jobs": 1,
                "paths": {
                    "out": str(tmp_path / "out1"),
                    "out2": str(tmp_path / "out2"),
                },
            },
        ],
        table_rows=[("1", 1.0, 2.0)],
    )
    orch, store, blobs = make_orchestrator(tmp_path, config=config)
    w1 = register(orch, "w1")
    w2 = register(orch, "w2")
    orch.start(now=100.0)
    complete_next(orch, w1, blobs=blobs)
    jobs = orch.list_jobs()
    s2 = [job for job in jobs if job["stage"] == "s2"][0]
    assert s2["status"] == "failed"
    assert "跨 worker 输入必须使用 blob" in s2["error"]
    assert w2.assignments() == []


def test_invalid_transition_guard_and_unknown_messages(tmp_path) -> None:
    config = make_config(tmp_path, table_rows=[("1", 1.0, 2.0)])
    orch, store, _blobs = make_orchestrator(tmp_path, config=config)
    worker = register(orch, "w1")
    orch.start(now=100.0)
    assignment = worker.assignments()[0]
    # wrong worker id -> rejected at connection check
    reply = orch.handle_agent_message("w9", {"type": "heartbeat"})
    assert reply["type"] == "error"
    # start result for wrong attempt -> rejected
    bad = result_message(assignment, artifacts=[])
    bad["attempt_no"] = 42
    orch.handle_agent_message("w1", bad)
    assert store.get_job(assignment["job_id"])["status"] == "running"
    # unknown message type -> error reply
    reply = orch.handle_agent_message("w1", {"type": "mystery"})
    assert reply["type"] == "error"
    # ping -> pong
    assert orch.handle_agent_message("w1", {"type": "ping"})["type"] == "pong"


def test_config_update_notifies_workers_and_doctor(tmp_path) -> None:
    config = make_config(tmp_path, table_rows=[("1", 1.0, 2.0)])
    orch, _store, _blobs = make_orchestrator(tmp_path, config=config)
    worker = register(orch, "w1")
    updated = config.model_copy(
        update={
            "workers": [
                config.workers[0].model_copy(
                    update={"max_jobs": 3, "params": {"new": True}}
                )
            ]
        }
    )
    orch.apply_config_update(updated)
    config_updates = [m for m in worker.messages if m["type"] == "config_update"]
    assert len(config_updates) == 1
    assert config_updates[0]["worker"]["max_jobs"] == 3
    assert config_updates[0]["worker"]["params"] == {"new": True}
    doctor = orch.doctor()
    assert doctor["ok"] is True
    names = {check["name"] for check in doctor["checks"]}
    assert {"table", "pipeline", "workers", "data_dir"} <= names


def test_restart_recovery_does_not_accept_stale_results(tmp_path) -> None:
    clock = Clock(5000.0)
    config = make_config(tmp_path, table_rows=[("1", 1.0, 2.0)])
    orch, store, _blobs = make_orchestrator(tmp_path, config=config, clock=clock)
    worker = register(orch, "w1")
    orch.start()
    first = worker.assignments()[0]
    # Crash (drop in-memory state): a fresh orchestrator sees the leased job.
    orch2, store2, _ = make_orchestrator(tmp_path, config=config, clock=clock)
    assert store2.get_job(first["job_id"])["status"] == "running"
    worker2 = register(orch2, "w1", active_jobs=[])  # restarted agent lost job
    job = store2.get_job(first["job_id"])
    assert job["status"] == "pending"
    orch2.dispatch_tick()
    second = worker2.assignments()[-1]
    assert second["attempt_no"] == 2
    path = Path(second["expected_outputs"]["x"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("ok", encoding="utf-8")
    orch2.handle_agent_message("w1", result_message(first, artifacts=[artifact_for(path, kind="x")]))
    assert store2.get_job(first["job_id"])["status"] == "running"
    orch2.handle_agent_message(
        "w1", result_message(second, artifacts=[artifact_for(path, kind="x")])
    )
    assert store2.get_job(first["job_id"])["status"] == "succeeded"
    _ = store
    _ = json


def test_worker_checks_reported_to_doctor(tmp_path) -> None:
    config = make_config(tmp_path, table_rows=[("1", 1.0, 2.0)])
    orch, _store, _blobs = make_orchestrator(tmp_path, config=config)
    register(orch, "w1")
    reply = orch.handle_agent_message(
        "w1",
        {
            "type": "checks",
            "checks": [
                {"name": "path.sw_exe", "ok": False, "detail": "missing.exe"},
                {"name": "agent_version", "ok": True, "detail": "4.0.0"},
            ],
        },
    )
    assert reply["type"] == "ack"
    doctor = orch.doctor()
    assert doctor["ok"] is False
    checks = {check["name"]: check for check in doctor["checks"]}
    assert checks["worker.w1.path.sw_exe"]["ok"] is False
    assert checks["worker.w1.agent_version"]["ok"] is True
    events = orch.store.get_events(types=("worker.checks",))
    assert events and len(events[0]["payload"]["checks"]) == 2
