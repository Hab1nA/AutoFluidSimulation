"""Legacy DB migration tests."""

from __future__ import annotations

import sqlite3

from autofluid.migrate_legacy import migrate_legacy_db
from autofluid.store.database import SQLiteStore
from tests.autofluid_helpers import make_config


def _legacy_db(tmp_path) -> str:
    path = tmp_path / "pipeline_state_legacy.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE configs (config_name INTEGER PRIMARY KEY, param1 REAL, param2 REAL, param3 REAL, param4 REAL)"
    )
    connection.execute(
        "CREATE TABLE steps (id INTEGER PRIMARY KEY AUTOINCREMENT, config_name INTEGER, step_name TEXT, status TEXT, retry_count INTEGER, error_message TEXT, updated_at REAL, workstation_id TEXT, slot_id INTEGER)"
    )
    connection.execute("INSERT INTO configs VALUES (1, 0.1, 0.2, 0.3, 0.4)")
    connection.execute("INSERT INTO configs VALUES (2, 1.1, 1.2, 1.3, 1.4)")
    rows = [
        (1, "sw", "Completed", 0, ""),
        (1, "sc", "Completed", 0, ""),
        (1, "transfer", "Completed", 0, ""),
        (1, "meshing", "Completed", 0, ""),
        (1, "solver", "Completed", 0, ""),
        (1, "postprocess", "Error", 2, "metrics failed"),
        (2, "sw", "Completed", 0, ""),
        (2, "sc", "Running", 1, ""),
        (2, "meshing", "Waiting", 0, ""),
    ]
    for config_name, step, status, retries, error in rows:
        connection.execute(
            "INSERT INTO steps (config_name, step_name, status, retry_count, error_message, updated_at) VALUES (?, ?, ?, ?, ?, 1.0)",
            (config_name, step, status, retries, error),
        )
    connection.commit()
    connection.close()
    return str(path)


def _config(tmp_path):
    return make_config(
        tmp_path,
        stages=[
            {"name": "sw", "executor": "solidworks", "outputs": {"step": "{paths.out}/{config}.step"}},
            {"name": "sc", "executor": "spaceclaim", "depends_on": ["sw"], "outputs": {"scdoc": "{paths.out}/{config}.scdoc"}},
            {"name": "meshing", "executor": "fluent_meshing", "depends_on": ["sc"], "outputs": {"msh": "{paths.out}/{config}.msh"}},
            {"name": "solver", "executor": "fluent_solver", "depends_on": ["meshing"], "outputs": {"case": "{paths.out}/{config}.cas"}},
            {"name": "postprocess", "executor": "fluent_postprocess", "depends_on": ["solver"], "outputs": {"metrics": "{paths.out}/{config}.csv"}},
        ],
    )


def test_migrate_dry_run_does_not_write(tmp_path) -> None:
    legacy = _legacy_db(tmp_path)
    config = _config(tmp_path)
    store = SQLiteStore(str(tmp_path / "state.db"))
    try:
        report = migrate_legacy_db(legacy, config=config, store=store, dry_run=True)
        assert report["dry_run"] is True
        assert report["configs"] == 2
        assert report["jobs"] == 10
        assert report["skipped_steps"] == ["transfer"]
        assert report["statuses"]["succeeded"] == 5
        assert report["statuses"]["failed"] == 1
        assert report["statuses"]["pending"] == 4
        assert report["run_id"] is None
        assert store.list_runs() == []
    finally:
        store.close()


