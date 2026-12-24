use ratatui::layout::{Alignment, Constraint, Layout, Rect};
use ratatui::style::{Color, Modifier, Style};
use ratatui::text::{Line, Span, Text};
use ratatui::widgets::{Block, Borders, Cell, Clear, Paragraph, Row, Table, Wrap};
use ratatui::Frame;
use unicode_width::{UnicodeWidthChar, UnicodeWidthStr};

use crate::settings::{ensure_visible, format_field_value};
use crate::state::{
    format_hms, now_epoch, stage_display_name, status_color, status_icon, status_label, AppState,
    FocusZone, RenderInfo, UiMode, HELP_TEXT,
};

const BUTTONS: [(&str, usize); 6] = [
    ("▶ Start", 0),
    ("⏸ Pause", 1),
    ("⏹ Stop", 2),
    ("⚙ Settings", 3),
    ("❔ Help", 4),
    ("⏹ Quit", 5),
];

pub fn truncate_display(text: &str, max_width: usize) -> String {
    if max_width == 0 {
        return String::new();
    }
    if text.width() <= max_width {
        return text.to_string();
    }
    let mut out = String::new();
    let mut width = 0usize;
    let limit = max_width.saturating_sub(1);
    for ch in text.chars() {
        let char_width = ch.width().unwrap_or(0);
        if width + char_width > limit {
            break;
        }
        out.push(ch);
        width += char_width;
    }
    out.push('…');
    out
}

pub fn render(frame: &mut Frame, state: &AppState) -> RenderInfo {
    let area = frame.area();
    if area.width < 50 || area.height < 12 {
        let message = Paragraph::new("终端过小：至少需要 50x12")
            .style(Style::default().fg(Color::Yellow))
            .alignment(Alignment::Center);
        frame.render_widget(message, area);
        return RenderInfo::default();
    }
    match &state.ui_mode {
        UiMode::Help => {
            render_help(frame, area, &state.api_url);
            RenderInfo::default()
        }
        UiMode::Settings => {
            render_settings(frame, area, state);
            RenderInfo::default()
        }
        UiMode::Confirm { prompt, .. } => {
            let info = render_normal(frame, area, state);
            render_confirm(frame, area, prompt);
            info
        }
        UiMode::Normal => render_normal(frame, area, state),
    }
}

fn bordered(title: &str, focused: bool) -> Block<'static> {
    Block::default()
        .borders(Borders::ALL)
        .border_style(Style::default().fg(if focused {
            Color::Cyan
        } else {
            Color::DarkGray
        }))
        .title(format!(" {title} "))
}

fn render_normal(frame: &mut Frame, area: Rect, state: &AppState) -> RenderInfo {
    let chunks = Layout::vertical([
        Constraint::Length(3),
        Constraint::Length(1),
        Constraint::Min(6),
        Constraint::Length(4),
    ])
    .split(area);

    render_header(frame, chunks[0]);
    render_info_bar(frame, chunks[1], state);

    let main_area = chunks[2];
    let table_height = (((main_area.height as u32 * 45) / 100)
        .max(3)
        .min(main_area.height.saturating_sub(3).max(3) as u32)) as u16;
    let table_height = table_height.min(main_area.height);
    let panels =
        Layout::vertical([Constraint::Length(table_height), Constraint::Min(0)]).split(main_area);
    let mut info = render_table(frame, panels[0], state);
    if panels.len() > 1 && panels[1].height > 0 {
        render_logs(frame, panels[1], state);
        info.logs_area = panels[1];
    }
    render_command_bar(frame, chunks[3], state, &mut info);
    info
}

