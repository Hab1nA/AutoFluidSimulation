# AutoFluid 修复与优化实施计划

> 创建日期：2026-12-12
> 依据：2026-12-12 前后端审查结论
> 目标：先消除会导致错误结果/数据损坏的问题，再改善单 ocar 架构下的前端可用性，最后做结构性减重。

## 1. 目标与非目标

### 1.1 目标

1. 修复 SolidWorks 外部设计表不刷新、缺失构型不报错、旧产物被复用的问题。
2. 修复单 ocar 工作站架构下 TUI 顶栏、自检、设置页的旧拓扑语义和错误写入。
3. 修复会导致假完成、重复远程任务、永久卡死的后端可靠性问题。
4. 在不破坏现有流水线行为的前提下，收敛配置双轨和重复代码。
5. 每个阶段都有可运行的测试、质量门和回滚点。

### 1.2 非目标

- 不重写调度器，不引入新的工作流引擎。
- 不改变 SpaceClaim/Fluent 脚本的业务逻辑。
- 不删除历史状态库和产物（除非用户明确要求）。
- 不在没有备份的前提下修改 `model.SLDPRT` 或 `model.xlsx`。

## 2. 数据备份

修复前已完成完整备份：

- 位置：`C:\Users\XKZ\Documents\VSCode Projects\AutoFluidSimulation-backups\2026-12-12_pre-remediation`
- 内容：`data/` 全量、`logs/`、`autofluid_config.toml`、`.env`、`git HEAD` 配置快照
- 核验：关键文件 SHA-256 一致；`step/` 279 个、`scdoc/` 279 个、状态库 9 个，备份前后一致
- 说明：`data/model.xlsx` 备份时已只剩表头、0 个构型数据行；该状态原样保留，未做恢复

## 3. 现状理解与关键假设

当前生产拓扑：

```text
spica (Windows)  : Rust TUI + LocalWorker + SolidWorks/SpaceClaim
violet (Linux)   : PipelineDaemon + SQLite + IPCServer
ocar (Windows)   : 唯一远程工作站，violet 经 Tailscale 转发 127.0.0.1:2222 直连
```

流水线状态的事实来源目前有三套：

1. Excel 构型表（参数源）；
2. SolidWorks 模型内链接设计表（SW 实际使用的构型源）；
3. SQLite `pipeline_state_<fingerprint>.db`（步骤状态）。

当前代码只校验了 1 和 3 的一致性，没有校验 2；同时用“文件是否存在”推断步骤完成，导致 2 和 3 都可能与文件系统脱节。

关键设计判断：

- 保留“Excel 是唯一参数源”，不恢复旧版的 Excel 导入/逐参数写入逻辑。
- 设计表修复采用“打开前设置 SW 首选项 + 打开后校验 + 失败即停”，不静默删除用户模型内容。
- 产物完成判据从“文件存在”改为“同一指纹的 DB 状态 + 产物清单”，不改变现有目录结构。
- 前端先修“写错配置段”和“关键字段不可见”，再做整体信息架构重排。

## 4. 问题清单

### P0：会导致错误结果或数据损坏

| ID | 问题 | 主要位置 | 处理阶段 |
| --- | --- | --- | --- |
| F1 | 设计表从不主动刷新，模型构型集合不校验 | `executor/sw_executor.py:181-184` | Stage 1 |
| F2 | `ShowConfiguration2` 返回值被忽略，缺构型时继续导出上一构型 | `executor/sw_executor.py:248` | Stage 1 |
| F3 | 模型可回写源 Excel；快照在 `OpenDoc6` 之后才拍 | `executor/sw_executor.py:245, 671-705` | Stage 1 |
| F4 | 旧 STEP/SCDOC/远程产物跨批次被静默复用 | `sw_executor.py:224`；`worker_pool.py:453`；`sw_phase.py:491-493` | Stage 2 |
| F5 | server 模式按 mtime 静默恢复陈旧状态库并清空错误 | `daemon.py:293-328, 115-133` | Stage 3 |
| F6 | LocalWorker 构型缓存永不刷新；空 Excel 仍注册成功 | `local_worker.py:122-141, 639-651`；`daemon.py:1045-1051` | Stage 3 |

