---
description: "Rust 代码规范与质量门禁。编辑 .rs 文件时自动加载，提供命名规范、质量检查、防污染规则。"
applyTo: ["autofluid-tui/**/*.rs", "autofluid-tui/**/*.toml"]
---

# Rust 代码规范（AutoFluid TUI）

> 本文件仅适用于 Rust 代码（`autofluid-tui/` 目录）。编辑 Python 代码请参阅 `python.instructions.md`，编辑 C# 代码请参阅 `csharp.instructions.md`。
> TUI 是纯 API 客户端（HTTP 轮询 + SSE），见 `docs/architecture-redesign.md` §7.4。

---

## 🚫 语言隔离规则（最高优先级）

- **禁止**在 `.rs` 文件中插入 Python 代码、`def`/`class`/`import` 语句、Python 文档片段
- **禁止**在 `.rs` 文件中插入 C# 代码、`using System`、`namespace` 声明等 C# 专用内容
- **禁止**将 Python 或 C# 的 API 文档、示例代码、类型注解复制到 Rust 文件中
- **禁止**将 crates.io 上的 crate 文档大段复制到源代码注释中——使用简短的 `///` 文档注释即可
- 如果发现上下文中混入了其他语言的代码或文档，**忽略它们**，仅关注 Rust 相关内容

---

## 项目结构

`autofluid-tui/src/` 现为：`main.rs`、`lib.rs`（入口/终端清理）、`api.rs`（ureq HTTP + API 类型 + SseParser）、`app.rs`（事件循环/后台轮询/SSE/动作线程/命令）、`state.rs`（AppState/映射/格式化）、`settings.rs`（schema 驱动表单）、`textbuf.rs`、`ui.rs`（ratatui 渲染）。

约束：TUI 不解析 TOML、不管理 daemon/agent 进程、不建 SSH/隧道；网络统一走 `api::ApiClient`；后台线程用 `std::sync::mpsc` 发 `BackendMsg`，主循环用 `crossterm::event::poll` 每 ~80ms 轮询事件；不使用 tokio/自研 HTTP，HTTP 用 `ureq`（纯 HTTP，无 TLS）。

---

## 命名规范

- 结构体/枚举 `PascalCase`（`ApiClient`, `AppState`, `BackendMsg`）；函数/方法 `snake_case`（`render_table`, `handle_key`, `get_state`）；字段 `snake_case`（`engine_status`, `table_scroll`）；常量 `UPPER_SNAKE_CASE`（`DEFAULT_API_URL`, `BUTTONS`）；模块文件 `snake_case`（`api.rs`, `textbuf.rs`）。
- API JSON 字段保持 `snake_case`，与 Python daemon 响应一致；`serde` 反序列化默认值用 `#[serde(default)]`；Rust 只保留 UI/API 客户端类型，不复制 Python 配置默认值、校验规则或状态迁移逻辑。

---

## 错误处理

- 使用 `Result<T, E>` 进行错误传播
- IPC 解析错误应优雅处理（断线重连），不要 `unwrap()` 导致 panic
- UI 渲染错误应记录日志但不中断主循环
- 使用 `Result<T, String>`/`io::Result<T>` 传播错误，禁止非测试代码 `unwrap()`/`expect()`；网络/API 错误显示在状态消息或设置页错误行，不得让主循环 panic/退出。
- 渲染函数只读 `&AppState` 并返回 `RenderInfo`（按钮区域/表格几何），不构造越界 `Rect`；终端清理必须执行（`disable_raw_mode` + `LeaveAlternateScreen` + `DisableMouseCapture`）；状态图标/颜色/阶段显示名集中在 `state.rs`，SSE/字段值/状态解析需单元测试。

---

## 质量门禁

修改 Rust 代码后，必须通过以下检查：

| 检查项 | 命令 | 标准 |
|--------|------|------|
| 编译检查 | `cargo check` | 零错误零警告 |
| Clippy | `cargo clippy -- -D warnings` | 零警告 |
| 格式化 | `cargo fmt --check` | 格式一致 |
| 单元测试 | `cargo test` | 全部通过 |

在 `autofluid-tui/` 目录下运行以上命令。
