//! Explicit offer consumption, following parallel_control_v2.py.
use super::FrontierCandidate;
use super::FrontierState;
use codex_tools::{JsonSchema, ResponsesApiTool, ToolSpec};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::BTreeSet;

pub(crate) const TOOL: &str = "choose_execution_mode_v2";
pub(crate) const POLICY: &str = "semserve.dag-policy.v1";

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(crate) enum OfferResponsePolicy {
    #[default]
    ForcedParallel,
    Optional,
}

impl OfferResponsePolicy {
    pub fn from_env() -> Self {
        Self::resolve(
            std::env::var("CODEX_SP_OFFER_RESPONSE_POLICY")
                .ok()
                .as_deref(),
            std::env::var("AGENT_RUNTIME_OFFER_RESPONSE_POLICY")
                .ok()
                .as_deref(),
        )
    }

    fn resolve(codex: Option<&str>, legacy: Option<&str>) -> Self {
        match codex.or(legacy) {
            Some("optional") => Self::Optional,
            _ => Self::ForcedParallel,
        }
    }

    pub fn decision_rule(self) -> &'static str {
        match self {
            Self::ForcedParallel => {
                "This is a mandatory parallelization offer. In your next model turn, call exactly one choose_execution_mode_v2 with mode=parallel, a nonempty reason, and your own plan. Do not call ordinary tools, answer the task, decline, or continue serially while this offer is pending."
            }
            Self::Optional => {
                "In your next model turn, call exactly one choose_execution_mode_v2 with a nonempty reason. Choose mode=parallel with your own plan, or mode=serial/decline and omit plan. Do not call ordinary tools or answer the task while this offer is pending."
            }
        }
    }
}

#[derive(Clone, Debug)]
pub(crate) struct PendingOffer {
    pub id: String,
    pub candidates: Vec<FrontierCandidate>,
    pub revision: u64,
    pub repairs: usize,
    pub model_turns: usize,
    pub feedback: Vec<String>,
    pub response_policy: OfferResponsePolicy,
}

impl PendingOffer {
    pub fn new(
        candidates: Vec<FrontierCandidate>,
        revision: u64,
        response_policy: OfferResponsePolicy,
    ) -> Self {
        Self {
            id: format!("v2-{}", uuid::Uuid::new_v4().simple()),
            candidates,
            revision,
            repairs: 0,
            model_turns: 0,
            feedback: Vec::new(),
            response_policy,
        }
    }

    pub fn system_instruction(&self) -> String {
        format!(
            "[RUNTIME_OFFER_CONTROL]\nScope: only this parent decision turn for pending offer_id {}. This control ends when Runtime consumes or closes this offer; it does not apply to child execution or post-join work. {} Runtime has verified at least two independent ready work units. Shared workspace access and later parent integration/checks do not prevent executing the offered disjoint units. Preserve the verified candidates, ownership and completion contracts; do not invent work or skip Runtime validation. Runtime may reject stale or invalid plans and close an offer safely.\n[/RUNTIME_OFFER_CONTROL]",
            self.id,
            self.response_policy.decision_rule()
        )
    }

