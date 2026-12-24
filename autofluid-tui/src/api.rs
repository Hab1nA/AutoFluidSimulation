use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::io::{BufRead, BufReader};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;
pub const DEFAULT_API_URL: &str = "http://127.0.0.1:8787";
macro_rules! model {
    ($name:ident { $( $(#[$meta:meta])* $field:ident: $ty:ty ),* $(,)? }) => {
        #[derive(Debug, Clone, Default, Deserialize, Serialize)] #[serde(default)] pub struct $name { $( $(#[$meta])* pub $field: $ty, )* }
    };
}
macro_rules! api {
    ($($name:ident($method:literal, $path:literal)),* $(,)?) => {
        $(pub fn $name(&self) -> Result<Value, String> { self.request($method, $path, None) })*
    };
}
macro_rules! job_api {
    ($($name:ident => $action:literal),* $(,)?) => {
        $(pub fn $name(&self, job_id: &str) -> Result<Value, String> {
            self.request("POST", &format!("/api/v1/jobs/{}/{}", encode_path_segment(job_id), $action), None)
        })*
    };
}
model! { WorkersSummary { online: u64, total: u64 } }
model! { RunInfo { run_id: String, pipeline_id: String, status: String, created_at: f64, config_count: u64, counts: BTreeMap<String, BTreeMap<String, u64>> } }
model! { StateResponse { engine_status: String, run: Option<RunInfo>, workers: WorkersSummary, last_event_id: u64 } }
model! { JobView { job_id: String, run_id: String, config_key: String, stage: String, status: String, attempt_no: u32, generation: u32, lease_owner: Option<String>, error: String, updated_at: f64 } }
model! { JobsResponse { jobs: Vec<JobView> } }
model! { LogEntry { id: u64, ts: f64, job_id: Option<String>, worker_id: Option<String>, stream: String, text: String } }
model! { LogsResponse { entries: Vec<LogEntry>, last_id: u64 } }
model! { WorkerView { worker_id: String, hostname: String, capabilities: Vec<String>, version: String, connected: bool, max_jobs: u32, last_seen_at: Option<f64> } }
model! { WorkersResponse { workers: Vec<WorkerView> } }
model! { ConfigField { path: String, #[serde(rename = "type")] kind: String, value: Value } }
model! { SchemaResponse { fields: Vec<ConfigField> } }
model! { SseEvent { id: u64, event_type: String, data: Value } }
#[derive(Debug, Clone)]
pub enum StreamEvent {
    Event(SseEvent),
    Disconnected(String),
}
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
            let empty = self.event_type.is_empty();
            let event_type = [self.event_type.as_str(), "message"][empty as usize].to_string();
            let event = SseEvent {
                id: self.id.unwrap_or(0),
                event_type,
                data: serde_json::from_str(&self.data_lines.join("\n")).unwrap_or(Value::Null),
            };
            self.reset();
            return Some(event);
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
        *self = Self::default();
    }
}
pub fn encode_path_segment(value: &str) -> String {
    let mut out = String::new();
    for byte in value.bytes() {
        if byte.is_ascii_alphanumeric() || b"-_.~".contains(&byte) {
            out.push(byte as char);
        } else {
            out.push_str(&format!("%{byte:02X}"));
        }
    }
    out
}
#[derive(Clone)]
pub struct ApiClient(String, String);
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
        Self(base_url.into(), token.into())
    }
    pub fn base_url(&self) -> &str {
        &self.0
    }
    fn agent(&self, timeout_secs: u64) -> ureq::Agent {
        ureq::AgentBuilder::new()
            .timeout_connect(Duration::from_secs(5))
            .timeout(Duration::from_secs(timeout_secs))
            .build()
    }
    fn url(&self, path: &str) -> String {
        format!("{}{}", self.0.trim_end_matches('/'), path)
    }
    fn apply_auth(&self, req: ureq::Request) -> ureq::Request {
        if self.1.is_empty() {
            return req;
        }
        req.set("Authorization", &format!("Bearer {}", self.1))
    }
    fn request(&self, method: &str, path: &str, body: Option<&Value>) -> Result<Value, String> {
        let timeout = if method == "PUT" { 120 } else { 30 };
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
                let raw = response.into_string();
                let text = raw.map_err(|e| format!("读取响应失败: {e}"))?;
                if text.trim().is_empty() {
                    return Ok(Value::Null);
                }
                serde_json::from_str(&text).map_err(|e| format!("解析响应失败: {e}"))
            }
            Err(ureq::Error::Status(code, response)) => {
                let text = response.into_string().unwrap_or_default();
                let value: Value = serde_json::from_str(&text).unwrap_or(Value::Null);
                let detail = value.get("detail").and_then(Value::as_str).unwrap_or(&text);
                Err(format!("HTTP {code}: {detail}"))
            }
            Err(err) => Err(format!("连接失败: {err}")),
        }
    }
    fn get_json<T: for<'de> Deserialize<'de>>(&self, path: &str) -> Result<T, String> {
        let value = self.request("GET", path, None)?;
        serde_json::from_value(value).map_err(|e| format!("响应结构不符: {e}"))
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
        let schema: SchemaResponse = self.get_json("/api/v1/config/schema")?;
        Ok(schema.fields)
    }
    api! {
        start("POST", "/api/v1/pipeline/start"), pause("POST", "/api/v1/pipeline/pause"), stop("POST", "/api/v1/pipeline/stop"),
        doctor("GET", "/api/v1/doctor"), reload_config("POST", "/api/v1/config/reload")
    }
    job_api! { retry => "retry", cancel => "cancel", reset => "reset" }
    pub fn put_config_path(&self, path: &str, value: &Value) -> Result<Value, String> {
        let body = json!({"path": path, "value": value});
        self.request("PUT", "/api/v1/config", Some(&body))
    }
    pub fn stream_events<F: FnMut(StreamEvent)>(&self, since: u64, stop: &AtomicBool, mut f: F) {
        let agent = self.agent(3600);
        let url = self.url(&format!("/api/v1/events?since={since}"));
        let request = self.apply_auth(agent.request("GET", &url));
        match request.call() {
            Ok(response) => {
                let reader = BufReader::new(response.into_reader());
                let mut parser = SseParser::new();
                for line in reader.lines() {
                    if stop.load(Ordering::Relaxed) {
                        return;
                    }
                    match line {
                        Ok(text) => parser.feed_line(&text).map(|e| f(StreamEvent::Event(e))),
                        Err(err) => {
                            let msg = format!("事件流读取失败: {err}");
                            f(StreamEvent::Disconnected(msg));
                            return;
                        }
                    };
                }
                f(StreamEvent::Disconnected("事件流结束".into()));
            }
            Err(ureq::Error::Status(code, response)) => {
                let text = response.into_string().unwrap_or_default();
                let msg = format!("SSE HTTP {code}: {}", text.trim());
                f(StreamEvent::Disconnected(msg));
            }
            Err(err) => f(StreamEvent::Disconnected(format!("SSE 连接失败: {err}"))),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn parses_sse_event_and_encodes_path() {
        let mut parser = SseParser::new();
        assert!(parser.feed_line("id: 7").is_none());
        assert!(parser.feed_line("event: state").is_none());
        assert!(parser.feed_line("data: {\"ok\":true}").is_none());
        let event = parser.feed_line("").expect("event");
        assert_eq!((event.id, event.event_type.as_str()), (7, "state"));
        assert_eq!(event.data["ok"].as_bool(), Some(true));
        assert_eq!(encode_path_segment("job/a b"), "job%2Fa%20b");
    }
}