### P1：会导致运行可靠性或配置错误

| ID | 问题 | 主要位置 | 处理阶段 |
| --- | --- | --- | --- |
| F7 | 设置页键盘焦点 `workstation_index=None`，显示 ocar 列却写 `[remote_config]` | `settings_ui.rs:184-211`；`settings/mod.rs:859-868, 1314-1365` | Stage 4 |
| F8 | 设置页缺少 `id/auth_method/key_filename/reachable_*/connectivity_mode/notes` | `settings/mod.rs:47-87, 431-581` | Stage 4 |
| F9 | 非空 `.env` 密码把 `auth_method=key` 翻成 password；`.env` 不同步到服务器 | `config_io.rs:100-116, 164-188`；`daemon_mgr.rs:1246-1282` | Stage 4 |
| F10 | TUI 整份上传 TOML，覆盖服务器 `[ipc_config]/[local_paths]/[server]`；保存丢未知字段 | `daemon_mgr.rs:1246-1282`；`settings/mod.rs:13-45` | Stage 4 |
| F11 | `.error` flag 被 `check_step_output_exists` 当成完成 | `scheduler/utils.py:306-325`；`main.py:680-694` | Stage 5 |
| F12 | Transfer 基础设施异常被 worker 循环标永久 Error | `worker_pool.py:536-543`；`utils/infrastructure.py` | Stage 5 |
| F13 | 单个 Meshing Error 永久阻塞同工作站 Solver | `barrier.py:134-148, 429-448` | Stage 5 |
| F14 | `worker_stop` 删远程任务元数据但不取消远程任务 | `daemon.py:1675-1712` | Stage 5 |
| F15 | SC 在 LocalWorker 侧无执行超时 | `local_worker.py:399-404` | Stage 5 |
| F16 | `default` 工作站哨兵在单 ocar 下 KeyError/旧地址 | `state_manager.py:307-314`；`task_runner.py:148` | Stage 3 |
| F17 | IPC 就绪/重复启动探测使用硬编码回环地址 | `config.py:515-527`；`daemon.py:269-277`；`daemon_mgr.rs:1149-1192` | Stage 5 |

### P2：可读性、文案与结构债务

| ID | 问题 | 主要位置 | 处理阶段 |
| --- | --- | --- | --- |
| F18 | 顶栏 `LW/L→S/S→L/S→W` 旧语义；断线仍显示“直连”；停止后健康状态不清空 | `app_state.rs:467-471, 576-650` | Stage 6 |
| F19 | 自检页 ocar 目标显示 `127.0.0.1:22`（实际 2222）；旧文案 | `dialogs.rs:525-570, 620-660`；`cleaner.py:601-630` | Stage 6 |
| F20 | 顶栏标题与启动时间在窄终端重叠 | `ui/header.rs:20-47` | Stage 6 |
| F21 | `sw_startup` 未使用；`_validate_design_table` 生产未调用；`max_retries` 语义误导 | `engine/config.py`；`sw_executor.py:742`；`scheduler/retry.py` | Stage 6 |
| F22 | 单工作站下仍保留多工作站/反向隧道遗留栈 | `worker_mgr.rs`；`tools/workstation_tunnel.py` | Stage 6 |
| F23 | `config.py`/`daemon.py`/`lib.rs`/`worker_mgr.rs` 单体过大 | 见审查报告 | 后续迭代 |

## 5. 分阶段实施

### Stage 1：SolidWorks 设计表预检（F1/F2/F3）

**改动范围**

- `executor/sw_executor.py`：新增 `_prepare_design_table()`，在首次打开模型后执行一次：
  1. 打开前保存并设置 `swUserPreferenceIntegerValue_e.swExternalReferencesUpdateOutOfDateLinkedDesignTable`（枚举值 214）为 `swUpdateDesignTable_Model`（1）；
  2. `OpenDoc6` 后取 `GetDesignTable()`，检查 `SourceType`；
  3. `EditFeature()` → `Updatable = False` → `UpdateFeature()`；
  4. `UpdateTable(swUpdateDesignTableAll=2, True)`；
  5. `GetConfigurationNames()` 与 `read_model_configs(excel)` 对比，缺失构型立即失败；
  6. 恢复首选项。
