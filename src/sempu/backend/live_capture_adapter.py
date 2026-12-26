"""Inference-only worker and coordinator-only commit capture for live A/B."""
import copy
from dataclasses import replace
import time


def generation_provider_class(base_provider, record, local, wire_local):
    class GenerationOnlyProvider(base_provider):
        speculation_inference_only=True

        def complete(self,state,tools,routing_context):
            generation_id=state.inference_request_id.rsplit('-spec-',1)[-1]
            physical_scope=state.scope_id+'/speculative/'+generation_id
            local.scope=physical_scope;wire_local.scope=physical_scope
            local.expected_model=self.model
            start=time.time();before=copy.deepcopy(state.messages)
            try:
                turn=super().complete(state,tools,replace(routing_context,requested_model=self.model))
                record('speculative_turns.jsonl',{'scope':physical_scope,'logical_scope':state.scope_id,
                    'generation_id':generation_id,'step':state.step,'start':start,'end':time.time(),
                    'messages':before+[turn.assistant_message],'tools':tools,'usage':turn.usage,
                    'route_info':turn.route_info,'model':self.model,'requested_reasoning':'off'})
                return turn
            except BaseException as exc:
                record('speculative_turns.jsonl',{'scope':physical_scope,'logical_scope':state.scope_id,
                    'generation_id':generation_id,'step':state.step,'start':start,'end':time.time(),
                    'provider_error':type(exc).__name__,'model':self.model})
                raise
    return GenerationOnlyProvider


def capture_committed_business(runtime,state,turn,record,capture_delta,capture_fixtures):
    """Match the ordinary CaptureProvider side effects only after authorization."""
    capture_fixtures()
    delta,error=capture_delta(state.run_id,state.scope_id,turn.content or '',state.step)
    record('summary_captures.jsonl',{'scope':state.scope_id,'reported_at_step':state.step,
        'captured':delta is not None,'error':error,'delta':delta,'source':'verified_speculative_commit'})
    ticket=runtime._hs_ticket
    assert ticket is not None and ticket.disposition=='authorized'
    now=time.time()
    record('turns.jsonl',{'scope':state.scope_id,'parent_task_id':state.parent_task_id,'step':state.step,
        'start':now,'end':now,'messages':copy.deepcopy(state.messages)+[turn.assistant_message],
        'tools':copy.deepcopy(ticket.schemas),'usage':turn.usage,'route_info':turn.route_info,
        'model':runtime.provider.model,'handshake':False,'handshake_input':None,
        'reused_speculative':True,'source_physical_scope':state.scope_id+'/speculative/'+ticket.id,
        'timing_semantics':'logical commit only; physical request is in speculative_turns and api_events'})
