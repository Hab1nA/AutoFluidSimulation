"""Executor registry for domain adapters."""

from __future__ import annotations

from autofluid.adapters.fluent import (
    FluentMeshingExecutor,
    FluentPostprocessExecutor,
    FluentSolverExecutor,
)
from autofluid.adapters.solidworks import SolidWorksAdapter
from autofluid.adapters.spaceclaim import SpaceClaimAdapter
from autofluid.agent.context import Executor


def default_executors() -> dict[str, Executor]:
    """Return fresh adapter instances keyed by stage executor name."""
    return {
        "solidworks": SolidWorksAdapter(),
        "spaceclaim": SpaceClaimAdapter(),
        "fluent_meshing": FluentMeshingExecutor(),
        "fluent_solver": FluentSolverExecutor(),
        "fluent_postprocess": FluentPostprocessExecutor(),
    }
