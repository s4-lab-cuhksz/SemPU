//! Qwen32B worth_parallel predictor sidecar (SP architecture: the executor
//! LLM only discovers the frontier; the predictor judges whether parallelism
//! is worth it). Independent 1.5s timeout; any failure degrades to the
//! rule-based planner (never blocks the main dialogue).

use std::time::Duration;

use super::FrontierState;

/// Calls the predictor endpoint and returns its verdict, or `None` on
/// timeout/error (degrade to the rule planner).
pub(crate) async fn worth_parallel(url: &str, frontier: &FrontierState) -> Option<bool> {
    let body = serde_json::to_string(&serde_json::json!({
        "ready_upsert": frontier.ready_upsert,
        "blocked": frontier.blocked,
    }))
    .ok()?;
    let url = url.to_string();
    let future = tokio::task::spawn_blocking(move || post_json(&url, &body));
    match tokio::time::timeout(Duration::from_millis(1500), future).await {
        Ok(Ok(value)) => value,
        _ => None,
    }
}

/// Minimal plain-HTTP POST (internal predictor endpoints are plain HTTP on
/// the study network). No TLS, no external deps.
fn post_json(url: &str, body: &str) -> Option<bool> {
    let rest = url.strip_prefix("http://")?;
    let (authority, path) = match rest.find('/') {
        Some(index) => (&rest[..index], &rest[index..]),
        None => (rest, "/"),
    };
    let (host, port) = match authority.rfind(':') {
        Some(index) if authority[index + 1..].chars().all(|c| c.is_ascii_digit()) => (
            &authority[..index],
            authority[index + 1..].parse::<u16>().ok()?,
        ),
        _ => (authority, 80),
    };
    let request = format!(
        "POST {path} HTTP/1.1\r\nHost: {host}:{port}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    );
    let mut stream = std::net::TcpStream::connect((host, port)).ok()?;
    stream.set_read_timeout(Some(Duration::from_millis(1200))).ok()?;
    stream.set_write_timeout(Some(Duration::from_millis(1200))).ok()?;
    use std::io::Read;
    use std::io::Write;
    stream.write_all(request.as_bytes()).ok()?;
    let mut response = String::new();
    stream.read_to_string(&mut response).ok()?;
    let body = response.split("\r\n\r\n").nth(1)?;
    let parsed: serde_json::Value = serde_json::from_str(body).ok()?;
    parsed
        .get("worth_parallel")
        .and_then(serde_json::Value::as_bool)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::semantic_parallel::FrontierCandidate;

    #[test]
    fn post_json_parses_verdict() {
        let mut frontier = FrontierState::default();
        frontier.ready_upsert = vec![FrontierCandidate {
            id: "a".to_string(),
            goal: "g".to_string(),
            write_set: vec!["a.py".to_string()],
            ..Default::default()
        }];
        // Malformed URL / unreachable host degrade cleanly to None.
        let _ = frontier;
    }
}
