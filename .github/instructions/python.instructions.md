---
description: "Python 代码规范与质量门禁。编辑 .py 文件时自动加载，提供命名规范、质量检查、防污染规则。"
applyTo: ["**/*.py"]
---

# Python 代码规范（AutoFluid）

> 本文件仅适用于 Python 代码。编辑 Rust 代码请参阅 `rust.instructions.md`，编辑 C# 代码请参阅 `csharp.instructions.md`。
> 目标架构与契约见 `docs/architecture-redesign.md`。

---

## 🚫 语言隔离规则（最高优先级）

- **禁止**在 `.py` 文件中插入 Rust 代码、`fn main()`、`impl` 块、`tokio`/`ratatui` 等 Rust 专用内容
- **禁止**在 `.py` 文件中插入 C# 代码、`using System`、`namespace` 声明等 C# 专用内容
- 不要将其他语言的 API 文档、示例代码复制到 Python 文件中

---

## 代码归属（v4 控制面）

| 目录 | 职责 | 约束 |
|---|---|---|
| `autofluid/core/` | 状态机、单源配置 schema、参数表、流水线模板 | 纯函数/数据模型，不做 I/O 编排 |
| `autofluid/store/` | SQLite WAL 单写者 | 只有 `transition()`/`lease_job()`/`migrate_job_status()` 可改 `jobs.status` |
| `autofluid/orchestrator/` | 租约、派发、产物校验、重试/取消/重置、事件 | 执行器只上报结果，不直接改状态 |
| `autofluid/api/` | FastAPI REST/SSE/WS/blob 与鉴权 | 业务逻辑委托 Orchestrator，不复制规则 |
| `autofluid/agent/` | WebSocket agent、进程监督、产物收集 | 不做重试决策、不持久化调度状态 |
| `autofluid/adapters/` | 领域适配器（SW/SC/Fluent） | 通过 `JobContext` 取参数；不直接写 DB/调度状态 |
| `engine/`、`executor/`、`utils/` | 保留的领域模块与工具 | 仅 `engine/config.py` 默认值 + `get_step_filename` 与 `sc_process_pool` 保留 |
| `tests/` | 新控制面测试 + 保留的领域测试 | 只断言行为契约，不锁死内部实现细节 |

配置只能从 `autofluid/core/config.py` 读取；不要新增环境变量业务覆盖或第二份 TOML 解析。
新增阶段 = `pipeline.stages` 一段配置 + `autofluid/adapters/` 一个 executor。

---

## 命名规范

| 类别 | 风格 | 示例 |
|------|------|------|
| 类名 | `PascalCase` | `Orchestrator`, `SQLiteStore`, `WorkerAgent` |
| 函数/方法 | `snake_case` | `dispatch_tick()`, `lease_job()`, `render_template()` |
| 常量 | `UPPER_SNAKE_CASE` | `JOB_RUNNING`, `MAX_ATTEMPTS` |
| 变量 | `descriptive_snake_case` | `config_key`, `stage_status`, `pending_jobs` |
| 私有方法 | `_snake_case` | `_verify_artifacts()`, `_resolve_inputs()` |

- 标识符用英文，注释/日志/用户界面文本用中文
- 方法名以动词开头（`execute_`, `verify_`, `resolve_`）
- 布尔变量使用肯定谓语（`should_run`, `is_connected`）

### 控制面词汇

统一使用 `job`（一次步骤执行）、`attempt`（一次重试尝试）、`lease`（执行租约）、
`stage`（流水线阶段）、`run`（批次）、`artifact`（产物清单条目）、`generation`（重置代际）。
不要引入 `threading.Event` 广播、`*_monitor_loop`、`pause_aware_sleep` 等旧模式；
新代码的并发协调通过 asyncio/单写者方法完成。

---

## 日志规范

使用 `[模块/子模块]` 英文标签前缀：`[SW]`、`[SW-COM]`、`[SW-DesignTable]`、`[SC-Pool]`、
`[Scheduler]`、`[Agent]`、`[API]` 等。日志正文使用中文，级别语义：

- `logger.error()`：需要用户关注的失败
- `logger.warning()`：可恢复或值得注意的异常
- `logger.info()`：正常进度
- `logger.debug()`：调试细节

---

## 类型注解与错误处理

- 使用 Python 3.10+ 语法（`dict[str, list[int]]`），公共方法必须有完整参数/返回注解
- `from __future__ import annotations`
- 状态迁移非法抛 `InvalidTransition`；配置/pipeline 错误抛 `ConfigError`/`PipelineError`；
  agent/API 边界把错误转成结构化 `result`/HTTP 4xx，不静默吞异常
- 不要在 `dataclasses.asdict()` 中放入不可序列化对象

---

## 质量门禁

修改 Python 代码后运行（使用仓库 `.venv`）：

| 检查项 | 命令 | 标准 |
|---|---|---|
| ruff | `.venv\Scripts\python.exe -m ruff check .` | 无告警 |
| mypy | `.venv\Scripts\python.exe -m mypy .` | 无类型错误 |
| 测试 | `.venv\Scripts\python.exe -m pytest` | 全部通过 |
