use std::collections::BTreeMap;
use std::io::{BufRead, BufReader};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use serde::{Deserialize, Serialize};
use serde_json::Value;

pub const DEFAULT_API_URL: &str = "http://127.0.0.1:8787";

#[derive(Debug, Clone, Default, Deserialize, Serialize)]
pub struct WorkersSummary {
    #[serde(default)]
    pub online: u64,
    #[serde(default)]
    pub total: u64,
}

#[derive(Debug, Clone, Default, Deserialize, Serialize)]
pub struct RunInfo {
    #[serde(default)]
    pub run_id: String,
    #[serde(default)]
    pub pipeline_id: String,
    #[serde(default)]
    pub status: String,
    #[serde(default)]
    pub created_at: f64,
    #[serde(default)]
    pub config_count: u64,
    #[serde(default)]
    pub counts: BTreeMap<String, BTreeMap<String, u64>>,
}

#[derive(Debug, Clone, Default, Deserialize, Serialize)]
pub struct StateResponse {
    #[serde(default)]
    pub engine_status: String,
    #[serde(default)]
    pub run: Option<RunInfo>,
    #[serde(default)]
    pub workers: WorkersSummary,
    #[serde(default)]
    pub last_event_id: u64,
}

#[derive(Debug, Clone, Default, Deserialize, Serialize)]
pub struct JobView {
    #[serde(default)]
    pub job_id: String,
    #[serde(default)]
    pub run_id: String,
    #[serde(default)]
    pub config_key: String,
    #[serde(default)]
    pub stage: String,
    #[serde(default)]
    pub status: String,
    #[serde(default)]
    pub attempt_no: u32,
    #[serde(default)]
    pub generation: u32,
    #[serde(default)]
    pub lease_owner: Option<String>,
    #[serde(default)]
    pub error: String,
    #[serde(default)]
    pub updated_at: f64,
}

#[derive(Debug, Clone, Default, Deserialize, Serialize)]
pub struct JobsResponse {
    #[serde(default)]
    pub jobs: Vec<JobView>,
}

#[derive(Debug, Clone, Default, Deserialize, Serialize)]
pub struct LogEntry {
    #[serde(default)]
    pub id: u64,
    #[serde(default)]
    pub ts: f64,
    #[serde(default)]
    pub job_id: Option<String>,
    #[serde(default)]
    pub worker_id: Option<String>,
    #[serde(default)]
    pub stream: String,
    #[serde(default)]
    pub text: String,
}

#[derive(Debug, Clone, Default, Deserialize, Serialize)]
pub struct LogsResponse {
    #[serde(default)]
    pub entries: Vec<LogEntry>,
    #[serde(default)]
    pub last_id: u64,
}

#[derive(Debug, Clone, Default, Deserialize, Serialize)]
pub struct WorkerView {
    #[serde(default)]
    pub worker_id: String,
    #[serde(default)]
    pub hostname: String,
    #[serde(default)]
    pub capabilities: Vec<String>,
    #[serde(default)]
    pub version: String,
    #[serde(default)]
    pub connected: bool,
    #[serde(default)]
    pub max_jobs: u32,
    #[serde(default)]
    pub last_seen_at: Option<f64>,
}

#[derive(Debug, Clone, Default, Deserialize, Serialize)]
pub struct WorkersResponse {
    #[serde(default)]
    pub workers: Vec<WorkerView>,
}

#[derive(Debug, Clone, Default, Deserialize, Serialize)]
pub struct ConfigField {
    #[serde(default)]
    pub path: String,
    #[serde(rename = "type", default)]
    pub kind: String,
    #[serde(default)]
    pub value: Value,
}

#[derive(Debug, Clone, Default, Deserialize, Serialize)]
pub struct SchemaResponse {
    #[serde(default)]
    pub fields: Vec<ConfigField>,
}

#[derive(Debug, Clone, Default)]
pub struct SseEvent {
    pub id: u64,
    pub event_type: String,
    pub data: Value,
}

#[derive(Debug, Clone)]
pub enum StreamEvent {
    Event(SseEvent),
    Disconnected(String),
}

/// Incremental SSE line parser (ids, event names, multi-line data, comments).
#[derive(Debug, Default)]
pub struct SseParser {
    id: Option<u64>,
    event_type: String,
    data_lines: Vec<String>,
}

impl SseParser {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn feed_line(&mut self, raw: &str) -> Option<SseEvent> {
        let line = raw.trim_end_matches('\r');
        if line.is_empty() {
            if self.data_lines.is_empty() {
                self.reset();
                return None;
            }
            let data_text = self.data_lines.join("\n");
            let data = serde_json::from_str(&data_text).unwrap_or(Value::Null);
            let event = SseEvent {
                id: self.id.unwrap_or(0),
                event_type: if self.event_type.is_empty() {
                    "message".to_string()
                } else {
                    self.event_type.clone()
                },
                data,
            };
            self.reset();
            return Some(event);
        }
        if line.starts_with(':') {
            return None;
        }
        if let Some(rest) = line.strip_prefix("id:") {
            self.id = rest.trim().parse().ok();
        } else if let Some(rest) = line.strip_prefix("event:") {
            self.event_type = rest.trim().to_string();
        } else if let Some(rest) = line.strip_prefix("data:") {
            self.data_lines.push(rest.trim_start().to_string());
        }
        None
    }

