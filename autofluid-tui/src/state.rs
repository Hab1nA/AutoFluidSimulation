use std::collections::HashMap;
use std::time::{SystemTime, UNIX_EPOCH};

use ratatui::layout::Rect;
use ratatui::style::Color;

use crate::api::{JobView, LogEntry, LogsResponse, RunInfo, StateResponse, WorkerView};
use crate::settings::SettingsState;
use crate::textbuf::TextBuffer;

pub const HELP_TEXT: &str = "\
命令:
  start / pause / stop              启动、暂停、停止流水线
  status / jobs / workers           查看本地缓存的状态与 Worker
  retry [job_id]                    重试失败/取消任务 (默认选中行)
  cancel [job_id]                   取消任务及下游 (默认选中行)
  reset [job_id]                    重置任务及下游并递增 generation (默认选中行)
  doctor                            调用 daemon 自检
  settings                          打开 schema 驱动的配置编辑页
  filter <text> | filter clear      过滤任务日志
  export [filename]                 导出当前过滤后的日志到 logs/local/exports/
  help                              显示本帮助
  quit                              退出 TUI (daemon 继续运行)

快捷键:
  Tab / Shift+Tab                   切换焦点 (命令 / 表格 / 日志)
  ↑ ↓ PgUp PgDn Home End            滚动当前焦点区域
  Enter                             执行命令 / 进入设置编辑
  Esc                               关闭弹层 / 清空输入
  Ctrl+C                            退出 TUI
  鼠标: 点击按钮、表格行；滚轮滚动表格/日志";
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum FocusZone {
    #[default]
    CommandInput,
    Table,
    Logs,
}

impl FocusZone {
    pub fn cycle_next(self) -> Self {
        match self {
            FocusZone::CommandInput => FocusZone::Table,
            FocusZone::Table => FocusZone::Logs,
            FocusZone::Logs => FocusZone::CommandInput,
        }
    }

