"""Orchestrator tests: leases, verification, retries, cancel/reset, barrier."""
from __future__ import annotations
from pathlib import Path
from tests.autofluid_helpers import (
    Clock, artifact_for, chain, complete_next, job_by_key,
    make_config, make_orchestrator, register, result_message, stage, worker_cfg,
)
def _start(tmp_path, *, stages=None, rows=None, workers=None, clock=None, now=100.0):
    config = make_config(tmp_path, stages=stages, table_rows=rows, workers=workers)
    orch, store, blobs = make_orchestrator(tmp_path, config=config, clock=clock)
    worker = register(orch)
    orch.start(now=now)
    return orch, store, blobs, worker
def test_full_pipeline_success_and_audit(tmp_path):
    orch, store, blobs, worker = _start(tmp_path, stages=chain("s1", "s2"))
    state = orch.state()
    assert state["engine_status"] == "running" and state["run"]["config_count"] == 2
    first = worker.assignments()[0]
    assert (first["config_key"], first["stage"]["name"]) == ("1", "s1")
    for _ in range(4):
        complete_next(orch, worker, blobs=blobs)
    assert orch.store.get_engine_status() == "idle" and {job["status"] for job in orch.list_jobs()} == {"succeeded"}
    assert orch.state()["run"]["status"] == "completed"
    artifacts = store.get_artifacts(first["job_id"])
    assert artifacts and artifacts[0]["location"].startswith("agent://w1/")
    events = store.get_events(limit=1000)
    assert {"pipeline.state_changed", "job.state_changed", "run.completed"} <= {event["type"] for event in events}
    transitions = [(event["from_status"], event["to_status"]) for event in events if event["type"] == "job.state_changed"]
    assert ("pending", "running") in transitions and ("running", "succeeded") in transitions
def test_task_without_capable_worker_stays_pending(tmp_path):
    orch, _, _, worker = _start(tmp_path, stages=[stage("s1", capabilities=["nonexistent"])])
    assert worker.assignments() == [] and all(job["status"] == "pending" for job in orch.list_jobs())
def test_artifact_verification_failure_cancels_downstream(tmp_path):
    orch, store, _, worker = _start(tmp_path, stages=chain("s1", "s2"), rows=[("1", 1.0, 2.0)])
    assignment = worker.assignments()[0]
    wrong = tmp_path / "wrong.out"
    wrong.write_text("data", encoding="utf-8")
    orch.handle_agent_message("w1", result_message(assignment, artifacts=[artifact_for(wrong, kind="out")]))
    job = store.get_job(assignment["job_id"])
    assert job["status"] == "failed" and "产物校验失败" in job["error"]
    assert any(item["stage"] == "s2" and item["status"] == "cancelled" for item in orch.list_jobs())
    assert orch.state()["engine_status"] == "idle" and orch.state()["run"]["status"] == "failed"
