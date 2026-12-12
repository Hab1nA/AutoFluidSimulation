"""
===============================================================================
远程执行器完整测试 (M7) — 扩展 test_remote_executor.py

覆盖：
- execute_transfer: stopped before start, remote file exists (断点续传)
- _build_meshing_command: 命令格式验证
- _build_solver_command: 命令格式验证
- _load_last_sync_paths / _save_last_sync_paths: 同步状态持久化
- execute_meshing: 正常流程 (mock SSH)
- execute_solver: 正常流程 (mock SSH)
===============================================================================
"""
from __future__ import annotations

import os
import threading
import time

import pytest

from engine.config import ENGINE_CONFIG, LOCAL_PATHS, REMOTE_CONFIG, STATUS_ERROR
from executor.remote_executor import RemoteExecutor


class _StateRecorder:
    def __init__(self) -> None:
        self.status_updates: list[tuple[int, str, str, str]] = []
        self.remote_tasks: dict[tuple[int, str], dict[str, object]] = {}

    def set_step_status(
        self,
        config_name: int,
        step_name: str,
        status: str,
        error_message: str = "",
    ) -> None:
        self.status_updates.append((config_name, step_name, status, error_message))

    def save_remote_task(self, **kwargs: object) -> None:
        key = (int(kwargs["config_name"]), str(kwargs["step_name"]))
        self.remote_tasks[key] = dict(kwargs)

    def get_remote_task(self, config_name: int, step_name: str) -> dict[str, object] | None:
        return self.remote_tasks.get((config_name, step_name))

    def get_all_remote_tasks(self) -> list[dict[str, object]]:
        return list(self.remote_tasks.values())

    def delete_remote_task(self, config_name: int, step_name: str) -> None:
        self.remote_tasks.pop((config_name, step_name), None)


# ====================================================================
# execute_transfer 边界测试
# ====================================================================

class TestTransferEdgeCases:
    """Transfer 步骤的边界场景。"""

    def test_stopped_before_upload(self, tmp_path, monkeypatch):
        """stopped 标志置位时不开始上传。"""
        scdoc_dir = tmp_path / "scdoc"
        scdoc_dir.mkdir()
        (scdoc_dir / "model_gen4_5.scdoc").write_bytes(b"data")

        monkeypatch.setitem(LOCAL_PATHS, "scdoc_dir", str(scdoc_dir))
        monkeypatch.setitem(REMOTE_CONFIG, "scdoc_dir", r"D:\remote")

        stopped = threading.Event()
        stopped.set()

        class _SSH:
            def upload_file(self, *a, **kw):
                raise AssertionError("should not upload when stopped")

        executor = RemoteExecutor(_StateRecorder(), lambda: _SSH(), threading.RLock())
        executor.set_control_events(threading.Event(), stopped)
        assert executor.execute_transfer(5) is False

    def test_paused_before_upload(self, tmp_path, monkeypatch):
        """paused 标志置位时不开始上传。"""
        scdoc_dir = tmp_path / "scdoc"
        scdoc_dir.mkdir()
        (scdoc_dir / "model_gen4_6.scdoc").write_bytes(b"data")

        monkeypatch.setitem(LOCAL_PATHS, "scdoc_dir", str(scdoc_dir))
        monkeypatch.setitem(REMOTE_CONFIG, "scdoc_dir", r"D:\remote")

        paused = threading.Event()
        paused.set()

        class _SSH:
            def upload_file(self, *a, **kw):
                raise AssertionError("should not upload when paused")

        executor = RemoteExecutor(_StateRecorder(), lambda: _SSH(), threading.RLock())
        executor.set_control_events(paused, threading.Event())
        assert executor.execute_transfer(6) is False

    def test_remote_same_size_still_uploads(self, tmp_path, monkeypatch):
        """远程同名文件大小相同也不能跳过：可能来自上一版设计表。"""
        scdoc_dir = tmp_path / "scdoc"
        scdoc_dir.mkdir()
        scdoc_file = scdoc_dir / "model_gen4_7.scdoc"
        scdoc_file.write_bytes(b"data")

        monkeypatch.setitem(LOCAL_PATHS, "scdoc_dir", str(scdoc_dir))
        monkeypatch.setenv("AUTOFLUID_SCDOC_DIR", str(scdoc_dir))
        monkeypatch.setitem(REMOTE_CONFIG, "scdoc_dir", r"D:\remote")

        uploads: list[tuple[str, str]] = []

        class _SSH:
            def get_remote_file_size(self, remote_path: str):
                return 4  # 与本地大小一致，但内容可能不同

            def upload_file(self, local_path: str, remote_path: str, **_kwargs) -> bool:
                uploads.append((local_path, remote_path))
                return True

        executor = RemoteExecutor(_StateRecorder(), lambda: _SSH(), threading.RLock())
        assert executor.execute_transfer(7) is True
        assert uploads == [(str(scdoc_file), "D:/remote/model_gen4_7.scdoc")]

    def test_remote_file_size_mismatch_uploads_again(self, tmp_path, monkeypatch):
        """远程文件大小不一致 → 覆盖上传，避免复用陈旧 SCDOC。"""
        scdoc_dir = tmp_path / "scdoc"
        scdoc_dir.mkdir()
        scdoc_file = scdoc_dir / "model_gen4_7.scdoc"
        scdoc_file.write_bytes(b"data")

        monkeypatch.setitem(LOCAL_PATHS, "scdoc_dir", str(scdoc_dir))
        monkeypatch.setenv("AUTOFLUID_SCDOC_DIR", str(scdoc_dir))
        monkeypatch.setitem(REMOTE_CONFIG, "scdoc_dir", r"D:\remote")

        uploads: list[tuple[str, str]] = []

        class _SSH:
            def get_remote_file_size(self, remote_path: str):
                return 1024

            def upload_file(self, local_path: str, remote_path: str, **_kwargs) -> bool:
                uploads.append((local_path, remote_path))
                return True

        executor = RemoteExecutor(_StateRecorder(), lambda: _SSH(), threading.RLock())

        assert executor.execute_transfer(7) is True
        assert uploads == [(str(scdoc_file), "D:/remote/model_gen4_7.scdoc")]

    def test_missing_local_file_sets_error(self, tmp_path, monkeypatch):
        """本地文件不存在时标记 Error。"""
        monkeypatch.setitem(LOCAL_PATHS, "scdoc_dir", str(tmp_path / "nope"))
        monkeypatch.setitem(REMOTE_CONFIG, "scdoc_dir", r"D:\remote")

        state = _StateRecorder()
        executor = RemoteExecutor(state, lambda: None, threading.RLock())
        assert executor.execute_transfer(99) is False
        assert any(s[2] == STATUS_ERROR for s in state.status_updates)


