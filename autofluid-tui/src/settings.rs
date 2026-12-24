use crate::api::ConfigField;
use crate::textbuf::TextBuffer;
use serde_json::Value;
#[derive(Debug, Clone)]
pub struct EditState(pub String, pub String, pub TextBuffer);
#[derive(Debug, Clone, Default)]
pub struct SettingsState {
    pub fields: Vec<ConfigField>,
    pub selected: usize,
    pub editing: Option<EditState>,
    pub error: Option<String>,
    pub loaded: bool,
}
impl SettingsState {
    pub fn set_fields(&mut self, fields: Vec<ConfigField>) {
        self.fields = fields;
        self.loaded = true;
        self.error = None;
        self.selected = self.selected.min(self.fields.len().saturating_sub(1));
    }
    pub fn set_error(&mut self, message: impl Into<String>) {
        self.error = Some(message.into());
    }
    pub fn move_selection(&mut self, delta: isize) {
        if !self.fields.is_empty() {
            let next = self.selected.saturating_add_signed(delta);
            self.selected = next.min(self.fields.len() - 1);
        }
    }
    pub fn start_edit(&mut self) {
        let Some(field) = self.fields.get(self.selected) else {
            return;
        };
        let buffer = TextBuffer::from_str(&format_field_value(field));
        self.editing = Some(EditState(field.path.clone(), field.kind.clone(), buffer));
        self.error = None;
    }
    pub fn cancel_edit(&mut self) {
        self.editing = None;
    }
    pub fn commit_edit(&mut self) -> Option<(String, Value)> {
        let editing = self.editing.take()?;
        match parse_field_value(&editing.1, &editing.2.as_string()) {
            Ok(value) => {
                self.error = None;
                Some((editing.0, value))
            }
            Err(err) => {
                self.error = Some(err);
                self.editing = Some(editing);
                None
            }
        }
    }
}
pub fn format_field_value(field: &ConfigField) -> String {
    match &field.value {
        Value::String(text) => text.clone(),
        Value::Null => "null".to_string(),
        other => other.to_string(),
    }
}
pub fn parse_field_value(kind: &str, text: &str) -> Result<Value, String> {
    let trimmed = text.trim();
    match kind {
        "boolean" => match trimmed.to_ascii_lowercase().as_str() {
            "true" | "1" | "yes" | "on" => Ok(Value::Bool(true)),
            "false" | "0" | "no" | "off" => Ok(Value::Bool(false)),
            _ => Err("布尔值应为 true/false".to_string()),
        },
        "integer" => trimmed
            .parse::<i64>()
            .map(Value::from)
            .map_err(|_| format!("整数格式无效: {trimmed}")),
        "number" => {
            let value: f64 = trimmed
                .parse()
                .map_err(|_| format!("数值格式无效: {trimmed}"))?;
            serde_json::Number::from_f64(value)
                .map(Value::Number)
                .ok_or_else(|| "数值无效".to_string())
        }
        "object" | "array" => {
            serde_json::from_str::<Value>(trimmed).map_err(|e| format!("JSON 格式无效: {e}"))
        }
        "null" if trimmed.is_empty() || trimmed.eq_ignore_ascii_case("null") => Ok(Value::Null),
        "null" => serde_json::from_str(trimmed).map_err(|e| format!("值无效: {e}")),
        _ => Ok(Value::String(text.to_string())),
    }
}
pub fn ensure_visible(selected: usize, scroll: &mut usize, visible: usize) {
    if visible > 0 {
        let floor = selected.saturating_sub(visible - 1);
        *scroll = (*scroll).min(selected).max(floor);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn parses_and_formats_config_values() {
        assert_eq!(
            parse_field_value("integer", "42").map(|v| v.as_i64()),
            Ok(Some(42))
        );
        assert!(parse_field_value("integer", "x").is_err());
        let field = ConfigField {
            path: "daemon.listen".into(),
            kind: "str".into(),
            value: serde_json::json!("127.0.0.1:8787"),
        };
        assert_eq!(format_field_value(&field), "127.0.0.1:8787");
    }
}
