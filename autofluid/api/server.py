"""FastAPI application: REST + SSE + agent WebSocket + blob store."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, BinaryIO, cast

from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import ValidationError

from autofluid import __version__
from autofluid.core.config import (
    AutoFluidConfig,
    config_base_dir,
    config_schema_fields,
    config_to_dict,
    deep_merge,
    is_valid_token,
    load_config,
    resolve_config_path,
    resolve_path,
    save_config,
    set_value_at_path,
)
from autofluid.orchestrator.blobs import BlobError, BlobStore
from autofluid.orchestrator.orchestrator import Orchestrator, OrchestratorError
from autofluid.store.database import SQLiteStore

logger = logging.getLogger("autofluid.api")


def create_app(orchestrator: Orchestrator) -> FastAPI:
    """Build the FastAPI app bound to an orchestrator instance."""
    stored_orchestrator = orchestrator

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        loop = asyncio.get_running_loop()
        stored_orchestrator.set_loop(loop)
        task = asyncio.create_task(_dispatch_loop(stored_orchestrator))
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    app = FastAPI(title="AutoFluid API", version=__version__, lifespan=lifespan)
    app.state.orchestrator = stored_orchestrator

    @app.exception_handler(KeyError)
    async def _key_error_handler(_request: Request, exc: KeyError) -> Any:
        from fastapi.responses import JSONResponse

        detail = exc.args[0] if exc.args else str(exc)
        return JSONResponse(status_code=404, content={"detail": str(detail)})

    @app.exception_handler(ValueError)
    async def _value_error_handler(_request: Request, exc: ValueError) -> Any:
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(OrchestratorError)
    async def _orchestrator_error_handler(_request: Request, exc: OrchestratorError) -> Any:
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=400, content={"detail": str(exc)})

    async def require_auth(request: Request) -> None:
        if request.url.path == "/api/v1/health":
            return
        auth = request.headers.get("authorization", "")
        token = ""
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
        if not token:
            token = request.query_params.get("token", "").strip()
        if not is_valid_token(stored_orchestrator.config, token):
            raise HTTPException(status_code=401, detail="认证失败")

    @app.get("/api/v1/health")
    async def health() -> dict[str, Any]:
        orch = stored_orchestrator
        return {
            "status": "ok",
            "version": __version__,
            "engine_status": orch.store.get_engine_status(),
        }

    @app.get("/api/v1/state", dependencies=[Depends(require_auth)])
    async def get_state() -> dict[str, Any]:
        return stored_orchestrator.state()

    @app.get("/api/v1/jobs", dependencies=[Depends(require_auth)])
    async def list_jobs(
        run_id: str | None = None,
        status: str | None = None,
        stage: str | None = None,
        config_key: str | None = None,
    ) -> dict[str, Any]:
        jobs = stored_orchestrator.list_jobs(
            run_id=run_id, status=status, stage=stage, config_key=config_key
        )
        return {"jobs": jobs}

    @app.get("/api/v1/jobs/{job_id}", dependencies=[Depends(require_auth)])
    async def get_job(job_id: str) -> dict[str, Any]:
        return stored_orchestrator.get_job_detail(job_id)

    @app.post("/api/v1/pipeline/start", dependencies=[Depends(require_auth)])
    async def pipeline_start() -> dict[str, Any]:
        return stored_orchestrator.start()

    @app.post("/api/v1/pipeline/pause", dependencies=[Depends(require_auth)])
    async def pipeline_pause() -> dict[str, Any]:
        return stored_orchestrator.pause()

    @app.post("/api/v1/pipeline/stop", dependencies=[Depends(require_auth)])
    async def pipeline_stop() -> dict[str, Any]:
        return stored_orchestrator.stop()

    @app.post("/api/v1/jobs/{job_id}/retry", dependencies=[Depends(require_auth)])
    async def retry_job(job_id: str) -> dict[str, Any]:
        return stored_orchestrator.retry_job(job_id)

    @app.post("/api/v1/jobs/{job_id}/cancel", dependencies=[Depends(require_auth)])
    async def cancel_job(job_id: str) -> dict[str, Any]:
        return stored_orchestrator.cancel_job(job_id)

    @app.post("/api/v1/jobs/{job_id}/reset", dependencies=[Depends(require_auth)])
    async def reset_job(job_id: str) -> dict[str, Any]:
        return stored_orchestrator.reset_job(job_id)

    @app.get("/api/v1/config", dependencies=[Depends(require_auth)])
    async def get_config() -> dict[str, Any]:
        orch = stored_orchestrator
        return {"config": config_to_dict(orch.config), "path": orch.config_path}

    @app.put("/api/v1/config", dependencies=[Depends(require_auth)])
    async def put_config(request: Request) -> dict[str, Any]:
        orch = stored_orchestrator
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"请求体不是有效 JSON: {exc}") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="配置更新体必须是 JSON 对象")
        current = config_to_dict(orch.config)
        try:
            if set(body.keys()) == {"path", "value"}:
                updated = deep_merge(current, {})
                set_value_at_path(updated, str(body["path"]), body["value"])
            else:
                updated = deep_merge(current, body)
            new_config = AutoFluidConfig.model_validate(updated)
        except (ValidationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"配置校验失败: {exc}") from exc
        save_config(new_config, orch.config_path)
        orch.apply_config_update(
            new_config, config_dir=config_base_dir(orch.config_path)
        )
        return {"config": config_to_dict(new_config), "updated": True}

    @app.post("/api/v1/config/reload", dependencies=[Depends(require_auth)])
    async def reload_config() -> dict[str, Any]:
        orch = stored_orchestrator
        config = load_config(orch.config_path)
        orch.apply_config_update(
            config, config_dir=config_base_dir(orch.config_path)
        )
        return {"config": config_to_dict(config), "reloaded": True}

    @app.get("/api/v1/config/schema", dependencies=[Depends(require_auth)])
    async def get_config_schema() -> dict[str, Any]:
        orch = stored_orchestrator
        return {
            "fields": config_schema_fields(orch.config),
            "json_schema": AutoFluidConfig.model_json_schema(),
        }

    @app.get("/api/v1/workers", dependencies=[Depends(require_auth)])
    async def list_workers() -> dict[str, Any]:
        return {"workers": stored_orchestrator.list_workers()}

    @app.get("/api/v1/doctor", dependencies=[Depends(require_auth)])
    async def doctor() -> dict[str, Any]:
        return stored_orchestrator.doctor()

    @app.get("/api/v1/logs", dependencies=[Depends(require_auth)])
    async def get_logs(
        since: int = 0,
        job_id: str | None = None,
        limit: int = 500,
    ) -> dict[str, Any]:
        return stored_orchestrator.get_logs(since=since, job_id=job_id, limit=limit)

    @app.get("/api/v1/events", dependencies=[Depends(require_auth)])
    async def get_events(
        request: Request,
        since: int = 0,
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        orch = stored_orchestrator
        cursor = since
        if last_event_id and last_event_id.strip().isdigit():
            cursor = int(last_event_id.strip())
        queue = orch.subscribe()

        async def event_stream() -> AsyncIterator[str]:
            last = cursor
            try:
                backlog = orch.store.get_events(after_id=last, limit=1000)
                for event in backlog:
                    last = max(last, int(event["event_id"]))
                    yield _sse_frame(event)
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    event_id = int(event["event_id"])
                    if event_id <= last:
                        continue
                    last = event_id
                    yield _sse_frame(event)
            finally:
                orch.unsubscribe(queue)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.put("/api/v1/blobs/{sha256}", dependencies=[Depends(require_auth)])
    async def put_blob(sha256: str, request: Request) -> dict[str, Any]:
        orch = stored_orchestrator
        try:
            with tempfile.TemporaryFile() as tmp:
                async for chunk in request.stream():
                    if chunk:
                        tmp.write(chunk)
                tmp.seek(0)
                digest, size = orch.blobs.put_stream(cast(BinaryIO, tmp), sha256)
        except BlobError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"sha256": digest, "size": size}

    @app.get("/api/v1/blobs/{sha256}", dependencies=[Depends(require_auth)])
    async def get_blob(sha256: str) -> FileResponse:
        orch = stored_orchestrator
        try:
            stat = orch.blobs.stat(sha256)
            path = orch.blobs.open_path(sha256)
        except BlobError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if stat is None:
            raise HTTPException(status_code=404, detail="blob 不存在")
        return FileResponse(path, media_type="application/octet-stream", filename=sha256)

    @app.websocket("/agent/v1")
    async def agent_websocket(websocket: WebSocket) -> None:
        await websocket.accept()
        orch = stored_orchestrator
        loop = asyncio.get_running_loop()
        try:
            first_raw = await asyncio.wait_for(websocket.receive_text(), timeout=15.0)
            first = json.loads(first_raw)
        except Exception:
            await _safe_ws_close(websocket, 1008, "register 消息无效")
            return
        if first.get("type") != "register":
            await _safe_ws_close(websocket, 1008, "首条消息必须是 register")
            return
        agent_id = str(first.get("agent_id") or "")
        token = str(first.get("token") or "")
        if not is_valid_token(orch.config, token):
            await _safe_ws_close(websocket, 1008, "认证失败")
            return
        cfg = orch.worker_config(agent_id)
        if cfg is None:
            await _safe_ws_close(websocket, 1008, f"未配置的 worker: {agent_id}")
            return
        outbound: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        def sender(payload: dict[str, Any]) -> bool:
            try:
                loop.call_soon_threadsafe(outbound.put_nowait, payload)
                return True
            except RuntimeError:
                return False

        try:
            ack = orch.register_worker(
                agent_id,
                hostname=str(first.get("hostname") or agent_id),
                version=str(first.get("version") or "unknown"),
                capabilities=list(first.get("capabilities") or []),
                sender=sender,
                active_jobs=list(first.get("active_jobs") or []),
            )
        except OrchestratorError as exc:
            await _safe_ws_close(websocket, 1008, str(exc))
            return
        await websocket.send_json(ack)

        async def send_loop() -> None:
            while True:
                payload = await outbound.get()
                await websocket.send_json(payload)

        async def recv_loop() -> None:
            while True:
                raw = await websocket.receive_text()
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(data, dict):
                    continue
                reply = orch.handle_agent_message(agent_id, data)
                if reply.get("type") in ("pong", "error"):
                    await websocket.send_json(reply)

        tasks = [asyncio.create_task(send_loop()), asyncio.create_task(recv_loop())]
        try:
            _done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            for task in tasks:
                try:
                    await task
                except (asyncio.CancelledError, WebSocketDisconnect):
                    pass
                except Exception:
                    pass
        except WebSocketDisconnect:
            pass
        finally:
            for task in tasks:
                task.cancel()
            orch.unregister_worker(agent_id, reason="ws disconnected")

    return app


async def _safe_ws_close(websocket: WebSocket, code: int, reason: str) -> None:
    try:
        await websocket.send_json({"type": "error", "message": reason})
        await websocket.close(code=code, reason=reason[:120])
    except Exception:
        pass


def _sse_frame(event: dict[str, Any]) -> str:
    payload = json.dumps(event, ensure_ascii=False)
    return f"id: {event['event_id']}\nevent: {event['type']}\ndata: {payload}\n\n"


async def _dispatch_loop(orchestrator: Orchestrator) -> None:
    """Periodically reap expired leases and dispatch eligible jobs."""
    while True:
        try:
            orchestrator.reap_expired_leases()
            if orchestrator.store.get_engine_status() == "running":
                orchestrator.dispatch_tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("调度循环异常")
        await asyncio.sleep(orchestrator.config.daemon.dispatch_interval_seconds)


def build_orchestrator(config_path: str | None = None) -> Orchestrator:
    """Load config and construct the store, blob store and orchestrator."""
    path = resolve_config_path(config_path)
    config = load_config(path)
    base = config_base_dir(path)
    data_dir = resolve_path(config.daemon.data_dir, base)
    os.makedirs(data_dir, exist_ok=True)
    store = SQLiteStore(os.path.join(data_dir, "state.db"))
    blobs = BlobStore(os.path.join(data_dir, "blobs"))
    return Orchestrator(store, blobs, config, config_path=path)


def setup_logging(log_dir: str, level: str = "INFO") -> None:
    """Configure daemon logging to console and rotating file."""
    import logging.handlers

    os.makedirs(log_dir, exist_ok=True)
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    file_handler = logging.handlers.RotatingFileHandler(
        os.path.join(log_dir, "daemon.log"),
        maxBytes=20 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    handlers.append(file_handler)
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


def parse_listen(listen: str) -> tuple[str, int]:
    """Parse `host:port` (defaults 127.0.0.1:8787)."""
    value = listen.strip() or "127.0.0.1:8787"
    if ":" not in value:
        raise ValueError(f"无效监听地址: {listen!r}，应为 host:port")
    host, port_text = value.rsplit(":", 1)
    host = host or "127.0.0.1"
    port = int(port_text)
    if not 0 < port < 65536:
        raise ValueError(f"端口无效: {port}")
    return host, port


def run_server(
    config_path: str | None = None,
    *,
    listen: str | None = None,
) -> None:
    """Run the daemon with uvicorn."""
    import uvicorn

    path = resolve_config_path(config_path)
    config = load_config(path)
    base = config_base_dir(path)
    log_dir = resolve_path(config.daemon.log_dir, base)
    setup_logging(log_dir, config.daemon.log_level)
    orchestrator = build_orchestrator(path)
    host, port = parse_listen(listen or config.daemon.listen)
    app = create_app(orchestrator)
    uvicorn.run(app, host=host, port=port, log_level="warning")
