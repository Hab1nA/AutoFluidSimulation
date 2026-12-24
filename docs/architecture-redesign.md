# AutoFluid 架构重塑方案：控制面重构

> 状态：已实施（v4.0.0，2026-12-24；实施记录见 §16）<br>
> 日期：2026-12-24<br>
> 适用范围：`autofluid/`、`engine/`、`executor/`、`utils/`、`autofluid-tui/`、`deploy/`、`scripts/`<br>
> 关联文档：`docs/code-style-guide.md`、`docs/Fluent仿真数据采集与五项研究指标计算报告.md`、`README.md`、`deploy/README.md`

---

## 0. 一句话结论

**保留领域适配层，重做控制面。**

SolidWorks COM 导出、SpaceClaim Bridge、Fluent 脚本这些踩坑换来的领域知识是资产；
用十几个线程、五种配置源、两套 SSH 实现和一堆 flag 文件拼出来的调度器是负债。
目标架构不是"更好的多线程流水线"，而是**单事件循环的持久任务系统 + 主动连接的 worker agent + 单一配置源 + 版本化 API + 声明式流水线**。

这是一次大改，但不是推倒重写：预计净删除 1.2 万行以上，新增不超过 8 千行。

---

## 1. 现状基线（为什么必须换控制面）

### 1.1 生产拓扑

```text
spica (Windows)  : Rust TUI + LocalWorker + SolidWorks / SpaceClaim
violet (Linux)   : PipelineDaemon + SQLite + IPCServer + RemoteExecutor
ocar (Windows)   : 唯一远程工作站（Meshing / Solver / PostProcess）
```

violet 经 Tailscale 转发直连 ocar。多工作站动态调度、反向隧道、TUI 内运维属于
旧拓扑遗留，生产环境并不使用。

### 1.2 规模与资产分布

| 层 | 规模 | 判定 |
|---|---|---|
| `executor/sw_executor.py`、`executor/spaceclaim_transit.py`、`engine/sc_process_pool.py`、`bridge/SpaceClaimBridge/Program.cs` | ~4,400 行 | **领域资产，保留** |
| `executor/remote_scripts/*`（Fluent/SpaceClaim 脚本） | ~2,000 行 | **领域资产，保留** |
| `engine/scheduler/*`、`engine/daemon.py`、`engine/state_manager.py`、`engine/task_runner.py`、`engine/local_worker*.py`、`engine/file_monitor.py`、`engine/workstation_ssh_recovery.py` | ~11,500 行 | 控制面，**替换** |
| `executor/remote_executor.py`、`utils/ssh_client.py`、`tools/workstation_tunnel.py` | ~5,800 行 | 远程执行/运维，**替换或删除** |
| `autofluid-tui/src/worker_mgr.rs`、`daemon_mgr.rs`、`settings/*`、`ipc/client.rs`、`lib.rs` | ~16,500 行 | 前端承担了运维与配置，**大幅瘦身** |
| `ipc/*`、`public CLI`、`scripts/*.ps1` | ~1,500 行 | 自定义协议与部署脚本，**删除** |

### 1.3 核心病灶

1. **调度器是手写多线程 + sleep 轮询，不是调度器。**
   全仓库 52 处 `time.sleep` / `pause_aware_sleep`；暂停/停止靠
   `PauseGuard`、`external_start()`、`finalize_external_start()` 修补竞态；
   `start_pipeline` 用递归（深度上限 3）处理断点续传；
   `reset_generation` 只存在内存，daemon 重启即归零；
   到处是"重复入队检测"和"完成后再确认状态"的防御代码。
2. **状态机缺失。**
   7 个裸字符串，`StateManager.set_step_status()` 只校验是否在枚举内，
   任何组件可以改任何步骤为任何状态；没有合法迁移表、attempt 记录和审计。
   "完成"大量依赖文件存在 + mtime 比较，是跨批次产物污染（F4）的根因。
3. **配置至少五套来源。**
   TOML（import 时加载成 `_TOML_CONFIG`）+ 环境变量 + `.env` +
   Rust 侧独立 `SettingsConfig` 默认值与校验 + TUI 整文件 SSH 回写服务器。
   一个字段的语义在 Python/Rust 各写一份，F7–F10 类错误是必然结果。
4. **前端承担部署运维。**
   Rust TUI 中约 1.1 万行在管理 SSH 隧道、远程 daemon 启停、`.env`/TOML 同步、
   worker 准备；同样的事 `tools/workstation_tunnel.py` 和 PowerShell 脚本又做一遍。
   没有 headless 自动化入口。
5. **前后端契约靠约定。**
   自定义换行 JSON over TCP，命令常量手抄两份，无版本、无 schema。
   `ipc/server.py` 宣称"命令执行串行化"，实际每连接线程直接调 handler，无锁；
   共享状态靠各模块自觉加锁。TUI 每秒轮询 `get_dashboard`，日志塞进轮询响应后
   还要按字节预算裁剪。
6. **远程执行协议是 SSH + schtasks + flag 文件。**
   文件名 hash 当任务身份，每 10 秒 SSH 查文件，60 秒 grace period，
   无 exit code、无结构化结果、无 stdout 流、取消靠 taskkill。
   `UNKNOWN_REMOTE`、隔离定时器、进度文件匹配都是缺协议的补丁。
   而仓库里已有更好的 `LocalWorker` 主动连接模式，却只用在 spica。
7. **通用性为零。**
   `configs` 表固定 `param1..param4`，Excel 固定第 3 行起、第 2–5 列；
   阶段名和顺序字面量散落全模块；产物名 `model_gen4_*` 写死在远程脚本里。
   换一个模型名、参数个数或阶段就要改几十个文件。

### 1.4 判定

主要矛盾不是性能（上限由 GUI 软件和网络决定），而是**可靠性、可维护性、通用性**。
修修补补无法消除病灶，因为病灶在模型上，不在实现细节上。

---

## 2. 目标与边界

### 2.1 目标

1. 任何时刻只有一个写者在改状态；所有状态变化合法且可审计。
2. daemon 或 agent 任意时刻崩溃后重启，不丢任务、不重复执行、不接受过期结果。
3. 配置只有一个事实来源，由 daemon 单语言解析校验。
4. 执行节点协议结构化：租约、心跳、进度、日志、退出码、产物清单、取消。
5. 对外一个版本化 API；TUI、CLI、脚本共用，不再有 UI 专属运维逻辑。
6. 流水线与参数表声明化：换参数个数、模型名、阶段顺序只需改配置。
7. 代码量净减，部署从"15 个脚本 + 隧道 + TUI 操作"收敛为两个服务进程。

