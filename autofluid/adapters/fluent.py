"""Fluent adapters that run the preserved remote scripts as local subprocesses."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from collections import deque
from typing import Any

from autofluid.adapters.legacy import merged_params
from autofluid.agent.context import (
    ExecutorOutcome,
    JobContext,
    new_process_group_kwargs,
)


def _join(base: str, *parts: str) -> str:
    cleaned = str(base).rstrip("/\\")
    tail = "/".join(str(part).strip("/\\") for part in parts)
    return f"{cleaned}/{tail}" if tail else cleaned


def _require_path(ctx: JobContext, key: str) -> str:
    value = ctx.paths.get(key)
    if not value:
        raise ValueError(f"worker 缺少必要路径 paths.{key}")
    return str(value)


def _config_id(ctx: JobContext) -> int:
    try:
        return int(str(ctx.config_key))
    except ValueError as exc:
        raise ValueError(
            f"Fluent 领域脚本要求整数构型编号，当前 config_key={ctx.config_key!r}"
        ) from exc


def _progress_monitor(
    ctx: JobContext, progress_file: str, stop_event: threading.Event
) -> None:
    last: tuple[object, str] | None = None
    while not stop_event.wait(5.0):
        try:
            with open(progress_file, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError):
            continue
        current = data.get("current_iter")
        total = data.get("total_iter")
        remaining = data.get("remaining_sec")
        fraction: float | None = None
        if (
            isinstance(current, (int, float))
            and isinstance(total, (int, float))
            and total > 0
        ):
            fraction = max(0.0, min(1.0, float(current) / float(total)))
        parts: list[str] = []
        if current is not None:
            parts.append(f"iter {current}/{total}")
        if remaining is not None:
            parts.append(f"remaining {remaining}s")
        text = ", ".join(parts) or "running"
        key = (fraction, text)
        if key != last:
            ctx.progress(fraction, text)
            last = key


class _FluentBase:
    """Shared subprocess supervision for Fluent stage executors."""

    name = "fluent"

    def shutdown(self) -> None:
        return None

    def _run_process(
        self,
        ctx: JobContext,
        command: list[str],
        *,
        cwd: str,
        progress_file: str | None = None,
    ) -> ExecutorOutcome:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        ctx.log("stderr", "执行命令: " + subprocess.list2cmdline(command))
        try:
            process = subprocess.Popen(
                command,
                cwd=cwd or None,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                **new_process_group_kwargs(),
            )
        except OSError as exc:
            return ExecutorOutcome(False, 127, f"启动进程失败: {exc}")
        ctx.track_process(process)
        stop_monitor = threading.Event()
        monitor: threading.Thread | None = None
        if progress_file:
            monitor = threading.Thread(
                target=_progress_monitor,
                args=(ctx, progress_file, stop_monitor),
                daemon=True,
            )
            monitor.start()
        tail: deque[str] = deque(maxlen=40)
        try:
            if process.stdout is not None:
                for raw_line in process.stdout:
                    line = raw_line.rstrip("\r\n")
                    if line:
                        tail.append(line)
                        ctx.log("stdout", line)
            returncode = process.wait()
        finally:
            stop_monitor.set()
            if monitor is not None:
                monitor.join(timeout=2)
            ctx.untrack_process(process)
        if ctx.cancel_event.is_set():
            return ExecutorOutcome(False, cancelled=True, error="已取消")
        if returncode == 0:
            return ExecutorOutcome(True, 0, "")
        detail = " | ".join(list(tail)[-5:])
        return ExecutorOutcome(False, int(returncode), f"进程退出码 {returncode}: {detail}")


class FluentMeshingExecutor(_FluentBase):
    """Runs `batch_meshing_gen4.py` for one configuration."""

    name = "fluent_meshing"

    def run(self, ctx: JobContext) -> ExecutorOutcome:
        try:
            config_id = _config_id(ctx)
            conda_exe = _require_path(ctx, "conda_exe")
            conda_env = str(ctx.paths.get("conda_env") or "pyfluent")
            scripts_dir = _require_path(ctx, "scripts_dir")
            mpi_bin_dir = _require_path(ctx, "mpi_bin_dir")
            fluent_path = _require_path(ctx, "fluent_path")
            scdoc_dir = _require_path(ctx, "scdoc_dir")
            msh_dir = _require_path(ctx, "msh_dir")
            working_dir = _require_path(ctx, "working_dir")
        except ValueError as exc:
            return ExecutorOutcome(False, 2, str(exc))
        options = merged_params(ctx.worker_params, ctx.stage_params)
        scdoc_name = ""
        for item in ctx.inputs:
            if item.get("kind") == "scdoc":
                scdoc_name = str(item.get("name") or "")
                if not scdoc_name:
                    target = str(item.get("target") or "")
                    scdoc_name = target.replace("\\", "/").rsplit("/", 1)[-1]
                break
        if not scdoc_name:
            return ExecutorOutcome(False, 2, "缺少 scdoc 输入产物")
        try:
            processor_count = int(
                options.get("meshing_processor_count", options.get("processor_count", 8))
            )
        except (TypeError, ValueError) as exc:
            return ExecutorOutcome(False, 2, f"meshing_processor_count 无效: {exc}")
        command = [
            conda_exe,
            "run",
            "--no-capture-output",
            "-n",
            conda_env,
            "python",
            "-u",
            _join(scripts_dir, "batch_meshing_gen4.py"),
            str(config_id),
            "--mpi-bin-dir",
            mpi_bin_dir,
            "--fluent-path",
            fluent_path,
            "--workflow-path",
            _join(scripts_dir, "meshing_gen4.wft"),
            "--journal-path",
            _join(scripts_dir, "meshing_gen4.jou"),
            "--scdoc-dir",
            scdoc_dir,
            "--scdoc-name",
            scdoc_name,
            "--output-dir",
            msh_dir,
            "--working-dir",
            working_dir,
            "--processor-count",
            str(processor_count),
        ]
        return self._run_process(ctx, command, cwd=working_dir)


class FluentSolverExecutor(_FluentBase):
    """Runs `batch_solver_gen4.py` for one configuration."""

    name = "fluent_solver"

    def run(self, ctx: JobContext) -> ExecutorOutcome:
        try:
            config_id = _config_id(ctx)
            conda_exe = _require_path(ctx, "conda_exe")
            conda_env = str(ctx.paths.get("conda_env") or "pyfluent")
            scripts_dir = _require_path(ctx, "scripts_dir")
            mpi_bin_dir = _require_path(ctx, "mpi_bin_dir")
            fluent_path = _require_path(ctx, "fluent_path")
            msh_dir = _require_path(ctx, "msh_dir")
            result_dir = _require_path(ctx, "result_dir")
            working_dir = _require_path(ctx, "working_dir")
            postprocess_output_dir = _require_path(ctx, "postprocess_output_dir")
            postprocess_animation_dir = _require_path(ctx, "postprocess_animation_dir")
            postprocess_metrics_dir = _require_path(ctx, "postprocess_metrics_dir")
        except ValueError as exc:
            return ExecutorOutcome(False, 2, str(exc))
        options = merged_params(ctx.worker_params, ctx.stage_params)
        flag_dir = str(ctx.paths.get("flag_dir") or _join(working_dir, ".autofluid"))
        os.makedirs(flag_dir, exist_ok=True)
        working_dir_t = str(options.get("working_dir_t") or _join(working_dir, "animation-t"))
        working_dir_v = str(options.get("working_dir_v") or _join(working_dir, "animation-v"))
        try:
            processor_count = int(
                options.get("solver_processor_count", options.get("processor_count", 128))
            )
            iteration_count = int(
                options.get("solver_iteration_count", options.get("iterate_count", 1000))
            )
        except (TypeError, ValueError) as exc:
            return ExecutorOutcome(False, 2, f"solver 参数无效: {exc}")
        exit_ratio = options.get(
            "exit_to_throat_area_ratio",
            options.get("postprocess_exit_to_throat_area_ratio", 7.427276607),
        )
        cstar_reference = options.get(
            "cstar_reference",
            options.get("postprocess_cstar_reference", 1830.4),
        )
        progress_file = _join(flag_dir, f"solver_progress_{config_id}.json")
        solver_flag = _join(flag_dir, f"solver_done_{config_id}.txt")
        postprocess_flag = _join(flag_dir, f"postprocess_done_{config_id}.txt")
        try:
            os.remove(progress_file)
        except OSError:
            pass
        command = [
            conda_exe,
            "run",
            "--no-capture-output",
            "-n",
            conda_env,
            "python",
            "-u",
            _join(scripts_dir, "batch_solver_gen4.py"),
            str(config_id),
            "--mpi-bin-dir",
            mpi_bin_dir,
            "--fluent-path",
            fluent_path,
            "--journal-path",
            _join(scripts_dir, "solver_gen4.jou"),
            "--msh-dir",
            msh_dir,
            "--output-dir",
            result_dir,
            "--postprocess-output-dir",
            postprocess_output_dir,
            "--anim-dir",
            postprocess_animation_dir,
            "--working-dir",
            working_dir,
            "--working-dir-t",
            working_dir_t,
            "--working-dir-v",
            working_dir_v,
            "--processor-count",
            str(processor_count),
            "--iterate-count",
            str(iteration_count),
            "--progress-file",
            progress_file,
            "--solver-flag-file",
            solver_flag,
            "--post-journal-path",
            _join(scripts_dir, "solver_post_gen4.jou"),
            "--extra-post-journal-path",
            _join(scripts_dir, "postprocess_extra_gen4.jou"),
            "--metrics-script",
            _join(scripts_dir, "postprocess_metrics_gen4.py"),
            "--compute-metrics-script",
            _join(scripts_dir, "compute_metrics_gen4.py"),
            "--metrics-output-dir",
            postprocess_metrics_dir,
            "--metrics-exit-to-throat-area-ratio",
            str(exit_ratio),
            "--metrics-cstar-reference",
            str(cstar_reference),
            "--postprocess-flag-file",
            postprocess_flag,
        ]
        return self._run_process(
            ctx, command, cwd=working_dir, progress_file=progress_file
        )


class FluentPostprocessExecutor(_FluentBase):
    """Runs `batch_postprocess_gen4.py` for one configuration."""

    name = "fluent_postprocess"

    def run(self, ctx: JobContext) -> ExecutorOutcome:
        try:
            config_id = _config_id(ctx)
            conda_exe = _require_path(ctx, "conda_exe")
            conda_env = str(ctx.paths.get("conda_env") or "pyfluent")
            scripts_dir = _require_path(ctx, "scripts_dir")
            fluent_path = _require_path(ctx, "fluent_path")
            result_dir = _require_path(ctx, "result_dir")
            working_dir = _require_path(ctx, "working_dir")
            postprocess_output_dir = _require_path(ctx, "postprocess_output_dir")
            postprocess_animation_dir = _require_path(ctx, "postprocess_animation_dir")
            postprocess_metrics_dir = _require_path(ctx, "postprocess_metrics_dir")
        except ValueError as exc:
            return ExecutorOutcome(False, 2, str(exc))
        options = merged_params(ctx.worker_params, ctx.stage_params)
        flag_dir = str(ctx.paths.get("flag_dir") or _join(working_dir, ".autofluid"))
        os.makedirs(flag_dir, exist_ok=True)
        working_dir_t = str(options.get("working_dir_t") or _join(working_dir, "animation-t"))
        working_dir_v = str(options.get("working_dir_v") or _join(working_dir, "animation-v"))
        exit_ratio = options.get(
            "exit_to_throat_area_ratio",
            options.get("postprocess_exit_to_throat_area_ratio", 7.427276607),
        )
        cstar_reference = options.get(
            "cstar_reference",
            options.get("postprocess_cstar_reference", 1830.4),
        )
        command = [
            conda_exe,
            "run",
            "--no-capture-output",
            "-n",
            conda_env,
            "python",
            "-u",
            _join(scripts_dir, "batch_postprocess_gen4.py"),
            str(config_id),
            "--fluent-path",
            fluent_path,
            "--case-dir",
            result_dir,
            "--post-journal-path",
            _join(scripts_dir, "solver_post_gen4.jou"),
            "--extra-post-journal-path",
            _join(scripts_dir, "postprocess_extra_gen4.jou"),
            "--postprocess-output-dir",
            postprocess_output_dir,
            "--metrics-script",
            _join(scripts_dir, "postprocess_metrics_gen4.py"),
            "--compute-metrics-script",
            _join(scripts_dir, "compute_metrics_gen4.py"),
            "--metrics-output-dir",
            postprocess_metrics_dir,
            "--metrics-exit-to-throat-area-ratio",
            str(exit_ratio),
            "--metrics-cstar-reference",
            str(cstar_reference),
            "--flag-file",
            _join(flag_dir, f"postprocess_done_{config_id}.txt"),
            "--anim-dir",
            postprocess_animation_dir,
            "--working-dir",
            working_dir,
            "--working-dir-t",
            working_dir_t,
            "--working-dir-v",
            working_dir_v,
        ]
        return self._run_process(ctx, command, cwd=working_dir)


def _unused(_value: Any) -> None:  # pragma: no cover - typing helper
    return None
