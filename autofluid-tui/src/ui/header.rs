use ratatui::layout::{Alignment, Rect};
use ratatui::style::{Modifier, Style};
use ratatui::widgets::{Block, Borders, Paragraph};
use ratatui::Frame;

use crate::state::app_state::AppState;
use crate::utils::{format_local_time, truncate_for_display};

pub fn render_header(frame: &mut Frame, area: ratatui::layout::Rect, state: &AppState) {
    let theme = &state.theme;
    let time_str = format_local_time("%H:%M:%S");
    let time_width: u16 = 8;

    let block = Block::default()
        .borders(Borders::ALL)
        .border_style(Style::default().fg(theme.secondary))
        .style(Style::default().bg(theme.bg));
    let inner = block.inner(area);
    frame.render_widget(block, area);

    let title_area = Rect {
        x: inner.x,
        y: inner.y,
        width: inner.width.saturating_sub(time_width),
        height: inner.height,
    };
    let title_text = truncate_for_display(
        "🚀 液氧甲烷火箭发动机仿真总控程序",
        title_area.width as usize,
    );
    let title_width = unicode_width::UnicodeWidthStr::width(title_text.as_str()) as u16;
    let title_offset = title_area.width.saturating_sub(title_width) / 2;
    let title = Paragraph::new(title_text)
        .style(
            Style::default()
                .fg(theme.accent)
                .add_modifier(Modifier::BOLD),
        )
        .alignment(Alignment::Center);
    frame.render_widget(title, title_area);

    // 左侧启动时间只使用标题左边界之前的空间，避免与居中标题重叠。
    let daemon_text = state.daemon_runtime_text();
    let daemon_width = title_offset.saturating_sub(1);
    if daemon_width >= 12 && !daemon_text.is_empty() {
        let daemon_area = Rect {
            x: inner.x,
            y: inner.y,
            width: daemon_width,
            height: inner.height,
        };
        let daemon = Paragraph::new(truncate_for_display(&daemon_text, daemon_width as usize))
            .style(
                Style::default()
                    .fg(theme.gray_5)
                    .bg(theme.bg)
                    .add_modifier(Modifier::BOLD),
            )
            .alignment(Alignment::Left);
        frame.render_widget(daemon, daemon_area);
    }

    let time_area = Rect {
        x: inner.x + inner.width.saturating_sub(time_width),
        y: inner.y,
        width: time_width.min(inner.width),
        height: inner.height,
    };

    let time = Paragraph::new(time_str)
        .style(
            Style::default()
                .fg(theme.gray_5)
                .bg(theme.bg)
                .add_modifier(Modifier::BOLD),
        )
        .alignment(Alignment::Right);
    frame.render_widget(time, time_area);
}

pub fn render_info_bar(frame: &mut Frame, area: ratatui::layout::Rect, state: &AppState) {
    let theme = &state.theme;
    let paragraph = Paragraph::new(state.info_bar_line())
        .style(Style::default().bg(theme.secondary))
        .alignment(Alignment::Center);
    frame.render_widget(paragraph, area);
}