fn render_header(frame: &mut Frame, area: Rect) {
    let block = Block::default()
        .borders(Borders::ALL)
        .border_style(Style::default().fg(Color::DarkGray));
    let inner = block.inner(area);
    frame.render_widget(block, area);
    let time_width = 10u16.min(inner.width);
    let left_area = Rect {
        x: inner.x,
        y: inner.y,
        width: inner.width.saturating_sub(time_width),
        height: inner.height,
    };
    let title = truncate_display("🚀 AutoFluid 控制台", left_area.width as usize);
    frame.render_widget(
        Paragraph::new(title)
            .style(
                Style::default()
                    .fg(Color::Cyan)
                    .add_modifier(Modifier::BOLD),
            )
            .alignment(Alignment::Left),
        left_area,
    );
    let time_area = Rect {
        x: inner.x + inner.width.saturating_sub(time_width),
        y: inner.y,
        width: time_width,
        height: inner.height,
    };
    frame.render_widget(
        Paragraph::new(format_hms(now_epoch()))
            .style(Style::default().fg(Color::Gray))
            .alignment(Alignment::Right),
        time_area,
    );
}

fn render_info_bar(frame: &mut Frame, area: Rect, state: &AppState) {
    let text = truncate_display(&state.info_line(), area.width as usize);
    let color = if state.connected {
        Color::White
    } else {
        Color::LightRed
    };
    frame.render_widget(
        Paragraph::new(text)
            .style(Style::default().fg(color).bg(Color::DarkGray))
            .alignment(Alignment::Center),
        area,
    );
}

fn render_table(frame: &mut Frame, area: Rect, state: &AppState) -> RenderInfo {
    let focused = state.focus == FocusZone::Table;
    let block = bordered("任务", focused);
    if state.configs.is_empty() || state.stages.is_empty() {
        let inner = block.inner(area);
        frame.render_widget(block, area);
        frame.render_widget(
            Paragraph::new("暂无任务数据：输入 start 启动批次")
                .style(Style::default().fg(Color::DarkGray))
                .alignment(Alignment::Center),
            inner,
        );
        return RenderInfo::default();
    }
    let inner = block.inner(area);
    let visible_rows = inner.height.saturating_sub(1) as usize;
    let mut scroll = state.table_scroll.min(state.table_selected);
    ensure_visible(state.table_selected, &mut scroll, visible_rows);

    let config_width = 10u16.min(inner.width / 3);
    let stage_count = state.stages.len().max(1) as u16;
    let stage_width = ((inner.width.saturating_sub(config_width)) / stage_count).max(6);
    let mut widths = vec![Constraint::Length(config_width)];
    widths.extend((0..state.stages.len()).map(|_| Constraint::Length(stage_width)));

    let mut header_cells = vec![Cell::new("构型").style(
        Style::default()
            .fg(Color::Cyan)
            .add_modifier(Modifier::BOLD),
    )];
    for stage in &state.stages {
        header_cells.push(
            Cell::new(truncate_display(stage_display_name(stage), 10)).style(
                Style::default()
                    .fg(Color::Cyan)
                    .add_modifier(Modifier::BOLD),
            ),
        );
    }
    let header = Row::new(header_cells).height(1);

    let rows: Vec<Row> = state
        .configs
        .iter()
        .enumerate()
        .skip(scroll)
        .take(visible_rows)
        .map(|(index, config)| {
            let selected = index == state.table_selected;
            let row_style = if selected {
                Style::default()
                    .bg(Color::DarkGray)
                    .fg(Color::White)
                    .add_modifier(Modifier::BOLD)
            } else {
                Style::default()
            };
            let mut cells = vec![Cell::new(truncate_display(
                config,
                (config_width as usize).saturating_sub(1),
            ))];
            for stage in &state.stages {
                let job = state.job_for(config, stage);
                let status = job.map(|j| j.status.as_str()).unwrap_or("pending");
                let text = format!("{} {}", status_icon(status), status_label(status));
                let mut style = Style::default().fg(status_color(status));
                if selected {
                    style = style.bg(Color::DarkGray).add_modifier(Modifier::BOLD);
                }
                cells.push(
                    Cell::new(truncate_display(
                        &text,
                        (stage_width as usize).saturating_sub(1),
                    ))
                    .style(style),
                );
            }
            Row::new(cells).height(1).style(row_style)
        })
        .collect();

    let table = Table::new(rows, widths)
        .header(header)
        .block(block)
        .style(Style::default().fg(Color::White));
    frame.render_widget(table, area);
    RenderInfo {
        table_data_top: inner.y + 1,
        table_data_rows: visible_rows as u16,
        table_scroll: scroll,
        ..RenderInfo::default()
    }
}

