"""D1: model-planned, Runtime-executed independent review branches.

No business frontier, predictor, speculative generation, or hidden scorer enters
this module. Both D1 arms run the same protocol; only the worker count differs.
"""
from __future__ import annotations
import ast,copy,hashlib,json,os,re,shutil,signal,subprocess,sys,tempfile,threading,time,uuid
from concurrent.futures import ThreadPoolExecutor,as_completed
from pathlib import Path
from sempu.verification.visible_contract_check_live import VisibleContractCompletion,SDK,TIMEOUT_SECONDS
from sempu.verification.visible_contract_check_sdk import VERSION,digest

D1_VERSION='selfcheck-d1-30-v2-feedback-300s'
MIN_BRANCHES=3
MAX_BRANCHES=8
MIN_CASES=30
MAX_CASES_PER_BRANCH=12
MAX_ROUNDS=2
MAX_SUBMISSIONS=2
PLAN_TOOL='plan_self_checks'
SUBMIT_TOOL='submit_self_check'
PHASE_PROMPT=(
    '[RUNTIME_SELF_CHECK_D1] Business execution is complete. Runtime alone owns '
    'the bounded self-check plan, review workers and join. Ordinary spawn, '
    'frontier reports, Offers, prediction, C4 and speculation remain disabled. '
    'After D1_PREPARE_REQUIRED call finish_task again to start the Runtime review. '
    'After a review failure inspect its full evidence, distinguish bad test '
    'expectations from implementation errors, make a bounded local correction '
    'without deleting tests, and call finish_task to replay ALL groups. '
    'Do not create a separate root check.py or repeat the planning request.')

PLAN_SCHEMA={
    'type':'object','additionalProperties':False,'required':['subtasks'],
    'properties':{'subtasks':{'type':'array','minItems':MIN_BRANCHES,'maxItems':MAX_BRANCHES,
        'items':{'type':'object','additionalProperties':False,
            'required':['id','task','target_paths','contract_paths','case_count'],
            'properties':{
                'id':{'type':'string','pattern':'^[a-z][a-z0-9_-]{0,39}$'},
                'task':{'type':'string','minLength':1,'maxLength':150},
                'target_paths':{'type':'array','minItems':1,'maxItems':6,'items':{'type':'string'}},
                'contract_paths':{'type':'array','minItems':1,'maxItems':8,'description':'Existing visible specification documents, such as README.md or contract.json. Implementation .py files belong only in target_paths.', 'items':{'type':'string'}},
                'case_count':{'type':'integer','minimum':1,'maximum':MAX_CASES_PER_BRANCH}}}}}}

def relative(root,value):
    if not isinstance(value,str) or not value or '\\' in value:raise ValueError('Expected a workspace-relative path')
    p=Path(value)
    if p.is_absolute() or '..' in p.parts or '.semserve' in p.parts:raise ValueError('Unsafe review path: '+value)
    out=(root/p).resolve()
    if not out.is_relative_to(root.resolve()) or not out.is_file() or out.is_symlink():raise ValueError('Unobserved review file: '+value)
    return out

class PlanValidationError(ValueError):
    def __init__(self,path,value,expected,allowed=()):
        self.details=dict(code='INVALID_REVIEW_PLAN_REFERENCE',json_path=path,bad_value=value,
            expected=expected,allowed_spec_paths=list(allowed))
        super().__init__(json.dumps(self.details,ensure_ascii=False))

def validate_plan(value,root):
    from sempu.verification.validation import Draft202012Validator
    Draft202012Validator(PLAN_SCHEMA).validate(value)
    seen=set();total=0
    for index,item in enumerate(value['subtasks']):
        if item['id'] in seen:raise ValueError('Duplicate review branch id')
        seen.add(item['id']);total+=item['case_count']
        for field in ('target_paths','contract_paths'):
            for ordinal,path in enumerate(item[field]):
                pointer=f'$.subtasks[{index}].{field}[{ordinal}]'
                expected='Existing workspace-relative Python interface (.py)' if field=='target_paths' else 'Existing visible specification document (.md/.txt/.rst/.json/.yaml/.yml/.toml); .py is implementation, not specification'
                try:
                    file=relative(root,path)
                    valid=file.suffix=='.py' if field=='target_paths' else file.suffix.lower() in {'.md','.txt','.rst','.json','.yaml','.yml','.toml'}
                    if not valid:raise ValueError(expected)
                except ValueError:
                    raise PlanValidationError(pointer,path,expected,sorted(inventory(root)['specifications']) if field=='contract_paths' else ()) from None
    if total<MIN_CASES:raise ValueError('Plan at least 30 actually executed non-skipped cases')
    return copy.deepcopy(value['subtasks'])

