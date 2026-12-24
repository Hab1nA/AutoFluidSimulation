# ruff: noqa: E301, E302, E303, E305, E306
"""Single-source configuration schema and helpers; `autofluid_config.toml` is parsed and validated only here."""
from __future__ import annotations
import copy
import os
import re
from typing import Any, Literal
import tomli_w
import toml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
_WINDOWS_ABS_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")
class DaemonSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    listen: str = "127.0.0.1:8787"
    data_dir: str = "data/autofluid"
    log_dir: str = "logs/autofluid"
    log_level: str = "INFO"
    api_token: str = ""
    lease_ttl_seconds: float = Field(default=45.0, gt=0)
    heartbeat_interval_seconds: float = Field(default=10.0, gt=0)
    lease_reap_interval_seconds: float = Field(default=5.0, gt=0)
    dispatch_interval_seconds: float = Field(default=0.5, gt=0)
    max_events: int = Field(default=20000, ge=0)
class TableColumn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    column: int = Field(ge=1)
    type: Literal["float", "int", "str"] = "float"
class TableSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str
    sheet: str | None = None
    header_rows: int = Field(default=2, ge=0)
    key_column: int = Field(default=1, ge=1)
    columns: list[TableColumn] = Field(min_length=1)
    @model_validator(mode="after")
    def _validate_columns(self) -> "TableSettings":
        if self.key_column in {col.column for col in self.columns}:
            raise ValueError("table.key_column 不能同时作为参数列")
        names = [col.name for col in self.columns]
        if len(set(names)) != len(names):
            raise ValueError("table.columns 存在重复名称")
        return self
class WorkerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    hostname: str | None = None
    capabilities: list[str] = Field(default_factory=list)
    max_jobs: int = Field(default=1, ge=1)
    token: str = ""
    resources: dict[str, int] = Field(default_factory=dict)
    paths: dict[str, str] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)
    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("worker id 不能为空")
        return value
class StageConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    executor: str
    capabilities: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    batch_barrier: str | None = None
    inputs: dict[str, str] = Field(default_factory=dict)
    outputs: dict[str, str] = Field(default_factory=dict)
    blob_outputs: list[str] = Field(default_factory=list)
    timeout_seconds: float = Field(default=3600.0, gt=0)
    max_attempts: int = Field(default=1, ge=1)
    backoff_seconds: list[float] = Field(default_factory=list)
    retryable: bool = True
    resources: dict[str, int] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)
    @model_validator(mode="after")
    def _validate_stage(self) -> "StageConfig":
        if not self.name.strip():
            raise ValueError("stage name 不能为空")
        if self.batch_barrier == self.name:
            raise ValueError(f"stage {self.name} 不能把自身作为 batch_barrier")
        unknown_blob = [kind for kind in self.blob_outputs if kind not in self.outputs]
        if unknown_blob:
            raise ValueError(f"stage {self.name} 的 blob_outputs 引用了未声明的输出: {unknown_blob}")
        return self
class PipelineConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = "default"
    version: int = 1
    stages: list[StageConfig] = Field(default_factory=list)
    @model_validator(mode="after")
    def _validate_graph(self) -> "PipelineConfig":
        names = [stage.name for stage in self.stages]
        if len(set(names)) != len(names):
            raise ValueError("pipeline.stages 存在重复阶段名")
        by_name = {stage.name: stage for stage in self.stages}
        refs_by_stage: dict[str, set[str]] = {}
        for stage in self.stages:
            refs = set(stage.depends_on)
            if stage.batch_barrier:
                refs.add(stage.batch_barrier)
            missing = sorted(ref for ref in refs if ref not in by_name)
            if missing:
                raise ValueError(f"stage {stage.name} 引用了不存在的阶段: {missing}")
            refs_by_stage[stage.name] = refs
        indegree = {name: 0 for name in names}
        edges: dict[str, set[str]] = {name: set() for name in names}
        for stage in self.stages:
            for ref in refs_by_stage[stage.name]:
                edges[ref].add(stage.name)
                indegree[stage.name] += 1
        ready = [name for name in names if indegree[name] == 0]
        visited = 0
        while ready:
            visited += 1
            for nxt in sorted(edges[ready.pop(0)]):
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    ready.append(nxt)
        if visited != len(names):
            raise ValueError("pipeline.stages 存在循环依赖")
        return self
class AutoFluidConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    daemon: DaemonSettings = Field(default_factory=DaemonSettings)
    table: TableSettings | None = None
    workers: list[WorkerConfig] = Field(default_factory=list)
    pipeline: PipelineConfig = Field(default_factory=PipelineConfig)
def default_config_path() -> str:
    env_path = os.environ.get("AUTOFLUID_CONFIG", "").strip()
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return env_path or os.path.join(repo_root, "autofluid_config.toml")
def resolve_config_path(path: str | None = None) -> str:
    return os.path.abspath(path) if path else os.path.abspath(default_config_path())