- 源 Excel 快照改到 `OpenDoc6` 之前，关闭文档后恢复。
- `ShowConfiguration2` 返回 `False` 时立即失败，不调用 `Rebuild/SaveAs`。
- `read_model_configs` 增加 0 构型/空表头校验（或在 preflight 层校验），不允许静默空表。
- 打开方式改为**可写 + Silent**：设计表刷新需要文档可写；源 Excel 由 `Updatable=False` + 字节快照保护，模型只导出 STEP，不调用 Save 写回 `.SLDPRT`。
- 每次 `disconnect_sw_cached()` 后重置 `_design_table_checked`，确保重试/重新打开时会再次校验。

**测试**

- Mock COM：验证首选项设置/恢复、`GetDesignTable`、`UpdateTable(2, True)` 被调用。
- `ShowConfiguration2=False` 时不得调用 `SaveAs`，状态应为失败。
- 模型构型集合缺少 Excel 构型时 fail fast。
- Excel 快照在 `OpenDoc6` 前拍，打开后文件变化能恢复。
- 0 构型 Excel 被拒绝。

**验收**

- 单测通过；
- 用真实 SolidWorks 在模型副本上跑一次 `scripts/verify_sw_design_table.py`，日志显示 `SourceType=3`、模型/Excel 构型数一致；
- 不修改 `data/model.xlsx` 的字节。

**回滚**

- 本阶段不引入配置开关；如需回滚，使用 `git revert` 对应提交并重新部署。预检默认始终开启，避免“开关忘了打开”再次导出错误几何。

**Stage 1 完成记录（2026-12-12）**

- 改动：
  - `executor/sw_executor.py`：新增 `_prepare_design_table()`、`_get_design_table()`、`_get_configuration_names()`、`_apply/_restore_design_table_update_preference()`、`_close_open_model_for_fresh_load()`；导出包装层在打开前拍 Excel 快照，`ShowConfiguration2` 返回 `False` 时中止。
  - `tests/test_sw_export_workflow.py`：更新设计表用例，新增缺失构型、`ShowConfiguration2=False`、空 Excel、首选项设置/恢复用例。
  - `scripts/verify_sw_design_table.py`：真机验证脚本（打开模型、打印 SourceType/构型集合、可选 UpdateTable，不保存）。
- 质量门：`ruff check .` 通过；`mypy .` 通过（107 个源文件）；`pytest tests/` 1375 passed。
- 待真机验证：当前 `data/model.xlsx` 已是 0 构型，无法在本机完成“Excel 有 N 个构型 → 模型同步”的端到端验证；需要一份有效设计表或用户确认后运行 `scripts/verify_sw_design_table.py`。
- 安全约定：`model.SLDPRT` 被视为流水线独占文件；若 SolidWorks 中有未保存修改，关闭时会丢弃并记录 warning，避免上一次预检写入的 `Updatable=False` 阻塞后续构型。操作员不要在流水线运行期间手工编辑该模型。
- 残余风险（已记录，后续阶段处理）：
  - 构型名相同、仅参数值变化时，当前只校验构型名集合；参数级校验需要 `IDesignTable.Attach()`（会让 SW 可见），Stage 1 不引入。
  - 快照只保存在进程内；server 模式子进程被 `taskkill` 强杀时无法恢复，后续考虑持久化快照 + 启动恢复。
  - server 模式每个 SW 构型都是新子进程，会重复关闭/重开模型和刷新设计表，Stage 1 优先正确性，性能优化留到后续。

### Stage 2：产物来源校验（F4）

**改动范围**

- 删除 `SWExecutor` 的“文件存在即跳过”快路径；SW 阶段只为非 Completed 构型导出，文件存在不再单独构成跳过理由。
- SC 阶段只有在 SCDOC 的 mtime 不早于对应 STEP 时才信任已有 SCDOC；STEP 被重新导出后必须重新跑 SC。
- `scan_completed_downstream()` 不再把 `Waiting` 步骤因“旧文件存在”直接标 `Completed`；只允许 `Running/Paused/Retrying/UnknownRemote` 等“本批次已执行过”的状态通过文件恢复。
- Meshing 的远程输出存在检查只在恢复状态（`Running/Paused/Retrying/UnknownRemote`）下生效；`Waiting/Error` 不因旧 `.msh.h5` 直接完成。
- 不改变现有目录结构，不引入 fingerprint 子目录；先用“DB 状态 + 时间/mtime”保证正确性，manifest 作为后续优化项。

