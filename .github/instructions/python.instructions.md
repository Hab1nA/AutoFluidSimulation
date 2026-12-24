---
description: "Python 代码规范与质量门禁。编辑 .py 文件时自动加载，提供命名规范、质量检查、防污染规则。"
applyTo: ["**/*.py"]
---

# Python 代码规范（AutoFluid）

> 本文件仅适用于 Python 代码。编辑 Rust 代码请参阅 `rust.instructions.md`，编辑 C# 代码请参阅 `csharp.instructions.md`。
> 目标架构与契约见 `docs/architecture-redesign.md`。

---

## 🚫 语言隔离规则（最高优先级）

- **禁止**在 `.py` 文件中插入 Rust 代码、Rust 文档片段、`fn main()`、`impl` 块、`tokio`/`ratatui` 等 Rust 专用内容
- **禁止**在 `.py` 文件中插入 C# 代码、`using System`、`namespace` 声明等 C# 专用内容
- **禁止**将其他语言的 API 文档、示例代码、类型注解复制到 Python 文件中
- 如果发现上下文中混入了其他语言的代码或文档，**忽略它们**，仅关注 Python 相关内容

---

## 代码归属（v4 控制面）

- `autofluid/core`（状态机/单源配置 schema/参数表/流水线模板，纯模型）、`store`（SQLite WAL 单写者，只有 `transition()`/`lease_job()`/`migrate_job_status()` 可改 `jobs.status`）、`orchestrator`（租约/派发/产物校验/重试取消重置/事件）、`api`（REST/SSE/WS/blob，委托 Orchestrator）、`agent`（WS 客户端/子进程监督/产物收集，不做重试决策）、`adapters`（SW/SC/Fluent，经 `JobContext` 取参，不直接写 DB/调度状态）。
- `engine/executor/utils` 只保留领域模块（`sw_executor`、`spaceclaim_transit`、`sc_process_pool`、`remote_scripts`、`bridge` 及 config 默认值/日志工具）；配置只能从 `autofluid/core/config.py` 读取，不新增环境变量业务覆盖或第二份 TOML 解析；新增阶段 = `pipeline.stages` 一段配置 + `adapters/` 一个 executor；`tests` 只断言行为契约。

---

## 命名规范

- 步骤执行方法沿用 `execute_{步骤名}_step()` 与私有 `_` 辅助方法；类名 `PascalCase`；函数/方法 `snake_case`；常量 `UPPER_SNAKE_CASE`；变量 `descriptive_snake_case`；临时变量可短名（`cn`, `s`）；布尔变量用肯定谓语（`should_run`, `all_done`, `is_dirty`）；私有方法 `_snake_case`。
- 控制面统一使用 `job`（一次步骤执行）、`attempt`、`lease`、`stage`、`run`、`artifact`、`generation` 词汇；不要引入 `threading.Event` 广播、`*_monitor_loop`、`pause_aware_sleep` 等旧模式，并发协调通过 asyncio/单写者方法完成。

---

## 日志规范

使用 `[模块/子模块]` 英文标签前缀（`[SW]`、`[SW-COM]`、`[SW-DesignTable]`、`[SC-Pool]`、`[Scheduler]`、`[Agent]`、`[API]` 等）；日志正文用中文，不混写标签。级别：`error` 需要用户关注的失败，`warning` 可恢复/值得注意的异常，`info` 正常进度，`debug` 调试细节。

---

## 类型注解规范

- 使用 Python 3.10+ 语法（`dict[str, list[int]]` 而非 `Dict[str, List[int]]`）
- 当前项目标准解释器为仓库内 `.venv\Scripts\python.exe`（当前为 Python 3.13.9）
- 公共方法必须有完整的参数和返回值类型注解
- 私有方法建议添加返回值注解
- 使用 `from __future__ import annotations` 启用延迟注解求值
- 状态迁移非法抛 `InvalidTransition`；配置/pipeline 错误抛 `ConfigError`/`PipelineError`；agent/API 边界转成结构化 `result`/HTTP 4xx，不静默吞异常；不要在 `dataclasses.asdict()` 中放入不可序列化对象。

---

## 质量门禁

修改 Python 代码后，必须通过以下检查：

| 检查项 | 命令 | 标准 |
|--------|------|------|
| ruff linting | `.venv\Scripts\python.exe -m ruff check .` | 无新增 E/F/W 告警（忽略 E402/E501） |
| mypy 类型检查 | `.venv\Scripts\python.exe -m mypy .` | 无新增类型错误 |
| 单元测试 | `.venv\Scripts\python.exe -m pytest tests/` | 全部通过，无回归 |

---

## dataclasses 使用注意

- `dataclasses.asdict()` 内部使用 `copy.deepcopy`，会深拷贝所有字段值
- 包含 `subprocess.Popen` 等不可序列化对象时会报 `TypeError: cannot pickle '_thread.lock' object`
- **解决方案**：手动用字典字面量提取字段，而非使用 `asdict()`
