//! Built-in `report_frontier_state` tool: the SemServe H2 report-only
//! control-plane tool grafted into Codex.
//!
//! The model reports facts only. Runtime returns an offer, the model authors
//! an explicit execution plan in a separate turn, and Runtime validates it
//! before native branch creation and bounded join.

use crate::function_tool::FunctionCallError;
use crate::semantic_parallel::FrontierCandidate;
use crate::semantic_parallel::FrontierState;
use crate::semantic_parallel::HandshakeConfig;
use crate::semantic_parallel::HandshakeShared;
use crate::semantic_parallel::HandshakeState;
use crate::semantic_parallel::advance_after_report;
use crate::semantic_parallel::decision;
use crate::tools::context::ToolInvocation;
use crate::tools::context::ToolPayload;
use crate::tools::context::boxed_tool_output;
use crate::tools::handlers::multi_agents_common::function_arguments;
use crate::tools::handlers::multi_agents_common::tool_output_code_mode_result;
use crate::tools::handlers::multi_agents_common::tool_output_json_text;
use crate::tools::handlers::multi_agents_common::tool_output_response_item;
use crate::tools::handlers::parse_arguments;
use crate::tools::registry::CoreToolRuntime;
use crate::tools::registry::ToolExecutor;
use codex_protocol::models::ResponseInputItem;
use codex_tools::JsonSchema;
use codex_tools::ResponsesApiTool;
use codex_tools::ToolName;
use codex_tools::ToolOutput;
use codex_tools::ToolSpec;
use serde::Deserialize;
use serde::Serialize;
use serde_json::Value as JsonValue;
use std::collections::BTreeMap;
use std::sync::atomic::Ordering;

const NAMESPACE_DESCRIPTION: &str =
    "Control-plane handshake: report the frontier, receive the Runtime parallel offer.";

fn frontier_candidate_schema() -> JsonSchema {
    let mut properties = BTreeMap::new();
    properties.insert(
        "id".to_string(),
        JsonSchema::string(Some(
            "Stable candidate id unique within this report.".to_string(),
        )),
    );
    properties.insert(
        "goal".to_string(),
        JsonSchema::string(Some("One-sentence goal of this work unit.".to_string())),
    );
    properties.insert(
        "read_set".to_string(),
        JsonSchema::array(
            JsonSchema::string(Some("Workspace path.".to_string())),
            Some("Paths this candidate only reads.".to_string()),
        ),
    );
    properties.insert(
        "write_set".to_string(),
        JsonSchema::array(
            JsonSchema::string(Some("Workspace path.".to_string())),
            Some("Paths this candidate writes or owns.".to_string()),
        ),
    );
    properties.insert(
        "owned_outputs".to_string(),
        JsonSchema::array(
            JsonSchema::string(Some("Workspace path.".to_string())),
            Some("Artifacts this candidate delivers.".to_string()),
        ),
    );
    properties.insert(
        "completion_contract".to_string(),
        JsonSchema::object(BTreeMap::new(), None, Some(true.into())),
    );
    properties.insert(
        "evidence_ids".to_string(),
        JsonSchema::array(
            JsonSchema::string(Some("Runtime evidence id.".to_string())),
            Some("Evidence rows justifying this candidate.".to_string()),
        ),
    );
    JsonSchema::object(
        properties,
        Some(vec![
            "id".to_string(),
            "goal".to_string(),
            "read_set".to_string(),
            "write_set".to_string(),
            "owned_outputs".to_string(),
            "completion_contract".to_string(),
            "evidence_ids".to_string(),
        ]),
        Some(false.into()),
    )
}

fn blocked_candidate_schema() -> JsonSchema {
    let mut properties = BTreeMap::new();
    properties.insert(
        "id".to_string(),
        JsonSchema::string(Some("Candidate id that is blocked.".to_string())),
    );
    properties.insert(
        "reason".to_string(),
        JsonSchema::string(Some("Why the candidate is blocked.".to_string())),
    );
    JsonSchema::object(
        properties,
        Some(vec!["id".to_string(), "reason".to_string()]),
        Some(false.into()),
    )
}