def inventory(root):
    """Visible contracts, input files and signatures, without implementation bodies."""
    specs={};interfaces={};inputs={}
    for p in sorted(root.rglob('*')):
        if not p.is_file() or p.is_symlink():continue
        rel=p.relative_to(root)
        if any(s in rel.parts for s in ('.semserve','__pycache__','.git','outputs')):continue
        name=rel.as_posix()
        if p.name in {'README.md','SPEC.md','TASK.md','contract.json'}:
            specs[name]=p.read_text(encoding='utf8')
        elif p.suffix=='.json' and 'inputs' in rel.parts:inputs[name]=p.read_text(encoding='utf8')
        elif p.suffix=='.py' and not p.name.startswith(('check','test_')):
            try:
                tree=ast.parse(p.read_text(encoding='utf8'))
                defs=[dict(name=n.name,args=ast.unparse(n.args)) for n in tree.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))]
                imports=[ast.unparse(n) for n in tree.body if isinstance(n,(ast.Import,ast.ImportFrom))]
                if defs:interfaces[name]=dict(functions=defs,imports=imports)
            except (OSError,SyntaxError,UnicodeError):pass
    return dict(specifications=specs,interfaces=interfaces,visible_inputs=inputs)

def snapshot_copy(source,destination):
    shutil.copytree(source,destination,ignore=shutil.ignore_patterns('.semserve','__pycache__','*.pyc','.git'))

def execute_suite(workspace,source,deadline,required_ids=(),*,max_cases=None,bootstrap=False,duplicate_context=False):
    """Full structured worker result from a private candidate copy, never shell text."""
    tree=ast.parse(source)
    bodies=[]
    contexts={}
    if duplicate_context:
        for cls in (n for n in ast.walk(tree) if isinstance(n,ast.ClassDef)):
            fixtures=[n for n in cls.body if isinstance(n,(ast.Assign,ast.AnnAssign)) or isinstance(n,ast.FunctionDef) and not n.name.startswith('test_')]
            context=ast.dump(ast.Module(body=fixtures,type_ignores=[]),include_attributes=False)
            for method in cls.body:
                if isinstance(method,ast.FunctionDef):contexts[id(method)]=context
    for node in ast.walk(tree):
        if isinstance(node,ast.FunctionDef) and node.name.startswith('test_'):
            body=list(node.body)
            if body and isinstance(body[0],ast.Expr) and isinstance(body[0].value,ast.Constant) and isinstance(body[0].value.value,str):body=body[1:]
            bodies.append(contexts.get(id(node),'')+ast.dump(ast.Module(body=body,type_ignores=[]),include_attributes=False))
    if len(bodies)!=len(set(bodies)):raise ValueError('Duplicate test bodies do not count as distinct self-check cases')
    if len(source)>32768:raise ValueError('Self-check source must be at most 32768 characters')
    remaining=deadline-time.monotonic()
    if remaining<=0:return dict(status='TIMEOUT',error='Shared self-check deadline expired',actual_case_count=0)
    with tempfile.TemporaryDirectory(prefix='semserve-d1-worker-') as directory:
        directory=Path(directory);plan=directory/'plan.json';result_path=directory/'result.json'
        check=workspace/'.semserve/visible_checks/check.py';check.parent.mkdir(parents=True,exist_ok=True);check.write_text(source,encoding='utf8')
        worker_plan=dict(workspace=str(workspace),script=source,regressions=[],pending={},reviewed={},
            required_test_ids=list(required_ids),result_path=str(result_path))
        if max_cases is not None:
            worker_plan.update(max_cases=max_cases,d2_bootstrap=bootstrap)
        plan.write_text(json.dumps(worker_plan,ensure_ascii=False),encoding='utf8')
        command=[sys.executable,'-B',str(SDK),'--worker',str(plan)]
        integrity=VisibleContractCompletion(workspace,lambda *args:None)
        version=integrity.snapshot();started=time.time()
        proc=subprocess.Popen(command,cwd=workspace,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
            start_new_session=os.name!='nt')
        try:stdout,stderr=proc.communicate(timeout=min(TIMEOUT_SECONDS,remaining))
        except subprocess.TimeoutExpired:
            if os.name!='nt':os.killpg(proc.pid,signal.SIGKILL)
            else:proc.kill()
            stdout,stderr=proc.communicate()
            return dict(status='TIMEOUT',actual_case_count=0,error='Self-check worker exceeded its bounded deadline',seconds=time.time()-started)
        if not result_path.exists():return dict(status='SCRIPT_ERROR',actual_case_count=0,error='Missing structured test result',output=(stdout+stderr).decode('utf8',errors='replace')[-8000:])
        result=json.loads(result_path.read_text(encoding='utf8'))
        if integrity.snapshot()!=version:
            result.update(status='SCRIPT_ERROR',check_ok=False,error='Self-check modified candidate/source/input/output files; use temporary fixtures',failure_stage='candidate_mutation')
        if result.get('schema_version')!=VERSION:raise ValueError('Invalid structured test result schema')
        if proc.returncode not in (0,1) or (result.get('status')=='PASS_BOUNDED' and proc.returncode!=0):
            result.update(status='SCRIPT_ERROR',error='Test worker exit code contradicts its result')
        result.update(returncode=proc.returncode,seconds=time.time()-started,result_transport='runtime_result_file')
        return result

