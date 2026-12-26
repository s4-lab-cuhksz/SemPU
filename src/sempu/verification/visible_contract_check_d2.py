"""D2: bounded replacement of failed review workers, preserving D1 business isolation.

Reuses the D1 inventory, private-copy executor, evidence archive and clock.
This is a self-check controller, not a second Agent Runtime or a hidden oracle.
"""
from __future__ import annotations
import ast,copy,hashlib,json,tempfile,time,uuid
from concurrent.futures import ThreadPoolExecutor,as_completed
from pathlib import Path
import sempu.verification.visible_contract_check_d1 as d1
from sempu.verification.visible_contract_check_sdk import validate_contract,digest

VERSION='selfcheck-d2-8-soft-20-hard-local-replan-v3-budget600'
TARGET_CASES=8
MAX_CASES=20
MAX_GENERATIONS=2
MAX_REVIEW_SECONDS=600
PLAN_SCHEMA=copy.deepcopy(d1.PLAN_SCHEMA)
FIELDS=PLAN_SCHEMA['properties']['subtasks']['items']['properties']
FIELDS['task'].update(maxLength=512,description='Keep this brief within 150 characters; Runtime hard limit is 512.')
FIELDS['case_count'].update(minimum=8,maximum=20,description='Prefer 8 distinct executed tests per group. Plan at least 30 total, normally four groups of 8.')
PHASE_PROMPT=(
    '[RUNTIME_SELF_CHECK_D2] Business work is complete. Runtime owns isolated review workers. '
    'Ordinary handshake, prediction, C4, speculation and spawn remain disabled. '
    'Call finish_task to start review. Runtime replaces an abnormal review worker once, '
    f'carrying its complete source, errors and established coverage under the same {MAX_REVIEW_SECONDS}-second clock. '
    'A failed assertion is not automatically an implementation error. Read its visible-contract '
    'review and original evidence. Repair confirmed candidate errors in the relevant implementation; '
    'do not remove tests, weaken requirements or edit a saved suite to match candidate output. '
    'Call finish_task after a relevant correction. Identical state reuses failure evidence '
    'without consuming another review round. No hidden verifier or separate root test suite.')

def validate_plan(value,root):
    from sempu.verification.validation import Draft202012Validator
    Draft202012Validator(PLAN_SCHEMA).validate(value)
    # Preserve D1's path/type checks; its legacy per-group cap is not D2's cap.
    # Validate path evidence independently of the legacy count/length constraints.
    for index,group in enumerate(value['subtasks']):
        for field in ('target_paths','contract_paths'):
            for ordinal,path in enumerate(group[field]):
                try:
                    p=d1.relative(root,path)
                    valid=p.suffix=='.py' if field=='target_paths' else p.suffix.lower() in {'.md','.txt','.rst','.json','.yaml','.yml','.toml'}
                    if not valid:raise ValueError('Wrong review file role')
                except ValueError:
                    raise d1.PlanValidationError(f'$.subtasks[{index}].{field}[{ordinal}]',path,
                        'Existing Python target' if field=='target_paths' else 'Existing visible specification',sorted(d1.inventory(root)['specifications'])) from None
    ids=[g['id'] for g in value['subtasks']]
    if len(set(ids))!=len(ids):raise ValueError('Duplicate review branch id')
    if sum(g['case_count'] for g in value['subtasks'])<d1.MIN_CASES:
        raise ValueError('At least 30 actual cases in total: three groups of 8 are only 24; prefer four groups of 8.')
    return copy.deepcopy(value['subtasks'])

def methods(source):
    tree=ast.parse(source);result={}
    for c in tree.body:
        if isinstance(c,ast.ClassDef):
            for f in c.body:
                if isinstance(f,ast.FunctionDef) and f.name.startswith('test_'):result[c.name+'.'+f.name]=f
    return result

