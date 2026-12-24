# 🚀 AutoFluid — 火箭发动机 CFD 仿真全自动流水线

> **Pipeline Control Plane v4.0.0** — 持久任务调度 + 主动连接 worker agent
> 目标架构与设计说明见 [`docs/architecture-redesign.md`](docs/architecture-redesign.md)。

AutoFluid 用于批量执行火箭发动机喷注器构型的 CFD 仿真：从 Excel 参数表读取构型，
自动完成 **SolidWorks 建模导出 → SpaceClaim 几何转换 → Fluent Meshing → 求解 → 后处理**
全流程。控制面为单进程 asyncio 调度器 + SQLite 持久状态机，执行节点通过 WebSocket 主动注册与领取任务。

---

## 核心特性

- **单一配置源**：`autofluid_config.toml` 由 daemon 用一个 Pydantic schema 解析校验；TUI/CLI 通过 API 读写。
- **持久任务状态机**：`pending / running / succeeded / failed / cancelled` + 合法迁移表；attempt、generation、lease 均持久化。
- **租约与崩溃恢复**：worker 心跳续租；断线/租约过期自动回退 pending；旧 attempt/generation 结果被拒绝。
- **统一 worker agent**：spica/ocar 各跑 `autofluid-agent`，主动出站连接 daemon（Tailscale 私网），上报进度/日志/退出码/产物；无 SSH 执行、无隧道、无 flag 文件。
- **产物 manifest 校验**：每个阶段的期望输出由流水线定义声明；跨节点输入走内容寻址 blob（sha256）。
- **声明式流水线**：阶段、依赖、`batch_barrier`、输入输出模板、超时与重试都在 TOML 中定义。
- **版本化 API**：FastAPI 提供 REST + SSE 事件流 + agent WebSocket + blob 接口；OpenAPI 自动生成。
- **薄前端**：Rust TUI 是纯 API 客户端（HTTP + SSE），不再启停 daemon/worker、不建隧道、不改 TOML。
- **CLI 与自动化**：`python -m autofluid` 覆盖控制、查询、配置、doctor、旧状态库迁移。
- **保留领域资产**：SolidWorks COM 导出（含设计表预检/快照保护）、SpaceClaim Bridge、Fluent 脚本原样保留，由 `autofluid/adapters/` 包装。

---

## 系统架构

```text
                    ┌─────────────────────────────────────────┐
                    │ violet (Linux)                           │
                    │  autofluidd: python -m autofluid serve   │
                    │  ├─ FastAPI (REST / SSE / WS / blobs)   │
                    │  ├─ Orchestrator (调度 / 租约 / 状态机)  │
                    │  ├─ SQLite WAL (state + audit events)   │
                    │  └─ Blob store (content-addressed)      │
                    └───────▲───────────────────▲─────────────┘
                            │ HTTP/WS (Tailscale) │
              ┌─────────────┴──────┐   ┌─────────┴───────────────┐
              │ spica (Windows)    │   │ ocar (Windows)          │
              │  autofluid-agent   │   │  autofluid-agent        │
              │  ├─ SolidWorks     │   │  ├─ Fluent Meshing      │
              │  ├─ SpaceClaim     │   │  ├─ Fluent Solver       │
              │  └─ Rust TUI       │   │  └─ PostProcess 脚本    │
              └────────────────────┘   └─────────────────────────┘
```

| 组件 | 位置 | 职责 |
|---|---|---|
| `autofluidd` | `autofluid/api/server.py`、`orchestrator/`、`store/` | 唯一写者：配置校验、批次/任务状态机、租约回收、产物校验、API/SSE/WS |
| `autofluid-agent` | `autofluid/agent/`、`autofluid/adapters/` | 注册能力、领取任务、执行本地领域适配器、上报日志/进度/结果/产物 |
| `autofluid-tui` | `autofluid-tui/` | Rust ratatui 客户端（HTTP 轮询 + SSE），状态表格 / 日志 / schema 驱动设置 |
| `autofluid` CLI | `autofluid/cli.py` | 自动化、配置、任务控制、doctor、legacy 迁移 |
| 领域适配层 | `executor/sw_executor.py`、`engine/sc_process_pool.py`、`bridge/`、`executor/remote_scripts/` | 保留的 SolidWorks / SpaceClaim / Fluent 业务逻辑 |

### 目录结构

