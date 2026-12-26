"""Path/ID/feedback regressions without model or network calls."""
import copy
import json
import unittest

import test_handshake_speculation as hs
from sempu.frontend.classifier_state_memory import (
    RuntimeClassifierState, is_validation_command, shell_read_paths, shell_inventory_paths,
)
from sempu.frontend.dynamic_frontier import canonical_work_unit_id, _safe_workspace_path
from sempu.backend.handshake_speculation import protocol_complete


def proposal(identity='unit-a',reads=None,write='a.py'):
    return {'work_unit_id':identity,'kind':'implementation','surface':identity,
        'goal':'Implement the specified component with its required check.',
        'needs':[],'read_set':reads or ['README.md'],'write_set':[write],
        'focused_check':'python3 -m py_compile '+write,
        'completion_contract':{'required_artifact_paths':[write],'required_test_targets':[]},
        'workload_hint':'medium','difficulty':'medium','length':'medium'}


class StateRepairTests(unittest.TestCase):
    def merge(self,state,delta,step):
        state.merge_llm_deltas([{'delta_id':str(step),'reported_at_step':step,'delta':delta}],step)
    def claims(self,state):return state.snapshot()['llm_reported_state']['ready_claims']
    def test_concrete_shell_reads_use_workspace_relative_keys(self):
        for command in ('cd /workspace && cat settlements/parser.py',
                        'cat /workspace/settlements/parser.py',
                        'cd /app && cat settlements/parser.py'):
            self.assertEqual(shell_read_paths(command),['settlements/parser.py'])
    def test_relative_subdirectory_read_keeps_the_concrete_directory(self):
        self.assertEqual(shell_read_paths('cd /workspace/settlements && cat parser.py'),['settlements/parser.py'])
    def test_shell_variables_are_not_fabricated_full_read_facts(self):
        for command in ('cd /workspace && for d in a b; do cat $d/contract.json; done',
                        'cat ${d}/contract.json', 'cat $(pwd)/contract.json'):
            self.assertEqual(shell_read_paths(command),[])
    def test_glob_reads_do_not_attest_a_literal_wildcard(self):
        self.assertEqual(shell_read_paths('cd /workspace && cat src/*.py'),[])
    def test_loop_output_can_supply_inventory_but_not_fake_d_paths(self):
        command='cd /workspace && for d in a b; do cat $d/contract.json; done'
        self.assertEqual(shell_inventory_paths(command,'--- a/contract.json ---\n--- b/contract.json ---'),['a/contract.json','b/contract.json'])
    def test_validator_requires_an_executed_command(self):
        for command in (
            'python check.py',
            'cd /workspace && python3 check.py',
            'python3 -m unittest discover',
            'python3 -munittest discover',
            'timeout --signal=TERM --kill-after=1s 20s python3 -B /opt/visible_contract_check_sdk.py --unittest',
            'python3 -B -X utf8 checks/test_feature.py 2>&1',
            'pytest -q',
            'npm test',
        ):
            with self.subTest(command=command):
                self.assertTrue(is_validation_command(command))
        for command in (
            'cat check.py',
            'echo "&& python3 check.py"',
            'grep -n pytest check.py',
            'python3 -c "print(1)" check.py',
            'python3 -c0 check.py',
            'python3 inspect.py check.py',
            'python3 check.py; echo ok',
            'python3 check.py || true',
            'python3 check.py | tail -1',
            'python3 -V check.py',
            'pytest --collect-only',
        ):
            with self.subTest(command=command):
                self.assertFalse(is_validation_command(command))

    def test_printing_checks_does_not_verify_a_contract(self):
        state = RuntimeClassifierState()
        state.merge_observations([{"tool": "read_file", "arguments": {"path": "README.md"},
                                  "result": {"ok": True, "path": "README.md", "content": "Public contract"},
                                  "evidence_id": "read-doc"}], 1)
        loop = ('cd /workspace && for f in engines/numeric/check_module.py '
                'engines/category/check_module.py engines/time/check_module.py engines/union/check_module.py '
                'check.py integrate.py run_all.py final_report.py; do echo "=== $f ==="; cat "$f"; done')
        masked = 'python3 check.py --label ' + 'x' * 320 + '; echo ok'
        for step, command in enumerate((loop, masked), 2):
            state.merge_observations([{"tool": "shell", "arguments": {"command": command},
                                      "result": {"ok": True, "returncode": 0, "output": "Some output"},
                                      "evidence_id": f"shell-{step}"}], step)
        snapshot = state.snapshot()
        self.assertEqual(snapshot["verified_contract_state"]["status"], "observed_unverified")
        self.assertEqual(snapshot["verified_tool_state"]["successful_validation_checks"], [])
        state.merge_observations([{"tool": "shell", "arguments": {"command": "cd /workspace && python3 check.py"},
                                  "result": {"ok": True, "returncode": 0, "output": "LOCAL_CHECKS_PASSED"},
                                  "evidence_id": "run-check"}], 4)
        self.assertEqual(state.snapshot()["verified_contract_state"]["status"], "verified_existing")
    def test_absolute_workspace_proposals_normalize_without_relaxing_escape_guards(self):
        self.assertEqual(_safe_workspace_path('/workspace/a.py'),'a.py')
        self.assertEqual(_safe_workspace_path('/app/a.py'),'a.py')
        for path in ('/tmp/a.py','/workspace/../a.py','../a.py','C:/a.py','/workspace/src/*.py','/workspace'):
            self.assertIsNone(_safe_workspace_path(path),path)
    def test_raw_and_published_ids_have_one_canonical_form(self):
        self.assertEqual({canonical_work_unit_id(x) for x in ('fix','llm:fix','llm:llm:fix')},{'llm:fix'})
    def test_upsert_alias_updates_one_unit(self):
        state=RuntimeClassifierState()
        self.merge(state,{'ready_upsert':[proposal('fix')]},1)
        updated=proposal('llm:fix');updated['goal']='Updated concrete repair.'
        self.merge(state,{'ready_upsert':[updated]},2)
        self.assertEqual(len(self.claims(state)),1)
        self.assertEqual(self.claims(state)[0]['goal'],updated['goal'])
    def test_remove_accepts_raw_or_published_ids(self):
        for upsert,remove in (('fix','llm:fix'),('llm:fix','fix')):
            state=RuntimeClassifierState();self.merge(state,{'ready_upsert':[proposal(upsert)]},1)
            self.merge(state,{'ready_remove':[remove]},2)
            self.assertFalse(self.claims(state))
    def test_legacy_goal_removal_is_preserved(self):
        state=RuntimeClassifierState();unit=proposal()
        self.merge(state,{'ready_upsert':[unit]},1);self.merge(state,{'ready_remove':[unit['goal']]},2)
        self.assertFalse(self.claims(state))
    def test_verified_read_evidence_and_absolute_proposals_form_two_ready_units(self):
        state=RuntimeClassifierState()
        state.merge_observations([{'tool':'shell','arguments':{'command':'cd /workspace && cat README.md a.json b.json'},
            'result':{'ok':True,'returncode':0,'output':'documented contract and inputs'},'evidence_id':'read-real'}],1)
        a=proposal('a',['/workspace/README.md','/workspace/a.json'],'/workspace/a.py')
        b=proposal('llm:b',['README.md','b.json'],'b.py')
        self.merge(state,{'ready_upsert':[a,b]},2)
        frontier=state.snapshot()['dynamic_frontier']
        self.assertEqual(frontier['safe_width'],2)
        self.assertEqual(set(frontier['safe_candidate_ids']),{'llm:a','llm:b'})
    def test_conflicting_writes_still_reduce_safe_width(self):
        state=RuntimeClassifierState()
        state.merge_observations([{'tool':'read_file','arguments':{'path':'README.md'},
            'result':{'ok':True,'path':'README.md','content':'real contract'},'evidence_id':'read-real'}],1)
        self.merge(state,{'ready_upsert':[proposal('a'),proposal('b',write='a.py')]},2)
        self.assertEqual(state.snapshot()['dynamic_frontier']['safe_width'],1)

    def test_inventory_candidates_unlock_only_after_exact_content_reads(self):
        state = RuntimeClassifierState()
        state.merge_observations([
            {'tool': 'read_file', 'arguments': {'path': 'README.md'},
             'result': {'ok': True, 'path': 'README.md', 'content': 'contract'},
             'evidence_id': 'contract'},
            {'tool': 'shell', 'arguments': {'command': 'ls -R'},
             'result': {'ok': True, 'returncode': 0, 'output': './a:\na.json\n\n./b:\nb.json'},
             'evidence_id': 'listing'},
        ], 1)
        self.merge(state, {'ready_upsert': [
            proposal('a', ['README.md', 'a/a.json'], 'a.py'),
            proposal('b', ['README.md', 'b/b.json'], 'b.py'),
        ]}, 2)
        frontier = state.snapshot()['dynamic_frontier']
        self.assertEqual(frontier['safe_width'], 0)
        self.assertEqual([c['missing_read_evidence_paths'] for c in frontier['advisory_candidates']],
                         [['a/a.json'], ['b/b.json']])
        for path in ('a/a.json', 'b/b.json'):
            state.merge_observations([{'tool': 'read_file', 'arguments': {'path': path},
                'result': {'ok': True, 'path': path, 'content': '{}'}, 'evidence_id': path}], 3)
        self.assertEqual(state.snapshot()['dynamic_frontier']['safe_width'], 2)

    def test_declared_artifact_need_blocks_consumer_even_if_omitted_from_read_set(self):
        state = RuntimeClassifierState()
        state.merge_observations([{'tool': 'read_file', 'arguments': {'path': 'README.md'},
            'result': {'ok': True, 'path': 'README.md', 'content': 'contract'},
            'evidence_id': 'contract'}], 1)
        producer = proposal('producer', write='outputs/upstream.json')
        consumer = proposal('consumer', write='consumer.py')
        consumer['needs'] = ['/workspace/outputs/upstream.json']
        self.merge(state, {'ready_upsert': [producer, consumer]}, 2)
        frontier = state.snapshot()['dynamic_frontier']
        self.assertEqual(frontier['safe_candidate_ids'], ['llm:producer'])
        self.assertEqual(frontier['blocked_candidates'][0]['inferred_needs'], ['llm:producer'])

    def test_only_a_new_failure_on_owned_source_reopens_a_materialized_repair(self):
        state = RuntimeClassifierState()
        state.merge_observations([{
            'tool': 'read_file', 'arguments': {'path': 'README.md'},
            'result': {'ok': True, 'path': 'README.md', 'content': 'contract'},
            'evidence_id': 'contract',
        }], 1)
        render = 'component/render.py'
        transform = 'component/transform.py'

        def observe(tool, result, step, path=''):
            state.merge_observations([{
                'tool': tool, 'arguments': {'path': path} if path else {},
                'result': result, 'evidence_id': str(step),
            }], step)

        def failure(*frames):
            return {'ok': False, 'returncode': 1, 'output':
                    'Traceback (most recent call last):\n'
                    + ''.join(f'  File "/workspace/{path}", line 4, in call\n' for path in frames)
                    + 'TypeError: failure\nTraceback (most recent call last):\n'
                    '  File "/workspace/run_all.py", line 8, in main\n'
                    'subprocess.CalledProcessError: child failed\n'}

        observe('shell', failure(render), 2)
        observe('write_file', {'ok': True, 'path': render}, 3, render)
        observe('write_file', {'ok': True, 'path': transform}, 4, transform)
        observe('shell', failure(render, transform), 5)
        observe('read_file', {'ok': False, 'not_executed': True}, 6, render)
        units = [proposal('render', write=render), proposal('transform', write=transform)]
        for unit in units:
            unit['kind'] = 'repair'
        self.merge(state, {'ready_upsert': units}, 7)
        snapshot = state.snapshot()
        self.assertEqual(snapshot['dynamic_frontier']['safe_candidate_ids'], ['llm:transform'])
        self.assertEqual(snapshot['dynamic_frontier']['rejection_counts'],
                         {'already_materialized_without_new_failure': 1})
        verified = snapshot['verified_tool_state']
        self.assertTrue(all('last_step' not in item for item in
                            verified['written_artifacts'] + verified['recent_failures']))

        observe('shell', failure(render), 8)
        self.assertEqual(set(state.snapshot()['dynamic_frontier']['safe_candidate_ids']),
                         {'llm:render', 'llm:transform'})
        observe('write_file', {'ok': True, 'path': render}, 9, render)
        self.assertEqual(state.snapshot()['dynamic_frontier']['safe_candidate_ids'], ['llm:transform'])

    def test_missing_owned_output_can_reopen_a_materialized_repair(self):
        state = RuntimeClassifierState()
        output = 'outputs/records.json'
        state.merge_observations([{
            'tool': 'read_file', 'arguments': {'path': 'README.md'},
            'result': {'ok': True, 'path': 'README.md', 'content': 'contract'},
            'evidence_id': 'contract',
        }, {
            'tool': 'write_file', 'arguments': {'path': output},
            'result': {'ok': True, 'path': output}, 'evidence_id': 'write',
        }], 1)
        state.merge_observations([{
            'tool': 'shell', 'arguments': {},
            'result': {'ok': False, 'output':
                       "FileNotFoundError: [Errno 2] No such file or directory: '/workspace/outputs/records.json'\n"},
            'evidence_id': 'missing',
        }], 2)
        repair = proposal('records', write=output)
        repair['kind'] = 'repair'
        self.merge(state, {'ready_upsert': [repair]}, 3)
        self.assertEqual(state.snapshot()['dynamic_frontier']['safe_candidate_ids'], ['llm:records'])