**验收**

- 修改 Excel 参数但保留同名旧 STEP，SW 必须重新导出。
- 删除/新增构型后，旧构型产物不会让新库直接完成。
- 同指纹 DB 中断点续传：`Completed` 步骤仍跳过；`Running/Paused` 步骤可由产物恢复；`Waiting` 步骤不因旧文件跳过。

**Stage 2 完成记录（2026-12-12）**

- `executor/sw_executor.py`：删除“同名 STEP 存在即跳过”；`_verify_step_exports()` 只允许把 `Running` 构型补标为 `Completed`，不再用旧文件覆盖 `Waiting/Paused/Error`。
- `engine/state_manager.py`：新增 `get_step_updated_at()`。
- `engine/scheduler/sw_phase.py`：`scan_completed_downstream()` 只处理 `Waiting/Running/Paused/Retrying/UnknownRemote`；本地产物要求 mtime 不早于步骤 `updated_at`，远程产物要求存在同批次 `remote_tasks` 记录；`transfer` 在 Waiting 状态不再凭远程文件推断完成。
- `engine/scheduler/worker_pool.py`：SCDOC 必须不早于对应 STEP 才允许跳过 SC。
- `engine/scheduler/meshing_monitor.py`：只有 `Running/Paused/Retrying/UnknownRemote` 才信任已有 `.msh.h5`；`Waiting/Error` 重新执行。
- 测试：新增旧 STEP 重导出、安全网不复活 Waiting、SCDOC 新旧判断、Meshing Waiting 不复用旧产物、本地产物 mtime 判断等用例。

### Stage 3：构型与状态库安全（F5/F6/F16）

**改动范围**

- server 模式恢复 DB 时保留 `config_unverified` 状态；worker 提供 configs 后按 fingerprint 校验，不匹配则禁止 `start` 并给出明确提示。
- LocalWorker 注册时若 Excel 为空/读取失败，不再静默省略 `configs`；返回明确错误，daemon 拒绝启动。
- 增加 `worker_reload_configs`（或复用 register）在 Excel mtime/hash 变化时重新上报构型。
- 统一 `resolve_workstation_id()`：单工作站时 `default` 解析到 `ocar`，避免 KeyError 和旧 `REMOTE_CONFIG` 地址。

**验收**

- 空 Excel + 旧状态库场景下，`start` 被拒绝，TUI 显示原因。
- 修改 Excel 后重启 worker 可切换指纹；运行中修改被明确拒绝。
- `reset transfer/meshing` 后恢复扫描不再因 `default` 抛异常。

**Stage 3 完成记录（2026-12-12）**

- `engine/daemon.py`：新增 `_config_unverified`/`_config_source`/`_worker_config_error`；server 模式恢复 DB 后保持“未验证”；`handle_start` 在未验证时拒绝启动；worker 上报 configs 后按 fingerprint 校验并清除未验证；运行中上报不同构型集时拒绝切换并记录原因。
- `engine/local_worker.py`：空/缺失 Excel 不再静默省略 `configs`，改为上报 `config_error`；Excel mtime 变化时自动清缓存并重新注册。
- `engine/config.py`：`get_workstation_config("default")` 在单工作站部署下解析到唯一工作站；legacy 模式仍保留 `REMOTE_CONFIG` 动态覆盖。
- 测试：server 恢复未验证、worker config_error 阻断 start、worker 空 Excel 上报、Excel 变化重新注册、default 哨兵解析。
- 说明：`RemoteExecutor`/`Scheduler`/`Cleaner` 的 `default` 路径仍按 legacy `REMOTE_CONFIG` 解析，避免破坏历史状态库；`TaskRunner.get_ssh("default")` 已可解析到唯一 ocar 工作站。

### Stage 4：设置页与配置同步（F7/F8/F9/F10/F20）

