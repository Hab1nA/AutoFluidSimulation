"""SolidWorks adapter wrapping the preserved domain executor."""

from __future__ import annotations

import threading

from autofluid.adapters.legacy import legacy_overlay, merged_params
from autofluid.agent.context import ExecutorOutcome, JobContext
from autofluid.core.pipeline import pattern_from_template


class _StateShim:
    """Minimal state view expected by the legacy SWExecutor."""

    db_path = ""

    def __init__(self, config_keys: list[str]) -> None:
        self._keys = list(config_keys)

    def get_all_configs(self) -> list[str]:
        return list(self._keys)

    def get_step_status(self, *_args: object, **_kwargs: object) -> str:
        return ""

    def set_step_status(self, *_args: object, **_kwargs: object) -> None:
        return None


class SolidWorksAdapter:
    """Executes one SolidWorks STEP export per job, reusing COM across jobs."""

    name = "solidworks"

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._executor: object | None = None
        self._signature: tuple[object, ...] | None = None
        self._first_cleanup_done = False

    def run(self, ctx: JobContext) -> ExecutorOutcome:
        pattern = pattern_from_template(
            ctx.output_templates.get("step", ctx.expected_outputs.get("step", ""))
        )
        if not pattern:
            return ExecutorOutcome(False, 2, "stage 缺少 step 输出模板")
        params = merged_params(ctx.worker_params, ctx.stage_params)
        with self._lock:
            with legacy_overlay(
                paths=ctx.paths, params=params, patterns={"sw": pattern}
            ):
                try:
                    self._ensure_executor(ctx, params, pattern)
                    assert self._executor is not None
                    executor = self._executor
                    set_events = getattr(executor, "set_control_events")
                    set_events(threading.Event(), ctx.cancel_event)
                    if not self._first_cleanup_done:
                        cleanup = getattr(executor, "do_first_cleanup", None)
                        if callable(cleanup):
                            cleanup()
                        self._first_cleanup_done = True
                    ok = bool(
                        getattr(executor, "export_sw_per_config")(ctx.config_key)
                    )
                    error = str(getattr(executor, "last_error", "") or "")
                    if not ok:
                        disconnect = getattr(executor, "disconnect_sw_cached", None)
                        if callable(disconnect):
                            disconnect()
                except Exception as exc:  # pragma: no cover - COM failure path
                    return ExecutorOutcome(
                        False, 1, f"SolidWorks 适配器异常: {type(exc).__name__}: {exc}"
                    )
        if ctx.cancel_event.is_set():
            return ExecutorOutcome(False, cancelled=True, error=error or "cancelled")
        if ok:
            return ExecutorOutcome(True, 0, "")
        return ExecutorOutcome(False, 1, error or "SolidWorks 导出失败")

    def _ensure_executor(
        self, ctx: JobContext, params: dict[str, object], pattern: str
    ) -> None:
        signature = (
            tuple(sorted(ctx.paths.items())),
            tuple(sorted((str(k), str(v)) for k, v in params.items())),
            pattern,
        )
        if self._executor is not None and self._signature == signature:
            return
        if self._executor is not None:
            shutdown = getattr(self._executor, "shutdown_all", None)
            if callable(shutdown):
                shutdown()
        from executor.sw_executor import SWExecutor

        self._executor = SWExecutor(_StateShim([ctx.config_key]))
        self._signature = signature
        self._first_cleanup_done = False

    def shutdown(self) -> None:
        with self._lock:
            if self._executor is not None:
                shutdown = getattr(self._executor, "shutdown_all", None)
                if callable(shutdown):
                    try:
                        shutdown()
                    except Exception:
                        pass
                self._executor = None
                self._signature = None
