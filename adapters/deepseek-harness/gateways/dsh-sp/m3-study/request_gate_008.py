"""FIFO global HTTP slots. No credentials, network calls or budget reservation."""
import collections
import threading
import time
import uuid

class RequestGateClosed(RuntimeError):pass

class RequestSlot:
    def __init__(self,gate,slot_id,trial_id):
        self.gate=gate;self.slot_id=slot_id;self.trial_id=trial_id;self.request_id=None;self.released=False
    def release(self):self.gate.release(self)
    def __enter__(self):return self
    def __exit__(self,*args):self.release()

class HttpRequestGate:
    def __init__(self,capacity=4,lock=None,permitted=lambda trial:True,event_sink=lambda row:None):
        if type(capacity) is not int or capacity!=4:raise ValueError('Reviewed global HTTP capacity must be exactly4')
        self.capacity=capacity;self.condition=threading.Condition(lock or threading.RLock())
        self.permitted=permitted;self.event_sink=event_sink;self.waiters=collections.deque();self.holders={}
        self.closed=False;self.peak=0
        self.waiter_trials={};self.per_trial_capacity=2;self.per_trial_peak=collections.Counter()
    def snapshot(self):
        with self.condition:
            counts=collections.Counter(s.trial_id for s,_ in self.holders.values())
            return dict(capacity=self.capacity,per_trial_capacity=self.per_trial_capacity,inflight=len(self.holders),inflight_by_trial=dict(counts),peak_by_trial=dict(self.per_trial_peak),queued=len(self.waiters),peak=self.peak,closed=self.closed,fairness='oldest eligible waiter; skip owners already holding two slots')
    def emit(self,kind,**data):
        # Called under the SAME lock as admission/reservation; event order is observable.
        self.event_sink(dict(type=kind,gate_schema='http-inflight-gate/1',**self.snapshot(),**data))
    def acquire(self,trial_id):
        wait_id=uuid.uuid4().hex;queued_at=time.monotonic();admitted=False
        with self.condition:
            self.waiters.append(wait_id)
            self.waiter_trials[wait_id]=trial_id
            try:
                self.emit('http-slot-queued',wait_id=wait_id,trial_id=trial_id)
                while True:
                    if self.closed or not self.permitted(trial_id):raise RequestGateClosed('Request stopped while waiting; no reservation or upstream send')
                    counts=collections.Counter(s.trial_id for s,_ in self.holders.values())
                    eligible=next((w for w in self.waiters if counts[self.waiter_trials[w]]<self.per_trial_capacity and self.permitted(self.waiter_trials[w])),None)
                    if eligible==wait_id and len(self.holders)<self.capacity:
                        self.waiters.remove(wait_id);self.waiter_trials.pop(wait_id);slot=RequestSlot(self,wait_id,trial_id)
                        self.holders[wait_id]=(slot,time.monotonic());self.peak=max(self.peak,len(self.holders));admitted=True
                        self.per_trial_peak[trial_id]=max(self.per_trial_peak[trial_id],counts[trial_id]+1)
                        self.emit('http-slot-acquired',slot_id=wait_id,trial_id=trial_id,wait_sec=time.monotonic()-queued_at)
                        self.condition.notify_all();return slot
                    # STOP can be external filesystem state; never block indefinitely on notify.
                    self.condition.wait(timeout=.1)
            finally:
                if not admitted:
                    try:self.waiters.remove(wait_id)
                    except ValueError:pass
                    self.waiter_trials.pop(wait_id,None)
                    self.emit('http-slot-cancelled',wait_id=wait_id,trial_id=trial_id,wait_sec=time.monotonic()-queued_at)
                    self.condition.notify_all()
    def release(self,slot):
        with self.condition:
            if slot.released:return
            slot.released=True
            held=self.holders.pop(slot.slot_id,None)
            if held is None:raise RuntimeError('Unknown HTTP slot')
            try:self.emit('http-slot-released',slot_id=slot.slot_id,request_id=slot.request_id,trial_id=slot.trial_id,held_sec=time.monotonic()-held[1])
            finally:self.condition.notify_all()
    def close(self):
        with self.condition:self.closed=True;self.condition.notify_all()
    def notify(self):
        with self.condition:self.condition.notify_all()
