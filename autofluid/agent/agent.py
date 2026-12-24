"""Worker agent: outbound WebSocket client that executes assigned jobs."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import socket
import tempfile
import threading
from dataclasses import dataclass
from typing import Any

import httpx

from autofluid import __version__
from autofluid.agent.context import Executor, ExecutorOutcome, JobContext
from autofluid.core.pipeline import basename

logger = logging.getLogger("autofluid.agent")


@dataclass(frozen=True)
class AgentBootstrap:
    """Minimal bootstrap settings kept on the agent host."""

    agent_id: str
    daemon_url: str
    token: str = ""
    log_dir: str = ""
    capabilities: tuple[str, ...] = ()


def default_agent_config_path() -> str:
    env_path = os.environ.get("AUTOFLUID_AGENT_CONFIG", "").strip()
    if env_path:
        return env_path
    return os.path.join(os.getcwd(), "autofluid_agent.toml")


def load_agent_bootstrap(path: str | None = None) -> AgentBootstrap:
    """Load the agent bootstrap TOML and apply env/CLI-independent defaults."""
    config_path = path or default_agent_config_path()
    raw: dict[str, Any] = {}
    if os.path.exists(config_path):
        import tomllib

        with open(config_path, "rb") as handle:
            data = tomllib.load(handle)
        if isinstance(data, dict):
            raw = data.get("agent", data) or {}
    agent_id = str(
        os.environ.get("AUTOFLUID_AGENT_ID", "").strip()
        or raw.get("agent_id", "")
        or socket.gethostname()
    ).strip()
    daemon_url = str(
        os.environ.get("AUTOFLUID_DAEMON_URL", "").strip()
        or raw.get("daemon_url", "")
        or "http://127.0.0.1:8787"
    ).strip()
    token = str(
        os.environ.get("AUTOFLUID_AGENT_TOKEN", "").strip()
        or raw.get("token", "")
        or ""
    ).strip()
    log_dir = str(raw.get("log_dir", "") or "").strip()
    raw_caps = raw.get("capabilities", []) or []
    capabilities = tuple(str(item) for item in raw_caps) if isinstance(raw_caps, list) else ()
    if not agent_id:
        raise ValueError("agent_id 不能为空")
    return AgentBootstrap(
        agent_id=agent_id,
        daemon_url=daemon_url,
        token=token,
        log_dir=log_dir,
        capabilities=capabilities,
    )


_CHECK_PATH_KEYS = (
    "sw_exe",
    "sw_model",
    "excel",
    "step_dir",
    "sc_exe",
    "sc_script",
    "sc_bridge",
    "scdoc_dir",
    "working_dir",
    "scripts_dir",
    "ref_files_dir",
    "msh_dir",
    "result_dir",
    "flag_dir",
    "conda_exe",
    "fluent_path",
    "mpi_bin_dir",
    "postprocess_output_dir",
    "postprocess_animation_dir",
    "postprocess_metrics_dir",
    "data_dir",
    "log_dir",
)


def build_local_checks(
    worker_paths: dict[str, str], *, version: str = __version__
) -> list[dict[str, Any]]:
    """Collect local tool/path checks reported to the daemon for `doctor`."""
    checks: list[dict[str, Any]] = [
        {"name": "agent_version", "ok": bool(version), "detail": version}
    ]
    for key in _CHECK_PATH_KEYS:
        value = worker_paths.get(key)
        if not value:
            continue
        checks.append(
            {
                "name": f"path.{key}",
                "ok": os.path.exists(value),
                "detail": str(value),
            }
        )
    if any(key in worker_paths for key in ("sw_exe", "sc_exe", "sc_bridge")):
        session = os.environ.get("SESSIONNAME", "")
        checks.append(
            {
                "name": "interactive_session",
                "ok": session not in ("", "Services"),
                "detail": session or "未检测到交互式桌面会话",
            }
        )
    return checks


def http_to_ws(daemon_url: str) -> str:
    """Convert the daemon HTTP base URL to the agent WebSocket URL."""
    base = daemon_url.rstrip("/")
    if base.startswith("https://"):
        base = "wss://" + base[len("https://") :]
    elif base.startswith("http://"):
        base = "ws://" + base[len("http://") :]
    elif not (base.startswith("ws://") or base.startswith("wss://")):
        base = "ws://" + base
    if base.endswith("/agent/v1"):
        return base
    return base + "/agent/v1"


class _LogRouter(logging.Handler):
    """Route logs from executor threads to the active job's log callback."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self._local = threading.local()

    def bind(self, ctx: JobContext) -> None:
        self._local.log = ctx.log

    def unbind(self) -> None:
        self._local.log = None

    def emit(self, record: logging.LogRecord) -> None:
        log_fn = getattr(self._local, "log", None)
        if log_fn is None:
            return
        try:
            log_fn("daemon", self.format(record))
        except Exception:
            pass


