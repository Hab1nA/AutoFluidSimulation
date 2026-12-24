//! AutoFluid TUI: a pure API client (HTTP + SSE) for the daemon.
pub mod api;
mod app;
mod settings;
mod state;
mod textbuf;
mod ui;
use crate::api::ApiClient;
use crate::state::AppState;
use crossterm::event::{DisableMouseCapture, EnableMouseCapture};
use crossterm::execute;
use crossterm::terminal::*;
use ratatui::{backend::CrosstermBackend, Terminal};
use std::io;
pub fn run_tui() -> Result<(), Box<dyn std::error::Error>> {
    let client = ApiClient::from_env();
    let state = AppState::new(client.base_url().to_string());
    enable_raw_mode()?;
    let mut stdout = io::stdout();
    execute!(stdout, EnterAlternateScreen, EnableMouseCapture)?;
    let mut terminal = Terminal::new(CrosstermBackend::new(stdout))?;
    let result = app::run_app(&mut terminal, state, client);
    disable_raw_mode()?;
    execute!(
        terminal.backend_mut(),
        LeaveAlternateScreen,
        DisableMouseCapture
    )?;
    terminal.show_cursor()?;
    result.inspect_err(|err| eprintln!("TUI 运行失败: {err}"))?;
    Ok(())
}
