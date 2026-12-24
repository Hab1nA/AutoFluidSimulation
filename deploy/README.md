# AutoFluid 部署指南（v4 控制面）
拓扑：`spica`（TUI + SolidWorks/SpaceClaim agent）→ `violet`（daemon）→ `ocar`（Fluent agent），经 Tailscale 私网直连；无 SSH 隧道、`schtasks` 或 flag 文件协议。

## 1. 准备
1. 三端同版本：`git clone <repo> AutoFluidSimulation && cd AutoFluidSimulation && python -m venv .venv && .venv\Scripts\python.exe -m pip install -r requirements.txt`。
2. 编辑 `autofluid_config.toml`（唯一配置源）：`[daemon]` listen/data_dir/log_dir；`[table]` Excel 与参数列；`[[workers]]` spica（solidworks/spaceclaim）与 ocar（fluent）的 paths/params/capabilities；`[[pipeline.stages]]` 依赖、输入输出模板、超时/重试；校验 `python -m autofluid config validate`。
3. Token（violet 环境变量或 `.env` 经 systemd `EnvironmentFile`）：`AUTOFLUID_API_TOKEN=<admin-token>`、`AUTOFLUID_AGENT_TOKEN_SPICA=<spica-token>`、`AUTOFLUID_AGENT_TOKEN_OCAR=<ocar-token>`。

## 2. violet：daemon
```bash
sudo mkdir -p /opt/autofluid /etc/autofluid /var/log/autofluid
sudo cp deploy/autofluidd.service /etc/systemd/system/autofluidd.service
sudo cp autofluid_config.toml /etc/autofluid/config.toml
printf 'AUTOFLUID_API_TOKEN=change-me\nAUTOFLUID_AGENT_TOKEN_SPICA=change-spica\nAUTOFLUID_AGENT_TOKEN_OCAR=change-ocar\n' | sudo tee /etc/autofluid/daemon.env >/dev/null
sudo chmod 600 /etc/autofluid/daemon.env && sudo systemctl daemon-reload && sudo systemctl enable --now autofluidd
python -m autofluid --url http://127.0.0.1:8787 --token change-me status
python -m autofluid --url http://127.0.0.1:8787 --token change-me doctor
```
（先将仓库同步到 `/opt/autofluid`，含 `.venv`。）

## 3. spica / ocar：worker agent
1. 复制 `autofluid_agent.toml.example` → `C:\ProgramData\AutoFluid\agent.toml`：`agent_id="spica"`（ocar 改 `"ocar"`）、`daemon_url="http://violet:8787"`（Tailscale 域名/IP）、`capabilities=["solidworks","spaceclaim"]`（ocar `["fluent"]`）；token 用环境变量 `AUTOFLUID_AGENT_TOKEN`/`AUTOFLUID_AGENT_TOKEN_<ID>` 注入。
2. spica（SW/SC）必须交互式桌面会话（COM 无法在 Session 0 服务可靠运行），用登录计划任务：
```powershell
powershell -ExecutionPolicy Bypass -File deploy\install_agent_task.ps1 -ProjectDir "C:\Users\XKZ\Documents\VSCode Projects\AutoFluidSimulation" -AgentConfig "C:\ProgramData\AutoFluid\agent.toml"
```
   - 若 Excel COM 提供者是 WPS（SolidWorks 设计表刷新/保存挂起），在 worker params 设置 `sw_detach_excel = true`：导出期间临时移走外部参数表、结束后恢复，仍按导出前快照校验构型集合。
   - ocar（Fluent）也必须交互式桌面会话：实测 `ui_mode=gui` 的 Fluent 在 Session 0 启动会 Abnormal Exit；用 `install_agent_task.ps1 -User bh` 安装登录计划任务即可。`install_agent_service.ps1`（NSSM 服务）仅适用于 headless Fluent。
agent 主动出站 `ws://<violet>:8787/agent/v1`；Tailscale 提供链路加密，token 在注册与 blob 请求中校验；需 TLS 可在 uvicorn 前挂反向代理并用 `https://`。
3. ocar 将远程脚本同步到 `paths.scripts_dir`（`D:\xkz_1020\scripts`，含 `fluent_chemkin_files` → `ref_files_dir`），一次性 `scp`/`robocopy` 即可；控制面不做脚本上传。
4. 确认在线：`python -m autofluid --url http://violet:8787 --token change-me workers`。

## 4. spica：TUI 与 CLI
```powershell
cd autofluid-tui; cargo build --release; cd ..
$env:AUTOFLUID_API_URL = "http://violet:8787"; $env:AUTOFLUID_API_TOKEN = "change-me"
python start_client.py
```
CLI（`--help` 查看全部）：`python -m autofluid --url http://violet:8787 --token change-me start`；`... jobs`、`... job <job_id>`、`... logs --since 0`、`... retry|cancel|reset <job_id>`、`... config set daemon.dispatch_interval_seconds 0.5`。

## 5. 旧配置与旧状态库迁移
```bash
python -m autofluid config migrate-legacy old_config.toml --dry-run   # 打印新 TOML + 未映射项
python -m autofluid config migrate-legacy old_config.toml --output autofluid_config.toml
python -m autofluid migrate-legacy data/pipeline_state_<fingerprint>.db --dry-run
python -m autofluid migrate-legacy data/pipeline_state_<fingerprint>.db
```
映射：`Completed→succeeded`、`Error→failed`、其余→pending；`transfer` 等未定义阶段跳过并记报告；旧库只读保留。

## 6. 运维说明
- 无 SSH 隧道/反向隧道 watchdog/`schtasks`/flag 文件；`ssh` 仅一次性部署/脚本拷贝。
- daemon 重启：SQLite 持久化状态与租约，自动回收过期租约并重新派发；worker 断线立即将其 running 任务回退 pending；agent 断线终止本地子进程，重连重新领取，旧 attempt 结果按 `attempt_no`/`generation` 丢弃。
- 日志：daemon `logs/autofluid/daemon.log`；任务日志经 SSE `/api/v1/events` 与 `/api/v1/logs` 查询；TUI `export` 导出 `logs/local/exports/`；审计事件在 `state.db` 的 `events` 表。
- 并发 Fluent：每个作业使用独立工作目录（`paths.working_dir/<stage>_<config>_a<attempt>`）；取消/失败/断线时 adapter 按 `cleanup-fluent-*.bat`/`fluent-*.trn` 中的 PID 清理 Fluent 进程树。

## 7. 备份与恢复
- 备份：`autofluid_config.toml`（生产 `/etc/autofluid/config.toml`）、WAL checkpoint 后的 `data_dir/state.db` 与 `blobs/`。
- 恢复：还原配置与 `data_dir` 后启动 `autofluidd`，自动回收过期租约并重新派发未完成任务（`running` 任务若 worker 重连时仍在执行则保留租约，否则回 `pending`）。
