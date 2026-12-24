"""API, SSE, blob, agent WebSocket and real uvicorn end-to-end tests."""
from __future__ import annotations
import asyncio
import hashlib
import json
import socket
import threading
import time
from pathlib import Path
import httpx
import uvicorn
from fastapi.testclient import TestClient
from autofluid.agent.agent import AgentBootstrap, AgentClient, build_local_checks
from autofluid.agent.context import ExecutorOutcome
from autofluid.api.server import build_orchestrator, create_app
from autofluid.core.config import load_config, save_config
from tests.autofluid_helpers import artifact_for, make_config, make_orchestrator, result_message, worker_cfg
def _app(tmp_path, *, api_token="", worker_token=""):
    config = make_config(tmp_path, table_rows=[("1", 1.0, 2.0), ("2", 3.0, 4.0)], workers=[worker_cfg(tmp_path, token=worker_token)])
    if api_token:
        config = config.model_copy(update={"daemon": config.daemon.model_copy(update={"api_token": api_token})})
    orch, store, blobs = make_orchestrator(tmp_path, config=config)
    return create_app(orch), orch, store, blobs
def test_rest_auth_lifecycle_jobs_logs_workers_doctor(tmp_path):
    app, orch, _, _ = _app(tmp_path, api_token="secret")
    h = {"Authorization": "Bearer secret"}
    with TestClient(app) as c:
        assert c.get("/api/v1/health").status_code == 200
        assert c.get("/api/v1/state").status_code == 401 and c.get("/api/v1/state", headers={"Authorization": "Bearer bad"}).status_code == 401
        assert c.get("/api/v1/state", headers=h).json()["engine_status"] == "idle"
        assert c.post("/api/v1/pipeline/start", headers=h).json()["engine_status"] == "running"
        jobs = c.get("/api/v1/jobs", headers=h).json()["jobs"]
        assert len(jobs) == 2 and all(job["status"] == "pending" for job in jobs)
        target = jobs[0]["job_id"]
        assert c.post(f"/api/v1/jobs/{target}/cancel", headers=h).json()["status"] == "cancelled"
        assert c.post(f"/api/v1/jobs/{target}/retry", headers=h).json()["status"] == "pending"
        assert c.post(f"/api/v1/jobs/{target}/reset", headers=h).json()["generation"] == 1
        assert c.post("/api/v1/pipeline/pause", headers=h).json()["engine_status"] == "paused"
        assert c.post("/api/v1/pipeline/stop", headers=h).json()["engine_status"] == "idle"
        assert all(job["status"] == "cancelled" for job in c.get("/api/v1/jobs", headers=h).json()["jobs"])
        detail = c.get(f"/api/v1/jobs/{target}", headers=h).json()
        assert "attempts" in detail and "artifacts" in detail and c.get("/api/v1/jobs/missing", headers=h).status_code == 404
        orch.emit_event("job.log", job_id=target, worker_id="w1", payload={"stream": "stdout", "chunk": "hello"})
        logs = c.get("/api/v1/logs", headers=h, params={"since": 0}).json()
        assert logs["entries"][-1]["text"] == "hello" and logs["last_id"] == logs["entries"][-1]["id"]
        workers = c.get("/api/v1/workers", headers=h).json()["workers"]
        assert workers[0]["worker_id"] == "w1" and "checks" in c.get("/api/v1/doctor", headers=h).json()
def test_config_endpoints_blob_and_sse(tmp_path):
    app, orch, _, _ = _app(tmp_path)
    with TestClient(app) as c:
        payload = c.get("/api/v1/config").json()
        paths = {f["path"] for f in c.get("/api/v1/config/schema").json()["fields"]}
        assert payload["config"]["pipeline"]["id"] == "test" and "daemon.listen" in paths and "workers.0.max_jobs" in paths
        assert c.put("/api/v1/config", json={"path": "daemon.dispatch_interval_seconds", "value": 0.25}).status_code == 200
        assert load_config(orch.config_path).daemon.dispatch_interval_seconds == 0.25
        assert c.put("/api/v1/config", json={"daemon": {"log_level": "DEBUG"}}).status_code == 200
        assert load_config(orch.config_path).daemon.log_level == "DEBUG" and c.put("/api/v1/config", json={"daemon": {"unknown": 1}}).status_code == 400
        saved = load_config(orch.config_path)
        save_config(saved.model_copy(update={"daemon": saved.daemon.model_copy(update={"log_level": "WARNING"})}), orch.config_path)
        assert c.post("/api/v1/config/reload").json()["config"]["daemon"]["log_level"] == "WARNING"
        data = b"autofluid-blob-content"
        sha = hashlib.sha256(data).hexdigest()
        assert c.put(f"/api/v1/blobs/{sha}", content=data).json() == {"sha256": sha, "size": len(data)}
        assert c.get(f"/api/v1/blobs/{sha}").content == data
        assert c.put(f"/api/v1/blobs/{'0' * 64}", content=b"x").status_code == 400 and c.get(f"/api/v1/blobs/{'1' * 64}").status_code == 404
        since = orch.store.max_event_id()
        orch.emit_event("pipeline.state_changed", payload={"engine_status": "running"})
        with c.stream("GET", "/api/v1/events", params={"since": since}) as response:
            line = next(line for line in response.iter_lines() if line.startswith("data: "))
        assert json.loads(line[len("data: "):])["type"] == "pipeline.state_changed"
