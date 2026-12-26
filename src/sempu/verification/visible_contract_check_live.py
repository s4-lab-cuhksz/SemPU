"""Bounded visible review: independent execution, frozen cases, versioned receipt."""
from __future__ import annotations
import ast, hashlib, json, os, shlex, tempfile, time
from pathlib import Path
from sempu.verification.visible_contract_check_sdk import PREFIX, VERSION, digest, relative_file, selfcheck_feedback
SCRIPT='.semserve/visible_checks/check.py'
MAX_EXECUTIONS=2
MAX_PREPARATION_DEFERRALS=3
MAX_INFRA_ERRORS=3
MAX_TOTAL_RUNS=6
MAX_REVIEW_SECONDS=300
TIMEOUT_SECONDS=20
SDK=Path(__file__).with_name('visible_contract_check_sdk.py').resolve()

LEGACY_INSTRUCTION='''Public check.py passed. Prepare .semserve/visible_checks/check.py from
visible README/contracts, then call finish_task. Runtime supplies this API:
semserve_check is injected ONLY while finish_task executes this check script.
It is not an installed disk package. Do not search the filesystem for the SDK,
install it, or test importing it in an ordinary shell. Write the script directly
using the API below, then call finish_task; do not execute the script separately.
from semserve_check import check_equal, check_raises, finish, oracle_error, resolve_failure
# Signatures (all functions are provided by Runtime):
# check_equal(target_path, function, args, expected, *, contract_path,
#     requirement_quote, method='independent_oracle', kwargs=None, select=None, seed=None)
# check_raises(target_path, function, args, expected, *,
#     contract_path, requirement_quote, method='negative_case', kwargs=None, seed=None)
# For check_raises, expected is an exception name string such as "ValueError".
# resolve_failure(case_id, kind, *, contract_path, requirement_quote, reason)
# oracle_error(reason); finish()
check_equal("relative/candidate.py", "function", [arg1, arg2], expected,
    contract_path="README.md", requirement_quote="exact visible requirement",
    method="independent_oracle")
# Optional kwargs={...}, select=["result", "field"], seed=1234.
# select extracts dictionary keys/list indices from the actual return value.
# check_raises(path, function, args, "ValueError", contract_path=..., requirement_quote=...)
finish()
These are API examples, not task answers. Inspect real callables and contracts.
Choose high-risk semantics not established by public checks. Independently derive
expected values with a small reference/invariant, and include relevant boundaries.
Methods: independent_oracle, invariant, boundary_case, negative_case. Cite an exact
8-300 character requirement from an existing visible specification document per case,
including SPEC.md, README.md, or contract.json. The quote must occur in that same file.
At most 12 distinct deterministic cases per execution including frozen regressions.
Use standard library only. Do not manually import candidate modules: Runtime calls
each target in a fresh interpreter with its directory on the import path.
Do not print verdict JSON or run this script separately: Runtime records actual
comparisons. Distinguish faulty scripts/references from faulty implementation;
inspect the visible rule and expected/actual before changing business code.
oracle_error(reason) reports an unresolved reference problem; it cannot grant
success or erase frozen failures. New mismatches require explicit reference review:
resolve_failure("pending case_id", "probe_error", contract_path="README.md",
    requirement_quote="exact visible rule", reason="why that test/input/expected was invalid")
# For a genuine candidate bug use kind="candidate_error", repair business code,
# then submit the reviewed case; Runtime freezes it and automatically replays it.
Resolve ALL pending cases. For probe_error execute a corrected case for the same
target. Keep observations immutable; never change correct code just to satisfy an
invalid test. Reference review is model-proposed, not a formal correctness proof.
Script/oracle recovery has its own three-error budget; at most two business
mismatch repair rounds, six executions total, and 300 seconds of review time.
Each execution is limited to 20 seconds. Existing task/token budgets remain.
Successful evidence is reusable only for unchanged candidate/spec/test versions.
Feedback includes case summaries and a full evidence_path; read that visible file
when detailed inputs/reference/actual results are needed. Do not infer missing facts.
Never access hidden verifiers, reference answers, historical outputs or task DAGs.
Use temporary fixtures under this check directory or tempfile; do not mutate
candidate source, supplied inputs/contracts, or existing outputs during a check.'''