**改动范围**

- 键盘进入工作站类目默认 `workstation_index=Some(0)`，禁止无索引回退；左右键切列。
- 新增 ocar 字段：`id/auth_method/key_filename/reachable_host/reachable_port/connectivity_mode/notes`。
- 工作站单元格显示校验错误。
- 打开设置时不再用 `.env` 密码改写 TOML 的 `auth_method`；保存时明确显示“当前生效认证方式”。
- `.env` 密码/可达地址的同步策略二选一：同步到服务器，或明确标注“仅本机”并禁止在 UI 修改。
- 服务器配置同步只上传共享段（`[[workstations]]`、`[postprocess]`、`[step_file_patterns]`、阶段参数），保留服务器 `[ipc_config]/[local_paths]/[server]`；或实现服务器端 merge。
- TUI 结构体增加 `#[serde(flatten)] extra` 或补齐字段，避免保存丢键。

**验收**

- 键盘 Tab 到“远程工作站连接”有高亮；Enter 编辑的是 `workstations[0]`。
- 保存后 TOML 的 `auth_method` 保持 `key`（除非用户显式改）。
- 保存不覆盖服务器 `[ipc_config]`/`[local_paths]`。
- 未建模字段在保存后保留。

**Stage 4 完成记录（2026-12-13）**

- `autofluid-tui/src/settings/mod.rs`：`RemoteConnection` 扩展为 11 个字段（id/host/port/username/auth_method/key_filename/reachable_host/reachable_port/connectivity_mode/password/notes）；新增 `sync_workstation_focus()`，键盘进入工作站类目默认聚焦第一列，`get/set_field_value` 不再回退到 legacy `remote_config`。
- `autofluid-tui/src/settings/config_io.rs`：`.env` 密码不再强制改写 TOML 的 `auth_method`（仅空值时推断；显式空密码对 password 认证降级为 none）；`save_config` 深合并原 TOML，保留 Rust 未建模字段/旧段；保存前剔除 `password` 键，避免秘密回到 TOML。
- `autofluid-tui/src/daemon_mgr.rs`：服务器配置同步改为上传到 `.toml.new` 后由服务器 `.venv/bin/python` 合并，保留服务器 `ipc_config/local_paths/server/engine_config/operation_timeouts`。
- `autofluid-tui/src/event_handler/actions.rs`：密码仅本机 `.env` 的提示；配置读取失败时保留 `load_error` 并禁止保存，避免用默认值覆盖真实 TOML。
- `autofluid-tui/src/state/app_state.rs`：解析并显示 `config_unverified`（顶栏“配置:未验证”）。
- 测试：键盘焦点、11 字段往返、key 认证保持、未知 TOML 字段保留、密码不回到 TOML。

### Stage 5：后端可靠性（F11/F12/F13/F14/F15/F17）

**改动范围**

- `.error` flag 不再算完成；恢复逻辑区分 Completed/Failed/Unknown。
- Transfer/SC worker 循环单独捕获 `InfrastructureUnavailableError`，保持 Retrying 并 requeue。
- Meshing 屏障把 `Error` 视为终态，只阻塞未终结状态。
- `worker_stop` 在删除元数据前调用 `cancel_all_tracked_remote_tasks()`。
- SC 纳入 LocalWorker 子进程超时或增加 watchdog。
- IPC 就绪/重复启动探测读取实际生效 host/port；Python 在 `acquire_process_lock` 前完成 reload。

**验收**

- 模拟 SSH 抖动不会把 Transfer 标 Error。
- 一个构型 Meshing Error 时，其余 Completed 构型仍能进入 Solver。
- `worker_stop` 后远程任务被取消或元数据保留，重新 start 不重复启动。
- SpaceClaim 挂死会在超时后释放 lane。

**Stage 5 完成记录（2026-12-13）**

