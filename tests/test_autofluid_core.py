"""Unit tests for autofluid core models, config, table reader and pipeline."""

from __future__ import annotations

import io

import pytest
from pydantic import ValidationError

from autofluid.core.config import (
    AutoFluidConfig,
    PipelineConfig,
    StageConfig,
    TableSettings,
    config_schema_fields,
    config_to_dict,
    deep_merge,
    is_valid_token,
    load_config,
    resolve_agent_token,
    resolve_api_token,
    resolve_path,
    save_config,
    set_value_at_path,
)
from autofluid.core.models import (
    ALLOWED_TRANSITIONS,
    InvalidTransition,
    JobStatus,
    is_terminal,
    validate_transition,
)
from autofluid.core.pipeline import (
    PipelineDefinition,
    PipelineError,
    basename,
    normalize_path,
    render_template,
)
from autofluid.core.table import TableError, read_table
from tests.autofluid_helpers import make_config
from utils.excel_reader import read_model_configs, read_model_configs_from_bytes


def test_state_machine_allows_only_declared_transitions() -> None:
    for src in JobStatus:
        for dst in JobStatus:
            if dst in ALLOWED_TRANSITIONS[src]:
                validate_transition("j", src.value, dst.value)
            else:
                with pytest.raises(InvalidTransition):
                    validate_transition("j", src.value, dst.value)
    assert is_terminal("succeeded")
    assert not is_terminal("pending")
    assert is_terminal("cancelled")


def test_terminal_pending_roundtrip_is_allowed() -> None:
    for status in ("succeeded", "failed", "cancelled"):
        validate_transition("j", status, "pending")
    validate_transition("j", "pending", "running")
    validate_transition("j", "running", "pending")


def test_config_rejects_unknown_extra_fields() -> None:
    with pytest.raises(ValidationError):
        AutoFluidConfig.model_validate({"daemon": {"unknown_key": 1}})


def test_config_rejects_bad_pipeline_graphs() -> None:
    with pytest.raises(ValidationError):
        PipelineConfig.model_validate(
            {
                "stages": [
                    {"name": "a", "executor": "x", "depends_on": ["b"]},
                    {"name": "b", "executor": "x", "depends_on": ["a"]},
                ]
            }
        )
    with pytest.raises(ValidationError):
        PipelineConfig.model_validate(
            [{"name": "a", "executor": "x", "depends_on": ["missing"]}]
        )
    with pytest.raises(ValidationError):
        PipelineConfig.model_validate(
            {
                "stages": [
                    {"name": "a", "executor": "x"},
                    {"name": "a", "executor": "y"},
                ]
            }
        )
    with pytest.raises(ValidationError):
        StageConfig.model_validate(
            {
                "name": "a",
                "executor": "x",
                "batch_barrier": "a",
            }
        )


def test_config_rejects_invalid_table_settings() -> None:
    with pytest.raises(ValidationError):
        TableSettings.model_validate(
            {
                "source": "x.csv",
                "key_column": 1,
                "columns": [{"name": "a", "column": 1}],
            }
        )
    with pytest.raises(ValidationError):
        TableSettings.model_validate(
            {
                "source": "x.csv",
                "key_column": 1,
                "columns": [
                    {"name": "a", "column": 2},
                    {"name": "a", "column": 3},
                ],
            }
        )


def test_config_load_save_roundtrip_and_env_overrides(tmp_path, monkeypatch) -> None:
    config = make_config(tmp_path)
    path = tmp_path / "config.toml"
    save_config(config, str(path))
    text = path.read_text(encoding="utf-8")
    assert "[" in text and "workers" in text
    loaded = load_config(str(path))
    assert loaded.pipeline.id == "test"
    assert loaded.workers[0].paths["out"] == config.workers[0].paths["out"]

    monkeypatch.setenv("AUTOFLUID_DATA_DIR", str(tmp_path / "override-data"))
    monkeypatch.setenv("AUTOFLUID_LOG_DIR", str(tmp_path / "override-logs"))
    monkeypatch.setenv("AUTOFLUID_API_TOKEN", "api-secret")
    overridden = load_config(str(path))
    assert overridden.daemon.data_dir == str(tmp_path / "override-data")
    assert overridden.daemon.log_dir == str(tmp_path / "override-logs")
    assert resolve_api_token(overridden) == "api-secret"