fn render_logs(frame: &mut Frame, area: Rect, state: &AppState) {
    let panels =
        Layout::horizontal([Constraint::Percentage(32), Constraint::Percentage(68)]).split(area);
    render_messages(frame, panels[0], state);
    if panels.len() > 1 {
        render_detail_logs(frame, panels[1], state);
    }
}

fn render_messages(frame: &mut Frame, area: Rect, state: &AppState) {
    let block = bordered("状态消息", false);
    let inner = block.inner(area);
    frame.render_widget(block, area);
    let visible = inner.height as usize;
    if visible == 0 {
        return;
    }
    let start = state.messages.len().saturating_sub(visible);
    let lines: Vec<Line> = state.messages[start..]
        .iter()
        .map(|message| {
            let text = format!("[{}] {}", format_hms(message.ts), message.text);
            let style = if message.is_error {
                Style::default().fg(Color::LightRed)
            } else {
                Style::default().fg(Color::Gray)
            };
            Line::from(Span::styled(
                truncate_display(&text, inner.width as usize),
                style,
            ))
        })
        .collect();
    frame.render_widget(Paragraph::new(Text::from(lines)), inner);
}

fn render_detail_logs(frame: &mut Frame, area: Rect, state: &AppState) {
    let focused = state.focus == FocusZone::Logs;
    let title = match &state.log_filter {
        Some(value) => format!("任务日志 [过滤: {value}]"),
        None => "任务日志".to_string(),
    };
    let block = bordered(&title, focused);
    let inner = block.inner(area);
    frame.render_widget(block, area);
    let visible = inner.height as usize;
    if visible == 0 {
        return;
    }
    let filtered = state.filtered_logs();
    let max_scroll = filtered.len().saturating_sub(visible);
    let scroll = if state.log_auto_scroll {
        max_scroll
    } else {
        state.log_scroll.min(max_scroll)
    };
    let lines: Vec<Line> = filtered
        .iter()
        .skip(scroll)
        .take(visible)
        .map(|entry| {
            let worker = entry.worker_id.as_deref().unwrap_or("-");
            let job = entry.job_id.as_deref().unwrap_or("-");
            let stream = if entry.stream.is_empty() {
                "stdout"
            } else {
                entry.stream.as_str()
            };
            let prefix = format!(
                "[{}][{}][{}][{}] ",
                format_hms(entry.ts),
                worker,
                job,
                stream
            );
            let text = format!("{prefix}{}", entry.text);
            let color = if entry.stream == "stderr" {
                Color::LightRed
            } else {
                Color::White
            };
            Line::from(Span::styled(
                truncate_display(&text, inner.width as usize),
                Style::default().fg(color),
            ))
        })
        .collect();
    frame.render_widget(Paragraph::new(Text::from(lines)), inner);
}

fn render_command_bar(frame: &mut Frame, area: Rect, state: &AppState, info: &mut RenderInfo) {
    let focused = state.focus == FocusZone::CommandInput;
    let block = bordered("命令", focused);
    let inner = block.inner(area);
    frame.render_widget(block, area);
    if inner.height == 0 {
        return;
    }
    let cursor = state.command_buffer.render_with_cursor();
    let input_text = format!("> {cursor}");
    let input_area = Rect {
        x: inner.x,
        y: inner.y,
        width: inner.width,
        height: 1,
    };
    frame.render_widget(
        Paragraph::new(truncate_display(&input_text, input_area.width as usize))
            .style(Style::default().fg(Color::White)),
        input_area,
    );
    if inner.height < 2 {
        return;
    }
    let buttons_area = Rect {
        x: inner.x,
        y: inner.y + 1,
        width: inner.width,
        height: 1,
    };
    let mut x = buttons_area.x;
    for (index, (label, _)) in BUTTONS.iter().enumerate() {
        let width = (label.width() + 2) as u16;
        if x >= buttons_area.x + buttons_area.width {
            break;
        }
        let rect = Rect {
            x,
            y: buttons_area.y,
            width: width.min(buttons_area.x + buttons_area.width - x),
            height: 1,
        };
        let hovered = state.hovered_button == Some(index);
        let style = if hovered {
            Style::default().bg(Color::Cyan).fg(Color::Black)
        } else {
            Style::default().fg(Color::Gray)
        };
        frame.render_widget(
            Paragraph::new(format!(" {label}"))
                .style(style)
                .alignment(Alignment::Center),
            rect,
        );
        info.buttons.push((index, rect));
        x += width;
    }
}