pub(crate) fn report_frontier_state_spec() -> ToolSpec {
    let mut properties = BTreeMap::new();
    properties.insert(
        "ready_upsert".to_string(),
        JsonSchema::array(
            frontier_candidate_schema(),
            Some("Ready candidates to upsert into the Runtime frontier.".to_string()),
        ),
    );
    properties.insert(
        "blocked".to_string(),
        JsonSchema::array(
            blocked_candidate_schema(),
            Some("Candidates the model reports as blocked.".to_string()),
        ),
    );
    ToolSpec::Function(ResponsesApiTool {
        name: "report_frontier_state".to_string(),
        description: format!(
            "{NAMESPACE_DESCRIPTION} Report observed work units only. The Runtime may execute \
             offer independent branches for a separate choose_execution_mode_v2 planning turn. Validation errors \
             must be repaired in the next report."
        ),
        strict: false,
        defer_loading: None,
        parameters: JsonSchema::object(
            properties,
            Some(vec!["ready_upsert".to_string(), "blocked".to_string()]),
            Some(false.into()),
        ),
        output_schema: None,
    })
}

/// Handler registered only when the semantic-parallel experiment is enabled.
pub(crate) struct ReportFrontierStateHandler;

impl ToolExecutor<ToolInvocation> for ReportFrontierStateHandler {
    fn tool_name(&self) -> ToolName {
        // Flat name by design: the SP SFT training distribution calls the
        // tool literally `report_frontier_state`; a namespace prefix would
        // break schema fidelity (11-19 prompt-path fragility lesson).
        ToolName::plain("report_frontier_state")
    }

    fn spec(&self) -> ToolSpec {
        report_frontier_state_spec()
    }

    fn handle<'a>(&'a self, invocation: ToolInvocation) -> codex_tools::ToolExecutorFuture<'a>
    where
        ToolInvocation: 'a,
    {
        Box::pin(async move {
            handle_report_frontier_state(invocation)
                .await
                .map(boxed_tool_output)
        })
    }
}

impl CoreToolRuntime for ReportFrontierStateHandler {
    fn matches_kind(&self, payload: &ToolPayload) -> bool {
        matches!(payload, ToolPayload::Function { .. })
    }
}

#[derive(Debug, Default, Deserialize)]
struct ReportFrontierStateArgs {
    #[serde(default)]
    ready_upsert: Vec<FrontierCandidate>,
    #[serde(default)]
    blocked: Vec<crate::semantic_parallel::BlockedCandidate>,
}

#[derive(Debug, Serialize)]
pub(crate) struct ReportFrontierStateResult {
    #[serde(skip)]
    tool_name: &'static str,
    ok: bool,
    validation_errors: Vec<String>,
    parallel_offer_pending: bool,
    safe_width: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    runtime_forked: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    hint: Option<String>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    branch_outcomes: Vec<crate::semantic_parallel::fork::BranchOutcome>,
    #[serde(skip_serializing_if = "Option::is_none")]
    join_receipt: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    offer_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    offer: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    execution_mode: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    offer_closed: Option<bool>,
}

impl ReportFrontierStateResult {
    fn new(tool_name: &'static str) -> Self {
        Self {
            tool_name,
            ok: false,
            validation_errors: Vec::new(),
            parallel_offer_pending: false,
            safe_width: None,
            runtime_forked: None,
            hint: None,
            branch_outcomes: Vec::new(),
            join_receipt: None,
            offer_id: None,
            offer: None,
            execution_mode: None,
            offer_closed: None,
        }
    }
}

impl ToolOutput for ReportFrontierStateResult {
    fn log_output(&self) -> String {
        tool_output_json_text(self, self.tool_name)
    }

    fn success_for_logging(&self) -> bool {
        self.ok
    }

    fn to_response_item(&self, call_id: &str, payload: &ToolPayload) -> ResponseInputItem {
        tool_output_response_item(call_id, payload, self, Some(self.ok), self.tool_name)
    }

    fn code_mode_result(&self, _payload: &ToolPayload) -> JsonValue {
        tool_output_code_mode_result(self, self.tool_name)
    }
}

/// An aborted tool future must not leave the session permanently Forking.
struct HandshakeRunGuard {
    shared: std::sync::Arc<HandshakeShared>,
    complete: bool,
}

impl Drop for HandshakeRunGuard {
    fn drop(&mut self) {
        if !self.complete {
            let mut state = self
                .shared
                .state
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            if matches!(&*state, HandshakeState::Forking { .. }) {
                *state = HandshakeState::Joined {
                    receipt: "[JOIN_RECEIPT]\nRuntime fork/join interrupted; verify partial artifacts before retrying.".to_string(),
                };
            }
        }
    }
}