### 2.2 非目标（明确不做）

- 不引入 Temporal/Dagster/Prefect/Airflow 等外部编排器：单机、数百任务、
  Windows GUI 执行器，引入的运维成本大于收益。设计上保留 lease/attempt/heartbeat
  语义，未来需要多节点多用户时可机械迁移。
- 不重写领域脚本的业务逻辑（SW COM、SpaceClaim、Fluent 命令）。
- 不引入容器化：SolidWorks/SpaceClaim/Fluent 是 Windows GUI 程序。
- 不保留多工作站动态分配/迁移/反向隧道；未来需要多工作站时，注册更多 agent 即可。
- 不在 v1 做 Web UI；API 先服务 TUI、CLI 与自动化，Web 面板随时可接。
- 不把 LLM/agent 放进任务执行关键路径（见 §14）。

### 2.3 保留资产（禁止重写）

| 资产 | 位置 | 迁移方式 |
|---|---|---|
| SolidWorks 设计表预检与逐构型导出 | `executor/sw_executor.py` | 包一层 adapter，保持内部逻辑 |
| SpaceClaim C# Bridge | `bridge/SpaceClaimBridge/`、`engine/sc_process_pool.py`、`executor/spaceclaim_transit.py` | 保持接口，去掉调度器状态耦合 |
| Fluent/SpaceClaim 远程脚本 | `executor/remote_scripts/` | 原样保留，参数改为显式传入 |
| 状态库历史与断点续传语义 | `data/pipeline_state_*.db` | 编写一次性迁移到新 `jobs` 表 |
| 领域测试断言 | `tests/` 中对 SW/SC/Fluent 行为的断言 | 改为 adapter 契约测试后保留 |

### 2.4 删除清单

| 目标 | 处置 | 约计 |
|---|---|---|
| `engine/scheduler/**`、`engine/daemon.py`、`engine/state_manager.py`、`engine/task_runner.py`、`engine/local_worker*.py`、`engine/file_monitor.py`、`engine/workstation_ssh_recovery.py` | 由 `autofluid` 包替代 | ~11.5k |
| `ipc/**`、`engine/config_fingerprint.py` | 由 HTTP/WS API + 新 schema 替代 | ~0.6k |
| `executor/remote_executor.py`、`executor/cleaner.py` 的远程部分 | 由 agent 执行 + daemon 清理任务替代 | ~3.4k |
| `utils/ssh_client.py`、`tools/workstation_tunnel.py`、`tools/autofluid_cli.py` | 删除；SSH 仅留最小部署辅助；新 CLI 基于 API | ~3.4k |
| `autofluid-tui/src/worker_mgr.rs`、`daemon_mgr.rs`、`settings/config_io.rs`、`settings/validation.rs`、`ipc/protocol.rs` | 删除；`settings` 改为 schema 驱动表单；`ipc/client.rs` 改 HTTP+SSE 客户端 | ~9k |
| `scripts/start_*_tunnel.ps1`、反向隧道、窗口启动脚本 | 由服务安装脚本替代 | ~15 个脚本 |
| 测试中只验证旧内部实现（线程/队列/monitor 循环）的用例 | 删除 | — |

---

## 3. 目标架构

### 3.1 拓扑

```text
                    ┌─────────────────────────────────────────┐
                    │ violet (Linux)                           │
                    │  autofluidd (单进程, asyncio)            │
                    │  ├─ HTTP/WS API (FastAPI)               │
                    │  ├─ Orchestrator (调度/租约/状态机)      │
                    │  ├─ SQLite WAL (state + audit)          │
                    │  ├─ Blob store (内容寻址产物)            │
                    │  └─ Event Bus (SSE 推送 / 日志)          │
                    └───────▲───────────────────▲─────────────┘
                            │ HTTPS/WS (Tailscale)│
              ┌─────────────┴──────┐   ┌─────────┴───────────────┐
              │ spica (Windows)    │   │ ocar (Windows)          │
              │  autofluid-agent   │   │  autofluid-agent        │
              │  ├─ SolidWorks     │   │  ├─ Fluent Meshing      │
              │  ├─ SpaceClaim     │   │  ├─ Fluent Solver       │
              │  └─ 本地适配器      │   │  └─ PostProcess 脚本     │
              │  Rust TUI (纯客户端)│   │                         │
              └────────────────────┘   └─────────────────────────┘
```

- 所有 worker 都是 **主动出站** 连接 daemon，不开放入站端口、不建反向隧道。
- TUI 与 CLI 都是 API 客户端，不再直接管理 daemon/worker/SSH/配置文件。
- daemon 是唯一写者；SQLite 是唯一状态存储。

### 3.2 进程与职责

| 进程 | 位置 | 职责 | 不做什么 |
|---|---|---|---|
| `autofluidd` | violet | 配置校验、批次/任务状态机、调度、租约回收、产物校验、API、事件推送 | 不调用 COM、不跑 Fluent、不写远程配置文件 |
| `autofluid-agent` | spica、ocar | 注册能力、领取任务、启动/停止本地子进程、上报进度/日志/结果/产物 | 不持久化调度状态、不做跨任务协调、不直接改 daemon 状态 |
| `autofluid-tui` | spica | 展示状态/日志、发送控制命令、schema 驱动设置表单 | 不启停 daemon/worker、不建隧道、不改 TOML、不校验配置 |
| `autofluid` CLI | 任意 | 自动化、部署检查、运维操作，全部走 API | — |

### 3.3 四个不可谈判的契约

1. **状态机契约**：状态与合法迁移集中定义，唯一 `transition()` 入口；执行器只上报结果。
2. **产物契约**：每个 job 的期望产物由流水线定义声明；`succeeded` 必须伴随 manifest
   （路径、大小、sha256）；不再用"文件存在/mtime"推断完成。
3. **配置契约**：`autofluid_config.toml` 单源，daemon 单语言 schema 解析校验；
   agent 本地只保留引导配置（daemon 地址、token）。