class SubmitSelfCheck:
    name=SUBMIT_TOOL
    parallel_safe=False
    read_only=False
    def __init__(self,owner,group,workspace,round_id):
        self.owner=owner;self.group=group;self.workspace=workspace;self.round_id=round_id
        self.attempts=0;self.result=None;self.required_ids=set();self.source=''
    @property
    def terminal(self):return bool(self.result and (self.result.get('status')=='PASS_BOUNDED' or self.attempts>=MAX_SUBMISSIONS))
    def schema(self):
        return {'type':'function','function':{'name':self.name,'description':'Submit ordinary unittest source. Runtime executes it in an isolated interpreter and returns complete errors; this is not a model-authored verdict.',
            'parameters':{'type':'object','additionalProperties':False,'required':['source'],
                'properties':{'source':{'type':'string','minLength':1,'maxLength':32768}}}}}
    def execute(self,arguments):
        if self.terminal:return {'ok':False,'error':'Review branch already has a terminal receipt; do not resubmit'}
        self.attempts+=1;self.source=arguments['source'];started=time.time()
        try:
            result=execute_suite(self.workspace,self.source,self.owner.deadline(),self.required_ids)
            # A rejected, never-executed proposal is not established coverage.
            # Otherwise an over-limit 16-test proposal would make the <=12
            # execution limit impossible to satisfy on every subsequent retry.
            if result.get('actual_case_count',0)>0:self.required_ids.update(result.get('test_ids',[]))
            count=result.get('actual_case_count',0)
            if result.get('status')=='PASS_BOUNDED' and count<self.group['case_count']:
                result.update(status='INSUFFICIENT_CASES',check_ok=False,error=f"Actually executed {count}; branch requires {self.group['case_count']} non-skipped unittest methods")
        except Exception as exc:result=dict(status='SCRIPT_ERROR',actual_case_count=0,error=f'{type(exc).__name__}: {exc}')
        self.result={**result,'branch_id':self.group['id'],'round':self.round_id,
            'candidate_version':self.owner.candidate_version,'suite_sha256':hashlib.sha256(self.source.encode()).hexdigest()}
        history=self.owner.save_suite(self.group,self.source,self.required_ids,self.result)
        self.result['failure_history']=history
        self.owner.event('selfcheck_d1_worker_result',branch_id=self.group['id'],round=self.round_id,
            start=started,end=time.time(),attempt=self.attempts,result=self.result)
        return {'ok':self.result['status']=='PASS_BOUNDED','status':self.result['status'],
            'actual_case_count':self.result.get('actual_case_count',0),'passed_cases':self.result.get('passed_cases',0),
            'error':self.result.get('error'),'test_output':self.result.get('test_output','')[-12000:],
            'test_failures':self.result.get('test_failures',[]),
            'failure_history':history,
            'next_action':'Preserve existing test IDs; correct fixtures/expectations inside those same tests. Fix loader/script errors or an independently justified expectation, then submit once more. Do not alter candidate code.'}

