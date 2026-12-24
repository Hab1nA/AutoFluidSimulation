"""One-time migration from the legacy `pipeline_state_*.db` SQLite schema."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from typing import Any

from autofluid.core.config import AutoFluidConfig
from autofluid.core.pipeline import PipelineDefinition
from autofluid.store.database import SQLiteStore

_LEGACY_STATUS_MAP = {
    "Completed": "succeeded",
    "Error": "failed",
}
_TERMINAL_STATUSES = {"succeeded", "failed", "cancelled"}


def migrate_legacy_db(
    legacy_db_path: str,
    *,
    config: AutoFluidConfig,
    store: SQLiteStore,
    dry_run: bool = False,
    param_names: list[str] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Map legacy configs/steps into the new runs/configs/jobs schema."""
    abs_path = os.path.abspath(legacy_db_path)
    if not os.path.isfile(abs_path):
        raise FileNotFoundError(f"旧状态库不存在: {abs_path}")
    with open(abs_path, "rb") as handle:
        table_hash = "legacy:" + hashlib.sha256(handle.read()).hexdigest()

    connection = sqlite3.connect(f"file:{abs_path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "configs" not in tables:
            raise ValueError(f"旧状态库缺少 configs 表: {abs_path}")
        config_rows = connection.execute(
            "SELECT * FROM configs ORDER BY config_name"
        ).fetchall()
        step_rows = (
            connection.execute(
                "SELECT config_name, step_name, status, retry_count, error_message FROM steps"
            ).fetchall()
            if "steps" in tables
            else []
        )
    finally:
        connection.close()

    names = list(param_names or [])
    if not names and config.table is not None:
        names = [column.name for column in config.table.columns]
    if not names:
        names = ["p1", "p2", "p3", "p4"]
    while len(names) < 4:
        names.append(f"p{len(names) + 1}")

    configs: dict[str, dict[str, Any]] = {}
    for row in config_rows:
        keys = set(row.keys())
        config_key = str(row["config_name"])
        params: dict[str, Any] = {}
        for index in range(4):
            column = f"param{index + 1}"
            if column in keys:
                params[names[index]] = row[column]
        configs[config_key] = params

    definition = PipelineDefinition(config.pipeline)
    status_plan: dict[tuple[str, str], tuple[str, str, int]] = {}
    skipped_steps: set[str] = set()
    for row in step_rows:
        stage = str(row["step_name"])
        config_key = str(row["config_name"])
        if stage not in definition.stages:
            skipped_steps.add(stage)
            continue
        if config_key not in configs:
            continue
        mapped = _LEGACY_STATUS_MAP.get(str(row["status"]), "pending")
        status_plan[(config_key, stage)] = (
            mapped,
            str(row["error_message"] or ""),
            int(row["retry_count"] or 0),
        )

    counts: dict[str, int] = {}
    for config_key in configs:
        for stage in definition.order:
            status = status_plan.get((config_key, stage), ("pending", "", 0))[0]
            counts[status] = counts.get(status, 0) + 1

    report: dict[str, Any] = {
        "dry_run": dry_run,
        "legacy_db": abs_path,
        "configs": len(configs),
        "jobs": len(configs) * len(definition.order),
        "statuses": counts,
        "skipped_steps": sorted(skipped_steps),
        "run_id": None,
    }
    if dry_run:
        return report

    timestamp = time.time() if now is None else now
    snapshot = json.dumps(
        config.pipeline.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
    )
    created = store.create_run(
        pipeline_id=config.pipeline.id,
        pipeline_snapshot=snapshot,
        table_hash=table_hash,
        configs=configs,
        stage_names=definition.order,
        now=timestamp,
    )
    run_id = str(created["run"]["run_id"])
    jobs_by_key = {
        (job["config_key"], job["stage"]): job for job in created["jobs"]
    }
    for (config_key, stage), (target, error, retries) in status_plan.items():
        if target not in _TERMINAL_STATUSES:
            continue
        job = jobs_by_key.get((config_key, stage))
        if job is None:
            continue
        store.migrate_job_status(
            job["job_id"],
            target,
            error=error,
            result_json=json.dumps(
                {
                    "migrated": {
                        "legacy_db": abs_path,
                        "attempts": retries,
                    }
                },
                ensure_ascii=False,
            ),
            now=timestamp,
        )
    remaining_pending = sum(
        1
        for (key, _stage), (target, _err, _retries) in status_plan.items()
        if key in configs and target not in _TERMINAL_STATUSES
    )
    total_jobs = len(configs) * len(definition.order)
    migrated_terminal = sum(1 for _key, (target, _e, _r) in status_plan.items() if target in _TERMINAL_STATUSES)
    if total_jobs and remaining_pending == 0 and migrated_terminal == total_jobs:
        if counts.get("failed", 0) > 0:
            final_status = "failed"
        elif counts.get("cancelled", 0) > 0:
            final_status = "cancelled"
        else:
            final_status = "completed"
        store.update_run_status(run_id, final_status)
    report["run_id"] = run_id
    return report
