---
description: "Use when: 全面审查 Python 代码质量、规范性和健壮性，迭代修复直至通过所有检查。触发词：审查 Python、review python、Python 代码审查、Python code review。"
agent: "agent"
---

# Python 代码全面审查与修复

> **本 Prompt 仅审查 Python 代码。** Rust 代码请使用 `review-rust.prompt.md`，C# 代码请使用 `review-csharp.prompt.md`。

## 审查前准备

1. 阅读 `.github/instructions/python.instructions.md`，掌握 Python 代码规范
2. 阅读 `AGENTS.md` 了解项目架构、关键交互逻辑和高风险兼容区
3. 阅读 `README.md` 和 `docs/code-style-guide.md`，了解项目全貌
4. 使用仓库内 `.venv\Scripts\python.exe` 执行所有 Python 检查，不使用裸 `python`

## 🚫 语言隔离规则

- **只审查 `.py` 文件**，不要查看或引用 `.rs` 或 `.cs` 文件的内容
- 如果在审查过程中发现与 Rust/C# 的接口交互问题，记录为"跨语言接口问题"，但**不要修改**非 Python 文件
- 不要在建议中混入其他语言的代码片段或 API

## 审查范围

仅限以下 Python 文件：

- `autofluid/` — 控制面（core/store/orchestrator/api/agent/adapters/cli）
- `executor/` — 领域适配器（sw_executor、spaceclaim_transit、remote_scripts）
- `engine/` — 保留领域模块（sc_process_pool、config 默认值）
- `utils/` — 工具模块（logger、process_utils、excel_reader、tui_launcher、log_paths）
- `tests/` — 测试文件
- `main.py`、`start_client.py`、`start_daemon.py`、`scripts/verify_sw_design_table.py` — 入口/验证脚本

**重点审查**：状态迁移是否只经 `SQLiteStore.transition/lease_job`；租约/attempt/generation 防护；产物校验；配置单源（不得新增第二份 TOML/env 业务覆盖）；异常是否被静默吞掉或泄漏到 agent 协议之外。

## 【审查流程】

### 第 1 步：全面系统性审查

分批次审查所有 Python 文件，重点评估：

- **代码质量**：可读性、可维护性、性能优化
- **编码规范性**：是否符合 `python.instructions.md` 中的命名规范、日志风格、类型注解要求
- **代码健壮性**：错误处理机制、边界条件处理、异常捕获
- **潜在功能性问题**：逻辑错误、竞态条件、资源泄漏、`subprocess.Popen` 不可序列化等
- **接口匹配度**：Python 模块间的接口是否一致、参数是否匹配
- **依赖关系合理性**：模块间依赖是否合理、是否复用了已有通用模块
- **Agent/协议重点**：消息 schema、心跳续租、取消/超时与旧 attempt 结果丢弃、blob 校验、子进程树终止

### 第 2 步：迭代修复循环

1. 初次审查后记录所有发现的问题
2. 针对问题进行代码修改
3. 修改完成后立即开展二次审查
4. 如二次审查仍发现问题，继续修改并再次审查
5. 如此循环迭代，直至连续两次审查均未发现任何代码问题

### 第 3 步：测试验证

```bash
.venv\Scripts\python.exe -m pytest tests/ -v
```

如测试失败，修复问题后重新测试，直到全部通过。

### 第 4 步：代码清理与优化

- 识别并移除所有冗余代码、已弃用功能模块及未使用的变量/函数
- 清理多余的注释内容
- 优化代码组织结构以提升逻辑清晰度和可扩展性
- 确保最终交付的代码达到高质量、高可维护性标准
