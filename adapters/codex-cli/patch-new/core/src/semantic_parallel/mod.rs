//! SemanticParallel (SemServe) control-plane handshake grafted into Codex core.
//!
//! This module carries the decision-layer state machine of the SemServe
//! handshake protocol:
//!
//! ```text
//! IDLE --report_frontier_state--> REPORTED --predictor--> PREDICTED
//!   --worth_parallel--> OFFERED --LLM choose_execution_mode_v2--> Runtime fork/join --> JOINED
//!   --serial----------> SERIAL (original path)
//! ```
//!
//! The pure protocol pieces (frontier validation, offer construction, join
//! receipt budget) are ported field-by-field from the Python runtime
//! (`runtime-v8-*` / `handshake_h2.py` / `handshake_h3.py`). The observation
//! and context-projection pipeline (C1/C2/H2/H3) runs in this module.
//!
//! Experiment switches (env only, no config plumbing):
//! - `CODEX_SEMANTIC_PARALLEL=1` enables the handshake loop.
//! - `CODEX_SP_WORTH_PARALLEL=0|1` forces the predictor decision;
//!   unset falls back to the rule-based planner (>=2 ready candidates with
//!   pairwise-disjoint write sets).
//! - `CODEX_SP_MAX_WIDTH` caps `safe_width` (default 2).
//! - `CODEX_SP_PREDICTOR_URL` selects the HTTP predictor sidecar
//!   (1.5s timeout, rule-planner fallback).
//! - `CODEX_SP_JOIN_TIMEOUT_SECS` bounds a branch group (default 600).
//! - `CODEX_SP_OFFER_RESPONSE_POLICY=forced_parallel|optional` selects offer
//!   consumption (default forced_parallel; optional is an explicit ablation).
//! - `CODEX_SP_OFFER_RESPONSE_POLICY=forced_parallel|optional` controls accepted
//!   offer responses (default forced_parallel; legacy AGENT_RUNTIME name supported).

use std::collections::BTreeSet;
use std::sync::Mutex;
use std::sync::atomic::{AtomicU64, Ordering};

use serde::Deserialize;
use serde::Serialize;

pub(crate) mod decision;
pub(crate) mod fork;
pub(crate) mod predictor;
mod wire;
pub(crate) use wire::H3Projector;
pub(crate) use wire::HandshakeMemo;

/// H3A budget observed in the SemServe runtime (state pack 131072 / restore 12).
pub(crate) const H3A_STATE_PACK_MAX_CHARS: usize = 131_072;
/// Join receipt budget measured on the wire (SemServe 729 chars).
pub(crate) const JOIN_RECEIPT_MAX_CHARS: usize = 729;

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(crate) struct HandshakeConfig {
    pub(crate) enabled: bool,
    pub(crate) predictor_forced: Option<bool>,
    pub(crate) max_width: usize,
    pub(crate) predictor_url: Option<String>,
}

impl HandshakeConfig {
    pub(crate) fn from_env() -> Self {
        let enabled = std::env::var("CODEX_SEMANTIC_PARALLEL")
            .ok()
            .is_some_and(|v| v == "1" || v.eq_ignore_ascii_case("true"));
        let predictor_forced = std::env::var("CODEX_SP_WORTH_PARALLEL")
            .ok()
            .and_then(|v| match v.as_str() {
                "1" | "true" => Some(true),
                "0" | "false" => Some(false),
                _ => None,
            });
        let max_width = std::env::var("CODEX_SP_MAX_WIDTH")
            .ok()
            .and_then(|v| v.parse::<usize>().ok())
            .unwrap_or(2)
            .clamp(1, 8);
        let predictor_url = std::env::var("CODEX_SP_PREDICTOR_URL").ok();
        Self {
            enabled,
            predictor_forced,
            max_width,
            predictor_url,
        }
    }
}

/// One frontier candidate reported by the model through `report_frontier_state`.
///
/// Field names are frozen: they must match the SFT training distribution of
/// the SemServe `RUNTIME_PARALLEL_OFFER_V2` schema byte-for-byte.
#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq)]
pub(crate) struct FrontierCandidate {
    pub(crate) id: String,
    #[serde(default)]
    pub(crate) goal: String,
    #[serde(default)]
    pub(crate) read_set: Vec<String>,
    #[serde(default)]
    pub(crate) write_set: Vec<String>,
    #[serde(default)]
    pub(crate) owned_outputs: Vec<String>,
    #[serde(default)]
    pub(crate) completion_contract: serde_json::Value,
    #[serde(default)]
    pub(crate) evidence_ids: Vec<String>,
}

#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq)]
pub(crate) struct BlockedCandidate {
    pub(crate) id: String,
    #[serde(default)]
    pub(crate) reason: String,
}

/// Bounded report payload of `report_frontier_state` (report-only; never
/// mutates Runtime facts or executes tools).
#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq)]
pub(crate) struct FrontierState {
    #[serde(default)]
    pub(crate) ready_upsert: Vec<FrontierCandidate>,
    #[serde(default)]
    pub(crate) blocked: Vec<BlockedCandidate>,
}

fn normalize_path(path: &str) -> String {
    let text = path.replace('\\', "/");
    let text = text
        .strip_prefix("/workspace/")
        .map(str::to_owned)
        .unwrap_or(text);
    if text.is_empty() {
        text
    } else {
        // Pure lexical normalization; no filesystem access.
        let mut parts: Vec<&str> = Vec::new();
        for part in text.split('/') {
            match part {
                "" | "." => {}
                ".." => {
                    parts.pop();
                }
                other => parts.push(other),
            }
        }
        parts.join("/")
    }
}

impl FrontierState {
    /// Validate the bounded report. Returns field-level errors the Runtime
    /// receipt carries back to the model for the next repair round (H2
    /// "修复反馈 verbatim" discipline).
    pub(crate) fn validation_errors(&self) -> Vec<String> {
        let mut errors = Vec::new();
        if self.ready_upsert.len() > 8 {
            errors.push("ready_upsert: at most 8 bounded candidates are accepted".to_string());
        }
        let mut seen = BTreeSet::new();
        for (index, candidate) in self.ready_upsert.iter().enumerate() {
            let label = format!("ready_upsert[{index}]");
            if candidate.id.trim().is_empty() {
                errors.push(format!("{label}: missing id"));
            } else if candidate.id.chars().count() > 128 {
                errors.push(format!("{label}: id exceeds 128 characters"));
            } else if !seen.insert(candidate.id.clone()) {
                errors.push(format!("{label}: duplicate id '{}'", candidate.id));
            }
            if candidate.write_set.iter().all(|p| p.trim().is_empty()) {
                errors.push(format!(
                    "{label}: empty write_set; a ready candidate must own outputs"
                ));
            }
            for path in candidate
                .write_set
                .iter()
                .chain(candidate.read_set.iter())
                .chain(candidate.owned_outputs.iter())
            {
                if path.contains('\0') {
                    errors.push(format!("{label}: path contains NUL"));
                }
            }
        }
        for (index, blocked) in self.blocked.iter().enumerate() {
            if blocked.id.trim().is_empty() {
                errors.push(format!("blocked[{index}]: missing id"));
            }
        }
        errors
    }

    /// Normalized write-set membership per candidate (port of the Python
    /// `_affected`/`_path` logic).
    pub(crate) fn normalized_write_sets(&self) -> Vec<BTreeSet<String>> {
        self.ready_upsert
            .iter()
            .map(|candidate| {
                candidate
                    .write_set
                    .iter()
                    .map(|p| normalize_path(p))
                    .filter(|p| !p.is_empty())
                    .collect()
            })
            .collect()
    }