INSTRUCTION='''Public check.py passed; bounded independent self-check is still pending.
Use ordinary Python standard-library unittest in .semserve/visible_checks/check.py.
Define unittest.TestCase test_* methods with actual assertions and include:
if __name__ == "__main__": unittest.main()
Run python3 -m unittest discover -s .semserve/visible_checks -p check.py -v
with shell to inspect real failures,
then call finish_task. Runtime independently reruns the tests before completion.
No custom SDK, JSON verdict, citation field, install, or filesystem search is needed.
Derive small independent expectations/invariants from the original task and visible
specifications (including SPEC.md); cover high-risk boundaries missed by public tests.
Inspect traceback, test input, expected/actual, and visible rules before deciding
whether the implementation or the test expectation is wrong. Do not change correct
code merely to satisfy an invalid expectation. Keep existing discovered tests.
Only actually executed non-skipped unittest cases count; printed PASS is not evidence.
Run at most 12 cases per execution, six Runtime executions, two business mismatch
repair rounds, three script-error retries, 20 seconds per execution, and 300 seconds
total. Existing model/task budgets remain. Use temporary fixtures; do not mutate
candidate files, supplied inputs/contracts, or existing outputs while tests run.
Full failures are stored at evidence_path; read it when the receipt is abbreviated.
Hidden verifiers, reference answers, historical outputs and task DAGs are forbidden.
Legacy compatibility: semserve_check is injected ONLY by finish_task, not an installed disk package.
For an existing SDK script retain its pending/frozen case review and API signatures:
check_equal(target_path, function, args, expected, *, contract_path, requirement_quote,
    method='independent_oracle', kwargs=None, select=None, seed=None)
check_raises(target_path, function, args, expected, *, contract_path, requirement_quote,
    method='negative_case', kwargs=None, seed=None)
For legacy checks cite an exact 8-300 character quote from the same visible document.
Do not install or search for semserve_check. Do not switch away from unresolved legacy cases.
Bounded self-check success is not a proof that hidden verification will pass.'''


