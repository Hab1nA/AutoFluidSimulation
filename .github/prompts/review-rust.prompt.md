---
description: "Use when: 全面审查 Rust TUI 代码质量、规范性和健壮性，迭代修复直至通过所有检查。触发词：审查 Rust、review rust、Rust 代码审查、Rust code review。"
agent: "agent"
---

# Rust 代码全面审查与修复

> **本 Prompt 仅审查 Rust 代码。** Python 代码请使用 `review-python.prompt.md`，C# 代码请使用 `review-csharp.prompt.md`。

## 审查前准备

1. 阅读 `.github/instructions/rust.instructions.md`，掌握 Rust 代码规范
2. 阅读 `AGENTS.md` 了解项目架构、关键交互逻辑和高风险兼容区
3. 阅读 `README.md` 和 `docs/code-style-guide.md`（Rust 命名规范部分），了解项目全貌

## 🚫 语言隔离规则

- **只审查 `autofluid-tui/` 下的 `.rs` 和 `.toml` 文件**，不要查看或引用 `.py` 或 `.cs` 文件的内容
- 如果在审查过程中发现与 Python/C# 的接口交互问题，记录为"跨语言接口问题"，但**不要修改**非 Rust 文件
- 不要在建议中混入其他语言的代码片段或 API

## 审查范围

仅限 `autofluid-tui/` 目录下的所有 Rust 文件：

- `src/main.rs` + `src/lib.rs` — 入口与终端初始化/清理
- `src/api.rs` — ureq HTTP 客户端、API 类型、SSE 解析
- `src/app.rs` — 主事件循环、后台轮询/SSE/动作线程、命令执行
- `src/state.rs` — AppState、快照应用、状态/阶段显示映射、时间格式化
- `src/settings.rs` — schema 驱动设置表单与字段值解析
- `src/textbuf.rs` — 单行文本编辑缓冲区
- `src/ui.rs` — ratatui 渲染组件
- `Cargo.toml` — 依赖配置

## 【审查流程】

### 第 1 步：全面系统性审查

分批次审查所有 Rust 文件，重点评估：

- **代码质量**：可读性、可维护性、性能优化、是否符合 Rust 惯用法（idiomatic Rust）
- **编码规范性**：是否符合 `rust.instructions.md` 中的命名规范、文档注释要求
- **代码健壮性**：`Result`/`Option` 使用是否正确、是否过度使用 `unwrap()`、panic 风险
- **并发与网络**：后台线程是否通过 channel 与主循环通信、UI 循环是否会阻塞在网络上、ureq 超时与 SSE 重连是否合理
- **接口匹配度**：`api.rs` 类型/字段是否与 Python daemon API 响应一致（含 `#[serde(default)]`）、SSE 解析是否正确、配置字段是否经 schema API 获取
- **依赖关系合理性**：`Cargo.toml` 依赖是否合理、是否有未使用的依赖
- **UI 与状态管理**：ratatui 渲染逻辑、状态更新的响应性、事件处理的完整性

### 第 2 步：迭代修复循环

1. 初次审查后记录所有发现的问题
2. 针对问题进行代码修改
3. 修改完成后立即开展二次审查
4. 如二次审查仍发现问题，继续修改并再次审查
5. 如此循环迭代，直至连续两次审查均未发现任何代码问题

### 第 3 步：测试验证

```bash
cd autofluid-tui
cargo check
cargo clippy -- -D warnings
cargo test
```

如测试失败，修复问题后重新测试，直到全部通过。

### 第 4 步：代码清理与优化

- 识别并移除所有冗余代码、未使用的变量/函数/`use` 导入
- 清理多余的注释内容
- 优化代码组织结构以提升逻辑清晰度和可扩展性
- 确保最终交付的代码达到高质量、高可维护性标准
