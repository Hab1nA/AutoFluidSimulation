"""Core schema/state machine/table/pipeline, SQLite store and legacy migrations."""
from __future__ import annotations
import sqlite3
import pytest
from pydantic import ValidationError
from autofluid.core.config import (
    AutoFluidConfig, PipelineConfig, StageConfig, TableSettings, config_schema_fields,
    config_to_dict, is_valid_token, load_config, resolve_agent_token,
    resolve_api_token, save_config, set_value_at_path,
)
from autofluid.core.models import ALLOWED_TRANSITIONS, InvalidTransition, JobStatus, is_terminal, validate_transition
from autofluid.core.pipeline import PipelineDefinition, PipelineError, basename, normalize_path, render_template
from autofluid.core.table import TableError, read_table
from autofluid.migrate_config import migrate_legacy_config
from autofluid.migrate_legacy import migrate_legacy_db
from autofluid.store.database import SQLiteStore
from tests.autofluid_helpers import chain, make_config
from utils.excel_reader import read_model_configs_from_bytes
def test_state_machine_allows_only_declared_transitions():
    for src in JobStatus:
        for dst in JobStatus:
            if dst in ALLOWED_TRANSITIONS[src]:
                validate_transition("j", src.value, dst.value)
            else:
                with pytest.raises(InvalidTransition):
                    validate_transition("j", src.value, dst.value)
    assert all(is_terminal(s) for s in ("succeeded", "failed", "cancelled")) and not is_terminal("pending")
    for status in ("succeeded", "failed", "cancelled"):
        validate_transition("j", status, "pending")
    validate_transition("j", "pending", "running")
    validate_transition("j", "running", "pending")
def test_config_rejects_bad_schema():
    with pytest.raises(ValidationError):
        AutoFluidConfig.model_validate({"daemon": {"unknown_key": 1}})
    bad = [
        {"stages": [{"name": "a", "executor": "x", "depends_on": ["b"]}, {"name": "b", "executor": "x", "depends_on": ["a"]}]},
        [{"name": "a", "executor": "x", "depends_on": ["missing"]}],
        {"stages": [{"name": "a", "executor": "x"}, {"name": "a", "executor": "y"}]},
    ]
    for payload in bad:
        with pytest.raises(ValidationError):
            PipelineConfig.model_validate(payload)
    for model, payload in (
        (StageConfig, {"name": "a", "executor": "x", "batch_barrier": "a"}),
        (TableSettings, {"source": "x.csv", "key_column": 1, "columns": [{"name": "a", "column": 1}]}),
        (TableSettings, {"source": "x.csv", "key_column": 1, "columns": [{"name": "a", "column": 2}, {"name": "a", "column": 3}]}),
    ):
        with pytest.raises(ValidationError):
            model.model_validate(payload)
