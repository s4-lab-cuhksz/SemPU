"""Workspace-grounded loop detection; shell responses are never memoized."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import threading
import time

CONTROL = frozenset({'report_frontier_state','spawn_subtasks','choose_execution_mode',
                     'choose_execution_mode_v2','deliver_files'})
IGNORED = frozenset({'.git','__pycache__','.venv','node_modules'})


class WorkspaceEpoch:
    """Share content changes across parent/children; hash only changed files."""
    def __init__(self, root):
        self.root=Path(root).resolve();self.lock=threading.RLock()
        self.cache={};self.fingerprint=None;self.epoch=0;self.seconds=0.;self.scans=0
        self.excluded_paths=set()

    def snapshot(self):
        started=time.perf_counter()
        with self.lock:
            seen={}
            try:
                for p in self.root.rglob('*'):
                    if p.resolve() in self.excluded_paths:continue
                    relative=p.relative_to(self.root)
                    if any(part in IGNORED for part in relative.parts):continue
                    try:
                        if p.is_symlink():
                            seen[relative.as_posix()]=('symlink',str(p.readlink()));continue
                        if not p.is_file():continue
                        st=p.stat();stamp=(st.st_size,st.st_mtime_ns,st.st_ctime_ns)
                        old=self.cache.get(relative.as_posix())
                        digest=old[1] if old and old[0]==stamp else hashlib.sha256(p.read_bytes()).hexdigest()
                        seen[relative.as_posix()]=(stamp,digest)
                    except (OSError,ValueError):
                        # Concurrent writers may remove/replace files. Mark the
                        # state uncertain: it must not justify blocking a call.
                        self.epoch+=1;self.seconds+=time.perf_counter()-started
                        return self.epoch,False
            except OSError:
                self.epoch+=1;self.seconds+=time.perf_counter()-started
                return self.epoch,False
            fingerprint=hashlib.sha256(json.dumps(sorted((k,v[1]) for k,v in seen.items())).encode()).hexdigest()
            if self.fingerprint is not None and fingerprint!=self.fingerprint:self.epoch+=1
            self.fingerprint=fingerprint;self.cache=seen;self.scans+=1
            self.seconds+=time.perf_counter()-started
            return self.epoch,True


class CrossOperationProgressMixin:
    def _guard_progress_init(self):
        self._cross_records={};self._cross_before={}
        with self.tools._condition:
            observer=getattr(self.tools,'_guard_workspace_epoch',None)
            if observer is None:
                root=next((getattr(t,'workspace').root for t in self.tools._tools.values()
                           if getattr(getattr(t,'workspace',None),'root',None) is not None),self.validation_workspace)
                observer=WorkspaceEpoch(root);self.tools._guard_workspace_epoch=observer
            trace_path=getattr(self.tracer,'path',None)
            if trace_path is not None:
                with observer.lock:observer.excluded_paths.add(Path(trace_path).resolve())
        self._cross_workspace=observer

    def _cross_preflight(self,call):
        epoch,certain=self._cross_workspace.snapshot();key=self._tool_operation_key(call)
        with self._tool_loop_lock:
            self._cross_before[key]=(epoch,certain)
            record=self._cross_records.get(key)
            tool=self.tools._tools.get(call.name)
            # Unknown/shell/mutating tools ALWAYS execute. Their side effects
            # cannot be inferred from a cached response or a command regex.
            if (call.name in CONTROL or not getattr(tool,'read_only',False)
                    or not certain or not record or record['epoch']!=epoch
                    or record['repeat_count']<2):return None
            record['repeat_count']+=1
            return self._cross_breaker(call,record)

    def _cross_breaker(self,call,record):
        result={'ok':False,'status':'duplicate_tool_circuit_breaker',
            'duplicate_tool_circuit_breaker':True,'completed':True,'rerun_required':False,
            'choose_new_action':record['repeat_count']<4,'terminate_scope':record['repeat_count']>=4,
            'repeat_count':record['repeat_count'],'workspace_epoch':record['epoch'],
            'progress_version':self._tool_progress_version,'result_digest':record['digest'],
            'operation_sha256':hashlib.sha256(self._tool_operation_key(call).encode()).hexdigest(),
            'error':'Same operation and result repeated across other operations without a workspace change. Stop re-inspecting; repair the implementation or explicitly fail the scope.'}
        self.tracer.emit('cross_operation_loop_detected',scope_id=self.scope_id,tool=call.name,
            repeat_count=record['repeat_count'],workspace_epoch=record['epoch'],
            executed_before_detection=call.name=='shell')
        return result

    def _cross_observe(self,call,result):
        if result.get('duplicate_write_suppressed'):
            # Preflight already supplied the authoritative live-file decision.
            # A suppressed operation is not evidence of business progress.
            self._cross_before.pop(self._tool_operation_key(call), None)
            return result
        epoch,certain=self._cross_workspace.snapshot();key=self._tool_operation_key(call)
        if call.name in CONTROL:
            self._tool_progress_version+=1
            return result
        with self._tool_loop_lock:
            before,before_certain=self._cross_before.pop(key,(epoch,False))
            old=self._cross_records.get(key)
            if not result.get('ok'):
                # A failed call may nevertheless have changed files.
                if before!=epoch:self._tool_progress_version+=1
                return result
            digest=self._tool_result_digest(result)
            unchanged=certain and before_certain and before==epoch
            repeated=unchanged and old and old['epoch']==epoch and old['digest']==digest
            n=old['repeat_count']+1 if repeated else 1
            record={'epoch':epoch,'digest':digest,'repeat_count':n}
            self._cross_records[key]=record
            if len(self._cross_records)>256:self._cross_records.pop(next(iter(self._cross_records)))
            if not repeated:self._tool_progress_version+=1
            if repeated and n>=3:
                result={**result,**self._cross_breaker(call,record)}
                result['actual_execution_result']={'ok':True,'result_digest':digest}
                return result
            if repeated:
                return {**result,'status':'duplicate_no_new_evidence',
                    'duplicate_no_new_evidence':True,'completed':True,'rerun_required':False,
                    'repeat_count':n,'workspace_epoch':epoch,'choose_new_action':True}
            return result
