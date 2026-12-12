//! Worker 进程管理器。
//!
//! 管理本地 LocalWorker 子进程和工作站 SSH 反向隧道进程的生命周期。
//! 与 `DaemonManager` 类似，通过子进程方式启动/停止 worker 相关进程。

use std::io::{BufRead, BufReader, Read, Write};
use std::path::PathBuf;
use std::process::{Child, Command, Output, Stdio};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};

use crate::ipc::client::IpcClient;
use crate::settings::{SettingsConfig, WorkstationConfig};
use crate::state::LogBuffer;
use crate::utils::{
    is_pid_alive, kill_process_tree, process_command_line, resolve_powershell_exe,
    run_command_with_timeout, wait_for_pid_dead, workstation_env_token,
};

const SERVER_DAEMON_DEFAULT_PROJECT_DIR: &str = "/root/AutoFluidSimulation";
const WORKSTATION_TUNNEL_READY_TIMEOUT: Duration = Duration::from_secs(120);
const WORKSTATION_TUNNEL_READY_POLL_INTERVAL: Duration = Duration::from_secs(5);
const WORKSTATION_TUNNEL_STATUS_TIMEOUT: Duration = Duration::from_secs(30);
const SERVER_ENV_SYNC_MAX_ATTEMPTS: usize = 3;
const SERVER_ENV_SYNC_RETRY_DELAY: Duration = Duration::from_secs(2);

/// 进程终止结果
enum StopResult {
    /// 没有进程需要终止
    NoProcess,
    /// 进程已自行退出
    AlreadyExited,
    /// 成功终止
    Terminated,
    /// 终止过程中出错
    Error(String),
}

#[derive(Clone, Copy)]
enum WorkerPidKind {
    LocalWorker,
    TunnelWorkstation,
    TunnelLocalWorker,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum WorkstationTunnelOwner {
    Workstation,
    LocalRelay,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct WorkstationTunnelSpec {
    id: String,
    remote_host: String,
    remote_port: u16,
    target_host: String,
    target_port: u16,
}

impl WorkerPidKind {
    fn filename(self) -> &'static str {
        match self {
            Self::LocalWorker => "local_worker.pid",
            Self::TunnelWorkstation => "tunnel_workstation.pid",
            Self::TunnelLocalWorker => "tunnel_localworker.pid",
        }
    }

    fn label(self) -> &'static str {
        match self {
            Self::LocalWorker => "本地 Worker",
            Self::TunnelWorkstation => "工作站 SSH 隧道",
            Self::TunnelLocalWorker => "本机 SSH 隧道",
        }
    }
}

/// WorkerManager 管理本地 LocalWorker 进程和 SSH 隧道进程。
pub struct WorkerManager {
    /// 本地 LocalWorker 子进程
    worker_process: Option<Child>,
    /// 本地 LocalWorker 是常驻进程，TUI 退出时不应隐式杀掉；显式 stop/restart 时再清理。
    worker_started_detached: bool,
    /// 工作站 SSH 反向隧道子进程
    workstation_tunnel_process: Option<Child>,
    /// 服务器到本机 LocalWorker 的 SSH 反向隧道子进程
    local_worker_tunnel_process: Option<Child>,
    /// 最近一次启动 worker 时使用的项目目录，用于跨会话 PID 文件清理。
    project_dir: PathBuf,
}

impl WorkerManager {
    pub fn new() -> Self {
        Self {
            worker_process: None,
            worker_started_detached: false,
            workstation_tunnel_process: None,
            local_worker_tunnel_process: None,
            project_dir: std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")),
        }
    }

    /// 检查进程是否仍在运行。
    ///
    /// `None` → 没有进程 → 返回 `false`。
    /// `Some(child)` 且 `try_wait()` 返回 `Ok(None)` → 仍在运行 → `true`。
    fn is_process_running(proc: &mut Option<Child>) -> bool {
        proc.as_mut()
            .is_some_and(|p| p.try_wait().ok().flatten().is_none())
    }

    /// 启动所有 worker：建立 SSH 隧道 + 执行 daemon 端准备 + 启动本地 LocalWorker。
    ///
    /// 该函数会同步等待工作站自维护隧道连通性，必须从后台 worker 任务调用。
    pub fn start_workers_with_prepare<F>(
        &mut self,
        project_dir: &str,
        log_buffer: &mut LogBuffer,
        prepare_remote_workers: F,
    ) -> bool
    where
        F: FnOnce(&mut LogBuffer) -> bool,
    {
        log::info!("开始启动 Worker 进程");
        self.project_dir = PathBuf::from(project_dir);
        if let Err(e) = Self::create_worker_tunnel_owner_marker_for(&self.project_dir) {
            log_buffer.push_info(format!("❌ Worker 会话 owner marker 创建失败: {}", e));
            return false;
        }

        // 1. 启动所有工作站 SSH 反向隧道
        if !self.start_workstation_tunnels(project_dir, log_buffer) {
            log_buffer
                .push_info("❌ 工作站 SSH 隧道全部启动失败，已停止 Worker 启动流程".to_string());
            self.rollback_failed_worker_start(log_buffer);
            return false;
        }

        // 2. 在 server 模式下把反向隧道 reachable 地址合并到 ocar .env。
        if let Err(e) = sync_server_workstation_reachable_env(project_dir) {
            log_buffer.push_info(format!("❌ 同步服务器工作站 SSH reachable 配置失败: {e}"));
            self.rollback_failed_worker_start(log_buffer);
            return false;
        }

        // 3. 通知 daemon 端刷新配置并验证工作站 SSH 连通性
        if !prepare_remote_workers(log_buffer) {
            log_buffer
                .push_info("❌ daemon 端 Worker 准备失败，已停止本地 Worker 启动".to_string());
            self.rollback_failed_worker_start(log_buffer);
            return false;
        }

        // 4. 启动本地 LocalWorker 进程
        if !self.start_local_worker(project_dir, log_buffer) {
            log_buffer.push_info("❌ 本地 Worker 启动失败".to_string());
            self.rollback_failed_worker_start(log_buffer);
            return false;
        }

        // 5. 仅旧版 reverse_tunnel 拓扑需要服务器到本机的 SSH 反向隧道。
        // 当前拆分拓扑中 LocalWorker 主动连接 daemon IPC，daemon 不再回连本机。
        if !local_worker_tunnel_required() {
            log_buffer.push_info(
                "✅ LocalWorker 通过直达 IPC 连接 daemon，跳过本机反向 SSH 隧道".to_string(),
            );
        } else if !self.start_tunnel(project_dir, log_buffer, "LocalWorker") {
            log_buffer.push_info("❌ 本机 SSH 隧道启动失败，已停止 Worker 启动流程".to_string());
            self.rollback_failed_worker_start(log_buffer);
            return false;
        }

        log_buffer.push_info("✅ Worker 启动流程完成".to_string());
        true
    }

    /// 停止所有 worker，并用项目目录中的 PID 文件清理跨会话残留进程。
    pub fn stop_workers_for_project(
        &mut self,
        project_dir: Option<&str>,
        log_buffer: &mut LogBuffer,
    ) -> bool {
        if let Some(project_dir) = project_dir {
            self.project_dir = PathBuf::from(project_dir);
        }
        log::info!("开始停止 Worker 进程");
        let mut success = true;
        if let Err(e) = Self::remove_worker_tunnel_owner_marker_for(&self.project_dir) {
            log_buffer.push_info(format!("⚠️ Worker 会话 owner marker 清理失败: {}", e));
            success = false;
        }

        // 1. 终止本地 LocalWorker 进程
        if !self.stop_local_worker(log_buffer) {
            success = false;
        }

        // 2. 终止 SSH 隧道进程
        if !self.stop_tunnel(log_buffer) {
            success = false;
        }

        Self::uninstall_tunnel_watchdogs_for_path(&self.project_dir, log_buffer);

        for kind in [WorkerPidKind::LocalWorker, WorkerPidKind::TunnelLocalWorker] {
            if !Self::cleanup_pid_file_for_path(&self.project_dir, kind) {
                log_buffer.push_info(format!("⚠️ {} PID 文件清理失败", kind.label()));
                success = false;
            }
        }
        if workstation_tunnel_owner_mode() == WorkstationTunnelOwner::LocalRelay
            && !Self::cleanup_workstation_tunnel_pid_files_for_path(&self.project_dir)
        {
            log_buffer.push_info("⚠️ 工作站 SSH 隧道 PID 文件清理失败".to_string());
            success = false;
        }

        if success {
            log_buffer.push_info("✅ 所有 Worker 已停止".to_string());
        }
        success
    }

    fn rollback_failed_worker_start(&mut self, log_buffer: &mut LogBuffer) {
        let _ = Self::remove_worker_tunnel_owner_marker_for(&self.project_dir);
        let _ = self.stop_local_worker(log_buffer);
        let _ = self.stop_tunnel(log_buffer);
        Self::uninstall_tunnel_watchdogs_for_path(&self.project_dir, log_buffer);
        for kind in [WorkerPidKind::LocalWorker, WorkerPidKind::TunnelLocalWorker] {
            let _ = Self::cleanup_pid_file_for_path(&self.project_dir, kind);
        }
        if workstation_tunnel_owner_mode() == WorkstationTunnelOwner::LocalRelay {
            let _ = Self::cleanup_workstation_tunnel_pid_files_for_path(&self.project_dir);
        }
    }
    /// 本地 LocalWorker 是否正在运行。
    pub fn is_worker_running(&mut self) -> bool {
        Self::is_process_running(&mut self.worker_process)
    }

    /// Return true when a managed process handle exists and has exited unexpectedly.
    pub fn has_exited_managed_process(&mut self) -> bool {
        Self::process_exited(&mut self.worker_process)
            || (workstation_tunnel_owner_mode() == WorkstationTunnelOwner::LocalRelay
                && Self::process_exited(&mut self.workstation_tunnel_process))
            || Self::process_exited(&mut self.local_worker_tunnel_process)
    }

    // ------------------------------------------------------------------
    // 内部方法
    // ------------------------------------------------------------------

    fn process_exited(proc: &mut Option<Child>) -> bool {
        proc.as_mut()
            .and_then(|p| p.try_wait().ok().flatten())
            .is_some()
    }

    fn start_workstation_tunnels(&mut self, project_dir: &str, log_buffer: &mut LogBuffer) -> bool {
        if workstation_tunnel_owner_mode() != WorkstationTunnelOwner::LocalRelay {
            return self.ensure_workstation_owned_tunnels(project_dir, log_buffer);
        }
        self.start_local_relay_workstation_tunnels(project_dir, log_buffer)
    }

    fn ensure_workstation_owned_tunnels(
        &mut self,
        project_dir: &str,
        log_buffer: &mut LogBuffer,
    ) -> bool {
        if workstation_tunnel_specs_for_project(project_dir).is_empty() {
            log::info!("所有工作站均由服务器侧直连，跳过前端工作站 SSH 反向隧道");
            log_buffer.push_info(
                "✅ 工作站使用服务器侧直连（tailscale/vpn），跳过前端 SSH 反向隧道".to_string(),
            );
            return true;
        }
        let python = resolve_python_exe(project_dir);
        let mut cmd = Command::new(&python);
        cmd.args([
            "-m",
            "tools.workstation_tunnel",
            "ensure",
            "--all",
            "--jobs",
            "4",
            "--progress-jsonl",
            "--project-dir",
            project_dir,
        ])
        .current_dir(project_dir);

        #[cfg(target_os = "windows")]
        {
            use std::os::windows::process::CommandExt;
            use windows_sys::Win32::System::Threading::CREATE_NO_WINDOW;
            cmd.creation_flags(CREATE_NO_WINDOW);
        }

        match run_workstation_tunnel_command_with_progress(
            &mut cmd,
            Duration::from_secs(180),
            log_buffer,
        ) {
            Ok(output) if output.status.success() => {
                let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
                if stdout.is_empty() {
                    log_buffer.push_info("✅ 工作站自持有 SSH 隧道检查/修复命令已完成".to_string());
                } else {
                    log_buffer.push_info(format!(
                        "✅ 工作站自持有 SSH 隧道检查/修复命令已完成: {}",
                        stdout
                    ));
                }
                self.wait_for_workstation_owned_tunnels_ready(project_dir, log_buffer)
            }
            Ok(output) => {
                let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
                let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
                if workstation_tunnel_ensure_needs_readiness_wait(&stdout) {
                    log_buffer.push_info(
                        "⏳ 工作站自持有 SSH 隧道修复已触发，继续等待隧道就绪".to_string(),
                    );
                    return self.wait_for_workstation_owned_tunnels_ready(project_dir, log_buffer);
                }
                let detail = if stderr.is_empty() { stdout } else { stderr };
                log::error!("工作站自持有 SSH 隧道检查/修复失败: {}", detail);
                log_buffer.push_info(format!(
                    "⚠️ 工作站自持有 SSH 隧道检查/修复失败: {}",
                    if detail.is_empty() {
                        output.status.to_string()
                    } else {
                        detail
                    }
                ));
                false
            }
            Err(e) => {
                log::error!("工作站自持有 SSH 隧道检查/修复失败: {}", e);
                log_buffer.push_info(format!("⚠️ 工作站自持有 SSH 隧道检查/修复失败: {}", e));
                false
            }
        }
    }

    fn wait_for_workstation_owned_tunnels_ready(
        &self,
        project_dir: &str,
        log_buffer: &mut LogBuffer,
    ) -> bool {
        self.wait_for_workstation_owned_tunnels_ready_with_timeout(
            project_dir,
            log_buffer,
            WORKSTATION_TUNNEL_READY_TIMEOUT,
            WORKSTATION_TUNNEL_READY_POLL_INTERVAL,
        )
    }

    fn wait_for_workstation_owned_tunnels_ready_with_timeout(
        &self,
        project_dir: &str,
        log_buffer: &mut LogBuffer,
        ready_timeout: Duration,
        poll_interval: Duration,
    ) -> bool {
        let deadline = Instant::now() + ready_timeout;
        let python = resolve_python_exe(project_dir);
        let mut last_detail = "等待超时，未获得工作站隧道状态".to_string();
        let mut attempt = 0usize;

        loop {
            if Instant::now() >= deadline {
                break;
            }
            attempt += 1;
            let mut cmd = Command::new(&python);
            cmd.args([
                "-m",
                "tools.workstation_tunnel",
                "status",
                "--all",
                "--jobs",
                "4",
                "--project-dir",
                project_dir,
            ])
            .current_dir(project_dir)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());

            #[cfg(target_os = "windows")]
            {
                use std::os::windows::process::CommandExt;
                use windows_sys::Win32::System::Threading::CREATE_NO_WINDOW;
                cmd.creation_flags(CREATE_NO_WINDOW);
            }

            log_buffer.push_info(format!(
                "⏳ 工作站自持有 SSH 隧道状态检查第 {attempt} 次..."
            ));
            match run_command_with_timeout(&mut cmd, WORKSTATION_TUNNEL_STATUS_TIMEOUT) {
                Ok(output) => {
                    let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
                    let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
                    match workstation_tunnel_results_all_ok(&stdout) {
                        Ok(()) => {
                            log_buffer.push_info(
                                "✅ 工作站自持有 SSH 隧道全部通过连通性检查".to_string(),
                            );
                            return true;
                        }
                        Err(detail) => {
                            last_detail = if stderr.is_empty() {
                                detail
                            } else {
                                format!("{detail}; stderr={stderr}")
                            };
                        }
                    }
                }
                Err(error) => {
                    last_detail = error;
                }
            }

            log_buffer.push_info(format!(
                "⏳ 工作站自持有 SSH 隧道尚未全部就绪，{} 秒后继续等待自动重连: {}",
                poll_interval.as_secs(),
                truncate_detail(&last_detail, 300)
            ));
            std::thread::sleep(poll_interval);
        }

