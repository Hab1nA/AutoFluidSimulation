"""Fluent adapters that run the preserved remote scripts as local subprocesses."""
from __future__ import annotations
import json
import os
import re
import subprocess
import threading
from collections import deque
from typing import Any
from autofluid.adapters.legacy import merged_params
from autofluid.agent.context import ExecutorOutcome, JobContext, new_process_group_kwargs
def _join(base: str, *parts: str) -> str:
    root = str(base).rstrip("/\\")
    tail = "/".join(str(part).strip("/\\") for part in parts)
    return f"{root}/{tail}" if tail else root
def _require_path(ctx: JobContext, key: str) -> str:
    value = ctx.paths.get(key)
    if not value:
        raise ValueError(f"worker 缺少必要路径 paths.{key}")
    return str(value)
def _required(ctx: JobContext, *keys: str) -> tuple[str, ...]:
    return tuple(_require_path(ctx, key) for key in keys)
def _config_id(ctx: JobContext) -> int:
    try:
        return int(str(ctx.config_key))
    except ValueError as exc:
        raise ValueError(f"Fluent 领域脚本要求整数构型编号，当前 config_key={ctx.config_key!r}") from exc
def _command(conda_exe: str, conda_env: str, script: str, config_id: int, *args: object) -> list[str]:
    return [conda_exe, "run", "--no-capture-output", "-n", conda_env, "python", "-u", script, str(config_id), *map(str, args)]
def _job_workdir(base: str, ctx: JobContext, kind: str) -> str:
    path = _join(base, f"{kind}_{ctx.config_key}_a{ctx.attempt_no}")
    os.makedirs(path, exist_ok=True)
    return path
_PID_DEF_RE = re.compile(r"KILL_CMD%\s+(\d+)|winkill\.exe\"?\s+(\d+)", re.I)
def _fluent_pids(directory: str) -> set[int]:
    pids: set[int] = set()
    try:
        names = os.listdir(directory)
    except OSError:
        return pids
    for name in names:
        lower = name.lower()
        if lower.startswith("cleanup-fluent-") and lower.endswith(".bat"):
            try:
                text = open(os.path.join(directory, name), encoding="utf-8", errors="ignore").read()
            except OSError:
                continue
            for a, b in _PID_DEF_RE.findall(text):
                digit = a or b
                if digit.isdigit():
                    pids.add(int(digit))
        elif lower.startswith("fluent-") and lower.endswith(".trn"):
            tail = name.rsplit("-", 1)[-1].split(".", 1)[0]
            if tail.isdigit():
                pids.add(int(tail))
    return pids
def _kill_fluent_processes(directory: str) -> None:
    if os.name != "nt" or not directory or not os.path.isdir(directory):
        return
    for pid in _fluent_pids(directory):
        if pid == os.getpid():
            continue
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False)
        except Exception:
            pass
def _progress_monitor(ctx: JobContext, progress_file: str, stop_event: threading.Event) -> None:
    last: tuple[object, str] | None = None
    while not stop_event.wait(5.0):
        try:
            with open(progress_file, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError):
            continue
        current, total, remaining = (data.get(key) for key in ("current_iter", "total_iter", "remaining_sec"))
        fraction = max(0.0, min(1.0, float(current) / float(total))) if isinstance(current, (int, float)) and isinstance(total, (int, float)) and total > 0 else None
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
    name = "fluent"
    def shutdown(self) -> None:
        return None
    def _run_process(self, ctx: JobContext, command: list[str], *, cwd: str, progress_file: str | None = None) -> ExecutorOutcome:
        env = {**os.environ, "PYTHONUTF8": "1"}
        ctx.log("stderr", "执行命令: " + subprocess.list2cmdline(command))
        try:
            process = subprocess.Popen(command, cwd=cwd or None, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1, env=env, **new_process_group_kwargs())
        except OSError as exc:
            return ExecutorOutcome(False, 127, f"启动进程失败: {exc}")
        ctx.track_process(process)
        ctx.add_kill_hook(lambda: _kill_fluent_processes(cwd))
        stop_monitor = threading.Event()
        monitor: threading.Thread | None = None
        if progress_file:
            monitor = threading.Thread(target=_progress_monitor, args=(ctx, progress_file, stop_monitor), daemon=True)
            monitor.start()
        import queue as queue_mod
        lines: queue_mod.Queue[str | None] = queue_mod.Queue()
        def _reader(stream: Any) -> None:
            try:
                if stream is not None:
                    for raw in stream:
                        lines.put(raw)
            finally:
                lines.put(None)
        reader = threading.Thread(target=_reader, args=(process.stdout,), daemon=True)
        reader.start()
        tail: deque[str] = deque(maxlen=40)
        try:
            while True:
                try:
                    raw_line = lines.get(timeout=0.5)
                except queue_mod.Empty:
                    if process.poll() is not None:
                        try:
                            raw_line = lines.get(timeout=0.2)
                        except queue_mod.Empty:
                            break
                    else:
                        continue
                if raw_line is None:
                    break
                line = raw_line.rstrip("\r\n")
                if line:
                    tail.append(line)
                    ctx.log("stdout", line)
            returncode = process.wait() if process.poll() is None else int(process.returncode or 0)
        finally:
            stop_monitor.set()
            if monitor is not None:
                monitor.join(timeout=2)
            ctx.untrack_process(process)
            _kill_fluent_processes(cwd)
        if ctx.cancel_event.is_set():
            return ExecutorOutcome(False, cancelled=True, error="已取消")
        if returncode == 0:
            return ExecutorOutcome(True, 0, "")
        return ExecutorOutcome(False, int(returncode), f"进程退出码 {returncode}: {' | '.join(list(tail)[-5:])}")