async fn handle_report_frontier_state(
    invocation: ToolInvocation,
) -> Result<ReportFrontierStateResult, FunctionCallError> {
    let ToolInvocation {
        session, payload, ..
    } = invocation;
    let arguments = function_arguments(payload)?;
    let args: ReportFrontierStateArgs = parse_arguments(&arguments)?;
    let frontier = FrontierState {
        ready_upsert: args.ready_upsert,
        blocked: args.blocked,
    };
    let config = HandshakeConfig::from_env();
    let mut result = ReportFrontierStateResult::new("report_frontier_state");
    result.validation_errors = frontier.validation_errors();
    if let Some(shared) = session
        .services
        .thread_extension_data
        .get::<HandshakeShared>()
        && config.enabled
    {
        if shared.runtime_branch {
            result.validation_errors.push("Runtime branch has a frozen contract; execute it and return to the parent instead of reporting a new global frontier".to_string());
        } else {
            // Validate against the exact evidence lease sent to the reporter.
            // Rebuilding here from durable history renumbers ev-N when the
            // transient world-state/report messages differ from prompt.input.
            let evidence = shared
                .evidence
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner)
                .clone();
            result.validation_errors = frontier.validation_errors_with_evidence(&evidence);
            let revision = shared.report_evidence_revision.load(Ordering::SeqCst);
            let mut advisory = frontier.clone();
            advisory.ready_upsert.truncate(8);
            advisory.blocked.truncate(8);
            *shared
                .last_report
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(advisory);
            *shared
                .last_reported_evidence_len
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner) = evidence.len();
            let predictor_verdict = if result.validation_errors.is_empty() {
                match &config.predictor_url {
                    Some(url) if config.predictor_forced.is_none() => {
                        crate::semantic_parallel::predictor::worth_parallel(url, &frontier).await
                    }
                    _ => None,
                }
            } else {
                None
            };
            let effective_config = HandshakeConfig {
                predictor_forced: config.predictor_forced.or(predictor_verdict),
                ..config.clone()
            };
            if revision != shared.observation_revision.load(Ordering::SeqCst) {
                result.validation_errors.push(
                    "Observed tool state changed after the reporter evidence lease; report again"
                        .into(),
                );
            }
            let next = if result.validation_errors.is_empty() {
                if let Ok(mut memo) = shared.memo.lock() {
                    let next_step = memo.covered_step + 1;
                    memo.adopt(next_step, Vec::new());
                }
                advance_after_report(HandshakeState::Idle, &frontier, &effective_config)
            } else {
                HandshakeState::Reported {
                    validation_errors: result.validation_errors.clone(),
                }
            };
            *shared
                .last_validation_errors
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner) =
                result.validation_errors.clone();
            let mut state = shared
                .state
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            if matches!(
                &*state,
                HandshakeState::Offered { .. } | HandshakeState::Forking { .. }
            ) {
                return Err(FunctionCallError::RespondToModel(
                    "Resolve the existing offer before reporting a new frontier".into(),
                ));
            }
            *state = next.clone();
            if let HandshakeState::Offered { width, .. } = next {
                result.safe_width = Some(width);
                let offer = decision::PendingOffer::new(
                    frontier.admitted_candidates(config.max_width),
                    revision,
                    decision::OfferResponsePolicy::from_env(),
                );
                let text = offer.prompt();
                result.offer_id = Some(offer.id.clone());
                result.offer = Some(text.clone());
                result.parallel_offer_pending = true;
                result.hint = Some(format!(
                    "No branches created. {}",
                    offer.response_policy.decision_rule()
                ));
                *state = HandshakeState::Offered {
                    offer_text: text,
                    width,
                };
                *shared
                    .pending_offer
                    .lock()
                    .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(offer);
            }
        }
    }
    result.ok = result.validation_errors.is_empty();
    if result.ok && frontier.ready_upsert.is_empty() {
        result.hint = Some("Frontier report accepted (no candidates). Continue working; after observing workspace evidence you may report again, citing the supplied evidence_ids.".to_string());
    }
    Ok(result)
}

pub(crate) struct ChooseExecutionModeV2Handler;

impl ToolExecutor<ToolInvocation> for ChooseExecutionModeV2Handler {
    fn tool_name(&self) -> ToolName {
        ToolName::plain(decision::TOOL)
    }
    fn spec(&self) -> ToolSpec {
        decision::tool_spec(None, decision::OfferResponsePolicy::from_env())
    }
    fn handle<'a>(&'a self, invocation: ToolInvocation) -> codex_tools::ToolExecutorFuture<'a>
    where
        ToolInvocation: 'a,
    {
        Box::pin(async move {
            handle_execution_choice(invocation)
                .await
                .map(boxed_tool_output)
        })
    }
}
impl CoreToolRuntime for ChooseExecutionModeV2Handler {
    fn matches_kind(&self, payload: &ToolPayload) -> bool {
        matches!(payload, ToolPayload::Function { .. })
    }
}