        log_buffer.push_info(format!(
            "❌ 工作站自持有 SSH 隧道在 {} 秒内未全部就绪: {}",
            ready_timeout.as_secs(),
            truncate_detail(&last_detail, 800)
        ));
        false
    }

    pub fn uninstall_workstation_owned_tunnels_for_project(
        project_dir: &str,
        log_buffer: &mut LogBuffer,
    ) -> bool {
        if workstation_tunnel_owner_mode() == WorkstationTunnelOwner::LocalRelay {
            return true;
        }
        if workstation_tunnel_specs_for_project(project_dir).is_empty() {
            log_buffer.push_info(
                "✅ 工作站使用服务器侧直连（tailscale/vpn），无需卸载前端 SSH 反向隧道".to_string(),
            );
            return true;
        }

        let python = resolve_python_exe(project_dir);
        let mut cmd = Command::new(&python);
        cmd.args([
            "-m",
            "tools.workstation_tunnel",
            "uninstall",
            "--all",
            "--project-dir",
            project_dir,
        ])
        .current_dir(project_dir)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

        #[cfg(target_os = "windows")]
        {
            use std::os::windows::process::CommandExt;
            use windows_sys::Win32::System::Threading::CREATE_NO_WINDOW;
            cmd.creation_flags(CREATE_NO_WINDOW);
        }

        match run_command_with_timeout(&mut cmd, Duration::from_secs(180)) {
            Ok(output) => {
                let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
                let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
                if !output.status.success() {
                    let detail = if stderr.is_empty() { stdout } else { stderr };
                    log_buffer.push_info(format!(
                        "⚠️ 工作站自持有 SSH 隧道卸载失败: {}",
                        if detail.is_empty() {
                            output.status.to_string()
                        } else {
                            truncate_detail(&detail, 800)
                        }
                    ));
                    return false;
                }
                match workstation_tunnel_results_all_ok(&stdout) {
                    Ok(()) => {
                        log_buffer.push_info(
                            "✅ 工作站自持有 SSH 隧道计划任务和进程已全部卸载".to_string(),
                        );
                        true
                    }
                    Err(detail) => {
                        let detail = if stderr.is_empty() {
                            detail
                        } else {
                            format!("{detail}; stderr={stderr}")
                        };
                        log_buffer.push_info(format!(
                            "⚠️ 工作站自持有 SSH 隧道卸载不完整: {}",
                            truncate_detail(&detail, 800)
                        ));
                        false
                    }
                }
            }
            Err(error) => {
                log_buffer.push_info(format!(
                    "⚠️ 工作站自持有 SSH 隧道卸载失败: {}",
                    truncate_detail(&error, 800)
                ));
                false
            }
        }
    }

    fn start_local_relay_workstation_tunnels(
        &mut self,
        project_dir: &str,
        log_buffer: &mut LogBuffer,
    ) -> bool {
        let specs = workstation_tunnel_specs_for_project(project_dir);
        if specs.is_empty() {
            log_buffer.push_info(
                "✅ 工作站使用服务器侧直连（tailscale/vpn），跳过前端 SSH 反向隧道".to_string(),
            );
            return true;
        }

        let mut success_count = 0usize;
        let mut failure_count = 0usize;
        for spec in specs {
            if self.start_workstation_tunnel(project_dir, log_buffer, &spec) {
                success_count += 1;
            } else {
                failure_count += 1;
            }
        }

        if success_count == 0 {
            return false;
        }
        if failure_count > 0 {
            log_buffer.push_info(format!(
                "⚠️ 部分工作站 SSH 隧道启动失败，继续使用已连通工作站 ({success_count} 成功 / {failure_count} 失败)"
            ));
        }
        true
    }

    /// 启动本地 LocalWorker 子进程。
    fn start_local_worker(&mut self, project_dir: &str, log_buffer: &mut LogBuffer) -> bool {
        if self.is_worker_running() {
            log_buffer.push_info("⚠️ 本地 Worker 已在运行中".to_string());
            return true;
        }
        self.worker_process = None;

        // The LocalWorker is intentionally detached across TUI sessions. Reuse
        // a live worker recorded in the PID file instead of spawning a second
        // poller for the same worker_id.
        if let Some(pid) = Self::read_pid_file_for(project_dir, WorkerPidKind::LocalWorker) {
            if is_pid_alive(pid)
                && Self::worker_pid_is_owned(
                    &PathBuf::from(project_dir),
                    WorkerPidKind::LocalWorker,
                    pid,
                )
            {
                log::info!("复用已运行的本地 LocalWorker: pid={}", pid);
                log_buffer.push_info(format!(
                    "✅ 检测到已运行的本地 Worker (PID: {}), 跳过重复启动",
                    pid
                ));
                self.worker_started_detached = true;
                return true;
            }
        }

        let worker_script = PathBuf::from(project_dir).join("main.py");
        if !worker_script.exists() {
            log_buffer.push_info(format!(
                "❌ Worker 启动脚本不存在: {}",
                worker_script.display()
            ));
            return false;
        }

        let python = resolve_python_exe(project_dir);
        let tunnel_required = local_worker_tunnel_required();
        log::info!(
            "启动本地 LocalWorker: python={}, script={}, tunnel_required={}",
            python,
            worker_script.display(),
            tunnel_required
        );

        let mut cmd = Command::new(&python);
        cmd.arg(&worker_script)
            .arg("--worker")
            .current_dir(project_dir)
            .env(
                "AUTOFLUID_WORKER_CONNECTIVITY_MODE",
                if tunnel_required {
                    "reverse_tunnel"
                } else {
                    "direct"
                },
            )
            // Keep the legacy reachability metadata for older daemons that
            // infer S→L health from it; direct mode is authoritative in the
            // updated daemon health snapshot.
            .env(
                "AUTOFLUID_WORKER_REACHABLE_HOST",
                env_or_default("AUTOFLUID_WORKER_REACHABLE_HOST", "127.0.0.1"),
            )
            .env(
                "AUTOFLUID_WORKER_SSH_PORT",
                env_or_default("AUTOFLUID_WORKER_SSH_PORT", "2223"),
            )
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null());

        #[cfg(target_os = "windows")]
        {
            use std::os::windows::process::CommandExt;
            use windows_sys::Win32::System::Threading::CREATE_NO_WINDOW;
            cmd.creation_flags(CREATE_NO_WINDOW);
        }

        match cmd.spawn() {
            Ok(child) => {
                let pid = child.id();
                let _ = Self::write_pid_file(project_dir, WorkerPidKind::LocalWorker, pid);
                log::info!("本地 LocalWorker 已启动: pid={}", pid);
                log_buffer.push_info(format!("✅ 本地 Worker 已启动 (PID: {})", pid));
                self.worker_process = Some(child);
                self.worker_started_detached = true;
                true
            }
            Err(e) => {
                log::error!("启动本地 LocalWorker 失败: {}", e);
                log_buffer.push_info(format!("❌ 启动本地 Worker 失败: {}", e));
                false
            }
        }
    }

    /// 终止本地 LocalWorker 子进程。
    fn stop_local_worker(&mut self, log_buffer: &mut LogBuffer) -> bool {
        let result = Self::stop_child_process(&mut self.worker_process, "本地 Worker");
        match result {
            StopResult::NoProcess => true,
            StopResult::AlreadyExited => {
                self.worker_started_detached = false;
                log_buffer.push_info("✅ 本地 Worker 已终止".to_string());
                true
            }
            StopResult::Terminated => {
                self.worker_started_detached = false;
                log_buffer.push_info("✅ 本地 Worker 已终止".to_string());
                true
            }
            StopResult::Error(e) => {
                self.worker_started_detached = false;
                log_buffer.push_info(format!("⚠️ 终止本地 Worker 失败: {}", e));
                false
            }
        }
    }

    /// 启动指定方向的 SSH 反向隧道。
    fn start_tunnel(
        &mut self,
        project_dir: &str,
        log_buffer: &mut LogBuffer,
        tunnel_kind: &str,
    ) -> bool {
        let tunnel_process = match tunnel_kind {
            "LocalWorker" => &mut self.local_worker_tunnel_process,
            _ => &mut self.workstation_tunnel_process,
        };

        if Self::is_process_running(tunnel_process) {
            log_buffer.push_info("⚠️ SSH 隧道已在运行中".to_string());
            return true;
        }
        *tunnel_process = None;

        let tunnel_script = PathBuf::from(project_dir)
            .join("scripts")
            .join("start_workstation_reverse_tunnel.ps1");
        if !tunnel_script.exists() {
            log_buffer.push_info(format!(
                "⚠️ SSH 隧道脚本不存在: {}（跳过隧道建立）",
                tunnel_script.display()
            ));
            return false;
        }

        log::info!("启动 SSH 反向隧道: script={}", tunnel_script.display());

        let powershell = resolve_powershell_exe();
        let mut cmd = Command::new(&powershell);
        cmd.args([
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            &tunnel_script.to_string_lossy(),
            "-TunnelKind",
            tunnel_kind,
        ])
        .env(
            "AUTOFLUID_TUNNEL_PID_FILE",
            Self::pid_file_for(
                project_dir,
                if tunnel_kind == "LocalWorker" {
                    WorkerPidKind::TunnelLocalWorker
                } else {
                    WorkerPidKind::TunnelWorkstation
                },
            ),
        )
        .current_dir(project_dir);
        if tunnel_kind == "LocalWorker" {
            if let Some(owner_pid) =
                Self::read_pid_file_for(project_dir, WorkerPidKind::LocalWorker)
            {
                cmd.arg("-OwnerPid").arg(owner_pid.to_string());
            }
        }

        #[cfg(target_os = "windows")]
        {
            use std::os::windows::process::CommandExt;
            use windows_sys::Win32::System::Threading::CREATE_NO_WINDOW;
            cmd.creation_flags(CREATE_NO_WINDOW);
        }

        match run_command_with_timeout(&mut cmd, Duration::from_secs(60)) {
            Ok(output) if output.status.success() => {
                log::info!(
                    "{} SSH 反向隧道脚本已确认可达: powershell={}",
                    tunnel_kind,
                    powershell
                );
                log_buffer.push_info(format!(
                    "✅ {} SSH 反向隧道已建立并通过连通性检查",
                    tunnel_kind
                ));
                true
            }
            Ok(output) => {
                let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
                let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
                let detail = if stderr.is_empty() { stdout } else { stderr };
                let message = if detail.is_empty() {
                    format!("PowerShell 退出状态: {}", output.status)
                } else {
                    format!("PowerShell 退出状态: {}, {}", output.status, detail)
                };
                log::error!("启动 SSH 反向隧道失败: {}", message);
                log_buffer.push_info(format!("⚠️ 启动 SSH 隧道失败: {}", message));
                false
            }
            Err(e) => {
                log::error!("启动 SSH 反向隧道失败: {}", e);
                log_buffer.push_info(format!("⚠️ 启动 SSH 隧道失败: {}", e));
                false
            }
        }
    }

    fn start_workstation_tunnel(
        &mut self,
        project_dir: &str,
        log_buffer: &mut LogBuffer,
        spec: &WorkstationTunnelSpec,
    ) -> bool {
        let tunnel_script = PathBuf::from(project_dir)
            .join("scripts")
            .join("start_workstation_reverse_tunnel.ps1");
        if !tunnel_script.exists() {
            log_buffer.push_info(format!(
                "⚠️ SSH 隧道脚本不存在: {}（跳过隧道建立）",
                tunnel_script.display()
            ));
            return false;
        }

        log::info!(
            "启动工作站 SSH 反向隧道: workstation={}, remote={}:{}, target={}:{}",
            spec.id,
            spec.remote_host,
            spec.remote_port,
            spec.target_host,
            spec.target_port
        );

        let powershell = resolve_powershell_exe();
        let mut cmd = Command::new(&powershell);
        cmd.args([
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            &tunnel_script.to_string_lossy(),
            "-TunnelKind",
            "Workstation",
            "-RemoteBindHost",
            &spec.remote_host,
            "-RemoteBindPort",
            &spec.remote_port.to_string(),
            "-TargetHost",
            &spec.target_host,
            "-TargetPort",
            &spec.target_port.to_string(),
        ])
        .env("AUTOFLUID_SSH_REACHABLE_HOST", &spec.remote_host)
        .env("AUTOFLUID_SSH_REACHABLE_PORT", spec.remote_port.to_string())
        .env(
            "AUTOFLUID_WORKSTATION_TUNNEL_TARGET_HOST",
            &spec.target_host,
        )
        .env(
            "AUTOFLUID_WORKSTATION_TUNNEL_TARGET_PORT",
            spec.target_port.to_string(),
        )
        .env(
            "AUTOFLUID_TUNNEL_PID_FILE",
            workstation_tunnel_pid_file(project_dir, spec.remote_port),
        )
        .current_dir(project_dir);
        cmd.arg("-OwnerMarkerPath")
            .arg(Self::worker_tunnel_owner_marker_for_path(&PathBuf::from(
                project_dir,
            )));

        #[cfg(target_os = "windows")]
        {
            use std::os::windows::process::CommandExt;
            use windows_sys::Win32::System::Threading::CREATE_NO_WINDOW;
            cmd.creation_flags(CREATE_NO_WINDOW);
        }

        match run_command_with_timeout(&mut cmd, Duration::from_secs(60)) {
            Ok(output) if output.status.success() => {
                log_buffer.push_info(format!(
                    "✅ 工作站 {} SSH 反向隧道已建立: {}:{} -> {}:{}",
                    spec.id, spec.remote_host, spec.remote_port, spec.target_host, spec.target_port
                ));
                true
            }
            Ok(output) => {
                let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
                let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
                let detail = if stderr.is_empty() { stdout } else { stderr };
                let message = if detail.is_empty() {
                    format!("PowerShell 退出状态: {}", output.status)
                } else {
                    format!("PowerShell 退出状态: {}, {}", output.status, detail)
                };
                log::error!("启动工作站 {} SSH 反向隧道失败: {}", spec.id, message);
                log_buffer.push_info(format!(
                    "⚠️ 工作站 {} SSH 隧道启动失败: {}",
                    spec.id, message
                ));
                false
            }
            Err(e) => {
                log::error!("启动工作站 {} SSH 反向隧道失败: {}", spec.id, e);
                log_buffer.push_info(format!("⚠️ 工作站 {} SSH 隧道启动失败: {}", spec.id, e));
                false
            }
        }
    }

    /// 终止 SSH 反向隧道进程。
    fn stop_tunnel(&mut self, log_buffer: &mut LogBuffer) -> bool {
        let workstation_ok =
            Self::stop_tunnel_process(&mut self.workstation_tunnel_process, log_buffer);
        let local_worker_ok =
            Self::stop_tunnel_process(&mut self.local_worker_tunnel_process, log_buffer);
        workstation_ok && local_worker_ok
    }

    fn stop_tunnel_process(proc_slot: &mut Option<Child>, log_buffer: &mut LogBuffer) -> bool {
        let result = Self::stop_child_process(proc_slot, "SSH 隧道");
        match result {
            StopResult::NoProcess => true,
            StopResult::AlreadyExited => {
                log_buffer.push_info("✅ SSH 隧道已终止".to_string());
                true
            }
            StopResult::Terminated => {
                log_buffer.push_info("✅ SSH 隧道已终止".to_string());
                true
            }
            StopResult::Error(e) => {
                log_buffer.push_info(format!("⚠️ 终止 SSH 隧道失败: {}", e));
                false
            }
        }
    }

    /// 通用进程终止辅助方法。
    ///
    /// 先检查进程是否已退出，若仍在运行则终止进程树并释放管理状态。
    fn stop_child_process(proc_slot: &mut Option<Child>, name: &str) -> StopResult {
        Self::stop_child_process_with(proc_slot, name, kill_process_tree, wait_for_pid_dead)
    }

    fn stop_child_process_with(
        proc_slot: &mut Option<Child>,
        name: &str,
        kill_tree: impl Fn(u32) -> bool,
        wait_dead: impl Fn(u32, Duration) -> bool,
    ) -> StopResult {
        let Some(ref mut proc) = proc_slot else {
            return StopResult::NoProcess;
        };
        let pid = proc.id();
        match proc.try_wait() {
            Ok(Some(status)) => {
                log::info!("{} 已自行退出: {}", name, status);
                *proc_slot = None;
                StopResult::AlreadyExited
            }
            Ok(None) => {
                log::info!("正在终止 {}...", name);
                if !kill_tree(pid) {
                    log::warn!("终止 {} 进程树失败: pid={}", name, pid);
                    *proc_slot = None;
                    return StopResult::Error(format!("进程树终止失败: pid={pid}"));
                }
                if wait_dead(pid, Duration::from_secs(2)) {
                    match proc.try_wait() {
                        Ok(Some(status)) => log::info!("{} 已终止: {}", name, status),
                        Ok(None) => log::info!("{} 进程树已终止: pid={}", name, pid),
                        Err(e) => log::warn!("检查 {} 退出状态失败: {}", name, e),
                    }
                    *proc_slot = None;
                    StopResult::Terminated
                } else {
                    log::warn!("{} 进程树终止后仍存活: pid={}", name, pid);
                    StopResult::Error(format!("进程树终止后仍存活: pid={pid}"))
                }
            }
            Err(e) => {
                log::warn!("检查 {} 状态失败: {}", name, e);
                *proc_slot = None;
                StopResult::Error(e.to_string())
            }
        }
    }

    fn pid_file_for(project_dir: &str, kind: WorkerPidKind) -> PathBuf {
        PathBuf::from(project_dir)
            .join("data")
            .join(kind.filename())
    }

    fn write_pid_file(project_dir: &str, kind: WorkerPidKind, pid: u32) -> std::io::Result<()> {
        let pid_file = Self::pid_file_for(project_dir, kind);
        if let Some(parent) = pid_file.parent() {
            std::fs::create_dir_all(parent)?;
        }
        std::fs::write(pid_file, pid.to_string())
    }

    fn read_pid_file_for(project_dir: &str, kind: WorkerPidKind) -> Option<u32> {
        std::fs::read_to_string(Self::pid_file_for(project_dir, kind))
            .ok()
            .and_then(|content| content.trim().parse::<u32>().ok())
            .filter(|pid| *pid > 0)
    }

    #[cfg(test)]
    fn worker_tunnel_owner_marker_for(project_dir: &std::path::Path) -> PathBuf {
        Self::worker_tunnel_owner_marker_for_path(project_dir)
    }

    fn worker_tunnel_owner_marker_for_path(project_dir: &std::path::Path) -> PathBuf {
        project_dir.join("data").join("worker_tunnel_owner.marker")
    }

    fn create_worker_tunnel_owner_marker_for(project_dir: &std::path::Path) -> std::io::Result<()> {
        let marker = Self::worker_tunnel_owner_marker_for_path(project_dir);
        if let Some(parent) = marker.parent() {
            std::fs::create_dir_all(parent)?;
        }
        std::fs::write(marker, std::process::id().to_string())
    }

    fn remove_worker_tunnel_owner_marker_for(project_dir: &std::path::Path) -> std::io::Result<()> {
        let marker = Self::worker_tunnel_owner_marker_for_path(project_dir);
        match std::fs::remove_file(marker) {
            Ok(()) => Ok(()),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(e) => Err(e),
        }
    }

    fn cleanup_pid_file_for_path(project_dir: &std::path::Path, kind: WorkerPidKind) -> bool {
        let pid_file = project_dir.join("data").join(kind.filename());
        Self::cleanup_pid_file(&pid_file, project_dir, kind)
    }

    fn cleanup_pid_file(
        pid_file: &std::path::Path,
        project_dir: &std::path::Path,
        kind: WorkerPidKind,
    ) -> bool {
        let Ok(raw_pid) = std::fs::read_to_string(pid_file) else {
            return true;
        };
        let pid = raw_pid.trim().parse::<u32>().ok();
        let mut success = true;
        if let Some(pid) = pid {
            if is_pid_alive(pid) {
                if !Self::worker_pid_is_owned(project_dir, kind, pid) {
                    log::warn!(
                        "跳过非 AutoFluid worker PID 文件清理: kind={}, pid={}, file={}",
                        kind.label(),
                        pid,
                        pid_file.display()
                    );
                    return false;
                }
                let killed = kill_process_tree(pid);
                success = killed && wait_for_pid_dead(pid, Duration::from_secs(2));
            }
        }
        if success {
            let _ = std::fs::remove_file(pid_file);
        }
        success
    }

    fn worker_pid_is_owned(project_dir: &std::path::Path, kind: WorkerPidKind, pid: u32) -> bool {
        let Some(command_line) = process_command_line(pid) else {
            return false;
        };
        let command_line = command_line.to_lowercase();
        let project = project_dir.to_string_lossy().to_lowercase();
        if !command_line.contains("autofluid") && !command_line.contains(project.as_str()) {
            return false;
        }

        match kind {
            WorkerPidKind::LocalWorker => {
                (command_line.contains("main.py") && command_line.contains("--worker"))
                    || command_line.contains("engine.local_worker")
            }
            WorkerPidKind::TunnelWorkstation => {
                command_line.contains("start_workstation_reverse_tunnel.ps1")
                    && (command_line.contains("workstation")
                        || !command_line.contains("localworker"))
            }
            WorkerPidKind::TunnelLocalWorker => {
                command_line.contains("start_workstation_reverse_tunnel.ps1")
                    && command_line.contains("localworker")
            }
        }
    }

    fn cleanup_workstation_tunnel_pid_files_for_path(project_dir: &std::path::Path) -> bool {
        let data_dir = project_dir.join("data");
        let mut pid_files = vec![data_dir.join(WorkerPidKind::TunnelWorkstation.filename())];
        if let Ok(entries) = std::fs::read_dir(&data_dir) {
            for entry in entries.flatten() {
                let path = entry.path();
                let Some(name) = path.file_name().and_then(|value| value.to_str()) else {
                    continue;
                };
                if name.starts_with("tunnel_workstation_") && name.ends_with(".pid") {
                    pid_files.push(path);
                }
            }
        }
        pid_files.sort();
        pid_files.dedup();
        pid_files.iter().all(|pid_file| {
            Self::cleanup_pid_file(pid_file, project_dir, WorkerPidKind::TunnelWorkstation)
        })
    }

    fn uninstall_tunnel_watchdogs_for_path(
        project_dir: &std::path::Path,
        log_buffer: &mut LogBuffer,
    ) {
        let tunnel_script = project_dir
            .join("scripts")
            .join("start_workstation_reverse_tunnel.ps1");
        if !tunnel_script.exists() {
            return;
        }

        if workstation_tunnel_owner_mode() == WorkstationTunnelOwner::LocalRelay {
            for spec in workstation_tunnel_specs_for_path(project_dir) {
                let mut cmd = watchdog_uninstall_command(&tunnel_script, "Workstation");
                cmd.env("AUTOFLUID_SSH_REACHABLE_HOST", &spec.remote_host)
                    .env("AUTOFLUID_SSH_REACHABLE_PORT", spec.remote_port.to_string());
                cmd.current_dir(project_dir);
                match run_command_with_timeout(&mut cmd, Duration::from_secs(10)) {
                    Ok(output) if output.status.success() => {}
                    Ok(output) => {
                        let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
                        let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
                        let detail = if stderr.is_empty() { stdout } else { stderr };
                        log::warn!(
                            "Workstation {} watchdog 卸载失败: status={}, detail={}",
                            spec.id,
                            output.status,
                            detail
                        );
                        log_buffer.push_info(format!("⚠️ 工作站 {} watchdog 卸载失败", spec.id));
                    }
                    Err(err) => {
                        log::warn!("Workstation {} watchdog 卸载失败: {}", spec.id, err);
                        log_buffer.push_info(format!("⚠️ 工作站 {} watchdog 卸载失败", spec.id));
                    }
                }
            }
        }
    }
}