    pub fn prompt(&self) -> String {
        format!(
            "[RUNTIME_PARALLEL_OFFER_V2]\noffer_id: {}\nruntime_max_subtasks: {}\nruntime_verified_frontier_candidates: {}\n\nNo branches have been created. {} Copy the exact offer_id. A parallel plan must contain at least two immediately ready independent subtasks. Map each subtask by its completion_contract.required_artifact_paths to exactly one offered candidate. Preserve its Runtime-verified completion contract and file ownership; do not invent future work. The bounded Codex executor currently supports failure_policy=continue, join_policy=all_terminal, and no trusted acceptance validators. Runtime validates your plan before creating any branches and returns a JOIN_RECEIPT after they terminate. Do not call report_frontier_state while this offer is pending.\nrepair_feedback: {}",
            self.id,
            self.candidates.len(),
            serde_json::to_string(&self.candidates).unwrap_or_default(),
            self.response_policy.decision_rule(),
            serde_json::to_string(&self.feedback).unwrap_or_default(),
        )
    }
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ExecutionChoice {
    pub offer_id: String,
    pub mode: String,
    pub reason: String,
    #[serde(default, deserialize_with = "optional_plan")]
    pub plan: Option<ExecutionPlan>,
}

fn optional_plan<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<ExecutionPlan>, D::Error> {
    ExecutionPlan::deserialize(deserializer).map(Some)
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ExecutionPlan {
    policy_version: String,
    subtasks: Vec<PlannedSubtask>,
    failure_policy: String,
    join_policy: String,
    acceptance_policy: AcceptancePolicy,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct AcceptancePolicy {
    operator: String,
    validators: Vec<String>,
    minimum_score: f64,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct PlannedSubtask {
    id: String,
    task: String,
    #[serde(default)]
    depends_on: Vec<String>,
    #[serde(default)]
    input_refs: Vec<String>,
    #[serde(default = "empty_object")]
    inputs: Value,
    completion_contract: Value,
}

fn empty_object() -> Value {
    json!({})
}

fn required_paths(contract: &Value) -> Result<Vec<String>, String> {
    let paths = contract
        .get("required_artifact_paths")
        .and_then(Value::as_array)
        .ok_or("completion_contract requires required_artifact_paths")?;
    if paths.is_empty() {
        return Err("required_artifact_paths must not be empty".into());
    }
    let mut result = Vec::new();
    for path in paths {
        let path = path
            .as_str()
            .filter(|value| !value.trim().is_empty())
            .ok_or("required_artifact_paths must contain nonempty strings")?;
        if path.contains('\0') || path.split(['/', '\\']).any(|part| part == "..") {
            return Err("artifact paths must stay inside the assigned workspace".into());
        }
        if result.iter().any(|existing| existing == path) {
            return Err("required_artifact_paths must be unique".into());
        }
        result.push(path.to_string());
    }
    Ok(result)
}

fn owns(candidate: &FrontierCandidate, path: &str) -> bool {
    candidate
        .owned_outputs
        .iter()
        .chain(&candidate.write_set)
        .any(|root| {
            let root = super::normalize_path(root);
            let path = super::normalize_path(path);
            path == root
                || path
                    .strip_prefix(&root)
                    .is_some_and(|tail| tail.starts_with('/'))
        })
}

/// None is an explicit serial/decline; Some is the model-authored, bound plan.
pub(crate) fn validate_choice(
    choice: &ExecutionChoice,
    offer: &PendingOffer,
    revision: u64,
) -> Result<Option<Vec<FrontierCandidate>>, String> {
    if choice.offer_id != offer.id {
        return Err("stale or mismatched offer_id".into());
    }
    if revision != offer.revision {
        return Err("offer expired after an observed tool-state change".into());
    }
    if choice.reason.trim().is_empty() {
        return Err("choose_execution_mode_v2 requires a nonempty reason".into());
    }
    if matches!(choice.mode.as_str(), "serial" | "decline") {
        if offer.response_policy == OfferResponsePolicy::ForcedParallel {
            return Err("mandatory parallelization offer requires mode=parallel and your own plan; serial/decline is not allowed while this offer is pending".into());
        }
        if choice.plan.is_some() {
            return Err("serial/decline must omit plan".into());
        }
        return Ok(None);
    }
    if choice.mode != "parallel" {
        return Err("mode must be parallel, serial or decline".into());
    }
    let plan = choice
        .plan
        .as_ref()
        .ok_or("parallel choice requires an explicit plan")?;
    if plan.policy_version != POLICY
        || plan.failure_policy != "continue"
        || plan.join_policy != "all_terminal"
    {
        return Err(
            "bounded Codex plans require semserve.dag-policy.v1, continue, all_terminal".into(),
        );
    }
    if plan.acceptance_policy.operator != "all"
        || !plan.acceptance_policy.validators.is_empty()
        || plan.acceptance_policy.minimum_score != 0.0
    {
        return Err("no trusted acceptance validators are registered; use all, [], 0".into());
    }
    if plan.subtasks.len() < 2 || plan.subtasks.len() > offer.candidates.len() {
        return Err("parallel plan must contain 2..runtime_max_subtasks children".into());
    }
    let mut ids = BTreeSet::new();
    let mut assigned = BTreeSet::new();
    let mut bound = Vec::new();
    for task in &plan.subtasks {
        if task.id.len() > 64
            || !task
                .id
                .as_bytes()
                .first()
                .is_some_and(u8::is_ascii_alphabetic)
            || !task
                .id
                .bytes()
                .all(|value| value.is_ascii_alphanumeric() || b"_-".contains(&value))
            || !ids.insert(&task.id)
        {
            return Err("subtask ids must be unique short identifiers".into());
        }
        if task.task.trim().is_empty()
            || task.task.chars().count() > 8192
            || !task.inputs.is_object()
        {
            return Err(
                "subtasks require a bounded nonempty task and concrete object inputs".into(),
            );
        }
        if !task.depends_on.is_empty() {
            return Err("this ready-frontier executor accepts independent children only; defer dependent work".into());
        }
        let paths = required_paths(&task.completion_contract)?;
        let matches: Vec<_> = offer
            .candidates
            .iter()
            .filter(|candidate| paths.iter().any(|path| owns(candidate, path)))
            .collect();
        if matches.len() != 1 {
            return Err("each subtask must map to exactly one offered candidate".into());
        }
        let candidate = matches[0];
        if !assigned.insert(&candidate.id) || paths.iter().any(|path| !owns(candidate, path)) {
            return Err("do not duplicate candidates or write outside their ownership".into());
        }
        if let Some(required) = candidate
            .completion_contract
            .get("required_artifact_paths")
            .and_then(Value::as_array)
            && required.iter().any(|path| {
                !path
                    .as_str()
                    .is_some_and(|path| paths.iter().any(|actual| actual == path))
            })
        {
            return Err("plan must preserve the Runtime-verified required_artifact_paths".into());
        }
        let mut child = candidate.clone();
        child.goal = format!(
            "{}\nRuntime-verified work unit: {}\nConcrete plan inputs: {}\nInput refs: {}\nModel plan completion_contract: {}",
            task.task,
            candidate.goal,
            task.inputs,
            json!(task.input_refs),
            task.completion_contract
        );
        bound.push(child);
    }
    let frontier = FrontierState {
        ready_upsert: bound.clone(),
        ..Default::default()
    };
    if frontier.safe_width(bound.len()) != bound.len() {
        return Err("planned children contain read/write ownership conflicts".into());
    }
    Ok(Some(bound))
}

pub(crate) fn tool_spec(offer_id: Option<&str>, response_policy: OfferResponsePolicy) -> ToolSpec {
    let id_schema = match offer_id {
        Some(id) => json!({"type":"string","enum":[id]}),
        None => json!({"type":"string"}),
    };
    let contract = json!({"type":"object","additionalProperties":true,"required":["required_artifact_paths"],"properties":{
        "required_artifact_paths":{"type":"array","minItems":1,"items":{"type":"string"}},
        "required_artifact_kinds":{"type":"array","items":{"type":"string"}},
        "required_test_targets":{"type":"array","items":{"type":"string"}}
    }});
    let subtask = json!({"type":"object","additionalProperties":false,"required":["id","task","completion_contract"],"properties":{
        "id":{"type":"string"},"task":{"type":"string"},
        "depends_on":{"type":"array","items":{"type":"string"}},
        "input_refs":{"type":"array","items":{"type":"string"}},
        "inputs":{"type":"object","additionalProperties":true},"completion_contract":contract
    }});
    let acceptance = json!({"type":"object","additionalProperties":false,"required":["operator","validators","minimum_score"],"properties":{
        "operator":{"type":"string","enum":["all"]},"validators":{"type":"array","items":{"type":"string"}},
        "minimum_score":{"type":"number","enum":[0]}
    }});
    let plan = json!({"type":"object","additionalProperties":false,"required":["policy_version","subtasks","failure_policy","join_policy","acceptance_policy"],"properties":{
        "policy_version":{"type":"string","enum":[POLICY]},"failure_policy":{"type":"string","enum":["continue"]},
        "join_policy":{"type":"string","enum":["all_terminal"]},"acceptance_policy":acceptance,
        "subtasks":{"type":"array","minItems":2,"items":subtask}
    }});
    let forced = response_policy == OfferResponsePolicy::ForcedParallel;
    let required = if forced {
        json!(["offer_id", "mode", "reason", "plan"])
    } else {
        json!(["offer_id", "mode", "reason"])
    };
    let modes = if forced {
        json!(["parallel"])
    } else {
        json!(["parallel", "serial", "decline"])
    };
    let schema = json!({"type":"object","additionalProperties":false,"required":required,"properties":{
        "offer_id":id_schema,"mode":{"type":"string","enum":modes},"reason":{"type":"string","minLength":1},"plan":plan
    }});
    ToolSpec::Function(ResponsesApiTool {
        name: TOOL.into(),
        description: format!(
            "{} Runtime validates the plan before fork.",
            response_policy.decision_rule()
        ),
        strict: false,
        defer_loading: None,
        parameters: serde_json::from_value::<JsonSchema>(schema)
            .expect("static SP decision schema"),
        output_schema: None,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    fn offer() -> PendingOffer {
        PendingOffer::new(
            ["a", "b"]
                .into_iter()
                .map(|id| FrontierCandidate {
                    id: id.into(),
                    goal: format!("unit-{id}"),
                    write_set: vec![format!("{id}.txt")],
                    owned_outputs: vec![format!("{id}.txt")],
                    completion_contract: json!({"required_artifact_paths":[format!("{id}.txt")]}),
                    ..Default::default()
                })
                .collect(),
            7,
            OfferResponsePolicy::ForcedParallel,
        )
    }
    fn choice(offer: &PendingOffer) -> ExecutionChoice {
        serde_json::from_value(json!({"offer_id":offer.id,"mode":"parallel","reason":"independent units", "plan":{
            "policy_version":POLICY,"failure_policy":"continue","join_policy":"all_terminal","acceptance_policy":{"operator":"all","validators":[],"minimum_score":0},
            "subtasks":[{"id":"left","task":"implement a","completion_contract":{"required_artifact_paths":["a.txt"]}},
                {"id":"right","task":"implement b","completion_contract":{"required_artifact_paths":["b.txt"]}}]}})).expect("choice")
    }
    #[test]
    fn accepts_only_explicit_bound_parallel_plan() {
        let offer = offer();
        let bound = validate_choice(&choice(&offer), &offer, 7)
            .expect("valid")
            .expect("parallel");
        assert_eq!(bound.len(), 2);
        assert_eq!(bound[0].id, "a");
        assert!(bound[0].goal.contains("implement a"));
    }
    #[test]
    fn rejects_stale_offer_and_changed_evidence() {
        let offer = offer();
        let mut choice = choice(&offer);
        assert!(validate_choice(&choice, &offer, 8).is_err());
        choice.offer_id = "old".into();
        assert!(validate_choice(&choice, &offer, 7).is_err());
    }
    #[test]
    fn serial_and_decline_never_return_branches() {
        let mut offer = offer();
        offer.response_policy = OfferResponsePolicy::Optional;
        for mode in ["serial", "decline"] {
            let mut choice = choice(&offer);
            choice.mode = mode.into();
            assert!(validate_choice(&choice, &offer, 7).is_err());
            choice.plan = None;
            assert!(
                validate_choice(&choice, &offer, 7)
                    .expect("valid")
                    .is_none()
            );
        }
    }
    #[test]
    fn rejects_single_and_duplicate_candidate_plans() {
        let offer = offer();
        let mut choice = choice(&offer);
        choice.plan.as_mut().expect("plan").subtasks[1].completion_contract =
            json!({"required_artifact_paths":["a.txt"]});
        assert!(validate_choice(&choice, &offer, 7).is_err());
        choice.plan.as_mut().expect("plan").subtasks.pop();
        assert!(validate_choice(&choice, &offer, 7).is_err());
    }
    #[test]
    fn rejects_future_work_and_mixed_ownership() {
        let offer = offer();
        let mut choice = choice(&offer);
        choice.plan.as_mut().expect("plan").subtasks[0].completion_contract =
            json!({"required_artifact_paths":["a.txt","unoffered.txt"]});
        assert!(validate_choice(&choice, &offer, 7).is_err());
    }
    #[test]
    fn rejects_dependencies_and_unsupported_join_policies() {
        let offer = offer();
        let mut choice = choice(&offer);
        choice.plan.as_mut().expect("plan").subtasks[1]
            .depends_on
            .push("left".into());
        assert!(validate_choice(&choice, &offer, 7).is_err());
        choice.plan.as_mut().expect("plan").subtasks[1]
            .depends_on
            .clear();
        choice.plan.as_mut().expect("plan").join_policy = "any_accepted".into();
        assert!(validate_choice(&choice, &offer, 7).is_err());
    }
    #[test]
    fn schema_binds_the_offer_nonce() {
        let ToolSpec::Function(spec) =
            tool_spec(Some("v2-test"), OfferResponsePolicy::ForcedParallel)
        else {
            panic!("function")
        };
        let value = serde_json::to_value(spec.parameters).expect("schema");
        assert_eq!(value["properties"]["offer_id"]["enum"], json!(["v2-test"]));
        assert_eq!(value["properties"]["mode"]["enum"], json!(["parallel"]));
        assert!(
            value["required"]
                .as_array()
                .unwrap()
                .contains(&json!("plan"))
        );
    }

    #[test]
    fn mandatory_policy_rejects_serial_decline_and_missing_plan() {
        let offer = offer();
        for mode in ["serial", "decline", "parallel"] {
            let mut choice = choice(&offer);
            choice.mode = mode.into();
            choice.plan = None;
            assert!(validate_choice(&choice, &offer, 7).is_err());
        }
        assert!(offer.system_instruction().contains(&offer.id));
        assert!(
            offer
                .system_instruction()
                .contains("only this parent decision turn")
        );
        assert!(offer.prompt().contains("mandatory parallelization offer"));
        assert!(!offer.prompt().contains("or mode=serial/decline"));
    }

    #[test]
    fn policy_defaults_to_forced_and_optional_requires_explicit_override() {
        assert_eq!(
            OfferResponsePolicy::resolve(None, None),
            OfferResponsePolicy::ForcedParallel
        );
        assert_eq!(
            OfferResponsePolicy::resolve(Some("typo"), Some("optional")),
            OfferResponsePolicy::ForcedParallel
        );
        assert_eq!(
            OfferResponsePolicy::resolve(Some("optional"), Some("forced_parallel")),
            OfferResponsePolicy::Optional
        );
        assert_eq!(
            OfferResponsePolicy::resolve(None, Some("optional")),
            OfferResponsePolicy::Optional
        );
        let ToolSpec::Function(spec) = tool_spec(None, OfferResponsePolicy::Optional) else {
            panic!("function")
        };
        let value = serde_json::to_value(spec.parameters).unwrap();
        assert_eq!(
            value["properties"]["mode"]["enum"],
            json!(["parallel", "serial", "decline"])
        );
        assert!(
            !value["required"]
                .as_array()
                .unwrap()
                .contains(&json!("plan"))
        );
    }
}
