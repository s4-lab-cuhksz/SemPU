"""Trusted public checker callback. No author reference or hidden verifier."""
import hashlib
import os
from pathlib import Path
import time


def protected(relative):
    p=Path(relative)
    return (p.suffix.lower()!='.py' or len(p.parts)==1
            or p.name in {'__init__.py','parser.py','contract.json'}
            or p.name.startswith(('check','test_'))
            or any(x in {'test','tests','inputs'} for x in p.parts[:-1]))


def make_public_checker(workspace, initial_hashes, generated_hashes, capture_fixtures, record):
    from sempu.verification.visible_contract_check_live import VisibleContractCompletion
    workspace=Path(workspace).resolve()
    mode=os.environ.get('SEMSERVE_SELFCHECK_MODE','serial')
    visible_completion=VisibleContractCompletion(workspace,record,isolated_candidate_calls=(mode=='serial_p02'))
    if mode in {'d1_serial','d1_parallel'}:
        from sempu.verification.visible_contract_check_d1 import D1Completion
        visible_completion=D1Completion(workspace,record,mode)
    elif mode in {'d2_serial','d2_parallel'}:
        from sempu.verification.visible_contract_check_d2 import D2Completion
        visible_completion=D2Completion(workspace,record,mode)
    elif mode not in {'serial','serial_p02'}:
        raise ValueError('Unknown self-check mode: '+mode)
    def changed():
        return [name for name,h in {**initial_hashes,**generated_hashes}.items()
                if protected(name) and (not (workspace/name).is_file()
                    or (workspace/name).is_symlink()
                    or hashlib.sha256((workspace/name).read_bytes()).hexdigest()!=h)]
    def check(runtime, context):
        capture_fixtures()
        invalid=changed();started=time.time()
        if invalid:
            result={'passed':False,'integrity_ok':False,'changed_protected_paths':invalid,
                    'returncode':None,'output':'Protected task fixtures changed; completion rejected.'}
        else:
            # Use the existing shell/tool lock and cooperative cancellation.
            shell=runtime.tools.execute('shell',{'command':'python3 check.py'},context)
            invalid=changed()
            result={'passed':shell.get('ok') is True and shell.get('returncode')==0 and not invalid,
                'integrity_ok':not invalid,'changed_protected_paths':invalid,
                'returncode':shell.get('returncode'),'output':str(shell.get('output') or shell.get('error') or '')[-6000:]}
        if result['passed']:
            result.update(visible_completion.check(runtime,context))
            if result.get('completion_ready'):
                version = result['visible_contract_check']['workspace_version']
                final = runtime.tools.execute('shell', {'command':'python3 check.py'}, context)
                invalid = changed()
                stable = visible_completion.snapshot() == version
                final_passed = final.get('ok') is True and final.get('returncode') == 0 and not invalid
                result['final_public_check'] = {'passed':final_passed, 'version_matches':stable,
                    'returncode':final.get('returncode'), 'output':str(final.get('output') or final.get('error') or '')[-6000:]}
                if not final_passed or not stable:
                    visible_completion.receipt = None
                    result.update(visible_completion.defer('FINAL_VALIDATION_FAILED',
                        'Final public check failed or candidate changed after self-check; inspect final_public_check and retry.'))
                    result['passed'] = final_passed
                    result['integrity_ok'] = not invalid
                else:
                    result['sealed_workspace_version'] = version
        result['seconds']=time.time()-started
        record('output_guard_checks.jsonl',{'step':runtime.state.step if hasattr(runtime,'state') else None,
            'start':started,'end':time.time(),'command':'python3 check.py',**result})
        return result
    # Optional callbacks share the existing review clock with per-call Runtime
    # deadlines; no business request, schema, or candidate state is changed.
    from sempu.verification.visible_contract_check_live import INSTRUCTION
    check.selfcheck_deadline = visible_completion.deadline
    check.selfcheck_budget_exhausted = visible_completion.budget_exhausted
    check.selfcheck_instruction = INSTRUCTION
    if mode=='serial_p02':
        check.selfcheck_instruction=visible_completion.instruction
    elif mode in {'d1_serial','d1_parallel'}:
        from sempu.verification.visible_contract_check_d1 import PHASE_PROMPT
        check.selfcheck_instruction=PHASE_PROMPT
        check.selfcheck_phase_prompt=PHASE_PROMPT
    elif mode in {'d2_serial','d2_parallel'}:
        from sempu.verification.visible_contract_check_d2 import PHASE_PROMPT
        check.selfcheck_instruction=PHASE_PROMPT
        check.selfcheck_phase_prompt=PHASE_PROMPT
    return check