class FluentMeshingExecutor(_FluentBase):
    name = "fluent_meshing"
    def run(self, ctx: JobContext) -> ExecutorOutcome:
        try:
            config_id = _config_id(ctx)
            conda_exe, scripts_dir, mpi_bin_dir, fluent_path, scdoc_dir, msh_dir, working_dir = _required(ctx, "conda_exe", "scripts_dir", "mpi_bin_dir", "fluent_path", "scdoc_dir", "msh_dir", "working_dir")
            conda_env = str(ctx.paths.get("conda_env") or "pyfluent")
        except ValueError as exc:
            return ExecutorOutcome(False, 2, str(exc))
        options = merged_params(ctx.worker_params, ctx.stage_params)
        working_dir = _job_workdir(working_dir, ctx, "meshing")
        scdoc_name = ""
        for item in ctx.inputs:
            if item.get("kind") == "scdoc":
                scdoc_name = str(item.get("name") or "")
                if not scdoc_name:
                    scdoc_name = str(item.get("target") or "").replace("\\", "/").rsplit("/", 1)[-1]
                break
        if not scdoc_name:
            return ExecutorOutcome(False, 2, "缺少 scdoc 输入产物")
        try:
            processor_count = int(options.get("meshing_processor_count", options.get("processor_count", 8)))
        except (TypeError, ValueError) as exc:
            return ExecutorOutcome(False, 2, f"meshing_processor_count 无效: {exc}")
        command = _command(conda_exe, conda_env, _join(scripts_dir, "batch_meshing_gen4.py"), config_id, "--mpi-bin-dir", mpi_bin_dir, "--fluent-path", fluent_path, "--workflow-path", _join(scripts_dir, "meshing_gen4.wft"), "--journal-path", _join(scripts_dir, "meshing_gen4.jou"), "--scdoc-dir", scdoc_dir, "--scdoc-name", scdoc_name, "--output-dir", msh_dir, "--working-dir", working_dir, "--processor-count", str(processor_count))
        return self._run_process(ctx, command, cwd=working_dir)
class FluentSolverExecutor(_FluentBase):
    name = "fluent_solver"
    def run(self, ctx: JobContext) -> ExecutorOutcome:
        try:
            config_id = _config_id(ctx)
            conda_exe, scripts_dir, mpi_bin_dir, fluent_path, msh_dir, result_dir, working_dir, postprocess_output_dir, postprocess_animation_dir, postprocess_metrics_dir = _required(ctx, "conda_exe", "scripts_dir", "mpi_bin_dir", "fluent_path", "msh_dir", "result_dir", "working_dir", "postprocess_output_dir", "postprocess_animation_dir", "postprocess_metrics_dir")
            conda_env = str(ctx.paths.get("conda_env") or "pyfluent")
        except ValueError as exc:
            return ExecutorOutcome(False, 2, str(exc))
        options = merged_params(ctx.worker_params, ctx.stage_params)
        base_work = working_dir
        working_dir = _job_workdir(base_work, ctx, "solver")
        flag_dir = str(ctx.paths.get("flag_dir") or _join(base_work, ".autofluid"))
        os.makedirs(flag_dir, exist_ok=True)
        working_dir_t = str(options.get("working_dir_t") or _join(working_dir, "animation-t"))
        working_dir_v = str(options.get("working_dir_v") or _join(working_dir, "animation-v"))
        try:
            processor_count = int(options.get("solver_processor_count", options.get("processor_count", 128)))
            iteration_count = int(options.get("solver_iteration_count", options.get("iterate_count", 1000)))
        except (TypeError, ValueError) as exc:
            return ExecutorOutcome(False, 2, f"solver 参数无效: {exc}")
        exit_ratio = options.get("exit_to_throat_area_ratio", options.get("postprocess_exit_to_throat_area_ratio", 7.427276607))
        cstar_reference = options.get("cstar_reference", options.get("postprocess_cstar_reference", 1830.4))
        progress_file = _join(flag_dir, f"solver_progress_{config_id}.json")
        solver_flag = _join(flag_dir, f"solver_done_{config_id}.txt")
        postprocess_flag = _join(flag_dir, f"postprocess_done_{config_id}.txt")
        for ext in (".cas.h5", ".dat.h5"):
            try:
                os.remove(_join(result_dir, f"model_gen4_{config_id}{ext}"))
            except OSError:
                pass
        try:
            os.remove(progress_file)
        except OSError:
            pass
        command = _command(conda_exe, conda_env, _join(scripts_dir, "batch_solver_gen4.py"), config_id, "--mpi-bin-dir", mpi_bin_dir, "--fluent-path", fluent_path, "--journal-path", _join(scripts_dir, "solver_gen4.jou"), "--msh-dir", msh_dir, "--output-dir", result_dir, "--postprocess-output-dir", postprocess_output_dir, "--anim-dir", postprocess_animation_dir, "--working-dir", working_dir, "--working-dir-t", working_dir_t, "--working-dir-v", working_dir_v, "--processor-count", str(processor_count), "--iterate-count", str(iteration_count), "--progress-file", progress_file, "--solver-flag-file", solver_flag, "--post-journal-path", _join(scripts_dir, "solver_post_gen4.jou"), "--extra-post-journal-path", _join(scripts_dir, "postprocess_extra_gen4.jou"), "--metrics-script", _join(scripts_dir, "postprocess_metrics_gen4.py"), "--compute-metrics-script", _join(scripts_dir, "compute_metrics_gen4.py"), "--metrics-output-dir", postprocess_metrics_dir, "--metrics-exit-to-throat-area-ratio", str(exit_ratio), "--metrics-cstar-reference", str(cstar_reference), "--postprocess-flag-file", postprocess_flag)
        return self._run_process(ctx, command, cwd=working_dir, progress_file=progress_file)