def test_agent_websocket_auth_result_disconnect_reconnect_and_cancel(tmp_path):
    app, _orch, store, _blobs = _app(tmp_path, api_token="secret", worker_token="wtok")
    h = {"Authorization": "Bearer secret"}
    with TestClient(app) as c:
        with c.websocket_connect("/agent/v1") as ws:
            ws.send_json({"type": "register", "agent_id": "w1", "hostname": "h", "version": "t", "capabilities": [], "token": "wrong"})
            assert ws.receive_json()["type"] == "error"
        with c.websocket_connect("/agent/v1") as ws:
            ws.send_json({"type": "register", "agent_id": "w1", "hostname": "h", "version": "t", "capabilities": [], "token": "wtok"})
            ack = ws.receive_json()
            assert ack["type"] == "register_ack" and ack["worker"]["paths"]["out"]
            assert c.post("/api/v1/pipeline/start", headers=h).status_code == 200
            first = ws.receive_json()
            assert first["type"] == "assign" and first["attempt_no"] == 1
        deadline = time.time() + 5.0
        while time.time() < deadline and store.get_job(first["job_id"])["status"] != "pending":
            time.sleep(0.05)
        assert store.get_job(first["job_id"])["status"] == "pending"
        with c.websocket_connect("/agent/v1") as ws:
            ws.send_json({"type": "register", "agent_id": "w1", "hostname": "h", "version": "t", "capabilities": [], "token": "wtok", "active_jobs": []})
            assert ws.receive_json()["type"] == "register_ack"
            assert c.post("/api/v1/pipeline/start", headers=h).status_code == 200
            second = ws.receive_json()
            assert second["type"] == "assign" and second["attempt_no"] == 2 and second["job_id"] == first["job_id"]
            path = Path(second["expected_outputs"]["out"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("payload", encoding="utf-8")
            ws.send_json(result_message(second, artifacts=[artifact_for(path, kind="out")]))
            deadline = time.time() + 5.0
            while time.time() < deadline and store.get_job(second["job_id"])["status"] != "succeeded":
                time.sleep(0.05)
            assert store.get_job(second["job_id"])["status"] == "succeeded"
            third = ws.receive_json()
            assert third["type"] == "assign" and third["job_id"] != second["job_id"]
            assert c.post("/api/v1/pipeline/stop", headers=h).status_code == 200
            cancel = ws.receive_json()
            assert cancel["type"] == "cancel" and cancel["job_id"] == third["job_id"] and store.get_job(third["job_id"])["status"] == "cancelled"
def _write(path, text):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p
class Producer:
    name = "prod"
    def run(self, ctx):
        ctx.log("stdout", f"produce {ctx.config_key}")
        ctx.progress(0.5, "halfway")
        _write(ctx.expected_outputs["x"], f"x-{ctx.config_key}")
        return ExecutorOutcome(True, 0, "")
    def shutdown(self): return None
class Consumer:
    name = "cons"
    def run(self, ctx):
        if not ctx.inputs or not Path(ctx.inputs[0]["target"]).is_file():
            return ExecutorOutcome(False, 3, "missing input")
        content = Path(ctx.inputs[0]["target"]).read_text(encoding="utf-8")
        if not content.startswith("x-"):
            return ExecutorOutcome(False, 4, f"bad input content: {content}")
        _write(ctx.expected_outputs["y"], f"y-{content}")
        return ExecutorOutcome(True, 0, "")
    def shutdown(self): return None
def _free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port
def _e2e_config(tmp_path):
    stages = [
        {"name": "s1", "executor": "prod", "capabilities": ["prod"], "outputs": {"x": "{paths.out}/{config}.x"}, "blob_outputs": ["x"]},
        {"name": "s2", "executor": "cons", "capabilities": ["cons"], "depends_on": ["s1"], "inputs": {"x": "{paths.incoming}/{artifact_name}"}, "outputs": {"y": "{paths.out}/{config}.y"}},
    ]
    workers = [worker_cfg(tmp_path, "w1", caps=["prod"], token="t1", out=tmp_path / "out1"), worker_cfg(tmp_path, "w2", caps=["cons"], token="t2", out=tmp_path / "out2", incoming=tmp_path / "incoming")]
    config = make_config(tmp_path, stages=stages, workers=workers, table_rows=[("1", 1.0, 2.0), ("2", 3.0, 4.0)])
    config = config.model_copy(update={"daemon": config.daemon.model_copy(update={"api_token": "admin"})})
    path = tmp_path / "autofluid_config.toml"
    save_config(config, str(path))
    return str(path)
async def _wait_until(predicate, timeout=20.0, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if await predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("等待条件超时")
async def _e2e(tmp_path):
    orch = build_orchestrator(_e2e_config(tmp_path))
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(create_app(orch), host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base_url, headers, tasks = f"http://127.0.0.1:{port}", {"Authorization": "Bearer admin"}, []
    try:
        async with httpx.AsyncClient(base_url=base_url, headers=headers, timeout=10.0) as client:
            async def healthy():
                try:
                    return (await client.get("/api/v1/health")).status_code == 200
                except httpx.HTTPError:
                    return False
            await _wait_until(healthy, timeout=15.0)
            agents = [
                AgentClient(AgentBootstrap(agent_id="w1", daemon_url=base_url, token="t1", capabilities=("prod",)), executors={"prod": Producer()}),
                AgentClient(AgentBootstrap(agent_id="w2", daemon_url=base_url, token="t2", capabilities=("cons",)), executors={"cons": Consumer()}),
            ]
            tasks = [asyncio.create_task(agent.run_forever()) for agent in agents]
            async def workers_online():
                return all(worker["connected"] for worker in (await client.get("/api/v1/workers")).json()["workers"])
            await _wait_until(workers_online, timeout=15.0)
            start = await client.post("/api/v1/pipeline/start")
            assert start.status_code == 200 and start.json()["engine_status"] == "running"
            async def completed():
                state = (await client.get("/api/v1/state")).json()
                return state["engine_status"] == "idle" and (state["run"] or {}).get("status") == "completed"
            await _wait_until(completed, timeout=30.0)
            jobs = (await client.get("/api/v1/jobs")).json()["jobs"]
            assert len(jobs) == 4 and {job["status"] for job in jobs} == {"succeeded"}
            for job in jobs:
                artifacts = (await client.get(f"/api/v1/jobs/{job['job_id']}")).json()["artifacts"]
                if job["stage"] == "s1":
                    assert artifacts[0]["location"].startswith("blob://")
                    blob = await client.get(f"/api/v1/blobs/{artifacts[0]['sha256']}")
                    assert blob.status_code == 200 and blob.text == f"x-{job['config_key']}"
                else:
                    assert artifacts[0]["location"].startswith("agent://w2/")
                    assert (tmp_path / "out2" / f"{job['config_key']}.y").read_text(encoding="utf-8") == f"y-x-{job['config_key']}"
            assert (tmp_path / "incoming" / "1.x").read_text(encoding="utf-8") == "x-1" and (tmp_path / "out1" / "1.x").exists()
            logs = (await client.get("/api/v1/logs")).json()["entries"]
            assert any("produce 1" in entry["text"] for entry in logs) and orch.store.get_events(types=("job.progress",))
            from autofluid.cli import main as cli_main
            assert cli_main(["--url", base_url, "--token", "admin", "status", "--json"]) == 0
            assert cli_main(["--url", base_url, "--token", "admin", "jobs", "--json"]) == 0
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        server.should_exit = True
        thread.join(timeout=10)
        orch.store.close()
def test_agent_roundtrip_through_real_server(tmp_path):
    asyncio.run(_e2e(tmp_path))
def test_cli_local_config_and_agent_checks(tmp_path, monkeypatch, capsys):
    from autofluid.cli import main as cli_main
    config = make_config(tmp_path)
    path = tmp_path / "config.toml"
    save_config(config, str(path))
    assert cli_main(["config", "validate", "--config", str(path)]) == 0 and "配置有效" in capsys.readouterr().out
    assert cli_main(["config", "get", "--config", str(path), "--json"]) == 0 and '"test"' in capsys.readouterr().out
    assert cli_main(["config", "schema", "--config", str(path)]) == 0
    assert cli_main(["config", "set", "daemon.listen", "127.0.0.1:12345", "--config", str(path)]) == 0 and load_config(str(path)).daemon.listen == "127.0.0.1:12345"
    assert cli_main(["config", "set", "daemon.lease_ttl_seconds", "not-a-number", "--config", str(path)]) != 0
    existing, missing = tmp_path / "tool.exe", tmp_path / "missing.exe"
    existing.write_text("", encoding="utf-8")
    checks = {c["name"]: c for c in build_local_checks({"sw_exe": str(existing), "sc_exe": str(missing), "fluent_path": str(existing)}, version="4.0.0")}
    assert checks["agent_version"] == {"name": "agent_version", "ok": True, "detail": "4.0.0"}
    assert checks["path.sw_exe"]["ok"] is True and checks["path.sc_exe"]["ok"] is False and "interactive_session" in checks
    monkeypatch.setenv("SESSIONNAME", "Console")
    assert {c["name"]: c for c in build_local_checks({"sw_exe": str(existing)})}["interactive_session"]["ok"] is True
    monkeypatch.setenv("SESSIONNAME", "Services")
    assert {c["name"]: c for c in build_local_checks({"sw_exe": str(existing)})}["interactive_session"]["ok"] is False
