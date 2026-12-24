"""Unit tests for the SQLite store."""

from __future__ import annotations

import pytest

from autofluid.core.models import InvalidTransition
from autofluid.store.database import SQLiteStore


def _store(tmp_path) -> SQLiteStore:
    return SQLiteStore(str(tmp_path / "state.db"))


def _seed(store: SQLiteStore, *, stages=("s1", "s2")) -> dict:
    return store.create_run(
        pipeline_id="p",
        pipeline_snapshot="{}",
        table_hash="hash",
        configs={"1": {"p1": 1.0}, "2": {"p1": 2.0}},
        stage_names=list(stages),
        now=100.0,
    )


def test_create_run_and_query(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        created = _seed(store)
        run_id = created["run"]["run_id"]
        assert store.get_latest_run()["run_id"] == run_id
        assert store.count_configs(run_id) == 2
        jobs = store.get_jobs(run_id=run_id)
        assert len(jobs) == 4
        assert all(job["status"] == "pending" for job in jobs)
        assert store.get_configs(run_id)[0]["params"] == {"p1": 1.0}
        assert store.status_counts(run_id) == {
            "s1": {"pending": 2},
            "s2": {"pending": 2},
        }
    finally:
        store.close()


def test_lease_job_and_transitions(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        created = _seed(store)
        job_id = created["jobs"][0]["job_id"]
        leased = store.lease_job(
            job_id,
            worker_id="w1",
            lease_expires_at=200.0,
            expected_outputs={"x": "/out/1.x"},
            now=110.0,
        )
        assert leased["status"] == "running"
        assert leased["attempt_no"] == 1
        assert leased["lease_owner"] == "w1"
        attempt = store.get_open_attempt(job_id)
        assert attempt["expected_json"] == {"x": "/out/1.x"}
        with pytest.raises(InvalidTransition):
            store.lease_job(
                job_id,
                worker_id="w1",
                lease_expires_at=200.0,
                expected_outputs={},
                now=111.0,
            )
        done = store.transition(job_id, "succeeded", now=120.0)
        assert done["status"] == "succeeded"
        assert done["lease_owner"] is None
        assert store.get_open_attempt(job_id) is None
        with pytest.raises(InvalidTransition):
            store.transition(job_id, "running", now=121.0)
        store.finish_open_attempt(job_id, exit_code=0, now=120.0)
        assert store.finish_open_attempt(job_id, exit_code=1, now=121.0) == 0
    finally:
        store.close()


def test_expired_lease_and_requeue_roundtrip(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        created = _seed(store)
        job_id = created["jobs"][0]["job_id"]
        store.lease_job(
            job_id,
            worker_id="w1",
            lease_expires_at=200.0,
            expected_outputs={},
            now=110.0,
        )
        assert store.list_expired_leases(now=199.0) == []
        expired = store.list_expired_leases(now=201.0)
        assert [job["job_id"] for job in expired] == [job_id]
        store.finish_open_attempt(job_id, error="lease expired", now=201.0)
        req = store.transition(job_id, "pending", error="lease expired", now=201.0)
        assert req["status"] == "pending"
        assert req["attempt_no"] == 1
        leased2 = store.lease_job(
            job_id,
            worker_id="w2",
            lease_expires_at=300.0,
            expected_outputs={},
            now=202.0,
        )
        assert leased2["attempt_no"] == 2
        assert leased2["lease_owner"] == "w2"
        attempts = store.get_attempts(job_id)
        assert [a["attempt_no"] for a in attempts] == [1, 2]
    finally:
        store.close()


def test_artifacts_and_event_audit(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        created = _seed(store)
        job_id = created["jobs"][0]["job_id"]
        artifact = store.add_artifact(
            job_id,
            1,
            kind="x",
            name="1.x",
            location="agent://w1/out/1.x",
            size=5,
            sha256="a" * 64,
        )
        assert artifact["kind"] == "x"
        assert store.find_artifact(created["run"]["run_id"], "1", "x")["name"] == "1.x"
        assert store.get_artifacts(job_id)[0]["location"] == "agent://w1/out/1.x"
        event = store.append_event(
            "job.state_changed",
            job_id=job_id,
            from_status="pending",
            to_status="running",
            payload={"k": 1},
        )
        assert event["event_id"] == 1
        events = store.get_events(after_id=0)
        assert events[0]["payload"] == {"k": 1}
        assert store.get_events(after_id=1) == []
        assert store.max_event_id() == 1
    finally:
        store.close()


def test_worker_heartbeat_and_leases(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        created = _seed(store)
        job_id = created["jobs"][0]["job_id"]
        store.lease_job(
            job_id,
            worker_id="w1",
            lease_expires_at=200.0,
            expected_outputs={},
            now=100.0,
        )
        store.upsert_worker(
            "w1",
            hostname="host",
            version="1",
            capabilities=["calc"],
            connected=True,
            now=100.0,
        )
        assert store.count_running_for_worker("w1") == 1
        ids = store.extend_leases("w1", 400.0, now=150.0)
        assert ids == [job_id]
        job = store.get_job(job_id)
        assert job["lease_expires_at"] == 400.0
        store.set_worker_connected("w1", False, now=151.0)
        worker = store.get_worker("w1")
        assert worker["connected"] is False
        assert worker["capabilities"] == ["calc"]
    finally:
        store.close()


def test_bump_generation_and_migrate_status(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        created = _seed(store)
        job_id = created["jobs"][0]["job_id"]
        assert store.bump_generation(job_id, now=101.0) == 1
        migrated = store.migrate_job_status(
            job_id,
            "succeeded",
            result_json='{"migrated": true}',
            now=102.0,
        )
        assert migrated["status"] == "succeeded"
        assert migrated["generation"] == 1
        with pytest.raises(ValueError):
            store.migrate_job_status(job_id, "bogus")
    finally:
        store.close()