def test_migrate_apply_maps_statuses_and_records_events(tmp_path) -> None:
    legacy = _legacy_db(tmp_path)
    config = _config(tmp_path)
    store = SQLiteStore(str(tmp_path / "state.db"))
    try:
        report = migrate_legacy_db(legacy, config=config, store=store)
        assert report["run_id"]
        run = store.get_run(report["run_id"])
        assert run is not None
        assert run["status"] == "active"
        configs = store.get_configs(report["run_id"])
        assert [item["config_key"] for item in configs] == ["1", "2"]
        assert configs[0]["params"] == {"p1": 0.1, "p2": 0.2, "p3": 0.3, "p4": 0.4}

        def status(config_key: str, stage: str) -> str:
            job = store.get_job_by_key(report["run_id"], config_key, stage)
            assert job is not None
            return job["status"]

        assert status("1", "sw") == "succeeded"
        assert status("1", "postprocess") == "failed"
        assert status("2", "sc") == "pending"
        assert status("2", "meshing") == "pending"
        failed_job = store.get_job_by_key(report["run_id"], "1", "postprocess")
        assert failed_job["error"] == "metrics failed"
        migrated_events = store.get_events(types=("job.migrated",))
        assert len(migrated_events) == 6
        # No transfer jobs exist in the new pipeline.
        stages = {job["stage"] for job in store.get_jobs(run_id=report["run_id"])}
        assert stages == {"sw", "sc", "meshing", "solver", "postprocess"}
    finally:
        store.close()


def test_migrate_all_terminal_marks_run_status(tmp_path) -> None:
    path = tmp_path / "legacy_all.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE configs (config_name INTEGER PRIMARY KEY, param1 REAL, param2 REAL, param3 REAL, param4 REAL)"
    )
    connection.execute(
        "CREATE TABLE steps (config_name INTEGER, step_name TEXT, status TEXT, retry_count INTEGER, error_message TEXT)"
    )
    connection.execute("INSERT INTO configs VALUES (1, 0.1, 0.2, 0.3, 0.4)")
    connection.execute("INSERT INTO steps VALUES (1, 's1', 'Completed', 0, '')")
    connection.commit()
    connection.close()
    config = make_config(tmp_path, table_rows=[("1", 0.1, 0.2)])
    store = SQLiteStore(str(tmp_path / "state.db"))
    try:
        report = migrate_legacy_db(str(path), config=config, store=store)
        assert store.get_run(report["run_id"])["status"] == "completed"
    finally:
        store.close()