def method_hashes(source):
    return {k:ast.dump(v,include_attributes=False) for k,v in methods(source).items()}

def input_projection(node):
    """Conservative shape check for local tests; not a semantic proof of an oracle."""
    calls=[];assignments=[]
    for n in ast.walk(node):
        if isinstance(n,ast.Call):
            f=n.func
            if isinstance(f,ast.Attribute) and f.attr.startswith(('assert','skip','fail')):continue
            calls.append(ast.dump(n,include_attributes=False))
        if isinstance(n,(ast.Assign,ast.AnnAssign)):
            targets=n.targets if isinstance(n,ast.Assign) else [n.target]
            names={x.id for t in targets for x in ast.walk(t) if isinstance(x,ast.Name)}
            if not any('expect' in x.lower() for x in names):assignments.append(ast.dump(n,include_attributes=False))
    return calls,assignments

def failure_kind(result):
    if result.get('status')=='PASS_BOUNDED':return 'passed'
    if result.get('status') in {'CANDIDATE_MISMATCH','REFERENCE_REVIEW_REQUIRED'}:return 'reference_or_candidate_review'
    if result.get('actual_case_count',0)>0 and result.get('test_failures'):return 'test_or_candidate_execution_error'
    if result.get('status')=='TIMEOUT':return 'timeout'
    return 'test_construction_error'

def execute_review(workspace,source,deadline,required_ids=()):
    result=d1.execute_suite(workspace,source,deadline,required_ids,max_cases=MAX_CASES,bootstrap=True,duplicate_context=True)
    if result.get('skipped_cases',0):
        result.update(status='SCRIPT_ERROR',check_ok=False,error='D2 requires every retained test to execute; skipped tests cannot close coverage or failures.')
    return result