    pub fn cycle_prev(self) -> Self {
        match self {
            FocusZone::CommandInput => FocusZone::Logs,
            FocusZone::Table => FocusZone::CommandInput,
            FocusZone::Logs => FocusZone::Table,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub enum UiMode {
    #[default]
    Normal,
    Help,
    Settings,
    Confirm {
        prompt: String,
        command: String,
    },
}

#[derive(Debug, Clone)]
pub struct StatusMessage {
    pub ts: f64,
    pub text: String,
    pub is_error: bool,
}

#[derive(Debug, Clone, Default)]
pub struct Snapshot {
    pub state: StateResponse,
    pub jobs: Vec<JobView>,
    pub logs: LogsResponse,
    pub workers: Vec<WorkerView>,
}

#[derive(Debug, Clone, Default)]
pub struct RenderInfo {
    pub buttons: Vec<(usize, Rect)>,
    pub table_data_top: u16,
    pub table_data_rows: u16,
    pub table_scroll: usize,
    pub logs_area: Rect,
}

pub struct AppState {
    pub api_url: String,
    pub connected: bool,
    pub connection_error: Option<String>,
    pub engine_status: String,
    pub run: Option<RunInfo>,
    pub workers: Vec<WorkerView>,
    pub jobs: Vec<JobView>,
    job_index: HashMap<(String, String), usize>,
    pub configs: Vec<String>,
    pub stages: Vec<String>,
    pub logs: Vec<LogEntry>,
    pub last_log_id: u64,
    pub log_filter: Option<String>,
    pub messages: Vec<StatusMessage>,
    pub focus: FocusZone,
    pub ui_mode: UiMode,
    pub command_buffer: TextBuffer,
    pub command_history: Vec<String>,
    pub history_cursor: Option<usize>,
    pub table_selected: usize,
    pub table_scroll: usize,
    pub log_scroll: usize,
    pub log_auto_scroll: bool,
    pub settings: Option<SettingsState>,
    pub sse_status: String,
    pub should_quit: bool,
    pub hovered_button: Option<usize>,
    pub render_info: RenderInfo,
}

impl AppState {
    pub fn new(api_url: String) -> Self {
        Self {
            api_url,
            connected: false,
            connection_error: None,
            engine_status: "idle".to_string(),
            run: None,
            workers: Vec::new(),
            jobs: Vec::new(),
            job_index: HashMap::new(),
            configs: Vec::new(),
            stages: Vec::new(),
            logs: Vec::new(),
            last_log_id: 0,
            log_filter: None,
            messages: Vec::new(),
            focus: FocusZone::CommandInput,
            ui_mode: UiMode::Normal,
            command_buffer: TextBuffer::new(),
            command_history: Vec::new(),
            history_cursor: None,
            table_selected: 0,
            table_scroll: 0,
            log_scroll: 0,
            log_auto_scroll: true,
            settings: None,
            sse_status: "SSE: 连接中".to_string(),
            should_quit: false,
            hovered_button: None,
            render_info: RenderInfo::default(),
        }
    }

    pub fn apply_snapshot(&mut self, snapshot: Snapshot) {
        self.connected = true;
        self.connection_error = None;
        self.engine_status = snapshot.state.engine_status;
        self.run = snapshot.state.run;
        self.workers = snapshot.workers;
        self.rebuild_jobs(snapshot.jobs);
        self.append_logs(snapshot.logs.entries);
    }

    pub fn rebuild_jobs(&mut self, jobs: Vec<JobView>) {
        self.configs.clear();
        self.stages.clear();
        self.job_index.clear();
        for (index, job) in jobs.iter().enumerate() {
            if !self.configs.contains(&job.config_key) {
                self.configs.push(job.config_key.clone());
            }
            if !self.stages.contains(&job.stage) {
                self.stages.push(job.stage.clone());
            }
            self.job_index
                .insert((job.config_key.clone(), job.stage.clone()), index);
        }
        self.jobs = jobs;
        if self.configs.is_empty() {
            self.table_selected = 0;
        } else if self.table_selected >= self.configs.len() {
            self.table_selected = self.configs.len() - 1;
        }
        if self.table_scroll > self.table_selected {
            self.table_scroll = self.table_selected;
        }
    }

    pub fn append_logs(&mut self, entries: Vec<LogEntry>) {
        for entry in entries {
            self.append_log_entry(entry);
        }
    }

    pub fn append_log_entry(&mut self, entry: LogEntry) {
        if entry.id != 0 && entry.id <= self.last_log_id {
            return;
        }
        if entry.id > self.last_log_id {
            self.last_log_id = entry.id;
        }
        self.logs.push(entry);
        let max_logs = 5000usize;
        if self.logs.len() > max_logs {
            let overflow = self.logs.len() - max_logs;
            self.logs.drain(0..overflow);
            if self.log_scroll >= overflow {
                self.log_scroll -= overflow;
            } else {
                self.log_scroll = 0;
            }
        }
    }

    pub fn push_message(&mut self, text: impl Into<String>, is_error: bool) {
        self.messages.push(StatusMessage {
            ts: now_epoch(),
            text: text.into(),
            is_error,
        });
        let max_messages = 300usize;
        if self.messages.len() > max_messages {
            let overflow = self.messages.len() - max_messages;
            self.messages.drain(0..overflow);
        }
    }

    pub fn job_for(&self, config: &str, stage: &str) -> Option<&JobView> {
        self.job_index
            .get(&(config.to_string(), stage.to_string()))
            .and_then(|index| self.jobs.get(*index))
    }

    pub fn selected_config(&self) -> Option<&str> {
        self.configs.get(self.table_selected).map(String::as_str)
    }

    pub fn selected_job(&self) -> Option<&JobView> {
        let config = self.selected_config()?;
        let mut fallback: Option<&JobView> = None;
        for stage in &self.stages {
            if let Some(job) = self.job_for(config, stage) {
                if fallback.is_none() {
                    fallback = Some(job);
                }
                if job.status != "succeeded" {
                    return Some(job);
                }
            }
        }
        fallback
    }

    pub fn filtered_logs(&self) -> Vec<&LogEntry> {
        let needle = self
            .log_filter
            .as_ref()
            .map(|value| value.to_lowercase())
            .filter(|value| !value.is_empty());
        self.logs
            .iter()
            .filter(|entry| match &needle {
                None => true,
                Some(needle) => {
                    entry.text.to_lowercase().contains(needle)
                        || entry
                            .job_id
                            .as_deref()
                            .unwrap_or("")
                            .to_lowercase()
                            .contains(needle)
                        || entry
                            .worker_id
                            .as_deref()
                            .unwrap_or("")
                            .to_lowercase()
                            .contains(needle)
                        || entry.stream.to_lowercase().contains(needle)
                }
            })
            .collect()
    }

    pub fn info_line(&self) -> String {
        let engine = engine_label(&self.engine_status);
        let run_text = match &self.run {
            Some(run) => {
                let short_id: String = run.run_id.chars().take(8).collect();
                format!(
                    "批次 {} {} ({} 构型)",
                    short_id,
                    run_status_label(&run.status),
                    run.config_count
                )
            }
            None => "批次 -".to_string(),
        };
        let connection = if self.connected {
            "● 已连接"
        } else {
            "○ 未连接"
        };
        let filter = match &self.log_filter {
            Some(value) => format!(" │ 过滤: {}", value),
            None => String::new(),
        };
        format!(
            "引擎: {} │ {} │ Worker: {}/{} │ 日志: {}{} │ {} │ {}",
            engine,
            run_text,
            self.workers.iter().filter(|w| w.connected).count(),
            self.workers.len(),
            self.logs.len(),
            filter,
            connection,
            self.sse_status
        )
    }
}

pub fn status_icon(status: &str) -> &'static str {
    match status {
        "succeeded" | "Completed" => "✅",
        "running" | "Running" => "⏳",
        "pending" | "Waiting" => "🕐",
        "failed" | "Error" => "❌",
        "cancelled" | "Paused" => "⏹",
        "retrying" | "Retrying" => "🔄",
        _ => "?",
    }
}

pub fn status_color(status: &str) -> Color {
    match status {
        "succeeded" | "Completed" => Color::Green,
        "running" | "Running" => Color::Yellow,
        "pending" | "Waiting" => Color::DarkGray,
        "failed" | "Error" => Color::Red,
        "cancelled" | "Paused" => Color::Magenta,
        "retrying" | "Retrying" => Color::LightRed,
        _ => Color::White,
    }
}

pub fn status_label(status: &str) -> &'static str {
    match status {
        "succeeded" => "完成",
        "running" => "运行",
        "pending" => "等待",
        "failed" => "失败",
        "cancelled" => "取消",
        _ => "未知",
    }
}

pub fn stage_display_name(stage: &str) -> &str {
    match stage {
        "sw" => "SW导出",
        "sc" => "SC转换",
        "transfer" => "传输",
        "meshing" => "网格",
        "solver" => "求解",
        "postprocess" => "后处理",
        other => other,
    }
}

pub fn engine_label(status: &str) -> &'static str {
    match status {
        "running" => "运行中",
        "paused" => "已暂停",
        "idle" | "stopped" => "已停止",
        _ => "未知",
    }
}