fn render_settings(frame: &mut Frame, area: Rect, state: &AppState) {
    let block = bordered("⚙ 设置（schema 驱动，Enter 编辑并保存）", true);
    let inner = block.inner(area);
    frame.render_widget(block, area);
    let Some(settings) = &state.settings else {
        frame.render_widget(
            Paragraph::new("正在请求配置 schema...").style(Style::default().fg(Color::Gray)),
            inner,
        );
        return;
    };
    let chunks = Layout::vertical([Constraint::Min(1), Constraint::Length(2)]).split(inner);
    let list_area = chunks[0];
    let footer_area = chunks[1];
    let visible = list_area.height as usize;
    let mut scroll = settings.scroll.min(settings.selected);
    ensure_visible(settings.selected, &mut scroll, visible);
    if settings.loading {
        frame.render_widget(
            Paragraph::new("正在加载配置 schema...").style(Style::default().fg(Color::Gray)),
            list_area,
        );
    } else if settings.fields.is_empty() {
        frame.render_widget(
            Paragraph::new("配置 schema 为空").style(Style::default().fg(Color::Gray)),
            list_area,
        );
    } else {
        let lines: Vec<Line> = settings
            .fields
            .iter()
            .enumerate()
            .skip(scroll)
            .take(visible)
            .map(|(index, field)| {
                let editing = settings
                    .editing
                    .as_ref()
                    .filter(|edit| edit.path == field.path);
                let text = match editing {
                    Some(edit) => {
                        format!("{} = [{}]", field.path, edit.buffer.render_with_cursor())
                    }
                    None => format!("{} = {}", field.path, format_field_value(field)),
                };
                let selected = index == settings.selected;
                let mut style = if editing.is_some() {
                    Style::default().fg(Color::Yellow)
                } else {
                    Style::default().fg(Color::White)
                };
                if selected {
                    style = style.bg(Color::DarkGray).add_modifier(Modifier::BOLD);
                }
                Line::from(Span::styled(
                    truncate_display(&text, list_area.width as usize),
                    style,
                ))
            })
            .collect();
        frame.render_widget(Paragraph::new(Text::from(lines)), list_area);
    }
    let hint = "↑/↓ 选择  Enter 编辑/保存  r 重载  Esc 返回  Ctrl+C 退出";
    let mut footer_lines = vec![Line::from(Span::styled(
        truncate_display(hint, footer_area.width as usize),
        Style::default().fg(Color::DarkGray),
    ))];
    if let Some(error) = &settings.error {
        footer_lines.push(Line::from(Span::styled(
            truncate_display(&format!("错误: {error}"), footer_area.width as usize),
            Style::default().fg(Color::LightRed),
        )));
    }
    frame.render_widget(Paragraph::new(Text::from(footer_lines)), footer_area);
}

fn render_help(frame: &mut Frame, area: Rect, api_url: &str) {
    let block = bordered("帮助", true);
    let inner = block.inner(area);
    frame.render_widget(block, area);
    let text = format!("daemon API: {api_url}\n\n{HELP_TEXT}");
    frame.render_widget(
        Paragraph::new(text)
            .style(Style::default().fg(Color::White))
            .wrap(Wrap { trim: false }),
        inner,
    );
}