class SubmitD2(d1.SubmitSelfCheck):
    @property
    def terminal(self):return self.result is not None
    def __init__(self,owner,group,workspace,round_id,generation):
        super().__init__(owner,group,workspace,round_id)
        self.generation=generation
        self.required_ids=set(owner.suite_ids.get(group['id'],()))
    def schema(self):
        value=super().schema();p=value['function']['parameters']['properties']
        p['failure_reviews']={'type':'array','maxItems':20,'description':'For each prior failing test, cite an exact visible rule and classify test_error, candidate_error or unresolved. A citation alone never grants success.',
            'items':{'type':'object','additionalProperties':False,'required':['test_id','classification','contract_path','requirement_quote','reason'],
                'properties':{'test_id':{'type':'string'},'classification':{'enum':['test_error','candidate_error','unresolved']},
                    'contract_path':{'type':'string'},'requirement_quote':{'type':'string','minLength':8,'maxLength':300},'reason':{'type':'string','minLength':12,'maxLength':1600}}}}
        p['branch_replan']={'type':'string','maxLength':1200,'description':'On CASE_LIMIT_EXCEEDED, briefly explain how this branch is reduced to 8-20 distinct tests while retaining previously executed IDs; submit the complete revised source in the same call.'}
        value['function']['description']+=' Target 8 cases, at least the planned count, maximum 20. Call this tool directly without ordinary narration; complete code belongs only in source. Submit once; Runtime creates a fresh worker for a bounded retry.'
        return value
    def execute(self,arguments):
        owner=self.owner;key=self.group['id'];started=time.time()
        if owner.generations.get(key)!=self.generation or owner.candidate_version!=owner.snapshot():
            return {'ok':False,'status':'STALE_REVIEW_ATTEMPT','error':'Candidate or review generation changed; this result cannot commit.'}
        if self.terminal:return {'ok':False,'status':'TERMINAL_REVIEW_ATTEMPT'}
        source=arguments['source'];reviews=arguments.get('failure_reviews',[])
        prior=owner.branch_results.get(key)
        try:
            owner.validate_repair(self.group,source,reviews,prior)
            result=execute_review(self.workspace,source,owner.deadline(),self.required_ids)
            if result.get('actual_case_count',0)>0:self.required_ids.update(result.get('test_ids',[]))
            if result.get('status')=='PASS_BOUNDED' and result.get('actual_case_count',0)<max(TARGET_CASES,self.group['case_count']):
                result.update(status='INSUFFICIENT_CASES',check_ok=False,error=f'Execute at least {max(TARGET_CASES,self.group["case_count"])} distinct cases, at most 20.')
        except Exception as exc:
            result=dict(status='SCRIPT_ERROR',actual_case_count=0,check_ok=False,error=f'{type(exc).__name__}: {exc}')
        if owner.generations.get(key)!=self.generation or owner.candidate_version!=owner.snapshot():
            return {'ok':False,'status':'STALE_REVIEW_ATTEMPT','error':'Late review result rejected before evidence commit.'}
        result.update(branch_id=key,round=self.round_id,candidate_version=owner.candidate_version,
            suite_sha256=hashlib.sha256(source.encode()).hexdigest(),generation=self.generation,
            failure_kind=failure_kind(result),failure_reviews=reviews)
        if arguments.get('branch_replan'):result['branch_replan']=arguments['branch_replan']
        if reviews and result['status']!='PASS_BOUNDED':
            classifications={r['classification'] for r in reviews}
            if classifications=={'candidate_error'}:result['failure_kind']='confirmed_candidate_error'
        self.source=source;self.result=result;self.attempts=1
        history=owner.save_suite(self.group,source,self.required_ids,result);result['failure_history']=history
        if result.get('actual_case_count',0)>0:
            owner.accepted_suite_hashes[key]=result['suite_sha256']
        owner.branch_results[key]=result
        owner.update_failure_ledger(key,result)
        owner.event('selfcheck_d2_worker_result',branch_id=key,generation=self.generation,start=started,end=time.time(),result=result)
        return dict(ok=result['status']=='PASS_BOUNDED',status=result['status'],failure_kind=result['failure_kind'],
            actual_case_count=result.get('actual_case_count',0),error=result.get('error'),test_failures=result.get('test_failures',[]),
            error_details=result.get('error_details'),
            failure_history=history,next_action='This worker is sealed. Runtime owns the bounded replacement; do not resubmit or modify candidate code.')

