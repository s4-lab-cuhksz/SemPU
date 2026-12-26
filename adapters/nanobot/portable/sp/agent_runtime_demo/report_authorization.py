"""Coordinator-only authorization for the dedicated frontier-report tool.

Leases never enter model history, predictor features, or the fork checkpoint.
Schema preview on a shallow Runtime copy only replaces that copy's lease.
"""
from __future__ import annotations

import threading
import json
from .recovery_state import business_evidence

REPORT = 'report_frontier_state'
VERSION = 'report-request-authorization-v2-scoped-resume'


class ReportAuthorizationError(RuntimeError):
    pass


class ReportAuthorizationMixin:
    @staticmethod
    def _report_scoped_prompt(state, prompt):
        scope = {'mode':'report_only', 'run_id':state.run_id, 'scope_id':state.scope_id,
                 'request_id':state.inference_request_id,
                 'generation':state.v2_frontier_handshake_generation}
        return (prompt + '\n[RUNTIME_REQUEST_SCOPE] ' + json.dumps(scope, sort_keys=True) +
                '\nThis instruction authorizes only the request and generation above. '
                'After its report result, it is historical context, not an instruction '
                'to report again. Subsequent business requests must resume the original task.')

    def _report_business_mode(self, state):
        if (self.depth != 0 or state.parent_task_id
                or self.parallel_controller_v2.mode == 'off'
                or state.v2_frontier_handshake_pending
                or state.pending_v2_offer is not None or state.pending_parallel_offer is not None
                or state.tool_repair_mode or state.v2_frontier_handshake_generation <= 0):
            return
        # Logical generation only: speculative and actual business request IDs
        # differ. Never claim that the preview has already committed a report.
        marker = '[RUNTIME_BUSINESS_MODE] ' + json.dumps({
            'run_id':state.run_id, 'scope_id':state.scope_id,
            'generation':state.v2_frontier_handshake_generation, 'mode':'business',
            'instruction':'Report-only instructions in earlier messages do not authorize this request. '
                          'Continue the original unfinished task using the currently exposed tools. '
                          'Do not call report_frontier_state here; only Runtime can open a new report request.',
        }, sort_keys=True)
        if not any(m.get('role') == 'user' and m.get('content') == marker for m in state.messages):
            state.messages.append({'role':'user', 'content':marker})

    def _report_gate_init(self):
        self._report_request_lease = None
        self._report_dispatch_permit = None
        self._report_used_requests = set()
        self._report_violation_key = None
        self._report_violation_count = 0
        self._report_gate_lock = threading.Lock()

    def _report_signature(self, state):
        return (state.run_id, state.scope_id, state.task_id,
                state.inference_request_id, state.step,
                state.v2_frontier_handshake_generation)

    def _report_reset_schema_authorization(self):
        # Assignment is intentional: _hs_business_preview uses copy.copy(self).
        # Do not mutate a shared container or the authoritative request state.
        self._report_request_lease = None
        self._frontier_report_request_active = False

    def _report_grant(self, state):
        self._report_request_lease = self._report_signature(state)
        self.tracer.emit('report_authorization_granted', scope_id=state.scope_id,
                         step=state.step, request_id=state.inference_request_id,
                         generation=state.v2_frontier_handshake_generation)

    @staticmethod
    def _report_without_schema(schemas):
        return [s for s in schemas if s.get('function', {}).get('name') != REPORT]

    def _report_context_error(self, state):
        if self.depth != 0 or state.parent_task_id:
            return 'report_not_allowed_in_child'
        if not state.inference_request_id:
            return 'report_request_identity_missing'
        if (self.parallel_controller_v2.mode == 'off'
                or not state.v2_frontier_handshake_pending
                or not getattr(self, '_frontier_report_request_active', False)):
            return 'report_no_active_handshake'
        if (state.pending_v2_offer is not None or state.pending_parallel_offer is not None
                or state.tool_repair_mode):
            return 'report_request_mode_conflict'
        if state.v2_frontier_handshake_generation <= state.v2_frontier_committed_generation:
            return 'report_generation_already_committed'
        if self._report_request_lease != self._report_signature(state):
            return 'report_request_lease_stale'
        return ''

    def _report_admit_batch(self, state, calls):
        """Consume exactly one dispatch permit before any tool side effect."""
        if not any(c.name == REPORT for c in calls):
            return ''
        if len(calls) != 1:
            return 'report_mixed_tool_batch'
        with self._report_gate_lock:
            error = self._report_context_error(state)
            signature = self._report_signature(state)
            if not error and signature in self._report_used_requests:
                error = 'report_request_already_dispatched'
            if error:
                return error
            self._report_used_requests.add(signature)
            self._report_dispatch_permit = (signature, calls[0].id)
        return ''

    def _report_call_error(self, state, call):
        """Defense at the actual single-call dispatch boundary, including bypasses."""
        if call.name != REPORT:
            return ''
        with self._report_gate_lock:
            error = self._report_context_error(state)
            if error:
                return error
            if self._report_dispatch_permit != (self._report_signature(state), call.id):
                return 'report_dispatch_permit_missing'
            self._report_dispatch_permit = None
        return ''

    def _report_reject_batch(self, state, calls, model_node_id, reason):
        """Close every call ID; never merge a rejected report as tool evidence."""
        if getattr(self, '_hs_ticket', None) is not None:
            self._hs_discard('report_authorization:' + reason)
        cursor = model_node_id
        for call in calls:
            cursor = self._guard_receipt(state, call, cursor, {
                'ok': False, 'completed': False, 'not_executed': True,
                'status': 'report_authorization_rejected', 'reason': reason,
                'error': ('No report action was executed. Use the tools exposed for this '
                          'request; report_frontier_state is available only during an '
                          'explicit Runtime report-only handshake.'),
            })
        from .handshake_speculation import protocol_complete
        if not protocol_complete(state.messages):
            raise ReportAuthorizationError('Rejected report tool history is not balanced')
        # The rejected report itself may change fact_digest via failure evidence.
        # It must not reset its own recovery budget. Only a completed successful
        # non-report business receipt permits another bounded recovery period.
        business_receipt = None
        for message in reversed(state.messages):
            if message.get('role') != 'tool' or message.get('name') == REPORT:
                continue
            try:
                receipt = json.loads(message.get('content', ''))
            except (ValueError, TypeError):
                continue
            if business_evidence(message.get('name'), receipt):
                business_receipt = message.get('tool_call_id')
                break
        key = (state.run_id, state.scope_id, business_receipt)
        if key != self._report_violation_key:
            self._recovery_change(state, 'resolve', 'report')
            self._report_violation_key = key
            self._report_violation_count = 0
        self._report_violation_count += 1
        if self._report_violation_count == 1:
            self._recovery_change(state, 'begin', 'report', 'unauthorized_report', 2)
        else:
            self._recovery_change(state, 'consume', 'report', self._recovery_batch(state))
        self.tracer.emit('report_authorization_rejected', scope_id=state.scope_id,
                         step=state.step, request_id=state.inference_request_id,
                         generation=state.v2_frontier_handshake_generation,
                         reason=reason, rejected_call_ids=[c.id for c in calls],
                         attempt=self._report_violation_count)
        # Give the next ordinary business request an explicit mode transition,
        # rather than leaving a historical report-only instruction most recent.
        if self._report_violation_count >= 3:
            self._recovery_change(state, 'block', 'report_authorization_recovery_exhausted')
            raise ReportAuthorizationError('Unauthorized frontier reporting persisted after two explicit business recovery requests')
        state.messages.append({'role':'user', 'content':
            '[RUNTIME_REPORT_RECOVERY] ' + json.dumps({
                'mode':'business', 'scope_id':state.scope_id,
                'closed_report_generation':state.v2_frontier_committed_generation,
                'rejected_request_id':state.inference_request_id,
                'attempt':self._report_violation_count,
                'instruction':'The report_frontier_state call was NOT executed. There is no active report authorization '
                              'for this request. Do not obey previous report-only prompts again. Resume '
                              'the original task now: implement unfinished work, obtain missing evidence, '
                              'or run the required check using exposed business tools. Use the existing '
                              'completion or blocked controls only when their requirements are satisfied.',
            }, sort_keys=True)})
        self.tracer.emit('report_business_recovery_requested', scope_id=state.scope_id,
                         step=state.step, rejected_request_id=state.inference_request_id,
                         generation=state.v2_frontier_committed_generation,
                         attempt=self._report_violation_count)
        return cursor