# ====================================================================
# _build_meshing_command 测试
# ====================================================================

class TestBuildMeshingCommand:
    """验证远程 Meshing 命令构建。"""

    def test_meshing_flag_file_normalizes_path(self, monkeypatch):
        """Meshing 标志文件路径由单一 helper 构建并统一规范化。"""
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())

        assert executor._meshing_flag_file(5) == "D:/flags/meshing_done_5.txt"

    def test_build_rejects_non_int_config_name(self):
        """底层命令构建同样拒绝非整数构型号，避免绕过 public API 校验。"""
        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())

        with pytest.raises(ValueError, match="构型名称必须是整数"):
            executor._build_meshing_command("5")

    def test_command_contains_config_name(self, monkeypatch):
        """命令中包含构型号。"""
        monkeypatch.setitem(REMOTE_CONFIG, "conda_env", "pyfluent")
        monkeypatch.setitem(REMOTE_CONFIG, "conda_exe", r"C:\conda.exe")
        monkeypatch.setitem(REMOTE_CONFIG, "scripts_dir", r"D:\scripts")
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        monkeypatch.setitem(REMOTE_CONFIG, "scdoc_dir", r"D:\scdoc")
        monkeypatch.setitem(REMOTE_CONFIG, "msh_dir", r"D:\msh")
        monkeypatch.setitem(REMOTE_CONFIG, "mpi_bin_dir", r"C:\mpi")
        monkeypatch.setitem(REMOTE_CONFIG, "fluent_path", r"D:\ANSYS Inc\v241\fluent\ntbin\win64\fluent.exe")
        monkeypatch.setitem(ENGINE_CONFIG, "meshing_processor_count", 8)

        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())
        command, flag_file = executor._build_meshing_command(5)

        assert "5" in command
        assert "batch_meshing_gen4.py" in command
        assert "run --no-capture-output -n pyfluent python -u" in command
        assert "--processor-count 8" in command
        assert "meshing_done_5.txt" in flag_file

    def test_command_contains_all_paths(self, monkeypatch):
        """命令中包含所有必需路径参数。"""
        monkeypatch.setitem(REMOTE_CONFIG, "conda_env", "pyfluent")
        monkeypatch.setitem(REMOTE_CONFIG, "conda_exe", r"C:\conda.exe")
        monkeypatch.setitem(REMOTE_CONFIG, "scripts_dir", r"D:\scripts")
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        monkeypatch.setitem(REMOTE_CONFIG, "scdoc_dir", r"D:\scdoc")
        monkeypatch.setitem(REMOTE_CONFIG, "msh_dir", r"D:\msh")
        monkeypatch.setitem(REMOTE_CONFIG, "working_dir", r"D:\working")
        monkeypatch.setitem(REMOTE_CONFIG, "mpi_bin_dir", r"C:\mpi")
        monkeypatch.setitem(REMOTE_CONFIG, "fluent_path", r"D:\ANSYS Inc\v241\fluent\ntbin\win64\fluent.exe")
        monkeypatch.setitem(ENGINE_CONFIG, "meshing_processor_count", 4)

        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())
        command, _ = executor._build_meshing_command(1)

        assert "--mpi-bin-dir" in command
        assert "--workflow-path" in command
        assert "--journal-path" in command
        assert "--scdoc-dir" in command
        assert "--scdoc-name" in command
        assert "model_gen4_1.scdoc" in command
        assert "--output-dir" in command
        assert '--working-dir "D:\\working"' in command
        assert "--processor-count 4" in command
        assert r'--fluent-path "D:\ANSYS Inc\v241\fluent\ntbin\win64\fluent.exe"' in command

    def test_command_quotes_spaces_and_escapes_percent(self, monkeypatch):
        """路径参数按 cmd 脚本语义转义，避免空格和百分号破坏命令。"""
        monkeypatch.setitem(REMOTE_CONFIG, "conda_env", "pyfluent")
        monkeypatch.setitem(REMOTE_CONFIG, "conda_exe", r"C:\Program Files\conda%ROOT%\conda.exe")
        monkeypatch.setitem(REMOTE_CONFIG, "scripts_dir", r"D:\Auto Fluid\scripts")
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\Auto Fluid\flags")
        monkeypatch.setitem(REMOTE_CONFIG, "scdoc_dir", r"D:\Auto Fluid\scdoc")
        monkeypatch.setitem(REMOTE_CONFIG, "msh_dir", r"D:\Auto Fluid\msh")
        monkeypatch.setitem(REMOTE_CONFIG, "working_dir", r"D:\Auto Fluid\work%ROOT%")
        monkeypatch.setitem(REMOTE_CONFIG, "mpi_bin_dir", r"C:\Program Files\MPI")
        monkeypatch.setitem(ENGINE_CONFIG, "meshing_processor_count", 4)

        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())
        command, _ = executor._build_meshing_command(1)

        assert '"C:\\Program Files\\conda%%ROOT%%\\conda.exe"' in command
        assert '"D:\\Auto Fluid\\scripts/meshing_gen4.jou"' in command
        assert '--working-dir "D:\\Auto Fluid\\work%%ROOT%%"' in command

    def test_invalid_command_path_returns_false(self, monkeypatch):
        """非法命令参数不会继续发往 SSH 后台任务。"""
        monkeypatch.setitem(REMOTE_CONFIG, "conda_env", "pyfluent")
        monkeypatch.setitem(REMOTE_CONFIG, "conda_exe", r"C:\conda.exe")
        monkeypatch.setitem(REMOTE_CONFIG, "scripts_dir", r'D:\bad"path')
        monkeypatch.setitem(REMOTE_CONFIG, "working_dir", r"D:\working")
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        monkeypatch.setitem(REMOTE_CONFIG, "scdoc_dir", r"D:\scdoc")
        monkeypatch.setitem(REMOTE_CONFIG, "msh_dir", r"D:\msh")
        monkeypatch.setitem(REMOTE_CONFIG, "mpi_bin_dir", r"C:\mpi")
        monkeypatch.setitem(ENGINE_CONFIG, "meshing_processor_count", 4)

        class _SSH:
            def exec_background(self, *args, **kwargs):
                raise AssertionError("invalid command should not reach SSH")

        executor = RemoteExecutor(_StateRecorder(), lambda: _SSH(), threading.RLock())
        monkeypatch.setattr(executor, "sync_scripts", lambda workstation_id="default": True)

        assert executor._run_meshing_command(1) is False

    def test_invalid_meshing_processor_count_falls_back_to_default(self, monkeypatch):
        """无效 Meshing 核心数配置回退到保守默认值。"""
        monkeypatch.setitem(REMOTE_CONFIG, "conda_env", "pyfluent")
        monkeypatch.setitem(REMOTE_CONFIG, "conda_exe", r"C:\conda.exe")
        monkeypatch.setitem(REMOTE_CONFIG, "scripts_dir", r"D:\scripts")
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        monkeypatch.setitem(REMOTE_CONFIG, "scdoc_dir", r"D:\scdoc")
        monkeypatch.setitem(REMOTE_CONFIG, "msh_dir", r"D:\msh")
        monkeypatch.setitem(REMOTE_CONFIG, "mpi_bin_dir", r"C:\mpi")
        monkeypatch.setitem(ENGINE_CONFIG, "meshing_processor_count", 0)

        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())
        command, _ = executor._build_meshing_command(1)

        assert "--processor-count 8" in command

    def test_timeout_cleanup_kills_tracked_remote_task(self, monkeypatch):
        """Meshing 超时清理时终止已跟踪的远程任务。"""
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        monkeypatch.setitem(ENGINE_CONFIG, "meshing_timeout", 0)

        killed: list[str] = []

        class _SSH:
            def check_remote_file(self, _remote_path: str) -> bool:
                return False

            def kill_remote_task(self, task_name: str) -> bool:
                killed.append(task_name)
                return True

        executor = RemoteExecutor(_StateRecorder(), lambda: _SSH(), threading.RLock())
        executor._remote_tasks[7] = "AutoFluid_meshing"

        assert executor.wait_meshing_completion(7) is False
        assert killed == ["AutoFluid_meshing"]