class ReviewProvider:
    """Reuse the actual provider; terminal handoff needs no extra paid model turn."""
    def __init__(self,provider,tool):self.provider=provider;self.tool=tool
    def complete(self,state,tools,routing_context):
        from sempu.types import ModelTurn
        if self.tool.terminal:
            text='Runtime has recorded the terminal self-check receipt.'
            return ModelTurn({'role':'assistant','content':text},text,[],{}, {'d1_runtime_terminal_handoff':True})
        return self.provider.complete(state,tools,routing_context)
    def fork(self,**kw):return ReviewProvider(self.provider.fork(**kw),self.tool)

class D1Completion(VisibleContractCompletion):
    def __init__(self,workspace,record,mode):
        super().__init__(workspace,record)
        if mode not in {'d1_serial','d1_parallel'}:raise ValueError('Unknown D1 mode')
        self.mode=mode;self.plan=None;self.rounds=0;self.session=uuid.uuid4().hex[:12]
        self.candidate_version=None;self.suite_ids={};self.submission_history={};self._record_lock=threading.RLock()
        self.base=self.workspace/'.semserve/visible_checks/d1'/self.session
    def event(self,name,**fields):
        value=dict(event=name,time=time.time(),mode=self.mode);value.update(fields)
        with self._record_lock:self.record('selfcheck_d1_events.jsonl',value)
    def suite_path(self,group):return self.base/(group['id']+'.py')
    def save_suite(self,group,source,ids,receipt=None):
        with self._record_lock:
            self.base.mkdir(parents=True,exist_ok=True)
            self.suite_ids.setdefault(group['id'],set()).update(ids)
            if receipt is None:
                self.suite_path(group).write_text(source,encoding='utf8');return {}
            entries=self.submission_history.setdefault(group['id'],[])
            archive=self.base/'history'/group['id'];archive.mkdir(parents=True,exist_ok=True)
            stem=f'{len(entries)+1:02}-{hashlib.sha256(source.encode()).hexdigest()[:12]}'
            source_path=archive/(stem+'.py');evidence_path=archive/(stem+'.json')
            source_path.write_text(source,encoding='utf8')
            evidence_path.write_text(json.dumps(receipt,ensure_ascii=False,indent=2),encoding='utf8')
            runnable=bool(receipt.get('actual_case_count',0)>0 and receipt.get('test_ids') and receipt.get('failure_stage')!='candidate_mutation')
            entry=dict(status=receipt['status'],error=str(receipt.get('error') or '')[-1800:],
                test_failures=[dict(test_id=f.get('test_id'),kind=f.get('kind'),traceback=str(f.get('traceback',''))[-1800:]) for f in receipt.get('test_failures',[])[:2]],
                source_path=str(source_path.relative_to(self.workspace)),evidence_path=str(evidence_path.relative_to(self.workspace)),runnable=runnable)
            entries.append(entry)
            if runnable or not any(x['runnable'] for x in entries):self.suite_path(group).write_text(source,encoding='utf8')
            first=next((x for x in entries if x['status']!='PASS_BOUNDED'),None)
            executed=next((x for x in reversed(entries) if x['runnable']),None)
            return dict(first_failure=first,latest_submission=entry,last_executed_suite=executed,
                repair_suite_path=str(self.suite_path(group).relative_to(self.workspace)),repair_suite_exists=self.suite_path(group).exists())
    def feedback(self,evidence):
        result=super().feedback(evidence)
        if 'branch_count' in evidence:result['branch_count']=evidence['branch_count']
        result['branch_failures']=[dict(branch_id=x['branch_id'],status=x['status'],
            error=str(x.get('error') or '')[-1800:],failure_history=x.get('failure_history',{}))
            for x in evidence.get('branches',[]) if x['status']!='PASS_BOUNDED']
        return result
    def defer(self,status,error,details=None,blocked=False):
        result=super().defer(status,error,details,blocked)
        result['completion_instruction']=PHASE_PROMPT+'\nLatest '+status+': '+str(error)[-6000:]
        return result
    def _plan(self,runtime,packet):
        from sempu.types import RuntimeState,RoutingContext
        original_task=runtime._current_task_for_child()
        state=RuntimeState(task=original_task,messages=[{'role':'system','content':
            'Plan independent visible-contract self-check work. Return exactly one plan_self_checks tool call. '
            'Reuse subtasks/id/task fields. Propose 3 to 8 distinct review groups with at least 30 total cases; '
            'prefer 3 groups of 10 to 12 cases. Assign concrete existing target_paths and contract_paths. '
            'Cover different high-risk rules, boundaries, tie breaks, invalid/empty inputs and small independent references. '
            'Do not derive expected answers by calling the candidate itself. No hidden verifiers, historical answers or implementation bodies are supplied.'},
            {'role':'user','content':json.dumps(dict(original_task=original_task,visible=packet),ensure_ascii=False)}],
            scope_id=f'root/selfcheck/{self.session}/planner',parent_task_id=runtime.task_node_id,
            tool_repair_mode='d1_plan',requested_model=runtime.provider.model,reasoning_mode='off')
        provider=runtime.provider.fork(stream=False)
        schema={'type':'function','function':{'name':PLAN_TOOL,'description':'Commit a bounded independent review plan; no business dependency DAG is provided.', 'parameters':PLAN_SCHEMA}}
        schema=copy.deepcopy(schema)
        allowed=sorted(packet['specifications'])
        if allowed:schema['function']['parameters']['properties']['subtasks']['items']['properties']['contract_paths']['items']['enum']=allowed
        for attempt in range(2):
            state.step+=1;started=time.time()
            turn=provider.complete(state,[schema],RoutingContext(requested_model=runtime.provider.model,reasoning_mode='off',tools_available=True))
            state.messages.append(turn.assistant_message)
            try:
                if len(turn.tool_calls)!=1 or turn.tool_calls[0].name!=PLAN_TOOL:raise ValueError('Call plan_self_checks exactly once')
                plan=validate_plan(turn.tool_calls[0].arguments,self.workspace)
                self.event('selfcheck_d1_plan_committed',start=started,end=time.time(),subtasks=plan)
                return plan
            except Exception as exc:
                details=getattr(exc,'details',dict(code='INVALID_REVIEW_PLAN',error=str(exc),json_path=str(getattr(exc,'json_path','$'))))
                self.event('selfcheck_d1_plan_rejected',start=started,end=time.time(),error=str(exc),validation_error=details)
                for call in turn.tool_calls:state.messages.append({'role':'tool','name':call.name,'tool_call_id':call.id,'content':json.dumps({'ok':False,'error':details})})
                state.messages.append({'role':'user','content':'Correct the specific rejected field below; keep valid plan entries and preserve all existing coverage. Use an observed specification path from the tool schema. '+json.dumps(details,ensure_ascii=False)})
        raise ValueError('D1 planning did not satisfy branch/case admission')
    def _branch(self,runtime,group,snapshot,packet):
        from sempu.runtime import AgentRuntime
        from sempu.tools.registry import ToolRegistry
        from sempu.verification.selfcheck_deadline import deadline_scope
        started=time.time();scope=f'root/selfcheck/{self.session}/{group["id"]}'
        self.event('selfcheck_d1_branch_started',scope=scope,branch_id=group['id'],round=self.rounds,start=started)
        try:
            with tempfile.TemporaryDirectory(prefix='semserve-d1-candidate-') as directory:
                work=Path(directory)/'workspace';snapshot_copy(snapshot,work)
                tool=SubmitSelfCheck(self,group,work,self.rounds)
                provider=ReviewProvider(runtime.provider.fork(stream=False),tool)
                tools=ToolRegistry([tool])
                child=AgentRuntime(provider=provider,tools=tools,system_prompt=
                    'You are an independent self-check child agent. Produce ordinary standard-library unittest, '
                    'then call submit_self_check with the complete source. Runtime executes it for you. '
                    'Expected answers must come from visible specifications, independent small references or invariants; '
                    'never copy candidate output as an expected answer. Do not edit candidate code or call finish_task. '
                    'Only the provided tool is authorized; no shell, spawn, report, installation or filesystem search. '
                    'Use ROOT = Path(__file__).resolve().parents[2]. Import candidate modules with a unique '
                    'importlib module name per path, and put the module directory on sys.path for sibling imports; '
                    'avoid shared names such as transform or model in sys.modules. Use tempfile for test inputs. '
                    'Create the requested number of distinct test_* methods, not subTest loops, skips, '
                    'expectedFailures, repeated identical assertions or printed verdicts. Retain existing tests on retry. '
                    'Keep narration <=256 characters; code belongs only in submit_self_check.source.',
                    max_steps=4,tracer=runtime.tracer,dag=runtime.dag,max_parallelism=1,max_subtasks=1,
                    allow_subtasks=False,max_subtask_depth=1,depth=1,scope_id=scope,
                    parent_node_id=runtime.task_node_id,parent_task_id=runtime.task_node_id,plan_id='selfcheck-'+self.session,
                    validation_workspace=work,
                    initial_requested_model=runtime.provider.model,initial_reasoning_mode='off',output_guard=True)
                objective=json.dumps(dict(group=group,original_task=runtime._current_task_for_child(),visible=packet),ensure_ascii=False)
                with runtime._children_lock:runtime._active_children.add(child)
                try:
                    with deadline_scope(self.deadline()):child.run(objective)
                finally:
                    with runtime._children_lock:runtime._active_children.discard(child)
                result=tool.result or dict(status='INCOMPLETE',actual_case_count=0,error='Child ended without Runtime test execution')
        except Exception as exc:result=dict(status='INCOMPLETE',actual_case_count=0,error=f'{type(exc).__name__}: {exc}')
        result={**result,'branch_id':group['id'],'start':started,'end':time.time()}
        self.event('selfcheck_d1_branch_completed',scope=scope,**{**result,'round':self.rounds})
        return result
    def _replay(self,group,snapshot):
        started=time.time()
        try:
            source=self.suite_path(group).read_text(encoding='utf8')
            with tempfile.TemporaryDirectory(prefix='semserve-d1-replay-') as d:
                work=Path(d)/'workspace';snapshot_copy(snapshot,work)
                result=execute_suite(work,source,self.deadline(),self.suite_ids.get(group['id'],()))
            if result.get('status')=='PASS_BOUNDED' and result.get('actual_case_count',0)<group['case_count']:
                result.update(status='INSUFFICIENT_CASES',error='Replayed suite lost planned coverage')
        except Exception as exc:result=dict(status='SCRIPT_ERROR',actual_case_count=0,error=f'{type(exc).__name__}: {exc}')
        entries=self.submission_history.get(group['id'],[])
        history=dict(first_failure=next((x for x in entries if x['status']!='PASS_BOUNDED'),None),
            latest_submission=entries[-1] if entries else None,
            repair_suite_path=str(self.suite_path(group).relative_to(self.workspace)))
        result={**result,'branch_id':group['id'],'candidate_version':self.candidate_version,'start':started,'end':time.time(),'failure_history':history}
        self.event('selfcheck_d1_replay_completed',round=self.rounds,**result)
        return result
    def check(self,runtime,context):
        if not self.preparation_announced:
            self.preparation_announced=True
            self.base.mkdir(parents=True,exist_ok=True)
            self.event('selfcheck_d1_entered',min_branches=MIN_BRANCHES,min_cases=MIN_CASES)
            return self.defer('D1_PREPARE_REQUIRED','Call finish_task again. Runtime will request the review plan and create the check agents; do not prepare a separate root suite.')
        self.candidate_version=self.snapshot()
        scripts={g['id']:hashlib.sha256(self.suite_path(g).read_bytes()).hexdigest() for g in self.plan or [] if self.suite_path(g).exists()}
        if self.receipt and self.receipt['workspace_version']==self.candidate_version and self.receipt['suite_hashes']==scripts:
            return {'completion_ready':True,'visible_contract_check':self.feedback({**self.receipt,'reused':True})}
        if time.monotonic()>=self.deadline():return self.budget_exhausted()
        if self.rounds>=MAX_ROUNDS:return self.defer('D1_BUDGET_EXHAUSTED','The bounded D1 repair/replay round is exhausted.',blocked=True)
        self.rounds+=1;started=time.time();packet=inventory(self.workspace)
        from sempu.verification.selfcheck_deadline import deadline_scope
        try:
            with deadline_scope(self.deadline()):
                if self.plan is None:self.plan=self._plan(runtime,packet)
                save=dict(version=D1_VERSION,mode=self.mode,subtasks=self.plan,min_cases=MIN_CASES)
                (self.base/'plan.json').write_text(json.dumps(save,ensure_ascii=False,indent=2),encoding='utf8')
                with tempfile.TemporaryDirectory(prefix='semserve-d1-snapshot-') as d:
                    snapshot=Path(d)/'workspace';snapshot_copy(self.workspace,snapshot)
                    workers=min(3,len(self.plan)) if self.mode=='d1_parallel' else 1
                    self.event('selfcheck_d1_fork',round=self.rounds,workers=workers,branches=len(self.plan),candidate_version=self.candidate_version)
                    with ThreadPoolExecutor(max_workers=workers,thread_name_prefix='selfcheck-d1') as pool:
                        futures=[pool.submit(self._branch,runtime,g,snapshot,packet) if self.rounds==1 else pool.submit(self._replay,g,snapshot) for g in self.plan]
                        results=[f.result() for f in as_completed(futures)]
            if self.snapshot()!=self.candidate_version:raise ValueError('Canonical candidate changed during isolated self-checks')
            total=sum(r.get('actual_case_count',0) for r in results)
            passed=len(results)>=MIN_BRANCHES and total>=MIN_CASES and all(r.get('status')=='PASS_BOUNDED' and r.get('candidate_version',self.candidate_version)==self.candidate_version for r in results)
            details=dict(version=D1_VERSION,mode=self.mode,round=self.rounds,start=started,end=time.time(),seconds=time.time()-started,
                workspace_version=self.candidate_version,branch_count=len(results),actual_case_count=total,
                passed_cases=sum(r.get('passed_cases',0) for r in results),failed_cases=sum(r.get('failed_cases',0) for r in results),
                test_framework='d1_unittest_groups',branches=results,status='PASS_BOUNDED' if passed else 'D1_REVIEW_FAILED',
                suite_hashes={g['id']:hashlib.sha256(self.suite_path(g).read_bytes()).hexdigest() for g in self.plan if self.suite_path(g).exists()},
                suite_paths={g['id']:str(self.suite_path(g).relative_to(self.workspace)) for g in self.plan},
                check_ok=passed,reused=False)
            self.event('selfcheck_d1_join',**details)
            if passed:
                self.receipt=details;self.record('visible_contract_checks.jsonl',details)
                return {'completion_ready':True,'visible_contract_check':self.feedback(details)}
            failures=[dict(branch=r['branch_id'],status=r['status'],error=r.get('error'),test_failures=r.get('test_failures',[])) for r in results if r['status']!='PASS_BOUNDED']
            error='Review failures: '+json.dumps(failures,ensure_ascii=False)+'. Test suite paths: '+json.dumps(details['suite_paths'],ensure_ascii=False)+'. Inspect the visible contract before fixing an expectation or candidate. Retain all tests; finish_task replays every group.'
            return self.defer('D1_REVIEW_FAILED',error,details,blocked=self.rounds>=MAX_ROUNDS)
        except Exception as exc:
            return self.defer('D1_INFRA_OR_PLAN_ERROR',f'{type(exc).__name__}: {exc}',blocked=True)
