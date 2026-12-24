/// Single-line editable text buffer with char-based cursor indexing.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct TextBuffer {
    chars: Vec<char>,
    cursor: usize,
}

#[allow(dead_code)]
impl TextBuffer {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn from_str(text: &str) -> Self {
        let chars: Vec<char> = text.chars().collect();
        let cursor = chars.len();
        Self { chars, cursor }
    }

    pub fn as_string(&self) -> String {
        self.chars.iter().collect()
    }

    pub fn is_empty(&self) -> bool {
        self.chars.is_empty()
    }

    pub fn cursor(&self) -> usize {
        self.cursor
    }

    pub fn insert_char(&mut self, ch: char) {
        self.chars.insert(self.cursor, ch);
        self.cursor += 1;
    }

    pub fn insert_str(&mut self, text: &str) {
        for ch in text.chars() {
            self.insert_char(ch);
        }
    }

    pub fn backspace(&mut self) {
        if self.cursor > 0 {
            self.cursor -= 1;
            self.chars.remove(self.cursor);
        }
    }

    pub fn delete(&mut self) {
        if self.cursor < self.chars.len() {
            self.chars.remove(self.cursor);
        }
    }

    pub fn move_left(&mut self) {
        self.cursor = self.cursor.saturating_sub(1);
    }

    pub fn move_right(&mut self) {
        if self.cursor < self.chars.len() {
            self.cursor += 1;
        }
    }

    pub fn home(&mut self) {
        self.cursor = 0;
    }

    pub fn end(&mut self) {
        self.cursor = self.chars.len();
    }

    pub fn clear(&mut self) {
        self.chars.clear();
        self.cursor = 0;
    }

    pub fn set(&mut self, text: &str) {
        *self = Self::from_str(text);
    }

    /// Render with a block cursor appended at the end.
    pub fn render_with_cursor(&self) -> String {
        format!("{}█", self.as_string())
    }
}

#[cfg(test)]
mod tests {
    use super::TextBuffer;

    #[test]
    fn editing_moves_cursor_and_mutates() {
        let mut buf = TextBuffer::from_str("abc");
        buf.move_left();
        buf.insert_char('中');
        assert_eq!(buf.as_string(), "ab中c");
        buf.backspace();
        assert_eq!(buf.as_string(), "abc");
        buf.home();
        buf.delete();
        assert_eq!(buf.as_string(), "bc");
        buf.end();
        buf.insert_str("de");
        assert_eq!(buf.as_string(), "bcde");
        assert_eq!(buf.render_with_cursor(), "bcde█");
    }

    #[test]
    fn set_and_clear_reset_cursor() {
        let mut buf = TextBuffer::new();
        buf.insert_str("hi");
        assert!(!buf.is_empty());
        buf.set("next");
        assert_eq!(buf.cursor(), 4);
        buf.clear();
        assert!(buf.is_empty());
        assert_eq!(buf.cursor(), 0);
    }
}
