"""Adapter tests: legacy overlay, SW/SC wrappers, Fluent command builders."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

from autofluid.adapters.fluent import (
    FluentMeshingExecutor,
    FluentPostprocessExecutor,
    FluentSolverExecutor,
)
from autofluid.adapters.legacy import legacy_overlay
from autofluid.adapters.solidworks import SolidWorksAdapter
from autofluid.adapters.spaceclaim import SpaceClaimAdapter
from autofluid.agent.context import ExecutorOutcome, JobContext


def make_ctx(tmp_path: Path, **overrides) -> JobContext:
    defaults = dict(
        job_id="job1",
        attempt_no=1,
        generation=0,
        config_key="7",
        config_params={"p1": 1.0},
        stage_name="test",
        executor="test",
        stage_params={},
        worker_params={},
        paths={},
        inputs=[],
        expected_outputs={},
        timeout_seconds=60.0,
    )
    defaults.update(overrides)
    return JobContext(**defaults)  # type: ignore[arg-type]


def _ocar_paths(tmp_path: Path) -> dict[str, str]:
    return {
        "working_dir": str(tmp_path / "working"),
        "scripts_dir": str(tmp_path / "scripts"),
        "ref_files_dir": str(tmp_path / "ref"),
        "scdoc_dir": str(tmp_path / "scdoc"),
        "msh_dir": str(tmp_path / "msh"),
        "result_dir": str(tmp_path / "case"),
        "animation_dir": str(tmp_path / "animation"),
        "flag_dir": str(tmp_path / "flags"),
        "conda_env": "pyfluent",
        "conda_exe": "C:/ProgramData/anaconda3/Scripts/conda.exe",
        "fluent_path": "D:/ANSYS/fluent.exe",
        "mpi_bin_dir": "D:/ANSYS/mpi/bin",
        "postprocess_output_dir": str(tmp_path / "postprocess"),
        "postprocess_animation_dir": str(tmp_path / "animation"),
        "postprocess_metrics_dir": str(tmp_path / "metrics"),
    }


def test_legacy_overlay_injects_and_restores() -> None:
    from engine import config as legacy

    original_local = dict(legacy.LOCAL_PATHS)
    original_patterns = dict(legacy.STEP_FILE_PATTERNS)
    with legacy_overlay(
        paths={"step_dir": "C:/tmp/step", "sw_exe": "C:/sw.exe"},
        params={"sc_timeout": 123, "sw_visible": False},
        patterns={"sw": "x_{config}.step"},
    ):
        assert legacy.LOCAL_PATHS["step_dir"] == "C:/tmp/step"
        assert legacy.ENGINE_CONFIG["sc_timeout"] == 123
        assert legacy.ENGINE_CONFIG["sw_visible"] is False
        assert legacy.OPERATION_TIMEOUTS["sc_timeout"] == 123
        assert legacy.STEP_FILE_PATTERNS["sw"] == "x_{config}.step"
        assert legacy.get_step_filename("sw", "4") == "x_4.step"
    assert legacy.LOCAL_PATHS == original_local
    assert legacy.STEP_FILE_PATTERNS == original_patterns
    assert legacy.ENGINE_CONFIG["sc_timeout"] == 300


def test_solidworks_adapter_wraps_domain_executor(monkeypatch, tmp_path) -> None:
    import executor.sw_executor as sw_module

    instances: list[object] = []

    class FakeSW:
        result = True

        def __init__(self, state):
            self.state = state
            self.last_error = ""
            self.calls: list[str] = []
            instances.append(self)

        def set_control_events(self, paused, stopped):
            self.events = (paused, stopped)

        def do_first_cleanup(self):
            self.calls.append("first")

        def export_sw_per_config(self, config_key):
            from engine import config as legacy

            self.calls.append(f"export:{config_key}")
            self.captured = (dict(legacy.LOCAL_PATHS), dict(legacy.STEP_FILE_PATTERNS))
            if not FakeSW.result:
                self.last_error = "设计表校验失败"
            return FakeSW.result

        def disconnect_sw_cached(self):
            self.calls.append("disconnect")

        def shutdown_all(self):
            self.calls.append("shutdown")

    monkeypatch.setattr(sw_module, "SWExecutor", FakeSW)
    adapter = SolidWorksAdapter()
    expected = {"step": r"C:\out\model_gen4.SLDPRT_7.step"}
    ctx = make_ctx(
        tmp_path,
        config_key="7",
        paths={"step_dir": "C:/out", "sw_model": "C:/m.SLDPRT", "excel": "C:/t.xlsx"},
        worker_params={"sw_visible": False, "sw_macro_timeout": 600},
        expected_outputs=expected,
        output_templates={"step": "{paths.step_dir}/model_gen4.SLDPRT_{config}.step"},
    )
    outcome = adapter.run(ctx)
    assert outcome.success
    sw = instances[0]
    assert "export:7" in sw.calls  # type: ignore[attr-defined]
    local, patterns = sw.captured  # type: ignore[attr-defined]
    assert local["step_dir"] == "C:/out"
    assert patterns["sw"] == "model_gen4.SLDPRT_{config}.step"

    FakeSW.result = False
    outcome = adapter.run(ctx)
    assert not outcome.success
    assert outcome.error == "设计表校验失败"
    assert "disconnect" in sw.calls  # type: ignore[attr-defined]

    ctx.cancel_event.set()
    FakeSW.result = True
    outcome = adapter.run(ctx)
    assert outcome.cancelled
    adapter.shutdown()
    assert "shutdown" in sw.calls  # type: ignore[attr-defined]


def test_spaceclaim_adapter_wraps_domain_pool(monkeypatch, tmp_path) -> None:
    import engine.sc_process_pool as sc_module

    instances: list[object] = []

    class FakePool:
        result = True

        def __init__(self):
            self.last_error = ""
            self.calls: list[str] = []
            instances.append(self)

        def run_config(self, config_key, paused_event=None, stopped_event=None):
            from engine import config as legacy

            self.calls.append(f"run:{config_key}")
            self.captured = dict(legacy.STEP_FILE_PATTERNS)
            if not FakePool.result:
                self.last_error = "SC 转换失败"
            return FakePool.result

        def shutdown_all(self):
            self.calls.append("shutdown")

    monkeypatch.setattr(sc_module, "SCProcessPool", FakePool)
    adapter = SpaceClaimAdapter()
    ctx = make_ctx(
        tmp_path,
        config_key="3",
        paths={"step_dir": "C:/step", "scdoc_dir": "C:/scdoc"},
        expected_outputs={"scdoc": r"C:\scdoc\model_gen4_3.scdoc"},
        output_templates={"scdoc": "{paths.scdoc_dir}/model_gen4_{config}.scdoc"},
    )
    outcome = adapter.run(ctx)
    assert outcome.success
    pool = instances[0]
    assert pool.captured["sc"] == "model_gen4_{config}.scdoc"  # type: ignore[attr-defined]
    assert "run:3" in pool.calls  # type: ignore[attr-defined]

    FakePool.result = False
    outcome = adapter.run(ctx)
    assert not outcome.success and outcome.error == "SC 转换失败"
    adapter.shutdown()
    assert "shutdown" in pool.calls  # type: ignore[attr-defined]


def _patch_process(monkeypatch, executor, outcome=None):
    captured: dict[str, object] = {}

    def fake_run_process(ctx, command, *, cwd, progress_file=None):
        captured["command"] = command
        captured["cwd"] = cwd
        captured["progress_file"] = progress_file
        return outcome or ExecutorOutcome(True, 0, "")

    monkeypatch.setattr(executor, "_run_process", fake_run_process)
    return captured


def test_fluent_meshing_command(monkeypatch, tmp_path) -> None:
    executor = FluentMeshingExecutor()
    captured = _patch_process(monkeypatch, executor)
    paths = _ocar_paths(tmp_path)
    ctx = make_ctx(
        tmp_path,
        executor="fluent_meshing",
        paths=paths,
        worker_params={"meshing_processor_count": 12},
        inputs=[{"kind": "scdoc", "name": "model_gen4_7.scdoc", "target": "x"}],
    )
    outcome = executor.run(ctx)
    assert outcome.success
    command = captured["command"]
    assert isinstance(command, list)
    joined = " ".join(str(part) for part in command)
    assert "batch_meshing_gen4.py" in joined
    assert "--scdoc-name model_gen4_7.scdoc" in joined
    assert "--processor-count 12" in joined
    assert command[0] == "C:/ProgramData/anaconda3/Scripts/conda.exe"
    assert captured["cwd"] == paths["working_dir"]


def test_fluent_solver_and_postprocess_commands(monkeypatch, tmp_path) -> None:
    paths = _ocar_paths(tmp_path)
    worker_params = {
        "solver_processor_count": 32,
        "solver_iteration_count": 250,
        "exit_to_throat_area_ratio": 6.5,
        "cstar_reference": 1800.0,
    }
    solver = FluentSolverExecutor()
    captured = _patch_process(monkeypatch, solver)
    ctx = make_ctx(
        tmp_path,
        executor="fluent_solver",
        paths=paths,
        worker_params=worker_params,
    )
    outcome = solver.run(ctx)
    assert outcome.success
    joined = " ".join(str(part) for part in captured["command"])
    assert "batch_solver_gen4.py" in joined
    assert "--processor-count 32" in joined
    assert "--iterate-count 250" in joined
    assert "--metrics-exit-to-throat-area-ratio 6.5" in joined
    assert "solver_progress_7.json" in joined
    assert str(captured["progress_file"]).endswith("solver_progress_7.json")
    assert Path(paths["flag_dir"]).is_dir()

    post = FluentPostprocessExecutor()
    captured2 = _patch_process(monkeypatch, post)
    ctx.executor = "fluent_postprocess"
    outcome = post.run(ctx)
    assert outcome.success
    joined2 = " ".join(str(part) for part in captured2["command"])
    assert "batch_postprocess_gen4.py" in joined2
    assert "postprocess_done_7.txt" in joined2
    assert "--case-dir" in joined2


def test_fluent_executor_reports_config_errors(monkeypatch, tmp_path) -> None:
    executor = FluentMeshingExecutor()
    _patch_process(monkeypatch, executor)
    paths = _ocar_paths(tmp_path)
    ctx = make_ctx(tmp_path, config_key="not-an-int", paths=paths, inputs=[{"kind": "scdoc", "name": "a"}])
    outcome = executor.run(ctx)
    assert not outcome.success
    assert "整数构型编号" in outcome.error

    ctx2 = make_ctx(tmp_path, paths={}, inputs=[{"kind": "scdoc", "name": "a"}])
    outcome = executor.run(ctx2)
    assert not outcome.success
    assert "paths.conda_exe" in outcome.error

    ctx3 = make_ctx(tmp_path, paths=paths, inputs=[])
    outcome = executor.run(ctx3)
    assert not outcome.success
    assert "scdoc" in outcome.error


def test_fluent_process_supervision(tmp_path) -> None:
    base = FluentMeshingExecutor()
    logs: list[tuple[str, str]] = []
    ctx = make_ctx(
        tmp_path,
        log=lambda stream, text: logs.append((stream, text)),
    )
    outcome = base._run_process(
        ctx,
        [sys.executable, "-u", "-c", "print('hello-out')"],
        cwd=str(tmp_path),
    )
    assert outcome.success
    assert any("hello-out" in text for _stream, text in logs)

    ctx2 = make_ctx(tmp_path)
    outcome2 = base._run_process(
        ctx2,
        [sys.executable, "-u", "-c", "import sys; sys.exit(3)"],
        cwd=str(tmp_path),
    )
    assert not outcome2.success
    assert outcome2.exit_code == 3

    ctx3 = make_ctx(tmp_path)
    results: list[ExecutorOutcome] = []

    def run_sleep() -> None:
        results.append(
            base._run_process(
                ctx3,
                [sys.executable, "-u", "-c", "import time; time.sleep(30)"],
                cwd=str(tmp_path),
            )
        )

    thread = threading.Thread(target=run_sleep)
    thread.start()
    deadline = time.time() + 5.0
    while time.time() < deadline and not ctx3._processes:
        time.sleep(0.05)
    assert ctx3._processes
    ctx3.cancel_event.set()
    ctx3.kill_processes()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert results and results[0].cancelled
