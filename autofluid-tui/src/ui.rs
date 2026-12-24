use crate::settings::{ensure_visible, format_field_value};
use crate::state::*;
use ratatui::layout::Alignment::{self, Center, Left, Right};
use ratatui::layout::Constraint::{Length, Min, Percentage};
use ratatui::layout::{Layout, Rect};
use ratatui::style::{Color, Modifier, Style};
use ratatui::text::{Line, Text};
use ratatui::widgets::{Block, Borders, Cell, Clear, Paragraph, Row, Table, Wrap};
use ratatui::Frame;
use unicode_width::{UnicodeWidthChar, UnicodeWidthStr};
const BUTTONS: &str = "▶ Start|⏸ Pause|⏹ Stop|⚙ Settings|❔ Help|⏹ Quit";
const EMPTY_TABLE: &str = "暂无任务数据：输入 start 启动批次";
fn fg(color: Color) -> Style {
    Style::default().fg(color)
}
fn bold(color: Color) -> Style {
    Style::default().fg(color).add_modifier(Modifier::BOLD)
}
fn para<'a>(text: impl Into<Text<'a>>, style: Style, align: Alignment) -> Paragraph<'a> {
    Paragraph::new(text).style(style).alignment(align)
}
fn notice(frame: &mut Frame, area: Rect, text: &str, color: Color) {
    frame.render_widget(para(text, fg(color), Center), area);
}
pub fn truncate_display(text: &str, max_width: usize) -> String {
    if text.width() <= max_width {
        return text.to_string();
    }
    let (mut out, mut width) = (String::new(), 0);
    for ch in text.chars() {
        let char_width = ch.width().unwrap_or(0);
        if max_width == 0 || width + char_width > max_width - 1 {
            break;
        }
        out.push(ch);
        width += char_width;
    }
    if max_width > 0 {
        out.push('…');
    }
    out
}
pub fn render(frame: &mut Frame, state: &AppState) -> RenderInfo {
    let area = frame.area();
    if area.width < 50 || area.height < 12 {
        notice(frame, area, "终端过小：至少需要 50x12", Color::Yellow);
        return RenderInfo::default();
    }
    match &state.ui_mode {
        UiMode::Help => render_help(frame, area, &state.api_url),
        UiMode::Settings => render_settings(frame, area, state),
        UiMode::Confirm(prompt, _) => {
            let info = render_normal(frame, area, state);
            render_confirm(frame, area, prompt);
            info
        }
        UiMode::Normal => render_normal(frame, area, state),
    }
}
fn bordered(title: &str, focused: bool) -> Block<'static> {
    let color = [Color::DarkGray, Color::Cyan][focused as usize];
    Block::default()
        .borders(Borders::ALL)
        .border_style(fg(color))
        .title(format!(" {title} "))
}
fn render_normal(frame: &mut Frame, area: Rect, state: &AppState) -> RenderInfo {
    let chunks = Layout::vertical([Length(3), Length(1), Min(6), Length(4)]).split(area);
    render_header(frame, chunks[0]);
    render_info_bar(frame, chunks[1], state);
    let main_area = chunks[2];
    let h = main_area.height as u32;
    let cap = main_area.height.saturating_sub(3).max(3) as u32;
    let table_height = ((h * 45 / 100).max(3).min(cap).min(h)) as u16;
    let panels = Layout::vertical([Length(table_height), Min(0)]).split(main_area);
    let mut info = render_table(frame, panels[0], state);
    if panels[1].height > 0 {
        render_logs(frame, panels[1], state);
        info.logs_area = panels[1];
    }
    render_command_bar(frame, chunks[3], state, &mut info);
    info
}
fn render_header(frame: &mut Frame, area: Rect) {
    let block = Block::default()
        .borders(Borders::ALL)
        .border_style(fg(Color::DarkGray));
    let inner = block.inner(area);
    frame.render_widget(block, area);
    let time_width = 10u16.min(inner.width);
    let title_width = inner.width.saturating_sub(time_width);
    let title_area = Rect::new(inner.x, inner.y, title_width, inner.height);
    let time_area = Rect::new(inner.x + title_width, inner.y, time_width, inner.height);
    let title = truncate_display("🚀 AutoFluid 控制台", title_area.width as usize);
    frame.render_widget(para(title, bold(Color::Cyan), Left), title_area);
    let clock = format_hms(now_epoch());
    frame.render_widget(para(clock, fg(Color::Gray), Right), time_area);
}
fn render_info_bar(frame: &mut Frame, area: Rect, state: &AppState) {
    let text = truncate_display(&state.info_line(), area.width as usize);
    let color = [Color::LightRed, Color::White][state.connected as usize];
    let style = fg(color).bg(Color::DarkGray);
    frame.render_widget(para(text, style, Center), area);
}
fn render_table(frame: &mut Frame, area: Rect, state: &AppState) -> RenderInfo {
    let block = bordered("任务", state.focus == FocusZone::Table);
    if state.configs.is_empty() || state.stages.is_empty() {
        let inner = block.inner(area);
        frame.render_widget(block, area);
        notice(frame, inner, EMPTY_TABLE, Color::DarkGray);
        return RenderInfo::default();
    }
    let inner = block.inner(area);
    let visible_rows = inner.height.saturating_sub(1) as usize;
    let mut scroll = state.table_scroll.min(state.table_selected);
    ensure_visible(state.table_selected, &mut scroll, visible_rows);
    let config_width = 10u16.min(inner.width / 3);
    let stage_count = state.stages.len().max(1) as u16;
    let stage_width = ((inner.width.saturating_sub(config_width)) / stage_count).max(6);
    let mut widths = vec![Length(config_width)];
    widths.extend((0..state.stages.len()).map(|_| Length(stage_width)));
    let config_max = (config_width as usize).saturating_sub(1);
    let stage_max = (stage_width as usize).saturating_sub(1);
    let header_style = bold(Color::Cyan);
    let mut header_cells = vec![Cell::new("构型").style(header_style)];
    for stage in &state.stages {
        let name = truncate_display(stage_display_name(stage), 10);
        header_cells.push(Cell::new(name).style(header_style));
    }
    let mut rows = Vec::new();
    let end = (scroll + visible_rows).min(state.configs.len());
    for (offset, config) in state.configs[scroll..end].iter().enumerate() {
        let index = scroll + offset;
        let selected = index == state.table_selected;
        let mut cells = vec![Cell::new(truncate_display(config, config_max))];
        for stage in &state.stages {
            let job = state.job_for(config, stage);
            let status = job.map(|j| j.status.as_str()).unwrap_or("pending");
            let text = format!("{} {}", status_icon(status), status_label(status));
            let mut style = fg(status_color(status));
            if selected {
                style = style.bg(Color::DarkGray).add_modifier(Modifier::BOLD);
            }
            let text = truncate_display(&text, stage_max);
            cells.push(Cell::new(text).style(style));
        }
        let selected_style = bold(Color::White).bg(Color::DarkGray);
        let row_style = [Style::default(), selected_style][selected as usize];
        rows.push(Row::new(cells).height(1).style(row_style));
    }
    let table = Table::new(rows, widths).header(Row::new(header_cells).height(1));
    let table = table.block(block).style(fg(Color::White));
    frame.render_widget(table, area);
    RenderInfo {
        table_data_top: inner.y + 1,
        table_data_rows: visible_rows as u16,
        table_scroll: scroll,
        ..RenderInfo::default()
    }
}
fn render_logs(frame: &mut Frame, area: Rect, state: &AppState) {
    let panels = Layout::horizontal([Percentage(32), Percentage(68)]).split(area);
    render_messages(frame, panels[0], state);
    render_detail_logs(frame, panels[1], state);
}
fn render_messages(frame: &mut Frame, area: Rect, state: &AppState) {
    let block = bordered("状态消息", false);
    let inner = block.inner(area);
    frame.render_widget(block, area);
    let visible = inner.height as usize;
    let start = state.messages.len().saturating_sub(visible);
    let mut lines = Vec::new();
    for message in &state.messages[start..] {
        let text = format!("[{}] {}", format_hms(message.0), message.1);
        let color = [Color::Gray, Color::LightRed][message.2 as usize];
        let text = truncate_display(&text, inner.width as usize);
        lines.push(Line::styled(text, fg(color)));
    }
    frame.render_widget(Paragraph::new(Text::from(lines)), inner);
}
fn render_detail_logs(frame: &mut Frame, area: Rect, state: &AppState) {
    let suffix = state.log_filter.as_ref().map(|v| format!(" [过滤: {v}]"));
    let suffix = suffix.unwrap_or_default();
    let block = bordered(&format!("任务日志{suffix}"), state.focus == FocusZone::Logs);
    let inner = block.inner(area);
    frame.render_widget(block, area);
    let visible = inner.height as usize;
    let filtered = state.filtered_logs();
    let max_scroll = filtered.len().saturating_sub(visible);
    let scroll = [state.log_scroll.min(max_scroll), max_scroll][state.log_auto_scroll as usize];
    let mut lines = Vec::new();
    for entry in filtered.iter().skip(scroll).take(visible) {
        let worker = entry.worker_id.as_deref().unwrap_or("-");
        let job = entry.job_id.as_deref().unwrap_or("-");
        let stream = [entry.stream.as_str(), "stdout"][entry.stream.is_empty() as usize];
        let prefix = format!("[{}][{worker}][{job}][{stream}] ", format_hms(entry.ts));
        let color = [Color::White, Color::LightRed][(entry.stream == "stderr") as usize];
        let text = truncate_display(&format!("{prefix}{}", entry.text), inner.width as usize);
        lines.push(Line::styled(text, fg(color)));
    }
    frame.render_widget(Paragraph::new(Text::from(lines)), inner);
}
fn render_command_bar(frame: &mut Frame, area: Rect, state: &AppState, info: &mut RenderInfo) {
    let block = bordered("命令", state.focus == FocusZone::CommandInput);
    let inner = block.inner(area);
    frame.render_widget(block, area);
    if inner.height == 0 {
        return;
    }
    let input_text = format!("> {}", state.command_buffer.render_with_cursor());
    let text = truncate_display(&input_text, inner.width as usize);
    let input = Paragraph::new(text).style(fg(Color::White));
    frame.render_widget(input, Rect::new(inner.x, inner.y, inner.width, 1));
    if inner.height < 2 {
        return;
    }
    let buttons_area = Rect::new(inner.x, inner.y + 1, inner.width, 1);
    let right = buttons_area.x + buttons_area.width;
    let mut x = buttons_area.x;
    let normal = fg(Color::Gray);
    let hover = fg(Color::Black).bg(Color::Cyan);
    for (index, label) in BUTTONS.split('|').enumerate() {
        let width = (label.width() + 2) as u16;
        if x >= right {
            break;
        }
        let rect = Rect::new(x, buttons_area.y, width.min(right - x), 1);
        let style = [normal, hover][(state.hovered_button == Some(index)) as usize];
        frame.render_widget(para(format!(" {label}"), style, Center), rect);
        info.buttons.push((index, rect));
        x += width;
    }
}
fn render_settings(frame: &mut Frame, area: Rect, state: &AppState) -> RenderInfo {
    let block = bordered("⚙ 设置（schema 驱动，Enter 编辑并保存）", true);
    let inner = block.inner(area);
    frame.render_widget(block, area);
    let Some(settings) = &state.settings else {
        notice(frame, inner, "正在请求配置 schema...", Color::Gray);
        return RenderInfo::default();
    };
    let chunks = Layout::vertical([Min(1), Length(2)]).split(inner);
    let (list_area, footer_area) = (chunks[0], chunks[1]);
    let visible = list_area.height as usize;
    let mut scroll = 0;
    ensure_visible(settings.selected, &mut scroll, visible);
    if !settings.loaded && settings.error.is_none() {
        notice(frame, list_area, "正在加载配置 schema...", Color::Gray);
    } else if settings.fields.is_empty() {
        notice(frame, list_area, "配置 schema 为空", Color::Gray);
    } else {
        let mut lines = Vec::new();
        let end = (scroll + visible).min(settings.fields.len());
        for (offset, field) in settings.fields[scroll..end].iter().enumerate() {
            let index = scroll + offset;
            let ed = &settings.editing;
            let editing = ed.as_ref().filter(|e| e.0 == field.path);
            let text = match editing {
                Some(edit) => format!("{} = [{}]", field.path, edit.2.render_with_cursor()),
                None => format!("{} = {}", field.path, format_field_value(field)),
            };
            let color = [Color::White, Color::Yellow][editing.is_some() as usize];
            let mut style = fg(color);
            if index == settings.selected {
                style = style.bg(Color::DarkGray).add_modifier(Modifier::BOLD);
            }
            let text = truncate_display(&text, list_area.width as usize);
            lines.push(Line::styled(text, style));
        }
        frame.render_widget(Paragraph::new(Text::from(lines)), list_area);
    }
    let hint = "↑/↓ 选择  Enter 编辑/保存  r 重载  Esc 返回  Ctrl+C 退出";
    let mut footer = Vec::new();
    let hint = truncate_display(hint, footer_area.width as usize);
    footer.push(Line::styled(hint, fg(Color::DarkGray)));
    if let Some(error) = &settings.error {
        let text = truncate_display(&format!("错误: {error}"), footer_area.width as usize);
        footer.push(Line::styled(text, fg(Color::LightRed)));
    }
    frame.render_widget(Paragraph::new(Text::from(footer)), footer_area);
    RenderInfo::default()
}
fn render_help(frame: &mut Frame, area: Rect, api_url: &str) -> RenderInfo {
    let block = bordered("帮助", true);
    let inner = block.inner(area);
    frame.render_widget(block, area);
    let text = format!("daemon API: {api_url}\n\n{HELP_TEXT}");
    let help = Paragraph::new(text).style(fg(Color::White));
    let help = help.wrap(Wrap { trim: false });
    frame.render_widget(help, inner);
    RenderInfo::default()
}
fn render_confirm(frame: &mut Frame, area: Rect, prompt: &str) {
    let width = area.width.min(64);
    let height = area.height.min(8);
    let x = area.x + area.width.saturating_sub(width) / 2;
    let y = area.y + area.height.saturating_sub(height) / 2;
    let rect = Rect::new(x, y, width, height);
    frame.render_widget(Clear, rect);
    let block = Block::default()
        .borders(Borders::ALL)
        .border_style(fg(Color::Yellow))
        .title(" 确认 ");
    let inner = block.inner(rect);
    frame.render_widget(block, rect);
    let prompt = truncate_display(prompt, inner.width as usize);
    let lines = vec![
        Line::styled(prompt, fg(Color::Yellow)),
        Line::from(""),
        Line::styled("Enter / y 确认    Esc / n 取消", fg(Color::Gray)),
    ];
    frame.render_widget(para(Text::from(lines), Style::default(), Center), inner);
}
