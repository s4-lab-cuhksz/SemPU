//! `semantic_parallel.frontier` world-state section.
//!
//! Carries the three handshake injection classes with SemServe placement
//! semantics ("reports are assets, views are leases"):
//! - H3A-style report request: `Standalone` (transient; evictable after the
//!   handshake round — "视图是租约").
//! - RUNTIME_PARALLEL_OFFER_V2: `Mergeable` (persistent section content —
//!   "offer 是资产").
//! - Join receipt: `Mergeable` (729-char compressed receipt — "结论进、视图不驻留").
//!
//! Snapshot equality drives diff rendering: only phase/content changes
//! re-inject, which preserves the frozen prefix (KV/prefix-cache discipline).

use super::PreviousSectionState;
use super::SectionTransition;
use super::WorldStateUpdate;
use super::WorldStateSection;
use crate::context::ContextualUserFragment;
use crate::semantic_parallel::FrontierSnapshot;
use codex_protocol::models::ContentItem;
use codex_protocol::models::ContentItemKind;
use codex_protocol::models::input_text;
use serde::Deserialize;
use serde::Serialize;

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub(crate) struct SemanticParallelFrontierState {
    snapshot: FrontierSnapshot,
}

impl SemanticParallelFrontierState {
    pub(crate) fn new(snapshot: FrontierSnapshot) -> Self {
        Self { snapshot }
    }
}

/// Injected fragment with stable markers so retained history can recognize it.
#[derive(Clone, Debug, PartialEq)]
struct FrontierFragment {
    text: String,
}

impl ContextualUserFragment for FrontierFragment {
    fn role(&self) -> &'static str {
        "user"
    }

    fn content_kind(&self) -> ContentItemKind {
        ContentItemKind("semantic_parallel.frontier".to_string())
    }

    fn markers(&self) -> (&'static str, &'static str) {
        Self::type_markers()
    }

    fn type_markers() -> (&'static str, &'static str) {
        ("<semantic_parallel_frontier>", "</semantic_parallel_frontier>")
    }

    fn body(&self) -> ContentItem {
        input_text(format!("\n{}\n", self.text))
    }
}

impl WorldStateSection for SemanticParallelFrontierState {
    const ID: &'static str = "semantic_parallel.frontier";
    type Snapshot = Self;

    fn render_diff(
        &self,
        previous: PreviousSectionState<'_, Self::Snapshot>,
    ) -> SectionTransition<Self::Snapshot> {
        if let PreviousSectionState::Known(previous) = &previous {
            if previous.snapshot == self.snapshot {
                return (None, Vec::new());
            }
        }
        let Some(content) = self.snapshot.content.clone() else {
            return (Some(self.clone()), Vec::new());
        };
        let fragment = FrontierFragment { text: content };
        // "View is a lease": the H3A-style report request is transient.
        let updates = match self.snapshot.phase.as_str() {
            "report_request" => WorldStateUpdate::optional_standalone_boxed_fragment(Some(
                Box::new(fragment),
            )),
            // Offer and receipt are assets: mergeable section content.
            _ => WorldStateUpdate::optional_boxed_fragment(Some(Box::new(fragment))),
        };
        (Some(self.clone()), updates)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::semantic_parallel::FrontierSnapshot;

    #[test]
    fn report_request_renders_standalone_update() {
        let section = SemanticParallelFrontierState::new(FrontierSnapshot {
            phase: "report_request".to_string(),
            content: Some("RUNTIME FRONTIER HANDSHAKE (H3A)".to_string()),
        });
        let (snapshot, updates) = section.render_diff(PreviousSectionState::Absent);
        assert!(snapshot.is_some());
        assert_eq!(updates.len(), 1);
        assert!(matches!(
            updates[0].placement,
            super::super::Placement::Standalone
        ));
    }

    #[test]
    fn disabled_section_renders_no_updates() {
        let section =
            SemanticParallelFrontierState::new(FrontierSnapshot::disabled());
        let (_, updates) = section.render_diff(PreviousSectionState::Absent);
        assert!(updates.is_empty());
    }
}
