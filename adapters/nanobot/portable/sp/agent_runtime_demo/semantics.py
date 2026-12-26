from agent_runtime_demo.types import RoutingContext, RuntimeState


def build_routing_context(
    state: RuntimeState, *, tools_available: bool
) -> RoutingContext:
    """Build non-semantic runtime metadata without inspecting task text.

    Domain, intent, and complexity are deliberately absent: VSR derives those
    signals from the standard request body and returns its decision in response
    headers.
    """

    return RoutingContext(
        retry_count=state.retry_count,
        tools_available=tools_available,
        route_mode=state.route_mode,
        requested_model=state.requested_model,
        last_selected_model=state.last_selected_model,
        weak_validation_failures=state.weak_validation_failures,
        required_for_join=state.required_for_join,
        on_critical_path=state.on_critical_path,
        escalation_reason=state.escalation_reason,
        reasoning_mode=state.reasoning_mode,
    )
