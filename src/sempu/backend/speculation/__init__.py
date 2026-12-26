"""Optional, effect-aware speculative execution for the agent runtime."""

from sempu.backend.speculation.manager import (
    SpeculationConfig,
    SpeculationManager,
    SpeculativeToolResult,
)
from sempu.backend.speculation.predictor import ActionPrediction, SmallActionPredictor

__all__ = [
    "ActionPrediction",
    "SmallActionPredictor",
    "SpeculationConfig",
    "SpeculationManager",
    "SpeculativeToolResult",
]
