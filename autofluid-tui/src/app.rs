use std::io;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use crossterm::event::{
    self, Event, KeyCode, KeyEvent, KeyEventKind, KeyModifiers, MouseButton, MouseEvent,
    MouseEventKind,
};
use ratatui::backend::CrosstermBackend;
use ratatui::layout::Rect;
use ratatui::Terminal;
use serde_json::Value;

use crate::api::{ApiClient, ConfigField, LogEntry, StreamEvent};
use crate::settings::{ensure_visible, SettingsState};
use crate::state::{
    export_timestamp, format_datetime, now_epoch, AppState, FocusZone, RenderInfo, Snapshot, UiMode,
};
use crate::ui;

pub enum BackendMsg {
    Snapshot(Result<Snapshot, String>),
    Stream(StreamEvent),
    Action {
        label: String,
        result: Result<Value, String>,
    },
    Schema(Result<Vec<ConfigField>, String>),
    ConfigSaved {
        path: String,
        result: Result<(), String>,
    },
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
    PutConfig { path: String, value: Value },
    ReloadConfig,
}

fn point_in(rect: Rect, x: u16, y: u16) -> bool {
    x >= rect.x && x < rect.x + rect.width && y >= rect.y && y < rect.y + rect.height
}

fn poll_once(client: &ApiClient, log_since: &mut u64) -> Result<Snapshot, String> {
    let state = client.get_state()?;
    let jobs = client.get_jobs()?;
    let workers = client.get_workers()?;
    let logs = client.get_logs(*log_since)?;
    if logs.last_id > *log_since {
        *log_since = logs.last_id;
    }
    Ok(Snapshot {
        state,
        jobs,
        logs,
        workers,
    })
}

fn spawn_poll_thread(
    client: ApiClient,
    stop: Arc<AtomicBool>,
    refresh_rx: Receiver<()>,
    tx: Sender<BackendMsg>,
) {
    thread::spawn(move || {
        let mut log_since = 0u64;
        loop {
            if stop.load(Ordering::Relaxed) {
                break;
            }
            let snapshot = poll_once(&client, &mut log_since);
            if tx.send(BackendMsg::Snapshot(snapshot)).is_err() {
                break;
            }
            match refresh_rx.recv_timeout(Duration::from_millis(1000)) {
                Ok(()) => continue,
                Err(mpsc::RecvTimeoutError::Timeout) => continue,
                Err(mpsc::RecvTimeoutError::Disconnected) => break,
            }
        }
    });
}

