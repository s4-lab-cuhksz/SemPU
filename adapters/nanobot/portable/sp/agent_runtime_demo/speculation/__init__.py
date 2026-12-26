"""Optional, effect-aware speculative execution for the agent runtime."""

from agent_runtime_demo.speculation.manager import (
    SpeculationConfig,
    SpeculationManager,
    SpeculativeToolResult,
)
from agent_runtime_demo.speculation.predictor import ActionPrediction, SmallActionPredictor

__all__ = [
    "ActionPrediction",
    "SmallActionPredictor",
    "SpeculationConfig",
    "SpeculationManager",
    "SpeculativeToolResult",
]
