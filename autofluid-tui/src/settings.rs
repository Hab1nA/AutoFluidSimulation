use serde_json::Value;

use crate::api::ConfigField;
use crate::textbuf::TextBuffer;

/// Editing state for one schema field.
#[derive(Debug, Clone)]
pub struct EditState {
    pub path: String,
    pub kind: String,
    pub buffer: TextBuffer,
}

/// Schema-driven settings form backed by `/api/v1/config/schema`.
#[derive(Debug, Clone, Default)]
pub struct SettingsState {
    pub fields: Vec<ConfigField>,
    pub selected: usize,
    pub scroll: usize,
    pub editing: Option<EditState>,
    pub error: Option<String>,
    pub loading: bool,
    pub loaded: bool,
}

impl SettingsState {
    pub fn new() -> Self {
        Self {
            loading: true,
            ..Self::default()
        }
    }

    pub fn set_fields(&mut self, fields: Vec<ConfigField>) {
        self.fields = fields;
        self.loading = false;
        self.loaded = true;
        self.error = None;
        if self.fields.is_empty() {
            self.selected = 0;
        } else if self.selected >= self.fields.len() {
            self.selected = self.fields.len() - 1;
        }
    }

    pub fn set_error(&mut self, message: impl Into<String>) {
        self.error = Some(message.into());
        self.loading = false;
    }

    pub fn move_selection(&mut self, delta: isize) {
        if self.fields.is_empty() {
            return;
        }
        let len = self.fields.len() as isize;
        let next = (self.selected as isize + delta).clamp(0, len - 1);
        self.selected = next as usize;
    }

    pub fn start_edit(&mut self) -> bool {
        let Some(field) = self.fields.get(self.selected) else {
            return false;
        };
        self.editing = Some(EditState {
            path: field.path.clone(),
            kind: field.kind.clone(),
            buffer: TextBuffer::from_str(&format_field_value(field)),
        });
        self.error = None;
        true
    }

    pub fn cancel_edit(&mut self) {
        self.editing = None;
    }

    /// Validate and return `(path, value)` for the commit.
    pub fn commit_edit(&mut self) -> Option<(String, Value)> {
        let editing = self.editing.clone()?;
        let text = editing.buffer.as_string();
        match parse_field_value(&editing.kind, &text) {
            Ok(value) => {
                self.editing = None;
                self.error = None;
                Some((editing.path, value))
            }
            Err(err) => {
                self.error = Some(err);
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
            let number: f64 = trimmed
                .parse()
                .map_err(|_| format!("数值格式无效: {trimmed}"))?;
            serde_json::Number::from_f64(number)
                .map(Value::Number)
                .ok_or_else(|| "数值无效".to_string())
        }
        "object" | "array" => {
            serde_json::from_str::<Value>(trimmed).map_err(|err| format!("JSON 格式无效: {err}"))
        }
        "null" => {
            if trimmed.is_empty() || trimmed.eq_ignore_ascii_case("null") {
                Ok(Value::Null)
            } else {
                serde_json::from_str(trimmed).map_err(|err| format!("值无效: {err}"))
            }
        }
        _ => Ok(Value::String(text.to_string())),
    }
}

/// Keep the selected row visible in a list of `visible` rows.
pub fn ensure_visible(selected: usize, scroll: &mut usize, visible: usize) {
    if visible == 0 {
        return;
    }
    if selected < *scroll {
        *scroll = selected;
    } else if selected >= *scroll + visible {
        *scroll = selected.saturating_sub(visible - 1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn parse_scalar_and_composite_values() {
        assert_eq!(
            parse_field_value("boolean", "TRUE").expect("bool"),
            Value::Bool(true)
        );
        assert_eq!(
            parse_field_value("boolean", "no").expect("bool"),
            Value::Bool(false)
        );
        assert_eq!(parse_field_value("integer", "42").expect("int"), json!(42));
        assert_eq!(
            parse_field_value("number", "0.25").expect("num"),
            json!(0.25)
        );
        assert_eq!(
            parse_field_value("object", r#"{"a":1}"#).expect("obj"),
            json!({"a": 1})
        );
        assert_eq!(
            parse_field_value("array", "[1,2]").expect("arr"),
            json!([1, 2])
        );
        assert!(parse_field_value("boolean", "maybe").is_err());
        assert!(parse_field_value("integer", "x").is_err());
        assert!(parse_field_value("number", "x").is_err());
        assert!(parse_field_value("object", "not json").is_err());
        assert_eq!(
            parse_field_value("string", "  keep spaces ").expect("str"),
            json!("  keep spaces ")
        );
    }

    #[test]
    fn edit_commit_returns_path_and_value() {
        let mut settings = SettingsState::new();
        settings.set_fields(vec![ConfigField {
            path: "daemon.listen".into(),
            kind: "string".into(),
            value: json!("127.0.0.1:8787"),
        }]);
        assert!(settings.start_edit());
        let editing = settings.editing.as_mut().expect("editing");
        editing.buffer.set("0.0.0.0:9999");
        let committed = settings.commit_edit().expect("commit");
        assert_eq!(committed.0, "daemon.listen");
        assert_eq!(committed.1, json!("0.0.0.0:9999"));
        assert!(settings.editing.is_none());
        assert!(settings.error.is_none());
    }

    #[test]
    fn invalid_edit_keeps_editing_and_sets_error() {
        let mut settings = SettingsState::new();
        settings.set_fields(vec![ConfigField {
            path: "daemon.lease_ttl_seconds".into(),
            kind: "number".into(),
            value: json!(45.0),
        }]);
        settings.start_edit();
        settings
            .editing
            .as_mut()
            .expect("editing")
            .buffer
            .set("abc");
        assert!(settings.commit_edit().is_none());
        assert!(settings.editing.is_some());
        assert!(settings.error.as_deref().unwrap_or("").contains("数值"));
    }

    #[test]
    fn selection_clamps_and_scrolls() {
        let mut settings = SettingsState::new();
        settings.set_fields(vec![
            ConfigField {
                path: "a".into(),
                kind: "string".into(),
                value: json!("1"),
            },
            ConfigField {
                path: "b".into(),
                kind: "string".into(),
                value: json!("2"),
            },
        ]);
        settings.move_selection(-5);
        assert_eq!(settings.selected, 0);
        settings.move_selection(10);
        assert_eq!(settings.selected, 1);
        let mut scroll = 0;
        ensure_visible(5, &mut scroll, 3);
        assert_eq!(scroll, 3);
        ensure_visible(1, &mut scroll, 3);
        assert_eq!(scroll, 1);
        ensure_visible(0, &mut scroll, 0);
        assert_eq!(scroll, 1);
    }
}