- `engine/scheduler/utils.py`：`.error` flag 不再被视为完成（meshing/solver/postprocess）。
- `engine/scheduler/barrier.py`：同工作站 Meshing Error 从 Solver 屏障中排除；新增 `StateManager.get_step_status_map()` 批量查询，避免 N 次单行查询。
- `engine/scheduler/worker_pool.py`：SC/Transfer 循环单独捕获 `InfrastructureUnavailableError`，保留 Retrying 并 requeue，不再标 Error。
- `engine/daemon.py`：`worker_stop` 先取消远程任务，再断 SSH、删元数据；`start()` 先 reload 配置再做进程锁检查。
- `start_daemon.py` / `main.py`：IPC 预检使用实际生效 host/port；Rust 服务端就绪探测使用 `AUTOFLUID_SERVER_DAEMON_IPC_HOST`/`AUTOFLUID_IPC_HOST`（0.0.0.0 映射到 127.0.0.1）。
- `engine/sc_process_pool.py`：核查确认已有 `sc_timeout` 超时和槽位淘汰，未额外加 LocalWorker 外层超时（避免重复杀常驻 Bridge）。
- 测试：error flag 三步骤、Meshing Error 不阻塞 Solver、worker_stop 取消顺序、批量状态查询性能断言。

### Stage 6：前端文案/布局与清理（F18/F19/F20/F21/F22）

**改动范围**

- 顶栏改为单工作站语义：`daemon / LocalWorker / ocar SSH / 引擎 / 构型`，去掉 `L→S`/`S→L`。
- daemon 停止时清空健康快照或标记“上次值已过期”。
- 自检页合并 ocar 信息，显示 `127.0.0.1:2222 (tailscale)`，尊重 `local_worker_required`。
- 顶栏三列布局，避免标题与启动时间重叠。
- 清理 `sw_startup`、未调用的设计表校验、误导性 `max_retries` 文案。
- 标记/删除单工作站下不用的反向隧道代码路径。

**验收**

- TUI 在 80/120 列终端下无重叠、无截断关键状态。
- daemon 停止后不再显示旧的 LW/ocar OK。
- `cargo test`、`cargo clippy -D warnings`、`cargo fmt --check` 通过。

**Stage 6 完成记录（2026-12-13）**

- `autofluid-tui/src/state/app_state.rs`：顶栏改为 `daemon / LocalWorker / SSH / 引擎 / 构型 / 屏障`；工作站状态显示 `ocar:OK/断/旧/未检查`；删除 `L→S`、`S→L`；`mark_daemon_stopped()` 清空健康快照、构型表和状态表。
- `autofluid-tui/src/ui/header.rs`：标题按“时间宽度 + 左边界”分栏，启动时间只用标题左侧空间，避免窄终端重叠。
- `autofluid-tui/src/ui/dialogs.rs`：自检页改为“LocalWorker 在线 / Daemon→工作站 SSH / 工作站 ocar”，显示 `host:port (mode)`；状态值中文化。
- `executor/cleaner.py`：工作站检查使用 `reachable_port`（ocar 显示 127.0.0.1:2222，而不是 22）。
- `autofluid-tui/src/lib.rs`：健康告警文案改为 LocalWorker/ocar SSH，移除旧本机反向隧道判断。
- 测试：顶栏无旧箭头、工作站状态文本、自检目标端口、daemon 停止清理状态。

## 6. 质量门

每个阶段完成后运行：

```powershell
.venv\Scripts\python.exe -m ruff check .
.venv\Scripts\python.exe -m mypy .
.venv\Scripts\python.exe -m pytest tests/
```

Rust 改动：

```powershell
cd autofluid-tui
cargo check
cargo clippy -- -D warnings
cargo fmt --check
cargo test
```

无法运行的门槛必须在阶段记录中说明原因，并运行可用的窄范围检查。

## 7. 决策与待确认

已采用的默认决策：

1. **设计表同步策略**：校验 + 缺失即停，不自动删除模型中的孤儿构型（避免误改模型）。如确实需要自动清理，可后续加显式开关。
2. **产物复用策略**：同指纹 DB + 本地产物 mtime/远程任务记录校验，不改目录结构、不引入 manifest。
3. **服务器配置归属**：TUI 只同步共享段，服务器保留 `[ipc_config]/[local_paths]/[server]/[engine_config]/[operation_timeouts]`。

仍需确认：