```text
AutoFluidSimulation/
├── autofluid/                    # 新控制面
│   ├── core/                     # 状态机、单源配置 schema、参数表、流水线模板
│   ├── store/                    # SQLite WAL 存储（jobs/attempts/artifacts/events）
│   ├── orchestrator/            # 调度、租约、结果校验、事件广播、blob 存储
│   ├── api/                      # FastAPI REST + SSE + /agent/v1 WebSocket
│   ├── agent/                    # AgentClient、JobContext、子进程监督
│   ├── adapters/                 # SolidWorks / SpaceClaim / Fluent 适配器
│   ├── migrate_legacy.py         # 旧 pipeline_state_*.db 迁移
│   └── cli.py                    # python -m autofluid
├── engine/                       # 保留领域模块：config 默认值 + sc_process_pool
├── executor/                     # sw_executor.py、spaceclaim_transit.py、remote_scripts/
├── bridge/SpaceClaimBridge/      # C# SpaceClaim Bridge
├── autofluid-tui/                # Rust TUI（API + SSE 客户端）
├── deploy/                       # systemd unit、Windows agent 服务安装脚本、部署指南
├── scripts/verify_sw_design_table.py  # 真机设计表验证脚本
├── tests/                        # autofluid 新测试 + 领域脚本/适配器测试
├── autofluid_config.toml         # 唯一配置源
├── autofluid_agent.toml.example  # agent 引导配置模板
└── docs/                         # 架构重塑方案、代码规范、Fluent 指标报告
```

---

## 快速开始（本机 / 单机验证）

```powershell
# 1. 安装依赖（仓库使用 .venv）
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 2. 校验配置
.\.venv\Scripts\python.exe -m autofluid config validate

# 3. 启动 daemon（API + 调度器，默认 autofluid_config.toml 的 daemon.listen）
.\.venv\Scripts\python.exe -m autofluid serve
# 或: python start_daemon.py / python main.py --daemon

# 4. 启动 worker agent（各执行节点）
.\.venv\Scripts\python.exe -m autofluid agent --config autofluid_agent.toml

# 5. 启动 TUI（另开终端）
$env:AUTOFLUID_API_URL = "http://127.0.0.1:8787"
$env:AUTOFLUID_API_TOKEN = ""     # 未配置 token 时为空
.\.venv\Scripts\python.exe start_client.py

# 6. 或使用 CLI
.\.venv\Scripts\python.exe -m autofluid status
.\.venv\Scripts\python.exe -m autofluid start
.\.venv\Scripts\python.exe -m autofluid jobs
```

- 配置中的相对路径（`table.source`、`[daemon] data_dir/log_dir`）相对于配置文件所在目录解析。
- 引导环境变量：`AUTOFLUID_CONFIG`、`AUTOFLUID_DATA_DIR`、`AUTOFLUID_LOG_DIR`、`AUTOFLUID_API_TOKEN`、`AUTOFLUID_AGENT_TOKEN_<ID>`、`AUTOFLUID_API_URL`（TUI/CLI）。
- 生产部署（violet systemd + spica/ocar 服务 + ocar 脚本同步）见 [`deploy/README.md`](deploy/README.md)。

---

## 配置（`autofluid_config.toml`）

| 节 | 说明 |
|---|---|
| `[daemon]` | `listen`、`data_dir`、`log_dir`、`log_level`、`api_token`、租约/心跳/派发周期 |
| `[table]` | 参数表 `source`（xlsx/xlsm/csv）、`header_rows`、`key_column`、`columns`（名称/列号/类型，任意参数个数） |
| `[[workers]]` | worker `id/hostname/capabilities/max_jobs/token/resources/paths/params` |
| `[pipeline]` + `[[pipeline.stages]]` | 阶段 `name/executor/capabilities/depends_on/batch_barrier/inputs/outputs/blob_outputs/timeout_seconds/max_attempts/backoff_seconds/retryable/resources/params` |

阶段模板变量：`{config}`、`{paths.<key>}`、`{artifact_name}`。示例（当前 `gen4` 配置摘要）：

```toml
[[pipeline.stages]]
name = "meshing"
executor = "fluent_meshing"
capabilities = ["fluent"]
depends_on = ["sc"]
inputs = { scdoc = "{paths.scdoc_dir}/{artifact_name}" }
outputs = { msh = "{paths.msh_dir}/model_gen4_{config}.msh.h5" }
timeout_seconds = 7200.0
max_attempts = 2
```

配置维护：

```powershell
python -m autofluid config validate
python -m autofluid config get --json
python -m autofluid config schema
python -m autofluid config set daemon.dispatch_interval_seconds 0.5
```

运行中可通过 API 修改（`PUT /api/v1/config`，支持完整/部分对象或 `{"path": ..., "value": ...}`），
daemon 校验后原子写回 TOML 并通过 `config_update` 推送连接到 worker；正在运行的批次的
流水线定义以创建时的快照为准。

---

## 流水线语义

1. **创建批次**：`start` 读取参数表（内容 hash）与流水线快照；相同 hash/快照复用活动批次，否则创建新 run。
2. **依赖**：`depends_on` 为同配置依赖；`batch_barrier` 需该阶段所有配置任务终结后才派发本阶段。
3. **租约**：`pending → running` 时写入 `lease_owner/lease_expires_at` 并创建 attempt；worker 心跳续租。
4. **失败重试**：按阶段 `max_attempts` / `backoff_seconds` / `retryable`；上游 failed/cancelled 会级联取消同配置下游。
5. **取消/重置**：`cancel` 取消任务及下游；`reset` 重置任务及下游并递增 `generation`（旧结果被拒绝）；`retry` 重新排队 failed/cancelled 任务及受影响下游。
6. **产物校验**：`succeeded` 必须上报全部期望输出 kind（路径匹配、size>0、sha256）；`blob_outputs` 中的产物需上传并通过 daemon 校验；不匹配直接 failed。
7. **批次完成**：全部任务终结后 run 状态置为 `completed/failed/cancelled`，daemon 引擎回到 `idle`。

