use crate::api::{JobView, LogEntry, LogsResponse, RunInfo, StateResponse, WorkerView};
use crate::settings::SettingsState;
use crate::textbuf::TextBuffer;
use ratatui::layout::Rect;
use ratatui::style::Color;
use std::collections::HashMap;
use std::time::{SystemTime, UNIX_EPOCH};
pub const HELP_TEXT: &str = concat!(
    "命令:\n  start / pause / stop              启动、暂停、停止流水线\n  status / jobs / workers           查看本地缓存的状态与 Worker\n",
    "  retry [job_id]                    重试失败/取消任务 (默认选中行)\n  cancel [job_id]                   取消任务及下游 (默认选中行)\n  reset [job_id]                    重置任务及下游并递增 generation (默认选中行)\n",
    "  doctor                            调用 daemon 自检\n  settings                          打开 schema 驱动的配置编辑页\n  filter <text> | filter clear      过滤任务日志\n",
    "  export [filename]                 导出当前过滤后的日志到 logs/local/exports/\n  help                              显示本帮助\n  quit                              退出 TUI (daemon 继续运行)\n",
    "\n快捷键:\n  Tab / Shift+Tab                   切换焦点 (命令 / 表格 / 日志)\n  ↑ ↓ PgUp PgDn Home End            滚动当前焦点区域\n",
    "  Enter                             执行命令 / 进入设置编辑\n  Esc                               关闭弹层 / 清空输入\n  Ctrl+C                            退出 TUI\n  鼠标: 点击按钮、表格行；滚轮滚动表格/日志",
);
macro_rules! lookup {
    ($name:ident($arg:ident) -> $ret:ty, $default:expr, { $($pat:pat => $val:expr),* $(,)? }) => {
        pub fn $name($arg: &str) -> $ret { match $arg { $($pat => $val,)* _ => $default } }
    };
}
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum FocusZone {
    #[default]
    CommandInput,
    Table,
    Logs,
}
impl FocusZone {
    pub fn cycle_next(self) -> Self {
        [Self::Table, Self::Logs, Self::CommandInput][self as usize]
    }
    pub fn cycle_prev(self) -> Self {
        [Self::Logs, Self::CommandInput, Self::Table][self as usize]
    }
}
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub enum UiMode {
    #[default]
    Normal,
    Help,
    Settings,
    Confirm(String, String),
}
#[derive(Debug, Clone)]
pub struct StatusMessage(pub f64, pub String, pub bool);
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
#[derive(Default)]
pub struct AppState {
    pub api_url: String,
    pub connected: bool,
    pub connection_error: Option<String>,
    pub engine_status: String,
    pub run: Option<RunInfo>,
    pub workers: Vec<WorkerView>,
    pub jobs: Vec<JobView>,
    job_index: HashMap<String, HashMap<String, usize>>,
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
            engine_status: "idle".into(),
            log_auto_scroll: true,
            sse_status: "SSE: 连接中".into(),
            ..Self::default()
        }
    }
    pub fn apply_snapshot(&mut self, snapshot: Snapshot) {
        self.connected = true;
        self.connection_error = None;
        self.engine_status = snapshot.state.engine_status;
        self.run = snapshot.state.run;
        self.workers = snapshot.workers;
        self.rebuild_jobs(snapshot.jobs);
        for entry in snapshot.logs.entries {
            self.append_log_entry(entry);
        }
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
            let stage_map = self.job_index.entry(job.config_key.clone()).or_default();
            stage_map.insert(job.stage.clone(), index);
        }
        self.jobs = jobs;
        let len = self.configs.len();
        self.table_selected = self.table_selected.min(len.saturating_sub(1));
        self.table_scroll = self.table_scroll.min(self.table_selected);
    }
    pub fn append_log_entry(&mut self, entry: LogEntry) {
        if entry.id != 0 && entry.id <= self.last_log_id {
            return;
        }
        self.last_log_id = self.last_log_id.max(entry.id);
        self.logs.push(entry);
        if self.logs.len() > 5000 {
            let overflow = self.logs.len() - 5000;
            self.logs.drain(0..overflow);
            self.log_scroll = self.log_scroll.saturating_sub(overflow);
        }
    }
    pub fn push_message(&mut self, text: impl Into<String>, is_error: bool) {
        let message = StatusMessage(now_epoch(), text.into(), is_error);
        self.messages.push(message);
        if self.messages.len() > 300 {
            let overflow = self.messages.len() - 300;
            self.messages.drain(0..overflow);
        }
    }
    pub fn job_for(&self, config: &str, stage: &str) -> Option<&JobView> {
        let stages = self.job_index.get(config)?;
        self.jobs.get(*stages.get(stage)?)
    }
    pub fn selected_config(&self) -> Option<&str> {
        self.configs.get(self.table_selected).map(String::as_str)
    }
    pub fn selected_job(&self) -> Option<&JobView> {
        let config = self.selected_config()?;
        let mut fallback = None;
        for stage in &self.stages {
            if let Some(job) = self.job_for(config, stage) {
                fallback.get_or_insert(job);
                if job.status != "succeeded" {
                    return Some(job);
                }
            }
        }
        fallback
    }
    pub fn filtered_logs(&self) -> Vec<&LogEntry> {
        let filter = self.log_filter.as_deref().map(str::to_lowercase);
        let Some(needle) = filter.filter(|v| !v.is_empty()) else {
            return self.logs.iter().collect();
        };
        let has = |v: &str| v.to_lowercase().contains(&needle);
        self.logs
            .iter()
            .filter(|e| {
                has(&e.text)
                    || has(e.job_id.as_deref().unwrap_or(""))
                    || has(e.worker_id.as_deref().unwrap_or(""))
                    || has(&e.stream)
            })
            .collect()
    }
    pub fn info_line(&self) -> String {
        let engine = engine_label(&self.engine_status);
        let run_text = match &self.run {
            Some(run) => {
                let short_id: String = run.run_id.chars().take(8).collect();
                let status = run_status_label(&run.status);
                format!("批次 {short_id} {status} ({} 构型)", run.config_count)
            }
            None => "批次 -".to_string(),
        };
        let connection = ["○ 未连接", "● 已连接"][self.connected as usize];
        let filter = match &self.log_filter {
            Some(value) => format!(" │ 过滤: {value}"),
            None => String::new(),
        };
        let online = self.workers.iter().filter(|w| w.connected).count();
        let (workers, logs) = (self.workers.len(), self.logs.len());
        format!(
            "引擎: {engine} │ {run_text} │ Worker: {online}/{workers} │ 日志: {logs}{filter} │ {connection} │ {}",
            self.sse_status
        )
    }
}
lookup! { status_style(s) -> (&'static str, Color), ("?", Color::White), {
    "succeeded" | "Completed" => ("✅", Color::Green), "running" | "Running" => ("⏳", Color::Yellow), "pending" | "Waiting" => ("🕐", Color::DarkGray),
    "failed" | "Error" => ("❌", Color::Red), "cancelled" | "Paused" => ("⏹", Color::Magenta), "retrying" | "Retrying" => ("🔄", Color::LightRed)
} }
pub fn status_icon(status: &str) -> &'static str {
    status_style(status).0
}
pub fn status_color(status: &str) -> Color {
    status_style(status).1
}
lookup! { status_label(s) -> &'static str, "未知", { "succeeded" => "完成", "running" => "运行", "pending" => "等待", "failed" => "失败", "cancelled" => "取消" } }
lookup! { engine_label(s) -> &'static str, "未知", { "running" => "运行中", "paused" => "已暂停", "idle" | "stopped" => "已停止" } }
lookup! { run_status_label(s) -> &'static str, "未知", { "active" => "进行中", "completed" => "已完成", "failed" => "失败", "cancelled" => "已取消" } }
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
pub fn now_epoch() -> f64 {
    let elapsed = SystemTime::now().duration_since(UNIX_EPOCH);
    elapsed.map(|d| d.as_secs_f64()).unwrap_or(0.0)
}
fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let month = (if mp < 10 { mp + 3 } else { mp - 9 }) as u32;
    let year = yoe + era * 400;
    (if month <= 2 { year + 1 } else { year }, month, day)
}
pub fn unix_to_utc(secs: f64) -> (i64, u32, u32, u32, u32, u32) {
    let total = secs.floor() as i64;
    let (days, rem) = (total.div_euclid(86_400), total.rem_euclid(86_400));
    let (y, m, d) = civil_from_days(days);
    let h = (rem / 3600) as u32;
    let mi = (rem / 60 % 60) as u32;
    let s = (rem % 60) as u32;
    (y, m, d, h, mi, s)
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
    #[test]
    fn maps_labels_and_focus() {
        assert_eq!(status_label("succeeded"), "完成");
        assert_eq!(run_status_label("completed"), "已完成");
        assert_eq!(FocusZone::CommandInput.cycle_next(), FocusZone::Table);
    }
}
