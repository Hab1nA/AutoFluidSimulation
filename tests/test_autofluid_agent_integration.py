"""End-to-end integration test: uvicorn daemon + two AgentClients + blobs."""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from autofluid.agent.agent import AgentBootstrap, AgentClient
from autofluid.agent.context import ExecutorOutcome, JobContext
from autofluid.api.server import build_orchestrator, create_app
from autofluid.core.config import save_config
from tests.autofluid_helpers import make_config


class ProducerExecutor:
    name = "prod"

    def run(self, ctx: JobContext) -> ExecutorOutcome:
        ctx.log("stdout", f"produce {ctx.config_key}")
        ctx.progress(0.5, "halfway")
        path = Path(ctx.expected_outputs["x"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"x-{ctx.config_key}", encoding="utf-8")
        return ExecutorOutcome(True, 0, "")

    def shutdown(self) -> None:
        return None


class ConsumerExecutor:
    name = "cons"

    def run(self, ctx: JobContext) -> ExecutorOutcome:
        if not ctx.inputs:
            return ExecutorOutcome(False, 3, "missing inputs")
        target = Path(ctx.inputs[0]["target"])
        if not target.is_file():
            return ExecutorOutcome(False, 3, f"input not materialized: {target}")
        content = target.read_text(encoding="utf-8")
        if not content.startswith("x-"):
            return ExecutorOutcome(False, 4, f"bad input content: {content}")
        path = Path(ctx.expected_outputs["y"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"y-{content}", encoding="utf-8")
        return ExecutorOutcome(True, 0, "")

    def shutdown(self) -> None:
        return None


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _write_config(tmp_path: Path) -> tuple[str, dict[str, Any]]:
    config = make_config(
        tmp_path,
        stages=[
            {
                "name": "s1",
                "executor": "prod",
                "capabilities": ["prod"],
                "outputs": {"x": "{paths.out}/{config}.x"},
                "blob_outputs": ["x"],
            },
            {
                "name": "s2",
                "executor": "cons",
                "capabilities": ["cons"],
                "depends_on": ["s1"],
                "inputs": {"x": "{paths.incoming}/{artifact_name}"},
                "outputs": {"y": "{paths.out}/{config}.y"},
            },
        ],
        workers=[
            {
                "id": "w1",
                "capabilities": ["prod"],
                "max_jobs": 1,
                "token": "t1",
                "paths": {"out": str(tmp_path / "out1")},
            },
            {
                "id": "w2",
                "capabilities": ["cons"],
                "max_jobs": 1,
                "token": "t2",
                "paths": {
                    "out": str(tmp_path / "out2"),
                    "incoming": str(tmp_path / "incoming"),
                },
            },
        ],
        table_rows=[("1", 1.0, 2.0), ("2", 3.0, 4.0)],
    )
    config = config.model_copy(
        update={
            "daemon": config.daemon.model_copy(update={"api_token": "admin"}),
        }
    )
    config_path = tmp_path / "autofluid_config.toml"
    save_config(config, str(config_path))
    return str(config_path), {
        "out1": tmp_path / "out1",
        "out2": tmp_path / "out2",
        "incoming": tmp_path / "incoming",
    }


async def _wait_until(
    predicate: Any, timeout: float = 20.0, interval: float = 0.05
) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if await predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("等待条件超时")


def test_agent_roundtrip_through_real_server(tmp_path) -> None:
    asyncio.run(_agent_roundtrip_scenario(tmp_path))


async def _agent_roundtrip_scenario(tmp_path) -> None:
    config_path, dirs = _write_config(tmp_path)
    orch = build_orchestrator(config_path)
    app = create_app(orch)
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            lifespan="on",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    headers = {"Authorization": "Bearer admin"}
    agent_tasks: list[asyncio.Task[None]] = []
    try:
        async with httpx.AsyncClient(
            base_url=base_url, headers=headers, timeout=10.0
        ) as client:
            async def healthy() -> bool:
                try:
                    response = await client.get("/api/v1/health")
                    return response.status_code == 200
                except httpx.HTTPError:
                    return False

            await _wait_until(healthy, timeout=15.0)

            agent1 = AgentClient(
                AgentBootstrap(
                    agent_id="w1",
                    daemon_url=base_url,
                    token="t1",
                    capabilities=("prod",),
                ),
                executors={"prod": ProducerExecutor()},
            )
            agent2 = AgentClient(
                AgentBootstrap(
                    agent_id="w2",
                    daemon_url=base_url,
                    token="t2",
                    capabilities=("cons",),
                ),
                executors={"cons": ConsumerExecutor()},
            )
            agent_tasks = [
                asyncio.create_task(agent1.run_forever()),
                asyncio.create_task(agent2.run_forever()),
            ]

            async def workers_online() -> bool:
                response = await client.get("/api/v1/workers")
                workers = response.json()["workers"]
                return all(worker["connected"] for worker in workers)

            await _wait_until(workers_online, timeout=15.0)

            start = await client.post("/api/v1/pipeline/start")
            assert start.status_code == 200
            assert start.json()["engine_status"] == "running"

            async def run_completed() -> bool:
                state = (await client.get("/api/v1/state")).json()
                return state["engine_status"] == "idle" and (
                    state["run"] or {}
                ).get("status") == "completed"

            await _wait_until(run_completed, timeout=30.0)

            jobs = (await client.get("/api/v1/jobs")).json()["jobs"]
            assert len(jobs) == 4
            assert {job["status"] for job in jobs} == {"succeeded"}
            s1_jobs = [job for job in jobs if job["stage"] == "s1"]
            s2_jobs = [job for job in jobs if job["stage"] == "s2"]
            for job in s1_jobs:
                artifacts = (await client.get(f"/api/v1/jobs/{job['job_id']}")).json()["artifacts"]
                assert artifacts[0]["location"].startswith("blob://")
                sha = artifacts[0]["sha256"]
                blob = await client.get(f"/api/v1/blobs/{sha}")
                assert blob.status_code == 200
                assert blob.text == f"x-{job['config_key']}"
            for job in s2_jobs:
                artifacts = (await client.get(f"/api/v1/jobs/{job['job_id']}")).json()["artifacts"]
                assert artifacts[0]["location"].startswith("agent://w2/")
                assert (dirs["out2"] / f"{job['config_key']}.y").read_text() == (
                    f"y-x-{job['config_key']}"
                )
            # Inputs were materialized on w2 via blob download.
            assert (dirs["incoming"] / "1.x").read_text() == "x-1"
            assert (dirs["incoming"] / "2.x").read_text() == "x-2"

            logs = (await client.get("/api/v1/logs")).json()["entries"]
            assert any("produce 1" in entry["text"] for entry in logs)
            progress_events = orch.store.get_events(types=("job.progress",))
            assert progress_events

            # CLI smoke against the live server.
            from autofluid.cli import main as cli_main

            assert (
                cli_main(["--url", base_url, "--token", "admin", "status", "--json"])
                == 0
            )
            assert (
                cli_main(["--url", base_url, "--token", "admin", "jobs", "--json"])
                == 0
            )
            assert (dirs["out1"] / "1.x").exists()
    finally:
        for task in agent_tasks:
            task.cancel()
        if agent_tasks:
            await asyncio.gather(*agent_tasks, return_exceptions=True)
        server.should_exit = True
        thread.join(timeout=10)
        orch.store.close()


def test_cli_local_config_commands(tmp_path, capsys) -> None:
    from autofluid.cli import main as cli_main
    from autofluid.core.config import load_config

    config = make_config(tmp_path)
    path = tmp_path / "config.toml"
    save_config(config, str(path))
    assert cli_main(["config", "validate", "--config", str(path)]) == 0
    captured = capsys.readouterr()
    assert "配置有效" in captured.out
    assert cli_main(["config", "get", "--config", str(path), "--json"]) == 0
    captured = capsys.readouterr()
    assert '"test"' in captured.out
    assert cli_main(["config", "schema", "--config", str(path)]) == 0
    assert cli_main(
        ["config", "set", "daemon.listen", "127.0.0.1:12345", "--config", str(path)]
    ) == 0
    assert load_config(str(path)).daemon.listen == "127.0.0.1:12345"
    assert cli_main(
        ["config", "set", "daemon.lease_ttl_seconds", "not-a-number", "--config", str(path)]
    ) != 0


def test_agent_local_checks_report_paths_version_and_session(tmp_path, monkeypatch) -> None:
    from autofluid.agent.agent import build_local_checks

    existing = tmp_path / "tool.exe"
    existing.write_text("", encoding="utf-8")
    missing = tmp_path / "missing.exe"
    checks = build_local_checks(
        {
            "sw_exe": str(existing),
            "sc_exe": str(missing),
            "fluent_path": str(existing),
        },
        version="4.0.0",
    )
    by_name = {check["name"]: check for check in checks}
    assert by_name["agent_version"] == {
        "name": "agent_version",
        "ok": True,
        "detail": "4.0.0",
    }
    assert by_name["path.sw_exe"]["ok"] is True
    assert by_name["path.sc_exe"]["ok"] is False
    assert "interactive_session" in by_name

    monkeypatch.setenv("SESSIONNAME", "Console")
    checks2 = build_local_checks({"sw_exe": str(existing)})
    by_name2 = {check["name"]: check for check in checks2}
    assert by_name2["interactive_session"]["ok"] is True

    monkeypatch.setenv("SESSIONNAME", "Services")
    checks3 = build_local_checks({"sw_exe": str(existing)})
    by_name3 = {check["name"]: check for check in checks3}
    assert by_name3["interactive_session"]["ok"] is False