@dataclass
class _RunningJob:
    ctx: JobContext
    task: asyncio.Task[None]
    cancel_requested: bool = False


class AgentClient:
    """Connects to the daemon, runs assigned jobs and reports structured results."""

    def __init__(
        self,
        bootstrap: AgentBootstrap,
        *,
        executors: dict[str, Executor] | None = None,
    ) -> None:
        self.bootstrap = bootstrap
        if executors is None:
            from autofluid.adapters import default_executors

            executors = default_executors()
        self._executors = executors
        self._worker_paths: dict[str, str] = {}
        self._worker_params: dict[str, Any] = {}
        self._max_jobs = 1
        self._heartbeat_interval = 10.0
        self._lease_ttl = 45.0
        self._running: dict[str, _RunningJob] = {}
        self._outbox: asyncio.Queue[dict[str, Any]] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._http: httpx.AsyncClient | None = None
        self._log_router = _LogRouter()
        self._log_router.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
        root_logger = logging.getLogger()
        if self._log_router not in root_logger.handlers:
            root_logger.addHandler(self._log_router)

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    async def run_forever(self) -> None:
        """Reconnect loop with bounded backoff."""
        backoff = 1.0
        while True:
            try:
                await self._run_session()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("worker 会话断开: %s，%.1fs 后重连", exc, backoff)
            await self._stop_running_jobs()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 15.0)

    async def _run_session(self) -> None:
        from websockets.asyncio.client import connect

        self._loop = asyncio.get_running_loop()
        outbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._outbox = outbox
        ws_url = http_to_ws(self.bootstrap.daemon_url)
        logger.info(
            "agent %s 正在连接 daemon: %s", self.bootstrap.agent_id, ws_url
        )
        async with connect(
            ws_url,
            ping_interval=20,
            ping_timeout=20,
            max_size=None,
            open_timeout=15,
        ) as websocket:
            await websocket.send(
                json.dumps(
                    {
                        "type": "register",
                        "agent_id": self.bootstrap.agent_id,
                        "hostname": socket.gethostname(),
                        "version": __version__,
                        "capabilities": self._local_capabilities(),
                        "token": self.bootstrap.token,
                        "active_jobs": list(self._running.keys()),
                    }
                )
            )
            ack_raw = await asyncio.wait_for(websocket.recv(), timeout=15.0)
            ack = json.loads(ack_raw)
            if ack.get("type") != "register_ack":
                raise RuntimeError(f"注册失败: {ack}")
            self._apply_worker_config(ack)
            logger.info(
                "agent %s 注册成功: paths=%d heartbeat=%.1fs",
                self.bootstrap.agent_id,
                len(self._worker_paths),
                self._heartbeat_interval,
            )
            heartbeat_task = asyncio.create_task(
                self._heartbeat_loop(websocket)
            )
            sender_task = asyncio.create_task(self._sender_loop(websocket, outbox))
            try:
                while True:
                    raw = await websocket.recv()
                    try:
                        message = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(message, dict):
                        continue
                    await self._handle_message(message)
            finally:
                for task in (heartbeat_task, sender_task):
                    task.cancel()
                for task in (heartbeat_task, sender_task):
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass
                self._outbox = None

    def _local_capabilities(self) -> list[str]:
        if self.bootstrap.capabilities:
            return list(self.bootstrap.capabilities)
        return sorted(self._executors.keys())

    def _apply_worker_config(self, message: dict[str, Any]) -> None:
        worker = message.get("worker") or {}
        paths = worker.get("paths") or {}
        params = worker.get("params") or {}
        self._worker_paths = {str(k): str(v) for k, v in paths.items()}
        self._worker_params = dict(params) if isinstance(params, dict) else {}
        max_jobs = worker.get("max_jobs")
        if isinstance(max_jobs, int) and max_jobs >= 1:
            self._max_jobs = max_jobs
        heartbeat = message.get("heartbeat_interval_seconds")
        if isinstance(heartbeat, (int, float)) and heartbeat > 0:
            self._heartbeat_interval = float(heartbeat)
        lease_ttl = message.get("lease_ttl_seconds")
        if isinstance(lease_ttl, (int, float)) and lease_ttl > 0:
            self._lease_ttl = float(lease_ttl)
        checks = build_local_checks(self._worker_paths)
        self._emit({"type": "checks", "checks": checks})

    async def _heartbeat_loop(self, websocket: Any) -> None:
        while True:
            await asyncio.sleep(self._heartbeat_interval)
            await websocket.send(
                json.dumps(
                    {
                        "type": "heartbeat",
                        "active_jobs": list(self._running.keys()),
                    }
                )
            )

    async def _sender_loop(
        self, websocket: Any, outbox: asyncio.Queue[dict[str, Any]]
    ) -> None:
        while True:
            payload = await outbox.get()
            await websocket.send(json.dumps(payload, ensure_ascii=False))

    def _emit(self, payload: dict[str, Any]) -> None:
        outbox = self._outbox
        loop = self._loop
        if outbox is None or loop is None:
            return

        def _put() -> None:
            try:
                outbox.put_nowait(payload)
            except Exception:
                pass

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is loop:
            _put()
        else:
            try:
                loop.call_soon_threadsafe(_put)
            except RuntimeError:
                pass

    # ------------------------------------------------------------------
    # Message handling
    # ------------------------------------------------------------------

    async def _handle_message(self, message: dict[str, Any]) -> None:
        msg_type = str(message.get("type") or "")
        if msg_type == "assign":
            await self._start_job(message)
        elif msg_type == "cancel":
            job_id = str(message.get("job_id") or "")
            record = self._running.get(job_id)
            if record is not None:
                record.cancel_requested = True
                record.ctx.cancel_event.set()
                record.ctx.kill_processes()
        elif msg_type == "config_update":
            self._apply_worker_config(message)
            logger.info("agent 配置已更新")
        elif msg_type == "ping":
            self._emit({"type": "pong"})
        elif msg_type in ("ack", "heartbeat_ack", "pong"):
            return
        elif msg_type == "error":
            logger.warning("daemon 返回错误: %s", message.get("message"))
        else:
            logger.debug("忽略未知消息类型: %s", msg_type)

    async def _start_job(self, payload: dict[str, Any]) -> None:
        job_id = str(payload.get("job_id") or "")
        if not job_id or job_id in self._running:
            return
        stage = payload.get("stage") or {}
        config_key = str(payload.get("config_key") or "")
        attempt_no = int(payload.get("attempt_no") or 0)
        generation = int(payload.get("generation") or 0)
        cancel_event = threading.Event()
        ctx = JobContext(
            job_id=job_id,
            attempt_no=attempt_no,
            generation=generation,
            config_key=config_key,
            config_params=dict(payload.get("config_params") or {}),
            stage_name=str(stage.get("name") or ""),
            executor=str(stage.get("executor") or ""),
            stage_params=dict(stage.get("params") or {}),
            worker_params=dict(self._worker_params),
            paths=dict(self._worker_paths),
            inputs=list(payload.get("inputs") or []),
            expected_outputs=dict(payload.get("expected_outputs") or {}),
            output_templates=dict(payload.get("output_templates") or {}),
            timeout_seconds=float(payload.get("timeout_seconds") or 3600.0),
            blob_outputs=[
                str(kind)
                for kind in (
                    payload.get("blob_outputs")
                    or stage.get("blob_outputs")
                    or []
                )
            ],
            cancel_event=cancel_event,
        )
        ctx.log = lambda stream, text: self._emit(
            {
                "type": "log",
                "job_id": job_id,
                "attempt_no": attempt_no,
                "generation": generation,
                "stream": stream,
                "chunk": text,
            }
        )
        ctx.progress = lambda fraction, text: self._emit(
            {
                "type": "progress",
                "job_id": job_id,
                "attempt_no": attempt_no,
                "generation": generation,
                "fraction": fraction,
                "text": text,
            }
        )
        task = asyncio.create_task(self._run_job(ctx))
        self._running[job_id] = _RunningJob(ctx=ctx, task=task)
        self._emit(
            {
                "type": "started",
                "job_id": job_id,
                "attempt_no": attempt_no,
                "generation": generation,
            }
        )

    async def _run_job(self, ctx: JobContext) -> None:
        record = self._running.get(ctx.job_id)
        try:
            input_error = await self._materialize_inputs(ctx)
            if input_error:
                self._emit_result(ctx, "failed", 2, input_error, [])
                return
            executor = self._executors.get(ctx.executor)
            if executor is None:
                self._emit_result(
                    ctx,
                    "failed",
                    2,
                    f"未知 executor: {ctx.executor!r}",
                    [],
                )
                return
            outcome = await self._execute_with_watchdog(ctx, executor)
            if record is not None and record.cancel_requested:
                self._emit_result(ctx, "cancelled", outcome.exit_code, "cancelled", [])
                return
            if outcome.cancelled or (ctx.cancel_event.is_set() and not outcome.success):
                self._emit_result(ctx, "cancelled", outcome.exit_code, "cancelled", [])
                return
            if not outcome.success:
                self._emit_result(
                    ctx,
                    "failed",
                    outcome.exit_code,
                    outcome.error or "执行失败",
                    [],
                )
                return
            success, artifacts, error = await self._collect_artifacts(ctx)
            if not success:
                self._emit_result(ctx, "failed", 1, error, [])
                return
            self._emit_result(ctx, "succeeded", 0, "", artifacts)
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("任务 %s 执行异常", ctx.job_id)
            self._emit_result(ctx, "failed", 1, f"agent 异常: {type(exc).__name__}: {exc}", [])
        finally:
            self._running.pop(ctx.job_id, None)

    async def _execute_with_watchdog(
        self, ctx: JobContext, executor: Executor
    ) -> ExecutorOutcome:
        loop = asyncio.get_running_loop()

        def _invoke() -> ExecutorOutcome:
            self._log_router.bind(ctx)
            try:
                return executor.run(ctx)
            except Exception as exc:
                return ExecutorOutcome(
                    False, 1, f"executor 异常: {type(exc).__name__}: {exc}"
                )
            finally:
                self._log_router.unbind()

        future = loop.run_in_executor(None, _invoke)
        deadline = loop.time() + ctx.timeout_seconds
        while True:
            if future.done():
                try:
                    return future.result()
                except Exception as exc:  # pragma: no cover - defensive
                    return ExecutorOutcome(False, 1, f"executor 异常: {exc}")
            if ctx.cancel_event.is_set():
                ctx.kill_processes()
                try:
                    await asyncio.wait_for(asyncio.shield(future), timeout=10.0)
                except (asyncio.TimeoutError, Exception):
                    pass
                return ExecutorOutcome(False, cancelled=True, error="cancelled")
            if loop.time() >= deadline:
                ctx.cancel_event.set()
                ctx.kill_processes()
                try:
                    await asyncio.wait_for(asyncio.shield(future), timeout=15.0)
                except (asyncio.TimeoutError, Exception):
                    pass
                return ExecutorOutcome(
                    False, 124, f"任务超时 ({ctx.timeout_seconds}s)"
                )
            await asyncio.sleep(0.2)

    async def _materialize_inputs(self, ctx: JobContext) -> str:
        for item in ctx.inputs:
            source = str(item.get("source") or "")
            target = str(item.get("target") or "")
            if not source.startswith("blob://") or not target:
                continue
            sha = source[len("blob://") :]
            try:
                data = await self._download_blob(sha)
            except Exception as exc:
                return f"下载输入 {item.get('kind')} 失败: {exc}"
            actual = hashlib.sha256(data).hexdigest()
            if actual != sha:
                return f"下载输入 {item.get('kind')} 校验失败: sha={actual} expected={sha}"
            parent = os.path.dirname(target)
            if parent:
                os.makedirs(parent, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(dir=parent or ".")
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                os.replace(tmp_path, target)
            except Exception as exc:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                return f"写入输入 {item.get('kind')} 失败: {exc}"
            ctx.log("daemon", f"已下载输入 {item.get('kind')} -> {target}")
        return ""

    async def _collect_artifacts(
        self, ctx: JobContext
    ) -> tuple[bool, list[dict[str, Any]], str]:
        blob_outputs = set(ctx.blob_outputs)
        artifacts: list[dict[str, Any]] = []
        for kind, path in ctx.expected_outputs.items():
            if not os.path.isfile(path):
                return False, [], f"期望产物不存在: {kind} ({path})"
            size = os.path.getsize(path)
            if size <= 0:
                return False, [], f"期望产物为空: {kind} ({path})"
            sha = await asyncio.to_thread(_hash_file, path)
            if kind in blob_outputs:
                try:
                    await self._upload_blob(sha, path)
                except Exception as exc:
                    return False, [], f"上传产物 {kind} 失败: {exc}"
                location = f"blob://{sha}"
            else:
                location = f"agent://{self.bootstrap.agent_id}/{path}"
            artifacts.append(
                {
                    "kind": kind,
                    "name": basename(path),
                    "location": location,
                    "size": size,
                    "sha256": sha,
                }
            )
        return True, artifacts, ""

    async def _download_blob(self, sha: str) -> bytes:
        client = self._ensure_http()
        response = await client.get(f"/api/v1/blobs/{sha}")
        response.raise_for_status()
        return response.content

    async def _upload_blob(self, sha: str, path: str) -> None:
        client = self._ensure_http()
        with open(path, "rb") as handle:
            data = await asyncio.to_thread(handle.read)
        response = await client.put(
            f"/api/v1/blobs/{sha}",
            content=data,
            headers={"Content-Type": "application/octet-stream"},
        )
        response.raise_for_status()

    def _ensure_http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                base_url=self.bootstrap.daemon_url.rstrip("/"),
                headers={"Authorization": f"Bearer {self.bootstrap.token}"},
                timeout=httpx.Timeout(120.0, connect=15.0),
            )
        return self._http

    def _emit_result(
        self,
        ctx: JobContext,
        status: str,
        exit_code: int,
        error: str,
        artifacts: list[dict[str, Any]],
    ) -> None:
        payload: dict[str, Any] = {
            "type": "result",
            "job_id": ctx.job_id,
            "attempt_no": ctx.attempt_no,
            "generation": ctx.generation,
            "status": status,
            "exit_code": exit_code,
            "error": error,
            "artifacts": artifacts,
        }
        self._emit(payload)

    async def _stop_running_jobs(self) -> None:
        records = list(self._running.values())
        if not records:
            return
        for record in records:
            record.cancel_requested = True
            record.ctx.cancel_event.set()
            record.ctx.kill_processes()
        tasks = [record.task for record in records]
        done, pending = await asyncio.wait(tasks, timeout=10.0)
        for task in pending:
            task.cancel()
        for task in done:
            try:
                task.result()
            except Exception:
                pass
        self._running.clear()

    def shutdown(self) -> None:
        for executor in self._executors.values():
            try:
                executor.shutdown()
            except Exception:
                pass


def _hash_file(path: str) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def run_agent(
    bootstrap: AgentBootstrap | None = None,
    *,
    config_path: str | None = None,
    agent_id: str | None = None,
    daemon_url: str | None = None,
    token: str | None = None,
    executors: dict[str, Executor] | None = None,
) -> None:
    """Run the agent until interrupted."""
    if bootstrap is None:
        bootstrap = load_agent_bootstrap(config_path)
    if agent_id or daemon_url or token is not None:
        bootstrap = AgentBootstrap(
            agent_id=agent_id or bootstrap.agent_id,
            daemon_url=daemon_url or bootstrap.daemon_url,
            token=token if token is not None else bootstrap.token,
            log_dir=bootstrap.log_dir,
            capabilities=bootstrap.capabilities,
        )
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    client = AgentClient(bootstrap, executors=executors)
    try:
        asyncio.run(client.run_forever())
    finally:
        client.shutdown()
