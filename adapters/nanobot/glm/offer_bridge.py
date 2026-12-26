"""Opt-in parent-side Nanobot bridge for the original SemanticParallel V2 controller.

The host owns the verified context, parent-local tool registry, clock and executor.
No tools or model provider are installed globally.
"""
import json

from agent_runtime_demo.parallel_control_v2 import ControllerV2, V2_TOOL
from nanobot.agent.tools.base import Tool, ToolResult
from nanobot.agent.tools.context import current_request_context


class NanobotOfferBridge:
    def __init__(self, *, registry, controller: ControllerV2, owner, session_key, execute_plan):
        if registry.has(V2_TOOL):
            raise ValueError("SP choice tool already registered")
        self.registry = registry
        self.controller = controller
        self.owner = owner  # (run_id, task_id, scope_id)
        self.session_key = session_key
        self.execute_plan = execute_plan
        self.offer = None
        self.step = -1
        self.closed = False
        self.executing = False
        self.events = []

    def advance(self, step):
        """Called at a parent step boundary, even if no new evidence arrives."""
        if self.closed or step < self.step:
            raise ValueError("Closed bridge or non-monotonic parent step")
        self.step = step
        if self.offer and step > self.offer.expires_after_step:
            self.events.append({"event": "expired", "offer_id": self.offer.offer_id})
            self._retire()

    def _retire(self):
        if self.offer:
            self.controller.close(self.offer)
            self.registry.unregister(V2_TOOL)
            self.offer = None

    def observe(self, context):
        if (context.run_id, context.task_id, context.scope_id) != self.owner:
            raise ValueError("Context belongs to another parent")
        self.advance(context.step)
        if self.executing:
            raise ValueError("Parent is joining the current plan")
        offer, record = self.controller.evaluate(context, self.offer)
        self.events.append(record)
        if record["reason"] == "unchanged_state":
            return self.offer
        if offer is None:
            self._retire()
            return None
        if not offer.frontier_candidates or len(offer.frontier_candidates) < 2:
            self.controller.close(offer)
            self._retire()
            raise ValueError("SP offer lacks two host-verified candidates")
        self.offer = offer
        self.registry.register(ParentChoice(self))
        return offer

    def finish(self):
        if self.executing:
            raise ValueError("Parent plan still in flight")
        self._retire()
        self.controller.finish(self.owner[0], self.owner[2])
        self.closed = True


class ParentChoice(Tool):
    def __init__(self, bridge):
        self.bridge = bridge
        self.ticket = bridge.offer

    @property
    def name(self):
        return V2_TOOL

    @property
    def description(self):
        return self.bridge.controller.prompt(self.ticket)

    @property
    def parameters(self):
        schema = self.bridge.controller.schema(self.ticket)["function"]["parameters"]
        # Refreshes preserve the original offer ID. Bind the choice to its actual revision too.
        schema["properties"]["state_revision"] = {"type": "string", "enum": [self.ticket.context_fingerprint]}
        schema["required"].append("state_revision")
        return schema

    async def execute(self, state_revision, **arguments):
        bridge = self.bridge
        caller = current_request_context()
        if caller is None or caller.session_key != bridge.session_key:
            return ToolResult.error("Offer belongs to another parent session")
        if bridge.offer is not self.ticket or self.ticket.context_fingerprint != state_revision:
            return ToolResult.error("Stale or consumed Offer revision")
        if arguments.get("mode") not in ("parallel", "serial", "decline") or not str(arguments.get("reason") or "").strip():
            return ToolResult.error("Parent must explicitly choose and give a reason")
        if arguments.get("mode") in ("serial", "decline"):
            bridge.controller.decline(arguments, self.ticket, bridge.step)
            bridge.events.append({"event": "parent_declined", "offer_id": self.ticket.offer_id})
            bridge._retire()
            return "Continue serially"
        plan, _ = bridge.controller.parse(arguments, self.ticket, bridge.step, self.ticket.maximum_width)
        # Consume before yielding. Partial/cancelled execution must never silently respawn work.
        bridge.registry.unregister(self.name)
        bridge.offer = None
        bridge.executing = True
        bridge.events.append({"event": "parent_accepted", "offer_id": self.ticket.offer_id})
        try:
            result = await bridge.execute_plan(plan)
            encoded = json.dumps(result, ensure_ascii=False)
            bridge.events.append({"event": "executor_returned", "offer_id": self.ticket.offer_id})
            return encoded
        except BaseException as error:
            bridge.events.append({"event": "executor_interrupted", "offer_id": self.ticket.offer_id,
                                  "error_type": type(error).__name__})
            raise
        finally:
            bridge.executing = False
