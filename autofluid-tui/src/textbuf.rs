use crossterm::event::KeyCode;
#[derive(Debug, Clone, Default)]
pub struct TextBuffer {
    chars: Vec<char>,
    cursor: usize,
}
impl TextBuffer {
    pub fn from_str(text: &str) -> Self {
        let chars: Vec<char> = text.chars().collect();
        let cursor = chars.len();
        Self { chars, cursor }
    }
    pub fn as_string(&self) -> String {
        self.chars.iter().collect()
    }
    pub fn insert_char(&mut self, ch: char) {
        self.chars.insert(self.cursor, ch);
        self.cursor += 1;
    }
    pub fn clear(&mut self) {
        self.chars.clear();
        self.cursor = 0;
    }
    pub fn set(&mut self, text: &str) {
        *self = Self::from_str(text);
    }
    pub fn handle_key(&mut self, code: KeyCode) {
        match code {
            KeyCode::Char(ch) => self.insert_char(ch),
            KeyCode::Backspace if self.cursor > 0 => {
                self.cursor -= 1;
                self.chars.remove(self.cursor);
            }
            KeyCode::Delete if self.cursor < self.chars.len() => {
                self.chars.remove(self.cursor);
            }
            KeyCode::Left => self.cursor = self.cursor.saturating_sub(1),
            KeyCode::Right => self.cursor = (self.cursor + 1).min(self.chars.len()),
            KeyCode::Home => self.cursor = 0,
            KeyCode::End => self.cursor = self.chars.len(),
            _ => {}
        }
    }
    pub fn render_with_cursor(&self) -> String {
        format!("{}█", self.as_string())
    }
}