    /// Evidence-grounded validation: every cited `evidence_ids` entry must
    /// resolve to an observed row, and stale reads are never evidence
    /// (C2 "写≠读、陈旧读不算证据" discipline).
    pub(crate) fn validation_errors_with_evidence(&self, evidence: &[EvidenceRow]) -> Vec<String> {
        let mut errors = self.validation_errors();
        let observed: BTreeSet<String> = evidence.iter().map(EvidenceRow::id).collect();
        let stale: BTreeSet<String> = evidence
            .iter()
            .filter(|row| row.stale_after_observed_write)
            .map(EvidenceRow::id)
            .collect();
        for (index, candidate) in self.ready_upsert.iter().enumerate() {
            if !candidate
                .evidence_ids
                .iter()
                .any(|id| !id.trim().is_empty())
            {
                errors.push(format!("ready_upsert[{index}]: cite at least one current runtime_evidence_id from the supplied evidence index"));
            }
            for evidence_id in &candidate.evidence_ids {
                if evidence_id.trim().is_empty() {
                    continue;
                }
                if !observed.contains(evidence_id) {
                    // Convergence path (SP repair discipline): the report
                    // cites a shifted id; the repair feedback carries the
                    // current evidence id range verbatim.
                    let range_hint = if evidence.is_empty() {
                        "no evidence rows observed yet".to_string()
                    } else {
                        format!(
                            "latest observed evidence ids: {}..{}",
                            evidence.first().map(EvidenceRow::id).unwrap_or_default(),
                            evidence.last().map(EvidenceRow::id).unwrap_or_default()
                        )
                    };
                    errors.push(format!(
                        "ready_upsert[{index}]: evidence_ids reference '{evidence_id}' which is not in the observed evidence set ({range_hint}); do not invent facts"
                    ));
                } else if stale.contains(evidence_id) {
                    errors.push(format!(
                        "ready_upsert[{index}]: evidence_ids reference '{evidence_id}' which is stale after an observed write; stale reads are not evidence"
                    ));
                }
            }
        }
        errors
    }

    /// Return the actual admitted subset, not just its size. A count followed
    /// by `take(width)` can accidentally launch a rejected candidate.
    pub(crate) fn admitted_candidates(&self, max_width: usize) -> Vec<FrontierCandidate> {
        let mut admitted: Vec<FrontierCandidate> = Vec::new();
        for candidate in &self.ready_upsert {
            if admitted.len() >= max_width {
                break;
            }
            if admitted
                .iter()
                .all(|other| !candidates_conflict(candidate, other))
            {
                admitted.push(candidate.clone());
            }
        }
        admitted
    }

    pub(crate) fn safe_width(&self, max_width: usize) -> usize {
        self.admitted_candidates(max_width).len()
    }
}

fn paths_overlap(left: &str, right: &str) -> bool {
    let left = normalize_path(left);
    let right = normalize_path(right);
    if left.is_empty() || right.is_empty() {
        return true;
    }
    #[cfg(windows)]
    let (left, right) = (left.to_lowercase(), right.to_lowercase());
    left == right
        || left
            .strip_prefix(&right)
            .is_some_and(|rest| rest.starts_with('/'))
        || right
            .strip_prefix(&left)
            .is_some_and(|rest| rest.starts_with('/'))
}

fn candidates_conflict(left: &FrontierCandidate, right: &FrontierCandidate) -> bool {
    left.write_set.iter().any(|write| {
        right
            .write_set
            .iter()
            .chain(&right.read_set)
            .any(|path| paths_overlap(write, path))
    }) || right
        .write_set
        .iter()
        .any(|write| left.read_set.iter().any(|path| paths_overlap(write, path)))
}

#[derive(Clone, Debug, PartialEq)]
pub(crate) enum HandshakeState {
    Idle,
    Reported { validation_errors: Vec<String> },
    Predicted { worth_parallel: bool },
    Offered { offer_text: String, width: usize },
    Forking { width: usize },
    Joined { receipt: String },
}

impl Default for HandshakeState {
    fn default() -> Self {
        Self::Idle
    }
}

/// Session-level handshake slot (inserted into `thread_extension_data` at
/// session construction; the tool handler and the frontier world-state
/// section read/advance it across sampling steps).
#[derive(Default)]
pub(crate) struct HandshakeShared {
    /// Runtime branch contracts are leaves in this bounded fork implementation.
    pub(crate) runtime_branch: bool,
    /// Model report retained as advisory input for an isolated repair round.
    pub(crate) last_report: Mutex<Option<FrontierState>>,
    pub(crate) state: Mutex<HandshakeState>,
    pub(crate) pending_offer: Mutex<Option<decision::PendingOffer>>,
    pub(crate) decision_notice: Mutex<Option<String>>,
    pub(crate) observation_revision: AtomicU64,
    pub(crate) report_evidence_revision: AtomicU64,
    pub(crate) last_validation_errors: Mutex<Vec<String>>,
    /// C4 memo: synchronized history snapshot published per report round.
    pub(crate) memo: Mutex<HandshakeMemo>,
    /// H3 projector: keeps the base snapshot across handshake rounds.
    pub(crate) h3: Mutex<H3Projector>,
    /// Observed evidence rows (read/write observations with seq + staleness),
    /// the C2 observation set used for evidence-grounded discovery.
    pub(crate) evidence: Mutex<Vec<EvidenceRow>>,
    /// Evidence length observed at the last report round: new observations
    /// since then re-arm the SP per-epoch report round.
    pub(crate) last_reported_evidence_len: Mutex<usize>,
    /// Tool-state-change trigger: set when an ordinary tool completion
    /// changed observed state; the next sampling request becomes the forced
    /// report round (SP's tool-event-driven handshake trigger).
    pub(crate) pending_report_round: Mutex<bool>,
    /// Cooldown counter for shell-side state-change triggers (batch-boundary
    /// discipline: report after a work burst, not after every tool).
    pub(crate) tool_completion_counter: Mutex<usize>,
}

/// One observed tool row (C2 evidence unit).
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct EvidenceRow {
    pub seq: u64,
    pub tool: String,
    pub path: String,
    pub arguments: serde_json::Value,
    pub result: serde_json::Value,
    pub stale_after_observed_write: bool,
}

impl EvidenceRow {
    pub(crate) fn id(&self) -> String {
        format!("ev-{}", self.seq)
    }
}

