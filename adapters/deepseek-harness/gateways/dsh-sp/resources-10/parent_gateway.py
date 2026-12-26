"""Versioned DSH-SP business gateway. All actor roles use the same host slot pool."""
import importlib.util
from pathlib import Path

from gateway import Ledger

HERE=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location('frozen_r7_meter',HERE.parent/'m5r7-control/parent_gateway.py')
old=importlib.util.module_from_spec(spec)
spec.loader.exec_module(old)
from shared_slots import SharedGate,SlotPool

base=old.r4.meter.base
assert base.Ledger is Ledger
HOST_POOL=Path.home()/'.local/state/dsh-sp/resources-10/http-slots'


class Budget(base.ParentBudget):
    def snapshot(self):
        row=super().snapshot()
        row.update(budget_usd=None,per_trial_admission_ceiling_usd=None)
        return row


class Handler(old.r4.Handler):
    def answer(self,code,value):
        if isinstance(value,dict) and value.get('schema')=='dsh-sp-capacity/1':
            if value['availableUsd']!='Infinity':
                raise ValueError('Unexpected finite budget for this policy')
            value={**value,'availableUsd':None}
        return super().answer(code,value)


class ParentGateway(old.ParentGateway):
    def gate_event(self,row):
        # The frozen HTTP forwarder stamped a literal 4 onto dispatch events.
        if row.get('type')=='http-request-dispatch':
            row={**row,'capacity':self.request_gate.capacity,'per_trial_capacity':self.request_gate.per_trial_capacity}
        return super().gate_event(row)

    def __init__(self,*args,test_pool=None,test_upstream=None,**kwargs):
        if test_pool is not None and test_upstream is None:
            raise ValueError('A private test pool requires a loopback provider')
        super().__init__(*args,test_upstream=test_upstream,**kwargs)
        self.request_gate=SharedGate(self,SlotPool(test_pool or HOST_POOL))
        self.RequestHandlerClass=Handler


base.ParentBudget=Budget
base.ParentGateway=ParentGateway
if __name__=='__main__':
    base.main()