def is_absolute_path(value: str) -> bool:
    return os.path.isabs(value) or bool(_WINDOWS_ABS_RE.match(value))
def resolve_path(value: str, base_dir: str) -> str:
    return value if is_absolute_path(value) else os.path.abspath(os.path.join(base_dir, value))
def config_base_dir(path: str) -> str:
    return os.path.dirname(os.path.abspath(path))
def load_config(path: str | None = None) -> AutoFluidConfig:
    config_path = resolve_config_path(path)
    if not os.path.exists(config_path):
        raise FileNotFoundError(f"配置文件不存在: {config_path}")
    try:
        import tomllib
        with open(config_path, "rb") as handle:
            raw = tomllib.load(handle)
    except ImportError:  # pragma: no cover - Python < 3.11
        raw = toml.load(config_path)
    if not isinstance(raw, dict):
        raise ValueError(f"配置文件顶层必须是表: {config_path}")
    try:
        config = AutoFluidConfig.model_validate(raw)
    except ValidationError as exc:
        raise ValueError(f"配置校验失败 ({config_path}): {exc}") from exc
    updates: dict[str, Any] = {field: value for field, env_key in (("data_dir", "AUTOFLUID_DATA_DIR"), ("log_dir", "AUTOFLUID_LOG_DIR")) if (value := os.environ.get(env_key, "").strip())}
    if updates:
        config = config.model_copy(update={"daemon": config.daemon.model_copy(update=updates)})
    return config
def _strip_none(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _strip_none(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_strip_none(item) for item in value]
    return value
def config_to_dict(config: AutoFluidConfig) -> dict[str, Any]:
    cleaned = _strip_none(config.model_dump(mode="json"))
    assert isinstance(cleaned, dict)
    return cleaned
def save_config(config: AutoFluidConfig, path: str) -> None:
    payload = tomli_w.dumps(config_to_dict(config))
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(payload)
    os.replace(tmp_path, path)
def deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged
def _list_index(segment: str, length: int) -> int:
    try:
        index = int(segment)
    except ValueError as exc:
        raise ValueError(f"列表索引无效: {segment!r}") from exc
    if index < 0 or index >= length:
        raise ValueError(f"列表索引越界: {segment} (长度 {length})")
    return index
def set_value_at_path(data: dict[str, Any], path: str, value: Any) -> None:
    segments = [segment for segment in path.split(".") if segment]
    if not segments:
        raise ValueError("配置路径不能为空")
    current: Any = data
    for index, segment in enumerate(segments[:-1]):
        nxt = segments[index + 1]
        if isinstance(current, list):
            current = current[_list_index(segment, len(current))]
        elif isinstance(current, dict):
            if segment not in current or not isinstance(current[segment], (dict, list)):
                current[segment] = [] if nxt.isdigit() else {}
            current = current[segment]
        else:
            raise ValueError(f"配置路径不可达: {path}")
    last = segments[-1]
    if isinstance(current, list):
        current[_list_index(last, len(current))] = value
    elif isinstance(current, dict):
        current[last] = value
    else:
        raise ValueError(f"配置路径不可达: {path}")
def _flatten_values(prefix: str, value: Any, out: list[dict[str, Any]]) -> None:
    if isinstance(value, dict):
        if not value:
            out.append({"path": prefix, "type": "object", "value": {}})
            return
        for key, item in value.items():
            _flatten_values(f"{prefix}.{key}" if prefix else str(key), item, out)
        return
    if isinstance(value, list):
        if not value:
            out.append({"path": prefix, "type": "array", "value": []})
            return
        for index, item in enumerate(value):
            _flatten_values(f"{prefix}.{index}", item, out)
        return
    kind = "boolean" if isinstance(value, bool) else "integer" if isinstance(value, int) else "number" if isinstance(value, float) else "string" if isinstance(value, str) else "null"
    out.append({"path": prefix, "type": kind, "value": value})
def config_schema_fields(config: AutoFluidConfig) -> list[dict[str, Any]]:
    fields: list[dict[str, Any]] = []
    _flatten_values("", config.model_dump(mode="json"), fields)
    return fields
def _env_token_suffix(worker_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", worker_id).strip("_").upper()
def resolve_api_token(config: AutoFluidConfig) -> str:
    return os.environ.get("AUTOFLUID_API_TOKEN", "").strip() or config.daemon.api_token
def resolve_agent_token(config: AutoFluidConfig, worker_id: str) -> str:
    env_value = os.environ.get(f"AUTOFLUID_AGENT_TOKEN_{_env_token_suffix(worker_id)}", "").strip()
    if env_value:
        return env_value
    return next((worker.token for worker in config.workers if worker.id == worker_id), "")
def configured_tokens(config: AutoFluidConfig) -> list[str]:
    tokens = [resolve_api_token(config), *(resolve_agent_token(config, w.id) for w in config.workers)]
    return [token for token in tokens if token]
def is_valid_token(config: AutoFluidConfig, token: str | None) -> bool:
    expected = configured_tokens(config)
    return True if not expected else bool(token) and token in expected
