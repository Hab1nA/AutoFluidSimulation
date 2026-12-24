"""Execution context and executor protocol shared by agent and adapters."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol


def _noop_log(_stream: str, _text: str) -> None:
    return None


def _noop_progress(_fraction: float | None, _text: str) -> None:
    return None


@dataclass
class ExecutorOutcome:
    """Result returned by one executor invocation."""

    success: bool
    exit_code: int = 0
    error: str = ""
    cancelled: bool = False


@dataclass
class JobContext:
    """Everything an executor needs to run one assignment."""

    job_id: str
    attempt_no: int
    generation: int
    config_key: str
    config_params: dict[str, Any]
    stage_name: str
    executor: str
    stage_params: dict[str, Any]
    worker_params: dict[str, Any]
    paths: dict[str, str]
    inputs: list[dict[str, Any]]
    expected_outputs: dict[str, str]
    timeout_seconds: float
    blob_outputs: list[str] = field(default_factory=list)
    output_templates: dict[str, str] = field(default_factory=dict)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    log: Callable[[str, str], None] = _noop_log
    progress: Callable[[float | None, str], None] = _noop_progress
    _processes: list[Any] = field(default_factory=list, repr=False)
    _process_lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False
    )

    def track_process(self, process: Any) -> None:
        with self._process_lock:
            self._processes.append(process)

    def untrack_process(self, process: Any) -> None:
        with self._process_lock:
            try:
                self._processes.remove(process)
            except ValueError:
                pass

    def kill_processes(self) -> None:
        with self._process_lock:
            processes = list(self._processes)
        for process in processes:
            kill_process_tree(process)


class Executor(Protocol):
    """Callable adapter that executes one stage job on the local host."""

    name: str

    def run(self, ctx: JobContext) -> ExecutorOutcome: ...

    def shutdown(self) -> None: ...


def kill_process_tree(process: Any) -> None:
    """Terminate a subprocess and its children (best effort, cross-platform)."""
    poll = getattr(process, "poll", None)
    if callable(poll) and poll() is not None:
        return
    pid = getattr(process, "pid", None)
    if pid is None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
        except Exception:
            try:
                process.kill()
            except Exception:
                pass
        return
    killpg = getattr(os, "killpg", None)
    getpgid = getattr(os, "getpgid", None)
    sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
    try:
        if callable(killpg) and callable(getpgid):
            killpg(getpgid(pid), sigkill)
        else:
            process.kill()
    except Exception:
        try:
            process.kill()
        except Exception:
            pass


def new_process_group_kwargs() -> dict[str, Any]:
    """Return Popen kwargs that isolate the child process group."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}