class FeedbackRepairTests(unittest.TestCase):
    setUp=hs.ExperimentTests.setUp
    tearDown=hs.ExperimentTests.tearDown
    runtime=hs.ExperimentTests.runtime
    state=hs.ExperimentTests.state
    events=hs.ExperimentTests.events
    def dispatch(self,rt,state,delta):
        rt._model_tool_schemas(state)
        turn=hs.tool_turn('report_frontier_state',delta,'report-repair')
        state.messages.append(copy.deepcopy(turn.assistant_message))
        node=rt.dag.add_node(kind='model_turn',label='feedback regression',scope_id='root',status='pending')
        rt.dag.transition(node,'running');rt._execute_tool_turn(state,turn.tool_calls,node)
        receipt=json.loads(next(m['content'] for m in reversed(state.messages) if m.get('tool_call_id')=='report-repair'))
        return turn,receipt
    def test_rejections_reach_original_receipt_and_next_business_request(self):
        rt,state=self.runtime(),self.state();delta=hs.empty_delta()
        delta['ready_upsert']=[proposal(reads=['unseen.py'])]
        _,receipt=self.dispatch(rt,state,delta)
        feedback=receipt['runtime_frontier_validation']
        self.assertTrue(receipt['ok']);self.assertTrue(receipt['accepted'])
        self.assertEqual(feedback['safe_width'],0)
        self.assertIn('unobserved_read_set',feedback['rejected'][0]['validation_errors'])
        self.assertIn('unseen.py',feedback['rejected'][0]['read_set'])
        self.assertEqual(feedback['rejected'][0]['missing_read_evidence_paths'], ['unseen.py'])
        self.assertIn('read_file', feedback['next_business_action'])
        self.assertTrue(protocol_complete(state.messages))
        before=copy.deepcopy(state.messages);schemas=rt._model_tool_schemas(state)
        self.assertNotIn('report_frontier_state',[x['function']['name'] for x in schemas])
        self.assertEqual(state.messages[:len(before)],before)
        self.assertIn('unobserved_read_set',json.dumps(state.messages))
    def test_phase_only_report_does_not_gain_a_new_feedback_envelope(self):
        rt,state=self.runtime(),self.state();_,receipt=self.dispatch(rt,state,hs.empty_delta())
        self.assertNotIn('runtime_frontier_validation',receipt)
    def test_phase_only_speculative_reuse_remains_authorized(self):
        rt,state,ticket=hs.ExperimentTests.prepare(self)
        turn,receipt=self.dispatch(rt,state,hs.empty_delta());rt._hs_after_tools(state,turn.tool_calls)
        self.assertEqual(ticket.disposition,'authorized')
        self.assertNotIn('runtime_frontier_validation',receipt)
    def test_candidate_feedback_cannot_authorize_stale_speculative_actions(self):
        rt,state,ticket=hs.ExperimentTests.prepare(self)
        delta=hs.empty_delta();delta['ready_upsert']=[proposal(reads=['unseen.py'])]
        turn,receipt=self.dispatch(rt,state,delta);rt._hs_after_tools(state,turn.tool_calls)
        self.assertEqual(ticket.disposition,'discarded')
        self.assertEqual(ticket.reason,'frontier_feedback_requires_business_turn')
        self.assertIn('next_business_action',receipt['runtime_frontier_validation'])
        self.assertFalse((self.path/'out.txt').exists())
    def test_validation_feedback_keeps_call_id_and_is_idempotent(self):
        rt,state=self.runtime(),self.state();delta=hs.empty_delta();delta['ready_upsert']=[proposal(reads=['unseen.py'])]
        turn,receipt=self.dispatch(rt,state,delta);before=copy.deepcopy(state.messages)
        frontier=rt._v2_classifier_state_memory.snapshot(state.task)['dynamic_frontier']
        rt._v2_attach_frontier_validation(state,turn.tool_calls,frontier)
        self.assertEqual(state.messages,before)
        self.assertEqual(sum(m.get('tool_call_id')=='report-repair' for m in state.messages),1)

if __name__=='__main__':unittest.main()