pub fn run_status_label(status: &str) -> &'static str {
    match status {
        "active" => "进行中",
        "completed" => "已完成",
        "failed" => "失败",
        "cancelled" => "已取消",
        _ => "未知",
    }
}

pub fn now_epoch() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_secs_f64())
        .unwrap_or(0.0)
}

fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let year = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let month = (if mp < 10 { mp + 3 } else { mp - 9 }) as u32;
    (if month <= 2 { year + 1 } else { year }, month, day)
}

/// Convert a Unix timestamp (seconds) to UTC calendar parts.
pub fn unix_to_utc(secs: f64) -> (i64, u32, u32, u32, u32, u32) {
    let total = secs.floor() as i64;
    let days = total.div_euclid(86_400);
    let rem = total.rem_euclid(86_400);
    let (year, month, day) = civil_from_days(days);
    (
        year,
        month,
        day,
        (rem / 3600) as u32,
        ((rem % 3600) / 60) as u32,
        (rem % 60) as u32,
    )
}

pub fn format_hms(ts: f64) -> String {
    let (_, _, _, hour, minute, second) = unix_to_utc(ts);
    format!("{hour:02}:{minute:02}:{second:02}")
}

pub fn format_datetime(ts: f64) -> String {
    let (year, month, day, hour, minute, second) = unix_to_utc(ts);
    format!("{year:04}-{month:02}-{day:02} {hour:02}:{minute:02}:{second:02}")
}

