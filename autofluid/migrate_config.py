"""One-time migration from the legacy multi-section TOML config to the v4 schema."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from autofluid.core.config import AutoFluidConfig

_DEFAULT_PATTERNS = {
    "sw": "model_gen4.SLDPRT_{config}.step",
    "sc": "model_gen4_{config}.scdoc",
    "meshing": "model_gen4_{config}.msh.h5",
    "solver": "model_gen4_{config}.cas.h5",
    "solverdata": "model_gen4_{config}.dat.h5",
    "postprocess": "postprocess_done_{config}.txt",
}
_WORKSTATION_SSH_KEYS = (
    "host",
    "port",
    "username",
    "password",
    "auth_method",
    "key_filename",
    "reachable_host",
    "reachable_port",
    "connectivity_mode",
    "notes",
)


def _section(raw: dict[str, Any], name: str) -> dict[str, Any]:
    value = raw.get(name)
    return value if isinstance(value, dict) else {}


def _load_toml(path: str) -> dict[str, Any]:
    try:
        import tomllib

        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except ImportError:  # pragma: no cover - Python < 3.11
        import toml

        data = toml.load(path)
    if not isinstance(data, dict):
        raise ValueError(f"配置文件顶层必须是表: {path}")
    return data


def _copy_str_paths(source: dict[str, Any], keys: tuple[str, ...]) -> dict[str, str]:
    paths: dict[str, str] = {}
    for key in keys:
        value = source.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            paths[key] = str(value)
    return paths


def _fill_spica_paths(paths: dict[str, str], config_dir: str) -> None:
    if "data_dir" not in paths and "step_dir" in paths:
        paths["data_dir"] = str(Path(paths["step_dir"]).parent)
    if "log_dir" not in paths and "data_dir" in paths:
        paths["log_dir"] = str(Path(paths["data_dir"]).parent / "logs")
    sc_script = Path(config_dir) / "executor" / "spaceclaim_transit.py"
    if "sc_script" not in paths and sc_script.exists():
        paths["sc_script"] = str(sc_script)
    sc_bridge = Path(config_dir) / "bridge" / "SpaceClaimBridge.exe"
    if "sc_bridge" not in paths and sc_bridge.exists():
        paths["sc_bridge"] = str(sc_bridge)


def _build_pipeline(
    raw: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    solid = _section(raw, "solidworks")
    sc = _section(raw, "spaceclaim")
    mesh = _section(raw, "meshing")
    solver = _section(raw, "solver")
    post = _section(raw, "postprocess")
    patterns_raw = _section(raw, "step_file_patterns")
    patterns = {
        key: str(patterns_raw.get(key) or default)
        for key, default in _DEFAULT_PATTERNS.items()
    }
    unmapped: list[str] = []

    def positive(value: Any, default: float) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return default
        return number if number > 0 else default

    def attempts(value: Any, default: int) -> int:
        try:
            number = int(value)
        except (TypeError, ValueError):
            return default
        return max(1, number)

    max_retries = raw.get("global_settings", {}).get("max_retries") if isinstance(raw.get("global_settings"), dict) else None
    default_attempts = attempts(max_retries, 1) + 1 if max_retries is not None else 2
    stages: list[dict[str, Any]] = [
        {
            "name": "sw",
            "executor": "solidworks",
            "capabilities": ["solidworks"],
            "outputs": {"step": "{paths.step_dir}/" + patterns["sw"]},
            "timeout_seconds": positive(solid.get("sw_macro_timeout"), 3600.0),
            "max_attempts": default_attempts,
            "backoff_seconds": [30.0, 120.0],
        },
        {
            "name": "sc",
            "executor": "spaceclaim",
            "capabilities": ["spaceclaim"],
            "depends_on": ["sw"],
            "outputs": {"scdoc": "{paths.scdoc_dir}/" + patterns["sc"]},
            "blob_outputs": ["scdoc"],
            "timeout_seconds": positive(sc.get("sc_timeout"), 600.0),
            "max_attempts": default_attempts,
            "backoff_seconds": [15.0, 60.0],
        },
        {
            "name": "meshing",
            "executor": "fluent_meshing",
            "capabilities": ["fluent"],
            "depends_on": ["sc"],
            "inputs": {"scdoc": "{paths.scdoc_dir}/{artifact_name}"},
            "outputs": {"msh": "{paths.msh_dir}/" + patterns["meshing"]},
            "timeout_seconds": positive(mesh.get("meshing_timeout"), 7200.0),
            "max_attempts": default_attempts,
            "backoff_seconds": [60.0, 300.0],
        },
        {
            "name": "solver",
            "executor": "fluent_solver",
            "capabilities": ["fluent"],
            "depends_on": ["meshing"],
            "batch_barrier": "meshing",
            "outputs": {
                "case": "{paths.result_dir}/" + patterns["solver"],
                "data": "{paths.result_dir}/" + patterns["solverdata"],
            },
            "timeout_seconds": positive(solver.get("solver_timeout"), 54000.0),
            "max_attempts": default_attempts,
            "backoff_seconds": [120.0, 600.0],
        },
        {
            "name": "postprocess",
            "executor": "fluent_postprocess",
            "capabilities": ["fluent"],
            "depends_on": ["solver"],
            "outputs": {
                "metrics": "{paths.postprocess_metrics_dir}/model_gen4_{config}/model_gen4_{config}.csv"
            },
            "blob_outputs": ["metrics"],
            "timeout_seconds": positive(post.get("postprocess_timeout"), 14400.0),
            "max_attempts": default_attempts,
            "backoff_seconds": [60.0, 300.0],
        },
    ]
    for key in ("sw_startup", "sw_dispatch_startup_delay"):
        if key in solid:
            unmapped.append(f"solidworks.{key} (保留在 worker params 覆盖默认值)")
    return {"id": "gen4", "version": 1, "stages": stages}, unmapped


def migrate_legacy_config(old_toml_path: str) -> tuple[AutoFluidConfig, list[str]]:
    """Map old TOML sections to the v4 `AutoFluidConfig` schema."""
    old_path = os.path.abspath(old_toml_path)
    raw = _load_toml(old_path)
    config_dir = os.path.dirname(old_path)
    unmapped: list[str] = []

    local_paths = _section(raw, "local_paths")
    remote = _section(raw, "remote_config")
    workstations_raw = raw.get("workstations")
    workstations = (
        [item for item in workstations_raw if isinstance(item, dict)]
        if isinstance(workstations_raw, list)
        else []
    )
    solid = _section(raw, "solidworks")
    sc = _section(raw, "spaceclaim")
    mesh = _section(raw, "meshing")
    solver = _section(raw, "solver")
    post = _section(raw, "postprocess")

    workers: list[dict[str, Any]] = []
    spica_paths = _copy_str_paths(
        local_paths,
        (
            "sw_exe",
            "sw_model",
            "excel",
            "step_dir",
            "sc_exe",
            "sc_script",
            "sc_bridge",
            "scdoc_dir",
            "log_dir",
            "data_dir",
            "remote_scripts_dir",
        ),
    )
    if spica_paths:
        _fill_spica_paths(spica_paths, config_dir)
        spica_params = {**solid, **sc}
        workers.append(
            {
                "id": "spica",
                "hostname": "spica",
                "capabilities": ["solidworks", "spaceclaim"],
                "max_jobs": 1,
                "paths": spica_paths,
                "params": spica_params,
            }
        )

    fluent_params: dict[str, Any] = {
        key: value
        for key, value in {
            "meshing_processor_count": mesh.get("meshing_processor_count"),
            "solver_processor_count": solver.get("solver_processor_count"),
            "solver_iteration_count": solver.get("solver_iteration_count"),
            "exit_to_throat_area_ratio": post.get("exit_to_throat_area_ratio"),
            "cstar_reference": post.get("cstar_reference"),
        }.items()
        if value is not None
    }
    workstation_entries = workstations or ([{"id": "ocar", **remote}] if remote else [])
    for index, entry in enumerate(workstation_entries):
        worker_id = str(entry.get("id") or (f"ocar_{index}" if index else "ocar"))
        merged = {**remote, **entry}
        paths = _copy_str_paths(
            merged,
            (
                "working_dir",
                "scripts_dir",
                "ref_files_dir",
                "scdoc_dir",
                "msh_dir",
                "result_dir",
                "animation_dir",
                "flag_dir",
                "conda_env",
                "conda_exe",
                "fluent_path",
                "mpi_bin_dir",
                "postprocess_output_dir",
                "postprocess_animation_dir",
                "postprocess_metrics_dir",
            ),
        )
        if "postprocess_output_dir" not in paths and post.get("output_dir"):
            paths["postprocess_output_dir"] = str(post["output_dir"])
        if "postprocess_animation_dir" not in paths:
            fallback_anim = post.get("animation_dir") or paths.get("animation_dir")
            if fallback_anim:
                paths["postprocess_animation_dir"] = str(fallback_anim)
        if "postprocess_metrics_dir" not in paths and post.get("metrics_dir"):
            paths["postprocess_metrics_dir"] = str(post["metrics_dir"])
        workers.append(
            {
                "id": worker_id,
                "hostname": worker_id,
                "capabilities": ["fluent"],
                "max_jobs": 1,
                "paths": paths,
                "params": dict(fluent_params),
            }
        )
        for key in _WORKSTATION_SSH_KEYS:
            if key in entry or (key in remote and not workstations):
                unmapped.append(f"workstations.{worker_id}.{key}")

    table = {
        "source": str(local_paths.get("excel") or "data/model.xlsx"),
        "header_rows": 2,
        "key_column": 1,
        "columns": [
            {"name": f"p{index}", "column": index + 1, "type": "float"}
            for index in range(1, 5)
        ],
    }
    pipeline, pipeline_unmapped = _build_pipeline(raw)
    unmapped.extend(pipeline_unmapped)

    for section in ("ipc_config", "server", "global_settings"):
        values = _section(raw, section)
        for key, value in values.items():
            # Timeout-like values either moved to stage config or became obsolete.
            if value is not None:
                unmapped.append(f"{section}.{key}")
    for section in ("engine_config", "operation_timeouts"):
        for key, value in _section(raw, section).items():
            if value is not None:
                unmapped.append(f"{section}.{key}")

    try:
        config = AutoFluidConfig.model_validate(
            {
                "daemon": {
                    "listen": "0.0.0.0:8787",
                    "data_dir": "data/autofluid",
                    "log_dir": "logs/autofluid",
                },
                "table": table,
                "workers": workers,
                "pipeline": pipeline,
            }
        )
    except Exception as exc:
        raise ValueError(f"旧配置映射后校验失败: {exc}") from exc
    return config, sorted(set(unmapped))