fn spawn_sse_thread(client: ApiClient, stop: Arc<AtomicBool>, tx: Sender<BackendMsg>) {
    thread::spawn(move || {
        let mut since = 0u64;
        while !stop.load(Ordering::Relaxed) {
            let since_arg = since;
            client.stream_events(since_arg, &stop, |event| {
                if let StreamEvent::Event(ev) = &event {
                    if ev.id > since {
                        since = ev.id;
                    }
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

fn spawn_action_thread(client: ApiClient, rx: Receiver<Action>, tx: Sender<BackendMsg>) {
    thread::spawn(move || {
        while let Ok(action) = rx.recv() {
            match action {
                Action::Start => {
                    let result = client.start();
                    let _ = tx.send(BackendMsg::Action {
                        label: "start".into(),
                        result,
                    });
                }
                Action::Pause => {
                    let result = client.pause();
                    let _ = tx.send(BackendMsg::Action {
                        label: "pause".into(),
                        result,
                    });
                }
                Action::Stop => {
                    let result = client.stop();
                    let _ = tx.send(BackendMsg::Action {
                        label: "stop".into(),
                        result,
                    });
                }
                Action::Retry(job_id) => {
                    let result = client.retry(&job_id);
                    let _ = tx.send(BackendMsg::Action {
                        label: format!("retry {job_id}"),
                        result,
                    });
                }
                Action::Cancel(job_id) => {
                    let result = client.cancel(&job_id);
                    let _ = tx.send(BackendMsg::Action {
                        label: format!("cancel {job_id}"),
                        result,
                    });
                }
                Action::Reset(job_id) => {
                    let result = client.reset(&job_id);
                    let _ = tx.send(BackendMsg::Action {
                        label: format!("reset {job_id}"),
                        result,
                    });
                }
                Action::Doctor => {
                    let result = client.doctor();
                    let _ = tx.send(BackendMsg::Action {
                        label: "doctor".into(),
                        result,
                    });
                }
                Action::LoadSchema => {
                    let result = client.get_schema();
                    let _ = tx.send(BackendMsg::Schema(result));
                }
                Action::PutConfig { path, value } => {
                    let result = client.put_config_path(&path, &value).map(|_| ());
                    let _ = tx.send(BackendMsg::ConfigSaved { path, result });
                    let result = client.get_schema();
                    let _ = tx.send(BackendMsg::Schema(result));
                }
                Action::ReloadConfig => {
                    let result = client.reload_config();
                    let _ = tx.send(BackendMsg::Action {
                        label: "config reload".into(),
                        result,
                    });
                    let result = client.get_schema();
                    let _ = tx.send(BackendMsg::Schema(result));
                }
            }
        }
    });
}

pub fn run_app(
    terminal: &mut Terminal<CrosstermBackend<io::Stdout>>,
    mut state: AppState,
    client: ApiClient,
) -> io::Result<()> {
    let stop = Arc::new(AtomicBool::new(false));
    let (backend_tx, backend_rx) = mpsc::channel::<BackendMsg>();
    let (refresh_tx, refresh_rx) = mpsc::channel::<()>();
    let (action_tx, action_rx) = mpsc::channel::<Action>();

    spawn_poll_thread(
        client.clone(),
        Arc::clone(&stop),
        refresh_rx,
        backend_tx.clone(),
    );
    spawn_sse_thread(client.clone(), Arc::clone(&stop), backend_tx.clone());
    spawn_action_thread(client, action_rx, backend_tx);

    let mut last_refresh_signal = Instant::now() - Duration::from_secs(1);
    loop {
        let mut info = RenderInfo::default();
        terminal.draw(|frame| {
            info = ui::render(frame, &state);
        })?;
        if matches!(state.ui_mode, UiMode::Normal | UiMode::Confirm { .. }) {
            state.table_scroll = info.table_scroll;
        }
        state.render_info = info;

        while let Ok(message) = backend_rx.try_recv() {
            handle_backend(message, &mut state, &refresh_tx, &mut last_refresh_signal);
        }
        if state.should_quit {
            break;
        }
        if event::poll(Duration::from_millis(80))? {
            match event::read()? {
                Event::Key(key) if key.kind == KeyEventKind::Press => {
                    handle_key(
                        key,
                        &mut state,
                        &action_tx,
                        &refresh_tx,
                        &mut last_refresh_signal,
                    );
                }
                Event::Mouse(mouse) => {
                    handle_mouse(
                        mouse,
                        &mut state,
                        &action_tx,
                        &refresh_tx,
                        &mut last_refresh_signal,
                    );
                }
                _ => {}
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

fn handle_backend(
    message: BackendMsg,
    state: &mut AppState,
    refresh_tx: &Sender<()>,
    last_signal: &mut Instant,
) {
    match message {
        BackendMsg::Snapshot(Ok(snapshot)) => {
            state.apply_snapshot(snapshot);
        }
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
                    let payload = sse.data.get("payload").cloned().unwrap_or(Value::Null);
                    let entry = LogEntry {
                        id: sse.id,
                        ts: sse
                            .data
                            .get("ts")
                            .and_then(Value::as_f64)
                            .unwrap_or_else(now_epoch),
                        job_id: sse
                            .data
                            .get("job_id")
                            .and_then(Value::as_str)
                            .map(str::to_string),
                        worker_id: sse
                            .data
                            .get("worker_id")
                            .and_then(Value::as_str)
                            .map(str::to_string),
                        stream: payload
                            .get("stream")
                            .and_then(Value::as_str)
                            .unwrap_or("stdout")
                            .to_string(),
                        text: payload
                            .get("chunk")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_string(),
                    };
                    state.append_log_entry(entry);
                }
                signal_refresh(refresh_tx, last_signal, false);
            }
            StreamEvent::Disconnected(reason) => {
                state.sse_status = format!("SSE: 重连中 ({reason})");
            }
        },
        BackendMsg::Action { label, result } => match result {
            Ok(value) => {
                if label == "doctor" {
                    if let Some(checks) = value.get("checks").and_then(Value::as_array) {
                        for check in checks {
                            let ok = check.get("ok").and_then(Value::as_bool).unwrap_or(false);
                            let name = check.get("name").and_then(Value::as_str).unwrap_or("?");
                            let detail = check.get("detail").and_then(Value::as_str).unwrap_or("");
                            state.push_message(
                                format!("{} {}: {}", if ok { "✅" } else { "❌" }, name, detail),
                                !ok,
                            );
                        }
                    } else {
                        state.push_message(format!("doctor: {value}"), false);
                    }
                } else {
                    state.push_message(format!("{label} 完成"), false);
                }
                signal_refresh(refresh_tx, last_signal, true);
            }
            Err(err) => {
                state.push_message(format!("{label} 失败: {err}"), true);
            }
        },
        BackendMsg::Schema(Ok(fields)) => {
            if let Some(settings) = state.settings.as_mut() {
                settings.set_fields(fields);
            }
        }
        BackendMsg::Schema(Err(err)) => {
            if let Some(settings) = state.settings.as_mut() {
                settings.set_error(format!("加载 schema 失败: {err}"));
            } else {
                state.push_message(format!("加载 schema 失败: {err}"), true);
            }
        }
        BackendMsg::ConfigSaved { path, result } => match result {
            Ok(()) => {
                state.push_message(format!("已保存 {path}"), false);
                signal_refresh(refresh_tx, last_signal, true);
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

fn handle_key(
    key: KeyEvent,
    state: &mut AppState,
    action_tx: &Sender<Action>,
    refresh_tx: &Sender<()>,
    last_signal: &mut Instant,
) {
    if key.modifiers.contains(KeyModifiers::CONTROL)
        && matches!(key.code, KeyCode::Char('c') | KeyCode::Char('C'))
    {
        state.should_quit = true;
        return;
    }
    match state.ui_mode.clone() {
        UiMode::Help => {
            state.ui_mode = UiMode::Normal;
        }
        UiMode::Settings => handle_settings_key(key, state, action_tx),
        UiMode::Confirm { command, .. } => match key.code {
            KeyCode::Enter | KeyCode::Char('y') | KeyCode::Char('Y') => {
                state.ui_mode = UiMode::Normal;
                execute_command(&command, state, action_tx, refresh_tx, last_signal, false);
            }
            KeyCode::Esc | KeyCode::Char('n') | KeyCode::Char('N') => {
                state.ui_mode = UiMode::Normal;
            }
            _ => {}
        },
        UiMode::Normal => handle_normal_key(key, state, action_tx, refresh_tx, last_signal),
    }
}

fn handle_normal_key(
    key: KeyEvent,
    state: &mut AppState,
    action_tx: &Sender<Action>,
    refresh_tx: &Sender<()>,
    last_signal: &mut Instant,
) {
    match key.code {
        KeyCode::Tab => {
            state.focus = state.focus.cycle_next();
            return;
        }
        KeyCode::BackTab => {
            state.focus = state.focus.cycle_prev();
            return;
        }
        _ => {}
    }
    match state.focus {
        FocusZone::CommandInput => {
            handle_command_input_key(key, state, action_tx, refresh_tx, last_signal)
        }
        FocusZone::Table => handle_table_key(key, state),
        FocusZone::Logs => handle_logs_key(key, state),
    }
}

fn handle_command_input_key(
    key: KeyEvent,
    state: &mut AppState,
    action_tx: &Sender<Action>,
    refresh_tx: &Sender<()>,
    last_signal: &mut Instant,
) {
    match key.code {
        KeyCode::Char(ch) => {
            state.command_buffer.insert_char(ch);
            state.history_cursor = None;
        }
        KeyCode::Backspace => state.command_buffer.backspace(),
        KeyCode::Delete => state.command_buffer.delete(),
        KeyCode::Left => state.command_buffer.move_left(),
        KeyCode::Right => state.command_buffer.move_right(),
        KeyCode::Home => state.command_buffer.home(),
        KeyCode::End => state.command_buffer.end(),
        KeyCode::Up => {
            if state.command_history.is_empty() {
                return;
            }
            let next = match state.history_cursor {
                None => state.command_history.len() - 1,
                Some(index) => index.saturating_sub(1),
            };
            state.history_cursor = Some(next);
            let text = state.command_history[next].clone();
            state.command_buffer.set(&text);
        }
        KeyCode::Down => match state.history_cursor {
            Some(index) if index + 1 < state.command_history.len() => {
                let next = index + 1;
                state.history_cursor = Some(next);
                let text = state.command_history[next].clone();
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
            execute_command(&command, state, action_tx, refresh_tx, last_signal, true);
        }
        KeyCode::Esc => {
            state.command_buffer.clear();
            state.history_cursor = None;
        }
        _ => {}
    }
}

fn handle_table_key(key: KeyEvent, state: &mut AppState) {
    if state.configs.is_empty() {
        return;
    }
    let visible = state.render_info.table_data_rows as usize;
    let max_index = state.configs.len() - 1;
    match key.code {
        KeyCode::Up => state.table_selected = state.table_selected.saturating_sub(1),
        KeyCode::Down => state.table_selected = (state.table_selected + 1).min(max_index),
        KeyCode::PageUp => state.table_selected = state.table_selected.saturating_sub(10),
        KeyCode::PageDown => state.table_selected = (state.table_selected + 10).min(max_index),
        KeyCode::Home => state.table_selected = 0,
        KeyCode::End => state.table_selected = max_index,
        KeyCode::Enter => {
            if let Some(job) = state.selected_job() {
                let info = format!(
                    "job={} config={} stage={} status={} attempt={} gen={} owner={} error={}",
                    job.job_id,
                    job.config_key,
                    job.stage,
                    job.status,
                    job.attempt_no,
                    job.generation,
                    job.lease_owner.as_deref().unwrap_or("-"),
                    if job.error.is_empty() {
                        "-"
                    } else {
                        job.error.as_str()
                    }
                );
                state.push_message(info, false);
                return;
            }
        }
        _ => return,
    }
    ensure_visible(state.table_selected, &mut state.table_scroll, visible);
}

fn handle_logs_key(key: KeyEvent, state: &mut AppState) {
    let visible = state.render_info.logs_area.height.saturating_sub(2) as usize;
    let total = state.filtered_logs().len();
    let max_scroll = total.saturating_sub(visible);
    let mut scroll = if state.log_auto_scroll {
        max_scroll
    } else {
        state.log_scroll.min(max_scroll)
    };
    match key.code {
        KeyCode::Up => {
            scroll = scroll.saturating_sub(1);
            state.log_auto_scroll = false;
        }
        KeyCode::Down => {
            scroll = (scroll + 1).min(max_scroll);
            if scroll >= max_scroll {
                state.log_auto_scroll = true;
            }
        }
        KeyCode::PageUp => {
            scroll = scroll.saturating_sub(10);
            state.log_auto_scroll = false;
        }
        KeyCode::PageDown => {
            scroll = (scroll + 10).min(max_scroll);
            if scroll >= max_scroll {
                state.log_auto_scroll = true;
            }
        }
        KeyCode::Home => {
            scroll = 0;
            state.log_auto_scroll = false;
        }
        KeyCode::End => {
            scroll = max_scroll;
            state.log_auto_scroll = true;
        }
        _ => return,
    }
    state.log_scroll = scroll;
}

fn handle_settings_key(key: KeyEvent, state: &mut AppState, action_tx: &Sender<Action>) {
    let editing = state
        .settings
        .as_ref()
        .map(|settings| settings.editing.is_some())
        .unwrap_or(false);
    if editing {
        match key.code {
            KeyCode::Enter => {
                if let Some(settings) = state.settings.as_mut() {
                    if let Some((path, value)) = settings.commit_edit() {
                        let _ = action_tx.send(Action::PutConfig { path, value });
                    }
                }
            }
            KeyCode::Esc => {
                if let Some(settings) = state.settings.as_mut() {
                    settings.cancel_edit();
                }
            }
            KeyCode::Char(ch) => {
                if let Some(edit) = state
                    .settings
                    .as_mut()
                    .and_then(|settings| settings.editing.as_mut())
                {
                    edit.buffer.insert_char(ch);
                }
            }
            KeyCode::Backspace => {
                if let Some(edit) = state
                    .settings
                    .as_mut()
                    .and_then(|settings| settings.editing.as_mut())
                {
                    edit.buffer.backspace();
                }
            }
            KeyCode::Delete => {
                if let Some(edit) = state
                    .settings
                    .as_mut()
                    .and_then(|settings| settings.editing.as_mut())
                {
                    edit.buffer.delete();
                }
            }
            KeyCode::Left => {
                if let Some(edit) = state
                    .settings
                    .as_mut()
                    .and_then(|settings| settings.editing.as_mut())
                {
                    edit.buffer.move_left();
                }
            }
            KeyCode::Right => {
                if let Some(edit) = state
                    .settings
                    .as_mut()
                    .and_then(|settings| settings.editing.as_mut())
                {
                    edit.buffer.move_right();
                }
            }
            KeyCode::Home => {
                if let Some(edit) = state
                    .settings
                    .as_mut()
                    .and_then(|settings| settings.editing.as_mut())
                {
                    edit.buffer.home();
                }
            }
            KeyCode::End => {
                if let Some(edit) = state
                    .settings
                    .as_mut()
                    .and_then(|settings| settings.editing.as_mut())
                {
                    edit.buffer.end();
                }
            }
            _ => {}
        }
        return;
    }
    match key.code {
        KeyCode::Up => {
            if let Some(settings) = state.settings.as_mut() {
                settings.move_selection(-1);
            }
        }
        KeyCode::Down => {
            if let Some(settings) = state.settings.as_mut() {
                settings.move_selection(1);
            }
        }
        KeyCode::PageUp => {
            if let Some(settings) = state.settings.as_mut() {
                settings.move_selection(-10);
            }
        }
        KeyCode::PageDown => {
            if let Some(settings) = state.settings.as_mut() {
                settings.move_selection(10);
            }
        }
        KeyCode::Home => {
            if let Some(settings) = state.settings.as_mut() {
                settings.selected = 0;
            }
        }
        KeyCode::End => {
            if let Some(settings) = state.settings.as_mut() {
                let last = settings.fields.len().saturating_sub(1);
                settings.selected = last;
            }
        }
        KeyCode::Enter => {
            if let Some(settings) = state.settings.as_mut() {
                settings.start_edit();
            }
        }
        KeyCode::Char('r') | KeyCode::Char('R') => {
            let _ = action_tx.send(Action::ReloadConfig);
        }
        KeyCode::Esc => {
            state.settings = None;
            state.ui_mode = UiMode::Normal;
        }
        _ => {}
    }
}

fn handle_mouse(
    mouse: MouseEvent,
    state: &mut AppState,
    action_tx: &Sender<Action>,
    refresh_tx: &Sender<()>,
    last_signal: &mut Instant,
) {
    if !matches!(state.ui_mode, UiMode::Normal) {
        return;
    }
    match mouse.kind {
        MouseEventKind::Moved => {
            state.hovered_button = state
                .render_info
                .buttons
                .iter()
                .find(|(_, rect)| point_in(*rect, mouse.column, mouse.row))
                .map(|(index, _)| *index);
        }
        MouseEventKind::ScrollUp | MouseEventKind::ScrollDown => {
            let delta = if matches!(mouse.kind, MouseEventKind::ScrollUp) {
                -3isize
            } else {
                3isize
            };
            if point_in(state.render_info.logs_area, mouse.column, mouse.row) {
                let visible = state.render_info.logs_area.height.saturating_sub(2) as usize;
                let total = state.filtered_logs().len();
                let max_scroll = total.saturating_sub(visible);
                let mut scroll = if state.log_auto_scroll {
                    max_scroll
                } else {
                    state.log_scroll.min(max_scroll)
                };
                if delta < 0 {
                    scroll = scroll.saturating_sub((-delta) as usize);
                    state.log_auto_scroll = false;
                } else {
                    scroll = (scroll + delta as usize).min(max_scroll);
                    if scroll >= max_scroll {
                        state.log_auto_scroll = true;
                    }
                }
                state.log_scroll = scroll;
            } else if !state.configs.is_empty() {
                let max_index = state.configs.len() as isize - 1;
                let next = (state.table_selected as isize + delta).clamp(0, max_index);
                state.table_selected = next as usize;
                let visible = state.render_info.table_data_rows as usize;
                ensure_visible(state.table_selected, &mut state.table_scroll, visible);
            }
        }
        MouseEventKind::Down(MouseButton::Left) => {
            if let Some((index, _)) = state
                .render_info
                .buttons
                .iter()
                .find(|(_, rect)| point_in(*rect, mouse.column, mouse.row))
            {
                let command = match index {
                    0 => "start",
                    1 => "pause",
                    2 => "stop",
                    3 => "settings",
                    4 => "help",
                    5 => "quit",
                    _ => return,
                };
                execute_command(command, state, action_tx, refresh_tx, last_signal, true);
                return;
            }
            let top = state.render_info.table_data_top;
            let rows = state.render_info.table_data_rows;
            if rows > 0 && mouse.row >= top && mouse.row < top + rows {
                let index = state.table_scroll + (mouse.row - top) as usize;
                if index < state.configs.len() {
                    state.table_selected = index;
                    state.focus = FocusZone::Table;
                }
                return;
            }
            if point_in(state.render_info.logs_area, mouse.column, mouse.row) {
                state.focus = FocusZone::Logs;
            }
        }
        _ => {}
    }
}

fn execute_command(
    command: &str,
    state: &mut AppState,
    action_tx: &Sender<Action>,
    refresh_tx: &Sender<()>,
    last_signal: &mut Instant,
    allow_confirm: bool,
) {
    let parts: Vec<&str> = command.split_whitespace().collect();
    if parts.is_empty() {
        return;
    }
    let name = parts[0].to_lowercase();
    let arg = parts[1..].join(" ");
    match name.as_str() {
        "start" => {
            let _ = action_tx.send(Action::Start);
        }
        "pause" => {
            let _ = action_tx.send(Action::Pause);
        }
        "stop" => {
            if allow_confirm {
                state.ui_mode = UiMode::Confirm {
                    prompt: "确认停止流水线？运行中的任务将被取消。".into(),
                    command: "stop".into(),
                };
            } else {
                let _ = action_tx.send(Action::Stop);
            }
        }
        "retry" => match resolve_job_id(state, &arg) {
            Some(job_id) => {
                let _ = action_tx.send(Action::Retry(job_id));
            }
            None => state.push_message("未选择任务：请提供 job_id 或选中表格行", true),
        },
        "cancel" => match resolve_job_id(state, &arg) {
            Some(job_id) => {
                let _ = action_tx.send(Action::Cancel(job_id));
            }
            None => state.push_message("未选择任务：请提供 job_id 或选中表格行", true),
        },
        "reset" => match resolve_job_id(state, &arg) {
            Some(job_id) => {
                if allow_confirm {
                    state.ui_mode = UiMode::Confirm {
                        prompt: format!("确认重置任务 {job_id} 及其下游？generation 将递增。"),
                        command: format!("reset {job_id}"),
                    };
                } else {
                    let _ = action_tx.send(Action::Reset(job_id));
                }
            }
            None => state.push_message("未选择任务：请提供 job_id 或选中表格行", true),
        },
        "doctor" => {
            let _ = action_tx.send(Action::Doctor);
        }
        "status" => {
            let mut lines = vec![format!(
                "引擎: {}",
                crate::state::engine_label(&state.engine_status)
            )];
            match &state.run {
                Some(run) => {
                    lines.push(format!(
                        "批次 {} ({}) 构型数={} 状态={}",
                        run.run_id, run.pipeline_id, run.config_count, run.status
                    ));
                    for (stage, counts) in &run.counts {
                        let summary: Vec<String> = counts
                            .iter()
                            .map(|(status, count)| format!("{status}={count}"))
                            .collect();
                        lines.push(format!("  {stage}: {}", summary.join(" ")));
                    }
                }
                None => lines.push("暂无批次".into()),
            }
            for line in lines {
                state.push_message(line, false);
            }
        }
        "jobs" => {
            let mut lines: Vec<(String, bool)> = Vec::new();
            if !arg.is_empty() {
                let config = arg.trim();
                for stage in &state.stages {
                    if let Some(job) = state.job_for(config, stage) {
                        lines.push((
                            format!(
                                "config={} stage={} status={} attempt={} gen={} job={}",
                                config,
                                job.stage,
                                job.status,
                                job.attempt_no,
                                job.generation,
                                job.job_id
                            ),
                            false,
                        ));
                    }
                }
            } else {
                let mut counts: std::collections::BTreeMap<&str, usize> =
                    std::collections::BTreeMap::new();
                for job in &state.jobs {
                    *counts.entry(job.status.as_str()).or_default() += 1;
                }
                if counts.is_empty() {
                    lines.push(("暂无任务".into(), false));
                } else {
                    let summary: Vec<String> = counts
                        .iter()
                        .map(|(status, count)| format!("{status}={count}"))
                        .collect();
                    lines.push((format!("任务统计: {}", summary.join(" ")), false));
                }
            }
            for (line, is_error) in lines {
                state.push_message(line, is_error);
            }
        }
        "workers" => {
            let mut lines: Vec<(String, bool)> = Vec::new();
            if state.workers.is_empty() {
                lines.push(("暂无 worker 连接记录".into(), false));
            }
            for worker in &state.workers {
                lines.push((
                    format!(
                        "{} ({}) {} caps={} max_jobs={} version={}",
                        worker.worker_id,
                        worker.hostname,
                        if worker.connected {
                            "online"
                        } else {
                            "offline"
                        },
                        worker.capabilities.join(","),
                        worker.max_jobs,
                        if worker.version.is_empty() {
                            "-"
                        } else {
                            &worker.version
                        }
                    ),
                    !worker.connected,
                ));
            }
            for (line, is_error) in lines {
                state.push_message(line, is_error);
            }
        }
        "settings" => {
            state.settings = Some(SettingsState::new());
            state.ui_mode = UiMode::Settings;
            state.focus = FocusZone::CommandInput;
            let _ = action_tx.send(Action::LoadSchema);
        }
        "help" => {
            state.ui_mode = UiMode::Help;
        }
        "filter" => {
            if arg.trim().is_empty() || arg.trim().eq_ignore_ascii_case("clear") {
                state.log_filter = None;
                state.push_message("已清除日志过滤", false);
            } else {
                state.log_filter = Some(arg.trim().to_string());
                state.push_message(format!("日志过滤: {}", arg.trim()), false);
            }
            state.log_auto_scroll = true;
            state.log_scroll = 0;
        }
        "export" => {
            export_logs(state, &arg);
        }
        "quit" => {
            state.should_quit = true;
        }
        other => {
            state.push_message(format!("未知命令: {other}，输入 help 查看帮助"), true);
        }
    }
    signal_refresh(refresh_tx, last_signal, false);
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
    let name = if arg.trim().is_empty() {
        format!("export_{}.log", export_timestamp())
    } else if arg.trim().ends_with(".log") {
        arg.trim().to_string()
    } else {
        format!("{}.log", arg.trim())
    };
    let path = dir.join(name);
    let mut lines: Vec<String> = Vec::new();
    for entry in state.filtered_logs() {
        lines.push(format!(
            "[{}][{}][{}][{}] {}",
            format_datetime(entry.ts),
            entry.worker_id.as_deref().unwrap_or("-"),
            entry.job_id.as_deref().unwrap_or("-"),
            if entry.stream.is_empty() {
                "stdout"
            } else {
                &entry.stream
            },
            entry.text
        ));
    }
    let content = if lines.is_empty() {
        String::new()
    } else {
        format!("{}\n", lines.join("\n"))
    };
    match std::fs::write(&path, content) {
        Ok(()) => state.push_message(
            format!("已导出 {} 条日志到 {}", lines.len(), path.display()),
            false,
        ),
        Err(err) => state.push_message(format!("导出失败: {err}"), true),
    }
}
