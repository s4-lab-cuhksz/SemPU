import collections,threading,time,uuid
from decimal import Decimal
from study_gateway import Budget,GatewayServer,Handler

class MatrixBudget(Budget):
    def __init__(self,root,trials):
        self.allowed={t['trial_id']:t for t in trials}
        self.tokens=collections.Counter();self.request_counts=collections.Counter();self.blocked_reasons={}
        self.costs=collections.defaultdict(Decimal);self.owners={};self.bounds={}
        assert not (root/'gateway-ledger.json').exists(),'Never reset a ledger'
        super().__init__(root,limit='36')
        self.changed=threading.Condition(self.lock)
    def snapshot(self):
        row=super().snapshot()
        row.update(cost_is_invoice=False,per_trial_estimated_usd={k:float(v) for k,v in self.costs.items()},
            requests_by_trial=dict(self.request_counts),blocked_trial_reasons=dict(self.blocked_reasons),
            observed_tokens_by_trial=dict(self.tokens),per_trial_admission_ceiling_usd=3,max_requests_per_trial=None,
            reservation_basis='all-miss input upper estimate 2*wire_bytes+8192, capped at platform input maximum; full max output; exact returned usage settlement')
        return row
    def block(self,trial,reason):
        with self.lock:
            self.blocked_trials.add(trial);self.blocked_reasons[trial]=reason
            self.receipt(dict(type='cell-admission-closed',trial_id=trial,reason=reason,other_cells_continue=not self.stopped));self.persist()
    def reserve(self,trial,payload_bytes=None,output_limit=32768):
        with self.lock:
            if trial not in self.allowed:raise RuntimeError('Unregistered trial')
            if payload_bytes is None:raise RuntimeError('Missing request bound')
            bound=(Decimal(min(1000000,2*payload_bytes+8192))*Decimal('1.32')+Decimal(output_limit)*Decimal('3.96'))/Decimal(1000000)
            while True:
                if self.stopped or trial in self.blocked_trials or (self.root/'STOP').exists():raise RuntimeError('Closed admission')
                held=sum((v for k,v in self.pending.items() if self.owners.get(k)==trial),Decimal(0))
                if self.costs[trial]+held+bound<=Decimal(3):break
                if held==0:
                    self.block(trial,'uniform-cost-admission-cap');raise RuntimeError('Cost admission cap')
                self.changed.wait(timeout=5)
            if self.settled+sum(self.pending.values(),Decimal(0))+bound>self.limit:
                self.stop('batch-estimated-cost-admission-cap');raise RuntimeError('Batch cap')
            ticket=uuid.uuid4().hex;self.pending[ticket]=bound;self.owners[ticket]=trial
            self.bounds[ticket]=dict(input_token_bound=min(1000000,2*payload_bytes+8192),output_token_bound=output_limit)
            self.sent_count+=1;self.request_counts[trial]+=1
            self.receipt(dict(type='reserved',request_id=ticket,trial_id=trial,reserved_peak_usd=float(bound),**self.bounds[ticket]));self.persist()
            return ticket
    def settle(self,ticket,trial,usage,metadata):
        with self.lock:
            if ticket not in self.pending:
                self.receipt(dict(type='duplicate-settlement-ignored',request_id=ticket,trial_id=trial))
                return
            before=self.complete_count
            if usage['input_tokens']>self.bounds[ticket]['input_token_bound']:
                self.unknown(ticket,trial,'input-reservation-bound-breach');return
            if usage['output_tokens']>self.bounds[ticket]['output_token_bound']:
                self.unknown(ticket,trial,'output-reservation-bound-breach');return
            super().settle(ticket,trial,usage,metadata)
            if self.complete_count>before:
                cache=usage.get('billing_cache_tokens',0) or 0
                self.costs[trial]+=(Decimal(usage['input_tokens']-cache)*Decimal('1.32')+Decimal(cache)*Decimal('.044')+Decimal(usage['output_tokens'])*Decimal('3.96'))/Decimal(1000000)
                self.tokens[trial]+=usage['input_tokens']+usage['output_tokens'];self.persist()
            self.changed.notify_all()
    def unknown(self,ticket,trial,reason):
        with self.lock:
            if ticket not in self.pending or ticket in self.unknown_tickets:return
            self.unknown_tickets.add(ticket);self.quarantined_tickets.add(ticket);self.unknown_count+=1
            self.blocked_trials.add(trial);self.blocked_reasons[trial]='unknown-usage:'+reason
            # No retry. Shared provider/authentication failures halt all new sends.
            if True:  # Every real unknown closes new batch admission; original exposure retained.
                self.stopped=True;self.stop_reason=reason
            self.receipt(dict(type='unknown',request_id=ticket,trial_id=trial,reason=reason,reservation_retained=True));self.persist()
            if hasattr(self,'changed'):self.changed.notify_all()

class MatrixHandler(Handler):
    def answer(self,code,value):
        token=self.headers.get('x-api-key','') or self.headers.get('Authorization','').removeprefix('Bearer ')
        trial=token.removeprefix(self.server.master+':')
        if code in (429,503) and self.server.budget.blocked_reasons.get(trial) in {'uniform-cost-admission-cap','uniform-request-cap'}:
            code=400;value={'error':{'type':'invalid_request_error','message':'Local shared trial budget exhausted; not sent to provider.'}}
        return super().answer(code,value)

class MatrixGateway(GatewayServer):
    def __init__(self,*a,**kw):
        super().__init__(*a,**kw);self.RequestHandlerClass=MatrixHandler
    def request_permitted(self,trial):
        guard=getattr(self,'scope_guard',None)
        return (guard is None or guard()) and super().request_permitted(trial) and trial not in self.budget.blocked_trials
    def inflight_for(self,trial):
        with self.budget.lock:return sum(slot.trial_id==trial for slot,_ in self.request_gate.holders.values())
