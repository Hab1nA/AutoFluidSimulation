"""Adapter tests: legacy overlay, SW/SC wrappers, Fluent command builders."""
from __future__ import annotations
from pathlib import Path
from autofluid.adapters.fluent import FluentMeshingExecutor, FluentPostprocessExecutor, FluentSolverExecutor
from autofluid.adapters.legacy import legacy_overlay
from autofluid.adapters.solidworks import SolidWorksAdapter
from autofluid.adapters.spaceclaim import SpaceClaimAdapter
from autofluid.agent.context import ExecutorOutcome, JobContext
def make_ctx(tmp_path, **overrides):
    data = dict(job_id="job1", attempt_no=1, generation=0, config_key="7", config_params={"p1": 1.0}, stage_name="test", executor="test", stage_params={}, worker_params={}, paths={}, inputs=[], expected_outputs={}, timeout_seconds=60.0)
    data.update(overrides)
    return JobContext(**data)
def _ocar_paths(tmp_path):
    names = ("working_dir", "scripts_dir", "ref_files_dir", "scdoc_dir", "msh_dir", "result_dir", "animation_dir", "flag_dir", "postprocess_output_dir", "postprocess_animation_dir", "postprocess_metrics_dir")
    paths = {name: str(tmp_path / name) for name in names}
    paths.update(conda_env="pyfluent", conda_exe="C:/ProgramData/anaconda3/Scripts/conda.exe", fluent_path="D:/ANSYS/fluent.exe", mpi_bin_dir="D:/ANSYS/mpi/bin")
    return paths
def test_legacy_overlay_injects_and_restores():
    from engine import config as legacy
    original_local, original_patterns = dict(legacy.LOCAL_PATHS), dict(legacy.STEP_FILE_PATTERNS)
    with legacy_overlay(paths={"step_dir": "C:/tmp/step", "sw_exe": "C:/sw.exe"}, params={"sc_timeout": 123, "sw_visible": False}, patterns={"sw": "x_{config}.step"}):
        assert legacy.LOCAL_PATHS["step_dir"] == "C:/tmp/step" and legacy.ENGINE_CONFIG["sc_timeout"] == 123
        assert legacy.ENGINE_CONFIG["sw_visible"] is False and legacy.OPERATION_TIMEOUTS["sc_timeout"] == 123
        assert legacy.STEP_FILE_PATTERNS["sw"] == "x_{config}.step" and legacy.get_step_filename("sw", "4") == "x_4.step"
    assert legacy.LOCAL_PATHS == original_local and legacy.STEP_FILE_PATTERNS == original_patterns and legacy.ENGINE_CONFIG["sc_timeout"] == 300
def test_solidworks_adapter_wraps_domain_executor(monkeypatch, tmp_path):
    import executor.sw_executor as sw_module
    instances = []
    class FakeSW:
        result = True
        def __init__(self, state): self.state, self.calls, self.last_error, _ = state, [], "", instances.append(self)
        def set_control_events(self, paused, stopped): self.events = (paused, stopped)
        def do_first_cleanup(self): self.calls.append("first")
        def disconnect_sw_cached(self): self.calls.append("disconnect")
        def shutdown_all(self): self.calls.append("shutdown")
        def export_sw_per_config(self, key):
            from engine import config as legacy
            self.calls.append(f"export:{key}")
            self.captured = (dict(legacy.LOCAL_PATHS), dict(legacy.STEP_FILE_PATTERNS))
            self.last_error = "" if FakeSW.result else "设计表校验失败"
            return FakeSW.result
    monkeypatch.setattr(sw_module, "SWExecutor", FakeSW)
    adapter = SolidWorksAdapter()
    ctx = make_ctx(tmp_path, config_key="7", paths={"step_dir": "C:/out", "sw_model": "C:/m.SLDPRT", "excel": "C:/t.xlsx"}, worker_params={"sw_visible": False, "sw_macro_timeout": 600}, expected_outputs={"step": r"C:\out\model_gen4.SLDPRT_7.step"}, output_templates={"step": "{paths.step_dir}/model_gen4.SLDPRT_{config}.step"})
    outcome = adapter.run(ctx)
    sw = instances[0]
    assert outcome.success and "export:7" in sw.calls
    local, patterns = sw.captured
    assert local["step_dir"] == "C:/out" and patterns["sw"] == "model_gen4.SLDPRT_{config}.step"
    FakeSW.result = False
    outcome = adapter.run(ctx)
    assert not outcome.success and outcome.error == "设计表校验失败" and "disconnect" in sw.calls
    ctx.cancel_event.set()
    FakeSW.result = True
    assert adapter.run(ctx).cancelled
    adapter.shutdown()
    assert "shutdown" in sw.calls
