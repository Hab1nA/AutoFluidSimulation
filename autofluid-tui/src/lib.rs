//! AutoFluid TUI: a pure API client (HTTP + SSE) for the daemon.

pub mod api;
mod app;
mod settings;
mod state;
mod textbuf;
mod ui;

use std::io;

use crossterm::execute;
use crossterm::terminal::{
    disable_raw_mode, enable_raw_mode, EnterAlternateScreen, LeaveAlternateScreen,
};
use ratatui::backend::CrosstermBackend;
use ratatui::Terminal;

use crate::api::ApiClient;
use crate::state::AppState;

pub fn run_tui() -> Result<(), Box<dyn std::error::Error>> {
    let client = ApiClient::from_env();
    let state = AppState::new(client.base_url().to_string());
    enable_raw_mode()?;
    let mut stdout = io::stdout();
    execute!(
        stdout,
        EnterAlternateScreen,
        crossterm::event::EnableMouseCapture
    )?;
    let backend = CrosstermBackend::new(stdout);
    let mut terminal = Terminal::new(backend)?;
    let result = app::run_app(&mut terminal, state, client);
    disable_raw_mode()?;
    execute!(
        terminal.backend_mut(),
        LeaveAlternateScreen,
        crossterm::event::DisableMouseCapture
    )?;
    terminal.show_cursor()?;
    if let Err(err) = result {
        eprintln!("TUI 运行失败: {err}");
        return Err(err.into());
    }
    Ok(())
}