4. **真实 SolidWorks 验证**：当前 `data/model.xlsx` 是 0 构型，无法完成“Excel 有 N 个构型 → 模型同步”的端到端验证。需要一份有效设计表；可由你提供后我运行 `scripts/verify_sw_design_table.py`，或由你手动运行并把输出贴回。

## 8. 进度记录

| 阶段 | 状态 | 提交 | 备注 |
| --- | --- | --- | --- |
| 数据备份 | 完成 | - | 备份位置见第 2 节 |
| 文档 | 完成 | b7a8eee | 本文件 |
| Stage 1 | 完成（真机验证待有效设计表） | 633b830 | 设计表预检；单测/质量门通过 |
| Stage 2 | 完成 | 633b830 | 产物来源校验 |
| Stage 3 | 完成 | 633b830 | 构型/状态库安全 |
| Stage 4 | 完成 | fa0f99b / c1dc770 | 设置页/配置同步 |
| Stage 5 | 完成 | 633b830 | 后端可靠性 |
| Stage 6 | 完成 | fa0f99b | 前端文案/清理 |
| 最终审查 | 完成（独立复审进行中） | - | 提交/推送完成；复审发现的问题继续跟进 |

### 当前质量门结果（2026-12-13）

- Python：`ruff check .` 通过；`mypy .` 通过（107 个源文件）；`pytest tests/` **1398 passed**。
- Rust：`cargo fmt --check` 通过；`cargo clippy -- -D warnings` 通过；`cargo test` **265 passed**。
- 备份：`AutoFluidSimulation-backups/2026-12-12_pre-remediation`，关键文件 SHA-256 与源文件一致。

## 9. 独立复审后的第二轮修复

两个只读对抗审查子代理分别审查了 Python 与 Rust 改动，确认了以下问题并已修复：

### P0

- **Paused/Running 恢复仍会用旧 SCDOC/msh/cas/dat 标完成**：`_resume_paused_steps` 现在统一走 `_outputs_prove_current_attempt()`：本地 sw/sc 要求 mtime 晚于步骤 `updated_at`，远程步骤要求存在同批次 `remote_tasks` 记录；远程状态查询返回 `lost` 时重置 Waiting 并重新入队，不再回退到文件判定。
- **Solver 旧结果被判完成**：`query_remote_task_status()` 现在必须先看到本次任务的 done flag，才检查 cas/dat；无 flag 时继续 PID/计划任务探测，最终按 lost/unknown 处理。

### P1

- Transfer 远程同名 SCDOC 不再按“大小相同”跳过，改为强制上传。
- `check_config_outputs_exist()` 先检查本批次 `error_flag_file`，存在即返回 False。
- `_prepare_design_table()`：Excel 缺失/未配置且状态库已有构型时 fail fast；Excel 指纹与当前 `pipeline_state_<fp>.db` 不一致时拒绝导出，阻止运行中修改设计表造成混批。
- 流水线启动后 worker 上报不同构型集时置 `_config_unverified=True`，阻止用旧库继续 start。
- 任何 SW reset 都清除 `sw_macro_started`，避免单构型 reset 后永远不重跑。
- 屏障把“任一步骤 Error”的构型视为终态排除；Solver 终态收尾同样按 error configs 判定，避免永久 running。
- `worker_stop` 在远程任务取消失败时保留 `remote_tasks`；`_kill_remote_task_for_config` 只在 kill 成功后删除元数据。
- LocalWorker 在 payload 缺失/读取失败时按 10s 节流重试注册，Excel 后出现或 daemon 重启后可自动恢复。
- `Updatable=False` 后回读确认；`UpdateFeature` 返回 False 时中止。
- Excel 空行不再截断后续构型；非空但参数无效的行直接报错。

### P2 / 前端

- 设置保存深合并前删除旧工作站已建模字段，清空 reachable_host/reachable_port/connectivity_mode/notes 等能真正落盘；未知字段仍保留。
- Python 先应用 `[engine_config]/[operation_timeouts]`，新分类段覆盖同名键。
- 新增工作站 ID 唯一性校验（按 env token 归一化）。
- 服务器配置合并改为临时文件 + `os.replace` 原子替换。
- 配置读取失败时 `load_error` 保留并在保存失败提示中显示。
- PostProcess 字段 0↔1 上下移动会记住上次工作站列。
- 自检/顶栏 watchdog 文案改为通用“工作站”，不再硬编码 ocar。
- 健康汇总不再把已隐藏的 S→L 计入 passed/failed。