def test_spaceclaim_adapter_wraps_domain_pool(monkeypatch, tmp_path):
    import engine.sc_process_pool as sc_module
    instances = []
    class FakePool:
        result = True
        def __init__(self): self.calls, self.last_error, _ = [], "", instances.append(self)
        def shutdown_all(self): self.calls.append("shutdown")
        def run_config(self, key, paused_event=None, stopped_event=None):
            from engine import config as legacy
            self.calls.append(f"run:{key}")
            self.captured = dict(legacy.STEP_FILE_PATTERNS)
            self.last_error = "" if FakePool.result else "SC 转换失败"
            return FakePool.result
    monkeypatch.setattr(sc_module, "SCProcessPool", FakePool)
    adapter = SpaceClaimAdapter()
    ctx = make_ctx(tmp_path, config_key="3", paths={"step_dir": "C:/step", "scdoc_dir": "C:/scdoc"}, expected_outputs={"scdoc": r"C:\scdoc\model_gen4_3.scdoc"}, output_templates={"scdoc": "{paths.scdoc_dir}/model_gen4_{config}.scdoc"})
    outcome = adapter.run(ctx)
    pool = instances[0]
    assert outcome.success and pool.captured["sc"] == "model_gen4_{config}.scdoc" and "run:3" in pool.calls
    FakePool.result = False
    outcome = adapter.run(ctx)
    assert not outcome.success and outcome.error == "SC 转换失败"
    adapter.shutdown()
    assert "shutdown" in pool.calls
def _fake_run(monkeypatch, executor):
    captured = {}
    def fake_run_process(ctx, command, *, cwd, progress_file=None):
        captured.update(command=command, cwd=cwd, progress_file=progress_file)
        return ExecutorOutcome(True, 0, "")
    monkeypatch.setattr(executor, "_run_process", fake_run_process)
    return captured
def test_fluent_command_builders(monkeypatch, tmp_path):
    paths = _ocar_paths(tmp_path)
    meshing = FluentMeshingExecutor()
    captured = _fake_run(monkeypatch, meshing)
    ctx = make_ctx(tmp_path, executor="fluent_meshing", paths=paths, worker_params={"meshing_processor_count": 12}, inputs=[{"kind": "scdoc", "name": "model_gen4_7.scdoc", "target": "x"}])
    assert meshing.run(ctx).success
    joined = " ".join(str(part) for part in captured["command"])
    assert "batch_meshing_gen4.py" in joined and "--scdoc-name model_gen4_7.scdoc" in joined and "--processor-count 12" in joined
    assert captured["command"][0] == "C:/ProgramData/anaconda3/Scripts/conda.exe" and Path(captured["cwd"]).parent == Path(paths["working_dir"]) and "meshing_7_a1" in captured["cwd"]
    solver = FluentSolverExecutor()
    captured = _fake_run(monkeypatch, solver)
    ctx.executor = "fluent_solver"
    ctx.worker_params = {"solver_processor_count": 32, "solver_iteration_count": 250, "exit_to_throat_area_ratio": 6.5, "cstar_reference": 1800.0}
    assert solver.run(ctx).success
    joined = " ".join(str(part) for part in captured["command"])
    assert "batch_solver_gen4.py" in joined and "--processor-count 32" in joined and "--iterate-count 250" in joined
    assert "--metrics-exit-to-throat-area-ratio 6.5" in joined and "solver_progress_7.json" in joined
    assert str(captured["progress_file"]).endswith("solver_progress_7.json") and Path(paths["flag_dir"]).is_dir()
    post = FluentPostprocessExecutor()
    captured = _fake_run(monkeypatch, post)
    ctx.executor = "fluent_postprocess"
    assert post.run(ctx).success
    joined = " ".join(str(part) for part in captured["command"])
    assert "batch_postprocess_gen4.py" in joined and "postprocess_done_7.txt" in joined and "--case-dir" in joined
def test_fluent_config_errors(monkeypatch, tmp_path):
    executor = FluentMeshingExecutor()
    _fake_run(monkeypatch, executor)
    paths = _ocar_paths(tmp_path)
    assert "整数构型编号" in executor.run(make_ctx(tmp_path, config_key="not-an-int", paths=paths, inputs=[{"kind": "scdoc", "name": "a"}])).error
    assert "paths.conda_exe" in executor.run(make_ctx(tmp_path, paths={}, inputs=[{"kind": "scdoc", "name": "a"}])).error
    assert "scdoc" in executor.run(make_ctx(tmp_path, paths=paths, inputs=[])).error

def test_fluent_cleanup_pid_discovery_and_kill_hook(tmp_path):
    from autofluid.adapters import fluent as fluent_mod
    (tmp_path / "cleanup-fluent-X-1.bat").write_text('if /i "%LOCALHOST%"=="X" (%KILL_CMD% 111)\n', encoding="utf-8")
    (tmp_path / "fluent-20260101-010101-222.trn").write_text("", encoding="utf-8")
    assert fluent_mod._fluent_pids(str(tmp_path)) == {111, 222}
    ctx = make_ctx(tmp_path)
    called: list[int] = []
    ctx.add_kill_hook(lambda: called.append(1))
    ctx.kill_processes()
    assert called == [1]