/// Rebuild the observation set from a conversation snapshot (SP message
/// shape): reads/writes with staleness, exactly like C2.
pub(crate) fn rebuild_evidence(messages: &[serde_json::Value]) -> Vec<EvidenceRow> {
    let mut rows = Vec::new();
    let mut last_write_seq: std::collections::HashMap<String, u64> =
        std::collections::HashMap::new();
    for (index, message) in messages.iter().enumerate() {
        let seq = index as u64 + 1;
        let role = message
            .get("role")
            .and_then(serde_json::Value::as_str)
            .unwrap_or_default();
        if role == "tool" {
            let name = message
                .get("name")
                .and_then(serde_json::Value::as_str)
                .unwrap_or_default()
                .to_string();
            if matches!(
                name.as_str(),
                "read_file" | "write_file" | "edit_file" | "list_files"
            ) {
                let content = message
                    .get("content")
                    .and_then(serde_json::Value::as_str)
                    .unwrap_or_default();
                let parsed = serde_json::from_str::<serde_json::Value>(content)
                    .ok()
                    .filter(serde_json::Value::is_object)
                    .unwrap_or_default();
                let arguments = find_arguments(messages, index);
                let path = parsed
                    .get("path")
                    .or_else(|| arguments.get("path"))
                    .and_then(serde_json::Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                if matches!(name.as_str(), "write_file" | "edit_file") {
                    last_write_seq.insert(path.clone(), seq);
                }
                let stale = matches!(name.as_str(), "read_file" | "list_files")
                    && last_write_seq
                        .get(&path)
                        .is_some_and(|write_seq| *write_seq > seq);
                rows.push(EvidenceRow {
                    seq,
                    tool: name,
                    path,
                    arguments,
                    result: parsed,
                    stale_after_observed_write: stale,
                });
            }
        }
    }
    rows
}

/// Find the arguments of the assistant call that produced tool message at
/// `tool_index` (walking backwards for the matching call id).
fn find_arguments(messages: &[serde_json::Value], tool_index: usize) -> serde_json::Value {
    let call_id = messages[tool_index]
        .get("tool_call_id")
        .and_then(serde_json::Value::as_str)
        .unwrap_or_default();
    if call_id.is_empty() {
        return serde_json::Value::Object(Default::default());
    }
    for message in messages[..tool_index].iter().rev() {
        if let Some(calls) = message
            .get("tool_calls")
            .and_then(serde_json::Value::as_array)
        {
            for call in calls {
                if call.get("id").and_then(serde_json::Value::as_str) == Some(call_id) {
                    let function = call
                        .get("function")
                        .cloned()
                        .unwrap_or_else(|| call.clone());
                    return match function.get("arguments") {
                        Some(serde_json::Value::String(text)) => serde_json::from_str(text)
                            .unwrap_or_else(|_| serde_json::json!({"unparsed_arguments": text})),
                        Some(other) => other.clone(),
                        None => serde_json::Value::Object(Default::default()),
                    };
                }
            }
        }
    }
    serde_json::Value::Object(Default::default())
}

/// Frozen offer message. Field order and names mirror the SemServe
/// `RUNTIME_PARALLEL_OFFER_V2` wire schema: every branch carries
/// goal/read_set/write_set/owned_outputs/completion_contract.
pub(crate) fn render_parallel_offer(frontier: &FrontierState, width: usize) -> String {
    let candidates: Vec<serde_json::Value> = frontier
        .ready_upsert
        .iter()
        .take(width)
        .map(|candidate| {
            serde_json::json!({
                "goal": candidate.goal,
                "read_set": candidate.read_set,
                "write_set": candidate.write_set,
                "owned_outputs": candidate.owned_outputs,
                "completion_contract": candidate.completion_contract,
            })
        })
        .collect();
    let payload = serde_json::json!({
        "runtime_verified_frontier_candidates": candidates,
        "safe_width": width,
    });
    format!(
        "[RUNTIME_PARALLEL_OFFER_V2]\nThe Runtime verified your frontier report. {} independent branch(es) admitted. No branches have been created. Respond in a separate model turn with choose_execution_mode_v2 under the pending offer response policy. Runtime validates the explicit decision before fork/join. Preserve each branch's completion_contract and ownership.\noffer: {}",
        width,
        serde_json::to_string(&payload).unwrap_or_default()
    )
}

/// Join receipt: file paths + conclusion + contract summary, capped at the
/// SemServe wire budget (729 chars). Branch transcripts never enter the
/// parent context (only this receipt does).
pub(crate) fn render_join_receipt(branch_outcomes: &[(String, String)]) -> String {
    let mut body = String::from("[JOIN_RECEIPT]\n");
    // Reserve space for every outcome so a long first path cannot hide a
    // later failed branch. Full output paths remain in branch_outcomes.
    let per_row =
        JOIN_RECEIPT_MAX_CHARS.saturating_sub(body.chars().count()) / branch_outcomes.len().max(1);
    for (path, conclusion) in branch_outcomes {
        let label_budget = per_row.saturating_sub(conclusion.chars().count() + 5);
        let label: String = path.chars().take(label_budget).collect();
        body.push_str(&format!("- {label}: {conclusion}\n"));
    }
    let mut chars: Vec<char> = body.chars().collect();
    if chars.len() > JOIN_RECEIPT_MAX_CHARS {
        let suffix: Vec<char> = "...[truncated]".chars().collect();
        let keep = JOIN_RECEIPT_MAX_CHARS.saturating_sub(suffix.len());
        chars.truncate(keep);
        chars.extend_from_slice(&suffix);
    }
    chars.into_iter().collect()
}

/// Pure transition: report received → predicted → (offer | serial).
pub(crate) fn advance_after_report(
    _state: HandshakeState,
    frontier: &FrontierState,
    config: &HandshakeConfig,
) -> HandshakeState {
    let errors = frontier.validation_errors();
    if !errors.is_empty() {
        return HandshakeState::Reported {
            validation_errors: errors,
        };
    }
    let admitted = FrontierState {
        ready_upsert: frontier.admitted_candidates(config.max_width),
        blocked: frontier.blocked.clone(),
    };
    let width = admitted.ready_upsert.len();
    let worth_parallel = config.predictor_forced.unwrap_or_else(|| width >= 2);
    if worth_parallel && width >= 2 {
        HandshakeState::Offered {
            offer_text: render_parallel_offer(&admitted, width),
            width,
        }
    } else {
        HandshakeState::Predicted {
            worth_parallel: false,
        }
    }
}

/// H3A-style scoped report request injected at turn start (Standalone,
/// "view is a lease" semantics).
pub(crate) fn render_report_request(repair_feedback: &[String]) -> String {
    // SP "Runtime requires one bounded semantic commit" semantics: enumerate
    // the executable frontier from the supplied evidence rows.
    let mut text = String::from(
        "RUNTIME FRONTIER HANDSHAKE (H3A): Runtime requires one bounded semantic commit: one report, which may contain multiple independent work units. Report your current executable work frontier exactly once with the report_frontier_state tool. Enumerate immediate work units from the supplied evidence rows. Give independently executable responsibilities separate candidates when the observed interfaces establish their independence; do not bundle unrelated units into one task-wide candidate. Each ready candidate must name its files (write_set/owned_outputs) and its completion contract. Cite the evidence rows you base each candidate on in evidence_ids. Missing evidence warrants an empty ready_upsert or a blocked item; do not invent facts. Do not execute any other tool in this round.",
    );
    if !repair_feedback.is_empty() {
        text.push_str("\n\nScoped repair feedback (fix these and report again):\n");
        for error in repair_feedback {
            text.push_str(&format!("- {error}\n"));
        }
    }
    // H3A budget discipline: never ship a state pack above the measured cap.
    let mut chars: Vec<char> = text.chars().collect();
    if chars.len() > H3A_STATE_PACK_MAX_CHARS {
        chars.truncate(H3A_STATE_PACK_MAX_CHARS - 12);
        let suffix: Vec<char> = "...[truncated]".chars().collect();
        chars.extend_from_slice(&suffix);
    }
    chars.into_iter().collect()
}

/// Snapshot the world-state section renders from (built once per sampling
/// request; only content changes re-inject).
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub(crate) struct FrontierSnapshot {
    pub(crate) phase: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) content: Option<String>,
}

impl FrontierSnapshot {
    pub(crate) fn disabled() -> Self {
        Self {
            phase: "disabled".to_string(),
            content: None,
        }
    }
}

/// Builds the frontier snapshot the world-state section renders from, once per
/// sampling request. Only phase/content changes re-inject (diff discipline).
pub(crate) fn frontier_snapshot_for_step(
    shared: Option<std::sync::Arc<HandshakeShared>>,
) -> FrontierSnapshot {
    let Some(shared) = shared else {
        return FrontierSnapshot::disabled();
    };
    let config = HandshakeConfig::from_env();
    if !config.enabled || shared.runtime_branch {
        return FrontierSnapshot::disabled();
    }
    let state = shared
        .state
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    let feedback = shared
        .last_validation_errors
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner)
        .clone();
    match &*state {
        HandshakeState::Idle | HandshakeState::Reported { .. } => FrontierSnapshot {
            phase: "report_request".to_string(),
            content: Some(render_report_request(&feedback)),
        },
        HandshakeState::Offered { offer_text, .. } => FrontierSnapshot {
            phase: "offer".to_string(),
            content: Some(offer_text.clone()),
        },
        HandshakeState::Joined { receipt } => FrontierSnapshot {
            phase: "receipt".to_string(),
            content: Some(receipt.clone()),
        },
        _ => FrontierSnapshot::disabled(),
    }
}

// ---------------------------------------------------------------------------
// CLI handshake-round assembly (H3A rules + C2 -> H2 -> H3 -> C1 pipeline)
// ---------------------------------------------------------------------------

/// Converts ResponseItems into SP-shaped messages for the wire ports.
/// Tool outputs resolve their name by matching the preceding function call.
pub(crate) fn sp_messages(
    items: &[codex_protocol::models::ResponseItem],
) -> Vec<serde_json::Value> {
    use codex_protocol::models::ContentItem;
    use codex_protocol::models::FunctionCallOutputBody;
    use codex_protocol::models::ResponseItem;

    let mut messages = Vec::new();
    let mut call_name_by_id: std::collections::HashMap<String, String> =
        std::collections::HashMap::new();
    for item in items {
        match item {
            ResponseItem::FunctionCall { name, call_id, .. } => {
                call_name_by_id.insert(call_id.clone(), name.clone());
            }
            _ => {}
        }
    }
    for item in items {
        let message = match item {
            ResponseItem::Message { role, content, .. } => {
                let text: String = content
                    .iter()
                    .filter_map(|item| match item {
                        ContentItem::InputText { text } => Some(text.as_str()),
                        _ => None,
                    })
                    .collect::<Vec<_>>()
                    .join("\n");
                serde_json::json!({"role": role, "content": text})
            }
            ResponseItem::FunctionCall {
                name,
                arguments,
                call_id,
                ..
            } => serde_json::json!({
                "role": "assistant",
                "tool_calls": [{
                    "id": call_id,
                    "function": {"name": name, "arguments": arguments}
                }]
            }),
            ResponseItem::CustomToolCall {
                name,
                input,
                call_id,
                ..
            } => serde_json::json!({
                "role": "assistant",
                "tool_calls": [{
                    "id": call_id,
                    "function": {"name": name, "arguments": serde_json::json!({"patch": input})}
                }]
            }),
            ResponseItem::FunctionCallOutput {
                call_id,
                name,
                output,
                ..
            } => {
                let call_id = call_id.clone().unwrap_or_default();
                let name = name
                    .clone()
                    .or_else(|| call_name_by_id.get(&call_id).cloned())
                    .unwrap_or_default();
                let text = match &output.body {
                    FunctionCallOutputBody::Text(text) => text.clone(),
                    FunctionCallOutputBody::ContentItems(items) => items
                        .iter()
                        .filter_map(|item| {
                            serde_json::to_value(item).ok().and_then(|v| {
                                v.get("text").and_then(|t| t.as_str()).map(str::to_string)
                            })
                        })
                        .collect::<Vec<_>>()
                        .join("\n"),
                };
                serde_json::json!({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": name,
                    "content": text
                })
            }
            ResponseItem::CustomToolCallOutput {
                call_id,
                name,
                output,
                ..
            } => {
                let text = match &output.body {
                    FunctionCallOutputBody::Text(text) => text.clone(),
                    FunctionCallOutputBody::ContentItems(_) => String::new(),
                };
                serde_json::json!({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": name.clone().unwrap_or_default(),
                    "content": text
                })
            }
            _ => continue,
        };
        messages.push(message);
    }
    messages
}