class TestBuildSolverCommand:
    """验证远程 Solver 命令构建。"""

    def test_solver_flag_file_normalizes_path(self, monkeypatch):
        """Solver 标志文件路径由单一 helper 构建并统一规范化。"""
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())

        assert executor._solver_flag_file(6) == "D:/flags/solver_done_6.txt"

    def test_build_rejects_non_int_config_name(self):
        """底层命令构建同样拒绝非整数构型号，避免绕过 public API 校验。"""
        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())

        with pytest.raises(ValueError, match="构型名称必须是整数"):
            executor._build_solver_command("6")

    def test_command_streams_conda_output(self, monkeypatch):
        """Solver 命令使用实时输出参数。"""
        monkeypatch.setitem(REMOTE_CONFIG, "conda_env", "pyfluent")
        monkeypatch.setitem(REMOTE_CONFIG, "conda_exe", r"C:\conda.exe")
        monkeypatch.setitem(REMOTE_CONFIG, "scripts_dir", r"D:\scripts")
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        monkeypatch.setitem(REMOTE_CONFIG, "msh_dir", r"D:\msh")
        monkeypatch.setitem(REMOTE_CONFIG, "result_dir", r"D:\result")
        monkeypatch.setitem(REMOTE_CONFIG, "mpi_bin_dir", r"C:\mpi")
        monkeypatch.setitem(REMOTE_CONFIG, "fluent_path", r"E:\Fluent\v241\fluent\ntbin\win64\fluent.exe")
        monkeypatch.setitem(ENGINE_CONFIG, "solver_processor_count", 128)

        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())
        command, flag_file = executor._build_solver_command(2)

        assert "batch_solver_gen4.py" in command
        assert "run --no-capture-output -n pyfluent python -u" in command
        assert "--processor-count 128" in command
        assert "--solver-flag-file D:/flags/solver_done_2.txt" in command
        assert "--post-journal-path" in command
        assert "solver_post_gen4.jou" in command
        assert "--extra-post-journal-path" in command
        assert "postprocess_extra_gen4.jou" in command
        assert "--postprocess-flag-file D:/flags/postprocess_done_2.txt" in command
        assert r'--fluent-path "E:\Fluent\v241\fluent\ntbin\win64\fluent.exe"' in command