4. **worker 协议契约**：所有执行节点说同一种结构化协议（lease + heartbeat +
   进度/日志 + 结果 + 取消），不区分"本机 worker"和"远程执行器"。

---

## 4. 调度核心

### 4.1 任务模型

- **run**：一次批次运行，绑定参数表、流水线定义快照、模型/脚本版本。
- **job**：`(run, config, stage)` 的最小执行单元。
- **attempt**：job 的一次执行尝试；重试递增 `attempt_no`。
- **lease**：job 在某个 worker 上的执行租约，带过期时间。
- **generation**：job 的代数；用户 reset 时递增，用于拒绝过期结果。
- **artifact**：job 产物清单条目（kind/path/size/sha256/storage）。

### 4.2 状态机

单 job 状态（仅 5 个，衍生状态由计算得出）：

| 状态 | 含义 |
|---|---|
| `pending` | 等待执行（依赖未满足或等待租约） |
| `running` | 已被 worker 租用执行中 |
| `succeeded` | 成功且产物已校验 |
| `failed` | 终态失败（不可重试或尝试耗尽） |
| `cancelled` | 被用户/依赖失败/重置取消 |

合法迁移（其他一律抛 `InvalidTransition` 并记录审计）：

| from | to | 触发 |
|---|---|---|
| `pending` | `running` | 调度器授予租约 |
| `running` | `succeeded` | worker 结果通过校验 |
| `running` | `pending` | 租约过期 / 可重试失败 / worker 失联 |
| `running` | `failed` | 不可重试错误或 attempt 耗尽 |
| `running` | `cancelled` | 取消请求被 worker 确认或租约过期 |
| `pending` | `cancelled` | 取消 / 上游失败 / 重置 |
| `failed` | `pending` | 用户 retry |
| `cancelled` | `pending` | 用户 retry / reset |
| `succeeded` | `pending` | 用户 reset（同时 `generation += 1`） |

不变量：

- 同一 job 任意时刻最多一个 `running` attempt（部分唯一索引保证）。
- `running` 必须有 `lease_owner` 与 `lease_expires_at`。
- `succeeded` 必须已写入并通过期望产物校验。
- 旧 `attempt_no` 或旧 `generation` 的结果一律丢弃并记审计。
- `pause` 只停止派发新租约；`stop` 发送取消并等待确认；语义不再靠全局 Event 广播。

### 4.3 SQLite schema

```sql
CREATE TABLE runs (
  run_id TEXT PRIMARY KEY,
  pipeline_id TEXT NOT NULL,
  pipeline_snapshot TEXT NOT NULL,      -- 流水线定义 JSON 快照
  table_hash TEXT NOT NULL,             -- 参数表内容 hash
  created_at REAL NOT NULL,
  status TEXT NOT NULL
);

CREATE TABLE configs (
  run_id TEXT NOT NULL,
  config_key TEXT NOT NULL,             -- 任意字符串，不再强制整数
  params TEXT NOT NULL,                 -- JSON object，任意列
  PRIMARY KEY (run_id, config_key)
);

CREATE TABLE jobs (
  job_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  config_key TEXT NOT NULL,
  stage TEXT NOT NULL,
  status TEXT NOT NULL,
  attempt_no INTEGER NOT NULL DEFAULT 0,
  generation INTEGER NOT NULL DEFAULT 0,
  lease_owner TEXT,
  lease_expires_at REAL,
  available_at REAL NOT NULL DEFAULT 0, -- 重试退避后的可派发时间
  error TEXT NOT NULL DEFAULT '',
  result_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  UNIQUE (run_id, config_key, stage)
);

CREATE TABLE attempts (
  attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  attempt_no INTEGER NOT NULL,
  worker_id TEXT,
  started_at REAL,
  finished_at REAL,
  exit_code INTEGER,
  error TEXT NOT NULL DEFAULT '',
  expected_json TEXT NOT NULL DEFAULT '{}', -- 派发时渲染的期望产物
  result_json TEXT NOT NULL DEFAULT '{}',
  UNIQUE (job_id, attempt_no)
);

CREATE TABLE artifacts (
  artifact_id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  attempt_no INTEGER NOT NULL,
  kind TEXT NOT NULL,
  name TEXT NOT NULL DEFAULT '',        -- 后续阶段 input 模板的 {artifact_name}
  location TEXT NOT NULL,               -- agent://ocar/D:/... 或 blob://sha256
  size INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  created_at REAL NOT NULL
);

CREATE TABLE workers (
  worker_id TEXT PRIMARY KEY,
  hostname TEXT NOT NULL,
  capabilities TEXT NOT NULL,           -- JSON
  version TEXT NOT NULL,
  last_seen_at REAL NOT NULL,
  connected INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE events (
  event_id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  type TEXT NOT NULL,
  job_id TEXT,
  worker_id TEXT,
  from_status TEXT,
  to_status TEXT,
  payload TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE engine_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL                  -- engine_status: idle | running | paused
);
```

索引：`jobs(run_id,status)`、`jobs(lease_owner)`、`attempts(job_id)`、
`artifacts(job_id)`、`events(type,event_id)`，以及部分唯一索引
`idx_one_open_attempt ON attempts(job_id) WHERE finished_at IS NULL`。

只允许单写连接（daemon 内部串行化写入）；WAL 供 TUI/CLI 只读查询。
`events` 表既做审计也是 SSE 断线重放的来源。

### 4.4 租约、心跳与崩溃恢复

- daemon 派发：`status pending → running`，写 `lease_owner/lease_expires_at`，
  经 WS 发送 `assign`。
- agent 每 10s 心跳；daemon 续租（默认 `heartbeat_interval_seconds=10`、`lease_ttl_seconds=45`）。
- 租约过期或 WS 断开：job 回 `pending`，`attempt_no` 保留在 attempts 历史中；
  重新派发产生新 attempt。
- worker 重连后先收到 `cancel`（若有）或新的 `assign`；旧结果按
  `attempt_no/generation` 被拒绝。
- daemon 崩溃重启：从 SQLite 恢复；所有 `running` 且租约未过期的 job 等待租约到期
  或 worker 重连确认；不做"猜文件是否存在"的恢复扫描。

### 4.5 重试、取消、重置

- 重试策略写在阶段定义：`max_attempts`、`backoff_seconds`、`retry_on`
  （exit code / 错误类别 / 超时）。基础设施错误不消耗业务重试。