/// Extracts explicit file read/write paths from a shell command
/// (PowerShell/`cmd` patterns the executor actually uses: Get-Content /
/// type / cat for reads; Set-Content / Add-Content / Out-File / `>` /
/// `>>` for writes). Returns (reads, writes). Never guesses dynamic
/// loops; only explicit path tokens.
pub(crate) fn parse_exec_file_ops(command: &str) -> (Vec<String>, Vec<String>) {
    let mut reads = Vec::new();
    let mut writes = Vec::new();
    let mut push = |target: &mut Vec<String>, path: &str| {
        let path = path
            .trim()
            .trim_matches('"')
            .trim_matches('\'')
            .trim_matches(';')
            .trim_matches('&')
            .trim_matches('|')
            .trim();
        if path.is_empty() || path.contains(' ') {
            return;
        }
        if path.starts_with('$') {
            return; // PowerShell variables inside dynamic loops
        }
        if path.contains(':') || path.starts_with('/') || path.starts_with('\\') {
            return; // absolute/UNC paths stay outside evidence
        }
        if !target.iter().any(|p| p == path) {
            target.push(path.to_string());
        }
        if target.len() > 8 {
            target.truncate(8);
        }
    };
    let tokens: Vec<&str> = command.split_whitespace().collect();
    for (index, token) in tokens.iter().enumerate() {
        let lower = token.to_ascii_lowercase();
        match lower.as_str() {
            "get-content" | "cat" | "type" => {
                let mut next = tokens.get(index + 1).copied().unwrap_or_default();
                if !next.is_empty() && next.starts_with('-') {
                    if let Some(value) = tokens.get(index + 2) {
                        next = value;
                    }
                }
                if !next.is_empty() && !next.starts_with('-') {
                    push(&mut reads, next);
                }
            }
            "set-content" | "add-content" | "out-file" | "tee-object" => {
                let mut next = tokens.get(index + 1).copied().unwrap_or_default();
                if !next.is_empty() && next.starts_with('-') {
                    if let Some(value) = tokens.get(index + 2) {
                        next = value;
                    }
                }
                if !next.is_empty() && !next.starts_with('-') {
                    push(&mut writes, next);
                }
            }
            _ => {}
        }
    }
    // Redirects: `... > path` / `... >> path`
    let bytes = command.as_bytes();
    let mut index = 0;
    while index < bytes.len() {
        if bytes[index] == b'>' {
            let mut start = index + 1;
            if start < bytes.len() && bytes[start] == b'>' {
                start += 1;
            }
            while start < bytes.len() && bytes[start].is_ascii_whitespace() {
                start += 1;
            }
            let mut end = start;
            while end < bytes.len()
                && !bytes[end].is_ascii_whitespace()
                && bytes[end] != b';'
                && bytes[end] != b'&'
            {
                end += 1;
            }
            if end > start {
                let path = &command[start..end];
                if !path.contains('>') {
                    push(&mut writes, path);
                }
            }
        }
        index += 1;
    }
    (reads, writes)
}

/// Evidence rows from the CLI conversation: apply_patch file operations and
/// explicit exec_command reads/writes (SP evidence discipline: exact-path
/// observations only; dynamic shell effects are never guessed).
pub(crate) fn evidence_from_messages(messages: &[serde_json::Value]) -> Vec<EvidenceRow> {
    let mut rows = Vec::new();
    // Tool outputs keyed by call id (result text = observed content).
    let mut outputs: std::collections::HashMap<String, String> = std::collections::HashMap::new();
    for message in messages {
        if message.get("role").and_then(serde_json::Value::as_str) == Some("tool") {
            if let (Some(id), Some(content)) = (
                message
                    .get("tool_call_id")
                    .and_then(serde_json::Value::as_str),
                message.get("content").and_then(serde_json::Value::as_str),
            ) {
                outputs.insert(id.to_string(), content.to_string());
            }
        }
    }
    for (index, message) in messages.iter().enumerate() {
        let seq = index as u64 + 1;
        if message.get("role").and_then(serde_json::Value::as_str) != Some("assistant") {
            continue;
        }
        let Some(calls) = message
            .get("tool_calls")
            .and_then(serde_json::Value::as_array)
        else {
            continue;
        };
        for call in calls {
            let function = call
                .get("function")
                .cloned()
                .unwrap_or_else(|| call.clone());
            let name = function
                .get("name")
                .and_then(serde_json::Value::as_str)
                .unwrap_or_default()
                .to_string();
            let call_id = call
                .get("id")
                .and_then(serde_json::Value::as_str)
                .unwrap_or_default()
                .to_string();
            let result_text = outputs.get(&call_id).cloned().unwrap_or_default();
            let arguments = match function.get("arguments") {
                Some(serde_json::Value::String(text)) => serde_json::from_str(text)
                    .unwrap_or_else(|_| serde_json::json!({"unparsed_arguments": text})),
                Some(other) => other.clone(),
                None => serde_json::Value::Object(Default::default()),
            };
            match name.as_str() {
                "apply_patch" => {
                    let patch = arguments
                        .get("patch")
                        .and_then(serde_json::Value::as_str)
                        .unwrap_or_default();
                    for path in patch_paths(patch) {
                        let content = patch_content_for(patch, &path);
                        rows.push(EvidenceRow {
                            seq,
                            tool: "apply_patch".to_string(),
                            path,
                            arguments: arguments.clone(),
                            result: serde_json::json!({"ok": true, "content": content}),
                            stale_after_observed_write: false,
                        });
                    }
                }
                "exec_command" => {
                    let command = arguments
                        .get("cmd")
                        .and_then(serde_json::Value::as_str)
                        .unwrap_or_default();
                    let (reads, writes) = parse_exec_file_ops(command);
                    for path in reads {
                        rows.push(EvidenceRow {
                            seq,
                            tool: "exec_command:read".to_string(),
                            path,
                            arguments: arguments.clone(),
                            result: serde_json::json!({
                                "ok": true,
                                "content": bounded_text(result_text.as_str(), 4000),
                            }),
                            stale_after_observed_write: false,
                        });
                    }
                    for path in writes {
                        rows.push(EvidenceRow {
                            seq,
                            tool: "exec_command:write".to_string(),
                            path,
                            arguments: arguments.clone(),
                            result: serde_json::json!({"ok": true}),
                            stale_after_observed_write: false,
                        });
                    }
                }
                _ => {}
            }
        }
    }
    // Staleness post-pass: a read is stale once a later write to the same
    // path is observed (SP C2 `stale_after_observed_write` discipline).
    let write_seqs: std::collections::HashMap<String, u64> = rows
        .iter()
        .filter(|row| row.tool.ends_with("write") || row.tool == "apply_patch")
        .map(|row| (row.path.clone(), row.seq))
        .fold(std::collections::HashMap::new(), |mut acc, (path, seq)| {
            acc.entry(path)
                .and_modify(|latest| *latest = (*latest).max(seq))
                .or_insert(seq);
            acc
        });
    for row in rows.iter_mut() {
        if row.tool == "exec_command:read"
            && write_seqs
                .get(&row.path)
                .is_some_and(|write_seq| *write_seq > row.seq)
        {
            row.stale_after_observed_write = true;
        }
    }
    rows
}

