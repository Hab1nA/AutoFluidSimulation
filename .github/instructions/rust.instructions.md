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
- **禁止**将 crates.io 上的 crate 文档大段复制到源代码注释中——使用简短的 `///` 文档注释

---

## 模块结构

```text
autofluid-tui/
├── Cargo.toml
└── src/
    ├── main.rs        # 入口：调用 lib::run_tui
    ├── lib.rs         # 终端初始化/清理 + 模块导出
    ├── api.rs         # ureq HTTP 客户端、API 类型、SSE 解析（SseParser）
    ├── app.rs         # 事件循环、后台线程（轮询/SSE/动作）、命令执行
    ├── state.rs       # AppState、快照应用、状态/阶段显示映射、时间格式化
    ├── settings.rs    # schema 驱动设置表单状态与字段值解析
    ├── textbuf.rs     # 单行文本编辑缓冲区
    └── ui.rs          # ratatui 渲染（头部/表格/日志/设置/帮助/确认弹层）
```

约束：

- TUI 不解析 TOML、不管理 daemon/agent 进程、不建立 SSH/隧道；这些属于 daemon/systemd/CLI。
- 网络请求统一走 `api::ApiClient`；不要在 `ui.rs`/`state.rs` 直接发请求。
- 后台线程通过 `std::sync::mpsc` 向主循环发送 `BackendMsg`；主循环用
  `crossterm::event::poll` 每 ~80ms 轮询事件并清空 channel。
- 不使用 `tokio` 或自研 HTTP；HTTP 使用 `ureq`（纯 HTTP，无 TLS 依赖）。

---

## 命名规范

| 类别 | 风格 | 示例 |
|------|------|------|
| 结构体/枚举 | `PascalCase` | `ApiClient`, `AppState`, `BackendMsg` |
| 函数/方法 | `snake_case` | `render_table()`, `handle_key()`, `get_state()` |
| 字段 | `snake_case` | `engine_status`, `table_scroll` |
| 常量 | `UPPER_SNAKE_CASE` | `DEFAULT_API_URL`, `BUTTONS` |
| 模块文件 | `snake_case` | `api.rs`, `textbuf.rs` |

API JSON 字段保持 snake_case，与 Python daemon 的响应一致（`serde` 反序列化默认值 `#[serde(default)]`）。

---

## 错误处理与 UI 约束

- 使用 `Result<T, String>`/`io::Result<T>` 传播错误，禁止在非测试代码中 `unwrap()`/`expect()`
- 网络/API 错误应显示在状态消息或设置页错误行，不得让主循环 panic/退出
- 渲染函数只读 `&AppState`，返回 `RenderInfo`（按钮区域/表格几何）；不要在校验失败时构造越界 `Rect`
- 终端清理必须执行（`disable_raw_mode` + `LeaveAlternateScreen` + `DisableMouseCapture`）
- 状态图标/颜色/阶段显示名集中在 `state.rs`；解析函数需有单元测试（SSE、字段值、状态处理）

---

## 质量门禁

在 `autofluid-tui/` 目录下运行：

| 检查项 | 命令 | 标准 |
|---|---|---|
| 格式化 | `cargo fmt --check` | 一致 |
| 编译 | `cargo check` | 零错误零警告 |
| Clippy | `cargo clippy -- -D warnings` | 零警告 |
| 单元测试 | `cargo test` | 全部通过 |