### 真机探测结果（2026-12-13 01:27）

在本机 SolidWorks 上运行 `scripts/verify_sw_design_table.py --allow-empty-excel`，结果：

- `OpenDoc6: errors=0 warnings=0`
- `SourceType=0`（链接表未 Attach 时并不返回 3）
- `FileName` 与配置的 `data/model.xlsx` 完全一致
- `LinkToFile=True`
- `Updatable` 从 `True` 成功改为 `False`，回读 `False`
- 模型内现有 **5** 个构型；当前 Excel 为 0 构型

据此修正了实现：

- `GetDesignTable`/`GetConfigurationNames` 等 COM 属性可能返回“可调用代理”，直接调用会报 `DISP_E_MEMBERNOTFOUND`；新增 `_com_attribute()`，属性与方法两种形态都能读。
- `SourceType` 不再作为硬性 3 判定；以 `FileName` 匹配 + `LinkToFile=True` 作为链接表判据（真机 0 也能通过）。
- `UpdateFeature` 可能是 bool 属性而非方法；改为兼容读取并回读 `Updatable`。
- 探测脚本增加了 dirty 文档保护和 `--allow-empty-excel`。

### 部署状态（2026-12-13 01:35）

- GitHub `main` 已推送到 `26e461a`（后续文档提交会继续前移）。
- violet 已备份 `autofluid_config.toml` 为 `autofluid_config.toml.bak-20261213`，并 `git pull --ff-only` 到 `5f618df`/后续文档提交；服务器本地配置修改保留。
- 用户确认 6004 结果已完成、无需重跑。已停止旧 daemon，将 `6004.solver` 标为 `Completed`、`postprocess` 保持 `Waiting`，清除远程任务/进度，并将引擎置为 `stopped`。
- 已通过 `/home/xkz/apps/autofluid-ops/stop.sh` + `start.sh` 重启 daemon；新进程 PID 6243，启动时间 2026-12-13 01:38:21。
- 本机 TUI release 二进制已重新编译：`cargo build --release`，`autofluid-tui/target/release/autofluid-tui.exe` 时间戳 2026-12-13 01:43（旧版为 12-10 20:31）。`target/` 不入库，TUI 快捷方式直接指向该路径；每次 Rust 改动后必须重新 build release，不能只跑 `cargo test/check`。
- 重启后状态：6001-6003 全部 Completed，6004 solver Completed/postprocess Waiting，`engine_status=stopped`，`config_unverified=true`（server 模式等待 LocalWorker 上报当前 Excel 构型）。
- 注意：当前 `data/model.xlsx` 仍为 0 构型；在恢复有效设计表并启动 LocalWorker 前，`start` 会被 `config_unverified` 拦截，这是预期的 fail-fast。

### 仍未闭环

- 设计表参数级校验：构型名相同、仅参数值变化时，仍依赖 OpenDoc6 前的首选项 + UpdateTable；`IDesignTable.Attach()` 会让 SW 可见，未采用。需一份有构型的有效 Excel 做完整 `UpdateTable` 验证（当前模型 5 构型、Excel 0 构型，无法比对）。
- server 模式子进程被强杀时，Excel 快照只存在内存；持久化快照 + 启动恢复尚未实现。
- `_restore_design_table_snapshot()` 仍无法区分 SW 回写与用户在导出期间手动保存；按“源 Excel 在流水线期间只读”的约定处理，发生字节变化会恢复快照并记录 warning。
- 无 `[[workstations]]` 的 legacy 模式下，设置页仍显示部分不适用字段（写入为空操作），当前生产配置使用 `[[workstations]]`，未阻塞。
- 服务端 IPC 就绪探测在默认命令下使用前端配置 host；当前部署用 `AUTOFLUID_SERVER_DAEMON_START_CMD` 覆盖，默认路径仍需实机验证。
- 服务器 violet 的仓库仍有本地 `autofluid_config.toml` 修改且落后若干提交，未自动 pull；部署需先备份/合并再重启 daemon。