def test_config_roundtrip_env_tokens_schema_and_paths(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    assert is_valid_token(config, None)  # open dev mode
    path = tmp_path / "config.toml"
    save_config(config, str(path))
    loaded = load_config(str(path))
    assert "workers" in path.read_text(encoding="utf-8") and loaded.pipeline.id == "test" and loaded.workers[0].paths["out"] == config.workers[0].paths["out"]
    monkeypatch.setenv("AUTOFLUID_DATA_DIR", str(tmp_path / "od"))
    monkeypatch.setenv("AUTOFLUID_LOG_DIR", str(tmp_path / "ol"))
    monkeypatch.setenv("AUTOFLUID_API_TOKEN", "api-secret")
    overridden = load_config(str(path))
    assert (overridden.daemon.data_dir, overridden.daemon.log_dir) == (str(tmp_path / "od"), str(tmp_path / "ol"))
    assert resolve_api_token(overridden) == "api-secret" and is_valid_token(overridden, "api-secret") and not is_valid_token(overridden, "bad")
    config = config.model_copy(update={"workers": [config.workers[0].model_copy(update={"token": "ws"})]})
    assert is_valid_token(config, "ws") and not is_valid_token(config, "wrong")
    monkeypatch.setenv("AUTOFLUID_AGENT_TOKEN_W1", "env-secret")
    assert resolve_agent_token(config, "w1") == "env-secret" and is_valid_token(config, "env-secret")
    data = config_to_dict(config)
    fields = {field["path"]: field for field in config_schema_fields(config)}
    assert (fields["daemon.listen"]["type"], fields["workers.0.max_jobs"]["value"]) == ("string", 1)
    assert fields["pipeline.stages.0.outputs.out"]["value"] == "{paths.out}/{config}.out"
    set_value_at_path(data, "daemon.listen", "127.0.0.1:9999")
    set_value_at_path(data, "workers.0.max_jobs", 3)
    set_value_at_path(data, "workers.0.paths.new_key", "value")
    updated = AutoFluidConfig.model_validate(data)
    assert (updated.daemon.listen, updated.workers[0].max_jobs, updated.workers[0].paths["new_key"]) == ("127.0.0.1:9999", 3, "value")
    with pytest.raises(ValueError):
        set_value_at_path(data, "workers.10.max_jobs", 2)
def test_table_reader_csv_xlsx_and_errors(tmp_path):
    path = tmp_path / "table.csv"
    path.write_text("key,p_float,p_int,p_str\ncfg-a,1.5,2,hello\n3,4,5,world\n", encoding="utf-8")
    spec = TableSettings.model_validate({"source": str(path), "header_rows": 1, "key_column": 1, "columns": [
        {"name": "f", "column": 2, "type": "float"}, {"name": "i", "column": 3, "type": "int"}, {"name": "s", "column": 4, "type": "str"},
    ]})
    data = read_table(spec, str(tmp_path))
    assert data.configs == {"cfg-a": {"f": 1.5, "i": 2, "s": "hello"}, "3": {"f": 4.0, "i": 5, "s": "world"}} and len(data.table_hash) == 64
    for name, text in (("bad.csv", "key,a\n1,not-a-number\n"), ("empty.csv", "key,a\n"), ("dup.csv", "key,a\n1,1\n1,2\n")):
        bad = tmp_path / name
        bad.write_text(text, encoding="utf-8")
        with pytest.raises(TableError):
            read_table(spec.model_copy(update={"source": str(bad)}), str(tmp_path))
    openpyxl = pytest.importorskip("openpyxl")
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    for row in (["title"], ["key", "a", "b", "c", "d", "e", "f"], [10, 1.25, 10.0, 1, 2, 3, 4], [None] * 7, [11, 2.5, 20.0, 5, 6, 7, 8]):
        sheet.append(row)
    xlsx = tmp_path / "table.xlsx"
    workbook.save(xlsx)
    xspec = TableSettings.model_validate({"source": str(xlsx), "header_rows": 2, "key_column": 1, "columns": [{"name": "a", "column": 2}, {"name": "b", "column": 3, "type": "str"}]})
    assert read_table(xspec, str(tmp_path)).configs == {"10": {"a": 1.25, "b": "10"}, "11": {"a": 2.5, "b": "20"}}
    parsed = read_model_configs_from_bytes(xlsx.read_bytes())
    assert set(parsed) == {"10", "11"} and len(parsed["10"]) == 6
def test_pipeline_order_downstream_barrier_and_templates():
    pipeline = PipelineConfig.model_validate({"id": "p", "stages": [
        {"name": "sw", "executor": "solidworks"},
        {"name": "sc", "executor": "spaceclaim", "depends_on": ["sw"]},
        {"name": "meshing", "executor": "m", "depends_on": ["sc"]},
        {"name": "solver", "executor": "s", "depends_on": ["meshing"], "batch_barrier": "meshing",
         "inputs": {"scdoc": "{paths.scdoc_dir}/{artifact_name}"}, "outputs": {"case": "{paths.result_dir}/{config}.cas.h5"}},
    ]})
    definition = PipelineDefinition(pipeline)
    assert definition.order == ["sw", "sc", "meshing", "solver"]
    assert definition.downstream("sw") == ("sc", "meshing", "solver") and definition.dependencies("solver") == frozenset({"meshing"})
    paths = {"scdoc_dir": r"D:\work\scdoc", "result_dir": r"D:\work\case"}
    stage = definition.stages["solver"]
    assert definition.render_outputs(stage, "7", paths) == {"case": r"D:\work\case/7.cas.h5"}
    assert definition.render_input_target(stage.inputs["scdoc"], config_key="7", paths=paths, artifact_name="7.scdoc") == r"D:\work\scdoc/7.scdoc"
    with pytest.raises(PipelineError):
        render_template("{paths.missing}", config_key="1", paths=paths)
    assert basename(r"D:\work\a\b.scdoc") == "b.scdoc" and normalize_path(r"D:\work\a//b") == "D:/work/a/b"
def test_store_run_lease_transition_artifacts_events_and_migration(tmp_path):
    store = SQLiteStore(str(tmp_path / "state.db"))
    try:
        created = store.create_run(
            pipeline_id="p", pipeline_snapshot="{}", table_hash="hash",
            configs={"1": {"p1": 1.0}, "2": {"p1": 2.0}}, stage_names=["s1", "s2"], now=100.0,
        )
        run_id, job_id = created["run"]["run_id"], created["jobs"][0]["job_id"]
        assert store.get_latest_run()["run_id"] == run_id and store.count_configs(run_id) == 2
        assert len(store.get_jobs(run_id=run_id)) == 4 and store.status_counts(run_id) == {"s1": {"pending": 2}, "s2": {"pending": 2}}
        assert store.get_configs(run_id)[0]["params"] == {"p1": 1.0}
        leased = store.lease_job(job_id, worker_id="w1", lease_expires_at=200.0, expected_outputs={"x": "/o/1.x"}, now=110.0)
        assert (leased["status"], leased["attempt_no"], leased["lease_owner"]) == ("running", 1, "w1")
        assert store.get_open_attempt(job_id)["expected_json"] == {"x": "/o/1.x"}
        with pytest.raises(InvalidTransition):
            store.lease_job(job_id, worker_id="w1", lease_expires_at=200.0, expected_outputs={}, now=111.0)
        store.upsert_worker("w1", hostname="host", version="1", capabilities=["calc"], connected=True, now=100.0)
        assert store.count_running_for_worker("w1") == 1 and store.extend_leases("w1", 400.0, now=150.0) == [job_id]
        assert store.get_job(job_id)["lease_expires_at"] == 400.0 and store.list_expired_leases(now=399.0) == []
        store.set_worker_connected("w1", False, now=151.0)
        assert store.get_worker("w1")["connected"] is False and store.get_worker("w1")["capabilities"] == ["calc"]
        done = store.transition(job_id, "succeeded", now=120.0)
        assert done["status"] == "succeeded" and done["lease_owner"] is None and store.get_open_attempt(job_id) is None
        with pytest.raises(InvalidTransition):
            store.transition(job_id, "running", now=121.0)
        assert store.finish_open_attempt(job_id, exit_code=1, now=121.0) == 0
        artifact = store.add_artifact(job_id, 1, kind="x", name="1.x", location="agent://w1/o/1.x", size=5, sha256="a" * 64)
        assert artifact["kind"] == "x" and store.find_artifact(run_id, "1", "x")["name"] == "1.x"
        event = store.append_event("job.state_changed", job_id=job_id, from_status="pending", to_status="running", payload={"k": 1})
        assert event["event_id"] == 1 and store.get_events(after_id=0)[0]["payload"] == {"k": 1} and store.get_events(after_id=1) == [] and store.max_event_id() == 1
        assert store.bump_generation(job_id, now=203.0) == 1
        migrated = store.migrate_job_status(job_id, "succeeded", result_json='{"migrated": true}', now=204.0)
        assert migrated["status"] == "succeeded" and migrated["generation"] == 1
        with pytest.raises(ValueError):
            store.migrate_job_status(job_id, "bogus")
    finally:
        store.close()
def _legacy_db(tmp_path) -> str:
    path = tmp_path / "pipeline_state_legacy.db"
    connection = sqlite3.connect(path)
    connection.executescript("CREATE TABLE configs (config_name INTEGER PRIMARY KEY, param1 REAL, param2 REAL, param3 REAL, param4 REAL); CREATE TABLE steps (config_name INTEGER, step_name TEXT, status TEXT, retry_count INTEGER, error_message TEXT); INSERT INTO configs VALUES (1,0.1,0.2,0.3,0.4); INSERT INTO configs VALUES (2,1.1,1.2,1.3,1.4); INSERT INTO steps VALUES (1,'sw','Completed',0,''); INSERT INTO steps VALUES (1,'sc','Completed',0,''); INSERT INTO steps VALUES (1,'transfer','Completed',0,''); INSERT INTO steps VALUES (1,'meshing','Completed',0,''); INSERT INTO steps VALUES (1,'solver','Completed',0,''); INSERT INTO steps VALUES (1,'postprocess','Error',2,'metrics failed'); INSERT INTO steps VALUES (2,'sw','Completed',0,''); INSERT INTO steps VALUES (2,'sc','Running',1,''); INSERT INTO steps VALUES (2,'meshing','Waiting',0,'');")
    connection.commit()
    connection.close()
    return str(path)
def test_migrate_legacy_db_dry_run_apply_and_terminal_run(tmp_path):
    legacy = _legacy_db(tmp_path)
    config = make_config(tmp_path, stages=chain("sw", "sc", "meshing", "solver", "postprocess"))
    store = SQLiteStore(str(tmp_path / "state.db"))
    try:
        dry = migrate_legacy_db(legacy, config=config, store=store, dry_run=True)
        assert dry["dry_run"] is True and (dry["configs"], dry["jobs"]) == (2, 10)
        assert dry["skipped_steps"] == ["transfer"] and dry["statuses"] == {"succeeded": 5, "failed": 1, "pending": 4}
        assert dry["run_id"] is None and store.list_runs() == []
        report = migrate_legacy_db(legacy, config=config, store=store)
        run = store.get_run(report["run_id"])
        assert run is not None and run["status"] == "active"
        configs = store.get_configs(report["run_id"])
        assert [item["config_key"] for item in configs] == ["1", "2"] and configs[0]["params"] == {"p1": 0.1, "p2": 0.2, "p3": 0.3, "p4": 0.4}
        run_id = report["run_id"]
        job = store.get_job_by_key(run_id, "1", "postprocess")
        assert job is not None and job["status"] == "failed" and job["error"] == "metrics failed"
        assert {(k, s): store.get_job_by_key(run_id, k, s)["status"] for k, s in (("1", "sw"), ("2", "sc"), ("2", "meshing"))} == {("1", "sw"): "succeeded", ("2", "sc"): "pending", ("2", "meshing"): "pending"}
        assert len(store.get_events(types=("job.migrated",))) == 6 and {item["stage"] for item in store.get_jobs(run_id=run_id)} == {"sw", "sc", "meshing", "solver", "postprocess"}
    finally:
        store.close()
    path = tmp_path / "legacy_all.db"
    connection = sqlite3.connect(path)
    connection.executescript("CREATE TABLE configs (config_name INTEGER PRIMARY KEY, param1 REAL); CREATE TABLE steps (config_name INTEGER, step_name TEXT, status TEXT, retry_count INTEGER, error_message TEXT); INSERT INTO configs VALUES (1, 0.1); INSERT INTO steps VALUES (1, 's1', 'Completed', 0, '');")
    connection.commit()
    connection.close()
    store2 = SQLiteStore(str(tmp_path / "state2.db"))
    try:
        report2 = migrate_legacy_db(str(path), config=make_config(tmp_path, stages=chain("s1"), table_rows=[("1", 0.1, 0.2)]), store=store2)
        assert store2.get_run(report2["run_id"])["status"] == "completed"
    finally:
        store2.close()
def test_migrate_legacy_toml_config_and_cli(tmp_path, capsys):
    from autofluid.cli import main as cli_main
    (tmp_path / "executor").mkdir()
    (tmp_path / "executor" / "spaceclaim_transit.py").write_text("# stub\n", encoding="utf-8")
    (tmp_path / "bridge").mkdir()
    (tmp_path / "bridge" / "SpaceClaimBridge.exe").write_bytes(b"stub")
    old = tmp_path / "old_config.toml"
    old.write_text(
        r"""
local_paths = {sw_exe = 'C:\SW\SLDWORKS.exe', sw_model = 'C:\proj\data\model.SLDPRT', excel = 'C:\proj\data\model.xlsx', step_dir = 'C:\proj\data\step', sc_exe = 'C:\ANSYS\SpaceClaim.exe', scdoc_dir = 'C:\proj\data\scdoc'}
remote_config = {host = "100.64.0.2", working_dir = 'D:\work\workingdir', scripts_dir = 'D:\work\scripts', conda_env = "pyfluent", conda_exe = 'C:\conda\conda.exe', fluent_path = 'D:\ANSYS\fluent.exe', mpi_bin_dir = 'D:\ANSYS\mpi\bin'}
workstations = [{id = "ocar", host = "100.64.0.2", result_dir = 'D:\work\case', postprocess_metrics_dir = 'D:\work\metrics'}]
solidworks = {sw_macro_timeout = 1800, sw_visible = false}
spaceclaim = {sc_timeout = 420}
meshing = {meshing_processor_count = 12}
solver = {solver_processor_count = 48, solver_iteration_count = 300}
postprocess = {postprocess_timeout = 900, output_dir = 'D:\work\post', animation_dir = 'D:\work\anim', metrics_dir = 'D:\work\metrics', exit_to_throat_area_ratio = 6.5, cstar_reference = 1800.0}
step_file_patterns = {sw = "model_{config}.step", sc = "model_{config}.scdoc", meshing = "model_{config}.msh.h5", solver = "model_{config}.cas.h5", solverdata = "model_{config}.dat.h5"}
ipc_config = {port = 9527}
global_settings = {max_retries = 1}
server = {project_dir = "/opt/autofluid"}
""",
        encoding="utf-8",
    )
    config, unmapped = migrate_legacy_config(str(old))
    assert [worker.id for worker in config.workers] == ["spica", "ocar"]
    spica, ocar = config.workers
    assert spica.capabilities == ["solidworks", "spaceclaim"] and ocar.capabilities == ["fluent"]
    assert spica.paths["step_dir"] == r"C:\proj\data\step" and spica.paths["data_dir"] == r"C:\proj\data"
    assert spica.paths["sc_script"].endswith("spaceclaim_transit.py") and spica.paths["sc_bridge"].endswith("SpaceClaimBridge.exe")
    assert spica.params["sw_visible"] is False and spica.params["sc_timeout"] == 420
    assert ocar.paths["postprocess_metrics_dir"] == r"D:\work\metrics" and ocar.paths["postprocess_output_dir"] == r"D:\work\post"
    assert ocar.params["solver_processor_count"] == 48 and ocar.params["cstar_reference"] == 1800.0
    assert config.table is not None and config.table.source == r"C:\proj\data\model.xlsx"
    assert [column.name for column in config.table.columns] == ["p1", "p2", "p3", "p4"]
    stages = {stage.name: stage for stage in config.pipeline.stages}
    assert list(stages) == ["sw", "sc", "meshing", "solver", "postprocess"]
    assert stages["sw"].outputs["step"] == "{paths.step_dir}/model_{config}.step"
    assert stages["sw"].timeout_seconds == 1800.0 and stages["sw"].max_attempts == 2
    assert stages["sc"].blob_outputs == ["scdoc"] and stages["postprocess"].blob_outputs == ["metrics"]
    assert stages["meshing"].inputs == {"scdoc": "{paths.scdoc_dir}/{artifact_name}"} and stages["solver"].batch_barrier == "meshing"
    for prefix in ("ipc_config.", "global_settings.", "server."):
        assert any(key.startswith(prefix) for key in unmapped)
    assert any("ocar.host" in key for key in unmapped)
    out_path = tmp_path / "new_config.toml"
    assert cli_main(["config", "migrate-legacy", str(old), "--output", str(out_path)]) == 0
    assert "已写入新配置" in capsys.readouterr().out
    assert [worker.id for worker in load_config(str(out_path)).workers] == ["spica", "ocar"]
