# 🚀 AutoFluid — 火箭发动机 CFD 仿真全自动流水线

> **Pipeline Control Plane v4.0.0** — 持久任务调度 + 主动连接 worker agent
> 架构事实来源：[`docs/architecture-redesign.md`](docs/architecture-redesign.md)。

AutoFluid 批量执行火箭发动机喷注器 CFD 仿真：从 Excel 参数表读取构型，自动完成 **SolidWorks 建模导出 → SpaceClaim 几何转换 → Fluent Meshing → 求解 → 后处理**。控制面为单进程 asyncio 调度器 + SQLite 持久状态机，执行节点通过 WebSocket 主动注册领取任务。
## 架构与组件
```text
violet (Linux)  : autofluidd = FastAPI(REST/SSE/WS/blobs) + Orchestrator + SQLite WAL + Blob store + Event Bus
spica (Windows) : autofluid-agent(SolidWorks/SpaceClaim) + Rust TUI（纯 API 客户端）
ocar (Windows)  : autofluid-agent(Fluent Meshing/Solver/PostProcess)
```
- **单一配置源**：`autofluid_config.toml` 仅由 daemon `autofluid/core/config.py` 解析校验；TUI/CLI 经 API 读写。环境变量仅覆盖引导参数（`AUTOFLUID_CONFIG`、`AUTOFLUID_DATA_DIR`、`AUTOFLUID_LOG_DIR`、`AUTOFLUID_API_TOKEN`、`AUTOFLUID_AGENT_TOKEN_<ID>`、`AUTOFLUID_API_URL`）。
- **持久状态机**：`pending/running/succeeded/failed/cancelled` + 合法迁移表；lease/attempt/generation 持久化；唯一写者 `SQLiteStore`/`Orchestrator`，执行器只上报结果。
- **统一 worker agent**：spica/ocar 各跑 `autofluid-agent`，主动出站连接 `ws://<daemon>:8787/agent/v1`（Tailscale 私网），上报进度/日志/退出码/产物；无 SSH 执行、隧道、flag 文件；跨节点输入走 `blob://sha256`。
- **产物 manifest 校验**：期望输出由流水线声明（路径模板、size>0、sha256）；声明式流水线支持 `depends_on`、`batch_barrier`、`inputs/outputs/blob_outputs`、超时与重试。
- **版本化 API 与薄前端**：FastAPI `/api/v1` 提供 REST + SSE 事件流 + agent WS + blob 接口并自动生成 OpenAPI；Rust TUI 是纯 HTTP+SSE 客户端，不启停 daemon/worker、不建隧道、不改 TOML；`python -m autofluid` CLI 覆盖控制/查询/配置/doctor/迁移。
- **保留领域资产**：SolidWorks COM 导出（含设计表预检/快照保护）、SpaceClaim Bridge、Fluent 脚本原样保留，由 `autofluid/adapters/` 包装。
## 快速开始（本机 / 单机验证）
```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m autofluid config validate
.\.venv\Scripts\python.exe -m autofluid serve          # 或 python start_daemon.py / python main.py --daemon
.\.venv\Scripts\python.exe -m autofluid agent --config autofluid_agent.toml
$env:AUTOFLUID_API_URL = "http://127.0.0.1:8787"; $env:AUTOFLUID_API_TOKEN = ""   # 未配置 token 时为空
.\.venv\Scripts\python.exe start_client.py
.\.venv\Scripts\python.exe -m autofluid status; .\.venv\Scripts\python.exe -m autofluid start
```
- 配置中的相对路径（`table.source`、`[daemon] data_dir/log_dir`）相对配置文件所在目录解析。
- 生产部署（violet systemd + spica/ocar 服务 + ocar 脚本同步）见 [`deploy/README.md`](deploy/README.md)。

## 配置要点（`autofluid_config.toml`）
- `[daemon]`：`listen`、`data_dir`、`log_dir`、`log_level`、`api_token`、租约/心跳/派发周期；`[table]`：`source`（xlsx/xlsm/csv）、`header_rows`、`key_column`、`columns`（名称/列号/类型，任意参数个数）。
- `[[workers]]`：`id/hostname/capabilities/max_jobs/token/resources/paths/params`；`[pipeline]` + `[[pipeline.stages]]`：`name/executor/capabilities/depends_on/batch_barrier/inputs/outputs/blob_outputs/timeout_seconds/max_attempts/backoff_seconds/retryable/resources/params`。
- 模板变量：`{config}`、`{paths.<key>}`、`{artifact_name}`。当前 `gen4` 五阶段 `sw→sc→meshing→solver→postprocess`，`scdoc` 与 postprocess `metrics` 走 `blob_outputs`。
- 维护：`python -m autofluid config validate|get --json|schema|set daemon.dispatch_interval_seconds 0.5`。运行中 `PUT /api/v1/config` 支持完整/部分对象或 `{"path","value"}`，校验后原子写回 TOML 并 `config_update` 推送 worker；正在运行批次以创建时快照为准。