fn bounded_text(text: &str, max_chars: usize) -> String {
    let mut chars: Vec<char> = text.chars().collect();
    if chars.len() > max_chars {
        chars.truncate(max_chars - 12);
        chars.extend("...[truncated]".chars());
    }
    chars.into_iter().collect()
}

/// Paths named by an apply_patch body (Add/Update/Delete File headers).
fn patch_paths(patch: &str) -> Vec<String> {
    let mut paths = Vec::new();
    for line in patch.lines() {
        let line = line.trim();
        for marker in ["*** Add File: ", "*** Update File: ", "*** Delete File: "] {
            if let Some(rest) = line.strip_prefix(marker) {
                let path = rest.trim().trim_end_matches('\r');
                if !path.is_empty() && !paths.iter().any(|p| p == path) {
                    paths.push(path.to_string());
                }
            }
        }
    }
    paths
}

/// Extracts the written content for one path from an apply_patch body
/// (the added/updated lines), so the evidence row carries the actual
/// materialization the model observed (SP C2 evidence-first discipline).
fn patch_content_for(patch: &str, path: &str) -> String {
    let mut out = String::new();
    let mut active = false;
    for line in patch.lines() {
        let trimmed = line.trim();
        if let Some(rest) = trimmed.strip_prefix("*** ") {
            let rest = rest.trim_end_matches('\r');
            if let Some(p) = rest
                .strip_prefix("Add File: ")
                .or_else(|| rest.strip_prefix("Update File: "))
            {
                active = p.trim() == path;
                continue;
            }
            active = false;
            continue;
        }
        if !active {
            continue;
        }
        if let Some(added) = trimmed.strip_prefix('+') {
            out.push_str(added);
            out.push('\n');
        }
    }
    out
}

/// Frontier state projection for the live view (H2 message [3]).
fn frontier_json(state: &HandshakeState) -> serde_json::Value {
    match state {
        HandshakeState::Reported { validation_errors } => serde_json::json!({
            "current_frontier": {
                "ready_candidates": [],
                "blocked_candidates": [],
                "safe_width": 0,
                "repair_feedback": validation_errors,
            }
        }),
        HandshakeState::Offered { width, .. } => serde_json::json!({
            "current_frontier": {
                "ready_candidates": [],
                "blocked_candidates": [],
                "safe_width": width,
            }
        }),
        HandshakeState::Predicted { worth_parallel } => serde_json::json!({
            "current_frontier": {
                "ready_candidates": [],
                "blocked_candidates": [],
                "safe_width": 0,
                "worth_parallel": worth_parallel,
            }
        }),
        _ => serde_json::json!({
            "current_frontier": {
                "ready_candidates": [],
                "blocked_candidates": [],
                "safe_width": 0,
            }
        }),
    }
}

/// Tool-state-change trigger (SP's handshake trigger discipline): called from
/// the tool dispatch funnel after every ordinary tool completion. State
/// changes (apply_patch writes, explicit exec reads/writes) update the C2
/// observation set and arm the next report round.
pub(crate) fn on_tool_state_change(
    session: &crate::session::session::Session,
    tool_name: &codex_tools::ToolName,
    arguments: &serde_json::Value,
    result_text: &str,
    ok: bool,
) {
    if !HandshakeConfig::from_env().enabled {
        return;
    }
    let Some(shared) = session
        .services
        .thread_extension_data
        .get::<HandshakeShared>()
    else {
        return;
    };
    let flat = crate::tools::flat_tool_name(tool_name).into_owned();
    if flat == "report_frontier_state" || flat == decision::TOOL {
        return;
    }
    shared.observation_revision.fetch_add(1, Ordering::SeqCst);
    if !ok {
        return;
    }
    // Collect new evidence rows for this completion.
    let mut new_rows: Vec<EvidenceRow> = Vec::new();
    match flat.as_str() {
        "apply_patch" => {
            let patch = arguments
                .get("patch")
                .and_then(serde_json::Value::as_str)
                .unwrap_or_default();
            for path in patch_paths(patch) {
                let content = patch_content_for(patch, &path);
                new_rows.push(EvidenceRow {
                    seq: 0,
                    tool: "apply_patch".to_string(),
                    path,
                    arguments: arguments.clone(),
                    result: serde_json::json!({"ok": true, "content": content}),
                    stale_after_observed_write: false,
                });
            }
        }
        "exec_command" => {
            let command = arguments
                .get("cmd")
                .and_then(serde_json::Value::as_str)
                .unwrap_or_default();
            let (reads, writes) = parse_exec_file_ops(command);
            for path in reads {
                new_rows.push(EvidenceRow {
                    seq: 0,
                    tool: "exec_command:read".to_string(),
                    path,
                    arguments: arguments.clone(),
                    result: serde_json::json!({
                        "ok": true,
                        "content": bounded_text(result_text, 4000),
                    }),
                    stale_after_observed_write: false,
                });
            }
            for path in writes {
                new_rows.push(EvidenceRow {
                    seq: 0,
                    tool: "exec_command:write".to_string(),
                    path,
                    arguments: arguments.clone(),
                    result: serde_json::json!({"ok": true}),
                    stale_after_observed_write: false,
                });
            }
        }
        _ => {}
    }
    // Evidence-state changes arm the report round: WRITES arm immediately
    // (materialization = state change); pure READS go through the
    // batch-boundary cooldown (report after a work burst, not after every
    // observation).
    let wrote = new_rows
        .iter()
        .any(|row| row.tool == "apply_patch" || row.tool.ends_with("write"));
    let arm_now = if wrote || new_rows.is_empty() {
        wrote
    } else {
        let mut counter = shared
            .tool_completion_counter
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        *counter += 1;
        *counter >= 6
    };
    if arm_now || (wrote && !new_rows.is_empty()) {
        if let Ok(mut counter) = shared.tool_completion_counter.lock() {
            *counter = 0;
        }
        if let Ok(mut pending) = shared.pending_report_round.lock() {
            *pending = true;
        }
    }
    if new_rows.is_empty() {
        return;
    }
    let mut evidence = shared
        .evidence
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    let base_seq = evidence.len() as u64;
    for (offset, row) in new_rows.iter_mut().enumerate() {
        row.seq = base_seq + offset as u64 + 1;
    }
    // Staleness: a write marks prior reads of the same path stale.
    let write_paths: Vec<String> = new_rows
        .iter()
        .filter(|row| row.tool.ends_with("write") || row.tool == "apply_patch")
        .map(|row| row.path.clone())
        .collect();
    for row in evidence.iter_mut() {
        if row.tool == "exec_command:read" && write_paths.iter().any(|path| path == &row.path) {
            row.stale_after_observed_write = true;
        }
    }
    evidence.extend(new_rows);
}

/// Transforms the sampling prompt into an SP handshake round when the
/// handshake is pending (Idle / Reported-with-repair-feedback):
/// H3A rules (report-only tool set, forced report tool, 131072 budget) +
/// C2 observation basis -> H2 reporter view -> H3 differential tail -> C1
/// reversible dedup. Disabled or non-pending states leave the prompt intact.
fn report_task_text(items: &[codex_protocol::models::ResponseItem]) -> String {
    items
        .iter()
        .filter_map(|item| match crate::event_mapping::parse_turn_item(item) {
            Some(codex_protocol::items::TurnItem::UserMessage(user)) => {
                let text = user.message();
                (!text
                    .trim_start()
                    .starts_with("<semantic_parallel_frontier>"))
                .then_some(text)
            }
            _ => None,
        })
        .collect::<Vec<_>>()
        .join("\n\n")
}

fn ground_report_schema(tool: &mut codex_tools::ResponsesApiTool, evidence: &[EvidenceRow]) {
    let Some(ids) = tool
        .parameters
        .properties
        .as_mut()
        .and_then(|properties| properties.get_mut("ready_upsert"))
        .and_then(|ready| ready.items.as_mut())
        .and_then(|candidate| candidate.properties.as_mut())
        .and_then(|properties| properties.get_mut("evidence_ids"))
    else {
        return;
    };
    let allowed: Vec<_> = evidence
        .iter()
        .filter(|row| !row.stale_after_observed_write)
        .map(EvidenceRow::id)
        .collect::<BTreeSet<_>>()
        .into_iter()
        .map(serde_json::Value::String)
        .collect();
    if !allowed.is_empty() {
        ids.min_items = Some(1);
        if let Some(item) = ids.items.as_mut() {
            item.enum_values = Some(allowed.into_boxed_slice());
            item.description = Some(
                "Exact Runtime-owned ID from the current evidence index; do not invent labels."
                    .into(),
            );
        }
    }
}