- 取消：daemon → `cancel {job_id}` → agent 终止进程树并回 `job_result(cancelled)`；
  超时未确认则租约过期强制回收。
- 重置：`transition` 到 `pending` 并 `generation += 1`；同 config 下游 job
  一并重置（与现语义一致，逻辑集中一处）。

### 4.6 声明式流水线

`autofluid_config.toml` 中的流水线定义（示意）：

```toml
[pipeline]
id = "gen4"
version = 1

[[pipeline.stages]]
name = "sw"
executor = "solidworks"
capabilities = ["solidworks"]
outputs = ["step/{config}.step"]
timeout_seconds = 3600
max_attempts = 2

[[pipeline.stages]]
name = "sc"
executor = "spaceclaim"
capabilities = ["spaceclaim"]
depends_on = ["sw"]
outputs = ["scdoc/{config}.scdoc"]
timeout_seconds = 600

[[pipeline.stages]]
name = "meshing"
executor = "fluent_meshing"
capabilities = ["fluent"]
depends_on = ["sc"]
outputs = ["msh/{config}.msh.h5"]
timeout_seconds = 7200

[[pipeline.stages]]
name = "solver"
executor = "fluent_solver"
capabilities = ["fluent"]
depends_on = ["meshing"]
batch_barrier = "meshing"        # 等价于原来的全局 Barrier
outputs = ["case/{config}.cas.h5", "case/{config}.dat.h5"]
timeout_seconds = 54000

[[pipeline.stages]]
name = "postprocess"
executor = "fluent_postprocess"
capabilities = ["fluent"]
depends_on = ["solver"]
outputs = ["metrics/{config}.csv"]
timeout_seconds = 14400
```

- `depends_on` 为同配置依赖；`batch_barrier` 为跨配置屏障（当前全局 Barrier 的泛化）。
- 非目标阶段可直接从定义中增删；阶段名不再出现在调度代码里。
- 执行器映射到 adapter：`executor` 只是 adapter 的注册名。

### 4.7 并发模型

- 单进程 `asyncio` 事件循环：调度循环、租约回收、WS 连接、API 全部同一循环。
- 状态写操作集中在 `Orchestrator` 的同步方法（内部串行，无锁）；SQLite 写入
  通过单写连接/短事务完成（必要时放到线程池，避免阻塞事件循环）。
- 不再有 per-stage 线程、monitor loop、`threading.Event`、`time.sleep` 轮询。
- 性能上限由 GUI 软件与网络决定，控制面延迟目标是**状态变化到 UI 小于 1 秒**。

### 4.8 与旧状态的迁移

- 一次性脚本把 `pipeline_state_<fingerprint>.db` 的 `steps` 映射为
  `runs/configs/jobs`；`Completed` → `succeeded`，`Error` → `failed`，
  `Running/Retrying/UnknownRemote` → `pending`（重启后重新租约），
  `Waiting/Paused` → `pending`。
- 旧库只读保留；迁移脚本必须可干跑（`--dry-run`）。

---

## 5. Worker Agent 协议

### 5.1 进程模型

- 每台执行机一个 `autofluid-agent`（Windows 服务，开机自启，崩溃自动重启）。
- spica：能力 `solidworks`、`spaceclaim`；ocar：能力 `fluent`。
- 本地引导配置只包含：daemon 地址、`agent_id`、token（或 token 文件路径）。
  业务路径、超时等由 daemon 在 `register_ack` 中下发。
- agent 内部：WS 客户端 + 任务执行器 + 子进程监督（超时、kill 进程树）+
  日志/进度节流上报。

### 5.2 传输与鉴权

- 实现采用 `ws://<daemon>:<port>/agent/v1`（blob 走同端口 `http://`），在 Tailscale 私网内运行
  （链路已由 WireGuard 加密）；如需要 TLS，可在 uvicorn 前挂反向代理并改用 `wss://`/`https://`。
- 鉴权：每 worker 独立 token（`AUTOFLUID_AGENT_TOKEN_<ID>` 或配置）；register 握手与 blob 请求时校验。
- 消息：JSON 对象帧；日志按行上报（SSE 推送给客户端）。二进制产物走 HTTP blob 接口。

### 5.3 消息集

| 方向 | 消息 | 关键字段 |
|---|---|---|
| agent → daemon | `register` | agent_id, hostname, version, capabilities, token, active_jobs |
| daemon → agent | `register_ack` | worker{id, paths, params, max_jobs, resources, capabilities}, heartbeat_interval_seconds, lease_ttl_seconds |
| agent → daemon | `heartbeat` | active_jobs[] |
| agent → daemon | `checks` | 本机工具路径/版本/交互会话检查，供 `doctor` 汇总 |
| daemon → agent | `assign` | job_id, attempt_no, generation, run_id, config_key, config_params, stage{name,executor,params,blob_outputs}, inputs[{kind,source,sha256,target,name}], expected_outputs{kind:path}, output_templates{kind:template}, blob_outputs[], timeout_seconds |
| agent → daemon | `started` | job_id, attempt_no, generation |
| agent → daemon | `progress` | job_id, attempt_no, generation, fraction, text（≤1Hz） |
| agent → daemon | `log` | job_id, attempt_no, generation, stream, chunk |
| agent → daemon | `result` | job_id, attempt_no, generation, status, exit_code, error, artifacts[{kind,name,location,size,sha256}] |
| daemon → agent | `cancel` | job_id, reason |
| daemon → agent | `config_update` | 同 `register_ack.worker` + 心跳/租约参数 |
| 双向 | `ping`/`pong` | — |

注册时 `active_jobs` 用于 daemon 重启后的对账：仍在 agent 上运行的 job 保留租约，
其余 `running` job 立即回退 `pending`。daemon 还记录 `job.started`、`job.retry_scheduled`、
`job.result_rejected` 等审计事件。

agent 本地不做重试决策；除进程崩溃/超时终止外，失败原样上报，由 daemon 按策略重试。

### 5.4 产物与传输

- agent 上报的产物带 `location`：本地保留用 `agent://<id>/<abs_path>`，
  需要集中存储用 `blob://<sha256>`。
- blob 接口：`PUT /api/v1/blobs/{sha256}`（agent 上传）、
  `GET /api/v1/blobs/{sha256}`（agent 下载输入）。
