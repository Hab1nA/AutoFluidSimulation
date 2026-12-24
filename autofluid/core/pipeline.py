"""Declarative pipeline helpers: topology, templates and downstream queries."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from autofluid.core.config import PipelineConfig, StageConfig


class PipelineError(ValueError):
    """Raised when a pipeline definition or template cannot be evaluated."""


class _PathView:
    """Attribute view over the worker `paths` mapping for format templates."""

    def __init__(self, paths: Mapping[str, str]) -> None:
        self._paths = paths

    def __getattr__(self, name: str) -> str:
        try:
            return self._paths[name]
        except KeyError as exc:
            raise PipelineError(f"模板引用了未配置的路径键: paths.{name}") from exc


def render_template(
    template: str,
    *,
    config_key: str,
    paths: Mapping[str, str],
    artifact_name: str = "",
) -> str:
    """Render a stage template with `{config}`, `{paths.<key>}`, `{artifact_name}`."""
    try:
        return template.format(
            config=config_key,
            paths=_PathView(paths),
            artifact_name=artifact_name,
        )
    except (KeyError, IndexError, AttributeError, ValueError) as exc:
        raise PipelineError(f"模板渲染失败 {template!r}: {exc}") from exc


def basename(path: str) -> str:
    """Return the basename for POSIX or Windows separators."""
    normalized = path.replace("\\", "/").rstrip("/")
    return normalized.rsplit("/", 1)[-1]


def normalize_path(path: str) -> str:
    """Normalize separators for cross-platform path comparison."""
    normalized = path.replace("\\", "/")
    while "//" in normalized:
        normalized = normalized.replace("//", "/")
    return normalized


def pattern_from_template(template: str) -> str:
    """Return the filename pattern for legacy domain adapters."""
    return basename(template)


@dataclass(frozen=True)
class StagePlan:
    """Resolved stage metadata for a pipeline."""

    order: list[str]
    stages: dict[str, StageConfig]
    dependencies: dict[str, frozenset[str]]
    downstream: dict[str, tuple[str, ...]]


class PipelineDefinition:
    """Validated pipeline view with dependency, barrier and template helpers."""

    def __init__(self, pipeline: PipelineConfig) -> None:
        self.pipeline = pipeline
        self.stages: dict[str, StageConfig] = {stage.name: stage for stage in pipeline.stages}
        self._decl_index = {
            stage.name: index for index, stage in enumerate(pipeline.stages)
        }
        self._dependencies = {
            stage.name: frozenset(self._stage_deps(stage))
            for stage in pipeline.stages
        }
        self.order = self._topological_order()
        self._downstream = {
            name: tuple(
                other
                for other in self.order
                if other != name and name in self._transitive_deps(other)
            )
            for name in self.order
        }

    @staticmethod
    def _stage_deps(stage: StageConfig) -> set[str]:
        deps = set(stage.depends_on)
        if stage.batch_barrier:
            deps.add(stage.batch_barrier)
        return deps

    @property
    def stage_names(self) -> list[str]:
        return list(self.order)

    def dependencies(self, stage_name: str) -> frozenset[str]:
        """Direct dependencies of a stage (same-config + batch barrier)."""
        return self._dependencies.get(stage_name, frozenset())

    def downstream(self, stage_name: str) -> tuple[str, ...]:
        """Transitive downstream stages, in topological order."""
        return self._downstream.get(stage_name, ())

    def _transitive_deps(self, stage_name: str) -> set[str]:
        seen: set[str] = set()
        stack = list(self._dependencies.get(stage_name, ()))
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            stack.extend(self._dependencies.get(current, ()))
        return seen

    def _topological_order(self) -> list[str]:
        names = list(self.stages.keys())
        indegree = {
            name: len(self._dependencies[name]) for name in names
        }
        ready = sorted(
            [name for name in names if indegree[name] == 0],
            key=lambda name: self._decl_index[name],
        )
        ordered: list[str] = []
        while ready:
            current = ready.pop(0)
            ordered.append(current)
            for name in names:
                if current in self._dependencies[name]:
                    indegree[name] -= 1
                    if indegree[name] == 0:
                        ready.append(name)
            ready.sort(key=lambda name: self._decl_index[name])
        if len(ordered) != len(names):
            raise PipelineError("流水线存在循环依赖")
        return ordered

    def render_outputs(
        self, stage: StageConfig, config_key: str, paths: Mapping[str, str]
    ) -> dict[str, str]:
        """Render every declared output kind to its concrete path."""
        return {
            kind: render_template(
                template, config_key=config_key, paths=paths
            )
            for kind, template in stage.outputs.items()
        }

    def render_input_target(
        self,
        template: str,
        *,
        config_key: str,
        paths: Mapping[str, str],
        artifact_name: str,
    ) -> str:
        """Render the target path for a materialized input artifact."""
        return render_template(
            template,
            config_key=config_key,
            paths=paths,
            artifact_name=artifact_name,
        )


def stage_plan(pipeline: PipelineConfig) -> StagePlan:
    """Build a :class:`PipelineDefinition` and return its public plan."""
    definition = PipelineDefinition(pipeline)
    return StagePlan(
        order=definition.order,
        stages=definition.stages,
        dependencies=dict(definition._dependencies),
        downstream=dict(definition._downstream),
    )


def parse_pipeline_snapshot(snapshot_json: str) -> PipelineDefinition:
    """Parse a stored run pipeline snapshot back into a definition."""
    import json

    try:
        raw: Any = json.loads(snapshot_json)
    except json.JSONDecodeError as exc:
        raise PipelineError(f"流水线快照不是有效 JSON: {exc}") from exc
    config = PipelineConfig.model_validate(raw)
    return PipelineDefinition(config)