fn workstation_tunnel_pid_file(project_dir: &str, remote_port: u16) -> PathBuf {
    PathBuf::from(project_dir)
        .join("data")
        .join(format!("tunnel_workstation_{remote_port}.pid"))
}

fn workstation_tunnel_specs_for_project(project_dir: &str) -> Vec<WorkstationTunnelSpec> {
    workstation_tunnel_specs_for_path(&PathBuf::from(project_dir))
}

fn workstation_tunnel_specs_for_path(project_dir: &std::path::Path) -> Vec<WorkstationTunnelSpec> {
    let mut config = std::fs::read_to_string(project_dir.join("autofluid_config.toml"))
        .ok()
        .and_then(|contents| toml::from_str::<SettingsConfig>(&contents).ok())
        .unwrap_or_default();
    config.apply_derived_defaults();
    let workstations = if config.workstations.is_empty() {
        vec![default_workstation_from_remote_config(&config)]
    } else {
        config.workstations
    };
    workstations
        .iter()
        .enumerate()
        .filter_map(|(idx, workstation)| {
            if workstation_uses_server_managed_connectivity(workstation, idx) {
                log::debug!(
                    "工作站 {} 使用服务器侧直连（{}），跳过前端反向隧道",
                    workstation.id,
                    workstation_connectivity_mode(workstation, idx)
                );
                return None;
            }
            workstation_tunnel_spec(workstation, idx)
        })
        .collect()
}

/// Connectivity modes where the daemon owns the route to the workstation
/// (for example violet reaches ocar through a userspace-Tailscale forwarder).
/// The frontend must not create or repair reverse tunnels for these hosts.
fn is_server_managed_connectivity_mode(mode: &str) -> bool {
    matches!(
        mode.trim().to_ascii_lowercase().as_str(),
        "tailscale" | "vpn"
    )
}

fn workstation_connectivity_mode(workstation: &WorkstationConfig, index: usize) -> String {
    let id = if workstation.id.trim().is_empty() {
        format!("WS-{}", index + 1)
    } else {
        workstation.id.trim().to_string()
    };
    let token = workstation_env_token(&id);
    first_non_empty(&[
        env_str(&format!("AUTOFLUID_{token}_SSH_CONNECTIVITY_MODE")).as_deref(),
        Some(workstation.connectivity_mode.as_str()),
        env_str("AUTOFLUID_SSH_CONNECTIVITY_MODE").as_deref(),
    ])
    .unwrap_or_default()
}

fn workstation_uses_server_managed_connectivity(
    workstation: &WorkstationConfig,
    index: usize,
) -> bool {
    is_server_managed_connectivity_mode(&workstation_connectivity_mode(workstation, index))
}

fn workstation_tunnel_spec(
    workstation: &WorkstationConfig,
    index: usize,
) -> Option<WorkstationTunnelSpec> {
    let id = if workstation.id.trim().is_empty() {
        format!("WS-{}", index + 1)
    } else {
        workstation.id.trim().to_string()
    };
    let token = workstation_env_token(&id);
    let remote_host = first_non_empty(&[
        Some(workstation.reachable_host.as_str()),
        env_str(&format!("AUTOFLUID_{token}_SSH_REACHABLE_HOST")).as_deref(),
        env_str("AUTOFLUID_SSH_REACHABLE_HOST").as_deref(),
        Some("127.0.0.1"),
    ])?;
    let remote_port = workstation
        .reachable_port
        .or_else(|| env_u16(&format!("AUTOFLUID_{token}_SSH_REACHABLE_PORT")))
        .or_else(|| {
            if index == 0 {
                env_u16("AUTOFLUID_SSH_REACHABLE_PORT")
            } else {
                None
            }
        })
        .unwrap_or_else(|| default_workstation_tunnel_port(index));
    Some(WorkstationTunnelSpec {
        id,
        remote_host,
        remote_port,
        target_host: workstation.host.clone(),
        target_port: workstation.port,
    })
}

fn default_workstation_from_remote_config(config: &SettingsConfig) -> WorkstationConfig {
    WorkstationConfig {
        id: "WS-A".to_string(),
        host: config.remote_config.host.clone(),
        port: config.remote_config.port,
        username: config.remote_config.username.clone(),
        working_dir: config.remote_config.working_dir.clone(),
        scripts_dir: config.remote_config.scripts_dir.clone(),
        ref_files_dir: config.remote_config.ref_files_dir.clone(),
        scdoc_dir: config.remote_config.scdoc_dir.clone(),
        msh_dir: config.remote_config.msh_dir.clone(),
        result_dir: config.remote_config.result_dir.clone(),
        animation_dir: config.remote_config.animation_dir.clone(),
        flag_dir: config.remote_config.flag_dir.clone(),
        conda_env: config.remote_config.conda_env.clone(),
        conda_exe: config.remote_config.conda_exe.clone(),
        fluent_path: config.remote_config.fluent_path.clone(),
        mpi_bin_dir: config.remote_config.mpi_bin_dir.clone(),
        ..Default::default()
    }
}

fn default_workstation_tunnel_port(index: usize) -> u16 {
    if index == 0 {
        2222
    } else {
        // 2223 is reserved for the local-worker SSH tunnel; workstation tunnels continue at 2224.
        2224u16.saturating_add(index.saturating_sub(1) as u16)
    }
}

fn run_workstation_tunnel_command_with_progress(
    command: &mut Command,
    timeout: Duration,
    log_buffer: &mut LogBuffer,
) -> Result<Output, String> {
    command.stdout(Stdio::piped()).stderr(Stdio::piped());
    let mut child = command
        .spawn()
        .map_err(|error| format!("启动命令失败: {error}"))?;
    let stdout = child
        .stdout
        .take()
        .ok_or_else(|| "无法捕获 workstation tunnel stdout".to_string())?;
    let stderr = child
        .stderr
        .take()
        .ok_or_else(|| "无法捕获 workstation tunnel stderr".to_string())?;

    let stdout_handle = thread::spawn(move || {
        let mut reader = stdout;
        let mut bytes = Vec::new();
        reader
            .read_to_end(&mut bytes)
            .map(|_| bytes)
            .map_err(|error| format!("读取 stdout 失败: {error}"))
    });
    let (stderr_line_sender, stderr_line_receiver) = mpsc::channel();
    let stderr_handle = thread::spawn(move || {
        let mut reader = BufReader::new(stderr);
        let mut bytes = Vec::new();
        loop {
            let mut line = Vec::new();
            match reader.read_until(b'\n', &mut line) {
                Ok(0) => break,
                Ok(_) => {
                    bytes.extend_from_slice(&line);
                    let text = String::from_utf8_lossy(&line)
                        .trim_end_matches(['\r', '\n'])
                        .to_string();
                    if !text.is_empty() {
                        let _ = stderr_line_sender.send(text);
                    }
                }
                Err(error) => return Err(format!("读取 stderr 失败: {error}")),
            }
        }
        Ok(bytes)
    });

    let deadline = Instant::now() + timeout;
    loop {
        drain_workstation_tunnel_progress(&stderr_line_receiver, log_buffer);
        match child.try_wait() {
            Ok(Some(status)) => {
                drain_workstation_tunnel_progress(&stderr_line_receiver, log_buffer);
                let stdout = join_output_reader(stdout_handle, "stdout")?;
                let stderr = join_output_reader(stderr_handle, "stderr")?;
                drain_workstation_tunnel_progress(&stderr_line_receiver, log_buffer);
                return Ok(Output {
                    status,
                    stdout,
                    stderr,
                });
            }
            Ok(None) if Instant::now() >= deadline => {
                let _ = child.kill();
                let _ = child.wait();
                let _ = join_output_reader(stdout_handle, "stdout");
                let _ = join_output_reader(stderr_handle, "stderr");
                return Err(format!("命令执行超时 ({}s)", timeout.as_secs()));
            }
            Ok(None) => thread::sleep(Duration::from_millis(100)),
            Err(error) => {
                let _ = child.kill();
                let _ = child.wait();
                let _ = join_output_reader(stdout_handle, "stdout");
                let _ = join_output_reader(stderr_handle, "stderr");
                return Err(format!("检查命令状态失败: {error}"));
            }
        }
    }
}

fn drain_workstation_tunnel_progress(
    receiver: &mpsc::Receiver<String>,
    log_buffer: &mut LogBuffer,
) {
    while let Ok(line) = receiver.try_recv() {
        if let Some(message) = workstation_tunnel_progress_message(&line) {
            log_buffer.push_info(message);
        }
    }
}

fn join_output_reader(
    handle: thread::JoinHandle<Result<Vec<u8>, String>>,
    label: &str,
) -> Result<Vec<u8>, String> {
    handle
        .join()
        .map_err(|_| format!("读取 {label} 线程异常结束"))?
}

fn workstation_tunnel_progress_message(line: &str) -> Option<String> {
    let payload: serde_json::Value = serde_json::from_str(line).ok()?;
    let stage = payload.get("stage")?.as_str()?;
    let id = payload
        .get("id")
        .and_then(|value| value.as_str())
        .unwrap_or("?");
    let endpoint = payload
        .get("remote_endpoint")
        .and_then(|value| value.as_str())
        .unwrap_or("");
    let status = payload
        .get("status")
        .and_then(|value| value.as_str())
        .unwrap_or("");
    let detail = payload
        .get("detail")
        .and_then(|value| value.as_str())
        .unwrap_or("");
    let ok = payload.get("ok").and_then(|value| value.as_bool());
    let endpoint_text = if endpoint.is_empty() {
        String::new()
    } else {
        format!(" ({endpoint})")
    };
    let detail_text = if detail.is_empty() {
        String::new()
    } else {
        format!(": {}", truncate_detail(detail, 240))
    };
    let message = match stage {
        "status_start" => format!("⏳ 工作站 {id}{endpoint_text}: 检查 SSH 隧道状态"),
        "status_done" => match ok {
            Some(true) => format!("✅ 工作站 {id}{endpoint_text}: SSH 隧道已就绪"),
            _ => format!("⏳ 工作站 {id}{endpoint_text}: SSH 隧道状态 {status}{detail_text}"),
        },
        "ensure_skipped" => {
            format!("✅ 工作站 {id}{endpoint_text}: SSH 隧道已就绪，跳过修复")
        }
        "repair_start" => format!("🔧 工作站 {id}{endpoint_text}: 开始修复 SSH 隧道"),
        "repair_done" => match ok {
            Some(true) => format!("✅ 工作站 {id}{endpoint_text}: SSH 隧道修复命令完成"),
            _ => format!("⚠️ 工作站 {id}{endpoint_text}: SSH 隧道修复失败 {status}{detail_text}"),
        },
        "final_status_start" => format!("⏳ 工作站 {id}{endpoint_text}: 复查 SSH 隧道状态"),
        "final_status_done" => match ok {
            Some(true) => format!("✅ 工作站 {id}{endpoint_text}: SSH 隧道复查通过"),
            _ => {
                format!("⚠️ 工作站 {id}{endpoint_text}: SSH 隧道复查仍未就绪 {status}{detail_text}")
            }
        },
        _ => format!("⏳ 工作站 {id}{endpoint_text}: {stage} {status}{detail_text}"),
    };
    Some(message)
}

fn workstation_tunnel_results_all_ok(stdout: &str) -> Result<(), String> {
    let payload: serde_json::Value = serde_json::from_str(stdout.trim())
        .map_err(|error| format!("无法解析工作站隧道结果 JSON: {error}; stdout={stdout}"))?;
    let Some(results) = payload.get("results").and_then(|value| value.as_array()) else {
        return Err(format!("工作站隧道结果缺少 results: {stdout}"));
    };
    if results.is_empty() {
        return Err("工作站隧道结果 results 为空".to_string());
    }

    let not_ready: Vec<String> = results
        .iter()
        .filter(|item| item.get("ok").and_then(|value| value.as_bool()) != Some(true))
        .map(|item| {
            let id = item
                .get("id")
                .and_then(|value| value.as_str())
                .unwrap_or("?");
            let status = item
                .get("status")
                .and_then(|value| value.as_str())
                .unwrap_or("unknown");
            let detail = item
                .get("detail")
                .and_then(|value| value.as_str())
                .unwrap_or("");
            if detail.is_empty() {
                format!("{id}:{status}")
            } else {
                format!("{id}:{status}:{detail}")
            }
        })
        .collect();
    if not_ready.is_empty() {
        Ok(())
    } else {
        Err(format!("未成功工作站: {}", not_ready.join(", ")))
    }
}