- 策略：spica 的 SW/SC 产物和 ocar 的大型 Fluent 结果默认 `in_place`
  （只登记路径/大小/hash，不搬数据）；SCDOC 等跨节点输入走 blob。
  transfer 阶段从"固定阶段"变为"daemon 确保目标 agent 所需输入已就位"。
- 成功判定：daemon 校验上报的 artifacts 覆盖全部 `expected_outputs` kind：
  - `in_place`（`agent://<worker>/<path>`）：路径模板匹配、size>0、sha256 格式合法（由 agent 计算上报）；
  - `blob`：location 必须为 `blob://<sha256>`，daemon 重新计算/校验 blob sha256 与大小并持久化。
  缺失或不匹配直接 `failed`，不再有 `UNKNOWN_REMOTE`。

### 5.5 本地阶段的特殊约束

- SW COM 必须在交互式桌面会话运行：部署侧通过用户登录计划任务
  （`deploy/install_agent_task.ps1`，仅用于 spica 启动 agent）让 agent 运行在桌面会话；
  ocar 可用 NSSM Windows 服务（`deploy/install_agent_service.ps1`）或同样计划任务。
  控制面不再使用 `schtasks` 派发/轮询远程任务。
- 单槽位/资源约束：worker 配置 `max_jobs` 与阶段 `resources`（如
  `cores`/`slots`）由 daemon 匹配；替代 `sc_max_slots` 和强制 1 槽位的特殊代码。
- 暂停/取消在本地表现为：不再接收新 `assign`；`cancel` 触达时终止对应子进程树。

---

## 6. 配置单源

### 6.1 唯一配置文件

`autofluid_config.toml` 由 daemon 用单一 schema 解析：

```toml
[daemon]
listen = "0.0.0.0:8787"
data_dir = "/var/lib/autofluid"
log_dir = "/var/log/autofluid"

[table]
source = "data/model.xlsx"
header_rows = 2
key_column = 1
columns = [
  { name = "p1", column = 2 },
  { name = "p2", column = 3 },
  { name = "p3", column = 4 },
  { name = "p4", column = 5 },
]

[[workers]]
id = "spica"
hostname = "spica"
capabilities = ["solidworks", "spaceclaim"]
[workers.paths]
sw_exe = "C:/Program Files/SOLIDWORKS Corp/SOLIDWORKS/SLDWORKS.exe"
step_dir = "C:/Users/XKZ/Documents/VSCode Projects/AutoFluidSimulation/data/step"
scdoc_dir = "C:/Users/XKZ/Documents/VSCode Projects/AutoFluidSimulation/data/scdoc"

[[workers]]
id = "ocar"
hostname = "ocar"
capabilities = ["fluent"]
[workers.paths]
working_dir = "D:/xkz_1020/workingdir"
msh_dir = "D:/xkz_1020/msh"
result_dir = "D:/xkz_1020/case"
metrics_dir = "D:/xkz_1020/metrics"

# [pipeline] / [[pipeline.stages]] 见 §4.6
```

（worker 的完整路径字段以实际迁移为准；关键是它们只出现在一处。）

### 6.2 环境变量的唯一合法用途

只允许引导参数：
- daemon：`AUTOFLUID_CONFIG`、`AUTOFLUID_DATA_DIR`、`AUTOFLUID_LOG_DIR`、`AUTOFLUID_API_TOKEN`、
  `AUTOFLUID_AGENT_TOKEN_<ID>`；
- agent：`AUTOFLUID_AGENT_CONFIG`、`AUTOFLUID_AGENT_ID`、`AUTOFLUID_DAEMON_URL`、`AUTOFLUID_AGENT_TOKEN`；
- TUI / CLI：`AUTOFLUID_API_URL`、`AUTOFLUID_API_TOKEN`。

业务参数（超时、核数、路径）不得再读环境变量；`.env` 自动同步逻辑删除。

### 6.3 迁移与兼容

- 一次性迁移命令 `python -m autofluid config migrate-legacy old.toml [--output new.toml] [--dry-run]`
  把旧 TOML 节/键映射到新 schema（`spica`/`ocar` workers + 默认 gen4 流水线），并打印未映射字段。
- 运行时不再保留旧节名的兼容分支。
- TUI 设置页经 `GET /api/v1/config/schema` 渲染字段与校验；
  `PUT /api/v1/config` 提交后 daemon 校验、原子落盘、热更新受影响组件。

---

## 7. 外部 API 与前端

### 7.1 API 形态

- HTTP/JSON + FastAPI（自动生成 OpenAPI），路径前缀 `/api/v1`。
- 事件流：`GET /api/v1/events`（SSE），支持 `Last-Event-ID` 重放。
- 认证：`Authorization: Bearer <api_token>`；agent 单独 token。
- 契约测试基于 OpenAPI schema，TUI/CLI 不再手抄命令常量。