async fn handle_execution_choice(
    invocation: ToolInvocation,
) -> Result<ReportFrontierStateResult, FunctionCallError> {
    let ToolInvocation {
        session,
        step_context,
        payload,
        call_id,
        cancellation_token,
        ..
    } = invocation;
    let arguments = function_arguments(payload)?;
    let parsed = serde_json::from_str::<decision::ExecutionChoice>(&arguments);
    let shared = session
        .services
        .thread_extension_data
        .get::<HandshakeShared>()
        .ok_or_else(|| FunctionCallError::RespondToModel("No SP session state".into()))?;
    let mut result = ReportFrontierStateResult::new(decision::TOOL);
    if !HandshakeConfig::from_env().enabled || shared.runtime_branch {
        return Err(FunctionCallError::RespondToModel(
            "No parent Runtime offer is available".into(),
        ));
    }
    let candidates = {
        let mut state = shared
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let mut pending = shared
            .pending_offer
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if !matches!(&*state, HandshakeState::Offered { .. }) {
            return Err(FunctionCallError::RespondToModel(
                "Offer is not pending or was already consumed; never replay a plan".into(),
            ));
        }
        let offer = pending
            .as_mut()
            .ok_or_else(|| FunctionCallError::RespondToModel("No pending offer".into()))?;
        result.offer_id = Some(offer.id.clone());
        result.safe_width = Some(offer.candidates.len());
        let verdict = parsed
            .as_ref()
            .map_err(|error| format!("Invalid execution decision: {error}"))
            .and_then(|choice| {
                decision::validate_choice(
                    choice,
                    offer,
                    shared.observation_revision.load(Ordering::SeqCst),
                )
            });
        match verdict {
            Err(error) => {
                offer.repairs += 1;
                offer.feedback = vec![error.clone()];
                result.validation_errors.push(error);
                let closed = offer.repairs >= 2
                    || offer.revision != shared.observation_revision.load(Ordering::SeqCst);
                result.offer_closed = Some(closed);
                result.parallel_offer_pending = !closed;
                if closed {
                    *pending = None;
                    *state = HandshakeState::Predicted {
                        worth_parallel: false,
                    };
                }
                return Ok(result);
            }
            Ok(None) => {
                *pending = None;
                *state = HandshakeState::Predicted {
                    worth_parallel: false,
                };
                result.ok = true;
                result.offer_closed = Some(true);
                result.execution_mode = Some("serial".into());
                result.hint=Some("Offer resolved explicitly without creating branches. Continue the original task.".into());
                return Ok(result);
            }
            Ok(Some(candidates)) => {
                *pending = None;
                *state = HandshakeState::Forking {
                    width: candidates.len(),
                };
                candidates
            }
        }
    };
    let mut run_guard = HandshakeRunGuard {
        shared: shared.clone(),
        complete: false,
    };
    result.execution_mode = Some("parallel_v2".into());
    result.offer_closed = Some(true);
    result.branch_outcomes = crate::semantic_parallel::fork::execute_branches(
        &session,
        &step_context,
        &call_id,
        &candidates,
        &cancellation_token,
    )
    .await;
    result.runtime_forked = Some(
        result
            .branch_outcomes
            .iter()
            .filter(|outcome| outcome.thread_id.is_some())
            .count(),
    );
    let receipt_rows = result
        .branch_outcomes
        .iter()
        .map(|outcome| {
            (
                format!(
                    "{} [{}]",
                    outcome.candidate_id,
                    outcome.owned_outputs.join(", ")
                ),
                outcome.status.clone(),
            )
        })
        .collect::<Vec<_>>();
    let receipt = crate::semantic_parallel::render_join_receipt(&receipt_rows);
    *shared
        .state
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner) = HandshakeState::Joined {
        receipt: receipt.clone(),
    };
    result.join_receipt = Some(receipt);
    result.ok = true;
    result.hint=Some("Validated model plan executed and joined. Recover failed units, then verify artifact contracts and integrate. A completed child turn does not certify correctness.".into());
    run_guard.complete = true;
    Ok(result)
}