pub(crate) fn prepare_handshake_prompt(
    sess: &crate::session::session::Session,
    prompt: &mut crate::client_common::Prompt,
) {
    use codex_protocol::models::ContentItem;
    use codex_protocol::models::ResponseItem;

    let config = HandshakeConfig::from_env();
    if !config.enabled {
        return;
    }
    let Some(shared) = sess.services.thread_extension_data.get::<HandshakeShared>() else {
        return;
    };
    if shared.runtime_branch {
        prompt.tools = prompt.tools.iter().filter(|spec| !matches!(spec,
            codex_tools::ToolSpec::Function(tool) if tool.name == decision::TOOL || tool.name == "report_frontier_state")).cloned().collect();
        return;
    }
    let pending_offer = {
        let mut state = shared
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let mut pending = shared
            .pending_offer
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if matches!(&*state, HandshakeState::Offered { .. }) {
            if let Some(offer) = pending.as_mut() {
                offer.model_turns += 1;
                if offer.model_turns <= 2
                    && offer.revision == shared.observation_revision.load(Ordering::SeqCst)
                {
                    Some(offer.clone())
                } else {
                    *pending = None;
                    *state = HandshakeState::Predicted {
                        worth_parallel: false,
                    };
                    *shared.decision_notice.lock().unwrap_or_else(std::sync::PoisonError::into_inner) = Some("The pending Runtime offer expired safely without creating branches. Continue the original task serially.".into());
                    None
                }
            } else {
                *state = HandshakeState::Predicted {
                    worth_parallel: false,
                };
                None
            }
        } else {
            None
        }
    };
    if let Some(text) = shared
        .decision_notice
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner)
        .take()
    {
        prompt.input.push(ResponseItem::Message {
            encrypted_content: None,
            status: None,
            id: None,
            role: "user".into(),
            content: vec![ContentItem::InputText { text }],
            phase: None,
            internal_chat_message_metadata_passthrough: None,
        });
    }
    if let Some(offer) = pending_offer {
        prompt.tools = vec![decision::tool_spec(Some(&offer.id), offer.response_policy)].into();
        prompt.base_instructions = codex_protocol::models::BaseInstructions {
            text: format!(
                "{}\n\n{}",
                prompt.base_instructions.text,
                offer.system_instruction()
            ),
            provenance: prompt.base_instructions.provenance.clone(),
        };
        prompt.parallel_tool_calls = false;
        prompt.tool_choice =
            Some(serde_json::json!({"type":"function","function":{"name":decision::TOOL}}));
        prompt.input.push(ResponseItem::Message {
            encrypted_content: None,
            status: None,
            id: None,
            role: "user".into(),
            content: vec![ContentItem::InputText {
                text: offer.prompt(),
            }],
            phase: None,
            internal_chat_message_metadata_passthrough: None,
        });
        return;
    }
    prompt.tools = prompt
        .tools
        .iter()
        .filter(|spec| {
            !matches!(spec,
        codex_tools::ToolSpec::Function(tool) if tool.name == decision::TOOL)
        })
        .cloned()
        .collect();
    // Refresh the C2 observation set from the conversation FIRST so the
    // pending check sees the latest observations.
    let mut messages = sp_messages(&prompt.input);
    if !messages
        .first()
        .is_some_and(|m| m.get("role").and_then(serde_json::Value::as_str) == Some("system"))
    {
        messages.insert(0, serde_json::json!({"role": "system", "content": ""}));
    }
    let evidence = evidence_from_messages(&messages);
    if let Ok(mut rows) = shared.evidence.lock() {
        *rows = evidence.clone();
    }
    shared.report_evidence_revision.store(
        shared.observation_revision.load(Ordering::SeqCst),
        Ordering::SeqCst,
    );
    let (pending, frontier_view, feedback) = {
        let state = shared
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let mut pending = matches!(
            &*state,
            HandshakeState::Idle | HandshakeState::Reported { .. }
        );
        // SP observe-then-report: an Idle handshake with no observations yet
        // lets the model explore first; the tool-state trigger arms the
        // report round once evidence exists.
        if pending && matches!(&*state, HandshakeState::Idle) && evidence.is_empty() {
            pending = false;
        }
        // SP tool-state-change trigger: an ordinary tool completion changed
        // observed state -> force the next report round.
        if !pending {
            let armed = *shared
                .pending_report_round
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            if armed {
                if matches!(
                    &*state,
                    HandshakeState::Predicted {
                        worth_parallel: false
                    } | HandshakeState::Joined { .. }
                ) {
                    pending = true;
                }
            }
        }
        let frontier_view = frontier_json(&state);
        let feedback = shared
            .last_validation_errors
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .clone();
        (pending, frontier_view, feedback)
    };
    if !pending {
        return;
    }
    if let Ok(mut armed) = shared.pending_report_round.lock() {
        *armed = false;
    }
    // Live view: runtime_current_state + delta_evidence + scoped request.
    let delta_evidence: Vec<serde_json::Value> = evidence
        .iter()
        .map(|row| {
            serde_json::json!({
                "runtime_evidence_id": row.id(),
                "observed_seq": row.seq,
                "tool": row.tool,
                "path": row.path,
                "body_complete": true,
                "arguments": row.arguments,
                "result": row.result,
                "stale_after_observed_write": row.stale_after_observed_write,
            })
        })
        .collect();
    // The first user-role entry is usually environment/world state. Use
    // Codex's own message classification and retain subsequent user steering.
    let task_text = report_task_text(&prompt.input);
    let memo_snapshot = {
        let memo = shared
            .memo
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        (
            memo.generation,
            memo.covered_step,
            memo.h2_history_snapshot.clone(),
        )
    };
    let (memo_generation, memo_step, memo_entries) = memo_snapshot;
    let previous_report = shared
        .last_report
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner)
        .clone();
    let evidence_index: Vec<_> = evidence
        .iter()
        .map(|row| {
            serde_json::json!({
                "id": row.id(), "tool": row.tool, "path": row.path,
                "stale": row.stale_after_observed_write,
            })
        })
        .collect();
    let live = serde_json::json!({
        "runtime_current_state": {
            "current_frontier": frontier_view,
            "control": {"scope_id": "root", "step": memo_step + 1},
        },
        "delta_evidence": delta_evidence,
        "runtime_evidence_index": evidence_index,
        "previous_report_advisory": previous_report,
        "verified_contract_read_evidence": [],
        "latest_report_request": render_report_request(&feedback),
    });
    let history = serde_json::json!({
        "generation": memo_generation,
        "covered_step": memo_step,
        "historical_memory_advisory": {"facts": []},
    });
    let four = vec![
        messages[0].clone(),
        serde_json::json!({"role": "user", "content": task_text}),
        serde_json::json!({"role": "user", "content": wire::compact(&history)}),
        serde_json::json!({"role": "user", "content": wire::compact(&live)}),
    ];
    let memo_view = HandshakeMemo {
        generation: memo_generation,
        covered_step: memo_step,
        sources: Vec::new(),
        h2_history_snapshot: memo_entries,
    };
    let (h2_messages, _h2_meta) =
        wire::h2_project(&four, Some(&memo_view), None, wire::H3_INPUT_MAX_CHARS);
    let (h3_messages, _h3_meta) = {
        let mut projector = shared
            .h3
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        projector.project(
            &h2_messages,
            wire::H3_INPUT_MAX_CHARS,
            // Session-level epoch: the H3 base survives across report rounds
            // (SP discipline). A per-round epoch (memo generation) would
            // rebase every round and blow up the report-round input budget.
            Some("session"),
            Some(&serde_json::json!({"generation": memo_generation, "covered_step": memo_step})),
            true,
        )
    };
    let (encoded, _c1_meta) = wire::c1_encode(&h3_messages);
    // Write the reporter view back into the prompt.
    if let Some(system) = encoded.first() {
        prompt.base_instructions = codex_protocol::models::BaseInstructions {
            text: system
                .get("content")
                .and_then(serde_json::Value::as_str)
                .unwrap_or_default()
                .to_string(),
            provenance: prompt.base_instructions.provenance.clone(),
        };
    }
    prompt.input = encoded
        .iter()
        .skip(1)
        .filter_map(|message| {
            let role = message
                .get("role")
                .and_then(serde_json::Value::as_str)
                .unwrap_or("user")
                .to_string();
            let text = message
                .get("content")
                .and_then(serde_json::Value::as_str)
                .unwrap_or_default()
                .to_string();
            Some(ResponseItem::Message {
                encrypted_content: None,
                status: None,
                id: None,
                role,
                content: vec![ContentItem::InputText { text }],
                phase: None,
                internal_chat_message_metadata_passthrough: None,
            })
        })
        .collect();
    // H3A report-only round (strict SP semantics): only
    // report_frontier_state stays model-visible, and the report tool is
    // forced (SP tests assert tools == {report_frontier_state} + forced
    // tool_choice in handshake rounds).
    prompt.tools = prompt
        .tools
        .iter()
        .filter(|spec| {
            matches!(
                spec,
                codex_tools::ToolSpec::Function(tool) if tool.name == "report_frontier_state"
            )
        })
        .cloned()
        .collect();
    for spec in std::sync::Arc::make_mut(&mut prompt.tools).iter_mut() {
        if let codex_tools::ToolSpec::Function(tool) = spec {
            ground_report_schema(tool, &evidence);
        }
    }
    prompt.tool_choice = Some(serde_json::json!({
        "type": "function",
        "function": {"name": "report_frontier_state"},
    }));
    prompt.parallel_tool_calls = false;
}