class TestBuildPostprocessCommand:
    """验证远程 PostProcess 命令构建。"""

    def test_postprocess_flag_file_normalizes_path(self, monkeypatch):
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())

        assert executor._postprocess_flag_file(6) == "D:/flags/postprocess_done_6.txt"

    def test_build_rejects_non_int_config_name(self):
        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())

        with pytest.raises(ValueError, match="构型名称必须是整数"):
            executor._build_postprocess_command("6")

    def test_command_runs_postprocess_script_with_journal_paths(self, monkeypatch):
        monkeypatch.setitem(REMOTE_CONFIG, "conda_env", "pyfluent")
        monkeypatch.setitem(REMOTE_CONFIG, "conda_exe", r"C:\conda.exe")
        monkeypatch.setitem(REMOTE_CONFIG, "scripts_dir", r"D:\scripts")
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        monkeypatch.setitem(REMOTE_CONFIG, "result_dir", r"D:\result")
        monkeypatch.setitem(REMOTE_CONFIG, "working_dir", r"D:\working")
        monkeypatch.setitem(REMOTE_CONFIG, "animation_dir", r"D:\animation")
        monkeypatch.setitem(REMOTE_CONFIG, "postprocess_output_dir", r"D:\post")
        monkeypatch.setitem(REMOTE_CONFIG, "fluent_path", r"F:\Ansys\v241\fluent\ntbin\win64\fluent.exe")
        monkeypatch.setitem(ENGINE_CONFIG, "postprocess_output_dir", r"D:\post")

        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())
        command, flag_file = executor._build_postprocess_command(2)

        assert "batch_postprocess_gen4.py" in command
        assert "--case-dir" in command
        assert '"D:\\result"' in command
        assert "--post-journal-path" in command
        assert "solver_post_gen4.jou" in command
        assert "--extra-post-journal-path" in command
        assert "postprocess_extra_gen4.jou" in command
        assert '--postprocess-output-dir "D:\\post"' in command
        assert "--flag-file D:/flags/postprocess_done_2.txt" in command
        assert r'--fluent-path "F:\Ansys\v241\fluent\ntbin\win64\fluent.exe"' in command
        assert flag_file == "D:/flags/postprocess_done_2.txt"

    def test_solver_and_postprocess_commands_use_postprocess_config(self, monkeypatch):
        monkeypatch.setitem(REMOTE_CONFIG, "conda_env", "pyfluent")
        monkeypatch.setitem(REMOTE_CONFIG, "conda_exe", r"C:\conda.exe")
        monkeypatch.setitem(REMOTE_CONFIG, "scripts_dir", r"D:\scripts")
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        monkeypatch.setitem(REMOTE_CONFIG, "msh_dir", r"D:\msh")
        monkeypatch.setitem(REMOTE_CONFIG, "result_dir", r"D:\result")
        monkeypatch.setitem(REMOTE_CONFIG, "working_dir", r"D:\working")
        monkeypatch.setitem(REMOTE_CONFIG, "animation_dir", r"D:\legacy-animation")
        monkeypatch.setitem(REMOTE_CONFIG, "mpi_bin_dir", r"C:\mpi")
        monkeypatch.setitem(ENGINE_CONFIG, "solver_processor_count", 64)
        monkeypatch.setitem(ENGINE_CONFIG, "solver_iteration_count", 20)
        monkeypatch.setitem(ENGINE_CONFIG, "postprocess_output_dir", r"D:\post\output")
        monkeypatch.setitem(ENGINE_CONFIG, "postprocess_animation_dir", r"D:\post\animation")
        monkeypatch.setitem(ENGINE_CONFIG, "postprocess_metrics_dir", r"D:\post\metrics")
        monkeypatch.setitem(ENGINE_CONFIG, "postprocess_exit_to_throat_area_ratio", 8.5)
        monkeypatch.setitem(ENGINE_CONFIG, "postprocess_cstar_reference", 1900.0)

        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())
        solver_command, _ = executor._build_solver_command(3)
        postprocess_command, _ = executor._build_postprocess_command(3)

        for command in (solver_command, postprocess_command):
            assert '--postprocess-output-dir "D:\\post\\output"' in command
            assert '--metrics-output-dir "D:\\post\\metrics"' in command
            assert "--metrics-exit-to-throat-area-ratio 8.5" in command
            assert "--metrics-cstar-reference 1900.0" in command
            assert '"D:\\post\\animation"' in command

    def test_postprocess_path_config_prefers_engine_animation_over_legacy_animation_dir(self, monkeypatch):
        monkeypatch.setitem(ENGINE_CONFIG, "postprocess_output_dir", r"D:\post\output")
        monkeypatch.setitem(ENGINE_CONFIG, "postprocess_animation_dir", r"D:\post\animation")
        monkeypatch.setitem(ENGINE_CONFIG, "postprocess_metrics_dir", r"D:\post\metrics")

        paths = RemoteExecutor._postprocess_path_config(
            {
                "result_dir": r"D:\case",
                "working_dir": r"D:\working",
                "animation_dir": r"D:\legacy\animation",
            }
        )

        assert paths["animation_dir"] == r"D:\post\animation"

    def test_workstation_postprocess_paths_override_global_defaults(self, monkeypatch):
        monkeypatch.setitem(REMOTE_CONFIG, "conda_env", "pyfluent")
        monkeypatch.setitem(REMOTE_CONFIG, "conda_exe", r"C:\conda.exe")
        monkeypatch.setitem(REMOTE_CONFIG, "scripts_dir", r"D:\scripts")
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        monkeypatch.setitem(REMOTE_CONFIG, "msh_dir", r"D:\msh")
        monkeypatch.setitem(REMOTE_CONFIG, "result_dir", r"D:\result")
        monkeypatch.setitem(REMOTE_CONFIG, "working_dir", r"D:\working")
        monkeypatch.setitem(REMOTE_CONFIG, "animation_dir", r"D:\legacy-animation")
        monkeypatch.setitem(REMOTE_CONFIG, "mpi_bin_dir", r"C:\mpi")
        monkeypatch.setitem(ENGINE_CONFIG, "postprocess_output_dir", r"D:\post\default")
        monkeypatch.setitem(ENGINE_CONFIG, "postprocess_metrics_dir", r"D:\post\metrics")

        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())
        command, _ = executor._build_postprocess_command(
            4,
            {
                **REMOTE_CONFIG,
                "postprocess_output_dir": r"E:\ws-a\post",
                "postprocess_metrics_dir": r"E:\ws-a\metrics",
                "postprocess_animation_dir": r"E:\ws-a\animation",
            },
        )

        assert '--postprocess-output-dir "E:\\ws-a\\post"' in command
        assert '--metrics-output-dir "E:\\ws-a\\metrics"' in command
        assert '--anim-dir "E:\\ws-a\\animation"' in command

    def test_command_uses_configured_solver_processor_count(self, monkeypatch):
        """Solver 命令使用配置的核心数。"""
        monkeypatch.setitem(REMOTE_CONFIG, "conda_env", "pyfluent")
        monkeypatch.setitem(REMOTE_CONFIG, "conda_exe", r"C:\conda.exe")
        monkeypatch.setitem(REMOTE_CONFIG, "scripts_dir", r"D:\scripts")
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        monkeypatch.setitem(REMOTE_CONFIG, "msh_dir", r"D:\msh")
        monkeypatch.setitem(REMOTE_CONFIG, "result_dir", r"D:\result")
        monkeypatch.setitem(REMOTE_CONFIG, "mpi_bin_dir", r"C:\mpi")
        monkeypatch.setitem(ENGINE_CONFIG, "solver_processor_count", 64)

        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())
        command, _ = executor._build_solver_command(3)

        assert "--processor-count 64" in command

    def test_solver_command_quotes_spaces_and_escapes_percent(self, monkeypatch):
        """Solver 路径参数按 cmd 脚本语义转义。"""
        monkeypatch.setitem(REMOTE_CONFIG, "conda_env", "pyfluent")
        monkeypatch.setitem(REMOTE_CONFIG, "conda_exe", r"C:\Program Files\conda.exe")
        monkeypatch.setitem(REMOTE_CONFIG, "scripts_dir", r"D:\Auto Fluid\scripts")
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\Auto Fluid\flags")
        monkeypatch.setitem(REMOTE_CONFIG, "working_dir", r"D:\Auto Fluid\work%ROOT%")
        monkeypatch.setitem(REMOTE_CONFIG, "animation_dir", r"D:\Auto Fluid\animation%ROOT%")
        monkeypatch.setitem(REMOTE_CONFIG, "postprocess_animation_dir", r"D:\Auto Fluid\animation%ROOT%")
        monkeypatch.setitem(REMOTE_CONFIG, "msh_dir", r"D:\Auto Fluid\msh")
        monkeypatch.setitem(REMOTE_CONFIG, "result_dir", r"D:\Auto Fluid\result")
        monkeypatch.setitem(REMOTE_CONFIG, "mpi_bin_dir", r"C:\Program Files\MPI")
        monkeypatch.setitem(ENGINE_CONFIG, "solver_processor_count", 64)
        monkeypatch.setitem(ENGINE_CONFIG, "solver_iteration_count", 500)
        monkeypatch.setitem(ENGINE_CONFIG, "postprocess_animation_dir", r"D:\Auto Fluid\animation%ROOT%")

        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())
        command, _ = executor._build_solver_command(3)

        assert '"C:\\Program Files\\conda.exe"' in command
        assert '--working-dir "D:\\Auto Fluid\\work%%ROOT%%"' in command
        assert '--anim-dir "D:\\Auto Fluid\\animation%%ROOT%%"' in command
        assert '--working-dir-t "D:\\Auto Fluid\\work%%ROOT%%/animation-t"' in command

    def test_invalid_solver_processor_count_falls_back_to_default(self, monkeypatch):
        """无效 Solver 核心数配置回退到默认值。"""
        monkeypatch.setitem(REMOTE_CONFIG, "conda_env", "pyfluent")
        monkeypatch.setitem(REMOTE_CONFIG, "conda_exe", r"C:\conda.exe")
        monkeypatch.setitem(REMOTE_CONFIG, "scripts_dir", r"D:\scripts")
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        monkeypatch.setitem(REMOTE_CONFIG, "msh_dir", r"D:\msh")
        monkeypatch.setitem(REMOTE_CONFIG, "result_dir", r"D:\result")
        monkeypatch.setitem(REMOTE_CONFIG, "mpi_bin_dir", r"C:\mpi")
        monkeypatch.setitem(ENGINE_CONFIG, "solver_processor_count", 0)

        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())
        command, _ = executor._build_solver_command(3)

        assert "--processor-count 128" in command