fn workstation_tunnel_ensure_needs_readiness_wait(stdout: &str) -> bool {
    let Ok(payload) = serde_json::from_str::<serde_json::Value>(stdout.trim()) else {
        return false;
    };
    let Some(results) = payload.get("results").and_then(|value| value.as_array()) else {
        return false;
    };
    let mut saw_pending_repair = false;
    for result in results {
        if result.get("ok").and_then(|value| value.as_bool()) == Some(true) {
            continue;
        }
        let ensure_action = result
            .get("ensure_action")
            .and_then(|value| value.as_str())
            .unwrap_or("");
        let repair_ok = result
            .get("repair_result")
            .and_then(|value| value.get("ok"))
            .and_then(|value| value.as_bool())
            == Some(true);
        if ensure_action == "repair_not_ready" && repair_ok {
            saw_pending_repair = true;
            continue;
        }
        return false;
    }
    saw_pending_repair
}

fn truncate_detail(value: &str, max_chars: usize) -> String {
    let mut chars = value.chars();
    let truncated: String = chars.by_ref().take(max_chars).collect();
    if chars.next().is_some() {
        format!("{truncated}...")
    } else {
        truncated
    }
}

fn env_str(name: &str) -> Option<String> {
    std::env::var(name)
        .ok()
        .filter(|value| !value.trim().is_empty())
}

fn env_u16(name: &str) -> Option<u16> {
    env_str(name).and_then(|value| value.parse::<u16>().ok())
}

fn first_non_empty(values: &[Option<&str>]) -> Option<String> {
    values
        .iter()
        .flatten()
        .map(|value| value.trim())
        .find(|value| !value.is_empty())
        .map(ToString::to_string)
}

fn sync_server_workstation_reachable_env(project_dir: &str) -> Result<(), String> {
    if !is_server_mode() {
        return Ok(());
    }

    let updates = workstation_server_env_updates_for_path(&PathBuf::from(project_dir));
    if updates.is_empty() {
        return Ok(());
    }

    let payload = format_env_update_payload(&updates);
    let remote_command = server_reachable_env_merge_command(project_dir);
    run_server_env_sync_command(
        &server_ssh_exe(),
        &server_ssh_target(),
        &remote_command,
        &payload,
    )
}

fn workstation_server_env_updates_for_path(project_dir: &std::path::Path) -> Vec<(String, String)> {
    let mut updates: Vec<(String, String)> = workstation_tunnel_specs_for_path(project_dir)
        .into_iter()
        .flat_map(|spec| {
            let token = workstation_env_token(&spec.id);
            [
                (
                    format!("AUTOFLUID_{token}_SSH_REACHABLE_HOST"),
                    spec.remote_host,
                ),
                (
                    format!("AUTOFLUID_{token}_SSH_REACHABLE_PORT"),
                    spec.remote_port.to_string(),
                ),
                (
                    format!("AUTOFLUID_{token}_SSH_CONNECTIVITY_MODE"),
                    "reverse_tunnel".to_string(),
                ),
            ]
        })
        .collect();
    updates.extend(blank_workstation_password_env_updates_for_path(project_dir));
    updates
}

fn blank_workstation_password_env_updates_for_path(
    project_dir: &std::path::Path,
) -> Vec<(String, String)> {
    let mut updates = blank_workstation_password_env_updates_from_dotenv(project_dir);
    let mut config = std::fs::read_to_string(project_dir.join("autofluid_config.toml"))
        .ok()
        .and_then(|contents| toml::from_str::<SettingsConfig>(&contents).ok())
        .unwrap_or_default();
    config.apply_derived_defaults();
    for workstation in config.workstations {
        if !workstation.auth_method.eq_ignore_ascii_case("none") {
            continue;
        }
        let token = workstation_env_token(&workstation.id);
        let key = format!("AUTOFLUID_{token}_SSH_PASSWORD");
        if !updates.iter().any(|(existing, _)| existing == &key) {
            updates.push((key, String::new()));
        }
    }
    updates
}

fn blank_workstation_password_env_updates_from_dotenv(
    project_dir: &std::path::Path,
) -> Vec<(String, String)> {
    let Ok(contents) = std::fs::read_to_string(project_dir.join(".env")) else {
        return Vec::new();
    };
    contents
        .lines()
        .filter_map(|line| {
            let trimmed = line.trim_start();
            if trimmed.is_empty() || trimmed.starts_with('#') {
                return None;
            }
            let (key, value) = trimmed.split_once('=')?;
            let key = key.trim();
            if key.starts_with("AUTOFLUID_WS_")
                && key.ends_with("_SSH_PASSWORD")
                && value.trim().is_empty()
            {
                Some((key.to_string(), String::new()))
            } else {
                None
            }
        })
        .collect()
}

fn format_env_update_payload(updates: &[(String, String)]) -> Vec<u8> {
    let mut payload = String::new();
    for (key, value) in updates {
        payload.push_str(key);
        payload.push('=');
        payload.push_str(value);
        payload.push('\n');
    }
    payload.into_bytes()
}

fn server_reachable_env_merge_command(project_dir: &str) -> String {
    let remote_project_dir = server_project_dir_for_path(project_dir);
    let script = r##"
import os
import sys

updates = {}
for raw_line in sys.stdin.read().splitlines():
    if not raw_line or "=" not in raw_line:
        continue
    key, value = raw_line.split("=", 1)
    key = key.strip()
    if key:
        updates[key] = value

path = ".env"
try:
    with open(path, "r", encoding="utf-8") as handle:
        lines = handle.read().splitlines()
except FileNotFoundError:
    lines = []

seen = set()
merged = []
for line in lines:
    stripped = line.lstrip()
    if not stripped or stripped.startswith("#") or "=" not in line:
        merged.append(line)
        continue
    key = line.split("=", 1)[0].strip()
    if key in updates:
        merged.append(f"{key}={updates[key]}")
        seen.add(key)
    else:
        merged.append(line)

for key, value in updates.items():
    if key not in seen:
        merged.append(f"{key}={value}")

tmp = f"{path}.tmp"
with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
    handle.write("\n".join(merged))
    handle.write("\n")
os.replace(tmp, path)
"##;
    format!(
        "cd {} && python3 -c {}",
        shell_single_quote(&remote_project_dir),
        shell_single_quote(script)
    )
}

fn run_server_env_sync_command(
    ssh_exe: &str,
    target: &str,
    remote_command: &str,
    payload: &[u8],
) -> Result<(), String> {
    // This function deliberately uses blocking retries. Keep it on the worker
    // startup OS thread and do not move it directly into a Tokio task.
    let mut errors = Vec::new();
    for attempt in 1..=SERVER_ENV_SYNC_MAX_ATTEMPTS {
        match run_server_env_sync_command_once(ssh_exe, target, remote_command, payload) {
            Ok(()) => return Ok(()),
            Err(error) => {
                errors.push(format!("第 {attempt} 次: {error}"));
                if attempt < SERVER_ENV_SYNC_MAX_ATTEMPTS {
                    std::thread::sleep(SERVER_ENV_SYNC_RETRY_DELAY);
                }
            }
        }
    }

    Err(format!(
        "服务器 .env 同步命令尝试 {} 次后仍失败: {}",
        SERVER_ENV_SYNC_MAX_ATTEMPTS,
        errors.join("; ")
    ))
}