class FluentPostprocessExecutor(_FluentBase):
    name = "fluent_postprocess"
    def run(self, ctx: JobContext) -> ExecutorOutcome:
        try:
            config_id = _config_id(ctx)
            conda_exe, scripts_dir, fluent_path, result_dir, working_dir, postprocess_output_dir, postprocess_animation_dir, postprocess_metrics_dir = _required(ctx, "conda_exe", "scripts_dir", "fluent_path", "result_dir", "working_dir", "postprocess_output_dir", "postprocess_animation_dir", "postprocess_metrics_dir")
            conda_env = str(ctx.paths.get("conda_env") or "pyfluent")
        except ValueError as exc:
            return ExecutorOutcome(False, 2, str(exc))
        options = merged_params(ctx.worker_params, ctx.stage_params)
        base_work = working_dir
        working_dir = _job_workdir(base_work, ctx, "postprocess")
        flag_dir = str(ctx.paths.get("flag_dir") or _join(base_work, ".autofluid"))
        os.makedirs(flag_dir, exist_ok=True)
        working_dir_t = str(options.get("working_dir_t") or _join(working_dir, "animation-t"))
        working_dir_v = str(options.get("working_dir_v") or _join(working_dir, "animation-v"))
        exit_ratio = options.get("exit_to_throat_area_ratio", options.get("postprocess_exit_to_throat_area_ratio", 7.427276607))
        cstar_reference = options.get("cstar_reference", options.get("postprocess_cstar_reference", 1830.4))
        command = _command(conda_exe, conda_env, _join(scripts_dir, "batch_postprocess_gen4.py"), config_id, "--fluent-path", fluent_path, "--case-dir", result_dir, "--post-journal-path", _join(scripts_dir, "solver_post_gen4.jou"), "--extra-post-journal-path", _join(scripts_dir, "postprocess_extra_gen4.jou"), "--postprocess-output-dir", postprocess_output_dir, "--metrics-script", _join(scripts_dir, "postprocess_metrics_gen4.py"), "--compute-metrics-script", _join(scripts_dir, "compute_metrics_gen4.py"), "--metrics-output-dir", postprocess_metrics_dir, "--metrics-exit-to-throat-area-ratio", str(exit_ratio), "--metrics-cstar-reference", str(cstar_reference), "--flag-file", _join(flag_dir, f"postprocess_done_{config_id}.txt"), "--anim-dir", postprocess_animation_dir, "--working-dir", working_dir, "--working-dir-t", working_dir_t, "--working-dir-v", working_dir_v)
        metrics_run_dir = _join(postprocess_metrics_dir, f"model_gen4_{config_id}", "run")
        ctx.add_kill_hook(lambda: _kill_fluent_processes(metrics_run_dir))
        try:
            return self._run_process(ctx, command, cwd=working_dir)
        finally:
            _kill_fluent_processes(metrics_run_dir)
def _unused(_value: Any) -> None:  # pragma: no cover - typing helper
    return None
