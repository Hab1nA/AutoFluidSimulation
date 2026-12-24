"""SpaceClaim adapter wrapping the preserved SCProcessPool."""

from __future__ import annotations

import threading

from autofluid.adapters.legacy import legacy_overlay, merged_params
from autofluid.agent.context import ExecutorOutcome, JobContext
from autofluid.core.pipeline import pattern_from_template


class SpaceClaimAdapter:
    """Executes one SpaceClaim conversion per job with a persistent bridge pool."""

    name = "spaceclaim"

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pool: object | None = None
        self._signature: tuple[object, ...] | None = None

    def run(self, ctx: JobContext) -> ExecutorOutcome:
        pattern = pattern_from_template(
            ctx.output_templates.get("scdoc", ctx.expected_outputs.get("scdoc", ""))
        )
        if not pattern:
            return ExecutorOutcome(False, 2, "stage 缺少 scdoc 输出模板")
        params = merged_params(ctx.worker_params, ctx.stage_params)
        with self._lock:
            with legacy_overlay(
                paths=ctx.paths, params=params, patterns={"sc": pattern}
            ):
                try:
                    self._ensure_pool(ctx, params, pattern)
                    pool = self._pool
                    assert pool is not None
                    ok = bool(
                        getattr(pool, "run_config")(
                            ctx.config_key,
                            paused_event=threading.Event(),
                            stopped_event=ctx.cancel_event,
                        )
                    )
                    error = str(getattr(pool, "last_error", "") or "")
                except Exception as exc:  # pragma: no cover - SC failure path
                    return ExecutorOutcome(
                        False, 1, f"SpaceClaim 适配器异常: {type(exc).__name__}: {exc}"
                    )
        if ctx.cancel_event.is_set():
            return ExecutorOutcome(False, cancelled=True, error=error or "cancelled")
        if ok:
            return ExecutorOutcome(True, 0, "")
        return ExecutorOutcome(False, 1, error or "SpaceClaim 转换失败")

    def _ensure_pool(
        self, ctx: JobContext, params: dict[str, object], pattern: str
    ) -> None:
        signature = (
            tuple(sorted(ctx.paths.items())),
            tuple(sorted((str(k), str(v)) for k, v in params.items())),
            pattern,
        )
        if self._pool is not None and self._signature == signature:
            return
        if self._pool is not None:
            shutdown = getattr(self._pool, "shutdown_all", None)
            if callable(shutdown):
                shutdown()
        from engine.sc_process_pool import SCProcessPool

        self._pool = SCProcessPool()
        self._signature = signature

    def shutdown(self) -> None:
        with self._lock:
            if self._pool is not None:
                shutdown = getattr(self._pool, "shutdown_all", None)
                if callable(shutdown):
                    try:
                        shutdown()
                    except Exception:
                        pass
                self._pool = None
                self._signature = None