def serial_check_instruction():
    command = f'timeout --signal=TERM --kill-after=1s {TIMEOUT_SECONDS}s python3 -B {shlex.quote(str(SDK))} --unittest'
    return INSTRUCTION.replace(
        'python3 -m unittest discover -s .semserve/visible_checks -p check.py -v', command
    ).replace(
        'No custom SDK, JSON verdict, citation field, install, or filesystem search is needed.',
        '''Use call_candidate("component/transform.py", "transform", args=[payloads, contract])
inside unittest to invoke a business function by its workspace-relative file path.
Use the injected call_candidate and CandidateCallError names directly, with no
import, workspace-root argument, or SDK source inspection. It takes JSON arguments and returns
a JSON value for your unittest assertions. Use it for component calls so same-named
modules and sibling imports are loaded in a fresh Python process for each call.
For an expected exception, use assertRaises(CandidateCallError) and assert the
exception's details["failure_phase"] is "candidate_exception" and its
details["error_type"] matches the visible rule. Loading and argument errors are
test setup failures.

Self-check Knowledge V5. Start from the public README, component contracts, and
checks. Select explicit requirements that the public checks do not establish.
Prioritize wrong final artifacts, incorrect consumer behavior, and invalid
inputs accepted at an API boundary. Write the expected result before invoking
the candidate. Use a minimal valid seed and change one condition at a time.

For API input checks, select rules supported by the visible contract, then
use the injected check_api_boundary directly inside a unittest method:
    check_api_boundary("component/api_module.py", rule="nonfinite_unknown_field",
        contract_path=visible_document, requirement_quote=exact_public_quote,
        args=finite_args)
Use an exact 8-300 character public requirement quote and explicit finite
arguments from the visible interface. Pass args=[payload, contract] for a direct
object (path=[0]) and args=[payloads, contract] for a batch (path=[0, index]).
Runtime assumes no
contract filename or metadata keys. Runtime
constructs the finite control and the negative variants from the same seed,
calls transform directly, and asserts candidate ValueError. The helper raises
on failure, so do not catch its exceptions or import it.

At module scope define API_BOUNDARY_REQUIREMENTS as a list, reviewing every
documented transform API in the visible source, including untested components:
    API_BOUNDARY_REQUIREMENTS = [{"target_path": "component/api_module.py",
      "function": "transform", "rules": {
        "nonfinite_unknown_field": {"applicable": True,
          "contract_path": visible_document, "requirement_quote": exact_public_quote},
        "invalid_payload_type": {"applicable": False,
          "contract_path": visible_document, "requirement_quote": exact_public_quote,
          "reason": "Explain why the cited public rule leaves this input unspecified."}}}]
Choose applicability from the actual public specification, never from hidden
verifier cases. Review BOTH rules per API. If unsupported, explicitly set
applicable=False with a reason and exact visible citation; this is a model
classification, not verified test coverage. Do not infer requirements from a
filename or field name. Runtime reports unreviewed APIs and missing applicable
probes. Keep previously applicable rules and existing tests after a failure.
Group component/rule probes with subTest to stay within the case budget.

Rules for visible contracts that require ValueError:
- nonfinite_unknown_field: unknown object fields also reject non-finite values.
  Runtime inserts the extension, handles name/result wrappers, and checks
  NaN and both infinities. Use this rule on every transform covered by the
  explicit README rule. Runtime blocks completion if any target lacks coverage.
- invalid_payload_type: replace an object/array payload with invalid scalars.
- missing_required_field: remove a documented mandatory field.
- invalid_field_type: use a field's documented type via expected_type
  ("object", "array", "string", "integer", "number", or "boolean").
- bool_as_number: exercise both booleans where a numeric field excludes them.
The last three rules take a field path like [0, "count"] for a direct object
or [0, index, "count"] for a batch. The first two use a top-level payload path.
Use self.subTest per component or rule to collect failures across targets.

For each component whose public API requires object/array payloads and
ValueError on bad types, use invalid_payload_type on transform even if the
file loader already has a negative test. Group these probes with subtests.
For a value of the right type with an invalid range, reference, or
cross-field relation, copy a valid fixture, change only that value, and use
ordinary unittest with call_candidate. Check the declared candidate exception.

Choose one or two high-risk behavior checks in the remaining budget. A small
different valid input can distinguish behavior that the public fixture cannot:
- Output contract: assert the raw container type, required fields, ordering,
  and declared representation before any normalization in the test. If the
  result is intended for a consumer, use a safe, tiny in-memory consumer check.
- State change and composition: contrast success and failure, or two inputs
  that differ in one upstream fact. Check that replaced or deleted state is
  absent, unaffected state remains, and the downstream output reflects the
  change. Check direct and persisted behavior if both are promised.
- Valid rare paths: distinguish empty, infeasible, blocked, and successful
  outcomes using the documented shape, status, and preserved data. Treat a
  probe setup error separately from an expected candidate exception.
- Determinism and global decisions: when the spec requires optimality and
  tie-breaking, compare complete selections and order on a small case using
  a hand-derived expectation or independent enumeration.

Name or comment each test with the public rule it exercises. Assert something
that a plausible wrong implementation would fail. Derive expected values
from the public requirements, a hand calculation, or an independent consumer.
Leave unspecified representations open and report the ambiguity if it matters.
Repair confirmed candidate failures and rerun the same checks, retaining
existing coverage. No install or search for SDK code is needed.''')


