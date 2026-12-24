"""Job state machine and shared control-plane constants."""

from __future__ import annotations

from enum import Enum


class JobStatus(str, Enum):
    """Single-job lifecycle states (see docs/architecture-redesign.md §4.2)."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATUSES: frozenset[JobStatus] = frozenset(
    {JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED}
)

ALLOWED_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.PENDING: frozenset({JobStatus.RUNNING, JobStatus.CANCELLED}),
    JobStatus.RUNNING: frozenset(
        {
            JobStatus.SUCCEEDED,
            JobStatus.PENDING,
            JobStatus.FAILED,
            JobStatus.CANCELLED,
        }
    ),
    JobStatus.FAILED: frozenset({JobStatus.PENDING}),
    JobStatus.CANCELLED: frozenset({JobStatus.PENDING}),
    JobStatus.SUCCEEDED: frozenset({JobStatus.PENDING}),
}


class InvalidTransition(ValueError):
    """Raised when a job state transition is not allowed by the state machine."""

    def __init__(self, job_id: str, from_status: str, to_status: str) -> None:
        self.job_id = job_id
        self.from_status = from_status
        self.to_status = to_status
        super().__init__(
            f"非法状态迁移: job={job_id} {from_status} -> {to_status}"
        )


def parse_status(value: str) -> JobStatus:
    """Return a JobStatus for a serialized status string."""
    try:
        return JobStatus(value)
    except ValueError as exc:
        raise ValueError(f"未知任务状态: {value!r}") from exc


def validate_transition(job_id: str, from_status: str, to_status: str) -> None:
    """Validate a transition, raising InvalidTransition when disallowed."""
    src = parse_status(from_status)
    dst = parse_status(to_status)
    if dst not in ALLOWED_TRANSITIONS[src]:
        raise InvalidTransition(job_id, src.value, dst.value)


def is_terminal(status: str) -> bool:
    """Return True when the status string is a terminal state."""
    return parse_status(status) in TERMINAL_STATUSES