---

## API 速查

前缀 `/api/v1`，鉴权 `Authorization: Bearer <token>`（token 为空表示开发模式）。

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/health` | 健康检查（免鉴权） |
| GET | `/state` | 引擎状态、当前 run 与阶段计数、worker 在线数 |
| GET | `/jobs`、`/jobs/{id}` | 任务列表 / 详情（attempts + artifacts） |
| POST | `/pipeline/start`、`/pause`、`/stop` | 启动/暂停/停止 |
| POST | `/jobs/{id}/retry`、`/cancel`、`/reset` | 任务操作 |
| GET/PUT | `/config` | 读取/更新配置（部分对象或 `path`+`value`） |
| POST | `/config/reload` | 从 TOML 重新加载 |
| GET | `/config/schema` | 展平后的 schema 字段（供 TUI 设置页） |
| GET | `/workers`、`/doctor` | worker 状态 / 自检 |
| GET | `/logs?since=&job_id=` | 增量任务日志 |
| GET | `/events` | SSE 事件流（支持 `Last-Event-ID` 重放） |
| PUT/GET | `/blobs/{sha256}` | 内容寻址产物上传/下载 |
| WS | `/agent/v1` | worker agent：register/heartbeat/started/progress/log/result/cancel/config_update/ping |

---

## TUI 操作

- 顶部：标题、引擎状态、当前批次、worker 在线数、日志计数、连接/SSE 状态、时间。
- 中部：任务表格（行=构型，列=阶段，状态图标+颜色）与日志面板（状态消息 / 任务日志）。
- 底部：命令输入行 + 按钮（Start / Pause / Stop / Settings / Help / Quit）。

命令：`start`、`pause`、`stop`（带确认）、`status`、`jobs [config]`、`workers`、`doctor`、
`retry|cancel|reset [job_id]`（默认作用于表格选中行）、`settings`、`filter <text|clear>`、
`export [filename]`、`help`、`quit`。

快捷键：`Tab`/`Shift+Tab` 切换焦点，`↑↓/PgUp/PgDn/Home/End` 滚动或选择，`Enter` 执行/编辑，
`Esc` 取消，`Ctrl+C` 退出；鼠标可点击按钮、表格行并滚轮滚动。设置页由 `/config/schema` 驱动，
`Enter` 编辑并立即 `PUT /config` 保存，`r` 重载配置。

---

## 旧配置与旧状态库迁移

```powershell
# 旧版多节 TOML -> v4 单一 schema（打印未映射项，可先 --dry-run）
python -m autofluid config migrate-legacy old_config.toml --dry-run
python -m autofluid config migrate-legacy old_config.toml --output autofluid_config.toml

# 旧 pipeline_state_*.db -> 新 runs/configs/jobs
python -m autofluid migrate-legacy data/pipeline_state_<fingerprint>.db --dry-run
python -m autofluid migrate-legacy data/pipeline_state_<fingerprint>.db
```

映射：`Completed → succeeded`、`Error → failed`、其余 → `pending`；新流水线未定义的阶段
（如旧 `transfer`）跳过并写入报告；旧库只读保留。

---

## 质量门

```powershell
# Python
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m mypy .
.\.venv\Scripts\python.exe -m pytest

# Rust (autofluid-tui/)
cargo fmt --check
cargo check
cargo clippy -- -D warnings
cargo test

# C# Bridge (bridge/SpaceClaimBridge/)
compile.bat
```

测试覆盖：状态机穷举、单源配置/参数表 schema、SQLite 存储、租约/断线/重启恢复/产物校验/
重试/取消/重置/barrier、REST/SSE/blob/WebSocket API、真实 uvicorn + 双 AgentClient 的
跨 worker blob 端到端流程、legacy 迁移、领域适配器与命令构造。

---

## 参考文档

- 架构与迁移方案（唯一架构事实来源）：[`docs/architecture-redesign.md`](docs/architecture-redesign.md)
- 代码规范：[`docs/code-style-guide.md`](docs/code-style-guide.md)
- Fluent 数据采集与指标报告：[`docs/Fluent仿真数据采集与五项研究指标计算报告.md`](docs/Fluent仿真数据采集与五项研究指标计算报告.md)
- 部署指南：[`deploy/README.md`](deploy/README.md)

> **版本**: v4.0.0 &nbsp;|&nbsp; **用途**: 学术研究（火箭发动机 CFD 批量仿真）
