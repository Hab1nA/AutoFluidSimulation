"""Legacy config surface consumed by preserved domain adapters.

Runtime values come from `autofluid_config.toml` (the single source of truth)
via `autofluid.adapters.legacy.legacy_overlay`; the dictionaries below are only
fallback defaults when a domain module is exercised directly in isolation.
"""

from __future__ import annotations

import os
from typing import Any

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

LOCAL_PATHS: dict[str, str] = {
    "sw_exe": "",
    "sw_model": "",
    "excel": "",
    "step_dir": os.path.join(_REPO_ROOT, "data", "step"),
    "sc_exe": "",
    "sc_script": os.path.join(_REPO_ROOT, "executor", "spaceclaim_transit.py"),
    "sc_bridge": os.path.join(_REPO_ROOT, "bridge", "SpaceClaimBridge.exe"),
    "scdoc_dir": os.path.join(_REPO_ROOT, "data", "scdoc"),
    "log_dir": os.environ.get("AUTOFLUID_LOG_DIR", os.path.join(_REPO_ROOT, "logs")),
    "data_dir": os.environ.get("AUTOFLUID_DATA_DIR", os.path.join(_REPO_ROOT, "data")),
    "remote_scripts_dir": os.path.join(_REPO_ROOT, "executor", "remote_scripts"),
}

ENGINE_CONFIG: dict[str, Any] = {
    "sw_macro_timeout": 3600,
    "sw_close_doc_on_finish": True,
    "sw_visible": True,
    "sc_timeout": 300,
    "sc_max_slots": 1,
    "sc_persistent_enabled": True,
    "sc_oneshot_fallback_enabled": True,
    "sc_persistent_ready_timeout": 180,
    "sc_scdoc_stable_seconds": 3.0,
    "meshing_timeout": 7200,
    "meshing_processor_count": 8,
    "solver_timeout": 28800,
    "solver_processor_count": 128,
    "solver_iteration_count": 1000,
    "postprocess_exit_to_throat_area_ratio": 7.427276607,
    "postprocess_cstar_reference": 1830.4,
}

OPERATION_TIMEOUTS: dict[str, Any] = {
    "sw_startup": 60,
    "sw_dispatch_startup_delay": 8,
    "sc_poll_interval": 2.0,
    "sc_process_appear_timeout": 120,
    "sc_gui_ready_timeout": 30,
    "sc_gui_stable_delay": 5,
}

STEP_FILE_PATTERNS: dict[str, str] = {
    "sw": "model_gen4.SLDPRT_{config}.step",
    "sc": "model_gen4_{config}.scdoc",
    "meshing": "model_gen4_{config}.msh.h5",
    "solver": "model_gen4_{config}.cas.h5",
    "solverdata": "model_gen4_{config}.dat.h5",
    "postprocess": "postprocess_done_{config}.txt",
}

STATUS_WAITING = "Waiting"
STATUS_RUNNING = "Running"
STATUS_PAUSED = "Paused"
STATUS_RETRYING = "Retrying"
STATUS_COMPLETED = "Completed"
STATUS_ERROR = "Error"


def get_step_filename(step_name: str, config_name: int | str) -> str | None:
    """根据 STEP_FILE_PATTERNS 生成文件名。"""
    pattern = STEP_FILE_PATTERNS.get(step_name)
    if not pattern:
        return None
    try:
        return pattern.format(config=config_name)
    except (KeyError, ValueError):
        return None