def test_token_resolution_and_validation(tmp_path, monkeypatch) -> None:
    config = make_config(tmp_path)
    assert is_valid_token(config, None)  # open dev mode when no tokens configured
    config = config.model_copy(
        update={
            "workers": [
                config.workers[0].model_copy(update={"token": "worker-secret"}),
            ]
        }
    )
    assert is_valid_token(config, "worker-secret")
    assert not is_valid_token(config, "wrong")
    monkeypatch.setenv("AUTOFLUID_AGENT_TOKEN_W1", "env-secret")
    assert resolve_agent_token(config, "w1") == "env-secret"
    assert is_valid_token(config, "env-secret")


def test_config_schema_fields_and_path_editing(tmp_path) -> None:
    config = make_config(tmp_path)
    data = config_to_dict(config)
    fields = config_schema_fields(config)
    paths = {field["path"]: field for field in fields}
    assert paths["daemon.listen"]["type"] == "string"
    assert paths["workers.0.max_jobs"]["value"] == 1
    assert paths["pipeline.stages.0.outputs.x"]["value"] == "{paths.out}/{config}.x"

    set_value_at_path(data, "daemon.listen", "127.0.0.1:9999")
    set_value_at_path(data, "workers.0.max_jobs", 3)
    set_value_at_path(data, "workers.0.paths.new_key", "value")
    updated = AutoFluidConfig.model_validate(data)
    assert updated.daemon.listen == "127.0.0.1:9999"
    assert updated.workers[0].max_jobs == 3
    assert updated.workers[0].paths["new_key"] == "value"

    merged = deep_merge({"a": {"b": 1, "c": 2}}, {"a": {"b": 5}})
    assert merged == {"a": {"b": 5, "c": 2}}
    with pytest.raises(ValueError):
        set_value_at_path(data, "workers.10.max_jobs", 2)


def test_table_reader_csv_and_types(tmp_path) -> None:
    path = tmp_path / "table.csv"
    path.write_text(
        "key,p_float,p_int,p_str\n"
        "cfg-a,1.5,2,hello\n"
        "3,4,5,world\n",
        encoding="utf-8",
    )
    spec = TableSettings.model_validate(
        {
            "source": str(path),
            "header_rows": 1,
            "key_column": 1,
            "columns": [
                {"name": "f", "column": 2, "type": "float"},
                {"name": "i", "column": 3, "type": "int"},
                {"name": "s", "column": 4, "type": "str"},
            ],
        }
    )
    data = read_table(spec, str(tmp_path))
    assert data.configs["cfg-a"] == {"f": 1.5, "i": 2, "s": "hello"}
    assert data.configs["3"] == {"f": 4.0, "i": 5, "s": "world"}
    assert len(data.table_hash) == 64


def test_table_reader_errors(tmp_path) -> None:
    bad = tmp_path / "bad.csv"
    bad.write_text("key,a\n1,not-a-number\n", encoding="utf-8")
    spec = TableSettings.model_validate(
        {
            "source": str(bad),
            "header_rows": 1,
            "key_column": 1,
            "columns": [{"name": "a", "column": 2}],
        }
    )
    with pytest.raises(TableError):
        read_table(spec, str(tmp_path))

    empty = tmp_path / "empty.csv"
    empty.write_text("key,a\n", encoding="utf-8")
    spec_empty = spec.model_copy(update={"source": str(empty)})
    with pytest.raises(TableError):
        read_table(spec_empty, str(tmp_path))

    dup = tmp_path / "dup.csv"
    dup.write_text("key,a\n1,1\n1,2\n", encoding="utf-8")
    spec_dup = spec.model_copy(update={"source": str(dup)})
    with pytest.raises(TableError):
        read_table(spec_dup, str(tmp_path))