class D2Completion(d1.D1Completion):
    def __init__(self,workspace,record,mode):
        if mode not in {'d2_serial','d2_parallel'}:raise ValueError('Unknown D2 mode')
        super().__init__(workspace,record,mode.replace('d2_','d1_'))
        self.mode=mode;self.base=self.workspace/'.semserve/visible_checks/d2'/self.session
        self.generations={};self.branch_results={};self.last_failure=None;self.last_state=None
        self.generation_counts={};self.accepted_suite_hashes={};self.failure_ledger={};self.count_replans={}
    def deadline(self):
        # D2 owns its budget; legacy serial/D1 clocks and retry counts are unchanged.
        if self.started is None:self.started=time.monotonic()
        return self.started+MAX_REVIEW_SECONDS
    def defer(self,status,error,details=None,blocked=False):
        result=super().defer(status,error,details,blocked)
        result['completion_instruction']=PHASE_PROMPT+'\nLatest '+status+': '+str(error)[-6000:]
        return result
    def review_state(self):
        # Unrelated output timestamps are not evidence that a failed test was fixed.
        paths=set()
        for group in self.plan or []:
            for target in group['target_paths']:
                # Include local helper/import producers as well as the named entry.
                for p in (self.workspace/target).parent.rglob('*.py'):
                    rel=p.relative_to(self.workspace)
                    if not any(x in rel.parts for x in ('.semserve','__pycache__','outputs','.git')):paths.add(p)
        files={p.relative_to(self.workspace).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in paths if p.is_file()}
        suites={g['id']:hashlib.sha256(self.suite_path(g).read_bytes()).hexdigest()
            for g in self.plan or [] if self.suite_path(g).is_file()}
        return digest(dict(targets=files,suites=suites))
    def validate_repair(self,group,source,reviews,prior):
        if not prior:return
        failures=list(self.failure_ledger.get(group['id'],{}).values()) or prior.get('test_failures',[])
        if not failures:return
        old=self.suite_path(group).read_text(encoding='utf8');oldmethods=methods(old);newmethods=methods(source)
        decisions={r['test_id']:r for r in reviews}
        for failure in failures:
            key=failure['test_id'];r=decisions.get(key)
            if not r:raise ValueError('Review original failure against the visible contract before changing it: '+key)
            if r['classification']=='unresolved':raise ValueError('Unresolved failure cannot be accepted: '+key)
            validate_contract(self.workspace,r['contract_path'],r['requirement_quote'])
            if len(r['reason'].strip())<12:raise ValueError('Explain the expected/actual discrepancy, not only a contract citation')
            if key not in oldmethods or key not in newmethods:raise ValueError('Retain the original failing test ID: '+key)
            oldbody=ast.dump(oldmethods[key],include_attributes=False);newbody=ast.dump(newmethods[key],include_attributes=False)
            if r['classification']=='candidate_error' and oldbody!=newbody:
                raise ValueError('Confirmed candidate failure must retain its original counterexample: '+key)
            if r['classification']=='test_error':
                if source==old:raise ValueError('Changing only a contract citation cannot close a failing test: '+key)
                if failure.get('kind')=='assertion_failure':
                    if oldbody==newbody:raise ValueError('Correct the actual failing assertion: '+key)
                    if input_projection(oldmethods[key])!=input_projection(newmethods[key]):
                        raise ValueError('Preserve original counterexample inputs/candidate calls when correcting an expectation: '+key)
    def update_failure_ledger(self,key,result):
        ledger=self.failure_ledger.setdefault(key,{})
        if result.get('status')=='PASS_BOUNDED':
            for identity in result.get('test_ids',[]):ledger.pop(identity,None)
        for failure in result.get('test_failures',[]):ledger[failure['test_id']]=copy.deepcopy(failure)
    def request_count_replan(self,key,result):
        if ((result or {}).get('error_details') or {}).get('code')!='CASE_LIMIT_EXCEEDED' or self.count_replans.get(key):return False
        self.count_replans[key]=1
        self.event('selfcheck_d2_branch_count_replan',branch_id=key,error_details=result['error_details'],
            retained_test_ids=sorted(self.suite_ids.get(key,())),remaining_seconds=max(0,self.deadline()-time.monotonic()),other_groups_unchanged=True)
        return True
    def _plan(self,runtime,packet):
        from sempu.types import RuntimeState,RoutingContext
        task=runtime._current_task_for_child()
        state=RuntimeState(task=task,messages=[{'role':'system','content':
            'Plan independent visible-contract self-check groups. Call plan_self_checks exactly once. '
            'Prefer four distinct groups of 8 cases (32 total); at least 3 groups and 30 total. '
            'For exactly three natural review areas use 10 cases each. Target 8 cases per group; '
            'Runtime tolerates up to 20. Do not invent redundant groups to meet a count. '
            'Keep each task brief <=150 characters (hard cap512). Cite existing visible contracts; '
            'cover boundaries, invalid input, invariants and small independent references, not candidate-derived expectations.'},
            {'role':'user','content':json.dumps(dict(original_task=task,visible=packet),ensure_ascii=False)}],
            scope_id=f'root/selfcheck/{self.session}/planner',parent_task_id=runtime.task_node_id,
            tool_repair_mode='d2_plan',requested_model=runtime.provider.model,reasoning_mode='off')
        provider=runtime.provider.fork(stream=False)
        schema={'type':'function','function':{'name':d1.PLAN_TOOL,'description':'Plan bounded independent review, no business DAG.', 'parameters':copy.deepcopy(PLAN_SCHEMA)}}
        if packet['specifications']:schema['function']['parameters']['properties']['subtasks']['items']['properties']['contract_paths']['items']['enum']=sorted(packet['specifications'])
        for _ in range(2):
            state.step+=1;started=time.time();turn=provider.complete(state,[schema],RoutingContext(requested_model=runtime.provider.model,reasoning_mode='off',tools_available=True))
            state.messages.append(turn.assistant_message)
            try:
                if len(turn.tool_calls)!=1 or turn.tool_calls[0].name!=d1.PLAN_TOOL:raise ValueError('Call plan_self_checks exactly once')
                result=validate_plan(turn.tool_calls[0].arguments,self.workspace)
                self.event('selfcheck_d2_plan_committed',start=started,end=time.time(),subtasks=result);return result
            except Exception as exc:
                error=getattr(exc,'details',dict(code='INVALID_REVIEW_PLAN',error=str(exc),json_path=str(getattr(exc,'json_path','$'))))
                self.event('selfcheck_d2_plan_rejected',start=started,end=time.time(),validation_error=error)
                for call in turn.tool_calls:state.messages.append(dict(role='tool',name=call.name,tool_call_id=call.id,content=json.dumps(dict(ok=False,error=error))))
                state.messages.append(dict(role='user',content='Correct only rejected fields, preserve valid coverage: '+json.dumps(error)))
        raise ValueError('D2 plan not admitted after two attempts')
    def _branch(self,runtime,group,snapshot,packet):
        from sempu.runtime import AgentRuntime
        from sempu.tools.registry import ToolRegistry
        from sempu.verification.selfcheck_deadline import deadline_scope
        key=group['id'];result=self.branch_results.get(key)
        local_count_replan=self.request_count_replan(key,result)
        while (self.generation_counts.get(key,0)<MAX_GENERATIONS or local_count_replan) and time.monotonic()<self.deadline():
            local_count_replan=False
            count=self.generation_counts.get(key,0)+1;self.generation_counts[key]=count
            generation=uuid.uuid4().hex;self.generations[key]=generation
            recovery=None
            if result:
                recovery=dict(last_result=result,required_test_ids=sorted(self.suite_ids.get(key,())),
                    previous_source=self.suite_path(group).read_text(encoding='utf8') if self.suite_path(group).exists() else '',
                    unresolved_failures=list(self.failure_ledger.get(key,{}).values()),
                    preserve_original_failures=True,new_budget=False)
            scope=f'root/selfcheck/{self.session}/{key}/generation-{count}'
            self.event('selfcheck_d2_branch_started',branch_id=key,scope=scope,generation=generation,attempt=count,replacement=bool(recovery),remaining_seconds=max(0,self.deadline()-time.monotonic()))
            try:
                with tempfile.TemporaryDirectory(prefix='semserve-d2-candidate-') as directory:
                    work=Path(directory)/'workspace';d1.snapshot_copy(snapshot,work)
                    tool=SubmitD2(self,group,work,self.rounds,generation)
                    child=AgentRuntime(provider=d1.ReviewProvider(runtime.provider.fork(stream=False),tool),tools=ToolRegistry([tool]),
                        system_prompt='You are an independent D2 review worker. Submit COMPLETE ordinary unittest source once. '
                        'Target 8 distinct tests, at least the planned count, hard maximum20. Runtime provides unittest, Path, '
                        'json, sys, tempfile and importlib; explicit imports are also valid. ROOT=Path(__file__).resolve().parents[2]. '
                        'Load each candidate path using a unique importlib module name; add its directory to sys.path for sibling imports. '
                        'Use tempfile for inputs/outputs and create required upstream fixtures from visible contracts in temp space. '
                        'Inspect documented function signatures and return wrappers. Expectations come only from visible rules, small independent references or invariants. '
                        'Do not call candidate output the oracle. No shell, search, spawn, finish_task or candidate edits. '
                        'For recovery preserve executed test IDs and original failure inputs. Supply failure_reviews for every prior failing test: '
                        'test_error requires an exact visible rule, explanation and corrected source; candidate_error retains the failing counterexample. '
                        'An assertion mismatch is not automatically candidate_error. A contract citation alone cannot close a failure. '
                        'If this branch exceeds 20 discovered tests, replan ONLY this branch toward 8 tests. '
                        'Keep all previously EXECUTED test IDs (these override the soft target8); unexecuted over-limit drafts are not frozen coverage. '
                        'Include branch_replan and the complete revised source in the same submit call; do not replan other groups. '
                        'No debug-only scripts. Emit NO ordinary narration or analysis: call submit_self_check directly. '
                        'Complete code goes only in source, and failure attribution goes in failure_reviews. '
                        'Runtime stops excessive ordinary content while preserving the full code-output budget.',
                        max_steps=3,tracer=runtime.tracer,dag=runtime.dag,max_parallelism=1,max_subtasks=1,allow_subtasks=False,
                        max_subtask_depth=1,depth=1,scope_id=scope,parent_node_id=runtime.task_node_id,parent_task_id=runtime.task_node_id,
                        plan_id='selfcheck-d2-'+self.session,validation_workspace=work,
                        initial_requested_model=runtime.provider.model,initial_reasoning_mode='off',output_guard=True)
                    objective=json.dumps(dict(group=group,original_task=runtime._current_task_for_child(),visible=packet,
                        candidate_version=self.candidate_version,recovery=recovery),ensure_ascii=False)
                    with deadline_scope(self.deadline()):child.run(objective)
                    result=tool.result or dict(status='INCOMPLETE',actual_case_count=0,error='Worker produced no executable test receipt')
            except Exception as exc:
                result=dict(status='INCOMPLETE',actual_case_count=0,error=f'{type(exc).__name__}: {exc}')
                if getattr(exc,'details',None):result['error_details']=exc.details
            result.update(branch_id=key,candidate_version=self.candidate_version)
            self.branch_results[key]=result
            if result['status']=='PASS_BOUNDED' or result.get('failure_kind')=='confirmed_candidate_error':break
            local_count_replan=self.request_count_replan(key,result)
        if result is None:result=dict(status='TIMEOUT',actual_case_count=0,error='Shared deadline expired before worker start',branch_id=key,candidate_version=self.candidate_version)
        return result
    def replay_group(self,group,snapshot):
        started=time.time()
        try:
            source=self.suite_path(group).read_text(encoding='utf8')
            accepted=self.accepted_suite_hashes.get(group['id'])
            if accepted and hashlib.sha256(source.encode()).hexdigest()!=accepted:
                raise ValueError('Saved tests changed outside a reviewed D2 submission; do not erase original failures.')
            with tempfile.TemporaryDirectory(prefix='semserve-d2-replay-') as directory:
                work=Path(directory)/'workspace';d1.snapshot_copy(snapshot,work)
                result=execute_review(work,source,self.deadline(),self.suite_ids.get(group['id'],()))
            if result.get('status')=='PASS_BOUNDED' and result.get('actual_case_count',0)<max(TARGET_CASES,group['case_count']):
                result.update(status='INSUFFICIENT_CASES',check_ok=False,error='Retain planned coverage')
        except Exception as exc:result=dict(status='SCRIPT_ERROR',actual_case_count=0,error=f'{type(exc).__name__}: {exc}')
        result.update(branch_id=group['id'],candidate_version=self.candidate_version,failure_kind=failure_kind(result))
        self.branch_results[group['id']]=result
        self.event('selfcheck_d2_replay_completed',start=started,end=time.time(),round=self.rounds,result=result)
        return result
    def check(self,runtime,context):
        if not self.preparation_announced:
            self.preparation_announced=True;self.base.mkdir(parents=True,exist_ok=True)
            self.event('selfcheck_d2_entered',min_branches=3,min_cases=30,target_cases=8,max_cases=20,review_seconds=MAX_REVIEW_SECONDS)
            return self.defer('D2_PREPARE_REQUIRED','Call finish_task to request the D2 plan and review; no root suite is needed.')
        self.candidate_version=self.snapshot();current=self.review_state()
        if self.receipt and self.receipt['workspace_version']==self.candidate_version and self.last_state==current:
            return dict(completion_ready=True,visible_contract_check=self.feedback(dict(self.receipt,reused=True)))
        if time.monotonic()>=self.deadline():return self.budget_exhausted()
        if self.last_failure and self.last_state==current:
            self.event('selfcheck_d2_no_progress_replay_suppressed',round=self.rounds,review_state=current)
            return self.defer('D2_REPAIR_REQUIRED','No relevant source/test change since the previous failure. Inspect original evidence, repair the responsible implementation; identical replay is suppressed.',self.last_failure)
        if self.rounds>=d1.MAX_ROUNDS:return self.defer('D2_REPAIR_ROUNDS_EXHAUSTED','Two actual review rounds exhausted; unresolved failures remain.',self.last_failure,blocked=True)
        from sempu.verification.selfcheck_deadline import deadline_scope
        started=time.time();packet=d1.inventory(self.workspace)
        try:
            with deadline_scope(self.deadline()):
                if self.plan is None:self.plan=self._plan(runtime,packet)
                self.rounds+=1
                with tempfile.TemporaryDirectory(prefix='semserve-d2-snapshot-') as directory:
                    snapshot=Path(directory)/'workspace';d1.snapshot_copy(self.workspace,snapshot)
                    workers=min(3,len(self.plan)) if self.mode=='d2_parallel' else 1
                    self.event('selfcheck_d2_fork',round=self.rounds,workers=workers,branches=len(self.plan),candidate_version=self.candidate_version)
                    with ThreadPoolExecutor(max_workers=workers,thread_name_prefix='selfcheck-d2') as pool:
                        futures=[pool.submit(self._branch,runtime,g,snapshot,packet) if self.rounds==1 else pool.submit(self.replay_group,g,snapshot) for g in self.plan]
                        results=[f.result() for f in as_completed(futures)]
            if self.snapshot()!=self.candidate_version:raise ValueError('Candidate changed during isolated review')
            total=sum(r.get('actual_case_count',0) for r in results)
            passed=len(results)>=3 and total>=30 and all(r['status']=='PASS_BOUNDED' and r['candidate_version']==self.candidate_version for r in results)
            details=dict(version=VERSION,mode=self.mode,round=self.rounds,start=started,end=time.time(),seconds=time.time()-started,
                workspace_version=self.candidate_version,branch_count=len(results),actual_case_count=total,
                passed_cases=sum(r.get('passed_cases',0) for r in results),failed_cases=sum(r.get('failed_cases',0) for r in results),
                branches=results,status='PASS_BOUNDED' if passed else 'D2_REVIEW_FAILED',check_ok=passed,reused=False)
            self.event('selfcheck_d2_join',**details);self.last_state=self.review_state()
            if passed:
                self.receipt=details;self.last_failure=None;self.record('visible_contract_checks.jsonl',details)
                return dict(completion_ready=True,visible_contract_check=self.feedback(details))
            self.receipt=None;self.last_failure=details
            return self.defer('D2_REVIEW_FAILED','Review failures retain full original evidence. Test errors require reviewed script correction; confirmed implementation errors require a relevant source repair before replay.',details,blocked=self.rounds>=d1.MAX_ROUNDS)
        except Exception as exc:
            return self.defer('D2_PLAN_OR_EXECUTION_ERROR',f'{type(exc).__name__}: {exc}',blocked=True)
