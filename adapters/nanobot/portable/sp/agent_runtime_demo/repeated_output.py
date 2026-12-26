"""Hard-stop five identical business outputs without verified state progress.

Only guard fingerprints are normalized; raw history, tool receipts and model
inputs are unchanged. Control-only handshakes neither count nor reset a run.
"""
import copy
import hashlib
import json
import re

VERSION='five-identical-business-turns-v1'
LIMIT=5
CONTROL=frozenset({'report_frontier_state','choose_execution_mode',
                   'choose_execution_mode_v2','spawn_subtasks'})
BUILTIN=frozenset({'shell','read_file','list_files','search_text','write_file',
                  'write_file_chunk','deliver_files','deliver_frontier_report'})
ELAPSED=re.compile(r'(?m)^[ \t]*elapsed[ \t]+[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?[ \t]*\r?$')


def fingerprint(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,
        separators=(',',':'),default=str).encode('utf-8')).hexdigest()


def semantic_receipt(tool,result):
    # Rejected/cached actions cannot manufacture a new execution fact.
    if any(result.get(k) for k in ('not_executed','duplicate_in_same_turn',
            'duplicate_no_new_evidence','duplicate_write_suppressed','_semserve_reused')):
        return None
    actual=result.get('actual_execution_result')
    if result.get('duplicate_tool_circuit_breaker') and not actual:
        return None
    clean=copy.deepcopy(result)
    if actual:
        clean['ok']=actual.get('ok',clean.get('ok'))
        clean.pop('error',None)  # Wrapper's loop warning, not a tool diagnostic.
        clean.pop('status',None)
    for key in ('runtime_fact','progress_version','workspace_epoch','result_digest',
                'operation_sha256','repeat_count','choose_new_action','terminate_scope',
                'actual_execution_result','duplicate_tool_circuit_breaker',
                '_semserve_operation_key'):
        clean.pop(key,None)
    if tool in BUILTIN:
        for key in ('seconds','elapsed_seconds'):
            clean.pop(key,None)
    if tool=='shell':
        for key in ('output','stdout','stderr'):
            if isinstance(clean.get(key),str):
                clean[key]=ELAPSED.sub('elapsed <runtime_timing>',clean[key])
    return clean


class RepeatedOutputGuardMixin:
    def _repeated_output_guard_init(self):
        self._repeated_output_count=0
        self._repeated_output_signature=None
        self._repeated_state_signature=None
        self._repeated_output_evidence=set()

    def _repeated_output_reset(self):
        self._repeated_output_count=0
        self._repeated_output_signature=None
        self._repeated_state_signature=None

    def _repeated_output_after_batch(self,state,calls,results):
        if not self.output_guard_enabled or not calls:
            return False
        if all(c.name in CONTROL for c in calls):
            # Real child joins can bring new evidence without changing a file.
            if any(c.name in {'spawn_subtasks','choose_execution_mode_v2'}
                   and (r.get('subtasks') or r.get('execution_mode')=='parallel_v2')
                   for c,r in zip(calls,results)):
                self._repeated_output_reset()
            return False
        _,certain=self._cross_workspace.snapshot()
        if not certain:
            self._repeated_output_reset()
            return False
        workspace=self._cross_workspace.fingerprint
        for call,result in zip(calls,results):
            if call.name in CONTROL:continue
            receipt=semantic_receipt(call.name,result)
            if receipt is not None:
                self._repeated_output_evidence.add(fingerprint([call.name,receipt]))
        # Ignore transport call IDs and narration. Names, exact arguments,
        # batch order and code content remain part of the business output.
        output=fingerprint([{'tool':c.name,'arguments':c.arguments} for c in calls])
        observed=fingerprint([workspace,sorted(self._repeated_output_evidence)])
        same=(output==self._repeated_output_signature and observed==self._repeated_state_signature)
        self._repeated_output_count=self._repeated_output_count+1 if same else 1
        self._repeated_output_signature=output
        self._repeated_state_signature=observed
        self.tracer.emit('repeated_business_output_observed',scope_id=self.scope_id,
            step=state.step,consecutive_count=self._repeated_output_count,
            output_sha256=output,state_sha256=observed,limit=LIMIT)
        if self._repeated_output_count>=LIMIT:
            self.tracer.emit('repeated_business_output_terminated',scope_id=self.scope_id,
                step=state.step,consecutive_count=self._repeated_output_count,
                output_sha256=output,state_sha256=observed,
                reason='five_identical_business_outputs_without_verified_progress')
            return True
        return False