# ====================================================================
# 同步状态持久化测试
# ====================================================================

class TestSyncStatePersistence:
    """验证 _load_last_sync_paths / _save_last_sync_paths。"""

    def test_save_and_load(self, tmp_path, monkeypatch):
        """保存后加载应返回相同值。"""
        data_dir = str(tmp_path / "data")
        os.makedirs(data_dir, exist_ok=True)
        monkeypatch.setitem(LOCAL_PATHS, "data_dir", data_dir)
        monkeypatch.setitem(REMOTE_CONFIG, "scripts_dir", r"D:\scripts")
        monkeypatch.setitem(REMOTE_CONFIG, "ref_files_dir", r"D:\refs")

        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())
        executor._save_last_sync_paths()

        loaded = executor._load_last_sync_paths()
        assert loaded["scripts_dir"] == r"D:\scripts"
        assert loaded["ref_files_dir"] == r"D:\refs"

    def test_load_nonexistent_returns_empty(self, tmp_path, monkeypatch):
        """文件不存在时返回空字典。"""
        monkeypatch.setitem(LOCAL_PATHS, "data_dir", str(tmp_path / "nope"))

        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())
        assert executor._load_last_sync_paths() == {}

    def test_load_corrupted_json_returns_empty(self, tmp_path, monkeypatch):
        """JSON 解析失败时返回空字典。"""
        data_dir = str(tmp_path / "data")
        os.makedirs(data_dir, exist_ok=True)
        state_file = os.path.join(data_dir, "last_sync_paths.json")
        with open(state_file, "w") as f:
            f.write("not json {{{")

        monkeypatch.setitem(LOCAL_PATHS, "data_dir", data_dir)

        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())
        assert executor._load_last_sync_paths() == {}