def test_stale_results_and_agent_message_validation(tmp_path):
    orch, store, _, worker = _start(tmp_path, rows=[("1", 1.0, 2.0)])
    assignment = worker.assignments()[0]
    path = Path(assignment["expected_outputs"]["out"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("ok", encoding="utf-8")
    for field, value in (("attempt_no", 99), ("generation", 7)):
        bad = result_message(assignment, artifacts=[artifact_for(path, kind="out")])
        bad[field] = value
        orch.handle_agent_message("w1", bad)
        assert store.get_job(assignment["job_id"])["status"] == "running"
    orch.handle_agent_message("w1", result_message(assignment, artifacts=[artifact_for(path, kind="out")]))
    assert store.get_job(assignment["job_id"])["status"] == "succeeded" and len(store.get_events(types=("job.result_rejected",))) == 2
    assert orch.handle_agent_message("w9", {"type": "heartbeat"})["type"] == "error"
    assert orch.handle_agent_message("w1", {"type": "mystery"})["type"] == "error"
    assert orch.handle_agent_message("w1", {"type": "ping"})["type"] == "pong"
def test_retry_backoff_max_attempts_and_non_retryable(tmp_path):
    clock = Clock(1000.0)
    orch, store, _, worker = _start(tmp_path, stages=[stage("s1", max_attempts=2, backoff_seconds=[10.0])], rows=[("1", 1.0, 2.0)], clock=clock)
    first = worker.assignments()[0]
    orch.handle_agent_message("w1", result_message(first, status="failed", error="boom"))
    job = store.get_job(first["job_id"])
    assert job["status"] == "pending" and job["available_at"] == 1010.0
    orch.dispatch_tick()
    assert len(worker.assignments()) == 1
    clock.advance(10.0)
    orch.dispatch_tick()
    second = worker.assignments()[1]
    assert second["attempt_no"] == 2
    orch.handle_agent_message("w1", result_message(second, status="failed", error="boom2"))
    job = store.get_job(first["job_id"])
    assert job["status"] == "failed" and job["error"] == "boom2" and len(store.get_attempts(first["job_id"])) == 2
    assert orch.state()["run"]["status"] == "failed"
    sub = tmp_path / "nonretry"
    sub.mkdir()
    orch2, store2, _, worker2 = _start(sub, stages=[stage("s1", max_attempts=3, retryable=False)], rows=[("1", 1.0, 2.0)])
    first2 = worker2.assignments()[0]
    orch2.handle_agent_message("w1", result_message(first2, status="failed", error="fatal"))
    assert store2.get_job(first2["job_id"])["status"] == "failed"
def test_worker_disconnect_reconnect_and_restart_recovery(tmp_path):
    config = make_config(tmp_path, table_rows=[("1", 1.0, 2.0)])
    orch, store, _ = make_orchestrator(tmp_path, config=config)
    worker = register(orch)
    orch.start(now=100.0)
    first = worker.assignments()[0]
    orch.unregister_worker("w1", reason="test disconnect")
    job = store.get_job(first["job_id"])
    assert job["status"] == "pending" and job["lease_owner"] is None and store.get_open_attempt(first["job_id"]) is None
    assert store.get_worker("w1")["connected"] is False
    worker2 = register(orch, "w1", active_jobs=[])
    orch.dispatch_tick(now=101.0)
    second = worker2.assignments()[-1]
    assert second["attempt_no"] == 2
    restarted, store2, _ = make_orchestrator(tmp_path, config=config)
    worker3 = register(restarted, "w1", active_jobs=[second["job_id"]])
    job = store2.get_job(second["job_id"])
    assert job["status"] == "running" and job["attempt_no"] == 2
    path = Path(second["expected_outputs"]["out"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("ok", encoding="utf-8")
    restarted.handle_agent_message("w1", result_message(second, artifacts=[artifact_for(path, kind="out")]))
    assert store2.get_job(second["job_id"])["status"] == "succeeded" and all(m["type"] != "assign" for m in worker3.messages)
def test_lease_expiry_reaps_and_reassigns_rejects_old_attempt(tmp_path):
    clock = Clock(2000.0)
    orch, store, _, worker = _start(tmp_path, rows=[("1", 1.0, 2.0)], clock=clock)
    first = worker.assignments()[0]
    clock.advance(31.0)
    assert orch.reap_expired_leases() == 1
    job = store.get_job(first["job_id"])
    assert job["status"] == "pending" and job["error"] == "lease expired"
    orch.dispatch_tick()
    second = worker.assignments()[-1]
    assert second["attempt_no"] == 2
    path = Path(second["expected_outputs"]["out"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("ok", encoding="utf-8")
    orch.handle_agent_message("w1", result_message(first, artifacts=[artifact_for(path, kind="out")]))
    assert store.get_job(first["job_id"])["status"] == "running"
def test_pause_and_stop_semantics(tmp_path):
    orch, store, _, worker = _start(tmp_path, rows=[("1", 1.0, 2.0), ("2", 3.0, 4.0)])
    first = worker.assignments()[0]
    orch.pause()
    assert orch.state()["engine_status"] == "paused"
    path = Path(first["expected_outputs"]["out"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("ok", encoding="utf-8")
    orch.handle_agent_message("w1", result_message(first, artifacts=[artifact_for(path, kind="out")]))
    assert store.get_job(first["job_id"])["status"] == "succeeded" and len(worker.assignments()) == 1
    orch.start(now=101.0)
    assert len(worker.assignments()) == 2
    second = worker.assignments()[1]
    orch.stop(now=102.0)
    assert store.get_engine_status() == "idle" and store.get_job(second["job_id"])["status"] == "cancelled"
    assert worker.cancels() and worker.cancels()[0]["job_id"] == second["job_id"] and orch.state()["run"]["status"] == "cancelled"
def test_reset_propagates_downstream_and_bumps_generation(tmp_path):
    orch, store, _, worker = _start(tmp_path, stages=chain("s1", "s2", "s3"), rows=[("1", 1.0, 2.0)])
    s1 = complete_next(orch, worker)
    assert store.get_job(s1["job_id"])["status"] == "succeeded" and len(worker.assignments()) == 2
    s2 = worker.assignments()[1]
    result = orch.reset_job(s1["job_id"], now=110.0)
    assert (result["generation"], result["status"], result["attempt_no"]) == (1, "running", 2)
    s2_job, s3_job = store.get_job(s2["job_id"]), job_by_key(store, "1", "s3")
    assert s2_job["status"] == "pending" and s2_job["generation"] == 1
    assert s3_job["status"] == "pending" and s3_job["generation"] == 1
    assert any(msg["job_id"] == s2["job_id"] for msg in worker.cancels())
    orch.handle_agent_message("w1", result_message(s2, status="succeeded", artifacts=[]))
    assert store.get_job(s2["job_id"])["status"] == "pending"
    next_assign = worker.assignments()[-1]
    assert (next_assign["job_id"], next_assign["attempt_no"], next_assign["generation"]) == (s1["job_id"], 2, 1)
def test_retry_job_resets_downstream_and_new_run_after_failure(tmp_path):
    orch, store, _, worker = _start(tmp_path, stages=chain("s1", "s2"), rows=[("1", 1.0, 2.0)])
    first = worker.assignments()[0]
    orch.handle_agent_message("w1", result_message(first, status="failed", error="x"))
    assert store.get_job(first["job_id"])["status"] == "failed"
    s2 = job_by_key(store, "1", "s2")
    assert s2["status"] == "cancelled"
    orch.retry_job(first["job_id"], now=101.0)
    assert store.get_job(first["job_id"])["status"] == "pending" and store.get_job(s2["job_id"])["status"] == "pending"
    orch.start(now=102.0)
    assert len(store.list_runs()) == 2
def test_batch_barrier_waits_for_all_configs(tmp_path):
    stages = [stage("meshing"), stage("solver", deps=["meshing"], batch_barrier="meshing")]
    workers = [worker_cfg(tmp_path, "w1", caps=["calc"], max_jobs=2)]
    orch, _, _, worker = _start(tmp_path, stages=stages, workers=workers, rows=[("1", 1.0, 2.0), ("2", 3.0, 4.0)])
    assert len(worker.assignments()) == 2 and {a["stage"]["name"] for a in worker.assignments()} == {"meshing"}
    complete_next(orch, worker)
    assert all(a["stage"]["name"] != "solver" for a in worker.assignments())
    complete_next(orch, worker)
    solver_assignments = [a for a in worker.assignments() if a["stage"]["name"] == "solver"]
    assert len(solver_assignments) == 2
def test_barrier_failed_meshing_blocks_only_that_config(tmp_path):
    stages = [stage("meshing"), stage("solver", deps=["meshing"], batch_barrier="meshing")]
    workers = [worker_cfg(tmp_path, "w1", caps=["calc"], max_jobs=2)]
    orch, store, _, worker = _start(tmp_path, stages=stages, workers=workers, rows=[("1", 1.0, 2.0), ("2", 3.0, 4.0)])
    complete_next(orch, worker, status="failed")
    complete_next(orch, worker)
    run_id = store.get_latest_run()["run_id"]
    assert store.get_job_by_key(run_id, "1", "solver")["status"] == "cancelled"
    solver_assignments = [a for a in worker.assignments() if a["stage"]["name"] == "solver"]
    assert len(solver_assignments) == 1 and solver_assignments[0]["config_key"] == "2"
def test_blob_output_and_cross_worker_input_materialization(tmp_path):
    stages = [
        stage("s1", outputs={"x": "{paths.out}/{config}.x"}, blob_outputs=["x"]),
        stage("s2", deps=["s1"], executor="calc2", inputs={"x": "{paths.incoming}/{artifact_name}"}, outputs={"y": "{paths.out}/{config}.y"}),
    ]
    workers = [worker_cfg(tmp_path, "w1", caps=["calc"]), worker_cfg(tmp_path, "w2", caps=["calc2"], incoming=tmp_path / "incoming")]
    orch, store, blobs, w1 = _start(tmp_path, stages=stages, workers=workers, rows=[("1", 1.0, 2.0)])
    w2 = register(orch, "w2")
    assert len(w1.assignments()) == 1 and w2.assignments() == []
    first = complete_next(orch, w1, blobs=blobs)
    assert store.get_artifacts(first["job_id"])[0]["location"].startswith("blob://")
    assign2 = w2.assignments()[0]
    assert assign2["stage"]["name"] == "s2" and assign2["inputs"][0]["kind"] == "x"
    assert assign2["inputs"][0]["source"].startswith("blob://") and assign2["inputs"][0]["target"].endswith("1.x")
    assert assign2["inputs"][0]["target"].replace("\\", "/") == str(tmp_path / "incoming" / "1.x").replace("\\", "/")
    complete_next(orch, w2, blobs=blobs)
    assert all(job["status"] == "succeeded" for job in orch.list_jobs()) and orch.state()["run"]["status"] == "completed"
def test_cross_worker_non_blob_input_fails_with_config_error(tmp_path):
    stages = [
        stage("s1", outputs={"x": "{paths.out}/{config}.x"}),
        stage("s2", deps=["s1"], executor="calc2", inputs={"x": "{paths.incoming}/{artifact_name}"}, outputs={"y": "{paths.out}/{config}.y"}),
    ]
    workers = [worker_cfg(tmp_path, "w1", caps=["calc"]), worker_cfg(tmp_path, "w2", caps=["calc2"], incoming=tmp_path / "incoming")]
    orch, _, blobs, w1 = _start(tmp_path, stages=stages, workers=workers, rows=[("1", 1.0, 2.0)])
    w2 = register(orch, "w2")
    complete_next(orch, w1, blobs=blobs)
    s2 = [job for job in orch.list_jobs() if job["stage"] == "s2"][0]
    assert s2["status"] == "failed" and "跨 worker 输入必须使用 blob" in s2["error"] and w2.assignments() == []
def test_config_update_doctor_and_worker_checks(tmp_path):
    orch, store, _, worker = _start(tmp_path, rows=[("1", 1.0, 2.0)])
    config = orch.config
    updated = config.model_copy(update={"workers": [config.workers[0].model_copy(update={"max_jobs": 3, "params": {"new": True}})]})
    orch.apply_config_update(updated)
    config_updates = [m for m in worker.messages if m["type"] == "config_update"]
    assert len(config_updates) == 1 and config_updates[0]["worker"]["max_jobs"] == 3 and config_updates[0]["worker"]["params"] == {"new": True}
    doctor = orch.doctor()
    assert doctor["ok"] is True and {"table", "pipeline", "workers", "data_dir"} <= {c["name"] for c in doctor["checks"]}
    reply = orch.handle_agent_message("w1", {"type": "checks", "checks": [
        {"name": "path.sw_exe", "ok": False, "detail": "missing.exe"}, {"name": "agent_version", "ok": True, "detail": "4.0.0"},
    ]})
    assert reply["type"] == "ack"
    doctor = orch.doctor()
    checks = {c["name"]: c for c in doctor["checks"]}
    assert doctor["ok"] is False and checks["worker.w1.path.sw_exe"]["ok"] is False and checks["worker.w1.agent_version"]["ok"] is True
    assert len(store.get_events(types=("worker.checks",))[0]["payload"]["checks"]) == 2

def test_cancel_transitive_downstream_does_not_duplicate(tmp_path):
    orch, store, _, worker = _start(tmp_path, stages=chain("s1", "s2", "s3"), rows=[("1", 1.0, 2.0)])
    job = worker.assignments()[0]
    detail = orch.cancel_job(job["job_id"], now=105.0)
    assert detail["status"] == "cancelled"
    statuses = [store.get_job_by_key(detail["run_id"], "1", name)["status"] for name in ("s1", "s2", "s3")]
    assert statuses == ["cancelled", "cancelled", "cancelled"]
