"""Scope-local recovery obligations; existing guards retain their detectors.

Only authoritative dispatch/receipt paths mutate this ledger. Model/schema
previews read its generation but never copy work or advance recovery budgets.
"""
from dataclasses import dataclass

VERSION = 'scope-recovery-coordinator-v1'
CONTROL = frozenset({'report_frontier_state', 'choose_execution_mode',
                     'choose_execution_mode_v2', 'spawn_subtasks'})
NO_EVIDENCE = frozenset({'not_executed', '_semserve_reused', 'duplicate_in_same_turn',
                         'duplicate_no_new_evidence', 'duplicate_write_suppressed',
                         'duplicate_tool_circuit_breaker'})


def business_evidence(name, result):
    if not isinstance(result, dict) or result.get('ok') is not True:
        return False
    if any(result.get(k) for k in NO_EVIDENCE):
        return False
    if name in CONTROL:
        # A decision/handshake alone is not work. An actual successful child
        # join is evidence; the ordinary delivery/ownership gates still apply.
        return (name != 'report_frontier_state'
                and result.get('execution_mode') not in {'serial', 'decline'}
                and bool(result.get('subtasks')))
    return True


@dataclass
class Obligation:
    identity: str
    remaining: int
    mode: str = 'RECOVERY'
    last_batch: tuple | None = None


class RecoveryCoordinator:
    def __init__(self):
        self.generation = 0
        self.obligations = {}
        self.reason = ''

    @property
    def mode(self):
        if self.reason:
            return 'BLOCKED'
        if not self.obligations:
            return 'NORMAL'
        return ('RECOVERY' if any(x.mode == 'RECOVERY' for x in self.obligations.values())
                else 'REVALIDATE')

    def begin(self, source, identity, budget):
        if self.reason or source in self.obligations:
            return
        self.obligations[source] = Obligation(str(identity)[:256], budget)
        self.generation += 1

    def revalidate(self, source, identity=None):
        item = self.obligations.get(source)
        if self.reason or item is None:
            return
        identity = item.identity if identity is None else str(identity)[:256]
        if item.mode != 'REVALIDATE' or identity != item.identity:
            item.mode = 'REVALIDATE'
            item.identity = identity
            self.generation += 1

    def resolve(self, source):
        if not self.reason and self.obligations.pop(source, None) is not None:
            self.generation += 1

    def consume(self, source, batch):
        item = self.obligations.get(source)
        if item is None:
            return None
        if self.reason:
            return 0
        if item.last_batch != batch:
            item.last_batch = batch
            item.remaining -= 1
            if item.remaining <= 0:
                self.block(source + '_recovery_budget_exhausted')
        return item.remaining

    def block(self, reason):
        if not self.reason:
            self.reason = str(reason)[:256]
            self.generation += 1

    def snapshot(self):
        return {'mode': self.mode, 'generation': self.generation, 'reason': self.reason,
                'obligations': {k: {'identity': v.identity, 'remaining': v.remaining,
                                    'mode': v.mode} for k, v in self.obligations.items()}}


class RecoveryStateMixin:
    def _recovery_init(self):
        self._recovery = RecoveryCoordinator()

    @staticmethod
    def _recovery_batch(state):
        return (state.run_id, state.scope_id, state.inference_request_id, state.step)

    def _recovery_change(self, state, operation, *args, discard_reason='recovery_state_changed'):
        before = self._recovery.generation
        result = getattr(self._recovery, operation)(*args)
        if self._recovery.generation != before:
            if getattr(self, '_hs_ticket', None) is not None:
                self._hs_discard(discard_reason)
            self.tracer.emit('recovery_state_changed', scope_id=self.scope_id,
                             step=state.step, **self._recovery.snapshot())
        return result

    def _recovery_require_open(self):
        if self._recovery.mode == 'BLOCKED':
            from .runtime import RuntimeLimitExceeded
            raise RuntimeLimitExceeded('Recovery scope is BLOCKED: ' + self._recovery.reason)

    def _recovery_action_gate(self, state, call):
        """One live dispatch gate for new, reused and automatic tool actions."""
        if self._recovery.mode == 'BLOCKED':
            return {'ok': False, 'not_executed': True, 'completed': False,
                    'status': 'recovery_scope_blocked', 'reason': self._recovery.reason}
        gate=getattr(self,'_validation_final_recheck_gate',None)
        validation_gate=gate(state,call) if callable(gate) else None
        if validation_gate is not None:
            return validation_gate
        return self._progress_recovery_preflight(state, call)

    def _recovery_reject_batch(self, state, calls, node):
        for call in calls:
            node = self._guard_receipt(state, call, node,
                                      self._recovery_action_gate(state, call))
        self._recovery_require_open()

    def _recovery_observe_receipts(self, state, calls, results):
        # Resuming valid business work closes a report-mode violation only.
        # It cannot erase an outstanding failed-validation obligation.
        if any(business_evidence(c.name, r) for c, r in zip(calls, results)):
            self._recovery_change(state, 'resolve', 'report')