# ====================================================================
# execute_meshing / execute_solver 测试
# ====================================================================

class TestExecuteMeshing:
    """Meshing 步骤测试（mock SSH）。"""

    def test_execute_meshing_delegates_to_start_meshing(self, monkeypatch):
        """execute_meshing 作为兼容入口复用 start_meshing 的实现。"""
        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())
        calls: list[int] = []

        def start_meshing(config_name: int) -> bool:
            calls.append(config_name)
            return True

        monkeypatch.setattr(executor, "start_meshing", start_meshing)
        monkeypatch.setattr(
            executor,
            "_run_meshing_command",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("execute_meshing should delegate to start_meshing")
            ),
        )

        assert executor.execute_meshing(2) is True
        assert calls == [2]

    def test_execute_meshing_delegates_to_run_command(self, monkeypatch):
        """execute_meshing 正确委托给 _run_meshing_command。"""
        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())
        monkeypatch.setattr(executor, "_run_meshing_command", lambda cn, lp="[Meshing]": True)
        assert executor.execute_meshing(1) is True

    def test_non_int_config_returns_false(self):
        """非整数构型号返回 False（防注入）。"""
        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())
        assert executor.execute_meshing("1") is False
        assert executor.execute_meshing(1.5) is False

    def test_run_meshing_uses_configured_working_dir(self, monkeypatch):
        """Meshing 后台任务使用仿真工作目录启动 Fluent。"""
        monkeypatch.setitem(REMOTE_CONFIG, "conda_env", "pyfluent")
        monkeypatch.setitem(REMOTE_CONFIG, "conda_exe", r"C:\conda.exe")
        monkeypatch.setitem(REMOTE_CONFIG, "scripts_dir", r"D:\scripts")
        monkeypatch.setitem(REMOTE_CONFIG, "working_dir", r"D:\working")
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        monkeypatch.setitem(REMOTE_CONFIG, "scdoc_dir", r"D:\scdoc")
        monkeypatch.setitem(REMOTE_CONFIG, "msh_dir", r"D:\msh")
        monkeypatch.setitem(REMOTE_CONFIG, "mpi_bin_dir", r"C:\mpi")
        monkeypatch.setitem(ENGINE_CONFIG, "meshing_processor_count", 8)
        captured: dict[str, str | None] = {}

        class _SSH:
            def exec_background(
                self,
                command: str,
                flag_file: str,
                *,
                working_dir: str | None = None,
                interactive: bool = False,
            ) -> tuple[bool, str]:
                captured["command"] = command
                captured["flag_file"] = flag_file
                captured["working_dir"] = working_dir
                captured["interactive"] = str(interactive)
                return (True, "AutoFluid_meshing")

        executor = RemoteExecutor(_StateRecorder(), lambda: _SSH(), threading.RLock())
        monkeypatch.setattr(executor, "sync_scripts", lambda workstation_id="default": True)

        assert executor._run_meshing_command(2) is True
        assert captured["working_dir"] == r"D:\working"
        assert captured["interactive"] == "True"
        assert '--working-dir "D:\\working"' in str(captured["command"])

    def test_wait_meshing_completion_cleans_remote_task(self, monkeypatch):
        """Meshing 完成后清理计划任务条目，避免远程任务列表堆积。"""
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        monkeypatch.setitem(REMOTE_CONFIG, "msh_dir", r"D:\msh")
        monkeypatch.setitem(ENGINE_CONFIG, "meshing_timeout", 30)

        deleted: list[str] = []
        cleaned: list[tuple[str, str | None]] = []

        class _SSH:
            def check_remote_file(self, path: str) -> bool:
                return path in {
                    "D:/flags/meshing_done_4.txt",
                    "D:/msh/model_gen4_4.msh.h5",
                }

            def delete_remote_file(self, path: str) -> bool:
                deleted.append(path)
                return True

            def cleanup_remote_task_entry(
                self,
                task_name: str,
                pid_file: str | None = None,
            ) -> bool:
                cleaned.append((task_name, pid_file))
                return True

        state = _StateRecorder()
        state.remote_tasks[(4, "meshing")] = {
            "config_name": 4,
            "step_name": "meshing",
            "task_name": "AutoFluid_done_task",
            "flag_file": "D:/flags/meshing_done_4.txt",
            "error_flag_file": "D:/flags/meshing_done_4.txt.error",
            "pid_file": "D:/flags/autofluid_bg_done.pid",
            "started_at": time.time(),
        }
        executor = RemoteExecutor(state, lambda: _SSH(), threading.RLock())
        executor._remote_tasks[4] = "AutoFluid_done_task"

        assert executor.wait_meshing_completion(4) is True
        assert deleted == ["D:/flags/meshing_done_4.txt"]
        assert cleaned == [
            ("AutoFluid_done_task", "D:/flags/autofluid_bg_done.pid")
        ]
        assert 4 not in executor._remote_tasks