pub fn export_timestamp() -> String {
    let (year, month, day, hour, minute, second) = unix_to_utc(now_epoch());
    format!("{year:04}{month:02}{day:02}_{hour:02}{minute:02}{second:02}")
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::api::StateResponse;

    fn sample_snapshot() -> Snapshot {
        Snapshot {
            state: StateResponse {
                engine_status: "running".into(),
                ..StateResponse::default()
            },
            jobs: vec![
                JobView {
                    job_id: "j1".into(),
                    config_key: "1".into(),
                    stage: "sw".into(),
                    status: "succeeded".into(),
                    ..JobView::default()
                },
                JobView {
                    job_id: "j2".into(),
                    config_key: "1".into(),
                    stage: "sc".into(),
                    status: "running".into(),
                    ..JobView::default()
                },
                JobView {
                    job_id: "j3".into(),
                    config_key: "2".into(),
                    stage: "sw".into(),
                    status: "pending".into(),
                    ..JobView::default()
                },
            ],
            logs: LogsResponse {
                entries: vec![
                    LogEntry {
                        id: 1,
                        text: "first".into(),
                        ..LogEntry::default()
                    },
                    LogEntry {
                        id: 2,
                        text: "second".into(),
                        worker_id: Some("w1".into()),
                        ..LogEntry::default()
                    },
                ],
                last_id: 2,
            },
            workers: vec![WorkerView {
                worker_id: "w1".into(),
                connected: true,
                ..WorkerView::default()
            }],
        }
    }

    #[test]
    fn snapshot_builds_table_and_dedupes_logs() {
        let mut state = AppState::new("http://x".into());
        state.apply_snapshot(sample_snapshot());
        assert_eq!(state.configs, vec!["1", "2"]);
        assert_eq!(state.stages, vec!["sw", "sc"]);
        assert_eq!(state.job_for("1", "sc").expect("job").job_id, "j2");
        assert_eq!(state.logs.len(), 2);
        assert_eq!(state.last_log_id, 2);
        // Re-applying the same logs must not duplicate entries.
        state.append_log_entry(LogEntry {
            id: 2,
            text: "second".into(),
            ..LogEntry::default()
        });
        state.append_log_entry(LogEntry {
            id: 3,
            text: "third".into(),
            ..LogEntry::default()
        });
        assert_eq!(state.logs.len(), 3);
        assert_eq!(state.last_log_id, 3);
        assert!(state.connected);
    }

    #[test]
    fn selected_job_prefers_non_succeeded_stage() {
        let mut state = AppState::new("http://x".into());
        state.apply_snapshot(sample_snapshot());
        assert_eq!(state.selected_job().expect("job").job_id, "j2");
        state.table_selected = 1;
        assert_eq!(state.selected_job().expect("job").job_id, "j3");
    }

    #[test]
    fn log_filter_matches_text_and_worker() {
        let mut state = AppState::new("http://x".into());
        state.apply_snapshot(sample_snapshot());
        state.log_filter = Some("w1".into());
        assert_eq!(state.filtered_logs().len(), 1);
        assert_eq!(state.filtered_logs()[0].text, "second");
        state.log_filter = Some("FIRST".into());
        assert_eq!(state.filtered_logs().len(), 1);
        state.log_filter = None;
        assert_eq!(state.filtered_logs().len(), 2);
    }

    #[test]
    fn status_and_stage_mapping() {
        assert_eq!(status_icon("succeeded"), "✅");
        assert_eq!(status_icon("failed"), "❌");
        assert_eq!(status_label("running"), "运行");
        assert_eq!(stage_display_name("meshing"), "网格");
        assert_eq!(engine_label("paused"), "已暂停");
        assert_eq!(run_status_label("completed"), "已完成");
    }

    #[test]
    fn utc_formatting_is_correct() {
        // 2026-12-24 01:02:03 UTC = 1798074123
        let ts = 1_798_074_123.0;
        assert_eq!(format_datetime(ts), "2026-12-24 01:02:03");
        assert_eq!(format_hms(ts), "01:02:03");
        let (y, m, d, ..) = unix_to_utc(0.0);
        assert_eq!((y, m, d), (1970, 1, 1));
    }

    #[test]
    fn info_line_includes_counts() {
        let mut state = AppState::new("http://x".into());
        state.apply_snapshot(sample_snapshot());
        let line = state.info_line();
        assert!(line.contains("运行中"));
        assert!(line.contains("Worker: 1/1"));
        assert!(line.contains("已连接"));
    }
}
