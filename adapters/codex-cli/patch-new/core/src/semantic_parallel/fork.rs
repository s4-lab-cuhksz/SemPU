//! Runtime-owned full-history branches and bounded joins.
use super::FrontierCandidate;
use crate::agent::api::{AgentInput, SpawnRequest};
use crate::agent::child_config::{
    SpawnConfigOptions, SpawnConfigVersion, prepare_agent_spawn_config,
};
use crate::agent::next_thread_spawn_depth;
use crate::agent::status::is_final;
use crate::agent::types::{AgentMessage, SpawnAgentForkMode, SpawnAgentOptions};
use crate::session::session::Session;
use crate::session::step_context::StepContext;
use crate::thread_spawn::ThreadSpawnRequest;
use crate::tools::handlers::multi_agents_common::thread_spawn_source;
use codex_protocol::ThreadId;
use codex_protocol::protocol::{AgentStatus, MultiAgentVersion};
use codex_protocol::user_input::UserInput;
use futures::StreamExt;
use serde::Serialize;
use std::sync::Arc;
use std::time::Duration;
use tokio_util::sync::CancellationToken;

pub(crate) fn render_branch_head(candidate: &FrontierCandidate) -> String {
    format!(
        "[SP_BRANCH]\nGoal: {}\nread_set: {}\nwrite_set: {}\nowned_outputs: {}\ncompletion_contract: {}\n\nComplete this work unit only. Write files only within your write_set; do not touch sibling branches' files. The Runtime owns spawning and joining. Inherited frontier reports are historical context; execute this frozen contract and return its result to the parent.",
        candidate.goal,
        candidate.read_set.join(", "),
        candidate.write_set.join(", "),
        candidate.owned_outputs.join(", "),
        serde_json::to_string(&candidate.completion_contract).unwrap_or_default(),
    )
}

/// Identity stays attached even when an earlier candidate fails to spawn.
#[derive(Clone, Debug, Serialize)]
pub(crate) struct BranchOutcome {
    pub candidate_id: String,
    pub thread_id: Option<ThreadId>,
    pub owned_outputs: Vec<String>,
    pub status: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

async fn spawn_one(
    session: &Arc<Session>,
    step_context: &Arc<StepContext>,
    call_id: &str,
    task_name: String,
    candidate: &FrontierCandidate,
) -> Result<ThreadId, String> {
    let turn = &step_context.turn;
    if turn.multi_agent_version == MultiAgentVersion::V2 {
        // Match the native MAv2 spawn tool, including message attribution,
        // full-history options, inherited environments and usage hints.
        return crate::thread_spawn::spawn(
            session,
            step_context,
            call_id,
            ThreadSpawnRequest {
                task_name,
                message: AgentMessage::Plaintext(render_branch_head(candidate)),
                fork_mode: Some(SpawnAgentForkMode::FullHistory),
                agent_type: None,
                model: None,
                reasoning_effort: None,
            },
        )
        .await
        .map(|spawned| spawned.agent.thread_id)
        .map_err(|err| err.to_string());
    }
    let prepared = prepare_agent_spawn_config(
        session,
        step_context,
        SpawnConfigOptions {
            version: SpawnConfigVersion::V1,
            full_history_fork: true,
            role_name: None,
            model: None,
            reasoning_effort: None,
        },
    )
    .await
    .map_err(|err| format!("prepare: {err}"))?;
    let source = thread_spawn_source(
        session.thread_id,
        &turn.session_source,
        next_thread_spawn_depth(&turn.session_source),
        None,
        Some(task_name),
    )
    .map_err(|err| format!("source: {err:?}"))?;
    session
        .services
        .agent_control
        .spawn(SpawnRequest {
            caller: session.thread_id,
            config: prepared.config,
            input: AgentInput::UserInput(vec![UserInput::Text {
                text: render_branch_head(candidate),
                text_elements: Vec::new(),
            }]),
            source,
            options: SpawnAgentOptions {
                fork_parent_spawn_call_id: Some(call_id.to_string()),
                fork_mode: Some(SpawnAgentForkMode::FullHistory),
                parent_thread_id: Some(session.thread_id),
                parent_turn_id: Some(turn.sub_id.clone()),
                root_turn_id: turn.turn_metadata_state.root_turn_id(),
                turn_trigger: turn.turn_metadata_state.current_turn_trigger(),
                environments: Some(step_context.inherited_environments.clone()),
                disabled_plugin_ids: Some(turn.disabled_plugin_ids.clone()),
                multi_agent_v2_usage_hints: None,
                cyber_access_program: turn.cyber_access_program,
            },
        })
        .await
        .map(|(agent, _)| agent.thread_id)
        .map_err(|err| err.to_string())
}

/// Accepted children remain owned if the parent tool future is aborted.
struct BranchGuard {
    session: Arc<Session>,
    ids: Vec<ThreadId>,
}
impl Drop for BranchGuard {
    fn drop(&mut self) {
        if self.ids.is_empty() {
            return;
        }
        let session = self.session.clone();
        let ids = std::mem::take(&mut self.ids);
        tokio::spawn(async move {
            let control = session
                .services
                .local_agent_runtime
                .control(session.session_id());
            for id in ids {
                if let Err(err) = control.shutdown_live_agent(id).await {
                    tracing::warn!(%id, %err, "SP branch cleanup failed");
                }
            }
        });
    }
}

async fn join_one(session: &Session, id: ThreadId) -> Result<AgentStatus, String> {
    let control = session
        .services
        .local_agent_runtime
        .control(session.session_id());
    let mut updates = control
        .subscribe_status(id)
        .await
        .map_err(|err| err.to_string())?;
    while let Some(update) = updates.next().await {
        let update = update.map_err(|err| err.to_string())?;
        let Some(status) = update.status() else {
            continue;
        };
        if is_final(status) || matches!(status, AgentStatus::Interrupted) {
            return Ok(status.clone());
        }
    }
    Err("branch status stream closed before a terminal result".to_string())
}

pub(crate) fn status_label(status: &AgentStatus) -> &'static str {
    match status {
        AgentStatus::Completed(_) => "completed",
        AgentStatus::Errored(_) => "errored",
        AgentStatus::Interrupted => "interrupted",
        AgentStatus::Shutdown => "shutdown",
        _ => "not_found",
    }
}