fn run_server_env_sync_command_once(
    ssh_exe: &str,
    target: &str,
    remote_command: &str,
    payload: &[u8],
) -> Result<(), String> {
    let mut command = Command::new(ssh_exe);
    command
        .args([
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            target,
            remote_command,
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    let mut child = command
        .spawn()
        .map_err(|e| format!("启动服务器 .env 同步命令失败: {e}"))?;

    if let Some(mut stdin) = child.stdin.take() {
        if let Err(e) = stdin.write_all(payload) {
            let _ = child.kill();
            let _ = child.wait_with_output();
            return Err(format!("写入服务器 .env 同步数据失败: {e}"));
        }
    }

    match child.wait_with_output() {
        Ok(output) if output.status.success() => Ok(()),
        Ok(output) => {
            let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
            let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
            let detail = if stderr.is_empty() { stdout } else { stderr };
            if detail.is_empty() {
                Err(format!("服务器 .env 同步命令退出状态: {}", output.status))
            } else {
                Err(format!(
                    "服务器 .env 同步命令退出状态: {}, {}",
                    output.status, detail
                ))
            }
        }
        Err(e) => Err(format!("读取服务器 .env 同步命令输出失败: {e}")),
    }
}

fn is_server_mode() -> bool {
    std::env::var("AUTOFLUID_SERVER_MODE")
        .map(|mode| mode.eq_ignore_ascii_case("server"))
        .unwrap_or(false)
}

/// Whether the legacy server → local-worker reverse SSH tunnel is required.
///
/// In the current split topology the LocalWorker dials the daemon IPC endpoint
/// itself, so the frontend must not depend on a reverse tunnel. Only an
/// explicit `AUTOFLUID_WORKER_CONNECTIVITY_MODE=reverse_tunnel` re-enables the
/// legacy path.
fn local_worker_tunnel_required() -> bool {
    env_str("AUTOFLUID_WORKER_CONNECTIVITY_MODE")
        .map(|mode| mode.trim().eq_ignore_ascii_case("reverse_tunnel"))
        .unwrap_or(false)
}

fn workstation_tunnel_owner_mode() -> WorkstationTunnelOwner {
    match std::env::var("AUTOFLUID_WORKSTATION_TUNNEL_OWNER")
        .unwrap_or_else(|_| "workstation".to_string())
        .trim()
        .to_ascii_lowercase()
        .as_str()
    {
        "local_relay" | "local-relay" | "local" => WorkstationTunnelOwner::LocalRelay,
        _ => WorkstationTunnelOwner::Workstation,
    }
}

fn server_ssh_exe() -> String {
    env_str("AUTOFLUID_SSH_EXE").unwrap_or_else(|| "ssh".to_string())
}

fn server_ssh_target() -> String {
    first_non_empty(&[
        env_str("AUTOFLUID_SERVER_DAEMON_SSH_TARGET").as_deref(),
        env_str("AUTOFLUID_SERVER_TUNNEL_HOST").as_deref(),
        env_str("AUTOFLUID_SERVER_HOST").as_deref(),
        env_str("AUTOFLUID_IPC_HOST").as_deref(),
        Some("ocar"),
    ])
    .unwrap_or_else(|| "ocar".to_string())
}

fn server_project_dir_for_path(project_dir: &str) -> String {
    env_str("AUTOFLUID_SERVER_DAEMON_PROJECT_DIR")
        .or_else(|| env_str("AUTOFLUID_SERVER_PROJECT_DIR"))
        .or_else(|| {
            std::fs::read_to_string(PathBuf::from(project_dir).join("autofluid_config.toml"))
                .ok()
                .and_then(|contents| toml::from_str::<SettingsConfig>(&contents).ok())
                .map(|config| config.server.project_dir)
                .filter(|path| !path.trim().is_empty())
        })
        .unwrap_or_else(|| SERVER_DAEMON_DEFAULT_PROJECT_DIR.to_string())
}

fn shell_single_quote(value: &str) -> String {
    format!("'{}'", value.replace('\'', "'\"'\"'"))
}

fn watchdog_uninstall_command(tunnel_script: &std::path::Path, tunnel_kind: &str) -> Command {
    #[cfg(target_os = "windows")]
    let mut cmd = {
        let powershell = resolve_powershell_exe();
        let mut cmd = Command::new(&powershell);
        cmd.args([
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            &tunnel_script.to_string_lossy(),
        ]);
        cmd
    };

    #[cfg(not(target_os = "windows"))]
    let mut cmd = Command::new(tunnel_script);

    cmd.args(["-TunnelKind", tunnel_kind, "-UninstallWatchdog"]);

    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        use windows_sys::Win32::System::Threading::CREATE_NO_WINDOW;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    cmd
}

fn resolve_python_exe(project_dir: &str) -> String {
    let venv_dir = PathBuf::from(project_dir).join(".venv");
    for project_python in [
        venv_dir.join("Scripts").join("python.exe"),
        venv_dir.join("bin").join("python"),
    ] {
        if project_python.exists() {
            return project_python.to_string_lossy().to_string();
        }
    }
    std::env::var("PYTHON").unwrap_or_else(|_| "python".to_string())
}

pub fn prepare_remote_workers(
    ipc: &mut IpcClient,
    rt: &tokio::runtime::Runtime,
    log_buffer: &mut LogBuffer,
) -> bool {
    if !ipc.is_connected() {
        log_buffer.push_info("❌ 未连接到后台引擎，无法准备 daemon 端 Worker".to_string());
        return false;
    }
    log_buffer.push_info("🔧 正在请求 daemon 验证工作站 SSH 连通性...".to_string());
    match rt.block_on(ipc.worker_start()) {
        Ok(resp) if resp.is_ok() => {
            log_buffer.push_info(format!("✅ {}", resp.message));
            log_worker_ssh_checks(&resp.data, log_buffer);
            true
        }
        Ok(resp) => {
            log_buffer.push_info(format!("❌ {}", resp.message));
            log_worker_ssh_checks(&resp.data, log_buffer);
            false
        }
        Err(e) => {
            log_buffer.push_info(format!("❌ 通信失败: {}", e));
            false
        }
    }
}

fn log_worker_ssh_checks(data: &serde_json::Value, log_buffer: &mut LogBuffer) {
    let Some(checks) = data.get("ssh_checks").and_then(|value| value.as_object()) else {
        return;
    };
    let targets = data
        .get("workstation_ssh_targets")
        .and_then(|value| value.as_object());
    for (workstation_id, status) in checks {
        let status_text = status.as_str().unwrap_or("unknown");
        let target_text = targets
            .and_then(|items| items.get(workstation_id))
            .and_then(format_worker_ssh_target)
            .map(|target| format!(" ({target})"))
            .unwrap_or_default();
        if status_text == "ok" {
            log_buffer.push_info(format!("✅ 工作站 {workstation_id}: SSH ok{target_text}"));
        } else {
            log_buffer.push_info(format!(
                "❌ 工作站 {workstation_id}: SSH {status_text}{target_text}"
            ));
        }
    }
}

fn format_worker_ssh_target(value: &serde_json::Value) -> Option<String> {
    let obj = value.as_object()?;
    let host = obj.get("host").and_then(|v| v.as_str()).unwrap_or("");
    let port = obj.get("port").and_then(|v| v.as_i64()).unwrap_or(22);
    let mode = obj
        .get("connectivity_mode")
        .and_then(|v| v.as_str())
        .unwrap_or("direct");
    if host.is_empty() {
        return Some(format!("target=:{} mode={}", port, mode));
    }
    Some(format!("target={host}:{port} mode={mode}"))
}

fn env_or_default(name: &str, default: &str) -> String {
    std::env::var(name)
        .ok()
        .filter(|value| !value.trim().is_empty())
        .unwrap_or_else(|| default.to_string())
}

impl Drop for WorkerManager {
    fn drop(&mut self) {
        // 随 TUI 启动的 LocalWorker/隧道需要跨客户端重连继续运行；显式 worker stop 会清理。
        if self.worker_started_detached {
            return;
        }
        let _ = Self::stop_child_process(&mut self.worker_process, "本地 Worker");
        if workstation_tunnel_owner_mode() == WorkstationTunnelOwner::LocalRelay {
            let _ =
                Self::stop_child_process(&mut self.workstation_tunnel_process, "工作站 SSH 隧道");
        }
        let _ = Self::stop_child_process(&mut self.local_worker_tunnel_process, "本机 SSH 隧道");
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn is_process_running_returns_false_for_none() {
        let mut proc: Option<Child> = None;
        assert!(!WorkerManager::is_process_running(&mut proc));
    }

    #[test]
    fn is_process_running_returns_true_for_running_process() {
        // Spawn a long-running process
        #[cfg(target_os = "windows")]
        let child = Command::new("cmd")
            .args(["/C", "timeout /t 30 /nobreak >nul"])
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("spawn test process");

        #[cfg(not(target_os = "windows"))]
        let mut child = Command::new("sleep")
            .arg("30")
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("spawn test process");

        let mut proc: Option<Child> = Some(child);
        assert!(WorkerManager::is_process_running(&mut proc));

        // Cleanup
        if let Some(ref mut p) = proc {
            let _ = p.kill();
            let _ = p.wait();
        }
    }

    #[test]
    fn is_process_running_returns_false_for_exited_process() {
        // Spawn a process that exits immediately
        #[cfg(target_os = "windows")]
        let child = Command::new("cmd")
            .args(["/C", "echo done"])
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("spawn test process");

        #[cfg(not(target_os = "windows"))]
        let child = Command::new("true")
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("spawn test process");

        let mut proc: Option<Child> = Some(child);
        // Wait for the process to exit; CI/loaded machines can take longer than 100ms.
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
        while WorkerManager::is_process_running(&mut proc) && std::time::Instant::now() < deadline {
            std::thread::sleep(std::time::Duration::from_millis(50));
        }
        assert!(!WorkerManager::is_process_running(&mut proc));
    }

    #[test]
    fn worker_manager_initial_state_has_no_processes() {
        let mut wm = WorkerManager::new();
        assert!(!wm.is_worker_running());
    }

    #[test]
    fn worker_pid_file_path_uses_project_data_dir() {
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-pid-path-{}",
            crate::generate_request_id()
        ));

        assert_eq!(
            WorkerManager::pid_file_for(
                project_dir.to_str().expect("utf8 temp path"),
                WorkerPidKind::LocalWorker
            ),
            project_dir.join("data").join("local_worker.pid")
        );
        assert_eq!(
            WorkerManager::pid_file_for(
                project_dir.to_str().expect("utf8 temp path"),
                WorkerPidKind::TunnelWorkstation
            ),
            project_dir.join("data").join("tunnel_workstation.pid")
        );
        assert_eq!(
            WorkerManager::pid_file_for(
                project_dir.to_str().expect("utf8 temp path"),
                WorkerPidKind::TunnelLocalWorker
            ),
            project_dir.join("data").join("tunnel_localworker.pid")
        );
    }

    #[test]
    fn cleanup_pid_file_removes_stale_pid_file_without_process_handle() {
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-stale-pid-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(project_dir.join("data")).expect("create data dir");
        let pid_file = project_dir.join("data").join("local_worker.pid");
        std::fs::write(&pid_file, "999999").expect("write pid");

        let result =
            WorkerManager::cleanup_pid_file_for_path(&project_dir, WorkerPidKind::LocalWorker);

        assert!(result);
        assert!(!pid_file.exists());
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn cleanup_pid_file_skips_live_process_without_owner_evidence() {
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-foreign-pid-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(project_dir.join("data")).expect("create data dir");
        let pid_file = project_dir.join("data").join("tunnel_localworker.pid");

        #[cfg(target_os = "windows")]
        let mut child = Command::new("cmd")
            .args(["/C", "ping -n 30 127.0.0.1 >nul"])
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("spawn live pid process");

        #[cfg(not(target_os = "windows"))]
        let mut child = Command::new("sleep")
            .arg("30")
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("spawn live pid process");

        std::fs::write(&pid_file, child.id().to_string()).expect("write pid");

        let result = WorkerManager::cleanup_pid_file_for_path(
            &project_dir,
            WorkerPidKind::TunnelLocalWorker,
        );

        assert!(!result);
        assert!(pid_file.exists());
        assert!(
            crate::utils::is_pid_alive(child.id()),
            "cleanup must not kill a live PID without AutoFluid ownership evidence"
        );
        let _ = child.kill();
        let exited = wait_for_pid_dead(child.id(), Duration::from_secs(2));
        if !exited {
            let _ = child.kill();
            let _ = child.wait();
        }
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn stop_workers_for_project_preserves_server_ipc_tunnel_pid_file() {
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-server-ipc-pid-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(project_dir.join("data")).expect("create data dir");
        let pid_file = project_dir.join("data").join("server_ipc_tunnel.pid");
        std::fs::write(&pid_file, "999999").expect("write pid");

        let mut log_buffer = LogBuffer::new();
        let mut worker = WorkerManager::new();
        let result = worker.stop_workers_for_project(
            Some(project_dir.to_str().expect("utf8 temp path")),
            &mut log_buffer,
        );

        assert!(result);
        assert!(pid_file.exists());
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn stop_workers_for_project_does_not_uninstall_frontend_owned_watchdogs() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-watchdog-cleanup-{}",
            crate::generate_request_id()
        ));
        let scripts_dir = project_dir.join("scripts");
        std::fs::create_dir_all(&scripts_dir).expect("create scripts dir");
        let marker = project_dir.join("watchdog_calls.txt");

        #[cfg(target_os = "windows")]
        let fake_powershell = {
            let script_path = project_dir.join("fake-powershell.cmd");
            let script_body = format!(
                "@echo off\r\necho %*>> \"{}\"\r\nexit /b 0\r\n",
                marker.display()
            );
            std::fs::write(&script_path, script_body).expect("write fake powershell");
            script_path
        };

        #[cfg(target_os = "windows")]
        std::env::set_var("AUTOFLUID_POWERSHELL_EXE", &fake_powershell);

        #[cfg(not(target_os = "windows"))]
        let fake_powershell = {
            let script_path = project_dir.join("fake-powershell.sh");
            let script_body = format!(
                "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"{}\"\n",
                marker.display()
            );
            std::fs::write(&script_path, script_body).expect("write fake powershell");
            use std::os::unix::fs::PermissionsExt;
            let mut perms = std::fs::metadata(&script_path)
                .expect("metadata")
                .permissions();
            perms.set_mode(0o755);
            std::fs::set_permissions(&script_path, perms).expect("chmod fake powershell");
            script_path
        };

        #[cfg(not(target_os = "windows"))]
        std::env::set_var("AUTOFLUID_POWERSHELL_EXE", &fake_powershell);

        let script_path = scripts_dir.join("start_workstation_reverse_tunnel.ps1");
        std::fs::write(&script_path, "").expect("write fake tunnel script");

        #[cfg(not(target_os = "windows"))]
        {
            use std::os::unix::fs::PermissionsExt;
            let mut perms = std::fs::metadata(&script_path)
                .expect("metadata")
                .permissions();
            perms.set_mode(0o755);
            std::fs::set_permissions(&script_path, perms).expect("chmod fake script");
        }

        let mut log_buffer = LogBuffer::new();
        let mut worker = WorkerManager::new();
        let result = worker.stop_workers_for_project(
            Some(project_dir.to_str().expect("utf8 temp path")),
            &mut log_buffer,
        );

        assert!(result);
        assert!(
            !marker.exists(),
            "worker stop must not manage watchdogs for direct-connected LocalWorkers"
        );
        std::env::remove_var("AUTOFLUID_POWERSHELL_EXE");
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn workstation_tunnel_specs_use_three_workstation_defaults() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-specs-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(&project_dir).expect("create project dir");
        std::fs::write(
            project_dir.join("autofluid_config.toml"),
            three_workstation_toml(),
        )
        .expect("write config");
        std::env::remove_var("AUTOFLUID_SSH_REACHABLE_HOST");
        std::env::remove_var("AUTOFLUID_SSH_REACHABLE_PORT");
        std::env::remove_var("AUTOFLUID_WS_A_SSH_REACHABLE_PORT");
        std::env::remove_var("AUTOFLUID_WS_B_SSH_REACHABLE_PORT");
        std::env::remove_var("AUTOFLUID_WS_C_SSH_REACHABLE_PORT");

        let specs = workstation_tunnel_specs_for_path(&project_dir);

        assert_eq!(
            specs,
            vec![
                WorkstationTunnelSpec {
                    id: "WS-A".to_string(),
                    remote_host: "127.0.0.1".to_string(),
                    remote_port: 2222,
                    target_host: "172.17.135.240".to_string(),
                    target_port: 22,
                },
                WorkstationTunnelSpec {
                    id: "WS-B".to_string(),
                    remote_host: "127.0.0.1".to_string(),
                    remote_port: 2224,
                    target_host: "172.17.135.89".to_string(),
                    target_port: 22,
                },
                WorkstationTunnelSpec {
                    id: "WS-C".to_string(),
                    remote_host: "127.0.0.1".to_string(),
                    remote_port: 2225,
                    target_host: "172.17.135.115".to_string(),
                    target_port: 22,
                },
            ]
        );
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn workstation_tunnel_specs_use_four_workstation_defaults() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-four-specs-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(&project_dir).expect("create project dir");
        std::fs::write(
            project_dir.join("autofluid_config.toml"),
            four_workstation_toml(),
        )
        .expect("write config");
        std::env::remove_var("AUTOFLUID_SSH_REACHABLE_HOST");
        std::env::remove_var("AUTOFLUID_SSH_REACHABLE_PORT");
        std::env::remove_var("AUTOFLUID_WS_A_SSH_REACHABLE_PORT");
        std::env::remove_var("AUTOFLUID_WS_B_SSH_REACHABLE_PORT");
        std::env::remove_var("AUTOFLUID_WS_C_SSH_REACHABLE_PORT");
        std::env::remove_var("AUTOFLUID_WS_D_SSH_REACHABLE_PORT");

        let specs = workstation_tunnel_specs_for_path(&project_dir);

        assert_eq!(specs.len(), 4);
        assert_eq!(specs[3].id, "WS-D");
        assert_eq!(specs[3].remote_host, "127.0.0.1");
        assert_eq!(specs[3].remote_port, 2226);
        assert_eq!(specs[3].target_host, "172.17.135.200");
        assert_eq!(specs[3].target_port, 22);
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn server_reachable_env_updates_include_ws_d_tunnel_metadata() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-env-updates-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(&project_dir).expect("create project dir");
        std::fs::write(
            project_dir.join("autofluid_config.toml"),
            four_workstation_toml(),
        )
        .expect("write config");
        std::fs::write(
            project_dir.join(".env"),
            "AUTOFLUID_WS_A_SSH_PASSWORD=secret-a\nAUTOFLUID_WS_D_SSH_PASSWORD=\n",
        )
        .expect("write env");
        std::env::remove_var("AUTOFLUID_SSH_REACHABLE_HOST");
        std::env::remove_var("AUTOFLUID_SSH_REACHABLE_PORT");
        std::env::remove_var("AUTOFLUID_WS_D_SSH_REACHABLE_HOST");
        std::env::remove_var("AUTOFLUID_WS_D_SSH_REACHABLE_PORT");
        std::env::remove_var("AUTOFLUID_WS_D_SSH_CONNECTIVITY_MODE");

        let payload =
            format_env_update_payload(&workstation_server_env_updates_for_path(&project_dir));
        let payload = String::from_utf8(payload).expect("utf8 payload");

        assert!(payload.contains("AUTOFLUID_WS_D_SSH_REACHABLE_HOST=127.0.0.1\n"));
        assert!(payload.contains("AUTOFLUID_WS_D_SSH_REACHABLE_PORT=2226\n"));
        assert!(payload.contains("AUTOFLUID_WS_D_SSH_CONNECTIVITY_MODE=reverse_tunnel\n"));
        assert!(payload.contains("AUTOFLUID_WS_D_SSH_PASSWORD=\n"));
        assert!(!payload.contains("secret-a"));
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn server_env_sync_retries_transient_ssh_failure() {
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-server-env-sync-retry-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(&project_dir).expect("create project dir");
        let marker = project_dir.join("ssh-sync-calls.txt");
        let fake_ssh = fake_server_env_sync_exe(&project_dir, "fake_ssh_sync_retry", &marker, 1);

        let result = run_server_env_sync_command(
            fake_ssh.to_str().expect("utf8 exe"),
            "ocar",
            "true",
            b"x=1\n",
        );

        assert!(result.is_ok(), "expected retry to recover: {result:?}");
        let calls = wait_for_marker_lines(&marker, 2);
        assert_eq!(calls.lines().count(), 2, "unexpected retry count: {calls}");
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn server_env_sync_reports_attempts_after_retries_exhausted() {
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-server-env-sync-exhausted-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(&project_dir).expect("create project dir");
        let marker = project_dir.join("ssh-sync-calls.txt");
        let fake_ssh = fake_server_env_sync_exe(
            &project_dir,
            "fake_ssh_sync_exhausted",
            &marker,
            SERVER_ENV_SYNC_MAX_ATTEMPTS + 1,
        );

        let result = run_server_env_sync_command(
            fake_ssh.to_str().expect("utf8 exe"),
            "ocar",
            "true",
            b"x=1\n",
        );

        let err = result.expect_err("persistent ssh failure should be reported");
        assert!(
            err.contains("尝试 3 次"),
            "error should include retry count: {err}"
        );
        assert!(
            err.contains("Connection closed"),
            "error should preserve ssh detail: {err}"
        );
        let calls = wait_for_marker_lines(&marker, 3);
        assert_eq!(calls.lines().count(), 3, "unexpected retry count: {calls}");
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn start_workers_rolls_back_local_tunnels_when_prepare_fails() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-owner-fail-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(project_dir.join("scripts")).expect("create scripts dir");
        std::fs::write(
            project_dir
                .join("scripts")
                .join("start_workstation_reverse_tunnel.ps1"),
            "Write-Host tunnel",
        )
        .expect("write tunnel script");
        std::fs::write(
            project_dir.join("autofluid_config.toml"),
            three_workstation_toml(),
        )
        .expect("write config");
        let marker_log = project_dir.join("worker-owner-fail.log");
        let powershell_exe =
            fake_argument_marker_exe(&project_dir, "fake_pwsh_owner_fail", &marker_log);
        std::env::set_var("AUTOFLUID_POWERSHELL_EXE", &powershell_exe);
        let mut wm = WorkerManager::new();
        let mut log_buffer = LogBuffer::new();
        let owner_marker = WorkerManager::worker_tunnel_owner_marker_for(&project_dir);

        let result = wm.start_workers_with_prepare(
            project_dir.to_str().expect("utf8 temp path"),
            &mut log_buffer,
            |_| false,
        );

        assert!(!result);
        assert!(!owner_marker.exists());
        let calls = std::fs::read_to_string(&marker_log).unwrap_or_default();
        assert!(
            !calls.contains("-UninstallWatchdog"),
            "failed worker start must not manage frontend-owned tunnel watchdogs: {calls}"
        );
        std::env::remove_var("AUTOFLUID_POWERSHELL_EXE");
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn workstation_owned_repair_failure_rolls_back_worker_start() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-owned-repair-fail-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(project_dir.join("scripts")).expect("create scripts dir");
        std::fs::write(project_dir.join("main.py"), "print('worker')").expect("write main.py");
        std::fs::write(
            project_dir.join("autofluid_config.toml"),
            three_workstation_toml(),
        )
        .expect("write config");
        let marker = project_dir.join("worker-owned-repair-fail.log");
        let powershell_exe =
            fake_argument_marker_exe(&project_dir, "fake_pwsh_owned_repair_fail", &marker);
        let python_exe = fake_python_result_marker_exe(
            &project_dir,
            "fake_python_owned_repair_fail",
            &marker,
            r#"{"ok":false,"results":[{"id":"WS-A","ok":false,"status":"repair_failed"}]}"#,
            2,
        );
        std::env::set_var("AUTOFLUID_POWERSHELL_EXE", &powershell_exe);
        std::env::set_var("PYTHON", &python_exe);
        std::env::remove_var("AUTOFLUID_WORKSTATION_TUNNEL_OWNER");
        let mut wm = WorkerManager::new();
        let mut log_buffer = LogBuffer::new();
        let owner_marker = WorkerManager::worker_tunnel_owner_marker_for(&project_dir);

        let result = wm.start_workers_with_prepare(
            project_dir.to_str().expect("utf8 temp path"),
            &mut log_buffer,
            |_| panic!("daemon prepare must not run after repair failure"),
        );

        assert!(!result);
        assert!(!owner_marker.exists());
        let calls = wait_for_marker_lines(&marker, 1);
        assert!(calls.contains("-m tools.workstation_tunnel ensure --all"));
        assert!(calls.contains("--jobs 4 --progress-jsonl"));
        assert!(!calls.contains("daemon"));
        assert!(!calls.contains("-TunnelKind LocalWorker"));
        assert!(!calls.contains("tools.workstation_tunnel uninstall"));
        assert!(log_buffer.info_messages.iter().any(|message| {
            message.contains("工作站自持有 SSH 隧道检查/修复失败")
                || message.contains("工作站 SSH 隧道全部启动失败")
        }));

        std::env::remove_var("AUTOFLUID_POWERSHELL_EXE");
        std::env::remove_var("PYTHON");
        std::env::remove_var("AUTOFLUID_WORKSTATION_TUNNEL_OWNER");
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn worker_ssh_check_log_includes_effective_target() {
        let mut log_buffer = LogBuffer::new();
        let data = serde_json::json!({
            "ssh_checks": {
                "WS-A": "error: timed out"
            },
            "workstation_ssh_targets": {
                "WS-A": {
                    "host": "127.0.0.1",
                    "port": 2222,
                    "connectivity_mode": "reverse_tunnel"
                }
            }
        });

        log_worker_ssh_checks(&data, &mut log_buffer);

        assert!(log_buffer.info_messages.iter().any(|message| {
            message.contains("WS-A")
                && message.contains("127.0.0.1:2222")
                && message.contains("reverse_tunnel")
                && message.contains("timed out")
        }));
    }

    #[test]
    fn stop_child_process_has_no_blocking_wait_loop() {
        let source = include_str!("worker_mgr.rs");
        let fn_start = source
            .find("fn stop_child_process_with(")
            .expect("stop_child_process_with should exist");
        let rest = &source[fn_start..];
        let fn_end = rest
            .find("\n    fn pid_file_for")
            .expect("next helper should mark function end");
        let function_body = &rest[..fn_end];

        assert!(function_body.contains("kill_tree(pid)"));
        assert!(function_body.contains("wait_dead(pid, Duration::from_secs(2))"));
        assert!(!function_body.contains("proc.kill()"));
    }

    #[test]
    fn stop_child_process_reports_error_when_process_tree_stays_alive() {
        #[cfg(target_os = "windows")]
        let child = Command::new("cmd")
            .args(["/C", "ping -n 30 127.0.0.1 >nul"])
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("spawn live process");

        #[cfg(not(target_os = "windows"))]
        let child = Command::new("sleep")
            .arg("30")
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("spawn live process");

        let pid = child.id();
        let mut proc_slot = Some(child);
        let result = WorkerManager::stop_child_process_with(
            &mut proc_slot,
            "测试进程",
            |_| true,
            |_, _| false,
        );

        match result {
            StopResult::Error(message) => assert!(message.contains("仍存活")),
            _ => panic!("expected stop failure when wait_for_pid_dead is false"),
        }
        assert!(proc_slot.is_some());

        let killed = crate::utils::kill_process_tree(pid);
        assert!(
            !crate::utils::is_pid_alive(pid)
                || (killed && crate::utils::wait_for_pid_dead(pid, Duration::from_secs(2)))
        );
    }

    #[test]
    fn drop_uses_process_tree_cleanup_for_non_detached_processes() {
        let source = include_str!("worker_mgr.rs");
        let drop_start = source
            .find("impl Drop for WorkerManager")
            .expect("drop impl should exist");
        let drop_body = source[drop_start..]
            .split("#[cfg(test)]")
            .next()
            .expect("drop impl should appear before tests");

        assert!(drop_body.contains("stop_child_process"));
        assert!(!drop_body.contains("proc.kill()"));
    }

    #[test]
    fn workstation_local_relay_process_checks_are_gated_by_owner_mode() {
        let source = include_str!("worker_mgr.rs");
        let health_start = source
            .find("pub fn has_exited_managed_process")
            .expect("health helper should exist");
        let health_body = &source[health_start
            ..source[health_start..]
                .find("    // ------------------------------------------------------------------")
                .expect("helper end")
                + health_start];
        let drop_start = source
            .find("impl Drop for WorkerManager")
            .expect("drop impl should exist");
        let drop_body = source[drop_start..]
            .split("#[cfg(test)]")
            .next()
            .expect("drop impl should appear before tests");

        assert!(health_body.contains("WorkstationTunnelOwner::LocalRelay"));
        assert!(drop_body.contains("WorkstationTunnelOwner::LocalRelay"));
    }

    #[test]
    fn drop_preserves_tui_started_tunnel_handles_when_worker_is_detached() {
        #[cfg(target_os = "windows")]
        let workstation_tunnel = Command::new("cmd")
            .args(["/C", "ping -n 30 127.0.0.1 >nul"])
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("spawn live workstation tunnel process");

        #[cfg(target_os = "windows")]
        let local_worker_tunnel = Command::new("cmd")
            .args(["/C", "ping -n 30 127.0.0.1 >nul"])
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("spawn live local-worker tunnel process");

        #[cfg(not(target_os = "windows"))]
        let workstation_tunnel = Command::new("sleep")
            .arg("30")
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("spawn live workstation tunnel process");

        #[cfg(not(target_os = "windows"))]
        let local_worker_tunnel = Command::new("sleep")
            .arg("30")
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("spawn live local-worker tunnel process");

        let workstation_pid = workstation_tunnel.id();
        let local_worker_pid = local_worker_tunnel.id();
        let mut manager = WorkerManager::new();
        manager.worker_started_detached = true;
        manager.workstation_tunnel_process = Some(workstation_tunnel);
        manager.local_worker_tunnel_process = Some(local_worker_tunnel);

        drop(manager);

        assert!(crate::utils::is_pid_alive(workstation_pid));
        assert!(crate::utils::is_pid_alive(local_worker_pid));
        let workstation_killed = crate::utils::kill_process_tree(workstation_pid);
        let local_worker_killed = crate::utils::kill_process_tree(local_worker_pid);
        assert!(
            !crate::utils::is_pid_alive(workstation_pid)
                || (workstation_killed
                    && crate::utils::wait_for_pid_dead(workstation_pid, Duration::from_secs(2)))
        );
        assert!(
            !crate::utils::is_pid_alive(local_worker_pid)
                || (local_worker_killed
                    && crate::utils::wait_for_pid_dead(local_worker_pid, Duration::from_secs(2)))
        );
    }
    #[test]
    fn drop_preserves_tui_started_local_worker() {
        #[cfg(target_os = "windows")]
        let child = Command::new("cmd")
            .args(["/C", "ping -n 30 127.0.0.1 >nul"])
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("spawn live worker process");

        #[cfg(not(target_os = "windows"))]
        let child = Command::new("sleep")
            .arg("30")
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("spawn live worker process");

        let pid = child.id();
        let mut manager = WorkerManager::new();
        manager.worker_process = Some(child);
        manager.worker_started_detached = true;

        drop(manager);

        assert!(crate::utils::is_pid_alive(pid));
        let killed = crate::utils::kill_process_tree(pid);
        assert!(
            !crate::utils::is_pid_alive(pid)
                || (killed && crate::utils::wait_for_pid_dead(pid, Duration::from_secs(2)))
        );
    }

    #[test]
    fn start_workers_with_prepare_repairs_workstation_owned_tunnels_then_daemon_prepare_then_local_worker(
    ) {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-test-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(project_dir.join("scripts")).expect("create scripts dir");
        std::fs::write(
            project_dir
                .join("scripts")
                .join("start_workstation_reverse_tunnel.ps1"),
            "Write-Host tunnel",
        )
        .expect("write tunnel script");
        std::fs::write(project_dir.join("main.py"), "print('worker')").expect("write main.py");
        std::fs::write(
            project_dir.join("autofluid_config.toml"),
            three_workstation_toml(),
        )
        .expect("write config");
        let marker = project_dir.join("worker-order.log");
        let powershell_exe = fake_argument_marker_exe(&project_dir, "fake_pwsh", &marker);
        let python_exe = fake_worker_env_marker_exe(&project_dir, "fake_python", &marker);
        std::env::set_var("AUTOFLUID_POWERSHELL_EXE", &powershell_exe);
        std::env::set_var("PYTHON", &python_exe);
        std::env::set_var("AUTOFLUID_WORKER_REACHABLE_HOST", "127.0.0.1");
        std::env::set_var("AUTOFLUID_WORKER_SSH_PORT", "2223");
        std::env::set_var("AUTOFLUID_WORKER_CONNECTIVITY_MODE", "reverse_tunnel");

        let mut wm = WorkerManager::new();
        let mut log_buffer = LogBuffer::new();
        let result = wm.start_workers_with_prepare(
            project_dir.to_str().expect("utf8 temp path"),
            &mut log_buffer,
            |buffer| {
                buffer.push_info("daemon prepare".to_string());
                std::fs::OpenOptions::new()
                    .create(true)
                    .append(true)
                    .open(&marker)
                    .and_then(|mut file| {
                        use std::io::Write;
                        writeln!(file, "daemon")
                    })
                    .expect("write daemon marker");
                true
            },
        );

        assert!(result);
        let order = wait_for_marker_contains(&marker, "worker 127.0.0.1");
        let lines: Vec<&str> = order.lines().collect();
        let workstation_repair_lines: Vec<&&str> = lines
            .iter()
            .filter(|line| line.contains("-m tools.workstation_tunnel ensure --all"))
            .collect();
        assert_eq!(workstation_repair_lines.len(), 1);
        assert!(workstation_repair_lines[0].contains("--project-dir"));
        assert!(workstation_repair_lines[0].contains("--jobs 4 --progress-jsonl"));
        let local_worker_tunnel_line = lines
            .iter()
            .find(|line| line.contains("-TunnelKind LocalWorker"))
            .expect("local worker tunnel command");
        assert!(workstation_repair_lines
            .iter()
            .all(|line| !line.contains("-TunnelKind Workstation")));
        assert!(workstation_repair_lines
            .iter()
            .all(|line| !line.contains("-OwnerMarkerPath")));
        assert!(!local_worker_tunnel_line.contains("-NoWatchdog"));
        assert!(local_worker_tunnel_line.contains("-OwnerPid"));
        let owner_marker = WorkerManager::worker_tunnel_owner_marker_for(&project_dir);
        assert!(
            owner_marker.exists(),
            "worker start should create owner marker"
        );
        let daemon_idx = lines
            .iter()
            .position(|line| *line == "daemon")
            .expect("daemon prepare marker");
        let workstation_repair_idx = lines
            .iter()
            .position(|line| line.contains("-m tools.workstation_tunnel ensure --all"))
            .expect("workstation repair marker");
        let workstation_status_idx = lines
            .iter()
            .position(|line| line.contains("-m tools.workstation_tunnel status --all"))
            .expect("workstation status marker");
        let worker_idx = lines
            .iter()
            .position(|line| *line == "worker 127.0.0.1 2223 reverse_tunnel")
            .expect("worker marker");
        let local_tunnel_idx = lines
            .iter()
            .position(|line| line.contains("-TunnelKind LocalWorker"))
            .expect("local worker tunnel marker");
        assert!(workstation_repair_idx < daemon_idx);
        assert!(workstation_repair_idx < workstation_status_idx);
        assert!(workstation_status_idx < daemon_idx);
        assert!(daemon_idx < local_tunnel_idx);
        assert!(worker_idx > workstation_repair_idx);
        assert!(
            log_buffer
                .info_messages
                .iter()
                .any(|message| message.contains("本地 Worker 已启动")),
            "local worker should start even when stdio is silenced"
        );

        let _ = wm.stop_workers_for_project(None, &mut log_buffer);
        assert!(
            !owner_marker.exists(),
            "worker stop should remove the worker-session tunnel owner marker"
        );
        std::env::remove_var("AUTOFLUID_POWERSHELL_EXE");
        std::env::remove_var("PYTHON");
        std::env::remove_var("AUTOFLUID_WORKER_REACHABLE_HOST");
        std::env::remove_var("AUTOFLUID_WORKER_SSH_PORT");
        std::env::remove_var("AUTOFLUID_WORKER_CONNECTIVITY_MODE");
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn start_workers_in_direct_mode_skips_local_worker_tunnel() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-direct-test-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(project_dir.join("scripts")).expect("create scripts dir");
        std::fs::write(
            project_dir
                .join("scripts")
                .join("start_workstation_reverse_tunnel.ps1"),
            "Write-Host tunnel",
        )
        .expect("write tunnel script");
        std::fs::write(project_dir.join("main.py"), "print('worker')").expect("write main.py");
        std::fs::write(
            project_dir.join("autofluid_config.toml"),
            r#"
[[workstations]]
id = "ocar"
host = "100.116.62.77"
port = 22
username = "bh"
reachable_host = "127.0.0.1"
reachable_port = 2222
connectivity_mode = "tailscale"
working_dir = "D:/work"
scripts_dir = "D:/work/scripts"
ref_files_dir = "D:/ref"
scdoc_dir = "D:/scdoc"
msh_dir = "D:/msh"
result_dir = "D:/case"
flag_dir = "D:/flags"
conda_env = "pyfluent"
conda_exe = "conda"
mpi_bin_dir = "D:/mpi"
"#,
        )
        .expect("write config");
        let marker = project_dir.join("worker-direct.log");
        let powershell_exe = fake_argument_marker_exe(&project_dir, "fake_pwsh_direct", &marker);
        let python_exe = fake_worker_env_marker_exe(&project_dir, "fake_python_direct", &marker);
        std::env::set_var("AUTOFLUID_POWERSHELL_EXE", &powershell_exe);
        std::env::set_var("PYTHON", &python_exe);
        std::env::remove_var("AUTOFLUID_WORKER_REACHABLE_HOST");
        std::env::remove_var("AUTOFLUID_WORKER_SSH_PORT");
        std::env::remove_var("AUTOFLUID_WORKER_CONNECTIVITY_MODE");
        std::env::remove_var("AUTOFLUID_WORKSTATION_TUNNEL_OWNER");

        let mut wm = WorkerManager::new();
        let mut log_buffer = LogBuffer::new();
        let result = wm.start_workers_with_prepare(
            project_dir.to_str().expect("utf8 temp path"),
            &mut log_buffer,
            |buffer| {
                buffer.push_info("daemon prepare".to_string());
                std::fs::OpenOptions::new()
                    .create(true)
                    .append(true)
                    .open(&marker)
                    .and_then(|mut file| {
                        use std::io::Write;
                        writeln!(file, "daemon")
                    })
                    .expect("write daemon marker");
                true
            },
        );

        assert!(result);
        let lines = wait_for_marker_contains(&marker, " direct");
        assert!(
            lines
                .lines()
                .any(|line| line.starts_with("worker ") && line.ends_with("direct")),
            "LocalWorker should be started in direct mode: {lines}"
        );
        assert!(
            !lines.contains("-TunnelKind"),
            "direct mode must not start a local-worker reverse tunnel: {lines}"
        );
        assert!(log_buffer
            .info_messages
            .iter()
            .any(|message| message.contains("跳过本机反向 SSH 隧道")));

        let _ = wm.stop_workers_for_project(None, &mut log_buffer);
        std::env::remove_var("AUTOFLUID_POWERSHELL_EXE");
        std::env::remove_var("PYTHON");
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn start_local_worker_reuses_detached_worker_pid() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-reuse-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(project_dir.join("data")).expect("create data dir");

        #[cfg(windows)]
        let fake_python = {
            let path = project_dir.join("autofluid-fake-python.cmd");
            std::fs::write(&path, "@echo off\r\nping -n 30 127.0.0.1 >nul\r\n")
                .expect("write fake python");
            path
        };
        #[cfg(not(windows))]
        let fake_python = {
            let path = project_dir.join("autofluid-fake-python");
            std::fs::write(&path, "#!/bin/sh\nsleep 30\n").expect("write fake python");
            make_executable(&path);
            path
        };

        let mut child = Command::new(&fake_python)
            .args(["main.py", "--worker"])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("spawn fake worker");
        std::fs::write(
            project_dir.join("data").join("local_worker.pid"),
            child.id().to_string(),
        )
        .expect("write worker pid");
        std::env::set_var(
            "PYTHON",
            project_dir
                .join("missing-python")
                .to_string_lossy()
                .to_string(),
        );

        let mut wm = WorkerManager::new();
        let mut log_buffer = LogBuffer::new();
        let started = wm.start_local_worker(
            project_dir.to_str().expect("utf8 temp path"),
            &mut log_buffer,
        );

        assert!(started);
        assert!(log_buffer
            .info_messages
            .iter()
            .any(|message| message.contains("跳过重复启动")));
        assert!(is_pid_alive(child.id()));
        let _ = child.kill();
        let _ = child.wait();
        std::env::remove_var("PYTHON");
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn start_workers_waits_until_workstation_owned_tunnel_status_recovers() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-retry-test-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(project_dir.join("scripts")).expect("create scripts dir");
        std::fs::write(
            project_dir
                .join("scripts")
                .join("start_workstation_reverse_tunnel.ps1"),
            "Write-Host tunnel",
        )
        .expect("write tunnel script");
        std::fs::write(project_dir.join("main.py"), "print('worker')").expect("write main.py");
        std::fs::write(
            project_dir.join("autofluid_config.toml"),
            three_workstation_toml(),
        )
        .expect("write config");
        let marker = project_dir.join("worker-retry.log");
        let powershell_exe = fake_argument_marker_exe(&project_dir, "fake_pwsh_retry", &marker);
        let python_exe = fake_worker_retry_marker_exe(&project_dir, "fake_python_retry", &marker);
        std::env::set_var("AUTOFLUID_POWERSHELL_EXE", &powershell_exe);
        std::env::set_var("PYTHON", &python_exe);
        std::env::set_var("AUTOFLUID_WORKER_REACHABLE_HOST", "127.0.0.1");
        std::env::set_var("AUTOFLUID_WORKER_SSH_PORT", "2223");
        std::env::set_var("AUTOFLUID_WORKER_CONNECTIVITY_MODE", "reverse_tunnel");
        std::env::remove_var("AUTOFLUID_WORKSTATION_TUNNEL_OWNER");

        let mut wm = WorkerManager::new();
        let mut log_buffer = LogBuffer::new();
        let result = wm.start_workers_with_prepare(
            project_dir.to_str().expect("utf8 temp path"),
            &mut log_buffer,
            |buffer| {
                buffer.push_info("daemon prepare".to_string());
                std::fs::OpenOptions::new()
                    .create(true)
                    .append(true)
                    .open(&marker)
                    .and_then(|mut file| {
                        use std::io::Write;
                        writeln!(file, "daemon")
                    })
                    .expect("write daemon marker");
                true
            },
        );

        assert!(result);
        let order = wait_for_marker_lines(&marker, 6);
        let lines: Vec<&str> = order.lines().collect();
        let first_status_idx = lines
            .iter()
            .position(|line| line.contains("-m tools.workstation_tunnel status --all"))
            .expect("first status marker");
        let second_status_idx = lines
            .iter()
            .enumerate()
            .skip(first_status_idx + 1)
            .find_map(|(idx, line)| {
                line.contains("-m tools.workstation_tunnel status --all")
                    .then_some(idx)
            })
            .expect("second status marker");
        let daemon_idx = lines
            .iter()
            .position(|line| *line == "daemon")
            .expect("daemon prepare marker");
        assert!(second_status_idx < daemon_idx);
        assert!(log_buffer.info_messages.iter().any(|message| {
            message.contains("工作站自持有 SSH 隧道尚未全部就绪")
        }));

        let _ = wm.stop_workers_for_project(None, &mut log_buffer);
        std::env::remove_var("AUTOFLUID_POWERSHELL_EXE");
        std::env::remove_var("PYTHON");
        std::env::remove_var("AUTOFLUID_WORKER_REACHABLE_HOST");
        std::env::remove_var("AUTOFLUID_WORKER_SSH_PORT");
        std::env::remove_var("AUTOFLUID_WORKER_CONNECTIVITY_MODE");
        std::env::remove_var("AUTOFLUID_WORKSTATION_TUNNEL_OWNER");
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn full_quit_cleanup_uninstalls_workstation_owned_tunnels() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-uninstall-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(&project_dir).expect("create project dir");
        let marker = project_dir.join("worker-uninstall.log");
        let python_exe = fake_worker_env_marker_exe(&project_dir, "fake_python_uninstall", &marker);
        std::env::set_var("PYTHON", &python_exe);
        std::env::remove_var("AUTOFLUID_WORKSTATION_TUNNEL_OWNER");

        let mut log_buffer = LogBuffer::new();
        let result = WorkerManager::uninstall_workstation_owned_tunnels_for_project(
            project_dir.to_str().expect("utf8 temp path"),
            &mut log_buffer,
        );

        assert!(result);
        let marker_text = wait_for_marker_lines(&marker, 1);
        assert!(marker_text.contains("-m tools.workstation_tunnel uninstall --all"));
        assert!(log_buffer.info_messages.iter().any(|message| {
            message.contains("工作站自持有 SSH 隧道计划任务和进程已全部卸载")
        }));
        std::env::remove_var("PYTHON");
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn local_relay_mode_skips_workstation_owned_tunnel_uninstall() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-local-relay-uninstall-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(&project_dir).expect("create project dir");
        let marker = project_dir.join("worker-uninstall.log");
        let python_exe = fake_worker_env_marker_exe(&project_dir, "fake_python_uninstall", &marker);
        std::env::set_var("PYTHON", &python_exe);
        std::env::set_var("AUTOFLUID_WORKSTATION_TUNNEL_OWNER", "local_relay");

        let mut log_buffer = LogBuffer::new();
        let result = WorkerManager::uninstall_workstation_owned_tunnels_for_project(
            project_dir.to_str().expect("utf8 temp path"),
            &mut log_buffer,
        );

        assert!(result);
        assert!(
            !marker.exists(),
            "local_relay mode must not call workstation-owned uninstall"
        );
        std::env::remove_var("PYTHON");
        std::env::remove_var("AUTOFLUID_WORKSTATION_TUNNEL_OWNER");
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn workstation_owned_tunnel_uninstall_reports_result_failures() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-uninstall-result-failure-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(&project_dir).expect("create project dir");
        let marker = project_dir.join("worker-uninstall-failure.log");
        let python_exe = fake_python_result_marker_exe(
            &project_dir,
            "fake_python_uninstall_result_failure",
            &marker,
            r#"{"ok":true,"results":[{"id":"WS-A","ok":false,"status":"not_removed","detail":"still running"}]}"#,
            0,
        );
        std::env::set_var("PYTHON", &python_exe);
        std::env::remove_var("AUTOFLUID_WORKSTATION_TUNNEL_OWNER");

        let mut log_buffer = LogBuffer::new();
        let result = WorkerManager::uninstall_workstation_owned_tunnels_for_project(
            project_dir.to_str().expect("utf8 temp path"),
            &mut log_buffer,
        );

        assert!(!result);
        assert!(log_buffer
            .info_messages
            .iter()
            .any(|message| { message.contains("工作站自持有 SSH 隧道卸载不完整") }));
        std::env::remove_var("PYTHON");
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn workstation_owned_tunnel_uninstall_reports_process_start_failure() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-uninstall-spawn-failure-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(&project_dir).expect("create project dir");
        std::env::set_var("PYTHON", project_dir.join("missing-python"));
        std::env::remove_var("AUTOFLUID_WORKSTATION_TUNNEL_OWNER");

        let mut log_buffer = LogBuffer::new();
        let result = WorkerManager::uninstall_workstation_owned_tunnels_for_project(
            project_dir.to_str().expect("utf8 temp path"),
            &mut log_buffer,
        );

        assert!(!result);
        assert!(log_buffer
            .info_messages
            .iter()
            .any(|message| { message.contains("工作站自持有 SSH 隧道卸载失败") }));
        std::env::remove_var("PYTHON");
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn workstation_owned_tunnel_readiness_timeout_returns_false() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-readiness-timeout-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(&project_dir).expect("create project dir");
        let marker = project_dir.join("worker-status-timeout.log");
        let python_exe = fake_python_result_marker_exe(
            &project_dir,
            "fake_python_status_timeout",
            &marker,
            r#"{"ok":true,"results":[{"id":"WS-A","ok":false,"status":"not_ready","detail":"still booting"}]}"#,
            0,
        );
        std::env::set_var("PYTHON", &python_exe);

        let wm = WorkerManager::new();
        let mut log_buffer = LogBuffer::new();
        let result = wm.wait_for_workstation_owned_tunnels_ready_with_timeout(
            project_dir.to_str().expect("utf8 temp path"),
            &mut log_buffer,
            Duration::from_millis(30),
            Duration::from_millis(1),
        );

        assert!(!result);
        assert!(log_buffer
            .info_messages
            .iter()
            .any(|message| message.contains("未全部就绪")));
        std::env::remove_var("PYTHON");
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn workstation_owned_tunnel_ensure_repair_not_ready_waits_for_readiness() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-ensure-wait-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(&project_dir).expect("create project dir");
        let marker = project_dir.join("worker-ensure-wait.log");
        let python_exe = fake_python_ensure_not_ready_then_status_ready_exe(
            &project_dir,
            "fake_python_ensure_wait",
            &marker,
        );
        std::env::set_var("PYTHON", &python_exe);
        std::env::remove_var("AUTOFLUID_WORKSTATION_TUNNEL_OWNER");

        let mut wm = WorkerManager::new();
        let mut log_buffer = LogBuffer::new();
        let result = wm.ensure_workstation_owned_tunnels(
            project_dir.to_str().expect("utf8 temp path"),
            &mut log_buffer,
        );

        assert!(result);
        let marker_text = std::fs::read_to_string(&marker).expect("read marker");
        assert!(marker_text.contains("tools.workstation_tunnel ensure"));
        assert!(marker_text.contains("tools.workstation_tunnel status"));
        std::env::remove_var("PYTHON");
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn workstation_tunnel_results_all_ok_requires_every_result_ok() {
        let partial = r#"{"ok":true,"results":[{"id":"WS-A","ok":true},{"id":"WS-B","ok":false,"status":"not_ready"}]}"#;
        let ready = r#"{"ok":true,"results":[{"id":"WS-A","ok":true},{"id":"WS-B","ok":true}]}"#;

        assert!(workstation_tunnel_results_all_ok(partial).is_err());
        assert!(workstation_tunnel_results_all_ok(ready).is_ok());
    }

    #[test]
    fn workstation_tunnel_results_all_ok_rejects_malformed_payloads() {
        for payload in [
            "{not-json",
            r#"{"ok":true}"#,
            r#"{"ok":true,"results":[]}"#,
            r#"{"ok":true,"results":[{"id":"WS-A"}]}"#,
        ] {
            assert!(
                workstation_tunnel_results_all_ok(payload).is_err(),
                "payload should be rejected: {payload}"
            );
        }
    }

    #[test]
    fn workstation_tunnel_start_uses_bounded_readiness_timeouts() {
        assert_eq!(WORKSTATION_TUNNEL_READY_TIMEOUT, Duration::from_secs(120));
        assert_eq!(
            WORKSTATION_TUNNEL_READY_POLL_INTERVAL,
            Duration::from_secs(5)
        );
        assert_eq!(WORKSTATION_TUNNEL_STATUS_TIMEOUT, Duration::from_secs(30));
    }

    #[test]
    fn workstation_tunnel_progress_jsonl_formats_visible_messages() {
        let skipped = r#"{"stage":"ensure_skipped","id":"WS-A","remote_endpoint":"127.0.0.1:2222","ok":true,"status":"ok"}"#;
        let repair = r#"{"stage":"repair_start","id":"WS-B","remote_endpoint":"127.0.0.1:2224"}"#;

        assert!(workstation_tunnel_progress_message(skipped)
            .expect("progress message")
            .contains("跳过修复"));
        assert!(workstation_tunnel_progress_message(repair)
            .expect("progress message")
            .contains("开始修复"));
        assert!(workstation_tunnel_progress_message("not json").is_none());
    }

    #[test]
    fn explicit_local_relay_mode_continues_when_some_workstation_tunnels_fail() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        let project_dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-partial-tunnel-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(project_dir.join("scripts")).expect("create scripts dir");
        std::fs::write(
            project_dir
                .join("scripts")
                .join("start_workstation_reverse_tunnel.ps1"),
            "Write-Host tunnel",
        )
        .expect("write tunnel script");
        std::fs::write(project_dir.join("main.py"), "print('worker')").expect("write main.py");
        std::fs::write(
            project_dir.join("autofluid_config.toml"),
            three_workstation_toml(),
        )
        .expect("write config");
        let marker = project_dir.join("worker-partial.log");
        let powershell_exe =
            fake_failing_workstation_marker_exe(&project_dir, "fake_pwsh_partial", &marker, 2225);
        let python_exe = fake_worker_env_marker_exe(&project_dir, "fake_python", &marker);
        std::env::set_var("AUTOFLUID_POWERSHELL_EXE", &powershell_exe);
        std::env::set_var("PYTHON", &python_exe);
        std::env::set_var("AUTOFLUID_WORKER_REACHABLE_HOST", "127.0.0.1");
        std::env::set_var("AUTOFLUID_WORKER_SSH_PORT", "2223");
        std::env::set_var("AUTOFLUID_WORKER_CONNECTIVITY_MODE", "reverse_tunnel");
        std::env::set_var("AUTOFLUID_WORKSTATION_TUNNEL_OWNER", "local_relay");

        let mut wm = WorkerManager::new();
        let mut log_buffer = LogBuffer::new();
        let result = wm.start_workers_with_prepare(
            project_dir.to_str().expect("utf8 temp path"),
            &mut log_buffer,
            |buffer| {
                buffer.push_info("daemon prepare".to_string());
                std::fs::OpenOptions::new()
                    .create(true)
                    .append(true)
                    .open(&marker)
                    .and_then(|mut file| {
                        use std::io::Write;
                        writeln!(file, "daemon")
                    })
                    .expect("write daemon marker");
                true
            },
        );

        assert!(
            result,
            "one failed workstation tunnel should not block worker start"
        );
        let order = wait_for_marker_contains(&marker, "worker 127.0.0.1");
        assert!(order.contains("-RemoteBindPort 2222"));
        assert!(order.contains("-RemoteBindPort 2224"));
        assert!(order.contains("-RemoteBindPort 2225"));
        assert!(order.contains("daemon"));
        assert!(
            order.contains("worker 127.0.0.1 2223 reverse_tunnel"),
            "worker env marker missing: {order}"
        );
        assert!(order.contains("-TunnelKind LocalWorker"));
        assert!(log_buffer
            .info_messages
            .iter()
            .any(|message| message.contains("部分工作站 SSH 隧道启动失败")));

        let _ = wm.stop_workers_for_project(None, &mut log_buffer);
        let cleanup_order = wait_for_marker_lines(&marker, 10);
        assert!(
            cleanup_order.contains("-TunnelKind Workstation -UninstallWatchdog"),
            "local_relay mode should clean locally owned workstation watchdogs: {cleanup_order}"
        );
        std::env::remove_var("AUTOFLUID_POWERSHELL_EXE");
        std::env::remove_var("PYTHON");
        std::env::remove_var("AUTOFLUID_WORKER_REACHABLE_HOST");
        std::env::remove_var("AUTOFLUID_WORKER_SSH_PORT");
        std::env::remove_var("AUTOFLUID_WORKER_CONNECTIVITY_MODE");
        std::env::remove_var("AUTOFLUID_WORKSTATION_TUNNEL_OWNER");
        let _ = std::fs::remove_dir_all(project_dir);
    }

    fn wait_for_marker_lines(marker: &std::path::Path, expected_lines: usize) -> String {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
        loop {
            if let Ok(order) = std::fs::read_to_string(marker) {
                if order.lines().count() >= expected_lines {
                    return order;
                }
            }
            if std::time::Instant::now() >= deadline {
                return std::fs::read_to_string(marker).unwrap_or_default();
            }
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
    }

    fn wait_for_marker_contains(marker: &std::path::Path, needle: &str) -> String {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
        loop {
            if let Ok(order) = std::fs::read_to_string(marker) {
                if order.contains(needle) {
                    return order;
                }
            }
            if std::time::Instant::now() >= deadline {
                return std::fs::read_to_string(marker).unwrap_or_default();
            }
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
    }

    #[cfg(not(windows))]
    fn make_executable(path: &std::path::Path) {
        use std::os::unix::fs::PermissionsExt;

        let mut permissions = std::fs::metadata(path)
            .expect("fake executable metadata")
            .permissions();
        permissions.set_mode(0o755);
        std::fs::set_permissions(path, permissions).expect("chmod fake executable");
    }

    fn fake_argument_marker_exe(
        project_dir: &std::path::Path,
        name: &str,
        marker: &std::path::Path,
    ) -> PathBuf {
        #[cfg(windows)]
        {
            let path = project_dir.join(format!("{name}.cmd"));
            std::fs::write(
                &path,
                format!(
                    "@echo off\r\necho %* AUTOFLUID_SSH_REACHABLE_PORT=%AUTOFLUID_SSH_REACHABLE_PORT% AUTOFLUID_WORKSTATION_TUNNEL_TARGET_HOST=%AUTOFLUID_WORKSTATION_TUNNEL_TARGET_HOST%>>\"{}\"\r\nexit /b 0\r\n",
                    marker.display()
                ),
            )
            .expect("write fake argument marker exe");
            path
        }

        #[cfg(not(windows))]
        {
            let path = project_dir.join(name);
            std::fs::write(
                &path,
                format!(
                    "#!/bin/sh\nprintf '%s AUTOFLUID_SSH_REACHABLE_PORT=%s AUTOFLUID_WORKSTATION_TUNNEL_TARGET_HOST=%s\\n' \"$*\" \"$AUTOFLUID_SSH_REACHABLE_PORT\" \"$AUTOFLUID_WORKSTATION_TUNNEL_TARGET_HOST\" >> '{}'\n",
                    marker.display()
                ),
            )
            .expect("write fake argument marker exe");
            make_executable(&path);
            path
        }
    }

    fn fake_failing_workstation_marker_exe(
        project_dir: &std::path::Path,
        name: &str,
        marker: &std::path::Path,
        failing_port: u16,
    ) -> PathBuf {
        #[cfg(windows)]
        {
            let path = project_dir.join(format!("{name}.cmd"));
            std::fs::write(
                &path,
                format!(
                    "@echo off\r\necho %* AUTOFLUID_SSH_REACHABLE_PORT=%AUTOFLUID_SSH_REACHABLE_PORT%>>\"{}\"\r\necho %* | findstr /C:\"-RemoteBindPort {}\" >nul && exit /b 1\r\nexit /b 0\r\n",
                    marker.display(),
                    failing_port
                ),
            )
            .expect("write fake failing marker exe");
            path
        }

        #[cfg(not(windows))]
        {
            let path = project_dir.join(name);
            std::fs::write(
                &path,
                format!(
                    "#!/bin/sh\nprintf '%s AUTOFLUID_SSH_REACHABLE_PORT=%s\\n' \"$*\" \"$AUTOFLUID_SSH_REACHABLE_PORT\" >> '{}'\ncase \" $* \" in *\" -RemoteBindPort {} \"*) exit 1;; esac\nexit 0\n",
                    marker.display(),
                    failing_port
                ),
            )
            .expect("write fake failing marker exe");
            make_executable(&path);
            path
        }
    }

    fn three_workstation_toml() -> &'static str {
        r#"
[[workstations]]
id = "WS-A"
host = "172.17.135.240"
port = 22
username = "ps"
working_dir = "/tmp/a"
scripts_dir = "/tmp/a/scripts"
ref_files_dir = "/tmp/a/ref"
scdoc_dir = "/tmp/a/scdoc"
msh_dir = "/tmp/a/msh"
result_dir = "/tmp/a/result"
flag_dir = "/tmp/a/flags"
conda_env = "base"
conda_exe = "conda"
mpi_bin_dir = "/tmp/mpi"

[[workstations]]
id = "WS-B"
host = "172.17.135.89"
port = 22
username = "ps"
working_dir = "/tmp/b"
scripts_dir = "/tmp/b/scripts"
ref_files_dir = "/tmp/b/ref"
scdoc_dir = "/tmp/b/scdoc"
msh_dir = "/tmp/b/msh"
result_dir = "/tmp/b/result"
flag_dir = "/tmp/b/flags"
conda_env = "base"
conda_exe = "conda"
mpi_bin_dir = "/tmp/mpi"

[[workstations]]
id = "WS-C"
host = "172.17.135.115"
port = 22
username = "bh"
working_dir = "/tmp/c"
scripts_dir = "/tmp/c/scripts"
ref_files_dir = "/tmp/c/ref"
scdoc_dir = "/tmp/c/scdoc"
msh_dir = "/tmp/c/msh"
result_dir = "/tmp/c/result"
flag_dir = "/tmp/c/flags"
conda_env = "base"
conda_exe = "conda"
mpi_bin_dir = "/tmp/mpi"
"#
    }

    fn four_workstation_toml() -> String {
        format!(
            r#"{}

[[workstations]]
id = "WS-D"
host = "172.17.135.200"
port = 22
username = "ps"
working_dir = "/tmp/d"
scripts_dir = "/tmp/d/scripts"
ref_files_dir = "/tmp/d/ref"
scdoc_dir = "/tmp/d/scdoc"
msh_dir = "/tmp/d/msh"
result_dir = "/tmp/d/result"
flag_dir = "/tmp/d/flags"
conda_env = "base"
conda_exe = "conda"
mpi_bin_dir = "/tmp/mpi"
"#,
            three_workstation_toml()
        )
    }

    fn unique_temp_project_dir() -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "autofluid-tui-worker-mgr-test-{}",
            crate::generate_request_id()
        ));
        std::fs::create_dir_all(&dir).expect("create temp project dir");
        dir
    }

    fn tailscale_workstation_toml() -> &'static str {
        r#"
[[workstations]]
id = "ocar"
host = "100.116.62.77"
port = 22
reachable_host = "127.0.0.1"
reachable_port = 2222
connectivity_mode = "tailscale"
username = "bh"
auth_method = "key"
key_filename = "/home/xkz/.ssh/ocar_media"
working_dir = "/tmp/o"
scripts_dir = "/tmp/o/scripts"
ref_files_dir = "/tmp/o/ref"
scdoc_dir = "/tmp/o/scdoc"
msh_dir = "/tmp/o/msh"
result_dir = "/tmp/o/result"
flag_dir = "/tmp/o/flags"
conda_env = "base"
conda_exe = "conda"
mpi_bin_dir = "/tmp/mpi"
"#
    }

    fn mixed_connectivity_toml() -> &'static str {
        r#"
[[workstations]]
id = "ocar"
host = "100.116.62.77"
port = 22
reachable_host = "127.0.0.1"
reachable_port = 2222
connectivity_mode = "tailscale"
username = "bh"
auth_method = "key"
key_filename = "/home/xkz/.ssh/ocar_media"
working_dir = "/tmp/o"
scripts_dir = "/tmp/o/scripts"
ref_files_dir = "/tmp/o/ref"
scdoc_dir = "/tmp/o/scdoc"
msh_dir = "/tmp/o/msh"
result_dir = "/tmp/o/result"
flag_dir = "/tmp/o/flags"
conda_env = "base"
conda_exe = "conda"
mpi_bin_dir = "/tmp/mpi"

[[workstations]]
id = "WS-B"
host = "172.17.135.89"
port = 22
reachable_host = "127.0.0.1"
reachable_port = 2224
connectivity_mode = "reverse_tunnel"
username = "ps"
working_dir = "/tmp/b"
scripts_dir = "/tmp/b/scripts"
ref_files_dir = "/tmp/b/ref"
scdoc_dir = "/tmp/b/scdoc"
msh_dir = "/tmp/b/msh"
result_dir = "/tmp/b/result"
flag_dir = "/tmp/b/flags"
conda_env = "base"
conda_exe = "conda"
mpi_bin_dir = "/tmp/mpi"
"#
    }

    fn fake_worker_env_marker_exe(
        project_dir: &std::path::Path,
        name: &str,
        marker: &std::path::Path,
    ) -> PathBuf {
        #[cfg(windows)]
        {
            let path = project_dir.join(format!("{name}.cmd"));
            std::fs::write(
                &path,
                format!(
                    "@echo off\r\necho %*>>\"{}\"\r\necho %* | findstr /C:\"tools.workstation_tunnel status\" >nul && (echo {{\"ok\":true,\"results\":[{{\"id\":\"WS-A\",\"ok\":true}}]}}& exit /b 0)\r\necho %* | findstr /C:\"tools.workstation_tunnel uninstall\" >nul && (echo {{\"ok\":true,\"results\":[{{\"id\":\"WS-A\",\"ok\":true}}]}}& exit /b 0)\r\necho %* | findstr /C:\"tools.workstation_tunnel\" >nul && exit /b 0\r\necho %* | findstr /C:\"--worker\" >nul && echo worker %AUTOFLUID_WORKER_REACHABLE_HOST% %AUTOFLUID_WORKER_SSH_PORT% %AUTOFLUID_WORKER_CONNECTIVITY_MODE%>>\"{}\"\r\nexit /b 0\r\n",
                    marker.display(),
                    marker.display()
                ),
            )
            .expect("write fake worker env marker exe");
            path
        }

        #[cfg(not(windows))]
        {
            let path = project_dir.join(name);
            std::fs::write(
                &path,
                format!(
                    "#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{}'\ncase \" $* \" in *\"tools.workstation_tunnel status\"*|*\"tools.workstation_tunnel uninstall\"*) printf '%s\\n' '{{\"ok\":true,\"results\":[{{\"id\":\"WS-A\",\"ok\":true}}]}}'; exit 0;; *\"tools.workstation_tunnel\"*) exit 0;; *\"--worker\"*) printf 'worker %s %s %s\\n' \"$AUTOFLUID_WORKER_REACHABLE_HOST\" \"$AUTOFLUID_WORKER_SSH_PORT\" \"$AUTOFLUID_WORKER_CONNECTIVITY_MODE\" >> '{}'; exit 0;; esac\nexit 0\n",
                    marker.display(),
                    marker.display()
                ),
            )
            .expect("write fake worker env marker exe");
            make_executable(&path);
            path
        }
    }

    fn fake_python_result_marker_exe(
        project_dir: &std::path::Path,
        name: &str,
        marker: &std::path::Path,
        result_json: &str,
        exit_code: i32,
    ) -> PathBuf {
        #[cfg(windows)]
        {
            let path = project_dir.join(format!("{name}.cmd"));
            std::fs::write(
                &path,
                format!(
                    "@echo off\r\necho %*>>\"{}\"\r\necho {}\r\nexit /b {}\r\n",
                    marker.display(),
                    result_json,
                    exit_code
                ),
            )
            .expect("write fake python result marker exe");
            path
        }

        #[cfg(not(windows))]
        {
            let path = project_dir.join(name);
            std::fs::write(
                &path,
                format!(
                    "#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{}'\nprintf '%s\\n' '{}'\nexit {}\n",
                    marker.display(),
                    result_json,
                    exit_code
                ),
            )
            .expect("write fake python result marker exe");
            make_executable(&path);
            path
        }
    }

    fn fake_python_ensure_not_ready_then_status_ready_exe(
        project_dir: &std::path::Path,
        name: &str,
        marker: &std::path::Path,
    ) -> PathBuf {
        #[cfg(windows)]
        {
            let path = project_dir.join(format!("{name}.cmd"));
            std::fs::write(
                &path,
                format!(
                    "@echo off\r\necho %*>>\"{}\"\r\necho %* | findstr /C:\"tools.workstation_tunnel ensure\" >nul && (echo {{\"ok\":false,\"results\":[{{\"id\":\"WS-A\",\"ok\":false,\"status\":\"not_ready\",\"ensure_action\":\"repair_not_ready\",\"repair_result\":{{\"ok\":true,\"status\":\"installed\"}}}}]}}& exit /b 1)\r\necho %* | findstr /C:\"tools.workstation_tunnel status\" >nul && (echo {{\"ok\":true,\"results\":[{{\"id\":\"WS-A\",\"ok\":true,\"status\":\"ok\"}}]}}& exit /b 0)\r\nexit /b 0\r\n",
                    marker.display()
                ),
            )
            .expect("write fake ensure wait exe");
            path
        }

        #[cfg(not(windows))]
        {
            let path = project_dir.join(name);
            std::fs::write(
                &path,
                format!(
                    "#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{}'\ncase \" $* \" in *\"tools.workstation_tunnel ensure\"*) printf '%s\\n' '{{\"ok\":false,\"results\":[{{\"id\":\"WS-A\",\"ok\":false,\"status\":\"not_ready\",\"ensure_action\":\"repair_not_ready\",\"repair_result\":{{\"ok\":true,\"status\":\"installed\"}}}}]}}'; exit 1;; *\"tools.workstation_tunnel status\"*) printf '%s\\n' '{{\"ok\":true,\"results\":[{{\"id\":\"WS-A\",\"ok\":true,\"status\":\"ok\"}}]}}'; exit 0;; esac\nexit 0\n",
                    marker.display()
                ),
            )
            .expect("write fake ensure wait exe");
            make_executable(&path);
            path
        }
    }

    fn fake_worker_retry_marker_exe(
        project_dir: &std::path::Path,
        name: &str,
        marker: &std::path::Path,
    ) -> PathBuf {
        let attempts = project_dir.join(format!("{name}.status-count"));
        #[cfg(windows)]
        {
            let path = project_dir.join(format!("{name}.cmd"));
            std::fs::write(
                &path,
                format!(
                    "@echo off\r\necho %*>>\"{}\"\r\necho %* | findstr /C:\"tools.workstation_tunnel status\" >nul && (\r\n  if not exist \"{}\" (echo 1>\"{}\" & echo {{\"ok\":true,\"results\":[{{\"id\":\"WS-A\",\"ok\":false,\"status\":\"not_ready\",\"detail\":\"booting\"}}]}}& exit /b 0)\r\n  echo {{\"ok\":true,\"results\":[{{\"id\":\"WS-A\",\"ok\":true}}]}}\r\n  exit /b 0\r\n)\r\necho %* | findstr /C:\"tools.workstation_tunnel\" >nul && exit /b 0\r\necho worker %AUTOFLUID_WORKER_REACHABLE_HOST% %AUTOFLUID_WORKER_SSH_PORT% %AUTOFLUID_WORKER_CONNECTIVITY_MODE%>>\"{}\"\r\nexit /b 0\r\n",
                    marker.display(),
                    attempts.display(),
                    attempts.display(),
                    marker.display()
                ),
            )
            .expect("write fake retry marker exe");
            path
        }

        #[cfg(not(windows))]
        {
            let path = project_dir.join(name);
            std::fs::write(
                &path,
                format!(
                    "#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{}'\ncase \" $* \" in *\"tools.workstation_tunnel status\"*) if [ ! -f '{}' ]; then printf '1\\n' > '{}'; printf '%s\\n' '{{\"ok\":true,\"results\":[{{\"id\":\"WS-A\",\"ok\":false,\"status\":\"not_ready\",\"detail\":\"booting\"}}]}}'; exit 0; fi; printf '%s\\n' '{{\"ok\":true,\"results\":[{{\"id\":\"WS-A\",\"ok\":true}}]}}'; exit 0;; *\"tools.workstation_tunnel\"*) exit 0;; esac\nprintf 'worker %s %s %s\\n' \"$AUTOFLUID_WORKER_REACHABLE_HOST\" \"$AUTOFLUID_WORKER_SSH_PORT\" \"$AUTOFLUID_WORKER_CONNECTIVITY_MODE\" >> '{}'\n",
                    marker.display(),
                    attempts.display(),
                    attempts.display(),
                    marker.display()
                ),
            )
            .expect("write fake retry marker exe");
            make_executable(&path);
            path
        }
    }

    fn fake_server_env_sync_exe(
        project_dir: &std::path::Path,
        name: &str,
        marker: &std::path::Path,
        failures_before_success: usize,
    ) -> PathBuf {
        let attempts = project_dir.join(format!("{name}.count"));
        #[cfg(windows)]
        {
            let path = project_dir.join(format!("{name}.cmd"));
            std::fs::write(
                &path,
                format!(
                    "@echo off\r\nsetlocal EnableDelayedExpansion\r\nset count=0\r\nif exist \"{}\" set /p count=<\"{}\"\r\nset /a count+=1\r\n(echo !count!)>>\"{}\"\r\n(echo !count!)>\"{}\"\r\nif !count! LEQ {} (\r\n  echo Connection closed by 39.98.196.94 port 22 1>&2\r\n  exit /b 255\r\n)\r\nexit /b 0\r\n",
                    attempts.display(),
                    attempts.display(),
                    marker.display(),
                    attempts.display(),
                    failures_before_success
                ),
            )
            .expect("write fake server env sync exe");
            path
        }

        #[cfg(not(windows))]
        {
            let path = project_dir.join(name);
            std::fs::write(
                &path,
                format!(
                    "#!/bin/sh\ncount=0\n[ -f '{}' ] && count=$(cat '{}')\ncount=$((count + 1))\nprintf '%s\\n' \"$count\" >> '{}'\nprintf '%s\\n' \"$count\" > '{}'\nif [ \"$count\" -le {} ]; then printf '%s\\n' 'Connection closed by 39.98.196.94 port 22' >&2; exit 255; fi\nexit 0\n",
                    attempts.display(),
                    attempts.display(),
                    marker.display(),
                    attempts.display(),
                    failures_before_success
                ),
            )
            .expect("write fake server env sync exe");
            make_executable(&path);
            path
        }
    }

    #[test]
    fn tailscale_workstation_is_excluded_from_frontend_tunnel_specs() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        std::env::remove_var("AUTOFLUID_SSH_CONNECTIVITY_MODE");
        std::env::remove_var("AUTOFLUID_OCAR_SSH_CONNECTIVITY_MODE");
        let project_dir = unique_temp_project_dir();
        std::fs::write(
            project_dir.join("autofluid_config.toml"),
            tailscale_workstation_toml(),
        )
        .expect("write config");

        let specs = workstation_tunnel_specs_for_path(&project_dir);
        assert!(
            specs.is_empty(),
            "tailscale workstation must not create a frontend reverse-tunnel spec"
        );

        let updates = workstation_server_env_updates_for_path(&project_dir);
        assert!(
            !updates
                .iter()
                .any(|(key, _)| key.starts_with("AUTOFLUID_OCAR_")),
            "server-managed workstation must not overwrite its server .env reachable settings"
        );
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn mixed_connectivity_keeps_only_frontend_managed_workstations() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        std::env::remove_var("AUTOFLUID_SSH_CONNECTIVITY_MODE");
        std::env::remove_var("AUTOFLUID_OCAR_SSH_CONNECTIVITY_MODE");
        let project_dir = unique_temp_project_dir();
        std::fs::write(
            project_dir.join("autofluid_config.toml"),
            mixed_connectivity_toml(),
        )
        .expect("write config");

        let specs = workstation_tunnel_specs_for_path(&project_dir);
        assert_eq!(
            specs
                .iter()
                .map(|spec| spec.id.as_str())
                .collect::<Vec<_>>(),
            vec!["WS-B"]
        );

        let updates = workstation_server_env_updates_for_path(&project_dir);
        assert!(updates
            .iter()
            .any(|(key, _)| key.as_str() == "AUTOFLUID_WS_B_SSH_REACHABLE_HOST"));
        assert!(!updates
            .iter()
            .any(|(key, _)| key.starts_with("AUTOFLUID_OCAR_")));
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn start_workstation_tunnels_skips_server_managed_workstations() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        std::env::remove_var("AUTOFLUID_WORKSTATION_TUNNEL_OWNER");
        std::env::remove_var("AUTOFLUID_SSH_CONNECTIVITY_MODE");
        std::env::remove_var("AUTOFLUID_OCAR_SSH_CONNECTIVITY_MODE");
        let project_dir = unique_temp_project_dir();
        std::fs::write(
            project_dir.join("autofluid_config.toml"),
            tailscale_workstation_toml(),
        )
        .expect("write config");

        let mut manager = WorkerManager::new();
        let mut log_buffer = LogBuffer::new();
        assert!(manager.start_workstation_tunnels(
            project_dir.to_str().expect("utf8 temp path"),
            &mut log_buffer,
        ));
        assert!(log_buffer
            .info_messages
            .iter()
            .any(|message| message.contains("服务器侧直连")));
        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn uninstall_skips_server_managed_workstations() {
        let _guard = crate::TEST_ENV_LOCK.lock().expect("env lock poisoned");
        std::env::remove_var("AUTOFLUID_WORKSTATION_TUNNEL_OWNER");
        std::env::remove_var("AUTOFLUID_SSH_CONNECTIVITY_MODE");
        std::env::remove_var("AUTOFLUID_OCAR_SSH_CONNECTIVITY_MODE");
        let project_dir = unique_temp_project_dir();
        std::fs::write(
            project_dir.join("autofluid_config.toml"),
            tailscale_workstation_toml(),
        )
        .expect("write config");

        let mut log_buffer = LogBuffer::new();
        assert!(
            WorkerManager::uninstall_workstation_owned_tunnels_for_project(
                project_dir.to_str().expect("utf8 temp path"),
                &mut log_buffer,
            )
        );
        assert!(log_buffer
            .info_messages
            .iter()
            .any(|message| message.contains("无需卸载")));
        let _ = std::fs::remove_dir_all(project_dir);
    }
}