/// The dispatch guard prevents ordinary tools from racing an unresolved offer.
pub(crate) fn authorize_tool(
    session: &crate::session::session::Session,
    tool: &codex_tools::ToolName,
) -> Result<(), String> {
    let Some(shared) = session
        .services
        .thread_extension_data
        .get::<HandshakeShared>()
    else {
        return Ok(());
    };
    if !HandshakeConfig::from_env().enabled || shared.runtime_branch {
        return Ok(());
    }
    let name = crate::tools::flat_tool_name(tool);
    let mut state = shared
        .state
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    if matches!(&*state, HandshakeState::Forking { .. }) {
        return Err(
            "Runtime is joining the accepted plan; do not execute another parent tool".into(),
        );
    }
    if matches!(&*state, HandshakeState::Offered { .. }) && name != decision::TOOL {
        let mut pending = shared
            .pending_offer
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let message = "Resolve the pending offer with exactly one choose_execution_mode_v2 before ordinary tools";
        if let Some(offer) = pending.as_mut() {
            offer.repairs += 1;
            offer.feedback = vec![message.into()];
            if offer.repairs >= 2 {
                *pending = None;
                *state = HandshakeState::Predicted {
                    worth_parallel: false,
                };
                *shared.decision_notice.lock().unwrap_or_else(std::sync::PoisonError::into_inner) = Some("The pending Runtime offer was closed after two invalid responses. No branches were created; continue the original task serially.".into());
            }
        }
        return Err(message.into());
    }
    Ok(())
}

