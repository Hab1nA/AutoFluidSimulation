use crate::ipc::client::IpcClient;
use crate::state::app_state::SETTINGS_LOCKED_MESSAGE;
use crate::state::{AppState, LogBuffer};

#[cfg(test)]
use crate::event_handler::command;
#[cfg(test)]
use crate::{
    start_daemon_lifecycle_task, start_worker_lifecycle_task, DaemonLifecycleAction, EventContext,
    WorkerLifecycleAction,
};

#[cfg(test)]
pub fn handle_confirm_result(result: command::CommandResult, ctx: &mut EventContext) {
    match result {
        command::CommandResult::FullQuit => {
            *ctx.full_quit = true;
            ctx.state.should_quit = true;
        }
        command::CommandResult::StopDaemon => {
            let host = ctx.ipc.host().to_string();
            let port = ctx.ipc.port();
            start_daemon_lifecycle_task(
                ctx.daemon_task.as_deref_mut(),
                DaemonLifecycleAction::Stop,
                ctx.project_dir,
                &host,
                port,
                ctx.log_buffer,
                ctx.state,
            );
        }
        command::CommandResult::StopWorkers => {
            let host = ctx.ipc.host().to_string();
            let port = ctx.ipc.port();
            start_worker_lifecycle_task(
                ctx.worker_task.as_deref_mut(),
                WorkerLifecycleAction::Stop,
                ctx.project_dir,
                &host,
                port,
                ctx.log_buffer,
                ctx.state,
            );
        }
        command::CommandResult::RestartWorkers => {
            let host = ctx.ipc.host().to_string();
            let port = ctx.ipc.port();
            start_worker_lifecycle_task(
                ctx.worker_task.as_deref_mut(),
                WorkerLifecycleAction::Restart,
                ctx.project_dir,
                &host,
                port,
                ctx.log_buffer,
                ctx.state,
            );
        }
        _ => {}
    }
}

pub fn save_settings(
    state: &mut AppState,
    ipc: &mut IpcClient,
    rt: &tokio::runtime::Runtime,
    log_buffer: &mut LogBuffer,
) {
    if state.settings_locked() {
        log_buffer.push_info(SETTINGS_LOCKED_MESSAGE.to_string());
        if let Some(ref mut ss) = state.settings_state {
            ss.save_error = Some(SETTINGS_LOCKED_MESSAGE.to_string());
        }
        state.needs_redraw = true;
        return;
    }

    if let Some(ref mut ss) = state.settings_state {
        if ss.is_editing_field() {
            ss.commit_edit_current_field();
        }
        ss.validation_errors.clear();
        ss.save_error = ss.load_error.clone();
        match ss.save() {
            Ok(()) => {
                ss.saved = true;
                // In split mode the daemon runs on another host (violet); uploading
                // the TOML before reload is what actually makes the edit take effect.
                let project_dir = crate::utils::resolve_project_dir()
                    .to_string_lossy()
                    .to_string();
                let sync_ok = match crate::daemon_mgr::sync_server_config_for_frontend(&project_dir)
                {
                    Ok(synced) => {
                        if synced {
                            log_buffer.push_info("✅ 配置已同步到服务器".to_string());
                            if ss
                                .config
                                .workstations
                                .iter()
                                .any(|workstation| !workstation.password.is_empty())
                            {
                                log_buffer.push_info(
                                    "ℹ️ SSH 密码仅写入本机 .env，未同步到服务器；服务器如需密码认证请单独配置"
                                        .to_string(),
                                );
                            }
                        }
                        true
                    }
                    Err(e) => {
                        let message = format!("配置已保存到本机，但同步到服务器失败: {e}");
                        ss.save_error = Some(message.clone());
                        log_buffer.push_info(format!("⚠️ {message}"));
                        state.needs_redraw = true;
                        false
                    }
                };
                if !sync_ok {
                    log_buffer.push_info("⚠️ 后台引擎配置未重载，请修复同步后重新保存".to_string());
                } else if ipc.is_connected() {
                    match rt.block_on(ipc.reload_config()) {
                        Ok(resp) if resp.is_ok() => {
                            log_buffer.push_info("✅ 后台引擎配置已重新加载".to_string());
                        }
                        Ok(resp) => {
                            let message =
                                format!("后台引擎配置重载失败，已保存但未生效: {}", resp.message);
                            ss.save_error = Some(message.clone());
                            log_buffer.push_info(format!("⚠️ {}", message));
                        }
                        Err(e) => {
                            let message =
                                format!("后台引擎配置重载通信失败，已保存但未生效: {}", e);
                            ss.save_error = Some(message.clone());
                            log_buffer.push_info(format!("⚠️ {}", message));
                        }
                    }
                } else {
                    log_buffer.push_info("⚠️ 后台引擎未连接，配置将在下次启动时生效".to_string());
                }
                log_buffer.push_info("✅ 设置已保存到 autofluid_config.toml".to_string());
            }
            Err(errors) => {
                let message = ss
                    .load_error
                    .clone()
                    .unwrap_or_else(|| "保存失败，请修正错误后重试".to_string());
                log_buffer.push_info(format!("❌ {message} ({} 项)", errors.len()));
                ss.validation_errors = errors;
                ss.save_error = Some(message);
                state.needs_redraw = true;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::settings::SettingsState;

    #[test]
    fn save_settings_refuses_when_pipeline_started_after_dialog_opened() {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let mut ipc = IpcClient::new(None, None);
        let mut state = AppState::new();
        state.settings_state = Some(SettingsState::new());
        state.engine_info.pipeline_started = true;
        let mut log_buffer = LogBuffer::new();

        save_settings(&mut state, &mut ipc, &rt, &mut log_buffer);

        assert!(state.settings_state.is_some());
        assert_eq!(
            state
                .settings_state
                .as_ref()
                .and_then(|settings| settings.save_error.as_deref()),
            Some(SETTINGS_LOCKED_MESSAGE)
        );
        assert!(log_buffer
            .info_messages
            .iter()
            .any(|line| line == SETTINGS_LOCKED_MESSAGE));
        assert!(state.needs_redraw);
    }
}