class TestExecuteSolver:
    """Solver 步骤测试（mock SSH）。"""

    def test_non_int_config_returns_false(self):
        """非整数构型号返回 False（防注入）。"""
        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())
        assert executor.execute_solver("1") is False
        assert executor.execute_solver(1.5) is False

    def test_execute_solver_uses_interactive_scheduled_task(self, monkeypatch):
        """Solver 与 Meshing 使用同类交互式计划任务启动 Fluent。"""
        monkeypatch.setitem(REMOTE_CONFIG, "conda_env", "pyfluent")
        monkeypatch.setitem(REMOTE_CONFIG, "conda_exe", r"C:\conda.exe")
        monkeypatch.setitem(REMOTE_CONFIG, "scripts_dir", r"D:\scripts")
        monkeypatch.setitem(REMOTE_CONFIG, "working_dir", r"D:\working")
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        monkeypatch.setitem(REMOTE_CONFIG, "msh_dir", r"D:\msh")
        monkeypatch.setitem(REMOTE_CONFIG, "result_dir", r"D:\result")
        monkeypatch.setitem(REMOTE_CONFIG, "mpi_bin_dir", r"C:\mpi")
        monkeypatch.setitem(ENGINE_CONFIG, "solver_processor_count", 8)
        captured: dict[str, str | None] = {}

        class _SSH:
            def exec_background(
                self,
                command: str,
                flag_file: str,
                *,
                working_dir: str | None = None,
                interactive: bool = False,
            ) -> tuple[bool, str]:
                captured["command"] = command
                captured["flag_file"] = flag_file
                captured["working_dir"] = working_dir
                captured["interactive"] = str(interactive)
                return (True, "AutoFluid_solver")

        executor = RemoteExecutor(_StateRecorder(), lambda: _SSH(), threading.RLock())
        monkeypatch.setattr(executor, "sync_scripts", lambda workstation_id="default": True)

        assert executor.execute_solver(2) is True
        assert captured["working_dir"] == r"D:\working"
        assert captured["interactive"] == "True"
        assert "batch_solver_gen4.py" in str(captured["command"])
        assert '--working-dir "D:\\working"' in str(captured["command"])

    def test_wait_solver_completion_keeps_remote_task_for_postprocess(self, monkeypatch):
        """Solver 完成后保留计划任务，供同一 Fluent 会话继续后处理。"""
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        monkeypatch.setitem(REMOTE_CONFIG, "result_dir", r"D:\result")
        monkeypatch.setitem(ENGINE_CONFIG, "solver_timeout", 30)

        deleted: list[str] = []
        cleaned: list[tuple[str, str | None]] = []

        class _SSH:
            def check_remote_file(self, path: str) -> bool:
                return path in {
                    "D:/flags/solver_done_6.txt",
                    "D:/result/model_gen4_6.cas.h5",
                    "D:/result/model_gen4_6.dat.h5",
                }

            def delete_remote_file(self, path: str) -> bool:
                deleted.append(path)
                return True

            def cleanup_remote_task_entry(
                self,
                task_name: str,
                pid_file: str | None = None,
            ) -> bool:
                cleaned.append((task_name, pid_file))
                return True

        state = _StateRecorder()
        state.remote_tasks[(6, "solver")] = {
            "config_name": 6,
            "step_name": "solver",
            "task_name": "AutoFluid_solver_done_task",
            "flag_file": "D:/flags/solver_done_6.txt",
            "error_flag_file": "D:/flags/solver_done_6.txt.error",
            "pid_file": "D:/flags/autofluid_bg_solver_done.pid",
            "started_at": time.time(),
        }
        executor = RemoteExecutor(state, lambda: _SSH(), threading.RLock())
        executor._remote_tasks[6] = "AutoFluid_solver_done_task"

        assert executor.wait_solver_completion(6) is True
        assert deleted == [
            "D:/flags/solver_done_6.txt",
            "D:/flags/solver_progress_6.json",
        ]
        assert cleaned == []
        assert executor._remote_tasks[6] == "AutoFluid_solver_done_task"