def test_migrate_legacy_toml_config_maps_sections(tmp_path, capsys) -> None:
    from autofluid.cli import main as cli_main
    from autofluid.core.config import load_config
    from autofluid.migrate_config import migrate_legacy_config

    (tmp_path / "executor").mkdir()
    (tmp_path / "executor" / "spaceclaim_transit.py").write_text("# stub\n", encoding="utf-8")
    (tmp_path / "bridge").mkdir()
    (tmp_path / "bridge" / "SpaceClaimBridge.exe").write_bytes(b"stub")
    old = tmp_path / "old_config.toml"
    old.write_text(
        r"""
[local_paths]
sw_exe = 'C:\SW\SLDWORKS.exe'
sw_model = 'C:\proj\data\model.SLDPRT'
excel = 'C:\proj\data\model.xlsx'
step_dir = 'C:\proj\data\step'
sc_exe = 'C:\ANSYS\SpaceClaim.exe'
scdoc_dir = 'C:\proj\data\scdoc'

[remote_config]
host = "100.64.0.2"
port = 22
username = "bh"
working_dir = 'D:\work\workingdir'
scripts_dir = 'D:\work\scripts'
msh_dir = 'D:\work\msh'
result_dir = 'D:\work\case'
animation_dir = 'D:\work\animation'
flag_dir = 'D:\work\flags'
conda_env = "pyfluent"
conda_exe = 'C:\conda\conda.exe'
fluent_path = 'D:\ANSYS\fluent.exe'
mpi_bin_dir = 'D:\ANSYS\mpi\bin'

[[workstations]]
id = "ocar"
host = "100.64.0.2"
port = 22
username = "bh"
working_dir = 'D:\work\workingdir'
scripts_dir = 'D:\work\scripts'
msh_dir = 'D:\work\msh'
result_dir = 'D:\work\case'
animation_dir = 'D:\work\animation'
flag_dir = 'D:\work\flags'
conda_env = "pyfluent"
conda_exe = 'C:\conda\conda.exe'
fluent_path = 'D:\ANSYS\fluent.exe'
mpi_bin_dir = 'D:\ANSYS\mpi\bin'
postprocess_metrics_dir = 'D:\work\metrics'

[solidworks]
sw_macro_timeout = 1800
sw_visible = false

[spaceclaim]
sc_timeout = 420

[meshing]
meshing_timeout = 3600
meshing_processor_count = 12

[solver]
solver_timeout = 7200
solver_processor_count = 48
solver_iteration_count = 300

[postprocess]
postprocess_timeout = 900
output_dir = 'D:\work\post'
animation_dir = 'D:\work\anim'
metrics_dir = 'D:\work\metrics'
exit_to_throat_area_ratio = 6.5
cstar_reference = 1800.0

[step_file_patterns]
sw = "model_{config}.step"
sc = "model_{config}.scdoc"
meshing = "model_{config}.msh.h5"
solver = "model_{config}.cas.h5"
solverdata = "model_{config}.dat.h5"

[ipc_config]
host = "127.0.0.1"
port = 9527

[global_settings]
max_retries = 1
transfer_timeout = 120

[server]
project_dir = "/opt/autofluid"
""",
        encoding="utf-8",
    )
    config, unmapped = migrate_legacy_config(str(old))
    assert [worker.id for worker in config.workers] == ["spica", "ocar"]
    spica, ocar = config.workers
    assert spica.capabilities == ["solidworks", "spaceclaim"]
    assert spica.paths["step_dir"] == r"C:\proj\data\step"
    assert spica.paths["data_dir"] == r"C:\proj\data"
    assert spica.paths["sc_script"].endswith("spaceclaim_transit.py")
    assert spica.paths["sc_bridge"].endswith("SpaceClaimBridge.exe")
    assert spica.params["sw_visible"] is False
    assert spica.params["sc_timeout"] == 420
    assert ocar.capabilities == ["fluent"]
    assert ocar.paths["postprocess_metrics_dir"] == r"D:\work\metrics"
    assert ocar.paths["postprocess_output_dir"] == r"D:\work\post"
    assert ocar.params["solver_processor_count"] == 48
    assert ocar.params["cstar_reference"] == 1800.0
    assert config.table is not None
    assert config.table.source == r"C:\proj\data\model.xlsx"
    assert [column.name for column in config.table.columns] == ["p1", "p2", "p3", "p4"]
    stages = {stage.name: stage for stage in config.pipeline.stages}
    assert list(stages) == ["sw", "sc", "meshing", "solver", "postprocess"]
    assert stages["sw"].outputs["step"] == "{paths.step_dir}/model_{config}.step"
    assert stages["sw"].timeout_seconds == 1800.0
    assert stages["sw"].max_attempts == 2  # max_retries=1 + 1
    assert stages["sc"].blob_outputs == ["scdoc"]
    assert stages["meshing"].inputs == {"scdoc": "{paths.scdoc_dir}/{artifact_name}"}
    assert stages["solver"].batch_barrier == "meshing"
    assert stages["postprocess"].blob_outputs == ["metrics"]
    assert any(key.startswith("ipc_config.") for key in unmapped)
    assert any(key.startswith("global_settings.") for key in unmapped)
    assert any("ocar.host" in key for key in unmapped)
    assert any(key.startswith("server.") for key in unmapped)

    out_path = tmp_path / "new_config.toml"
    assert cli_main(["config", "migrate-legacy", str(old), "--output", str(out_path)]) == 0
    captured = capsys.readouterr()
    assert "已写入新配置" in captured.out
    reloaded = load_config(str(out_path))
    assert [worker.id for worker in reloaded.workers] == ["spica", "ocar"]
    assert cli_main(["config", "migrate-legacy", str(old), "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert "[daemon]" in captured.out
    assert "pipeline" in captured.out
