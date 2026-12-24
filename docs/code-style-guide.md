# AutoFluid 代码写作规范

> 本文档总结了本项目的代码命名和风格约定，适用于所有 Python 和 Rust 代码的编写与审查。
> 目标架构与迁移边界见 `docs/architecture-redesign.md`；本规范只约定写法，不重复设计。
> 最后更新：2026-12-24

---

## 目录

1. [通用原则](#1-通用原则)
2. [Python 命名规范](#2-python-命名规范)
3. [Rust 命名规范](#3-rust-命名规范)
4. [配置单源规范](#4-配置单源规范)
5. [日志风格规范](#5-日志风格规范)
6. [方法结构与职责](#6-方法与结构职责)
7. [错误处理模式](#7-错误处理模式)

---

## 1. 通用原则

### 1.1 命名风格总览

| 类别 | 风格 | 示例 |
|------|------|------|
| 类名 | `PascalCase` | `Orchestrator`, `SCProcessPool`, `WorkerAgent` |
| 函数/方法 | `snake_case` | `execute_sw_step()`, `_connect_sw()`, `lease_job()` |
| 常量 | `UPPER_SNAKE_CASE` | `JOB_RUNNING`, `MAX_ATTEMPTS`, `PIPELINE_CONFIG` |
| 变量 | `descriptive_snake_case` | `config_key`, `stage_status`, `pending_jobs` |
| 临时/循环变量 | 简短描述性 | `key` (config_key), `stage`, `fn` (filename) |
| 私有方法前缀 | `_snake_case` | `_connect_sw()`, `_verify_artifacts()` |
| 模块级常量 | `UPPER_SNAKE_CASE` | `DEFAULT_LEASE_TTL`, `PIPELINE_CONFIG` |

### 1.2 基本原则

- **描述性优先**：避免单字母缩写（`a`, `b`, `x`），使用完整有意义的名称
- **避免下划线前缀滥用**：仅对真正的私有方法使用 `_` 前缀
- **英语命名**：所有标识符使用英文，注释和用户界面文本使用中文
- **动词前置**：方法名以动词开头（`execute_`, `connect_`, `validate_`）

---

## 2. Python 命名规范

### 2.1 步骤方法命名模式

所有步骤执行方法遵循统一命名模式：

```
execute_{步骤名}_step()
```

| 当前方法 | 步骤 |
|----------|------|
| `execute_sw_per_config()` | SolidWorks STEP 导出（逐构型） |
| `execute_sc_step()` | SpaceClaim 转换 |
| `execute_transfer()` | 文件传输 |
| `execute_meshing()` | 网格划分 |
| `execute_solver()` | 仿真求解 |
| `execute_postprocess()` | 后处理 |

**注意**：SW 步骤使用 `_per_config` 后缀（逐构型导出），SC 步骤使用 `_step` 后缀，其余步骤使用动词直接命名（`_transfer`、`_meshing`、`_solver`、`_postprocess`）。

### 2.2 私有辅助方法

为每个步骤实现的方法使用 `_` 前缀 + 动词 + 步骤标识：

```python
# SW 步骤辅助方法
_connect_sw()              # 三层降级连接 SolidWorks
_open_sw_model()           # OpenDoc6 打开模型
_rebuild_and_export_per_config()  # 逐构型重建并导出 STEP
_verify_step_exports()     # 安全网校验输出文件
_disconnect_sw()           # 清理 SW 资源
_terminate_sw_processes()  # 强制终止 SW 进程
_launch_sw_process()       # 通过 subprocess 启动 SW
_validate_design_table()   # 验证 Excel 设计表格式

# SC 步骤辅助方法
_terminate_bridge_and_sc()  # 终止 Bridge 及关联 SC 进程
_build_command()            # 构建启动命令
```

### 2.3 控制面命名

调度器、队列、worker 相关代码统一使用目标架构词汇：`job`（一次步骤执行）、
`attempt`（一次重试尝试）、`lease`（执行租约）、`stage`（流水线阶段）、
`run`（一次批次）、`artifact`（产物清单条目）。不要再新增 `*_monitor_loop`、
`pause_aware_sleep` 这类以轮询线程为中心的命名。

### 2.4 变量命名规则

**好** vs **差** 的变量名对比：

```python
# ✓ 好: 描述性名称
all_configs = self.state.get_all_configs()
sw_status_dist: dict[str, list[int]] = {}
should_run_sw = not self.state.is_sw_macro_started()
sw_completed = [cn for cn in all_configs if ...]
sw_success = self.runner.execute_sw_step()
total_found = len(already_completed) + len(found_configs)

# ✗ 差: 缩写/无意义名称
_cfgs = self.state.get_all_configs()  # 不明所以
_d = {}  # 用途不明
_flag = True  # 什么标志？
tmp1, tmp2, x, y  # 无意义
```

临时循环变量可以使用短名（`cn`, `s`, `st`），但仅在局部可见范围内：

```python
for cn in all_configs:           # cn = config_name, 合理
    st = self.state.get_step_status(cn, "sw")  # st = status, 合理
for s in ["sc", "transfer"]:     # s = step_name, 合理
```

### 2.5 布尔变量命名

使用肯定的谓语形式：

- `should_run_sw` ✓（而非 `dont_skip_sw`）
- `all_done` ✓（而非 `not_incomplete`）
- `is_dirty` ✓（而非 `not_clean`）
- `sw_success` ✓（而非 `sw_not_failed`）

---

## 3. Rust 命名规范

### 3.1 结构体与字段

遵循 Rust 标准命名约定：

```rust
// 结构体 PascalCase
pub struct JobRecord { ... }
pub struct WorkerInfo { ... }
pub struct ArtifactEntry { ... }

// 字段 snake_case
pub struct JobRecord {
    pub job_id: String,
    pub stage: String,
    pub config_name: String,
    pub attempt: u32,
    pub status: JobStatus,
    pub lease_expires_at: Option<u64>,
}
```

### 3.2 枚举与匹配

Rust 侧只保留 UI 与 API 客户端需要的类型；不要把 Python 端的配置默认值、
校验规则或状态迁移逻辑照着抄一份。能由 daemon 通过 API 下发的，Rust 不定义。

### 3.3 API 字段命名

- 使用 `snake_case`，以 daemon 的 OpenAPI/JSON 字段名为唯一来源
- 单位标注在字段名或显示标签中明确标明：`solver_timeout_seconds` → `"求解超时(秒)"`

---

## 4. 配置单源规范

- **唯一事实来源**：`autofluid_config.toml`，且只由 daemon 侧的一个带类型的
  schema（`pydantic-settings` / dataclass）解析和校验。
- 环境变量只允许覆盖引导参数（监听地址、端口、auth token、数据目录、
  agent 连接地址）。业务参数不得再读环境变量。
- 新增配置字段时：只改 daemon schema + TOML 示例 + API 文档；不要同时在
  Rust 侧复制默认值和校验规则。TUI 通过 API 读取 schema 与当前值。
- 不允许再出现第二份 TOML 写入路径，也不允许前端整文件上传配置。
- 兼容旧节名的迁移逻辑只允许存在于一次性迁移脚本中，不得保留在运行时读取路径。

---

## 5. 日志风格规范

### 5.1 日志前缀格式

所有日志消息使用 `[模块/子模块]` 英文标签前缀：

| 代码位置 | 前缀 | 示例 |
|----------|------|------|
| SW 步骤通用 | `[SW]` | `logger.info("[SW] 正在连接 SolidWorks...")` |
| SW COM 操作 | `[SW-COM]` | `logger.info("[SW-COM] OpenDoc6: Errors=0")` |
| SW 设计表 | `[SW-DesignTable]` | `logger.info("[SW-DesignTable] 正在验证 Excel...")` |
| SW COM 参数 | `[SW-COM-Param]` | `logger.info("[SW-COM-Param] 匹配参数: ...")` |
| SW 清理 | `[SW-Cleanup]` | `logger.info("[SW-Cleanup] 已关闭模型文档")` |
| SC 进程池 | `[SC-Pool]` | `logger.info("[SC-Pool] 槽位1 分配给构型6")` |
| SC Bridge | `[SC-Bridge]` | 由 SC-Pool 使用 |
| 调度器通用 | `[SW]`, `[Resume]`, `[Prescan]` | `logger.info("[SW] SW 阶段完成: ...")` |

### 5.2 日志级别约定

```python
logger.error()    # 可恢复或不可恢复的错误，用户需要关注
logger.warning()  # 不影响主流程但值得注意的异常情况
logger.info()     # 正常的进度/状态信息（用户可见）
logger.debug()    # 调试细节（默认不显示）
```

### 5.3 日志消息规范

- **中文消息**：日志正文使用中文，标签使用英文
- 例：`"[SW] 正在打开模型 (OpenDoc6): model_gen4.SLDPRT"`
- 避免中英文混写标签：使用 `[SW-COM]` 而非 `[SW-COM操作]`

---

## 6. 方法与结构职责

### 6.1 方法拆分原则

- **一个方法一个职责**：每个方法只做一件事
- **入口薄包装**：入口方法只做参数校验和流程编排，具体实现委托给子方法
- **finally 职责归属**：资源清理方法（如 `_disconnect_sw()`）独立提取，并在入口方法的 `try/finally` 中调用

```python
def execute_sw_step(self) -> bool:
    """薄入口：校验参数 → 编排子步骤 → 返回结果"""
    # 1. 校验
    # 2. try: CoInitialize()
    #       try: _connect_sw() → _open_sw_model() → ... → return
    #       finally: _disconnect_sw()
    #    except: ...
    
def _connect_sw(self):
    """单一职责：三层降级连接 SW，返回 sw_app 或 None"""

def _disconnect_sw(self, sw_app, doc, sw_model):
    """单一职责：关闭文档+退出 SW+释放 COM，静默处理 None"""
```

### 6.2 方法规格

- 所有方法应有文档字符串（docstring），说明：
  - 方法职责
  - 参数说明（Args:）
  - 返回值说明（Returns:）
- 私有方法的 docstring 可以比公有方法更简洁

### 6.3 步骤命名对称性

SW 和 SC 步骤遵循对称的方法结构：

```python
# SW 步骤
execute_sw_step()           # 入口
    _connect_sw()           # 连接
    _open_sw_model()        # 打开模型
    _rebuild_and_export_per_config()  # 逐构型重建并导出
    _verify_step_exports()  # 校验
    _disconnect_sw()        # 清理

# SC 步骤
execute_sc_step()           # 入口 (委托 SCProcessPool)
    SCProcessPool.run_config()     # 进程池管理
        _execute_in_slot()         # 执行
        _terminate_bridge_and_sc() # 清理
```

---

## 7. 错误处理模式

### 7.1 返回值约定

```python
# 执行方法统一返回 bool
def execute_sw_step(self) -> bool: ...
def execute_sc_step(self, config_name: int) -> bool: ...

# 校验/验证方法返回详细结果
def _validate_design_table(self, excel_path: str) -> list: ...
def _rebuild_and_export_per_config(self, doc, step_dir) -> tuple: ...

# 连接/初始化方法返回对象或 None
def _connect_sw(self): ...  # → sw_app or None
def _open_sw_model(self, ...): ...  # → doc or None
```

### 7.2 状态与取消

步骤状态只能由调度器通过单一迁移函数修改；执行器（stage handler / worker agent）
只上报结果，不直接写状态。取消与暂停统一通过取消令牌传递，不再新增
`threading.Event` + `sleep` 轮询、也不再新增由执行器自行改写状态的分支。
状态定义与合法迁移表见 `docs/architecture-redesign.md`。

### 7.3 COM 清理安全模式

```python
def _disconnect_sw(self, sw_app, doc, sw_model: str):
    """
    设计为在 finally 块中安全调用，sw_app/doc 可能为 None。
    每个操作都有独立的 try/except 防护。
    """
    # 步骤1: 关闭文档
    if doc is not None and ENGINE_CONFIG.get("sw_close_doc_on_finish", True):
        try:
            title = doc.GetTitle()
        except Exception:
            title = os.path.basename(sw_model)
        try:
            sw_app.CloseDoc(title)
        except Exception:
            pass
    
    # 步骤2: 释放 COM；SW 进程退出由全量清理统一处理
    del doc; del sw_app; gc.collect()
    pythoncom.CoUninitialize()
```

---

## 附录 A: 速查表

### A.1 目标任务状态

```python
# 仅允许 docs/architecture-redesign.md §4.2 的合法迁移；Paused/Retrying/UnknownRemote 不再存在
JOB_PENDING   = "pending"     # 等待执行
JOB_RUNNING   = "running"     # 已租用执行中
JOB_SUCCEEDED = "succeeded"   # 成功且产物已校验
JOB_FAILED    = "failed"      # 终态失败
JOB_CANCELLED = "cancelled"   # 已取消
```

### A.2 配置数据结构

配置字段、默认值与校验规则统一定义在 daemon 的 schema 中；字段命名、单位后缀
与迁移边界见 `docs/architecture-redesign.md`。本规范不再维护独立的 TOML↔dict
↔Rust struct 映射表。