class TestExecutePostprocess:
    """PostProcess 步骤测试（mock SSH）。"""

    def test_non_int_config_returns_false(self):
        executor = RemoteExecutor(_StateRecorder(), lambda: None, threading.RLock())
        assert executor.execute_postprocess("1") is False
        assert executor.execute_postprocess(1.5) is False

    def test_execute_postprocess_reuses_solver_scheduled_task(self, monkeypatch):
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")

        class _SSH:
            def exec_background(
                self,
                command: str,
                flag_file: str,
                *,
                working_dir: str | None = None,
                interactive: bool = False,
            ) -> tuple[bool, str]:
                raise AssertionError("postprocess must reuse the solver Fluent task")

        state = _StateRecorder()
        executor = RemoteExecutor(state, lambda: _SSH(), threading.RLock())
        executor._remember_remote_task(2, "solver", "AutoFluid_solver")

        assert executor.execute_postprocess(2) is True
        assert state.remote_tasks[(2, "postprocess")]["task_name"] == "AutoFluid_solver"
        assert state.remote_tasks[(2, "postprocess")]["flag_file"] == (
            "D:/flags/postprocess_done_2.txt"
        )

    def test_register_postprocess_reuses_persisted_solver_task_after_restart(self, monkeypatch):
        """Daemon 重启后仅凭 DB 中的 Solver 任务记录也能登记 PostProcess。"""
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")

        state = _StateRecorder()
        state.remote_tasks[(3, "solver")] = {
            "config_name": 3,
            "step_name": "solver",
            "task_name": "AutoFluid_solver_recovered",
            "flag_file": "D:/flags/solver_done_3.txt",
            "error_flag_file": "D:/flags/solver_done_3.txt.error",
            "pid_file": "D:/flags/autofluid_bg_solver_recovered.pid",
            "started_at": time.time(),
        }
        executor = RemoteExecutor(state, lambda: None, threading.RLock())

        assert executor.register_postprocess_from_solver(3) is True
        assert state.remote_tasks[(3, "postprocess")]["task_name"] == (
            "AutoFluid_solver_recovered"
        )
        assert state.remote_tasks[(3, "postprocess")]["flag_file"] == (
            "D:/flags/postprocess_done_3.txt"
        )
        assert state.remote_tasks[(3, "postprocess")]["error_flag_file"] == (
            "D:/flags/solver_done_3.txt.error"
        )

    def test_execute_postprocess_starts_standalone_task_when_solver_task_missing(self, monkeypatch):
        """Solver task 已清理时，PostProcess 应能独立启动恢复。"""
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        monkeypatch.setitem(REMOTE_CONFIG, "working_dir", r"D:\working")

        captured: dict[str, object] = {}

        class _SSH:
            def exec_background(
                self,
                command: str,
                flag_file: str,
                *,
                working_dir: str | None = None,
                interactive: bool = False,
            ) -> tuple[bool, str]:
                captured["command"] = command
                captured["flag_file"] = flag_file
                captured["working_dir"] = working_dir
                captured["interactive"] = interactive
                return True, "AutoFluid_postprocess_standalone"

        state = _StateRecorder()
        executor = RemoteExecutor(state, lambda: _SSH(), threading.RLock())
        monkeypatch.setattr(executor, "sync_scripts", lambda workstation_id="default": True)

        assert executor.execute_postprocess(5) is True
        assert "batch_postprocess_gen4.py" in str(captured["command"])
        assert captured["flag_file"] == "D:/flags/postprocess_done_5.txt"
        assert captured["working_dir"] == r"D:\working"
        assert captured["interactive"] is True
        assert state.remote_tasks[(5, "postprocess")]["task_name"] == (
            "AutoFluid_postprocess_standalone"
        )

    def test_wait_postprocess_completion_keeps_evidence_for_caller_cleanup(self, monkeypatch):
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        monkeypatch.setitem(ENGINE_CONFIG, "postprocess_timeout", 30)

        deleted: list[str] = []
        cleaned: list[tuple[str, str | None]] = []

        class _SSH:
            def check_remote_file(self, path: str) -> bool:
                return path == "D:/flags/postprocess_done_6.txt"

            def delete_remote_file(self, path: str) -> bool:
                deleted.append(path)
                return True

            def cleanup_remote_task_entry(
                self,
                task_name: str,
                pid_file: str | None = None,
            ) -> bool:
                cleaned.append((task_name, pid_file))
                return True

        state = _StateRecorder()
        state.remote_tasks[(6, "postprocess")] = {
            "config_name": 6,
            "step_name": "postprocess",
            "task_name": "AutoFluid_postprocess_done_task",
            "flag_file": "D:/flags/postprocess_done_6.txt",
            "error_flag_file": "D:/flags/postprocess_done_6.txt.error",
            "pid_file": "D:/flags/autofluid_bg_postprocess_done.pid",
            "started_at": time.time(),
        }
        executor = RemoteExecutor(state, lambda: _SSH(), threading.RLock())
        executor._remember_remote_task(6, "postprocess", "AutoFluid_postprocess_done_task")

        assert executor.wait_postprocess_completion(6) is True
        assert deleted == []
        assert cleaned == []
        assert state.remote_tasks[(6, "postprocess")]["task_name"] == (
            "AutoFluid_postprocess_done_task"
        )

    def test_wait_postprocess_completion_returns_false_on_error_flag(self, monkeypatch):
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        monkeypatch.setitem(ENGINE_CONFIG, "postprocess_timeout", 30)

        deleted: list[str] = []

        class _SSH:
            def check_remote_file(self, path: str) -> bool:
                return path == "D:/flags/postprocess_done_4.txt.error"

            def delete_remote_file(self, path: str) -> bool:
                deleted.append(path)
                return True

            def cleanup_remote_task_entry(
                self,
                task_name: str,
                pid_file: str | None = None,
            ) -> bool:
                return True

        state = _StateRecorder()
        state.remote_tasks[(4, "postprocess")] = {
            "config_name": 4,
            "step_name": "postprocess",
            "task_name": "AutoFluid_postprocess_error_task",
            "flag_file": "D:/flags/postprocess_done_4.txt",
            "error_flag_file": "D:/flags/postprocess_done_4.txt.error",
            "started_at": time.time(),
        }
        executor = RemoteExecutor(state, lambda: _SSH(), threading.RLock())

        assert executor.wait_postprocess_completion(4) is False
        assert deleted == ["D:/flags/postprocess_done_4.txt.error"]

    def test_wait_postprocess_completion_detects_solver_wrapper_error_flag(
        self,
        monkeypatch,
    ):
        """同一 Solver 会话内后处理失败会由 wrapper 写入 solver .error。"""
        monkeypatch.setitem(REMOTE_CONFIG, "flag_dir", r"D:\flags")
        monkeypatch.setitem(ENGINE_CONFIG, "postprocess_timeout", 30)

        checked: list[str] = []
        deleted: list[str] = []

        class _SSH:
            def check_remote_file(self, path: str) -> bool:
                checked.append(path)
                return path == "D:/flags/solver_done_2.txt.error"

            def delete_remote_file(self, path: str) -> bool:
                deleted.append(path)
                return True

            def cleanup_remote_task_entry(
                self,
                task_name: str,
                pid_file: str | None = None,
            ) -> bool:
                return True

        state = _StateRecorder()
        state.remote_tasks[(2, "postprocess")] = {
            "config_name": 2,
            "step_name": "postprocess",
            "task_name": "AutoFluid_solver_wrapper_task",
            "flag_file": "D:/flags/postprocess_done_2.txt",
            "error_flag_file": "D:/flags/solver_done_2.txt.error",
            "started_at": time.time(),
        }
        executor = RemoteExecutor(state, lambda: _SSH(), threading.RLock())

        assert executor.wait_postprocess_completion(2) is False
        assert checked == ["D:/flags/solver_done_2.txt.error"]
        assert deleted == ["D:/flags/solver_done_2.txt.error"]