class VisibleContractCompletion:
    def __init__(self,workspace,record,*,isolated_candidate_calls=False):
        self.workspace=Path(workspace).resolve();self.record=record
        self.isolated_candidate_calls=isolated_candidate_calls
        self.instruction=serial_check_instruction() if isolated_candidate_calls else INSTRUCTION
        self.executions=self.preparation_deferrals=self.infra_errors=self.mismatch_rounds=0
        self.started=None;self.regressions={};self.pending={};self.reviewed={};self.reference_reviews=0;self.receipt=None
        self.preparation_announced=False
        self.standard_test_ids=set()
        self.api_requirements=[]
    def deadline(self):
        if self.started is None:self.started=time.monotonic()
        return self.started+MAX_REVIEW_SECONDS
    def budget_exhausted(self):
        return self.defer('BUDGET_EXHAUSTED','Self-check total/time budget exhausted; public pass remains separate.',blocked=True)
    def path(self,relative):return relative_file(self.workspace,relative)
    def snapshot(self):
        values={}
        for p in sorted(self.workspace.rglob('*')):
            rel=p.relative_to(self.workspace)
            if '__pycache__' in rel.parts or p.suffix=='.pyc' or rel.parts[:2]==('.semserve','visible_checks'):continue
            if p.is_file():
                if p.is_symlink():raise ValueError('Visible check cannot attest a symlinked workspace file')
                values[rel.as_posix()]=hashlib.sha256(p.read_bytes()).hexdigest()
        return digest(values)
    def versions(self,script):
        specs={p.relative_to(self.workspace).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
            for p in self.workspace.rglob('*') if p.is_file()
            and p.suffix.lower() in ('.md','.txt','.rst','.json','.yaml','.yml','.toml')
            and '.semserve' not in p.relative_to(self.workspace).parts}
        return dict(workspace_version=self.snapshot(),script_sha256=hashlib.sha256(script.encode()).hexdigest(),
            spec_sha256=digest(specs),runner_sha256=hashlib.sha256(SDK.read_bytes()).hexdigest())
    def feedback(self,evidence):
        # Keep immutable full evidence in result logs and a readable workspace mirror.
        # Only this bounded receipt enters parent history / cumulative C4 state.
        raw=json.dumps(evidence,ensure_ascii=False,sort_keys=True)
        relative='.semserve/visible_checks/evidence-'+hashlib.sha256(raw.encode()).hexdigest()[:16]+'.json'
        path=self.workspace/relative;path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(json.dumps(evidence,ensure_ascii=False,indent=2),encoding='utf8')
        keep=('version','status','executions','preparation_deferrals','infra_errors','mismatch_rounds',
              'frozen_regressions','workspace_version','script_sha256','spec_sha256','runner_sha256',
              'actual_case_count','passed_cases','failed_cases','returncode','process_ok','seconds','reused','pending_reference_reviews',
              'check_ok','failure_stage','test_framework','test_ids','skipped_cases')
        compact={k:evidence[k] for k in keep if k in evidence}
        feedback=evidence.get('selfcheck_feedback') or selfcheck_feedback(evidence)
        if feedback:compact['selfcheck_feedback']=feedback
        compact['evidence_path']=relative
        compact['pending_cases']=[{'case_id':identity,'target':case['target_path']} for identity,case in self.pending.items()]
        if evidence.get('error'):compact['error']=str(evidence['error'])[-1800:]
        if evidence.get('error_details'):compact['error_details']=evidence['error_details']
        if evidence.get('test_failures'):
            compact['test_failures']=[]
            for failure in evidence['test_failures'][:2]:
                preview={**failure,'traceback':failure['traceback'][-1800:]}
                if 'candidate_call' in failure:
                    preview['candidate_call']={k:(v[-1000:] if isinstance(v,str) else v)
                        for k,v in failure['candidate_call'].items() if k not in ('traceback','candidate_output')}
                compact['test_failures'].append(preview)
        if evidence.get('test_output'):compact['test_output']=evidence['test_output'][-2400:]
        if evidence.get('nonfinite_probes'):
            probes=evidence['nonfinite_probes']
            compact['nonfinite_probe_count']=len(probes)
            compact['nonfinite_probe_failures']=[p for p in probes if
                (p['outcome'],p.get('error_type'))!=('candidate_exception','ValueError')][:4]
        if evidence.get('nonfinite_coverage'):
            compact['nonfinite_coverage']=evidence['nonfinite_coverage']
        if evidence.get('api_boundary_coverage'):
            compact['api_boundary_coverage']={key:evidence['api_boundary_coverage'][key]
                for key in ('inventoried_targets','required','verified','missing','unreviewed','not_applicable')}
            reviews=evidence['api_boundary_coverage'].get('review_errors') or []
            if reviews:compact['api_boundary_coverage']['review_errors']=reviews[:4]
        if evidence.get('api_boundary_checks'):
            boundaries=evidence['api_boundary_checks']
            compact['api_boundary_check_count']=len(boundaries)
            compact['api_boundary_failures']=[{
                'target_path':row['target_path'],'rule':row['rule'],'status':row['status'],
                'error':str(row.get('error',''))[-300:],
                'variants':[v for v in row['outcomes'] if not v['passed']]
            } for row in boundaries if row['status']!='passed'][:4]
        rows=evidence.get('cases',[])
        compact['cases']=[{'case_id':r['case_id'],'target':r['case']['target_path'],
            'passed':r['passed'],'regression':r['regression']} for r in rows]
        preview=lambda value:json.dumps(value,ensure_ascii=False)[:600]
        compact['counterexamples']=[{'case_id':r['case_id'],'input_preview':preview(r['case']['args']),
            'expected_preview':preview(r['case']['expected']),
            'actual_preview':preview({k:v for k,v in r['actual'].items() if k not in ('traceback','candidate_output')}),
            'full_evidence_required_for_truncated_values':True} for r in rows if not r['passed']][:2]
        return compact
    def defer(self,status,error,details=None,blocked=False):
        evidence={'version':VERSION,**(details or {}),'status':status,'executions':self.executions,
            'preparation_deferrals':self.preparation_deferrals,'infra_errors':self.infra_errors,
            'mismatch_rounds':self.mismatch_rounds,'frozen_regressions':len(self.regressions),'error':error}
        evidence['pending_reference_reviews']=len(self.pending)
        evidence['pending_cases']=self.pending
        feedback=evidence.get('selfcheck_feedback') or selfcheck_feedback(evidence)
        if feedback:evidence['selfcheck_feedback']=feedback
        self.record('visible_contract_checks.jsonl',evidence)
        current_issue = ('\nUse visible_contract_check.selfcheck_feedback.next_action '
                         'with the matching structured details in this receipt.') if feedback else ''
        return {'completion_ready':False,'completion_blocked':blocked,'visible_contract_check':self.feedback(evidence),
            'completion_instruction':self.instruction+'\nLatest '+status+': '+error[-1800:]+current_issue}
    def check(self,runtime,context):
        if self.executions>=MAX_TOTAL_RUNS or time.monotonic()>=self.deadline():
            return self.budget_exhausted()
        initial_preparation=not self.preparation_announced
        self.preparation_announced=True
        try:
            text=self.path(SCRIPT).read_text(encoding='utf8');ast.parse(text);version=self.versions(text)
        except (ValueError,OSError,SyntaxError) as exc:
            if initial_preparation and not (self.workspace/SCRIPT).exists():
                return self.defer('PREPARE_REQUIRED','Create '+SCRIPT+' using standard unittest, run it with shell, then call finish_task. This is normal preparation, not a failed check.')
            self.preparation_deferrals+=1
            return self.defer('SCRIPT_ERROR',str(exc),blocked=self.preparation_deferrals>=MAX_PREPARATION_DEFERRALS)
        if self.receipt and all(self.receipt[k]==v for k,v in version.items()):
            evidence={**self.receipt,'reused':True};self.record('visible_contract_checks.jsonl',evidence)
            return {'completion_ready':True,'visible_contract_check':self.feedback(evidence)}
        self.receipt=None;self.executions+=1;started=time.time()
        with tempfile.TemporaryDirectory(prefix='semserve-visible-review-') as d:
            plan=Path(d)/'plan.json';result_path=Path(d)/'result.json'
            plan.write_text(json.dumps({'workspace':str(self.workspace),'script':text,
                'regressions':list(self.regressions.values()),'pending':self.pending,'reviewed':self.reviewed,
                'required_test_ids':sorted(self.standard_test_ids),
                'retained_api_requirements':self.api_requirements,
                'isolated_candidate_calls':self.isolated_candidate_calls,
                'result_path':str(result_path)},ensure_ascii=False),encoding='utf8')
            command=f'timeout --signal=TERM --kill-after=1s {TIMEOUT_SECONDS}s python3 -B {shlex.quote(str(SDK))} --worker {shlex.quote(str(plan))}'
            shell=runtime.tools.execute('shell',{'command':command},context)
            try:
                result_text=result_path.read_text(encoding='utf8');transport_error=None
            except OSError as exc:
                result_text=None;transport_error=str(exc)
        output=str(shell.get('output') or shell.get('error') or '')
        details={'start':started,'end':time.time(),'seconds':time.time()-started,**version,
            'returncode':shell.get('returncode'),'output':output[-16000:],
            'process_ok':shell.get('ok') is True and shell.get('returncode')==0,
            'result_transport':'runtime_result_file','structured_result_chars':len(result_text or '')}
        try:
            if self.snapshot()!=version['workspace_version']:raise ValueError('Visible check changed candidate files; use temporary fixtures')
            if shell.get('returncode') in (124,137) or shell.get('status')=='selfcheck_budget_exhausted':
                result={'status':'TIMEOUT',
                    'error':output[-2500:] or 'Self-check process did not complete'}
            else:
                if result_text is None:raise ValueError('Runtime worker result file is missing: '+str(transport_error))
                result=json.loads(result_text)
                if not isinstance(result,dict) or result.get('schema_version')!=VERSION:raise ValueError('Invalid Runtime worker result')
                if not details['process_ok'] and (shell.get('returncode')!=1 or result.get('status')=='PASS_BOUNDED'):
                    raise ValueError('Self-check process did not complete successfully: '+output[-1800:])
        except (ValueError,OSError,json.JSONDecodeError) as exc:result={'status':'SCRIPT_ERROR','error':str(exc)}
        details.update(result);status=result['status']
        details['check_ok']=status=='PASS_BOUNDED'
        details['failure_stage']=None if status=='PASS_BOUNDED' else ('test_assertion' if status in ('CANDIDATE_MISMATCH','REFERENCE_REVIEW_REQUIRED') else 'test_setup_or_execution')
        failures=result.get('test_failures',[])
        if self.isolated_candidate_calls and failures:
            phases={item['kind'] for item in failures}
            if len(phases)==1 and all('candidate_call' in item for item in failures):
                details['failure_stage']=next(iter(phases))
        if (result.get('test_framework')=='unittest'
                and (os.environ.get('SEMSERVE_G1') != '1' or result.get('test_plan_accepted') is True)):
            self.standard_test_ids.update(result.get('test_ids',[]))
            # Applicable rules are monotonic; a new citation cannot erase one.
            by_target={row['target_path']:row for row in self.api_requirements}
            for row in result.get('api_boundary_requirements',[]):
                kept=by_target.setdefault(row['target_path'], {'target_path':row['target_path'],
                    'function':'transform','rules':{}})
                for rule, decision in row['rules'].items():
                    if decision['applicable']:
                        kept['rules'][rule]=decision
            self.api_requirements=list(by_target.values())
        reviewable=status in ('PASS_BOUNDED','REFERENCE_REVIEW_REQUIRED','CANDIDATE_MISMATCH')
        for decision in result.get('resolutions',[]) if reviewable else []:
            identity=decision['case_id']
            if identity in self.pending:
                self.record('visible_contract_reference_reviews.jsonl',{**decision,'observed_case':self.pending[identity],**version})
                self.reviewed[identity]={'decision':decision,'case':self.pending[identity]}
                self.pending.pop(identity)
        for identity,case in (result.get('promoted',{}) if reviewable else {}).items():
            self.regressions[identity]=case
            self.record('visible_contract_regressions.jsonl',{'case_id':identity,'case':case,'reference_validity':'model_reviewed_not_formally_proven',**version})
        for row in result.get('cases',[]) if reviewable else []:
            if not row['passed'] and row['failure_replayed'] and row['replay_consistent'] and row['case_id'] not in self.regressions:
                self.pending[row['case_id']]=row['case']
        if status=='PASS_BOUNDED':
            evidence={'version':VERSION,**details,'executions':self.executions,'frozen_regressions':len(self.regressions),'reused':False}
            self.receipt=evidence;self.record('visible_contract_checks.jsonl',evidence)
            return {'completion_ready':True,'visible_contract_check':self.feedback(evidence)}
        if status=='REFERENCE_REVIEW_REQUIRED':
            self.reference_reviews+=1
            error='Pending cases require visible-contract review. Use resolve_failure(case_id, "probe_error" or "candidate_error", contract_path=..., requirement_quote=..., reason=...). Correct faulty inputs/references; only confirmed candidate failures become frozen regressions.'
            blocked=self.reference_reviews>=3
        elif status=='CANDIDATE_MISMATCH':
            self.mismatch_rounds+=1
            error=('A real unittest assertion failed. Inspect the visible rule, test expectation and implementation, make a local correction, retain existing test coverage, and rerun.\n'+str(result.get('error') or '')) if result.get('test_framework')=='unittest' else 'Repeatable mismatch against your proposed reference. Inspect the visible rule and expected/actual, repair the responsible implementation or report an oracle error. Frozen failures will be replayed.'
            blocked=self.mismatch_rounds>MAX_EXECUTIONS
        elif status=='COVERAGE_REQUIRED':
            error=(result['error'] + '. Preserve existing tests. Review unreviewed APIs from visible specifications; execute missing applicable rules with the injected helper and explicit finite args, then rerun.')
            blocked=False
            details['failure_stage']='coverage'
        else:
            self.infra_errors+=1;error=str(result.get('error') or status);blocked=self.infra_errors>=MAX_INFRA_ERRORS
        return self.defer(status,error,details,blocked=blocked)

