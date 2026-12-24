use crate::api::{ApiClient, ConfigField, LogEntry, StreamEvent};
use crate::settings::{ensure_visible, SettingsState};
use crate::state::*;
use crate::ui;
use crossterm::event::KeyModifiers as Mods;
use crossterm::event::{self, *};
use ratatui::{backend::CrosstermBackend, layout::Rect, Terminal};
use serde_json::Value;
use std::collections::BTreeMap;
use std::io;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};
pub enum BackendMsg {
    Snapshot(Result<Snapshot, String>),
    Stream(StreamEvent),
    Action(String, Result<Value, String>),
    Schema(Result<Vec<ConfigField>, String>),
    ConfigSaved(String, Result<(), String>),
}
#[derive(Debug, Clone)]
pub enum Action {
    Start,
    Pause,
    Stop,
    Retry(String),
    Cancel(String),
    Reset(String),
    Doctor,
    LoadSchema,
    PutConfig(String, Value),
    ReloadConfig,
}
type Tx = Sender<BackendMsg>;
type Term<'a> = &'a mut Terminal<CrosstermBackend<io::Stdout>>;
struct Ctx<'a> {
    state: &'a mut AppState,
    action_tx: &'a Sender<Action>,
    refresh_tx: &'a Sender<()>,
    last_signal: &'a mut Instant,
}
fn point_in(rect: Rect, x: u16, y: u16) -> bool {
    x >= rect.x && x < rect.x + rect.width && y >= rect.y && y < rect.y + rect.height
}
fn send(tx: &Sender<Action>, action: Action) {
    let _ = tx.send(action);
}
fn confirm(state: &mut AppState, prompt: impl Into<String>, command: impl Into<String>) {
    state.ui_mode = UiMode::Confirm(prompt.into(), command.into());
}
fn poll_once(client: &ApiClient, log_since: &mut u64) -> Result<Snapshot, String> {
    let state = client.get_state()?;
    let jobs = client.get_jobs()?;
    let workers = client.get_workers()?;
    let logs = client.get_logs(*log_since)?;
    *log_since = (*log_since).max(logs.last_id);
    Ok(Snapshot {
        state,
        jobs,
        logs,
        workers,
    })
}
fn spawn_poll_thread(client: ApiClient, stop: Arc<AtomicBool>, refresh: Receiver<()>, tx: Tx) {
    thread::spawn(move || {
        let mut log_since = 0u64;
        while !stop.load(Ordering::Relaxed) {
            let snapshot = poll_once(&client, &mut log_since);
            if tx.send(BackendMsg::Snapshot(snapshot)).is_err() {
                break;
            }
            let wait = refresh.recv_timeout(Duration::from_millis(1000));
            if matches!(wait, Err(mpsc::RecvTimeoutError::Disconnected)) {
                break;
            }
        }
    });
}
fn spawn_sse_thread(client: ApiClient, stop: Arc<AtomicBool>, tx: Tx) {
    thread::spawn(move || {
        let mut since = 0u64;
        while !stop.load(Ordering::Relaxed) {
            client.stream_events(since, &stop, |event| {
                if let StreamEvent::Event(ev) = &event {
                    since = since.max(ev.id);
                }
                let _ = tx.send(BackendMsg::Stream(event));
            });
            if stop.load(Ordering::Relaxed) {
                break;
            }
            thread::sleep(Duration::from_millis(1500));
        }
    });
}
fn spawn_action_thread(client: ApiClient, rx: Receiver<Action>, tx: Tx) {
    thread::spawn(move || {
        while let Ok(action) = rx.recv() {
            let (label, result) = match action {
                Action::Start => ("start".to_string(), client.start()),
                Action::Pause => ("pause".to_string(), client.pause()),
                Action::Stop => ("stop".to_string(), client.stop()),
                Action::Retry(id) => (format!("retry {id}"), client.retry(&id)),
                Action::Cancel(id) => (format!("cancel {id}"), client.cancel(&id)),
                Action::Reset(id) => (format!("reset {id}"), client.reset(&id)),
                Action::Doctor => ("doctor".to_string(), client.doctor()),
                Action::ReloadConfig => ("config reload".to_string(), client.reload_config()),
                Action::LoadSchema => {
                    let _ = tx.send(BackendMsg::Schema(client.get_schema()));
                    continue;
                }
                Action::PutConfig(path, value) => {
                    let result = client.put_config_path(&path, &value).map(|_| ());
                    let _ = tx.send(BackendMsg::ConfigSaved(path, result));
                    let _ = tx.send(BackendMsg::Schema(client.get_schema()));
                    continue;
                }
            };
            let reload = label == "config reload";
            let _ = tx.send(BackendMsg::Action(label, result));
            if reload {
                let _ = tx.send(BackendMsg::Schema(client.get_schema()));
            }
        }
    });
}
pub fn run_app(terminal: Term<'_>, mut state: AppState, client: ApiClient) -> io::Result<()> {
    let stop = Arc::new(AtomicBool::new(false));
    let (btx, brx) = mpsc::channel::<BackendMsg>();
    let (rtx, rrx) = mpsc::channel::<()>();
    let (atx, arx) = mpsc::channel::<Action>();
    spawn_poll_thread(client.clone(), stop.clone(), rrx, btx.clone());
    spawn_sse_thread(client.clone(), stop.clone(), btx.clone());
    spawn_action_thread(client, arx, btx);
    let mut last = Instant::now() - Duration::from_secs(1);
    loop {
        let mut info = RenderInfo::default();
        terminal.draw(|frame| info = ui::render(frame, &state))?;
        if matches!(state.ui_mode, UiMode::Normal | UiMode::Confirm(..)) {
            state.table_scroll = info.table_scroll;
        }
        state.render_info = info;
        {
            let mut ctx = Ctx {
                state: &mut state,
                action_tx: &atx,
                refresh_tx: &rtx,
                last_signal: &mut last,
            };
            while let Ok(message) = brx.try_recv() {
                handle_backend(message, &mut ctx);
            }
            if ctx.state.should_quit {
                break;
            }
            if event::poll(Duration::from_millis(80))? {
                match event::read()? {
                    Event::Key(key) if key.kind == KeyEventKind::Press => handle_key(key, &mut ctx),
                    Event::Mouse(mouse) => handle_mouse(mouse, &mut ctx),
                    _ => {}
                }
            }
        }
    }
    stop.store(true, Ordering::Relaxed);
    Ok(())
}
fn signal_refresh(refresh_tx: &Sender<()>, last_signal: &mut Instant, force: bool) {
    if force || last_signal.elapsed() >= Duration::from_millis(150) {
        let _ = refresh_tx.send(());
        *last_signal = Instant::now();
    }
}
fn handle_backend(message: BackendMsg, ctx: &mut Ctx) {
    let state = &mut *ctx.state;
    match message {
        BackendMsg::Snapshot(Ok(snapshot)) => state.apply_snapshot(snapshot),
        BackendMsg::Snapshot(Err(err)) => {
            let changed = state.connection_error.as_deref() != Some(err.as_str());
            state.connected = false;
            state.connection_error = Some(err.clone());
            if changed {
                state.push_message(format!("连接失败: {err}"), true);
            }
        }
        BackendMsg::Stream(event) => match event {
            StreamEvent::Event(sse) => {
                state.sse_status = "SSE: 已连接".into();
                if sse.event_type == "job.log" {
                    let d = &sse.data;
                    let p = &d["payload"];
                    let entry = LogEntry {
                        id: sse.id,
                        ts: d["ts"].as_f64().unwrap_or_else(now_epoch),
                        job_id: d["job_id"].as_str().map(str::to_string),
                        worker_id: d["worker_id"].as_str().map(str::to_string),
                        stream: p["stream"].as_str().unwrap_or("stdout").to_string(),
                        text: p["chunk"].as_str().unwrap_or("").to_string(),
                    };
                    state.append_log_entry(entry);
                }
                signal_refresh(ctx.refresh_tx, ctx.last_signal, false);
            }
            StreamEvent::Disconnected(reason) => {
                state.sse_status = format!("SSE: 重连中 ({reason})")
            }
        },
        BackendMsg::Action(label, result) => match result {
            Ok(value) if label == "doctor" => {
                if let Some(checks) = value.get("checks").and_then(Value::as_array) {
                    for check in checks {
                        let ok = check["ok"].as_bool().unwrap_or(false);
                        let name = check["name"].as_str().unwrap_or("?");
                        let detail = check["detail"].as_str().unwrap_or("");
                        let mark = ["❌", "✅"][ok as usize];
                        state.push_message(format!("{mark} {name}: {detail}"), !ok);
                    }
                } else {
                    state.push_message(format!("doctor: {value}"), false);
                }
                signal_refresh(ctx.refresh_tx, ctx.last_signal, true);
            }
            Ok(_) => {
                state.push_message(format!("{label} 完成"), false);
                signal_refresh(ctx.refresh_tx, ctx.last_signal, true);
            }
            Err(err) => state.push_message(format!("{label} 失败: {err}"), true),
        },
        BackendMsg::Schema(Ok(fields)) => {
            if let Some(settings) = state.settings.as_mut() {
                settings.set_fields(fields);
            }
        }
        BackendMsg::Schema(Err(err)) => {
            let message = format!("加载 schema 失败: {err}");
            if let Some(settings) = state.settings.as_mut() {
                settings.set_error(message);
            } else {
                state.push_message(message, true);
            }
        }
        BackendMsg::ConfigSaved(path, result) => match result {
            Ok(()) => {
                state.push_message(format!("已保存 {path}"), false);
                signal_refresh(ctx.refresh_tx, ctx.last_signal, true);
            }
            Err(err) => {
                state.push_message(format!("保存 {path} 失败: {err}"), true);
                if let Some(settings) = state.settings.as_mut() {
                    settings.set_error(err);
                }
            }
        },
    }
}
fn handle_key(key: KeyEvent, ctx: &mut Ctx) {
    if key.modifiers.contains(Mods::CONTROL) && matches!(key.code, KeyCode::Char('c' | 'C')) {
        ctx.state.should_quit = true;
        return;
    }
    match ctx.state.ui_mode.clone() {
        UiMode::Help => ctx.state.ui_mode = UiMode::Normal,
        UiMode::Settings => handle_settings_key(key, ctx),
        UiMode::Confirm(command, _) => match key.code {
            KeyCode::Enter | KeyCode::Char('y' | 'Y') => {
                ctx.state.ui_mode = UiMode::Normal;
                execute_command(&command, ctx, false);
            }
            KeyCode::Esc | KeyCode::Char('n' | 'N') => ctx.state.ui_mode = UiMode::Normal,
            _ => {}
        },
        UiMode::Normal => handle_normal_key(key, ctx),
    }
}
fn handle_normal_key(key: KeyEvent, ctx: &mut Ctx) {
    match key.code {
        KeyCode::Tab => ctx.state.focus = ctx.state.focus.cycle_next(),
        KeyCode::BackTab => ctx.state.focus = ctx.state.focus.cycle_prev(),
        _ => match ctx.state.focus {
            FocusZone::CommandInput => handle_command_input_key(key, ctx),
            FocusZone::Table => handle_table_key(key, ctx.state),
            FocusZone::Logs => handle_logs_key(key, ctx.state),
        },
    }
}
fn handle_command_input_key(key: KeyEvent, ctx: &mut Ctx) {
    let state = &mut *ctx.state;
    match key.code {
        KeyCode::Char(ch) => {
            state.command_buffer.insert_char(ch);
            state.history_cursor = None;
        }
        KeyCode::Up => {
            if state.command_history.is_empty() {
                return;
            }
            let last = state.command_history.len() - 1;
            let next = state.history_cursor.map_or(last, |i| i.saturating_sub(1));
            state.history_cursor = Some(next);
            let text = state.command_history[next].clone();
            state.command_buffer.set(&text);
        }
        KeyCode::Down => match state.history_cursor {
            Some(index) if index + 1 < state.command_history.len() => {
                state.history_cursor = Some(index + 1);
                let text = state.command_history[index + 1].clone();
                state.command_buffer.set(&text);
            }
            Some(_) => {
                state.history_cursor = None;
                state.command_buffer.clear();
            }
            None => {}
        },
        KeyCode::Enter => {
            let command = state.command_buffer.as_string().trim().to_string();
            state.command_buffer.clear();
            state.history_cursor = None;
            if command.is_empty() {
                return;
            }
            if state.command_history.last().map(String::as_str) != Some(command.as_str()) {
                state.command_history.push(command.clone());
                if state.command_history.len() > 100 {
                    state.command_history.remove(0);
                }
            }
            execute_command(&command, ctx, true);
        }
        KeyCode::Esc => {
            state.command_buffer.clear();
            state.history_cursor = None;
        }
        code => state.command_buffer.handle_key(code),
    }
}
fn handle_table_key(key: KeyEvent, state: &mut AppState) {
    if state.configs.is_empty() {
        return;
    }
    let max_index = state.configs.len() - 1;
    let visible = state.render_info.table_data_rows as usize;
    match key.code {
        KeyCode::Up => state.table_selected = state.table_selected.saturating_sub(1),
        KeyCode::Down => state.table_selected = (state.table_selected + 1).min(max_index),
        KeyCode::PageUp => state.table_selected = state.table_selected.saturating_sub(10),
        KeyCode::PageDown => state.table_selected = (state.table_selected + 10).min(max_index),
        KeyCode::Home => state.table_selected = 0,
        KeyCode::End => state.table_selected = max_index,
        KeyCode::Enter => {
            if let Some(job) = state.selected_job() {
                let owner = job.lease_owner.as_deref().unwrap_or("-");
                let error = [job.error.as_str(), "-"][job.error.is_empty() as usize];
                let info = format!("job={} config={} stage={} status={} attempt={} gen={} owner={owner} error={error}", job.job_id, job.config_key, job.stage, job.status, job.attempt_no, job.generation);
                state.push_message(info, false);
                return;
            }
        }
        _ => return,
    }
    ensure_visible(state.table_selected, &mut state.table_scroll, visible);
}
fn log_max_scroll(state: &AppState) -> usize {
    let visible = state.render_info.logs_area.height.saturating_sub(2) as usize;
    state.filtered_logs().len().saturating_sub(visible)
}
fn scroll_logs(state: &mut AppState, delta: isize) {
    let max_scroll = log_max_scroll(state);
    let auto = state.log_auto_scroll;
    let mut scroll = [state.log_scroll.min(max_scroll), max_scroll][auto as usize];
    if delta < 0 {
        scroll = scroll.saturating_sub(delta.unsigned_abs());
        state.log_auto_scroll = false;
    } else {
        scroll = (scroll + delta as usize).min(max_scroll);
        state.log_auto_scroll = scroll >= max_scroll;
    }
    state.log_scroll = scroll;
}
fn handle_logs_key(key: KeyEvent, state: &mut AppState) {
    let delta = match key.code {
        KeyCode::Up => -1,
        KeyCode::Down => 1,
        KeyCode::PageUp => -10,
        KeyCode::PageDown => 10,
        KeyCode::Home => isize::MIN,
        KeyCode::End => isize::MAX,
        _ => return,
    };
    scroll_logs(state, delta);
}
fn handle_settings_key(key: KeyEvent, ctx: &mut Ctx) {
    let Some(mut settings) = ctx.state.settings.take() else {
        return;
    };
    if settings.editing.is_some() {
        match key.code {
            KeyCode::Enter => {
                if let Some((p, v)) = settings.commit_edit() {
                    send(ctx.action_tx, Action::PutConfig(p, v));
                }
            }
            KeyCode::Esc => settings.cancel_edit(),
            code => {
                if let Some(edit) = settings.editing.as_mut() {
                    edit.2.handle_key(code);
                }
            }
        }
        ctx.state.settings = Some(settings);
        return;
    }
    match key.code {
        KeyCode::Up => settings.move_selection(-1),
        KeyCode::Down => settings.move_selection(1),
        KeyCode::PageUp => settings.move_selection(-10),
        KeyCode::PageDown => settings.move_selection(10),
        KeyCode::Home => settings.selected = 0,
        KeyCode::End => settings.selected = settings.fields.len().saturating_sub(1),
        KeyCode::Enter => settings.start_edit(),
        KeyCode::Char('r' | 'R') => send(ctx.action_tx, Action::ReloadConfig),
        KeyCode::Esc => {
            ctx.state.ui_mode = UiMode::Normal;
            return;
        }
        _ => {}
    }
    ctx.state.settings = Some(settings);
}
fn button_at(info: &RenderInfo, x: u16, y: u16) -> Option<usize> {
    info.buttons
        .iter()
        .find(|(_, rect)| point_in(*rect, x, y))
        .map(|(index, _)| *index)
}
fn handle_mouse(mouse: MouseEvent, ctx: &mut Ctx) {
    if !matches!(ctx.state.ui_mode, UiMode::Normal) {
        return;
    }
    let info = ctx.state.render_info.clone();
    match mouse.kind {
        MouseEventKind::Moved => {
            ctx.state.hovered_button = button_at(&info, mouse.column, mouse.row);
        }
        MouseEventKind::ScrollUp | MouseEventKind::ScrollDown => {
            let up = matches!(mouse.kind, MouseEventKind::ScrollUp);
            let delta = if up { -3 } else { 3 };
            if point_in(info.logs_area, mouse.column, mouse.row) {
                scroll_logs(ctx.state, delta);
            } else if !ctx.state.configs.is_empty() {
                let state = &mut *ctx.state;
                let max = state.configs.len() as isize - 1;
                let next = (state.table_selected as isize + delta).clamp(0, max);
                state.table_selected = next as usize;
                let visible = info.table_data_rows as usize;
                ensure_visible(state.table_selected, &mut state.table_scroll, visible);
            }
        }
        MouseEventKind::Down(MouseButton::Left) => {
            if let Some(index) = button_at(&info, mouse.column, mouse.row) {
                let commands = ["start", "pause", "stop", "settings", "help", "quit"];
                if let Some(command) = commands.get(index) {
                    execute_command(command, ctx, true);
                }
                return;
            }
            let (top, rows) = (info.table_data_top, info.table_data_rows);
            if rows > 0 && mouse.row >= top && mouse.row < top + rows {
                let index = ctx.state.table_scroll + (mouse.row - top) as usize;
                if index < ctx.state.configs.len() {
                    ctx.state.table_selected = index;
                    ctx.state.focus = FocusZone::Table;
                }
                return;
            }
            if point_in(info.logs_area, mouse.column, mouse.row) {
                ctx.state.focus = FocusZone::Logs;
            }
        }
        _ => {}
    }
}
fn execute_command(command: &str, ctx: &mut Ctx, allow_confirm: bool) {
    let parts: Vec<&str> = command.split_whitespace().collect();
    if parts.is_empty() {
        return;
    }
    let name = parts[0].to_lowercase();
    let arg = parts[1..].join(" ");
    let state = &mut *ctx.state;
    let tx = ctx.action_tx;
    match name.as_str() {
        "start" => send(tx, Action::Start),
        "pause" => send(tx, Action::Pause),
        "stop" if allow_confirm => confirm(state, "确认停止流水线？运行中的任务将被取消。", "stop"),
        "stop" => send(tx, Action::Stop),
        "retry" | "cancel" | "reset" => match resolve_job_id(state, &arg) {
            Some(job_id) if name == "reset" && allow_confirm => {
                let prompt = format!("确认重置任务 {job_id} 及其下游？generation 将递增。");
                confirm(state, prompt, format!("reset {job_id}"));
            }
            Some(job_id) => {
                let action = match name.as_str() {
                    "retry" => Action::Retry(job_id),
                    "cancel" => Action::Cancel(job_id),
                    _ => Action::Reset(job_id),
                };
                send(tx, action);
            }
            None => state.push_message("未选择任务：请提供 job_id 或选中表格行", true),
        },
        "doctor" => send(tx, Action::Doctor),
        "status" => {
            let mut lines = vec![format!("引擎: {}", engine_label(&state.engine_status))];
            if let Some(run) = &state.run {
                let text = format!(
                    "批次 {} ({}) 构型数={} 状态={}",
                    run.run_id, run.pipeline_id, run.config_count, run.status
                );
                lines.push(text);
                for (stage, counts) in &run.counts {
                    let parts = counts.iter().map(|(s, c)| format!("{s}={c}"));
                    let summary: Vec<String> = parts.collect();
                    lines.push(format!("  {stage}: {}", summary.join(" ")));
                }
            } else {
                lines.push("暂无批次".into());
            }
            for line in lines {
                state.push_message(line, false);
            }
        }
        "jobs" => {
            let mut lines = Vec::new();
            if arg.is_empty() {
                let mut counts: BTreeMap<&str, usize> = BTreeMap::new();
                for job in &state.jobs {
                    *counts.entry(job.status.as_str()).or_default() += 1;
                }
                if counts.is_empty() {
                    lines.push("暂无任务".to_string());
                } else {
                    let parts = counts.iter().map(|(s, c)| format!("{s}={c}"));
                    let summary: Vec<String> = parts.collect();
                    lines.push(format!("任务统计: {}", summary.join(" ")));
                }
            } else {
                let config = arg.trim();
                for stage in &state.stages {
                    if let Some(job) = state.job_for(config, stage) {
                        let text = format!(
                            "config={} stage={} status={} attempt={} gen={} job={}",
                            config,
                            job.stage,
                            job.status,
                            job.attempt_no,
                            job.generation,
                            job.job_id
                        );
                        lines.push(text);
                    }
                }
            }
            for line in lines {
                state.push_message(line, false);
            }
        }
        "workers" => {
            let mut lines = Vec::new();
            if state.workers.is_empty() {
                lines.push(("暂无 worker 连接记录".to_string(), false));
            }
            for w in &state.workers {
                let online = w.connected;
                let status = ["offline", "online"][online as usize];
                let version = [w.version.as_str(), "-"][w.version.is_empty() as usize];
                let caps = w.capabilities.join(",");
                let text = format!(
                    "{} ({}) {status} caps={caps} max_jobs={} version={version}",
                    w.worker_id, w.hostname, w.max_jobs
                );
                lines.push((text, !online));
            }
            for (line, is_error) in lines {
                state.push_message(line, is_error);
            }
        }
        "settings" => {
            state.settings = Some(SettingsState::default());
            state.ui_mode = UiMode::Settings;
            state.focus = FocusZone::CommandInput;
            send(tx, Action::LoadSchema);
        }
        "help" => state.ui_mode = UiMode::Help,
        "filter" => {
            let trimmed = arg.trim();
            if trimmed.is_empty() || trimmed.eq_ignore_ascii_case("clear") {
                state.log_filter = None;
                state.push_message("已清除日志过滤", false);
            } else {
                state.log_filter = Some(trimmed.to_string());
                state.push_message(format!("日志过滤: {trimmed}"), false);
            }
            state.log_auto_scroll = true;
            state.log_scroll = 0;
        }
        "export" => export_logs(state, &arg),
        "quit" => state.should_quit = true,
        other => state.push_message(format!("未知命令: {other}，输入 help 查看帮助"), true),
    }
    signal_refresh(ctx.refresh_tx, ctx.last_signal, false);
}
fn resolve_job_id(state: &AppState, arg: &str) -> Option<String> {
    let trimmed = arg.trim();
    if !trimmed.is_empty() {
        return Some(trimmed.to_string());
    }
    state.selected_job().map(|job| job.job_id.clone())
}
fn export_logs(state: &mut AppState, arg: &str) {
    let dir = Path::new("logs").join("local").join("exports");
    if let Err(err) = std::fs::create_dir_all(&dir) {
        state.push_message(format!("创建导出目录失败: {err}"), true);
        return;
    }
    let trimmed = arg.trim();
    let name = match trimmed {
        "" => format!("export_{}.log", export_timestamp()),
        _ if trimmed.ends_with(".log") => trimmed.to_string(),
        _ => format!("{trimmed}.log"),
    };
    let path = dir.join(name);
    let mut lines = Vec::new();
    for e in state.filtered_logs() {
        let worker = e.worker_id.as_deref().unwrap_or("-");
        let job = e.job_id.as_deref().unwrap_or("-");
        let stream = [e.stream.as_str(), "stdout"][e.stream.is_empty() as usize];
        let line = format!(
            "[{}][{worker}][{job}][{stream}] {}",
            format_datetime(e.ts),
            e.text
        );
        lines.push(line);
    }
    let mut content = lines.join("\n");
    if !lines.is_empty() {
        content.push('\n');
    }
    match std::fs::write(&path, content) {
        Ok(()) => state.push_message(
            format!("已导出 {} 条日志到 {}", lines.len(), path.display()),
            false,
        ),
        Err(err) => state.push_message(format!("导出失败: {err}"), true),
    }
}
