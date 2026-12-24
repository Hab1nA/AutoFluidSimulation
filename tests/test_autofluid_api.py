"""API tests: REST, SSE, blobs, agent WebSocket."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from autofluid.api.server import create_app
from tests.autofluid_helpers import (
    artifact_for,
    make_config,
    make_orchestrator,
    result_message,
)


def _app_with_config(tmp_path, *, token: str = ""):
    config = make_config(tmp_path, table_rows=[("1", 1.0, 2.0), ("2", 3.0, 4.0)])
    if token:
        config = config.model_copy(
            update={
                "daemon": config.daemon.model_copy(update={"api_token": token}),
            }
        )
    orch, store, blobs = make_orchestrator(tmp_path, config=config)
    return create_app(orch), orch, store, blobs


def test_health_and_auth_enforced(tmp_path) -> None:
    app, _orch, _store, _blobs = _app_with_config(tmp_path, token="secret")
    with TestClient(app) as client:
        assert client.get("/api/v1/health").status_code == 200
        assert client.get("/api/v1/state").status_code == 401
        assert client.get("/api/v1/state", headers={"Authorization": "Bearer bad"}).status_code == 401
        response = client.get(
            "/api/v1/state", headers={"Authorization": "Bearer secret"}
        )
        assert response.status_code == 200
        assert response.json()["engine_status"] == "idle"


def test_pipeline_api_and_job_actions(tmp_path) -> None:
    app, orch, store, _blobs = _app_with_config(tmp_path)
    with TestClient(app) as client:
        assert client.post("/api/v1/pipeline/start").status_code == 200
        state = client.get("/api/v1/state").json()
        assert state["engine_status"] == "running"
        jobs = client.get("/api/v1/jobs").json()["jobs"]
        assert len(jobs) == 2
        assert all(job["status"] == "pending" for job in jobs)  # no worker online

        # Cancel a pending job through the API.
        target = jobs[0]["job_id"]
        cancelled = client.post(f"/api/v1/jobs/{target}/cancel").json()
        assert cancelled["status"] == "cancelled"
        retried = client.post(f"/api/v1/jobs/{target}/retry").json()
        assert retried["status"] == "pending"
        reset = client.post(f"/api/v1/jobs/{target}/reset").json()
        assert reset["generation"] == 1

        # Pause / stop.
        assert client.post("/api/v1/pipeline/pause").json()["engine_status"] == "paused"
        assert client.post("/api/v1/pipeline/stop").json()["engine_status"] == "idle"
        jobs_after = client.get("/api/v1/jobs").json()["jobs"]
        assert all(job["status"] == "cancelled" for job in jobs_after)

        # Job detail includes attempts/artifacts.
        detail = client.get(f"/api/v1/jobs/{target}").json()
        assert "attempts" in detail and "artifacts" in detail
        assert client.get("/api/v1/jobs/missing").status_code == 404

        # Logs endpoint returns job.log events from the audit store.
        orch.emit_event(
            "job.log",
            job_id=target,
            worker_id="w1",
            payload={"stream": "stdout", "chunk": "hello"},
        )
        logs = client.get("/api/v1/logs", params={"since": 0}).json()
        assert logs["entries"][-1]["text"] == "hello"
        assert logs["last_id"] == logs["entries"][-1]["id"]

        # Workers response lists configured worker.
        workers = client.get("/api/v1/workers").json()["workers"]
        assert workers[0]["worker_id"] == "w1"

        # Doctor endpoint.
        doctor = client.get("/api/v1/doctor").json()
        assert "checks" in doctor


def test_config_endpoints_update_file_and_notify(tmp_path) -> None:
    app, orch, _store, _blobs = _app_with_config(tmp_path)
    from autofluid.core.config import load_config

    with TestClient(app) as client:
        payload = client.get("/api/v1/config").json()
        assert payload["config"]["pipeline"]["id"] == "test"
        schema = client.get("/api/v1/config/schema").json()
        paths = {field["path"] for field in schema["fields"]}
        assert "daemon.listen" in paths and "workers.0.max_jobs" in paths

        response = client.put(
            "/api/v1/config",
            json={"path": "daemon.dispatch_interval_seconds", "value": 0.25},
        )
        assert response.status_code == 200
        assert response.json()["config"]["daemon"]["dispatch_interval_seconds"] == 0.25
        saved = load_config(orch.config_path)
        assert saved.daemon.dispatch_interval_seconds == 0.25

        response = client.put(
            "/api/v1/config",
            json={"daemon": {"log_level": "DEBUG"}},
        )
        assert response.status_code == 200
        assert load_config(orch.config_path).daemon.log_level == "DEBUG"

        bad = client.put("/api/v1/config", json={"daemon": {"unknown": 1}})
        assert bad.status_code == 400

        # Manually rewrite file and reload through API.
        saved = load_config(orch.config_path).model_copy(
            update={
                "daemon": load_config(orch.config_path).daemon.model_copy(
                    update={"log_level": "WARNING"}
                )
            }
        )
        from autofluid.core.config import save_config

        save_config(saved, orch.config_path)
        reloaded = client.post("/api/v1/config/reload").json()
        assert reloaded["config"]["daemon"]["log_level"] == "WARNING"


def test_blob_put_and_get(tmp_path) -> None:
    app, _orch, _store, _blobs = _app_with_config(tmp_path)
    data = b"autofluid-blob-content"
    sha = hashlib.sha256(data).hexdigest()
    with TestClient(app) as client:
        put = client.put(f"/api/v1/blobs/{sha}", content=data)
        assert put.status_code == 200
        assert put.json() == {"sha256": sha, "size": len(data)}
        get = client.get(f"/api/v1/blobs/{sha}")
        assert get.status_code == 200
        assert get.content == data
        assert client.put(f"/api/v1/blobs/{'0' * 64}", content=b"x").status_code == 400
        assert client.get(f"/api/v1/blobs/{'1' * 64}").status_code == 404


def test_sse_replays_backlog_and_streams_new_events(tmp_path) -> None:
    app, orch, _store, _blobs = _app_with_config(tmp_path)
    with TestClient(app) as client:
        orch.emit_event("pipeline.state_changed", payload={"engine_status": "running"})
        frames: list[str] = []
        with client.stream("GET", "/api/v1/events", params={"since": 0}) as response:
            assert response.status_code == 200
            for line in response.iter_lines():
                if line.startswith("data: "):
                    frames.append(line[len("data: ") :])
                    break
        assert frames
        assert json.loads(frames[0])["type"] == "pipeline.state_changed"


def test_agent_websocket_register_and_roundtrip(tmp_path) -> None:
    app, orch, store, _blobs = _app_with_config(tmp_path, token="secret")
    # Worker token equals api token via env-less config: set worker token.
    orch.config = orch.config.model_copy(
        update={
            "workers": [
                orch.config.workers[0].model_copy(update={"token": "wtok"}),
            ]
        }
    )
    with TestClient(app) as client:
        with client.websocket_connect("/agent/v1") as ws:
            ws.send_json(
                {
                    "type": "register",
                    "agent_id": "w1",
                    "hostname": "host",
                    "version": "test",
                    "capabilities": [],
                    "token": "wtok",
                    "active_jobs": [],
                }
            )
            ack = ws.receive_json()
            assert ack["type"] == "register_ack"
            assert ack["worker"]["paths"]["out"]

            client.post(
                "/api/v1/pipeline/start",
                headers={"Authorization": "Bearer secret"},
            )
            assign = ws.receive_json()
            assert assign["type"] == "assign"
            path = Path(assign["expected_outputs"]["x"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("payload", encoding="utf-8")
            ws.send_json(
                result_message(
                    assign,
                    artifacts=[artifact_for(path, kind="x")],
                )
            )
            # Wait for the result to be processed by the server task.
            deadline = time.time() + 5.0
            while time.time() < deadline:
                job = store.get_job(assign["job_id"])
                if job and job["status"] == "succeeded":
                    break
                time.sleep(0.05)
            assert store.get_job(assign["job_id"])["status"] == "succeeded"


def test_agent_websocket_rejects_bad_token(tmp_path) -> None:
    app, _orch, _store, _blobs = _app_with_config(tmp_path, token="secret")
    with TestClient(app) as client:
        with client.websocket_connect("/agent/v1") as ws:
            ws.send_json(
                {
                    "type": "register",
                    "agent_id": "w1",
                    "hostname": "host",
                    "version": "test",
                    "capabilities": [],
                    "token": "wrong",
                }
            )
            message = ws.receive_json()
            assert message["type"] == "error"