    fn reset(&mut self) {
        self.id = None;
        self.event_type.clear();
        self.data_lines.clear();
    }
}

pub fn encode_path_segment(value: &str) -> String {
    let mut out = String::new();
    for byte in value.bytes() {
        let ch = byte as char;
        if ch.is_ascii_alphanumeric() || matches!(ch, '-' | '_' | '.' | '~') {
            out.push(ch);
        } else {
            out.push_str(&format!("%{byte:02X}"));
        }
    }
    out
}

#[derive(Clone)]
pub struct ApiClient {
    base_url: String,
    token: String,
}

impl ApiClient {
    pub fn from_env() -> Self {
        let base_url = std::env::var("AUTOFLUID_API_URL")
            .ok()
            .filter(|value| !value.trim().is_empty())
            .unwrap_or_else(|| DEFAULT_API_URL.to_string());
        let token = std::env::var("AUTOFLUID_API_TOKEN").unwrap_or_default();
        Self::new(base_url, token)
    }

    pub fn new(base_url: impl Into<String>, token: impl Into<String>) -> Self {
        Self {
            base_url: base_url.into(),
            token: token.into(),
        }
    }

    pub fn base_url(&self) -> &str {
        &self.base_url
    }

    fn agent(&self, timeout_secs: u64) -> ureq::Agent {
        ureq::AgentBuilder::new()
            .timeout_connect(Duration::from_secs(5))
            .timeout(Duration::from_secs(timeout_secs))
            .build()
    }

    fn url(&self, path: &str) -> String {
        format!("{}{}", self.base_url.trim_end_matches('/'), path)
    }

    fn apply_auth(&self, request: ureq::Request) -> ureq::Request {
        if self.token.is_empty() {
            request
        } else {
            request.set("Authorization", &format!("Bearer {}", self.token))
        }
    }

    fn request(&self, method: &str, path: &str, body: Option<&Value>) -> Result<Value, String> {
        let timeout = match method {
            "PUT" => 120,
            _ => 30,
        };
        let agent = self.agent(timeout);
        let request = self.apply_auth(agent.request(method, &self.url(path)));
        let result = match body {
            Some(value) => request
                .set("Content-Type", "application/json")
                .send_json(value.clone()),
            None => request.call(),
        };
        match result {
            Ok(response) => {
                let text = response
                    .into_string()
                    .map_err(|err| format!("读取响应失败: {err}"))?;
                if text.trim().is_empty() {
                    Ok(Value::Null)
                } else {
                    serde_json::from_str(&text).map_err(|err| format!("解析响应失败: {err}"))
                }
            }
            Err(ureq::Error::Status(code, response)) => {
                let text = response.into_string().unwrap_or_default();
                let detail = serde_json::from_str::<Value>(&text)
                    .ok()
                    .and_then(|value| {
                        value
                            .get("detail")
                            .and_then(|detail| detail.as_str().map(str::to_string))
                    })
                    .unwrap_or(text);
                Err(format!("HTTP {code}: {detail}"))
            }
            Err(err) => Err(format!("连接失败: {err}")),
        }
    }

    fn get_json<T: for<'de> Deserialize<'de>>(&self, path: &str) -> Result<T, String> {
        let value = self.request("GET", path, None)?;
        serde_json::from_value(value).map_err(|err| format!("响应结构不符: {err}"))
    }

    pub fn get_state(&self) -> Result<StateResponse, String> {
        self.get_json("/api/v1/state")
    }

    pub fn get_jobs(&self) -> Result<Vec<JobView>, String> {
        Ok(self.get_json::<JobsResponse>("/api/v1/jobs")?.jobs)
    }

    pub fn get_logs(&self, since: u64) -> Result<LogsResponse, String> {
        self.get_json(&format!("/api/v1/logs?since={since}&limit=500"))
    }

    pub fn get_workers(&self) -> Result<Vec<WorkerView>, String> {
        Ok(self.get_json::<WorkersResponse>("/api/v1/workers")?.workers)
    }

    pub fn get_schema(&self) -> Result<Vec<ConfigField>, String> {
        Ok(self
            .get_json::<SchemaResponse>("/api/v1/config/schema")?
            .fields)
    }

    pub fn start(&self) -> Result<Value, String> {
        self.request("POST", "/api/v1/pipeline/start", None)
    }

    pub fn pause(&self) -> Result<Value, String> {
        self.request("POST", "/api/v1/pipeline/pause", None)
    }

    pub fn stop(&self) -> Result<Value, String> {
        self.request("POST", "/api/v1/pipeline/stop", None)
    }

    pub fn retry(&self, job_id: &str) -> Result<Value, String> {
        self.request(
            "POST",
            &format!("/api/v1/jobs/{}/retry", encode_path_segment(job_id)),
            None,
        )
    }

    pub fn cancel(&self, job_id: &str) -> Result<Value, String> {
        self.request(
            "POST",
            &format!("/api/v1/jobs/{}/cancel", encode_path_segment(job_id)),
            None,
        )
    }

