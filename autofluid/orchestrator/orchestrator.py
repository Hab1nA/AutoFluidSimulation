"""Durable job orchestrator: leases, state machine, dispatch and verification."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from typing import Any

from autofluid.core.config import (
    AutoFluidConfig,
    WorkerConfig,
    config_base_dir,
    resolve_config_path,
)
from autofluid.core.models import JobStatus, is_terminal
from autofluid.core.pipeline import (
    PipelineDefinition,
    PipelineError,
    basename,
    normalize_path,
    parse_pipeline_snapshot,
)
from autofluid.core.table import TableData, TableError, read_table
from autofluid.orchestrator.blobs import BlobStore
from autofluid.store.database import SQLiteStore

logger = logging.getLogger("autofluid.orchestrator")

_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
SendFn = Callable[[dict[str, Any]], bool]


class OrchestratorError(RuntimeError):
    """Base error for orchestrator operations."""


class WorkerNotConfigured(OrchestratorError):
    """Raised when an unknown worker tries to register."""


class ConfigError(OrchestratorError):
    """Raised when configuration or table state prevents an operation."""


class Orchestrator:
    """Single-writer control-plane core (see docs/architecture-redesign.md)."""

    def __init__(
        self,
        store: SQLiteStore,
        blobs: BlobStore,
        config: AutoFluidConfig,
        *,
        config_path: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.blobs = blobs
        self.config = config
        self.config_path = resolve_config_path(config_path) if config_path else resolve_config_path()
        self.config_dir = config_base_dir(self.config_path)
        self._clock = clock
        self._senders: dict[str, SendFn] = {}
        self._worker_checks: dict[str, list[dict[str, Any]]] = {}
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._definition_cache: dict[str, PipelineDefinition] = {}

    # ------------------------------------------------------------------
    # Clock / events / subscriptions
    # ------------------------------------------------------------------

    def _now(self) -> float:
        return self._clock()

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    def emit_event(
        self,
        event_type: str,
        *,
        job_id: str | None = None,
        worker_id: str | None = None,
        from_status: str | None = None,
        to_status: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist an audit event and broadcast it to SSE subscribers."""
        event = self.store.append_event(
            event_type,
            job_id=job_id,
            worker_id=worker_id,
            from_status=from_status,
            to_status=to_status,
            payload=payload,
            now=self._now(),
            max_events=self.config.daemon.max_events,
        )
        for queue in list(self._subscribers):
            try:
                if self._loop is not None and self._loop.is_running():
                    self._loop.call_soon_threadsafe(_safe_put, queue, event)
                else:
                    queue.put_nowait(event)
            except Exception:  # pragma: no cover - defensive subscriber guard
                self._subscribers.discard(queue)
        return event

    # ------------------------------------------------------------------
    # Config / workers
    # ------------------------------------------------------------------

    def worker_config(self, worker_id: str) -> WorkerConfig | None:
        for worker in self.config.workers:
            if worker.id == worker_id:
                return worker
        return None

    def _effective_capabilities(self, cfg: WorkerConfig) -> set[str]:
        if cfg.capabilities:
            return set(cfg.capabilities)
        record = self.store.get_worker(cfg.id)
        if record is None:
            return set()
        return set(record["capabilities"])

    def register_worker(
        self,
        worker_id: str,
        *,
        hostname: str,
        version: str,
        capabilities: list[str],
        sender: SendFn,
        active_jobs: list[str] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Register a connected agent and reconcile its in-flight jobs."""
        timestamp = self._now() if now is None else now
        cfg = self.worker_config(worker_id)
        if cfg is None:
            raise WorkerNotConfigured(f"未配置的 worker: {worker_id}")
        effective_caps = cfg.capabilities or list(capabilities)
        self.store.upsert_worker(
            worker_id,
            hostname=hostname or cfg.hostname or worker_id,
            version=version,
            capabilities=effective_caps,
            connected=True,
            now=timestamp,
        )
        self._senders[worker_id] = sender
        active = set(active_jobs or [])
        for job in self.store.list_running_jobs_for_worker(worker_id):
            if job["job_id"] not in active:
                self._requeue_running(
                    job,
                    reason="worker reconnect without active job",
                    now=timestamp,
                )
        lease_until = timestamp + self.config.daemon.lease_ttl_seconds
        self.store.extend_leases(worker_id, lease_until, now=timestamp)
        self.emit_event(
            "worker.connected",
            worker_id=worker_id,
            payload={
                "hostname": hostname or cfg.hostname or worker_id,
                "version": version,
                "capabilities": effective_caps,
                "active_jobs": sorted(active),
            },
        )
        return {
            "type": "register_ack",
            "worker_id": worker_id,
            "worker": self._worker_payload(cfg),
            "heartbeat_interval_seconds": self.config.daemon.heartbeat_interval_seconds,
            "lease_ttl_seconds": self.config.daemon.lease_ttl_seconds,
        }

    def _worker_payload(self, cfg: WorkerConfig) -> dict[str, Any]:
        return {
            "id": cfg.id,
            "hostname": cfg.hostname or cfg.id,
            "paths": cfg.paths,
            "params": cfg.params,
            "max_jobs": cfg.max_jobs,
            "resources": cfg.resources,
            "capabilities": cfg.capabilities,
        }

    def unregister_worker(self, worker_id: str, *, reason: str = "disconnected") -> None:
        """Handle a dead WS connection: mark offline and requeue leased jobs."""
        self._senders.pop(worker_id, None)
        record = self.store.get_worker(worker_id)
        if record is None:
            return
        now = self._now()
        was_connected = bool(record["connected"])
        self.store.set_worker_connected(worker_id, False, now=now)
        for job in self.store.list_running_jobs_for_worker(worker_id):
            self._requeue_running(job, reason=reason, now=now)
        if was_connected:
            self.emit_event(
                "worker.disconnected",
                worker_id=worker_id,
                payload={"reason": reason},
            )
            self.dispatch_tick(self._now())

    def apply_config_update(self, config: AutoFluidConfig, *, config_dir: str | None = None) -> None:
        """Swap the live config, update persisted locations and notify agents."""
        self.config = config
        if config_dir is not None:
            self.config_dir = config_dir
        for worker in config.workers:
            sender = self._senders.get(worker.id)
            if sender is None:
                continue
            try:
                sender(
                    {
                        "type": "config_update",
                        "worker": self._worker_payload(worker),
                        "heartbeat_interval_seconds": self.config.daemon.heartbeat_interval_seconds,
                        "lease_ttl_seconds": self.config.daemon.lease_ttl_seconds,
                    }
                )
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("向 worker %s 推送配置失败: %s", worker.id, exc)
        self.emit_event(
            "config.reloaded",
            payload={
                "workers": [worker.id for worker in config.workers],
                "stages": [stage.name for stage in config.pipeline.stages],
            },
        )

    # ------------------------------------------------------------------
    # Run lifecycle
    # ------------------------------------------------------------------

    def _definition(self, run: Mapping[str, Any]) -> PipelineDefinition:
        run_id = str(run["run_id"])
        cached = self._definition_cache.get(run_id)
        if cached is not None:
            return cached
        definition = parse_pipeline_snapshot(str(run["pipeline_snapshot"]))
        self._definition_cache[run_id] = definition
        return definition

    def _pipeline_snapshot(self) -> str:
        return json.dumps(
            self.config.pipeline.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
        )

    def _read_table(self) -> TableData:
        if self.config.table is None:
            raise ConfigError("配置缺少 [table] 参数表定义")
        if not self.config.pipeline.stages:
            raise ConfigError("配置缺少 [pipeline] 阶段定义")
        try:
            return read_table(self.config.table, self.config_dir)
        except TableError as exc:
            raise ConfigError(str(exc)) from exc

    def start(self, now: float | None = None) -> dict[str, Any]:
        """Start or resume the current run (creating a new run when inputs changed)."""
        timestamp = self._now() if now is None else now
        definition = PipelineDefinition(self.config.pipeline)
        table = self._read_table()
        snapshot = self._pipeline_snapshot()
        latest = self.store.get_latest_run()
        created = False
        if (
            latest is not None
            and latest["status"] == "active"
            and latest["table_hash"] == table.table_hash
            and latest["pipeline_snapshot"] == snapshot
        ):
            run = latest
        else:
            if latest is not None and latest["status"] == "active":
                self._abandon_run(latest, reason="参数表或流水线定义变化，创建新批次", now=timestamp)
            created_run = self.store.create_run(
                pipeline_id=self.config.pipeline.id,
                pipeline_snapshot=snapshot,
                table_hash=table.table_hash,
                configs=table.configs,
                stage_names=definition.order,
                now=timestamp,
            )
            run = created_run["run"]
            created = True
            self._definition_cache[str(run["run_id"])] = definition
        self.store.set_engine_status("running")
        self.emit_event(
            "pipeline.state_changed",
            payload={
                "engine_status": "running",
                "run_id": run["run_id"],
                "created": created,
            },
        )
        self._reconcile_blocked_jobs(str(run["run_id"]), now=timestamp)
        self.dispatch_tick(timestamp)
        return self.state()

    def pause(self) -> dict[str, Any]:
        """Stop leasing new jobs; running jobs keep their lease."""
        self.store.set_engine_status("paused")
        run = self.store.get_latest_run()
        self.emit_event(
            "pipeline.state_changed",
            payload={
                "engine_status": "paused",
                "run_id": run["run_id"] if run else None,
            },
        )
        return self.state()

    def stop(self, now: float | None = None) -> dict[str, Any]:
        """Cancel every pending/running job in the latest run and go idle."""
        timestamp = self._now() if now is None else now
        self.store.set_engine_status("idle")
        run = self.store.get_latest_run()
        if run is not None:
            for job in self.store.get_jobs(run_id=str(run["run_id"])):
                if job["status"] in (JobStatus.PENDING.value, JobStatus.RUNNING.value):
                    self._cancel_single(job, reason="pipeline stopped", now=timestamp)
            self._check_run_completion(str(run["run_id"]), now=timestamp)
        self.emit_event(
            "pipeline.state_changed",
            payload={
                "engine_status": "idle",
                "run_id": run["run_id"] if run else None,
            },
        )
        return self.state()

    def _abandon_run(self, run: Mapping[str, Any], *, reason: str, now: float) -> None:
        run_id = str(run["run_id"])
        for job in self.store.get_jobs(run_id=run_id):
            if job["status"] in (JobStatus.PENDING.value, JobStatus.RUNNING.value):
                self._cancel_single(job, reason=reason, now=now)
        self.store.update_run_status(run_id, "cancelled")

    def _reconcile_blocked_jobs(self, run_id: str, *, now: float) -> None:
        """Cancel pending jobs whose upstream dependency already failed/cancelled."""
        run = self.store.get_run(run_id)
        if run is None:
            return
        definition = self._definition(run)
        jobs = self.store.get_jobs(run_id=run_id)
        by_key = {(job["config_key"], job["stage"]): job for job in jobs}
        changed = True
        while changed:
            changed = False
            for job in list(jobs):
                if job["status"] != JobStatus.PENDING.value:
                    continue
                blocked = False
                for dep in definition.dependencies(job["stage"]):
                    dep_job = by_key.get((job["config_key"], dep))
                    if dep_job is None or dep_job["status"] in (
                        JobStatus.FAILED.value,
                        JobStatus.CANCELLED.value,
                    ):
                        blocked = True
                        break
                if blocked:
                    self._cancel_with_downstream(
                        job, reason="上游依赖失败或取消", now=now
                    )
                    for item in self.store.get_jobs(run_id=run_id):
                        by_key[(item["config_key"], item["stage"])] = item
                    changed = True

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------

    def dispatch_tick(self, now: float | None = None) -> int:
        """Lease eligible pending jobs to connected workers. Returns dispatch count."""
        timestamp = self._now() if now is None else now
        if self.store.get_engine_status() != "running":
            return 0
        run = self.store.get_latest_run()
        if run is None:
            return 0
        definition = self._definition(run)
        configs = self.store.get_configs(str(run["run_id"]))
        config_keys = [str(item["config_key"]) for item in configs]
        params_by_key = {str(item["config_key"]): item["params"] for item in configs}
        jobs = self.store.get_jobs(run_id=str(run["run_id"]))
        by_key = {(job["config_key"], job["stage"]): job for job in jobs}
        dispatched = 0

        for stage_name in definition.order:
            stage = definition.stages.get(stage_name)
            if stage is None:
                continue
            for config_key in config_keys:
                current = by_key.get((config_key, stage_name))
                if current is None or current["status"] != JobStatus.PENDING.value:
                    continue
                if float(current.get("available_at") or 0) > timestamp:
                    continue
                if not self._dependencies_satisfied(
                    definition, stage_name, config_key, by_key
                ):
                    continue
                worker = self._pick_worker(stage, timestamp)
                if worker is None:
                    continue
                result = self._dispatch_job(
                    run=run,
                    definition=definition,
                    stage=stage,
                    job=current,
                    config_params=params_by_key.get(config_key, {}),
                    worker=worker,
                    now=timestamp,
                )
                if result is not None:
                    by_key[(config_key, stage_name)] = result
                    dispatched += 1

        return dispatched

    def _dependencies_satisfied(
        self,
        definition: PipelineDefinition,
        stage_name: str,
        config_key: str,
        by_key: Mapping[tuple[str, str], dict[str, Any]],
    ) -> bool:
        for dep in definition.dependencies(stage_name):
            dep_job = by_key.get((config_key, dep))
            if dep_job is None or dep_job["status"] != JobStatus.SUCCEEDED.value:
                return False
        stage = definition.stages[stage_name]
        if stage.batch_barrier:
            barrier_jobs = [
                job
                for (cfg, stage_key), job in by_key.items()
                if stage_key == stage.batch_barrier
            ]
            if not barrier_jobs:
                return False
            if any(not is_terminal(job["status"]) for job in barrier_jobs):
                return False
        return True

    def _pick_worker(self, stage: Any, now: float) -> WorkerConfig | None:
        required = set(stage.capabilities)
        for cfg in sorted(self.config.workers, key=lambda item: item.id):
            if cfg.id not in self._senders:
                continue
            capabilities = self._effective_capabilities(cfg)
            if not required.issubset(capabilities):
                continue
            if self.store.count_running_for_worker(cfg.id) >= cfg.max_jobs:
                continue
            resources_ok = all(
                int(cfg.resources.get(key, 0)) >= int(need)
                for key, need in stage.resources.items()
            )
            if not resources_ok:
                continue
            return cfg
        return None

    def _dispatch_job(
        self,
        *,
        run: Mapping[str, Any],
        definition: PipelineDefinition,
        stage: Any,
        job: Mapping[str, Any],
        config_params: dict[str, Any],
        worker: WorkerConfig,
        now: float,
    ) -> dict[str, Any] | None:
        run_id = str(run["run_id"])
        job_id = str(job["job_id"])
        config_key = str(job["config_key"])
        try:
            expected_outputs = definition.render_outputs(stage, config_key, worker.paths)
        except PipelineError as exc:
            return self._fail_pending_job(
                job_id, worker.id, f"输出模板错误: {exc}", now
            )
        try:
            inputs = self._resolve_inputs(
                definition, stage, config_key, worker, run_id
            )
        except PipelineError as exc:
            return self._fail_pending_job(
                job_id, worker.id, f"输入解析错误: {exc}", now
            )
        lease_until = now + self.config.daemon.lease_ttl_seconds
        leased = self.store.lease_job(
            job_id,
            worker_id=worker.id,
            lease_expires_at=lease_until,
            expected_outputs=expected_outputs,
            now=now,
        )
        self.emit_event(
            "job.state_changed",
            job_id=job_id,
            worker_id=worker.id,
            from_status=JobStatus.PENDING.value,
            to_status=JobStatus.RUNNING.value,
            payload={
                "attempt_no": leased["attempt_no"],
                "generation": leased["generation"],
                "stage": stage.name,
                "config_key": config_key,
            },
        )
        message = {
            "type": "assign",
            "job_id": job_id,
            "attempt_no": leased["attempt_no"],
            "generation": leased["generation"],
            "run_id": run_id,
            "config_key": config_key,
            "config_params": config_params,
            "stage": {
                "name": stage.name,
                "executor": stage.executor,
                "params": stage.params,
                "blob_outputs": list(stage.blob_outputs),
            },
            "inputs": inputs,
            "expected_outputs": expected_outputs,
            "output_templates": dict(stage.outputs),
            "blob_outputs": list(stage.blob_outputs),
            "timeout_seconds": stage.timeout_seconds,
        }
        if not self._send(worker.id, message):
            self.unregister_worker(worker.id, reason="assign send failed")
            return None
        return leased

    def _resolve_inputs(
        self,
        definition: PipelineDefinition,
        stage: Any,
        config_key: str,
        worker: WorkerConfig,
        run_id: str,
    ) -> list[dict[str, Any]]:
        resolved: list[dict[str, Any]] = []
        for kind, template in stage.inputs.items():
            artifact = self.store.find_artifact(run_id, config_key, kind)
            if artifact is None:
                raise PipelineError(
                    f"stage {stage.name} 缺少输入产物 kind={kind}（上游尚未成功）"
                )
            name = str(artifact.get("name") or basename(str(artifact["location"])))
            target = definition.render_input_target(
                template,
                config_key=config_key,
                paths=worker.paths,
                artifact_name=name,
            )
            location = str(artifact["location"])
            if location.startswith("blob://"):
                resolved.append(
                    {
                        "kind": kind,
                        "source": location,
                        "sha256": artifact["sha256"],
                        "target": target,
                        "name": name,
                    }
                )
            elif location.startswith("agent://"):
                src_worker, _src_path = _split_agent_location(location)
                if src_worker == worker.id:
                    continue
                raise PipelineError(
                    f"输入产物 {kind} 位于 worker {src_worker}，跨 worker 输入必须使用 blob 存储"
                )
            else:
                raise PipelineError(f"未知产物位置: {location}")
        return resolved

    def _send(self, worker_id: str, message: dict[str, Any]) -> bool:
        sender = self._senders.get(worker_id)
        if sender is None:
            return False
        try:
            return bool(sender(message))
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("向 worker %s 发送消息失败: %s", worker_id, exc)
            return False

    # ------------------------------------------------------------------
    # Agent messages
    # ------------------------------------------------------------------

    def handle_agent_message(self, worker_id: str, message: Mapping[str, Any]) -> dict[str, Any]:
        """Process one decoded agent message; returns an optional reply."""
        if worker_id not in self._senders:
            return {"type": "error", "message": f"worker {worker_id} 未连接"}
        msg_type = str(message.get("type") or "")
        now = self._now()
        self.store.touch_worker(worker_id, now=now)
        if msg_type == "ping":
            return {"type": "pong", "ts": now}
        if msg_type == "heartbeat":
            self.store.extend_leases(
                worker_id,
                now + self.config.daemon.lease_ttl_seconds,
                now=now,
            )
            return {"type": "heartbeat_ack", "ts": now}
        if msg_type == "started":
            job = self._validate_agent_job(worker_id, message)
            if job is not None:
                self.emit_event(
                    "job.started",
                    job_id=str(job["job_id"]),
                    worker_id=worker_id,
                    payload={"attempt_no": job["attempt_no"]},
                )
            return {"type": "ack"}
        if msg_type == "progress":
            job = self._validate_agent_job(worker_id, message)
            if job is not None:
                self.emit_event(
                    "job.progress",
                    job_id=str(job["job_id"]),
                    worker_id=worker_id,
                    payload={
                        "attempt_no": job["attempt_no"],
                        "fraction": message.get("fraction"),
                        "text": str(message.get("text") or ""),
                    },
                )
            return {"type": "ack"}
        if msg_type == "log":
            job = self._validate_agent_job(worker_id, message)
            if job is not None:
                self.emit_event(
                    "job.log",
                    job_id=str(job["job_id"]),
                    worker_id=worker_id,
                    payload={
                        "attempt_no": job["attempt_no"],
                        "stream": str(message.get("stream") or "stdout"),
                        "chunk": str(message.get("chunk") or ""),
                    },
                )
            return {"type": "ack"}
        if msg_type == "checks":
            raw_checks = message.get("checks")
            checks: list[dict[str, Any]] = []
            if isinstance(raw_checks, list):
                for item in raw_checks:
                    if not isinstance(item, dict):
                        continue
                    checks.append(
                        {
                            "name": str(item.get("name") or ""),
                            "ok": bool(item.get("ok")),
                            "detail": str(item.get("detail") or ""),
                        }
                    )
            self._worker_checks[worker_id] = checks
            self.emit_event(
                "worker.checks",
                worker_id=worker_id,
                payload={"checks": checks},
            )
            return {"type": "ack"}
        if msg_type == "result":
            self._handle_result(worker_id, message, now=now)
            return {"type": "ack"}
        self.emit_event(
            "worker.message_unknown",
            worker_id=worker_id,
            payload={"type": msg_type},
        )
        return {"type": "error", "message": f"未知消息类型: {msg_type}"}

    def _validate_agent_job(
        self, worker_id: str, message: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        job_id = str(message.get("job_id") or "")
        job = self.store.get_job(job_id)
        if job is None:
            return None
        if job["status"] != JobStatus.RUNNING.value:
            return None
        if job["lease_owner"] != worker_id:
            return None
        attempt_no = _as_int(message.get("attempt_no"), -1)
        generation = _as_int(message.get("generation"), int(job["generation"]))
        if attempt_no != int(job["attempt_no"]) or generation != int(job["generation"]):
            return None
        return job

    def _handle_result(
        self, worker_id: str, message: Mapping[str, Any], *, now: float
    ) -> None:
        job_id = str(message.get("job_id") or "")
        job = self.store.get_job(job_id)
        if job is None:
            self.emit_event(
                "job.result_rejected",
                worker_id=worker_id,
                payload={"job_id": job_id, "reason": "unknown job"},
            )
            return
        if (
            job["status"] != JobStatus.RUNNING.value
            or job["lease_owner"] != worker_id
            or _as_int(message.get("attempt_no"), -1) != int(job["attempt_no"])
            or _as_int(message.get("generation"), -1) != int(job["generation"])
        ):
            self.emit_event(
                "job.result_rejected",
                job_id=job_id,
                worker_id=worker_id,
                payload={
                    "reason": "stale attempt/generation or lease mismatch",
                    "message_attempt": message.get("attempt_no"),
                    "message_generation": message.get("generation"),
                    "job_status": job["status"],
                    "job_attempt": job["attempt_no"],
                    "job_generation": job["generation"],
                },
            )
            return

        run = self.store.get_run(str(job["run_id"]))
        if run is None:
            return
        definition = self._definition(run)
        stage = definition.stages.get(str(job["stage"]))
        status = str(message.get("status") or "")
        error = str(message.get("error") or "")
        exit_code = message.get("exit_code")
        if not isinstance(exit_code, int) or isinstance(exit_code, bool):
            exit_code = None

        if status == "succeeded":
            if stage is None:
                self._fail_leased_job(
                    job, worker_id, "stage 定义缺失", now=now
                )
                return
            kwargs = _message_kwargs(worker_id, job["attempt_no"], job["generation"])
            artifacts = message.get("artifacts") or []
            attempt = self.store.get_open_attempt(job_id)
            expected = attempt["expected_json"] if attempt else {}
            ok, verify_error, normalized = self._verify_artifacts(
                worker_id=worker_id,
                stage=stage,
                expected_outputs=expected,
                artifacts=artifacts,
            )
            if not ok:
                self._fail_leased_job(
                    job, worker_id, f"产物校验失败: {verify_error}", now=now
                )
                return
            for artifact in normalized:
                self.store.add_artifact(
                    job_id,
                    int(job["attempt_no"]),
                    kind=artifact["kind"],
                    name=artifact["name"],
                    location=artifact["location"],
                    size=artifact["size"],
                    sha256=artifact["sha256"],
                    now=now,
                )
            result_json = json.dumps(
                {"result": message.get("result") or {}, **kwargs},
                ensure_ascii=False,
            )
            self.store.finish_open_attempt(
                job_id,
                exit_code=exit_code if exit_code is not None else 0,
                error="",
                result_json=result_json,
                now=now,
            )
            updated = self.store.transition(
                job_id,
                JobStatus.SUCCEEDED.value,
                error="",
                result_json=result_json,
                now=now,
            )
            self._emit_state(updated, JobStatus.RUNNING.value, worker_id=worker_id)
            self._after_terminal(updated, now=now)
            return

        if status == "failed":
            self.store.finish_open_attempt(
                job_id,
                exit_code=exit_code,
                error=error,
                result_json=json.dumps(
                    {"error": error, "exit_code": exit_code}, ensure_ascii=False
                ),
                now=now,
            )
            retryable = bool(
                stage is not None
                and stage.retryable
                and int(job["attempt_no"]) < int(stage.max_attempts)
            )
            if retryable and stage is not None:
                updated = self.store.transition(
                    job_id,
                    JobStatus.PENDING.value,
                    error=error,
                    now=now,
                )
                self._emit_state(updated, JobStatus.RUNNING.value, worker_id=worker_id)
                backoff = _backoff_seconds(stage.backoff_seconds, int(job["attempt_no"]))
                self.store.set_job_available(job_id, now + backoff, now=now)
                self.emit_event(
                    "job.retry_scheduled",
                    job_id=job_id,
                    worker_id=worker_id,
                    payload={
                        "attempt_no": job["attempt_no"],
                        "backoff_seconds": backoff,
                        "error": error,
                    },
                )
            else:
                updated = self.store.transition(
                    job_id,
                    JobStatus.FAILED.value,
                    error=error,
                    now=now,
                )
                self._emit_state(updated, JobStatus.RUNNING.value, worker_id=worker_id)
                self._after_terminal(updated, now=now)
            return

        if status == "cancelled":
            self.store.finish_open_attempt(
                job_id,
                exit_code=exit_code,
                error=error or "cancelled",
                result_json=json.dumps({"cancelled": True}, ensure_ascii=False),
                now=now,
            )
            updated = self.store.transition(
                job_id,
                JobStatus.CANCELLED.value,
                error=error or "cancelled",
                now=now,
            )
            self._emit_state(updated, JobStatus.RUNNING.value, worker_id=worker_id)
            self._after_terminal(updated, now=now)
            return

        self.emit_event(
            "job.result_rejected",
            job_id=job_id,
            worker_id=worker_id,
            payload={"reason": f"未知 result status: {status!r}"},
        )

    def _verify_artifacts(
        self,
        *,
        worker_id: str,
        stage: Any,
        expected_outputs: Mapping[str, str],
        artifacts: Any,
    ) -> tuple[bool, str, list[dict[str, Any]]]:
        if not isinstance(artifacts, list):
            return False, "artifacts 必须是列表", []
        reported: dict[str, dict[str, Any]] = {}
        for item in artifacts:
            if not isinstance(item, dict):
                return False, "artifact 条目必须是对象", []
            kind = str(item.get("kind") or "")
            if not kind:
                return False, "artifact 缺少 kind", []
            reported.setdefault(kind, item)
        normalized: list[dict[str, Any]] = []
        expected_kinds = set(expected_outputs.keys())
        for kind, expected_path in expected_outputs.items():
            item = reported.get(kind)
            if item is None:
                return False, f"缺少期望产物 kind={kind} ({expected_path})", []
            size = item.get("size")
            sha = str(item.get("sha256") or "").lower()
            location = str(item.get("location") or "")
            if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
                return False, f"artifact {kind} 大小无效: {size!r}", []
            if not _SHA_RE.match(sha):
                return False, f"artifact {kind} sha256 无效: {sha!r}", []
            if kind in stage.blob_outputs:
                if location != f"blob://{sha}":
                    return False, f"artifact {kind} 必须上传为 blob://{sha}", []
                stat = self.blobs.stat(sha)
                if stat is None:
                    return False, f"artifact {kind} 的 blob 不存在: {sha}", []
                if int(stat["size"]) != size:
                    return False, f"artifact {kind} blob 大小不匹配", []
            else:
                if not location.startswith("agent://"):
                    return False, f"artifact {kind} location 无效: {location!r}", []
                src_worker, src_path = _split_agent_location(location)
                if src_worker != worker_id:
                    return False, f"artifact {kind} 属于其他 worker: {src_worker}", []
                if normalize_path(src_path) != normalize_path(expected_path):
                    return False, (
                        f"artifact {kind} 路径不匹配: got={src_path} expected={expected_path}"
                    ), []
            name = str(item.get("name") or basename(expected_path))
            normalized.append(
                {
                    "kind": kind,
                    "name": name,
                    "location": location,
                    "size": size,
                    "sha256": sha,
                }
            )
        extra = set(reported) - expected_kinds
        if extra:
            return False, f"上报了未声明的产物: {sorted(extra)}", []
        return True, "", normalized

    def _emit_state(
        self,
        job: Mapping[str, Any],
        from_status: str,
        *,
        worker_id: str | None = None,
    ) -> None:
        self.emit_event(
            "job.state_changed",
            job_id=str(job["job_id"]),
            worker_id=worker_id,
            from_status=from_status,
            to_status=str(job["status"]),
            payload={
                "attempt_no": job["attempt_no"],
                "generation": job["generation"],
                "stage": job["stage"],
                "config_key": job["config_key"],
                "error": job["error"],
            },
        )

    def _after_terminal(self, job: Mapping[str, Any], *, now: float) -> None:
        run_id = str(job["run_id"])
        if job["status"] in (JobStatus.FAILED.value, JobStatus.CANCELLED.value):
            self._cancel_downstream_of(job, reason=f"上游 {job['stage']} {job['status']}", now=now)
        if not self._check_run_completion(run_id, now=now):
            if self.store.get_engine_status() == "running":
                self.dispatch_tick(now)

    def _check_run_completion(self, run_id: str, *, now: float) -> bool:
        jobs = self.store.get_jobs(run_id=run_id)
        if not jobs or any(not is_terminal(job["status"]) for job in jobs):
            return False
        run = self.store.get_run(run_id)
        if run is None:
            return False
        if run["status"] == "active":
            statuses = {job["status"] for job in jobs}
            if statuses == {JobStatus.SUCCEEDED.value}:
                final = "completed"
            elif JobStatus.FAILED.value in statuses:
                final = "failed"
            else:
                final = "cancelled"
            self.store.update_run_status(run_id, final)
            self.store.set_engine_status("idle")
            self.emit_event(
                "run.completed",
                payload={
                    "run_id": run_id,
                    "status": final,
                    "counts": self.store.status_counts(run_id),
                },
            )
            self.emit_event(
                "pipeline.state_changed",
                payload={"engine_status": "idle", "run_id": run_id},
            )
        return True

    # ------------------------------------------------------------------
    # Failure / cancel / retry / reset
    # ------------------------------------------------------------------

    def _fail_pending_job(
        self, job_id: str, worker_id: str, error: str, now: float
    ) -> dict[str, Any] | None:
        """Lease a pending job only to immediately fail it (config/template errors)."""
        job = self.store.get_job(job_id)
        if job is None or job["status"] != JobStatus.PENDING.value:
            return None
        leased = self.store.lease_job(
            job_id,
            worker_id=worker_id,
            lease_expires_at=now + self.config.daemon.lease_ttl_seconds,
            expected_outputs={},
            now=now,
        )
        self._emit_state(leased, JobStatus.PENDING.value, worker_id=worker_id)
        self._fail_leased_job(leased, worker_id, error, now=now)
        return self.store.get_job(job_id)

    def _fail_leased_job(
        self, job: Mapping[str, Any], worker_id: str, error: str, now: float
    ) -> None:
        job_id = str(job["job_id"])
        self.store.finish_open_attempt(
            job_id,
            exit_code=None,
            error=error,
            result_json=json.dumps({"error": error}, ensure_ascii=False),
            now=now,
        )
        updated = self.store.transition(
            job_id,
            JobStatus.FAILED.value,
            error=error,
            now=now,
        )
        self._emit_state(updated, JobStatus.RUNNING.value, worker_id=worker_id)
        self._after_terminal(updated, now=now)

    def _requeue_running(
        self, job: Mapping[str, Any], *, reason: str, now: float
    ) -> None:
        job_id = str(job["job_id"])
        self.store.finish_open_attempt(
            job_id,
            exit_code=None,
            error=reason,
            result_json=json.dumps({"requeued": reason}, ensure_ascii=False),
            now=now,
        )
        updated = self.store.transition(
            job_id,
            JobStatus.PENDING.value,
            error=reason,
            now=now,
        )
        self.emit_event(
            "job.state_changed",
            job_id=job_id,
            worker_id=str(job.get("lease_owner") or "") or None,
            from_status=JobStatus.RUNNING.value,
            to_status=updated["status"],
            payload={
                "attempt_no": updated["attempt_no"],
                "generation": updated["generation"],
                "stage": updated["stage"],
                "config_key": updated["config_key"],
                "reason": reason,
            },
        )

    def reap_expired_leases(self, now: float | None = None) -> int:
        """Move jobs with expired leases back to pending."""
        timestamp = self._now() if now is None else now
        expired = self.store.list_expired_leases(timestamp)
        for job in expired:
            self._requeue_running(job, reason="lease expired", now=timestamp)
        return len(expired)

    def _cancel_single(
        self, job: Mapping[str, Any], *, reason: str, now: float
    ) -> dict[str, Any] | None:
        job_id = str(job["job_id"])
        if is_terminal(job["status"]):
            return None
        if job["status"] == JobStatus.RUNNING.value:
            owner = job.get("lease_owner")
            if owner:
                self._send(
                    str(owner),
                    {"type": "cancel", "job_id": job_id, "reason": reason},
                )
            self.store.finish_open_attempt(
                job_id,
                exit_code=None,
                error=reason,
                result_json=json.dumps({"cancelled": reason}, ensure_ascii=False),
                now=now,
            )
            updated = self.store.transition(
                job_id,
                JobStatus.CANCELLED.value,
                error=reason,
                now=now,
            )
            self._emit_state(updated, JobStatus.RUNNING.value, worker_id=owner)
        else:
            updated = self.store.transition(
                job_id,
                JobStatus.CANCELLED.value,
                error=reason,
                now=now,
            )
            self._emit_state(updated, JobStatus.PENDING.value, worker_id=None)
        return updated

    def _cancel_with_downstream(
        self, job: Mapping[str, Any], *, reason: str, now: float
    ) -> None:
        run = self.store.get_run(str(job["run_id"]))
        if run is None:
            return
        definition = self._definition(run)
        queue: list[dict[str, Any]] = [dict(job)]
        while queue:
            current = queue.pop(0)
            cancelled = self._cancel_single(current, reason=reason, now=now)
            if cancelled is None:
                continue
            for stage_name in definition.downstream(str(current["stage"])):
                target = self.store.get_job_by_key(
                    str(current["run_id"]), str(current["config_key"]), stage_name
                )
                if target is not None and target["status"] in (
                    JobStatus.PENDING.value,
                    JobStatus.RUNNING.value,
                ):
                    queue.append(target)

    def _cancel_downstream_of(
        self, job: Mapping[str, Any], *, reason: str, now: float
    ) -> None:
        run = self.store.get_run(str(job["run_id"]))
        if run is None:
            return
        definition = self._definition(run)
        for stage_name in definition.downstream(str(job["stage"])):
            target = self.store.get_job_by_key(
                str(job["run_id"]), str(job["config_key"]), stage_name
            )
            if target is not None and target["status"] in (
                JobStatus.PENDING.value,
                JobStatus.RUNNING.value,
            ):
                self._cancel_with_downstream(target, reason=reason, now=now)

    def cancel_job(self, job_id: str, now: float | None = None) -> dict[str, Any]:
        timestamp = self._now() if now is None else now
        job = self.store.get_job(job_id)
        if job is None:
            raise KeyError(f"未知任务: {job_id}")
        if job["status"] in (
            JobStatus.PENDING.value,
            JobStatus.RUNNING.value,
        ):
            self._cancel_with_downstream(job, reason="cancelled by user", now=timestamp)
        self._check_run_completion(str(job["run_id"]), now=timestamp)
        return self.get_job_detail(job_id)

    def retry_job(self, job_id: str, now: float | None = None) -> dict[str, Any]:
        timestamp = self._now() if now is None else now
        job = self.store.get_job(job_id)
        if job is None:
            raise KeyError(f"未知任务: {job_id}")
        if job["status"] not in (JobStatus.FAILED.value, JobStatus.CANCELLED.value):
            raise ValueError(
                f"仅 failed/cancelled 任务可 retry，当前状态: {job['status']}"
            )
        run = self.store.get_run(str(job["run_id"]))
        if run is None:
            raise KeyError(f"未知批次: {job['run_id']}")
        definition = self._definition(run)
        targets = [job]
        for stage_name in definition.downstream(str(job["stage"])):
            downstream = self.store.get_job_by_key(
                str(job["run_id"]), str(job["config_key"]), stage_name
            )
            if downstream is not None and downstream["status"] in (
                JobStatus.FAILED.value,
                JobStatus.CANCELLED.value,
            ):
                targets.append(downstream)
        for target in targets:
            updated = self.store.transition(
                str(target["job_id"]),
                JobStatus.PENDING.value,
                error="",
                now=timestamp,
            )
            self.store.set_job_available(str(target["job_id"]), 0.0, now=timestamp)
            self._emit_state(
                updated, str(target["status"]), worker_id=None
            )
        if self.store.get_engine_status() == "running":
            self.dispatch_tick(timestamp)
        return self.get_job_detail(job_id)

    def reset_job(self, job_id: str, now: float | None = None) -> dict[str, Any]:
        """Reset a job (and downstream config jobs), bumping generation."""
        timestamp = self._now() if now is None else now
        job = self.store.get_job(job_id)
        if job is None:
            raise KeyError(f"未知任务: {job_id}")
        run = self.store.get_run(str(job["run_id"]))
        if run is None:
            raise KeyError(f"未知批次: {job['run_id']}")
        definition = self._definition(run)
        targets = [job]
        for stage_name in definition.downstream(str(job["stage"])):
            downstream = self.store.get_job_by_key(
                str(job["run_id"]), str(job["config_key"]), stage_name
            )
            if downstream is not None:
                targets.append(downstream)
        for target in targets:
            current = self.store.get_job(str(target["job_id"]))
            assert current is not None
            if current["status"] == JobStatus.RUNNING.value:
                owner = current.get("lease_owner")
                if owner:
                    self._send(
                        str(owner),
                        {
                            "type": "cancel",
                            "job_id": current["job_id"],
                            "reason": "reset",
                        },
                    )
                self.store.finish_open_attempt(
                    str(current["job_id"]),
                    exit_code=None,
                    error="reset",
                    result_json=json.dumps({"cancelled": "reset"}),
                    now=timestamp,
                )
                cancelled = self.store.transition(
                    str(current["job_id"]),
                    JobStatus.CANCELLED.value,
                    error="reset",
                    now=timestamp,
                )
                self._emit_state(cancelled, JobStatus.RUNNING.value, worker_id=owner)
                current = cancelled
            if current["status"] != JobStatus.PENDING.value:
                before = current["status"]
                current = self.store.transition(
                    str(current["job_id"]),
                    JobStatus.PENDING.value,
                    error="",
                    now=timestamp,
                )
                self._emit_state(current, before, worker_id=None)
            self.store.bump_generation(str(current["job_id"]), now=timestamp)
            self.store.set_job_available(str(current["job_id"]), 0.0, now=timestamp)
        if self.store.get_engine_status() == "running":
            self.dispatch_tick(timestamp)
        return self.get_job_detail(job_id)

    # ------------------------------------------------------------------
    # Read models
    # ------------------------------------------------------------------

    def state(self) -> dict[str, Any]:
        run = self.store.get_latest_run()
        run_info: dict[str, Any] | None = None
        if run is not None:
            run_info = {
                "run_id": run["run_id"],
                "pipeline_id": run["pipeline_id"],
                "status": run["status"],
                "created_at": run["created_at"],
                "table_hash": run["table_hash"],
                "config_count": self.store.count_configs(str(run["run_id"])),
                "counts": self.store.status_counts(str(run["run_id"])),
            }
        workers = self.store.list_workers()
        online = [
            worker
            for worker in workers
            if worker["worker_id"] in self._senders and worker["connected"]
        ]
        return {
            "engine_status": self.store.get_engine_status(),
            "run": run_info,
            "workers": {"online": len(online), "total": len(workers)},
            "last_event_id": self.store.max_event_id(),
        }

    def list_jobs(
        self,
        *,
        run_id: str | None = None,
        status: str | None = None,
        stage: str | None = None,
        config_key: str | None = None,
    ) -> list[dict[str, Any]]:
        if run_id is None:
            run = self.store.get_latest_run()
            if run is None:
                return []
            run_id = str(run["run_id"])
        jobs = self.store.get_jobs(
            run_id=run_id, status=status, stage=stage, config_key=config_key
        )
        return [_job_view(job) for job in jobs]

    def get_job_detail(self, job_id: str) -> dict[str, Any]:
        job = self.store.get_job(job_id)
        if job is None:
            raise KeyError(f"未知任务: {job_id}")
        detail = _job_view(job)
        detail["attempts"] = self.store.get_attempts(job_id)
        detail["artifacts"] = self.store.get_artifacts(job_id)
        return detail

    def list_workers(self) -> list[dict[str, Any]]:
        runtime = {row["worker_id"]: row for row in self.store.list_workers()}
        result: list[dict[str, Any]] = []
        for cfg in self.config.workers:
            record = runtime.get(cfg.id, {})
            result.append(
                {
                    "worker_id": cfg.id,
                    "hostname": cfg.hostname or cfg.id,
                    "capabilities": cfg.capabilities or record.get("capabilities", []),
                    "version": record.get("version", ""),
                    "connected": cfg.id in self._senders,
                    "last_seen_at": record.get("last_seen_at"),
                    "max_jobs": cfg.max_jobs,
                    "resources": cfg.resources,
                    "paths": cfg.paths,
                }
            )
        return result

    def get_logs(
        self,
        *,
        since: int = 0,
        job_id: str | None = None,
        limit: int = 500,
    ) -> dict[str, Any]:
        events = self.store.get_events(
            after_id=since, types=("job.log",), job_id=job_id, limit=limit
        )
        entries = []
        for event in events:
            payload = event.get("payload") or {}
            entries.append(
                {
                    "id": event["event_id"],
                    "ts": event["ts"],
                    "job_id": event["job_id"],
                    "worker_id": event["worker_id"],
                    "stream": payload.get("stream", "stdout"),
                    "text": payload.get("chunk", ""),
                }
            )
        last_id = entries[-1]["id"] if entries else since
        return {"entries": entries, "last_id": last_id}

    def doctor(self) -> dict[str, Any]:
        """Run non-destructive health checks for config, table and workers."""
        checks: list[dict[str, Any]] = []

        def add(name: str, ok: bool, detail: str = "") -> None:
            checks.append({"name": name, "ok": ok, "detail": detail})

        try:
            table = self._read_table()
            add("table", True, f"{len(table.configs)} 个构型")
        except Exception as exc:
            add("table", False, str(exc))
        try:
            PipelineDefinition(self.config.pipeline)
            add("pipeline", True, f"{len(self.config.pipeline.stages)} 个阶段")
        except Exception as exc:
            add("pipeline", False, str(exc))
        workers = self.list_workers()
        connected = [worker["worker_id"] for worker in workers if worker["connected"]]
        add(
            "workers",
            bool(connected),
            f"online={connected} configured={[w['worker_id'] for w in workers]}",
        )
        for worker in workers:
            worker_id = str(worker["worker_id"])
            reported = self._worker_checks.get(worker_id)
            if not reported:
                add(f"worker.{worker_id}.checks", True, "尚未上报本机检查")
                continue
            for item in reported:
                add(
                    f"worker.{worker_id}.{item.get('name', '?')}",
                    bool(item.get("ok")),
                    str(item.get("detail") or ""),
                )
        data_dir = self.config.daemon.data_dir
        add("data_dir", bool(data_dir), data_dir)
        return {"ok": all(check["ok"] for check in checks), "checks": checks}

    def list_blobs(self) -> list[str]:  # pragma: no cover - debugging helper
        return []


def _as_int(value: Any, default: int = -1) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_put(queue: asyncio.Queue[dict[str, Any]], event: dict[str, Any]) -> None:
    try:
        queue.put_nowait(event)
    except asyncio.QueueFull:  # pragma: no cover - unbounded queues
        pass


def _job_view(job: dict[str, Any]) -> dict[str, Any]:
    view = dict(job)
    try:
        view["result_json"] = json.loads(view.get("result_json") or "{}")
    except json.JSONDecodeError:
        view["result_json"] = {}
    return view


def _split_agent_location(location: str) -> tuple[str, str]:
    rest = location[len("agent://") :]
    if "/" not in rest:
        raise PipelineError(f"无效的 agent 产物位置: {location}")
    worker_id, path = rest.split("/", 1)
    return worker_id, path


def _backoff_seconds(backoffs: list[float], attempt_no: int) -> float:
    if not backoffs:
        return 0.0
    index = min(max(attempt_no - 1, 0), len(backoffs) - 1)
    return float(backoffs[index])


def _message_kwargs(worker_id: str, attempt_no: int, generation: int) -> dict[str, Any]:
    return {
        "worker_id": worker_id,
        "attempt_no": attempt_no,
        "generation": generation,
    }


def make_blob_store(config: AutoFluidConfig, config_path: str) -> BlobStore:
    """Create the blob store under the daemon data directory."""
    data_dir = config.daemon.data_dir
    base = config_base_dir(config_path)
    from autofluid.core.config import resolve_path

    return BlobStore(resolve_path(data_dir, base) + "/blobs")