pub(crate) fn unresolved_offer_needs_follow_up(
    session: &crate::session::session::Session,
    tool_follow_up: bool,
) -> bool {
    if tool_follow_up || !HandshakeConfig::from_env().enabled {
        return false;
    }
    let Some(shared) = session
        .services
        .thread_extension_data
        .get::<HandshakeShared>()
    else {
        return false;
    };
    if shared.runtime_branch {
        return false;
    }
    let mut state = shared
        .state
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    if !matches!(&*state, HandshakeState::Offered { .. }) {
        return false;
    }
    let mut pending = shared
        .pending_offer
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    if let Some(offer) = pending.as_mut() {
        offer.repairs += 1;
        offer.feedback = vec![format!(
            "A text answer does not resolve the offer. {}",
            offer.response_policy.decision_rule()
        )];
        if offer.repairs >= 2 {
            *pending = None;
            *state = HandshakeState::Predicted {
                worth_parallel: false,
            };
            *shared.decision_notice.lock().unwrap_or_else(std::sync::PoisonError::into_inner) = Some("The pending Runtime offer was closed after two invalid responses. No branches were created; continue the original task serially.".into());
        }
    }
    true
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn report_schema_lists_exact_fresh_evidence_ids() {
        let mut evidence = vec![
            EvidenceRow {
                seq: 7,
                tool: "exec_command:read".into(),
                path: "README.md".into(),
                arguments: serde_json::json!({}),
                result: serde_json::json!({}),
                stale_after_observed_write: false,
            },
            EvidenceRow {
                seq: 9,
                tool: "exec_command:read".into(),
                path: "old.py".into(),
                arguments: serde_json::json!({}),
                result: serde_json::json!({}),
                stale_after_observed_write: true,
            },
        ];
        evidence.push(evidence[0].clone());
        let codex_tools::ToolSpec::Function(mut tool) =
            crate::tools::handlers::report_frontier_state::report_frontier_state_spec()
        else {
            panic!("report function expected")
        };
        ground_report_schema(&mut tool, &evidence);
        let schema = serde_json::to_value(&tool.parameters).unwrap();
        let ids = &schema["properties"]["ready_upsert"]["items"]["properties"]["evidence_ids"];
        assert_eq!(ids["items"]["enum"], serde_json::json!(["ev-7"]));
        assert_eq!(ids["minItems"], 1);
        let frontier = FrontierState {
            ready_upsert: vec![candidate("a", &["a.py"])],
            ..Default::default()
        };
        assert!(
            frontier
                .validation_errors_with_evidence(&evidence)
                .iter()
                .any(|e| e.contains("cite at least one"))
        );
    }

    #[test]
    fn reporter_keeps_task_and_steering_instead_of_environment() {
        use codex_protocol::models::{ContentItem, ResponseItem};
        let message = |text: &str| ResponseItem::Message {
            id: None,
            status: None,
            encrypted_content: None,
            role: "user".into(),
            content: vec![ContentItem::InputText { text: text.into() }],
            phase: None,
            internal_chat_message_metadata_passthrough: None,
        };
        let task = report_task_text(&[
            message("<environment_context>\n  <cwd>/workspace</cwd>\n</environment_context>"),
            message("Implement independent units from their contracts."),
            message("Keep all input files unchanged."),
            message("<semantic_parallel_frontier>old report request</semantic_parallel_frontier>"),
        ]);
        assert_eq!(
            task,
            "Implement independent units from their contracts.\n\nKeep all input files unchanged."
        );
    }

    fn candidate(id: &str, writes: &[&str]) -> FrontierCandidate {
        FrontierCandidate {
            id: id.to_string(),
            goal: format!("goal-{id}"),
            write_set: writes.iter().map(|p| p.to_string()).collect(),
            owned_outputs: writes.iter().map(|p| p.to_string()).collect(),
            ..Default::default()
        }
    }

    #[test]
    fn validates_duplicate_and_empty_ids() {
        let mut frontier = FrontierState::default();
        frontier.ready_upsert = vec![candidate("a", &["a.py"])];
        frontier.blocked = vec![BlockedCandidate {
            id: String::new(),
            reason: "x".into(),
        }];
        let errors = frontier.validation_errors();
        assert_eq!(errors.len(), 1);
        assert!(errors[0].contains("blocked"));
    }

    #[test]
    fn safe_width_respects_disjoint_writes() {
        let mut frontier = FrontierState::default();
        frontier.ready_upsert = vec![
            candidate("a", &["a.py"]),
            candidate("b", &["b.py"]),
            candidate("c", &["a.py"]), // conflicts with a
        ];
        assert_eq!(frontier.safe_width(8), 2);
        frontier.ready_upsert = vec![
            candidate("a", &["a.py"]),
            candidate("b", &["b.py"]),
            candidate("c", &["c.py"]),
        ];
        assert_eq!(frontier.safe_width(2), 2);
        assert_eq!(frontier.safe_width(8), 3);
    }

    #[test]
    fn admission_returns_the_subset_it_counted() {
        let frontier = FrontierState {
            ready_upsert: vec![
                candidate("a", &["a.py"]),
                candidate("rejected", &["a.py"]),
                candidate("b", &["b.py"]),
            ],
            ..Default::default()
        };
        let admitted = frontier.admitted_candidates(2);
        assert_eq!(
            admitted.iter().map(|c| c.id.as_str()).collect::<Vec<_>>(),
            vec!["a", "b"]
        );
        let offer = advance_after_report(
            HandshakeState::Idle,
            &frontier,
            &HandshakeConfig {
                enabled: true,
                max_width: 2,
                ..Default::default()
            },
        );
        let HandshakeState::Offered { offer_text, .. } = offer else {
            panic!("expected offer")
        };
        assert!(!offer_text.contains("goal-rejected"));
        assert!(!offer_text.contains("using spawn_agent"));
    }

    #[test]
    fn admission_checks_read_dependencies_and_directory_ownership() {
        assert!(paths_overlap(".", "any/file.py"));
        let mut reader = candidate("reader", &["result.txt"]);
        reader.read_set = vec!["src/config.py".into()];
        let frontier = FrontierState {
            ready_upsert: vec![
                candidate("writer", &["src"]),
                reader,
                candidate("independent", &["other.py"]),
            ],
            ..Default::default()
        };
        assert_eq!(
            frontier
                .admitted_candidates(8)
                .iter()
                .map(|c| c.id.as_str())
                .collect::<Vec<_>>(),
            vec!["writer", "independent"]
        );
    }

    #[test]
    fn forced_verdict_does_not_fork_a_single_task_wide_candidate() {
        let frontier = FrontierState {
            ready_upsert: vec![candidate("only", &["all.py"])],
            ..Default::default()
        };
        let next = advance_after_report(
            HandshakeState::Idle,
            &frontier,
            &HandshakeConfig {
                enabled: true,
                predictor_forced: Some(true),
                max_width: 4,
                ..Default::default()
            },
        );
        assert_eq!(
            next,
            HandshakeState::Predicted {
                worth_parallel: false
            }
        );
    }

    #[test]
    fn receipt_preserves_later_failures_with_long_labels() {
        let rows: Vec<_> = (0..8)
            .map(|i| {
                (
                    format!("branch-{i}-{}", "很长路径".repeat(100)),
                    if i == 7 {
                        "spawn_failed".into()
                    } else {
                        "completed".into()
                    },
                )
            })
            .collect();
        let receipt = render_join_receipt(&rows);
        assert!(receipt.chars().count() <= JOIN_RECEIPT_MAX_CHARS);
        assert!(receipt.contains("branch-7-"));
        assert!(receipt.contains("spawn_failed"));
    }

    #[test]
    fn path_normalization_strips_workspace_prefix() {
        assert_eq!(normalize_path("/workspace/a/b.py"), "a/b.py");
        assert_eq!(normalize_path("a\\b\\..\\c.py"), "a/c.py");
        assert_eq!(normalize_path(""), "");
    }

    #[test]
    fn offer_contains_frozen_five_fields_per_branch() {
        let mut frontier = FrontierState::default();
        frontier.ready_upsert = vec![candidate("a", &["a.py"]), candidate("b", &["b.py"])];
        let offer = render_parallel_offer(&frontier, 2);
        assert!(offer.starts_with("[RUNTIME_PARALLEL_OFFER_V2]"));
        let json_part = offer.split("offer: ").nth(1).unwrap();
        let parsed: serde_json::Value = serde_json::from_str(json_part).unwrap();
        let candidates = parsed["runtime_verified_frontier_candidates"]
            .as_array()
            .unwrap();
        assert_eq!(candidates.len(), 2);
        for branch in candidates {
            for field in [
                "goal",
                "read_set",
                "write_set",
                "owned_outputs",
                "completion_contract",
            ] {
                assert!(branch.get(field).is_some(), "missing frozen field {field}");
            }
        }
        assert_eq!(parsed["safe_width"], 2);
    }

    #[test]
    fn join_receipt_respects_729_char_budget() {
        let receipt = render_join_receipt(&[
            ("a.py".to_string(), "done".to_string()),
            ("b.py".to_string(), "x".repeat(2000)),
        ]);
        assert!(receipt.chars().count() <= JOIN_RECEIPT_MAX_CHARS);
        assert!(receipt.ends_with("[truncated]"));
        assert!(receipt.starts_with("[JOIN_RECEIPT]"));
    }

    #[test]
    fn report_request_budget_and_feedback() {
        let text = render_report_request(&["fix write_set overlap".to_string()]);
        assert!(text.contains("fix write_set overlap"));
        assert!(text.chars().count() <= H3A_STATE_PACK_MAX_CHARS);
    }

    #[test]
    fn transition_serial_when_forced_off() {
        let mut frontier = FrontierState::default();
        frontier.ready_upsert = vec![candidate("a", &["a.py"]), candidate("b", &["b.py"])];
        let config = HandshakeConfig {
            enabled: true,
            predictor_forced: Some(false),
            max_width: 4,
            predictor_url: None,
        };
        let next = advance_after_report(HandshakeState::Idle, &frontier, &config);
        assert_eq!(
            next,
            HandshakeState::Predicted {
                worth_parallel: false
            }
        );
    }

    #[test]
    fn transition_offer_when_rule_planner_says_yes() {
        let mut frontier = FrontierState::default();
        frontier.ready_upsert = vec![candidate("a", &["a.py"]), candidate("b", &["b.py"])];
        let config = HandshakeConfig {
            enabled: true,
            predictor_forced: None,
            max_width: 4,
            predictor_url: None,
        };
        let next = advance_after_report(HandshakeState::Idle, &frontier, &config);
        match next {
            HandshakeState::Offered { width, .. } => assert_eq!(width, 2),
            other => panic!("expected Offered, got {other:?}"),
        }
    }

    #[test]
    fn snapshot_emits_report_request_when_enabled() {
        let previous_env = std::env::var("CODEX_SEMANTIC_PARALLEL").ok();
        // SAFETY: single-threaded test process; the value is restored below.
        unsafe { std::env::set_var("CODEX_SEMANTIC_PARALLEL", "1") };
        let shared = std::sync::Arc::new(HandshakeShared::default());
        let snapshot = frontier_snapshot_for_step(Some(shared));
        assert_eq!(snapshot.phase, "report_request");
        assert!(
            snapshot
                .content
                .as_deref()
                .unwrap_or_default()
                .contains("RUNTIME FRONTIER HANDSHAKE")
        );
        match previous_env {
            Some(value) => unsafe { std::env::set_var("CODEX_SEMANTIC_PARALLEL", value) },
            None => unsafe { std::env::remove_var("CODEX_SEMANTIC_PARALLEL") },
        }
    }

    #[test]
    fn snapshot_disabled_without_shared_state() {
        let snapshot = frontier_snapshot_for_step(None);
        assert_eq!(snapshot.phase, "disabled");
        assert!(snapshot.content.is_none());
    }

    #[test]
    fn parse_exec_reads_and_writes() {
        let (reads, writes) = parse_exec_file_ops(
            "Get-Content -Raw README.md; Get-Content domains/json_users/contract.json",
        );
        assert_eq!(
            reads,
            vec![
                "README.md".to_string(),
                "domains/json_users/contract.json".to_string()
            ]
        );
        let (_, writes) = parse_exec_file_ops(
            "Set-Content -Path lib_a.py -Value 'def add(a, b):'; echo x > result.txt",
        );
        assert_eq!(
            writes,
            vec!["lib_a.py".to_string(), "result.txt".to_string()]
        );
        // Dynamic loops are never guessed.
        let (reads, _) = parse_exec_file_ops(
            "Get-ChildItem -Recurse | ForEach-Object { Get-Content $_.FullName }",
        );
        assert!(reads.is_empty());
        // Absolute paths stay out of evidence.
        let (reads, _) = parse_exec_file_ops("cat C:/windows/win.ini");
        assert!(reads.is_empty());
    }

    #[test]
    fn evidence_reads_marked_stale_after_write() {
        let messages = vec![
            serde_json::json!({"role": "system", "content": "s"}),
            serde_json::json!({"role": "user", "content": "task"}),
            serde_json::json!({
                "role": "assistant",
                "tool_calls": [{"id": "e1", "function": {"name": "exec_command",
                    "arguments": "{\"cmd\":\"Get-Content -Raw README.md\"}"}}],
            }),
            serde_json::json!({"role": "tool", "tool_call_id": "e1", "name": "exec_command",
                "content": "# spec"}),
            serde_json::json!({
                "role": "assistant",
                "tool_calls": [{"id": "e2", "function": {"name": "exec_command",
                    "arguments": "{\"cmd\":\"Set-Content -Path README.md -Value changed\"}"}}],
            }),
            serde_json::json!({"role": "tool", "tool_call_id": "e2", "name": "exec_command",
                "content": ""}),
        ];
        let rows = evidence_from_messages(&messages);
        let read = rows
            .iter()
            .find(|row| row.tool == "exec_command:read" && row.path == "README.md")
            .expect("read row");
        assert!(read.stale_after_observed_write);
        assert_eq!(
            read.result
                .get("content")
                .and_then(serde_json::Value::as_str),
            Some("# spec")
        );
        let write = rows
            .iter()
            .find(|row| row.tool == "exec_command:write" && row.path == "README.md")
            .expect("write row");
        assert!(write.seq > read.seq);
    }
}
