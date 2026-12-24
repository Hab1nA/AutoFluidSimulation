"""Overlay daemon-provided worker settings onto the legacy domain config dicts."""
from __future__ import annotations
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from typing import Any
_OVERLAY_LOCK = threading.RLock()
def _shutdown_all(target: object) -> None:
    fn = getattr(target, "shutdown_all", None)
    if callable(fn):
        fn()
def _shutdown_quiet(target: object) -> None:
    fn = getattr(target, "shutdown_all", None)
    if callable(fn):
        with suppress(Exception):
            fn()
@contextmanager
def legacy_overlay(*, paths: Mapping[str, str], params: Mapping[str, Any], patterns: Mapping[str, str]) -> Iterator[Any]:
    from engine import config as legacy
    with _OVERLAY_LOCK:
        saved = tuple(dict(table) for table in (legacy.LOCAL_PATHS, legacy.ENGINE_CONFIG, legacy.OPERATION_TIMEOUTS, legacy.STEP_FILE_PATTERNS))
        try:
            legacy.LOCAL_PATHS.update({str(key): str(value) for key, value in paths.items() if value is not None})
            merged = {key: value for key, value in params.items() if value is not None}
            legacy.ENGINE_CONFIG.update(merged)
            legacy.OPERATION_TIMEOUTS.update(merged)
            legacy.STEP_FILE_PATTERNS.update({str(key): str(value) for key, value in patterns.items()})
            yield legacy
        finally:
            for table, values in zip((legacy.LOCAL_PATHS, legacy.ENGINE_CONFIG, legacy.OPERATION_TIMEOUTS, legacy.STEP_FILE_PATTERNS), saved):
                table.clear()
                table.update(values)
def merged_params(worker_params: Mapping[str, Any], stage_params: Mapping[str, Any]) -> dict[str, Any]:
    return {**worker_params, **stage_params}