fn render_confirm(frame: &mut Frame, area: Rect, prompt: &str) {
    let width = area.width.min(64);
    let height = area.height.min(8);
    let rect = Rect {
        x: area.x + (area.width.saturating_sub(width)) / 2,
        y: area.y + (area.height.saturating_sub(height)) / 2,
        width,
        height,
    };
    frame.render_widget(Clear, rect);
    let block = Block::default()
        .borders(Borders::ALL)
        .border_style(Style::default().fg(Color::Yellow))
        .title(" 确认 ");
    let inner = block.inner(rect);
    frame.render_widget(block, rect);
    let lines = vec![
        Line::from(Span::styled(
            truncate_display(prompt, inner.width as usize),
            Style::default().fg(Color::Yellow),
        )),
        Line::from(""),
        Line::from(Span::styled(
            "Enter / y 确认    Esc / n 取消",
            Style::default().fg(Color::Gray),
        )),
    ];
    frame.render_widget(
        Paragraph::new(Text::from(lines)).alignment(Alignment::Center),
        inner,
    );
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::api::{JobView, LogsResponse, StateResponse};
    use crate::state::Snapshot;
    use ratatui::backend::TestBackend;
    use ratatui::Terminal;

    fn buffer_text(terminal: &Terminal<TestBackend>) -> String {
        let buffer = terminal.backend().buffer();
        let area = *buffer.area();
        let mut out = String::new();
        for y in 0..area.height {
            for x in 0..area.width {
                out.push_str(buffer[(x, y)].symbol());
            }
            out.push('\n');
        }
        out
    }

    #[test]
    fn truncate_leaves_room_for_ellipsis() {
        assert_eq!(truncate_display("abc", 5), "abc");
        assert_eq!(truncate_display("abcdef", 4), "abc…");
        assert_eq!(truncate_display("abcdef", 0), "");
    }

    #[test]
    fn renders_header_table_logs_and_buttons() {
        let mut state = AppState::new("http://127.0.0.1:8787".into());
        state.apply_snapshot(Snapshot {
            state: StateResponse {
                engine_status: "running".into(),
                ..StateResponse::default()
            },
            jobs: vec![JobView {
                job_id: "job123".into(),
                config_key: "1".into(),
                stage: "sw".into(),
                status: "succeeded".into(),
                ..JobView::default()
            }],
            logs: LogsResponse::default(),
            workers: vec![],
        });
        state.push_message("started", false);
        let backend = TestBackend::new(100, 30);
        let mut terminal = Terminal::new(backend).expect("terminal");
        let mut info = RenderInfo::default();
        terminal
            .draw(|frame| {
                info = render(frame, &state);
            })
            .expect("draw");
        let text = buffer_text(&terminal);
        let compact = text.replace(' ', "");
        assert!(text.contains("AutoFluid"));
        assert!(compact.contains("任务"));
        assert!(compact.contains("状态消息"));
        assert!(compact.contains("任务日志"));
        assert!(text.contains("Start"));
        assert!(text.contains("started"));
        assert!(!info.buttons.is_empty());
    }

    #[test]
    fn renders_settings_and_confirm_overlays() {
        let mut state = AppState::new("http://x".into());
        state.ui_mode = UiMode::Settings;
        let mut settings = crate::settings::SettingsState::new();
        settings.set_fields(vec![crate::api::ConfigField {
            path: "daemon.listen".into(),
            kind: "string".into(),
            value: serde_json::json!("127.0.0.1:8787"),
        }]);
        state.settings = Some(settings);
        let backend = TestBackend::new(90, 24);
        let mut terminal = Terminal::new(backend).expect("terminal");
        terminal
            .draw(|frame| {
                render(frame, &state);
            })
            .expect("draw");
        let text = buffer_text(&terminal);
        let compact = text.replace(' ', "");
        assert!(text.contains("daemon.listen"));
        assert!(compact.contains("设置"));

        state.ui_mode = UiMode::Confirm {
            prompt: "确认停止流水线？".into(),
            command: "stop".into(),
        };
        terminal
            .draw(|frame| {
                render(frame, &state);
            })
            .expect("draw");
        let text = buffer_text(&terminal);
        let compact = text.replace(' ', "");
        assert!(compact.contains("确认"));
        assert!(compact.contains("停止"));
    }
}