def test_table_reader_xlsx(tmp_path) -> None:
    openpyxl = pytest.importorskip("openpyxl")
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    worksheet.append(["title"])
    worksheet.append(["key", "a", "b"])
    worksheet.append([10, 1.25, "x"])
    worksheet.append([None, None, None])
    worksheet.append([11, 2.5, "y"])
    path = tmp_path / "table.xlsx"
    workbook.save(path)
    spec = TableSettings.model_validate(
        {
            "source": str(path),
            "header_rows": 2,
            "key_column": 1,
            "columns": [
                {"name": "a", "column": 2},
                {"name": "b", "column": 3, "type": "str"},
            ],
        }
    )
    data = read_table(spec, str(tmp_path))
    assert data.configs == {
        "10": {"a": 1.25, "b": "x"},
        "11": {"a": 2.5, "b": "y"},
    }


def test_pipeline_order_downstream_barrier_and_templates(tmp_path) -> None:
    pipeline = PipelineConfig.model_validate(
        {
            "id": "p",
            "stages": [
                {"name": "sw", "executor": "solidworks"},
                {"name": "sc", "executor": "spaceclaim", "depends_on": ["sw"]},
                {"name": "meshing", "executor": "m", "depends_on": ["sc"]},
                {
                    "name": "solver",
                    "executor": "s",
                    "depends_on": ["meshing"],
                    "batch_barrier": "meshing",
                    "inputs": {"scdoc": "{paths.scdoc_dir}/{artifact_name}"},
                    "outputs": {"case": "{paths.result_dir}/{config}.cas.h5"},
                },
            ],
        }
    )
    definition = PipelineDefinition(pipeline)
    assert definition.order == ["sw", "sc", "meshing", "solver"]
    assert definition.downstream("sw") == ("sc", "meshing", "solver")
    assert definition.dependencies("solver") == frozenset({"meshing"})
    paths = {
        "scdoc_dir": r"D:\work\scdoc",
        "result_dir": r"D:\work\case",
    }
    stage = definition.stages["solver"]
    assert definition.render_outputs(stage, "7", paths) == {
        "case": r"D:\work\case/7.cas.h5"
    }
    assert (
        definition.render_input_target(
            stage.inputs["scdoc"], config_key="7", paths=paths, artifact_name="7.scdoc"
        )
        == r"D:\work\scdoc/7.scdoc"
    )
    with pytest.raises(PipelineError):
        render_template("{paths.missing}", config_key="1", paths=paths)
    assert basename(r"D:\work\a\b.scdoc") == "b.scdoc"
    assert normalize_path(r"D:\work\a//b") == "D:/work/a/b"


def test_excel_reader_is_column_count_agnostic() -> None:
    import openpyxl

    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    worksheet.append(["h1"])
    worksheet.append(["h2"])
    worksheet.append([1, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
    worksheet.append([2, 7, 8, 9, 10, 11, 12])
    buffer = io.BytesIO()
    workbook.save(buffer)
    raw = buffer.getvalue()
    from_bytes = read_model_configs_from_bytes(raw)
    assert set(from_bytes) == {"1", "2"}
    assert len(from_bytes["1"]) == 6

    import tempfile
    from pathlib import Path

    path = Path(tempfile.mkdtemp()) / "t.xlsx"
    path.write_bytes(raw)
    assert read_model_configs(str(path)) == from_bytes


def test_resolve_path_handles_windows_absolute() -> None:
    assert resolve_path(r"D:\x\y", "/base") == r"D:\x\y"
    assert resolve_path("data/x", "/base").replace("\\", "/").endswith("/base/data/x")