    pub fn reset(&self, job_id: &str) -> Result<Value, String> {
        self.request(
            "POST",
            &format!("/api/v1/jobs/{}/reset", encode_path_segment(job_id)),
            None,
        )
    }

    pub fn doctor(&self) -> Result<Value, String> {
        self.request("GET", "/api/v1/doctor", None)
    }

    pub fn put_config_path(&self, path: &str, value: &Value) -> Result<Value, String> {
        self.request(
            "PUT",
            "/api/v1/config",
            Some(&serde_json::json!({"path": path, "value": value})),
        )
    }

    pub fn reload_config(&self) -> Result<Value, String> {
        self.request("POST", "/api/v1/config/reload", None)
    }

    /// Blocking SSE stream loop; invokes `on_event` for each event or disconnect.
    pub fn stream_events<F: FnMut(StreamEvent)>(
        &self,
        since: u64,
        stop: &AtomicBool,
        mut on_event: F,
    ) {
        let agent = self.agent(3600);
        let request = self
            .apply_auth(agent.request("GET", &self.url(&format!("/api/v1/events?since={since}"))));
        match request.call() {
            Ok(response) => {
                let reader = BufReader::new(response.into_reader());
                let mut parser = SseParser::new();
                for line in reader.lines() {
                    if stop.load(Ordering::Relaxed) {
                        return;
                    }
                    match line {
                        Ok(text) => {
                            if let Some(event) = parser.feed_line(&text) {
                                on_event(StreamEvent::Event(event));
                            }
                        }
                        Err(err) => {
                            on_event(StreamEvent::Disconnected(format!("事件流读取失败: {err}")));
                            return;
                        }
                    }
                }
                on_event(StreamEvent::Disconnected("事件流结束".to_string()));
            }
            Err(ureq::Error::Status(code, response)) => {
                let text = response.into_string().unwrap_or_default();
                on_event(StreamEvent::Disconnected(format!(
                    "SSE HTTP {code}: {}",
                    text.trim()
                )));
            }
            Err(err) => {
                on_event(StreamEvent::Disconnected(format!("SSE 连接失败: {err}")));
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sse_parser_emits_event_on_blank_line() {
        let mut parser = SseParser::new();
        assert!(parser.feed_line("id: 12").is_none());
        assert!(parser.feed_line("event: job.log").is_none());
        assert!(parser
            .feed_line(r#"data: {"payload": {"chunk": "hi"}}"#)
            .is_none());
        let event = parser.feed_line("").expect("event");
        assert_eq!(event.id, 12);
        assert_eq!(event.event_type, "job.log");
        assert_eq!(event.data["payload"]["chunk"], "hi");
    }

    #[test]
    fn sse_parser_ignores_comments_and_empty_frames() {
        let mut parser = SseParser::new();
        assert!(parser.feed_line(": keepalive").is_none());
        assert!(parser.feed_line("").is_none());
        parser.feed_line("data: {\"a\": 1}");
        let event = parser.feed_line("").expect("event");
        assert_eq!(event.id, 0);
        assert_eq!(event.event_type, "message");
        assert_eq!(event.data["a"], 1);
    }

    #[test]
    fn deserializes_state_and_jobs() {
        let state: StateResponse = serde_json::from_str(
            r#"{"engine_status":"running","run":{"run_id":"r1","pipeline_id":"gen4","status":"active","config_count":2,"counts":{"sw":{"succeeded":1,"pending":1}}},"workers":{"online":1,"total":2},"last_event_id":9}"#,
        )
        .expect("state");
        assert_eq!(state.engine_status, "running");
        assert_eq!(state.run.as_ref().expect("run").config_count, 2);
        assert_eq!(
            state.run.as_ref().expect("run").counts["sw"]["succeeded"],
            1
        );
        assert_eq!(state.workers.online, 1);
        let jobs: JobsResponse = serde_json::from_str(
            r#"{"jobs":[{"job_id":"j1","config_key":"1","stage":"sw","status":"running","attempt_no":2,"generation":1,"lease_owner":"w1","error":""}]}"#,
        )
        .expect("jobs");
        assert_eq!(jobs.jobs[0].attempt_no, 2);
        assert_eq!(jobs.jobs[0].lease_owner.as_deref(), Some("w1"));
    }

    #[test]
    fn env_and_path_encoding() {
        assert_eq!(encode_path_segment("abc-1_2.3"), "abc-1_2.3");
        assert_eq!(encode_path_segment("a/b c"), "a%2Fb%20c");
        let client = ApiClient::new("http://127.0.0.1:8787/", "tok");
        assert_eq!(
            client.url("/api/v1/state"),
            "http://127.0.0.1:8787/api/v1/state"
        );
        assert_eq!(client.base_url(), "http://127.0.0.1:8787/");
    }

    #[test]
    fn config_field_deserializes_type_rename() {
        let field: ConfigField =
            serde_json::from_str(r#"{"path":"daemon.listen","type":"string","value":"x"}"#)
                .expect("field");
        assert_eq!(field.kind, "string");
        assert_eq!(field.value, "x");
    }
}
