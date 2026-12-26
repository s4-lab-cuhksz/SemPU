"""One OS-held HTTP slot per in-flight request, shared across this DSH-SP series."""
from collections import Counter
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import time
import uuid

from request_gate_008 import HttpRequestGate,RequestGateClosed,RequestSlot
from gateway import POLICY


class SlotPool:
    def __init__(self,root):
        root=Path(root)
        root.mkdir(mode=0o700,parents=True,exist_ok=True)
        self.mutex=root/'pool.lock'
        self.paths=[root/f'slot-{i}' for i in range(POLICY['globalHttp'])]

    @contextmanager
    def locked(self):
        with self.mutex.open('a+b') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            yield

    def inspect(self,owner=None):
        # The mutex covers ownership metadata. The individual slot lock lives until HTTP release
        # and is also released by the OS if its gateway process dies.
        counts=Counter()
        with self.locked():
            for p in self.paths:
                f=p.open('a+b',buffering=0)
                try:
                    try:
                        fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    except BlockingIOError:
                        f.seek(0)
                        counts[f.read().decode('ascii')]+=1
                        continue
                    if owner is not None:
                        f.truncate(0)
                        f.write(owner.encode('ascii'))
                        lease=f
                        f=None
                        return lease
                finally:
                    if f is not None:
                        f.close()
        return counts if owner is None else None


class SharedGate(HttpRequestGate):
    def __init__(self,server,pool):
        super().__init__(lock=server.budget.lock,permitted=server.request_permitted,event_sink=server.gate_event)
        self.pool=pool
        self.capacity=POLICY['globalHttp']
        self.per_trial_capacity=POLICY['perTrialHttp']
        if self.capacity!=self.per_trial_capacity:
            raise ValueError('Shared-pool policy requires equal global and per-trial limits')

    def snapshot(self):
        with self.condition:
            snap=super().snapshot()
            owners=self.pool.inspect()
            peak=sum(owners.values())
            self.peak=max(self.peak,peak)
            for trial,count in owners.items():
                self.per_trial_peak[trial]=max(self.per_trial_peak[trial],count)
            snap.update(inflight=peak,inflight_by_trial=dict(owners),peak=self.peak,
                        peak_by_trial=dict(self.per_trial_peak),fairness='gateway FIFO; shared host slot pool')
            return snap

    def acquire(self,trial_id):
        key=uuid.uuid4().hex
        start=time.monotonic()
        with self.condition:
            self.waiters.append(key)
            self.waiter_trials[key]=trial_id
            try:
                self.emit('http-slot-queued',wait_id=key,trial_id=trial_id)
                while not self.closed and self.permitted(trial_id):
                    if self.waiters[0]==key:
                        lease=self.pool.inspect(trial_id)
                        if lease is not None:
                            slot=RequestSlot(self,key,trial_id)
                            slot.lease=lease
                            self.holders[key]=(slot,time.monotonic())
                            self.waiters.popleft()
                            self.waiter_trials.pop(key)
                            self.emit('http-slot-acquired',slot_id=key,trial_id=trial_id,wait_sec=time.monotonic()-start)
                            self.condition.notify_all()
                            return slot
                    self.condition.wait(timeout=.05)
                raise RequestGateClosed('Admission closed while waiting; no upstream send')
            finally:
                if key in self.waiter_trials:
                    self.waiters.remove(key)
                    del self.waiter_trials[key]
                    self.emit('http-slot-cancelled',wait_id=key,trial_id=trial_id,wait_sec=time.monotonic()-start)
                    self.condition.notify_all()

    def release(self,slot):
        with self.condition:
            if not slot.released:
                slot.lease.close()
                super().release(slot)