### 7.2 核心接口

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/v1/health` | daemon 健康、版本 |
| GET | `/api/v1/state` | 引擎状态 + 各步骤计数 + 当前批次 |
| GET | `/api/v1/jobs?run=&status=` | 任务列表/筛选 |
| GET | `/api/v1/jobs/{id}` | 任务详情 + attempts + artifacts |
| POST | `/api/v1/pipeline/start` | 启动/继续 |
| POST | `/api/v1/pipeline/pause` | 停止派发新任务 |
| POST | `/api/v1/pipeline/stop` | 取消运行中任务 |
| POST | `/api/v1/jobs/{id}/retry` | 重试失败/取消任务（级联重置受影响下游） |
| POST | `/api/v1/jobs/{id}/cancel` | 取消任务及下游 |
| POST | `/api/v1/jobs/{id}/reset` | 重置任务及下游并递增 generation |
| POST | `/api/v1/config/reload` | 重载配置 |
| GET/PUT | `/api/v1/config` | 读取/更新配置（完整/部分对象或 `{"path","value"}`，带校验并原子写回 TOML） |
| GET | `/api/v1/config/schema` | 设置页字段（展平 path/type/value）与 JSON schema |
| GET | `/api/v1/workers` | agent 在线状态与能力 |
| GET | `/api/v1/doctor` | daemon 自检（参数表/流水线/worker/数据目录） |
| GET | `/api/v1/logs?since=&job_id=&limit=` | 增量任务日志（服务端过滤） |
| GET | `/api/v1/events` | SSE 事件流，支持 `Last-Event-ID` |
| PUT/GET | `/api/v1/blobs/{sha256}` | 内容寻址产物传输（上传校验 sha256） |

### 7.3 事件类型

`job.state_changed`、`job.started`、`job.progress`、`job.log`、`job.retry_scheduled`、
`job.result_rejected`、`job.migrated`、`worker.connected`、`worker.disconnected`、
`worker.checks`、`pipeline.state_changed`、`run.completed`、`config.reloaded`。
日志走独立 SSE 流或节流推送，不再塞进状态轮询响应。

### 7.4 TUI 瘦身

- 保留：渲染、事件处理、状态表格、日志查看、命令栏。
- 替换：`ipc/client.rs` → API + SSE 客户端；`settings/*` → schema 驱动表单；
  `lib.rs` 中所有 daemon/worker 生命周期后台任务删除。
- 删除：`worker_mgr.rs`、`daemon_mgr.rs`（SSH/隧道/配置同步/进程管理）。
- TUI 不再提供"启动/停止 daemon、worker、隧道"按钮；这些由服务管理器和 CLI 负责。

### 7.5 CLI 与自动化

`python -m autofluid` 命令基于同一 API/配置：`serve`、`agent`、`status`、`start`、
`pause`、`stop`、`jobs`、`job`、`retry`、`cancel`、`reset`、`logs`、`events`、`workers`、
`doctor`、`config validate/get/schema/set`、`migrate-legacy`。CI/脚本不需要理解内部协议。

---

## 8. 通用性与产物模型

### 8.1 参数表 schema

- 任意列、任意类型、任意 config key（字符串）；旧 `param1..param4` 通过
  `[table].columns` 表达，不再写死列数。
- 参数表内容 hash 记入 `runs.table_hash`；表变化即新 run。

### 8.2 产物命名与校验

- 路径模板由阶段 `outputs` 声明（`{config}` 等占位），不再写死 `model_gen4_*`。
- 每个产物记录 `size`、`sha256`、`location`；支持 `in_place` 与 `blob` 两种存储。
- 完成判据：manifest 校验通过；不再比较 mtime，不再信任"文件存在"。

### 8.3 批次对比与追溯

- `run` 级别保存流水线快照、参数表 hash、各 attempt 的退出码与产物 hash。
- 结果收集与指标汇总消费同一 manifest；blob 产物经 `/api/v1/blobs/{sha256}` 下载/校验，
  不同 run 可按 job detail 中的产物 hash 对比。
- `postprocess` 指标 CSV 挂在 job 产物；默认 gen4 配置将 `metrics` 纳入 `blob_outputs`，
  daemon 侧留存并可按 sha256 下载，报告生成脚本可复用。

### 8.4 阶段扩展方式

新增阶段 = 在 `[[pipeline.stages]]` 加一段 + 在 adapter 注册表加一个执行器；
不需要改调度器、状态枚举或前端。

---

## 9. 部署与运维

### 9.1 服务形态

| 组件 | 安装方式 | 配置 |
|---|---|---|
| `autofluidd` | systemd unit（violet） | `/etc/autofluid/config.toml`；数据 `/var/lib/autofluid` |
| `autofluid-agent` | Windows 服务（NSSM 或原生 service wrapper，spica/ocar） | `C:\ProgramData\AutoFluid\agent.toml`（仅引导） |
| `autofluid-tui` | 本地可执行文件 | 环境变量/命令行给 daemon 地址 |

- 删除：反向隧道、tunnel watchdog、`start_*_window.ps1`、TUI 内 daemon/worker 启停、
  `.env` 同步、远程 TOML 上传、`schtasks` 包装。
- SSH 仅作为一次性部署/升级通道（可选，不在运行时路径）。
- 升级：daemon 重启保留 SQLite 状态；agent 重启后重连并恢复租约；均不影响正在运行的
  外部进程（Fluent 进程由 agent 启停，重连后按 job 查询/续租）。

### 9.2 网络

- 依赖 Tailscale 私网直连：TUI/CLI → daemon:8787，agent → daemon:8787。
- 无端口转发、无隧道守护进程、无反向连接。
- 防火墙只需要宿主机放行私网地址的 8787。

### 9.3 日志与可观测性

- daemon：结构化日志 + `events` 表；按 job_id/worker_id/run_id 关联。
- agent：本地结构化日志 + 通过 `log` 消息转发 job 日志到 daemon；
  daemon 按 `job_id` 存储/索引，SSE 提供实时流。
- 健康检查：`/api/v1/health` 返回 DB、worker 连接、最近事件时间；
  自检从 `check` 命令改为 `doctor` 接口（daemon 侧校验配置与 worker 能力，
  agent 侧校验工具路径/版本/登录态）。

### 9.4 备份与恢复

- 备份对象：`config.toml`、SQLite 数据库（WAL checkpoint 后）、blob store。
- 恢复：启动 daemon 自动执行租约回收与未完成 job 的重新派发，无需人工清理 flag。

---

## 10. 迁移计划

每个阶段独立可回滚；**新代码放 `autofluid/` 包，旁路开发，禁止直接改写旧调度器**。
阶段之间不并行切换真机执行路径。

### Stage 0 — 冻结领域契约（约 1 周）

- 新建 `autofluid/adapters/`：为 SW、SC、Fluent 定义统一 `Adapter` 接口与
  `AdapterResult`；现有 `sw_executor.py`、`sc_process_pool.py`、
  `remote_scripts/*` 以包装方式接入，不改内部业务逻辑。
- 把现有测试中对领域行为的断言迁移为 adapter 契约测试（mock COM/进程边界）。
- 记录并冻结：SW 设计表预检、SC 命名选择校验、Fluent 退出码/产物约定。
- 验收：adapter 测试无需 daemon 可运行；旧测试仍全绿。
- 回滚：新包未接入运行时，直接删除即可。

### Stage 1 — 数据层、状态机、配置 schema（约 2–3 周）

- `autofluid/core/`：状态机、领域模型、配置 schema（pydantic）。
- `autofluid/store/`：SQLite schema、迁移脚本（含旧库 dry-run 转换）。
- `autofluid/orchestrator/`：纯内存调度决策（不接执行）与单元测试。
- 验收：状态机穷举测试（非法迁移全部拒绝）；配置校验测试；旧库迁移 dry-run
  对一份真实状态库输出正确统计。
- 回滚：未上线，回滚 = 不部署。

### Stage 2 — 调度核心 + 本机适配器（约 3–4 周）

- 实现 asyncio 调度器、租约回收、重试/取消/reset、事件总线；
  `spica` 本机 agent 执行 SW/SC（先脱离 TUI 运维路径）。
- 影子验证：对旧状态库做状态迁移比对（离线重放），不并发驱动真机。
- 真机验收：3 个构型的真实 SW→SC 跑通；daemon 中途 kill -9 后重启
  不重复、不丢任务、不接受旧结果。
- 回滚：保留旧 `main.py` 入口，配置开关切回旧路径；一次只切换一个环境。

### Stage 3 — Agent 协议 + ocar 迁移（约 3–4 周）

- 实现 agent 服务、WS 协议、blob 接口；ocar 的 Meshing/Solver/PostProcess
  改由 agent 执行并上报结构化结果。
- 验收：20 个构型全流程走新栈跑通；无任何 flag 文件/schtasks/隧道；
  daemon 与 agent 各自重启一次，任务结果正确；取消正在运行的 Fluent 进程有效。
- 回滚：`legacy_remote` 开关切回旧 RemoteExecutor；数据不迁移回旧库（旧库只读）。

### Stage 4 — API + TUI 瘦身 + 删除遗留（约 2–3 周）

- FastAPI + SSE + CLI；TUI 改接 API + SSE；设置页 schema 驱动。
- 删除 §2.4 清单中的代码与脚本；清理测试；更新 README/deploy 文档。
- 验收：`grep` 无 SSH/隧道/schtasks/flag 文件控制面代码；质量门全绿；
  净删行数达标。
- 回滚：旧分支保留至验收后一个完整批次周期。

总工期估计 10–14 周（可借助 AI 编程助手压缩机械部分，见 §14）。

---

## 11. 测试策略

| 层级 | 内容 | 工具 |
|---|---|---|
| 状态机 | 所有合法迁移 + 非法迁移拒绝 + generation/attempt 防护 | pytest 参数化/属性测试 |
| 存储 | 迁移脚本、并发读写、WAL 恢复、部分唯一索引 | pytest + 临时 SQLite |
| 调度 | 依赖满足、barrier、重试退避、租约过期回收、取消、reset 下游联动 | 假时钟 + 内存事件循环 |
| 协议 | WS 消息 schema、心跳续租、断线重连、旧结果丢弃 | 本地 WS 服务 + 假 agent |
| 适配器 | SW COM/SC/Fluent 边界 mock 契约，保留现有行为断言 | 现有 mock 框架 |
| 崩溃注入 | 在状态迁移点前后 kill daemon/agent，断言恢复不变量 | 子进程 + 临时数据目录 |
| 真机 smoke | SW 设计表、SC 命名选择、Fluent Meshing/Solver 小样本 | 手动清单 |

删除测试的标准：只断言旧内部结构（线程/队列/monitor 循环/旧 IPC 命令）的用例；
断言领域行为的用例迁移为 adapter 契约测试。

---

## 12. 成功标准（可量化）

1. 控制面零 `time.sleep` 轮询（只保留退避/超时工具），零 `threading.Event` 广播。
2. 所有状态变更经 `transition()`；`events` 表可完整还原每次变化。
3. 配置只在 daemon 解析一次；Rust 侧零默认值、零校验、零 TOML 写入。
4. 控制面实现（`autofluid/`、`autofluid-tui/`、`deploy/`、入口脚本）无 `schtasks` 远程执行、
   无 flag 文件协议、无 `reverse_tunnel`/`worker_mgr`/`daemon_mgr`；保留的 Fluent 领域脚本内部
   写完成标志文件只作为脚本自身行为，不构成控制面协议。
5. 任意时刻杀掉 daemon/agent 再重启：无重复执行、无丢失、无过期结果被接受（测试覆盖）。
6. 新阶段新增成本：1 段 TOML + 1 个 adapter 文件，不改调度器与前端。
7. 净删除 ≥ 12,000 行（Python + Rust + 脚本），新增 ≤ 8,000 行（含测试）。
8. 状态变化到 TUI 可见 < 1 秒；API/CLI 可完成全部运维操作。

---

## 13. 风险与取舍

| 风险 | 应对 |
|---|---|
| Windows 服务会话无法直接驱动 SolidWorks GUI | agent 保留交互式启动模式；Stage 2 先在本机验证 COM 路径 |
| 真机行为无法进 CI | 契约测试 + 可重复的真机 smoke 清单；关键状态迁移用崩溃注入覆盖 |
| 迁移期间两套栈并存 | 新包旁路开发，一环境一次切换，旧入口保留到验收后 |
| FastAPI/uvicorn 等新依赖 | 仅 daemon 侧引入；agent 只用 `websockets`/`httpx` 或 stdlib 最小依赖 |
| Fluent 产物体积大，集中存储不现实 | 默认 `in_place` 登记 + hash，只对跨节点输入走 blob |
| TUI 改造成本被低估 | 优先替换网络/设置/生命周期模块，渲染层不动；不要求一步删完 UI |
| 单写者成为瓶颈 | 数百 job 的元数据写入远低于 SQLite 能力；真成瓶颈再拆分，不预先优化 |

---

## 14. AI 能力在本次重构与产品中的位置

- **开发侧**：机械迁移、契约测试生成、adapter 包装、旧代码引用清查交给 AI 助手；
  人负责四个契约（状态机/产物/配置/协议）和验收标准。契约未定前不写迁移代码。
- **产品侧**：AI 放在外围且不进入执行路径——日志失败诊断、配置/参数校验提示、
  后处理指标解读与报告草稿。数值仿真结果的可重复性、可追溯性必须由确定性核心保证。
- **接口侧**：版本化 API + CLI 使未来的 agent/自动化可以直接驱动流水线，
  不再需要模拟终端按键或走 TUI 内部逻辑。

---

## 15. YAGNI：明确不做

- 不做分布式数据库、消息队列、K8s、容器化 ANSYS。
- 不做多租户/权限系统（单用户研究平台）。
- 不保留多工作站动态迁移、隧道 watchdog、SSH 远程执行协议。
- 不保留 `UnknownRemote` 状态和基于 mtime 的恢复逻辑。
- 不为每一层写抽象基类/插件框架；adapter 注册表保持最小。
- 不在 v1 引入事件溯源框架或 CQRS；SQLite + events 表足够。
- 不追求"零依赖"；用成熟库替代自研协议/服务器/校验。

---

## 附录 A：术语对照

| 旧概念 | 新概念 |
|---|---|
| step / status | job / status（合法迁移表见 §4.2） |
| SW 宏重试 / RetryManager | attempt / 阶段重试策略 |
| 全局 Barrier | `batch_barrier` |
| reset generation（内存） | `jobs.generation`（持久化） |
| LocalWorker + RemoteExecutor | 统一 `autofluid-agent` + WS 协议 |
| flag 文件 / schtasks / SSH 执行 | `assign` / `result` / `cancel` / blob |
| TOML + env + Rust Settings | 单一 TOML schema + `/api/v1/config` |
| TUI daemon/worker 管理 | systemd / Windows 服务 + CLI |
| `ipc/protocol.py` 手抄常量 | OpenAPI schema |

---

## 16. 实施记录（2026-12-24，v4.0.0）

已按本方案完成控制面重构，落地内容如下：

- **新增 `autofluid/` 包（约 5.8k 行，含测试外全部实现）**：
  `core/`（状态机、Pydantic 单源配置、schema 参数表、流水线模板与拓扑）、
  `store/`（SQLite WAL 单写者，jobs/attempts/artifacts/workers/events/engine_state）、
  `orchestrator/`（租约/派发/产物校验/重试/取消/重置/事件广播/blob store）、
  `api/`（FastAPI REST + SSE + `/agent/v1` WS + `/blobs` + 鉴权）、
  `agent/`（AgentClient、子进程监督/超时/取消、输入物化、产物上传）、
  `adapters/`（SolidWorks / SpaceClaim / Fluent 命令构造与 legacy overlay）、
  `migrate_legacy.py`、`cli.py`。
- **入口**：`python -m autofluid serve|agent|...`；`main.py` / `start_daemon.py` / `start_client.py`
  为兼容旧习惯的薄壳。
- **Rust TUI 重写**（8 个模块约 3.2k 行）：纯 HTTP + SSE 客户端，保留状态表格、日志面板、
  命令栏、schema 驱动设置页、鼠标交互；删除原 `worker_mgr.rs`/`daemon_mgr.rs`/`ipc/`/
  `settings/` 等约 2.2 万行运维与配置同步代码；移除 tokio/toml/windows-sys 等依赖，
  新增 `ureq`（纯 HTTP，无 TLS）。
- **删除旧控制面**：`engine/daemon.py`、`engine/scheduler*`、`engine/state_manager.py`、
  `engine/task_runner.py`、`engine/local_worker*.py`、`engine/file_monitor.py`、`engine/config_fingerprint.py`、
  `engine/workstation_ssh_recovery.py`、`ipc/`、`executor/remote_executor.py`、`executor/cleaner.py`、
  `executor/postprocess_paths.py`、`utils/ssh_client.py`、`utils/infrastructure.py`、`tools/`、
  `scripts/` 下隧道/窗口/预检/SSH 诊断脚本，以及只测试旧实现细节的旧测试。
- **保留并适配领域资产**：`executor/sw_executor.py`、`engine/sc_process_pool.py`、
  `executor/spaceclaim_transit.py`、`bridge/SpaceClaimBridge/`、`executor/remote_scripts/*`；
  `engine/config.py` 精简为保留领域模块的默认值与 `get_step_filename`；
  `utils/excel_reader.py` 取消固定 4 列限制；`scripts/verify_sw_design_table.py` 默认路径改为读取新配置。
- **新增部署资产**：`deploy/autofluidd.service`、`deploy/install_agent_service.ps1`、
  `deploy/install_agent_task.ps1`（spica 交互式桌面会话）、`deploy/README.md`、
  `autofluid_agent.toml.example`、`autofluid_config.toml`（新 schema，postprocess 指标走 blob）。
- **配置迁移命令**：`python -m autofluid config migrate-legacy old.toml [--output new.toml] [--dry-run]`
  实现 §6.3 的一次性旧 TOML → 新 schema 映射并报告未映射项。
- **worker 本机自检**：agent 在 `register_ack`/`config_update` 后上报 `checks`（工具/目录路径存在性、
  agent 版本、spica 交互式桌面会话检测），daemon `doctor` 汇总为 `worker.<id>.<check>`。
- **验证结果**：自动化门禁全部通过（ruff、mypy、pytest 330 项、Cargo fmt/check/clippy/test 20 项、C# Bridge 编译）；
  另用真实旧配置（`git show 17ab74c:autofluid_config.toml`）完成 `config migrate-legacy --dry-run` 并通过
  `config validate`，用真实旧状态库 `data/pipeline_state_46c2bc24.db`（121 构型 / 605 新任务）与
  `pipeline_state_0a6bf557.db` 完成 `migrate-legacy --dry-run`。
- **领域约束说明**：Fluent 脚本仍要求整数构型编号与 `model_gen4_*` 文件名约定；
  SolidWorks 构型键必须与模型配置名一致；核心调度/参数表/schema 不限制列数与键类型，
  适配器对不兼容的键给出明确失败原因。
- **测试与质量门**：`tests/test_autofluid_*.py` 覆盖状态机、配置/参数表、存储、
  调度/租约/断线/重启恢复/产物校验/重试退避/取消/重置/barrier、REST/SSE/blob/WS、
  真实 uvicorn + 双 AgentClient 的跨 worker blob 端到端流程、旧库迁移、领域适配器；
  保留领域脚本、Bridge 源检查、SW 导出与日志测试。ruff、mypy、pytest、Cargo
  fmt/check/clippy/test 均已通过。
- **与 §4.3/§5.3/§7.2 的实现差异已回写到本文章节**：新增 `jobs.available_at/result_json`、
  `attempts.expected_json/result_json`、`artifacts.name`、`engine_state` 表；
  `assign` 携带 `output_templates` 与 `blob_outputs`；新增 `/api/v1/doctor` 与
  `POST /api/v1/jobs/{id}/reset`。
