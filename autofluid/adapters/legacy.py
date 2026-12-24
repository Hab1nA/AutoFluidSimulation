"""Overlay daemon-provided worker settings onto the legacy domain config dicts.

The preserved domain adapters (`executor/sw_executor.py`, `engine/sc_process_pool.py`)
read module-level dictionaries from `engine.config`. The daemon config is the sole
source of truth; this context manager injects a job's worker paths/params into
those dictionaries for the duration of one adapter call.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

_OVERLAY_LOCK = threading.RLock()


@contextmanager
def legacy_overlay(
    *,
    paths: Mapping[str, str],
    params: Mapping[str, Any],
    patterns: Mapping[str, str],
) -> Iterator[Any]:
    """Apply paths/params/patterns to `engine.config` globals and restore after."""
    from engine import config as legacy

    with _OVERLAY_LOCK:
        saved_local = dict(legacy.LOCAL_PATHS)
        saved_engine = dict(legacy.ENGINE_CONFIG)
        saved_timeouts = dict(legacy.OPERATION_TIMEOUTS)
        saved_patterns = dict(legacy.STEP_FILE_PATTERNS)
        try:
            for key, value in paths.items():
                if value is None:
                    continue
                legacy.LOCAL_PATHS[str(key)] = str(value)
            merged = {key: value for key, value in params.items() if value is not None}
            legacy.ENGINE_CONFIG.update(merged)
            legacy.OPERATION_TIMEOUTS.update(merged)
            for key, value in patterns.items():
                legacy.STEP_FILE_PATTERNS[str(key)] = str(value)
            yield legacy
        finally:
            legacy.LOCAL_PATHS.clear()
            legacy.LOCAL_PATHS.update(saved_local)
            legacy.ENGINE_CONFIG.clear()
            legacy.ENGINE_CONFIG.update(saved_engine)
            legacy.OPERATION_TIMEOUTS.clear()
            legacy.OPERATION_TIMEOUTS.update(saved_timeouts)
            legacy.STEP_FILE_PATTERNS.clear()
            legacy.STEP_FILE_PATTERNS.update(saved_patterns)


def merged_params(worker_params: Mapping[str, Any], stage_params: Mapping[str, Any]) -> dict[str, Any]:
    """Merge worker defaults with stage overrides."""
    merged = dict(worker_params)
    merged.update(stage_params)
    return merged