## 流水线语义
1. `start` 读取参数表（内容 hash）与流水线快照；相同 hash/快照复用活动 run，否则创建新 run。
2. `depends_on` 为同配置依赖；`batch_barrier` 需该阶段所有配置任务终结后才派发本阶段。
3. `pending→running` 写 `lease_owner/lease_expires_at` 并建 attempt；worker 心跳续租；断线/租约过期回 `pending`，旧 attempt/generation 结果拒绝。
4. 失败按阶段 `max_attempts`/`backoff_seconds`/`retryable` 重试；上游 failed/cancelled 级联取消同配置下游。
5. `cancel` 取消任务及下游；`reset` 重置任务及下游并递增 `generation`；`retry` 重新排队 failed/cancelled 任务及受影响下游。
6. `succeeded` 必须上报全部期望输出 kind（路径匹配、size>0、sha256）；`blob_outputs` 需上传并通过 daemon 校验，缺失或不匹配直接 failed。
7. 全部任务终结后 run 置 `completed/failed/cancelled`，daemon 引擎回 `idle`。

## API 与 TUI 速查
- `/api/v1`（`Authorization: Bearer <token>`，空 token 为开发模式）：`GET /health`（免鉴权）、`/state`、`/jobs`、`/jobs/{id}`、`/workers`、`/doctor`、`/logs?since=&job_id=`、`/events`（SSE，`Last-Event-ID` 重放）、`/config/schema`；`POST /pipeline/start|pause|stop`、`/jobs/{id}/retry|cancel|reset`、`/config/reload`；`GET/PUT /config`；`PUT/GET /blobs/{sha256}`；`WS /agent/v1`（register/heartbeat/started/progress/log/result/cancel/config_update/ping）。
- TUI：顶部标题/引擎状态/当前批次/worker 数/日志计数/SSE 状态/时间；中部任务表格（行=构型，列=阶段）+ 日志面板；底部命令栏（Start/Pause/Stop/Settings/Help/Quit）。命令 `start`、`pause`、`stop`（确认）、`status`、`jobs [config]`、`workers`、`doctor`、`retry|cancel|reset [job_id]`、`settings`、`filter <text|clear>`、`export [filename]`、`help`、`quit`；快捷键 `Tab`/`Shift+Tab`、方向键/翻页、`Enter` 执行/编辑、`Esc` 取消、`Ctrl+C` 退出，鼠标可点按钮/选行/滚动；设置页由 `/config/schema` 驱动，`Enter` 编辑并 `PUT /config`，`r` 重载。

## 旧配置与旧状态库迁移
```powershell
python -m autofluid config migrate-legacy old_config.toml --dry-run
python -m autofluid config migrate-legacy old_config.toml --output autofluid_config.toml
python -m autofluid migrate-legacy data/pipeline_state_<fingerprint>.db --dry-run
python -m autofluid migrate-legacy data/pipeline_state_<fingerprint>.db
```
映射：`Completed→succeeded`、`Error→failed`、其余→`pending`；新流水线未定义阶段（如旧 `transfer`）跳过并写入报告；旧库只读保留。

## 质量门与参考文档
```powershell
.\.venv\Scripts\python.exe -m ruff check .; .\.venv\Scripts\python.exe -m mypy .; .\.venv\Scripts\python.exe -m pytest
cd autofluid-tui; cargo fmt --check; cargo check; cargo clippy -- -D warnings; cargo test
cd bridge/SpaceClaimBridge; compile.bat
```
测试覆盖：状态机穷举、单源配置/参数表 schema、SQLite 存储、租约/断线/重启恢复/产物校验/重试/取消/重置/barrier、REST/SSE/blob/WS API、真实 uvicorn + 双 AgentClient 跨 worker blob 端到端流程、legacy 迁移、领域适配器与命令构造。

参考：[`docs/architecture-redesign.md`](docs/architecture-redesign.md)（唯一架构事实来源）、[`docs/code-style-guide.md`](docs/code-style-guide.md)、[`docs/Fluent仿真数据采集与五项研究指标计算报告.md`](docs/Fluent仿真数据采集与五项研究指标计算报告.md)、[`deploy/README.md`](deploy/README.md)。

> **版本**: v4.0.0 &nbsp;|&nbsp; **用途**: 学术研究（火箭发动机 CFD 批量仿真）
