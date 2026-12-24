# AutoFluid 部署指南（v4 控制面）

拓扑：`spica`（TUI + SolidWorks/SpaceClaim agent）→ `violet`（daemon）→ `ocar`（Fluent agent），
全部经 Tailscale 私网直连；不再有 SSH 隧道、`schtasks` 或 flag 文件协议。

## 1. 准备

1. 代码与虚拟环境（三端同版本）：

   ```powershell
   git clone <repo> AutoFluidSimulation
   cd AutoFluidSimulation
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

2. 编辑 `autofluid_config.toml`（唯一配置源）：
   - `[daemon]`：`listen`、`data_dir`、`log_dir`；
   - `[table]`：Excel 路径与参数列；
   - `[[workers]]`：`spica`（`solidworks`、`spaceclaim`）与 `ocar`（`fluent`）的 `paths`/`params`/`capabilities`；
   - `[[pipeline.stages]]`：阶段依赖、输入输出模板与超时/重试。
   - 校验：`python -m autofluid config validate`。

3. Token：在 `violet` 上通过环境变量注入（或写入 `.env` 再由 systemd `EnvironmentFile` 加载）：
   - `AUTOFLUID_API_TOKEN=<admin-token>`
   - `AUTOFLUID_AGENT_TOKEN_SPICA=<spica-token>`
   - `AUTOFLUID_AGENT_TOKEN_OCAR=<ocar-token>`

## 2. violet：daemon

```bash
sudo mkdir -p /opt/autofluid /etc/autofluid /var/log/autofluid
# 将仓库同步到 /opt/autofluid（含 .venv）
sudo cp deploy/autofluidd.service /etc/systemd/system/autofluidd.service
sudo cp autofluid_config.toml /etc/autofluid/config.toml
sudo tee /etc/autofluid/daemon.env >/dev/null <<'EOF'
AUTOFLUID_API_TOKEN=change-me
AUTOFLUID_AGENT_TOKEN_SPICA=change-spica
AUTOFLUID_AGENT_TOKEN_OCAR=change-ocar
EOF
sudo chmod 600 /etc/autofluid/daemon.env
sudo systemctl daemon-reload
sudo systemctl enable --now autofluidd
```

健康检查：

```bash
python -m autofluid --url http://127.0.0.1:8787 --token change-me status
python -m autofluid --url http://127.0.0.1:8787 --token change-me doctor
```

## 3. spica / ocar：worker agent

1. 复制引导配置模板 `autofluid_agent.toml.example` 到 `C:\ProgramData\AutoFluid\agent.toml`：

   ```toml
   [agent]
   agent_id = "spica"                 # ocar 改为 "ocar"
   daemon_url = "http://violet:8787"  # Tailscale 域名或 IP
   capabilities = ["solidworks", "spaceclaim"]  # ocar: ["fluent"]
   ```

2. 启动方式（按节点类型选择）：

   - **spica（SolidWorks / SpaceClaim）**：必须运行在交互式桌面会话，SolidWorks COM 无法在
     Session 0 服务中可靠工作。使用计划任务脚本在当前用户登录时启动：

     ```powershell
     powershell -ExecutionPolicy Bypass -File deploy\install_agent_task.ps1 `
       -ProjectDir "C:\Users\XKZ\Documents\VSCode Projects\AutoFluidSimulation" `
       -AgentConfig "C:\ProgramData\AutoFluid\agent.toml"
     ```

   - **ocar（Fluent）**：可用 NSSM 安装为 Windows 服务（也可使用上面的计划任务方式）：

     ```powershell
     powershell -ExecutionPolicy Bypass -File deploy\install_agent_service.ps1 `
       -ProjectDir "C:\Users\XKZ\Documents\VSCode Projects\AutoFluidSimulation" `
       -AgentConfig "C:\ProgramData\AutoFluid\agent.toml"
     ```

   agent 进程始终主动出站连接 daemon（`ws://<violet>:8787/agent/v1`）；Tailscale 私网已提供
   链路加密，token 在注册与 blob 请求中校验。如未来需要 TLS，可在 uvicorn 前挂反向代理并改用 `https://`。

3. ocar 额外需要把远程脚本同步到 `paths.scripts_dir`（`D:\xkz_1020\scripts`，含
   `fluent_chemkin_files` 到 `ref_files_dir`），一次性 `scp`/`robocopy` 即可；控制面不再做脚本上传。

4. 在 daemon 端确认在线：

   ```bash
   python -m autofluid --url http://violet:8787 --token change-me workers
   ```

## 4. spica：TUI 与 CLI

```powershell
# 编译（已有 rebuild.bat 也可）
cd autofluid-tui; cargo build --release; cd ..
$env:AUTOFLUID_API_URL = "http://violet:8787"
$env:AUTOFLUID_API_TOKEN = "change-me"
python start_client.py
```

CLI 常用命令（`python -m autofluid --help` 查看全部）：

```bash
python -m autofluid --url http://violet:8787 --token change-me start
python -m autofluid ... jobs
python -m autofluid ... job <job_id>
python -m autofluid ... logs --since 0
python -m autofluid ... retry|cancel|reset <job_id>
python -m autofluid ... config set daemon.dispatch_interval_seconds 0.5
```

## 5. 旧配置与旧状态库迁移

旧版多节 `autofluid_config.toml`（`[local_paths]`/`[remote_config]`/`[[workstations]]` 等）：

```bash
python -m autofluid config migrate-legacy old_config.toml --dry-run   # 打印新 TOML + 未映射项
python -m autofluid config migrate-legacy old_config.toml --output autofluid_config.toml
```

旧状态库：

```bash
python -m autofluid migrate-legacy data/pipeline_state_<fingerprint>.db --dry-run
python -m autofluid migrate-legacy data/pipeline_state_<fingerprint>.db
```

映射规则：`Completed`→`succeeded`、`Error`→`failed`、其余→`pending`；`transfer` 等新流水线
未定义的阶段会被跳过并记入报告。旧库只读保留。

## 6. 运维说明

- 无 SSH 隧道、无反向隧道 watchdog、无 `schtasks`/flag 文件；`ssh` 仅用于一次性部署/脚本拷贝。
- daemon 重启：SQLite 持久化状态与租约，重启后自动回收过期租约并重新派发。
- worker 断线：daemon 立即把其 running 任务回退为 pending；agent 断线时会终止本地子进程，
  重连后重新领取任务，旧 attempt 的结果按 `attempt_no`/`generation` 丢弃。
- 日志：daemon `logs/autofluid/daemon.log`；任务日志通过 SSE `/api/v1/events` 与
  `/api/v1/logs` 查询；TUI `export` 导出到 `logs/local/exports/`。

## 7. 备份与恢复

- 备份对象：`autofluid_config.toml`（生产为 `/etc/autofluid/config.toml`）、`data_dir` 下的
  `state.db`（建议先让 SQLite 完成 WAL checkpoint）与 `blobs/`。
- 恢复：还原配置与 `data_dir` 后启动 `autofluidd`；daemon 启动后自动回收过期租约并重新派发
  未完成任务（`running` 任务若 worker 重连时仍在执行则保留租约，否则回到 `pending`）。
- 任务日志/审计事件保存在 `state.db` 的 `events` 表，可通过 `/api/v1/logs`、`/api/v1/events`
  或 TUI `export` 导出到 `logs/local/exports/`。