/// Parent inference resumes after every admitted branch has an outcome.
/// Completed means the child turn ended, not that its artifact contract passed.
pub(crate) async fn execute_branches(
    session: &Arc<Session>,
    step_context: &Arc<StepContext>,
    call_id: &str,
    candidates: &[FrontierCandidate],
    cancellation: &CancellationToken,
) -> Vec<BranchOutcome> {
    let mut guard = BranchGuard {
        session: session.clone(),
        ids: Vec::new(),
    };
    let mut outcomes: Vec<_> = candidates
        .iter()
        .map(|candidate| BranchOutcome {
            candidate_id: candidate.id.clone(),
            thread_id: None,
            owned_outputs: candidate.owned_outputs.clone(),
            status: "spawn_failed".to_string(),
            error: None,
        })
        .collect();
    let group = uuid::Uuid::new_v4().simple().to_string();
    let timeout_secs = std::env::var("CODEX_SP_JOIN_TIMEOUT_SECS")
        .ok()
        .and_then(|value| value.parse::<u64>().ok())
        .unwrap_or(600)
        .clamp(1, 3600);
    let work = async {
        for (index, candidate) in candidates.iter().enumerate() {
            let name = format!("sp_{}_{index}", &group[..12]);
            match spawn_one(session, step_context, call_id, name, candidate).await {
                Ok(id) => {
                    guard.ids.push(id);
                    outcomes[index].thread_id = Some(id);
                    outcomes[index].status = "running".to_string();
                }
                Err(err) => {
                    tracing::warn!(candidate_id = %candidate.id, error = %err, "SP runtime fork failed");
                    outcomes[index].error = Some(err.chars().take(500).collect());
                }
            }
        }
        for result in &mut outcomes {
            let Some(id) = result.thread_id else { continue };
            match join_one(session, id).await {
                Ok(status) => {
                    result.status = status_label(&status).to_string();
                    if let AgentStatus::Errored(error) = status {
                        result.error = Some(error.chars().take(500).collect());
                    }
                }
                Err(error) => {
                    result.status = "join_failed".to_string();
                    result.error = Some(error.chars().take(500).collect());
                }
            }
        }
    };
    let stopped = tokio::select! {
        biased;
        _ = cancellation.cancelled() => Some("cancelled"),
        result = tokio::time::timeout(Duration::from_secs(timeout_secs), work) => result.err().map(|_| "timed_out"),
    };
    if let Some(reason) = stopped {
        for result in &mut outcomes {
            if result.status == "running" || (result.thread_id.is_none() && result.error.is_none())
            {
                result.status = reason.to_string();
            }
        }
    }
    // Reclaim before publishing the receipt, including interrupted branches.
    let control = session
        .services
        .local_agent_runtime
        .control(session.session_id());
    for id in &guard.ids {
        if let Err(err) = control.shutdown_live_agent(*id).await {
            tracing::warn!(%id, %err, "SP branch shutdown failed");
        }
    }
    guard.ids.clear();
    outcomes
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn branch_head_carries_frozen_contract() {
        let candidate = FrontierCandidate {
            id: "b1".to_string(),
            goal: "implement lib_a".to_string(),
            write_set: vec!["lib_a.py".to_string()],
            owned_outputs: vec!["lib_a.py".to_string()],
            completion_contract: serde_json::json!({"required_artifact_paths": ["lib_a.py"]}),
            ..Default::default()
        };
        let head = render_branch_head(&candidate);
        for text in [
            "[SP_BRANCH]",
            "implement lib_a",
            "lib_a.py",
            "completion_contract",
            "do not touch sibling branches",
        ] {
            assert!(head.contains(text));
        }
    }
    #[test]
    fn interrupted_and_shutdown_are_not_completed() {
        assert_eq!(status_label(&AgentStatus::Interrupted), "interrupted");
        assert_eq!(status_label(&AgentStatus::Shutdown), "shutdown");
        assert_eq!(status_label(&AgentStatus::Completed(None)), "completed");
    }
}
