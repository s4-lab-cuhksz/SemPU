from __future__ import annotations
import copy
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sempu.runtime import AgentRuntime
from sempu.middleend.parallel_control_v2 import ControllerV2,ConfigV2,MockPredictorV2,OfferV2,PredictionV2
from sempu.providers.base import ProviderCancelled
from sempu.providers.openai_compat import OpenAICompatibleProvider
from sempu.backend.handshake_speculation import ARRAYS,protocol_complete,digest,schema_accepts
from sempu.semantics import build_routing_context
from sempu.tools.registry import ToolRegistry
from sempu.tools.workspace import ReportFrontierStateTool,ReadFileTool,WriteFileTool,WorkspaceAccess
from sempu.tracing import JsonlTracer
from sempu.types import RuntimeState,ModelTurn,ToolCall


def empty_delta(phase='inspect'):
    return {'phase':phase,**{k:[] for k in ARRAYS}}


def tool_turn(name,args,cid='business-write',usage=11):
    if name=='write_file' and 'path' in args and 'content' in args:
        args={'overwrite':False,**args}
    return ModelTurn({'role':'assistant','content':None,'tool_calls':[{'id':cid,'type':'function',
        'function':{'name':name,'arguments':json.dumps(args)}}]},'',
        [ToolCall(cid,name,args)],{'prompt_tokens':usage,'completion_tokens':3},
        {'requested_reasoning':'off','selected_model':'deepseek-v4-pro','finish_reason':'tool_calls'})


def final_turn(text='finished',usage=11):
    return ModelTurn({'role':'assistant','content':text},text,[],
        {'prompt_tokens':usage,'completion_tokens':3},{'requested_reasoning':'off','selected_model':'deepseek-v4-pro'})


class FunctionProvider:
    speculation_inference_only=True
    def __init__(self,fn,worker_fn=None):self.fn=fn;self.worker_fn=worker_fn or fn
    def complete(self,s,t,r):return self.fn(s,t,r)
    def fork(self,**kw):return FunctionProvider(self.worker_fn)


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.path=Path(self.temp.name)
        (self.path/'README.md').write_text('A verified unit-test input.',encoding='utf-8')
        self.runtimes=[];self.releases=[]
        self.net=patch('socket.socket.connect',side_effect=AssertionError('Network forbidden in unit tests'))
        self.net.start()
    def tearDown(self):
        for event in self.releases:event.set()
        for rt in self.runtimes:
            rt._hs_shutdown();rt.wait_for_handshake_speculation(timeout=3)
        self.net.stop();self.temp.cleanup()

    def runtime(self,provider=None,**kwargs):
        workspace=WorkspaceAccess(self.path)
        tools=ToolRegistry([ReadFileTool(workspace),WriteFileTool(workspace),ReportFrontierStateTool()])
        rt=AgentRuntime(provider or FunctionProvider(lambda *a:final_turn('fallback')),tools,'original system',
            max_steps=12,max_parallelism=8,max_subtasks=8,max_plan_expansions=2,
            max_subtask_depth=1,fork_only_stable_prefix=True,
            parallel_controller_v2=ControllerV2(ConfigV2(mode='active'),MockPredictorV2()),
            tracer=JsonlTracer(self.path/f'trace-{len(self.runtimes)}.jsonl',echo=False),
            validation_workspace=self.path,handshake_speculation=True,**kwargs)
        self.runtimes.append(rt);return rt

    def state(self):
        c=tool_turn('read_file',{'path':'README.md'},'read-prior').assistant_message
        result={'ok':True,'path':'README.md','content':'A verified unit-test input.'}
        return RuntimeState('unit-test task',[
            {'role':'system','content':'original system'},{'role':'user','content':'unit-test task'},c,
            {'role':'tool','name':'read_file','tool_call_id':'read-prior','content':json.dumps(result)}],
            step=2,run_id='test-run',task_id='test-task',inference_request_id='primary-h',
            inference_session_id='parent-session',v2_frontier_handshake_pending=True,
            v2_frontier_handshake_generation=1,requested_model='deepseek-v4-pro',
            last_selected_model='deepseek-v4-pro')

    def prepare(self,worker=None,**kwargs):
        rt=self.runtime(FunctionProvider(lambda *a:final_turn('fallback'),worker or (lambda *a:tool_turn('write_file',{'path':'out.txt','content':'spec'}))),**kwargs)
        s=self.state();before=copy.deepcopy(s);rt._hs_prepare(s)
        self.assertEqual(s,before);self.assertIsNotNone(rt._hs_ticket)
        return rt,s,rt._hs_ticket

    def authorize(self,rt,s,delta=None,extra=None,commit=True):
        schemas=rt._model_tool_schemas(s)
        self.assertEqual([x['function']['name'] for x in schemas],['report_frontier_state'])
        delta=empty_delta() if delta is None else delta
        call=ToolCall('report-current','report_frontier_state',delta)
        s.messages.extend([tool_turn(call.name,delta,call.id).assistant_message,
            {'role':'tool','name':call.name,'tool_call_id':call.id,
             'content':json.dumps({'ok':True,'accepted':True,'delta':delta})}])
        if commit:
            s.v2_frontier_handshake_pending=False;s.v2_frontier_handshake_reason=''
            s.v2_frontier_committed_generation=1
        if extra:extra(rt,s)
        rt._hs_after_tools(s,[call]);return call

    def consume(self,rt,s):
        s.step+=1;s.inference_request_id='normal-business-rid'
        tools=rt._model_tool_schemas(s);routing=build_routing_context(s,tools_available=bool(tools))
        return rt._hs_complete(s,tools,routing)

    def events(self,rt):
        return [json.loads(x) for x in rt.tracer.path.read_text(encoding='utf-8').splitlines()]

    def test_protocol_balance_rejects_dangling_and_duplicate_ids(self):
        s=self.state();self.assertTrue(protocol_complete(s.messages))
        self.assertFalse(protocol_complete(s.messages[:-1]))
        self.assertFalse(protocol_complete(s.messages+[s.messages[-1]]))

    def test_schema_gate_preserves_required_types_bounds_and_unknown_constraints(self):
        schema={'type':'object','properties':{'n':{'type':'integer','minimum':1,'maximum':3}},
                'required':['n'],'additionalProperties':False}
        self.assertTrue(schema_accepts({'n':2},schema))
        for args in ({},{'n':True},{'n':4},{'n':2,'extra':0}):self.assertFalse(schema_accepts(args,schema))
        self.assertFalse(schema_accepts('value',{'type':'string','unimplementedConstraint':True}))

    def test_wait_deadline_must_be_finite_positive(self):
        for value in (0,-1,float('nan'),float('inf')):
            with self.assertRaises(ValueError):self.runtime(handshake_speculation_wait_seconds=value)

    def test_detached_full_context_and_distinct_session_request_ids(self):
        seen=[]
        def worker(s,t,r):seen.append((copy.deepcopy(s),copy.deepcopy(t)));s.messages[0]['content']='mutated worker';return final_turn()
        rt,s,ticket=self.prepare(worker);rt.wait_for_handshake_speculation()
        self.assertEqual(s.messages[0]['content'],'original system')
        clone,schemas=seen[0]
        self.assertEqual(clone.messages[:-1],s.messages);self.assertIn('[RUNTIME_BUSINESS_MODE]',clone.messages[-1]['content']);self.assertTrue(protocol_complete(clone.messages))
        self.assertNotEqual(clone.inference_session_id,s.inference_session_id)
        self.assertNotEqual(clone.inference_request_id,s.inference_request_id)
        self.assertNotEqual([x['function']['name'] for x in schemas],['report_frontier_state'])
        self.assertFalse(any('Runtime requires one bounded' in str(x.get('content','')) for x in clone.messages))

    def test_empty_same_phase_authorizes_then_commits_only_once(self):
        rt,s,t=self.prepare();self.authorize(rt,s)
        self.assertEqual(t.disposition,'authorized');self.assertFalse((self.path/'out.txt').exists())
        turn=self.consume(rt,s);self.assertEqual(turn.tool_calls[0].arguments['content'],'spec')
        self.assertEqual(t.disposition,'committed');self.assertIsNone(rt._hs_ticket)
        self.assertNotIn(turn.assistant_message,s.messages)
        self.assertEqual(self.consume(rt,s).content,'fallback')
        self.assertFalse((self.path/'out.txt').exists())

    def test_active_root_recovery_is_last_in_primary_and_shadow_requests_only(self):
        primary, shadow = [], []

        def provider(seen):
            def complete(state, tools, routing):
                seen.append(copy.deepcopy(state.messages))
                return final_turn()
            return complete

        rt = self.runtime(FunctionProvider(provider(primary), provider(shadow)))
        state = self.state()
        feedback = {'role': 'user', 'content': '[RUNTIME_VALIDATION_RECOVERY]\ncurrent root failure'}
        state.messages.insert(2, feedback)
        rt._vp_active = {'failure': 'current', 'root_feedback': ('current', feedback)}
        original = copy.deepcopy(state.messages)

        rt._hs_prepare(state)
        rt.wait_for_handshake_speculation()
        self.assertEqual(state.messages, original)
        self.assertEqual(shadow[0][-1], feedback)
        self.assertEqual(shadow[0].count(feedback), 1)
        self.assertTrue(protocol_complete(shadow[0]))

        report = rt._model_tool_schemas(state)
        rt._hs_primary_complete(state, report, build_routing_context(state, tools_available=True))
        self.assertEqual(primary[-1], state.messages)
        self.assertNotEqual(primary[-1][-1], feedback)
        self.authorize(rt, state, empty_delta('implement'))
        self.consume(rt, state)
        self.assertEqual(primary[-1][-1], feedback)
        self.assertEqual(primary[-1][:-1], state.messages[:2] + state.messages[3:])
        self.assertTrue(protocol_complete(primary[-1]))

        rt._vp_active['failure'] = 'different'
        self.consume(rt, state)
        self.assertEqual(primary[-1], state.messages)

    def test_advisory_deltas_are_reusable_without_an_offer(self):
        for field in ARRAYS:
            with self.subTest(field=field):
                rt,s,t=self.prepare();d=empty_delta();d[field]=['new-state']
                self.authorize(rt,s,d)
                self.assertEqual(t.disposition,'authorized')
                self.assertFalse((self.path/'out.txt').exists())
                self.assertEqual(self.consume(rt,s).tool_calls[0].id,'business-write')
                self.assertEqual(t.disposition,'committed')

    def test_malformed_delta_still_invalidates(self):
        rt,s,t=self.prepare();delta=empty_delta();delta['done_add']='not an array'
        self.authorize(rt,s,delta)
        self.assertEqual(t.reason,'invalid_report_receipt')
        self.assertEqual(self.consume(rt,s).content,'fallback')

    def test_phase_change_and_terminal_report_discard(self):
        for phase in ('implement','validate','done','blocked'):
            with self.subTest(phase=phase):
                rt,s,t=self.prepare();self.authorize(rt,s,empty_delta(phase))
                self.assertEqual(t.reason,'phase_changed');self.assertFalse((self.path/'out.txt').exists())

    def test_report_must_be_really_committed(self):
        rt,s,t=self.prepare();self.authorize(rt,s,commit=False)
        self.assertEqual(t.reason,'report_not_committed')

    def test_pending_offer_invalidates_and_cannot_be_bypassed(self):
        rt,s,t=self.prepare()
        self.authorize(rt,s,extra=lambda rt,s:setattr(s,'pending_v2_offer',OfferV2('offer','fp',2,6,2,PredictionV2('parallel_ready',2),(),1)))
        self.assertEqual(t.reason,'offer_pending');self.assertFalse((self.path/'out.txt').exists())

    def test_budget_change_at_report_invalidates(self):
        rt,s,t=self.prepare();self.authorize(rt,s,extra=lambda rt,s:setattr(s,'plan_expansion_count',1))
        self.assertEqual(t.reason,'control_or_contract_changed')

    def test_extra_handshake_narrative_is_not_silently_ignored(self):
        rt,s,t=self.prepare()
        self.authorize(rt,s,extra=lambda rt,s:s.messages[-2].update(content='New interpretation.'))
        self.assertEqual(t.reason,'report_extra_narrative')

    def test_new_user_input_before_commit_discards(self):
        rt,s,t=self.prepare();self.authorize(rt,s)
        s.messages.append({'role':'user','content':'A changed requirement'})
        self.assertEqual(self.consume(rt,s).content,'fallback');self.assertEqual(t.reason,'stale_before_commit')

    def test_ownership_change_before_commit_discards(self):
        rt,s,t=self.prepare();self.authorize(rt,s);rt.required_artifact_paths=('different.txt',)
        self.assertEqual(self.consume(rt,s).content,'fallback');self.assertEqual(t.reason,'stale_before_commit')

    def test_evidence_progress_change_before_commit_discards(self):
        rt,s,t=self.prepare();self.authorize(rt,s);rt._tool_progress_version+=1
        self.assertEqual(self.consume(rt,s).content,'fallback');self.assertEqual(t.reason,'stale_before_commit')

    def test_slow_business_is_checked_again_after_wait(self):
        started=threading.Event();release=threading.Event();self.releases.append(release)
        def worker(*a):started.set();release.wait(2);return tool_turn('write_file',{'path':'out.txt','content':'spec'})
        rt,s,t=self.prepare(worker);self.authorize(rt,s);self.assertTrue(started.wait(1))
        result=[];thread=threading.Thread(target=lambda:result.append(self.consume(rt,s)));thread.start()
        rt._tool_progress_version+=1;release.set();thread.join(2)
        self.assertFalse(thread.is_alive());self.assertEqual(result[0].content,'fallback')
        self.assertIn(t.reason,('stale_before_commit','stale_after_wait'))

    def test_business_failure_falls_back_to_original_provider(self):
        def fail(*a):raise RuntimeError('test failure')
        rt,s,t=self.prepare(fail);self.authorize(rt,s)
        self.assertEqual(self.consume(rt,s).content,'fallback');self.assertEqual(t.reason,'business_provider_error')

    def test_provider_timeout_exception_does_not_loop_as_wait_timeout(self):
        def fail(*a):raise TimeoutError('upstream timeout')
        rt,s,t=self.prepare(fail);self.authorize(rt,s)
        start=time.monotonic();self.assertEqual(self.consume(rt,s).content,'fallback')
        self.assertLess(time.monotonic()-start,1);self.assertEqual(t.reason,'business_provider_error')

    def test_wait_deadline_discards_running_request_and_bounds_inflight(self):
        release=threading.Event();self.releases.append(release)
        def worker(*a):release.wait(2);return final_turn()
        rt,s,t=self.prepare(worker,handshake_speculation_wait_seconds=.03);self.authorize(rt,s)
        self.assertEqual(self.consume(rt,s).content,'fallback');self.assertEqual(t.reason,'business_wait_timeout')
        s.v2_frontier_handshake_pending=True;s.v2_frontier_handshake_generation+=1
        rt._hs_prepare(s);self.assertEqual(len(rt._hs_generations),1)

    def test_cancellation_prevents_commit_and_tools(self):
        rt,s,t=self.prepare();self.authorize(rt,s);rt.cancel('test cancellation')
        with self.assertRaises(ProviderCancelled):self.consume(rt,s)
        self.assertEqual(t.disposition,'discarded');self.assertFalse((self.path/'out.txt').exists())

    def test_malformed_control_truncated_or_reasoning_generation_never_commits(self):
        invalid=[]
        invalid.append(tool_turn('spawn_subtasks',{},'spawn-attempt'))
        invalid.append(tool_turn('nonexistent_tool',{},'unknown-attempt'))
        invalid.append(tool_turn('write_file',{'path':'out.txt'},'read-prior'))
        x=tool_turn('write_file',{'path':'out.txt'});x.route_info['output_budget_exhausted']=True;invalid.append(x)
        x=final_turn();x.assistant_message['reasoning_content']='thinking';invalid.append(x)
        x=tool_turn('write_file',{'path':'out.txt'});x.assistant_message['tool_calls'][0]['function']['arguments']='{';invalid.append(x)
        x=tool_turn('write_file',{'path':'out.txt'});x.assistant_message['tool_calls'][0]['id']='mismatch';invalid.append(x)
        invalid.append(ModelTurn(None,'',[]))
        invalid.append(final_turn(''))
        for index,turn in enumerate(invalid):
            with self.subTest(index=index):
                rt,s,t=self.prepare(lambda *a,value=turn:value);self.authorize(rt,s)
                self.assertEqual(self.consume(rt,s).content,'fallback');self.assertEqual(t.disposition,'discarded')
                self.assertFalse((self.path/'out.txt').exists())

    def test_unsafe_capture_subclass_does_not_implicitly_opt_in(self):
        class SideEffectCapture(OpenAICompatibleProvider):
            def complete(self,*a):raise AssertionError('must not run')
        rt=self.runtime(SideEffectCapture('https://api.deepseek.com/v1','deepseek-v4-pro'))
        rt._hs_prepare(self.state());self.assertIsNone(rt._hs_ticket)
        self.assertEqual(rt.handshake_speculation_metrics()['submitted'],0)

    def test_same_provider_fork_is_rejected(self):
        class BadFork:
            speculation_inference_only=True
            def fork(self,**kwargs):return self
        rt=self.runtime(BadFork());rt._hs_prepare(self.state());self.assertIsNone(rt._hs_ticket)

    def test_child_and_legacy_tool_speculation_cannot_start_workers(self):
        rt=self.runtime();s=self.state();rt.depth=1;rt._hs_prepare(s);self.assertIsNone(rt._hs_ticket)
        rt.depth=0;rt.speculation_manager=object();rt._hs_prepare(s);self.assertIsNone(rt._hs_ticket)
        rt.speculation_manager=None

    def test_off_flag_and_unbalanced_prefix_do_not_change_requests(self):
        rt=self.runtime();rt.handshake_speculation_enabled=False;rt._hs_prepare(self.state());self.assertIsNone(rt._hs_ticket)
        rt.handshake_speculation_enabled=True;s=self.state();s.messages.pop();rt._hs_prepare(s);self.assertIsNone(rt._hs_ticket)

    def test_discard_usage_is_separate_and_committed_usage_not_double_counted(self):
        rt,s,t=self.prepare();self.authorize(rt,s);turn=self.consume(rt,s)
        self.assertEqual(turn.usage['prompt_tokens'],11)
        m=rt.wait_for_handshake_speculation();self.assertEqual(m['committed'],1)
        self.assertEqual(m['usage_all_speculative']['prompt_tokens'],11);self.assertEqual(m['usage_discarded'],{})
        rt,s,t=self.prepare();self.authorize(rt,s,empty_delta('done'));m=rt.wait_for_handshake_speculation()
        self.assertEqual(m['discarded'],1);self.assertEqual(m['usage_discarded']['prompt_tokens'],11)

    def test_capture_hook_runs_only_at_verified_commit_on_coordinator(self):
        seen=[];main_thread=threading.get_ident()
        def commit(s,turn):seen.append((threading.get_ident(),s.step,turn.route_info['handshake_speculation']))
        rt,s,t=self.prepare(handshake_speculation_commit_observer=commit)
        rt.wait_for_handshake_speculation();self.assertEqual(seen,[])
        self.authorize(rt,s);self.assertEqual(seen,[]);self.consume(rt,s)
        self.assertEqual(len(seen),1);self.assertEqual(seen[0][0],main_thread)
        rt,s,t=self.prepare(handshake_speculation_commit_observer=commit)
        self.authorize(rt,s,empty_delta('done'));self.consume(rt,s);self.assertEqual(len(seen),1)

    def test_capture_hook_failure_stops_before_any_tool_execution(self):
        def fail(*a):raise RuntimeError('capture failed')
        rt,s,t=self.prepare(handshake_speculation_commit_observer=fail);self.authorize(rt,s)
        with self.assertRaisesRegex(RuntimeError,'capture failed'):self.consume(rt,s)
        self.assertEqual(t.reason,'commit_observer_failed');self.assertFalse((self.path/'out.txt').exists())

    def test_stateful_primary_requires_explicit_commit_observer(self):
        class Stateful:
            def complete(self,*a):return final_turn()
        rt=self.runtime(Stateful(),handshake_speculation_provider_factory=lambda:FunctionProvider(lambda *a:final_turn()))
        rt._hs_prepare(self.state());self.assertIsNone(rt._hs_ticket)

    def test_real_runtime_overlaps_models_and_executes_write_only_after_commit(self):
        started=threading.Event();generated=threading.Event();handshake_started=threading.Event();captures=[];hcount=[0]
        def worker(s,tools,routing):
            captures.append(('worker',copy.deepcopy(s),copy.deepcopy(tools)))
            started.set()
            self.assertTrue(handshake_started.wait(2))
            if not any(m.get('role')=='tool' and m.get('name')=='write_file' for m in s.messages):
                result=tool_turn('write_file',{'path':'out.txt','content':'spec'},'spec-write')
            else:result=final_turn()
            generated.set();return result
        def primary(s,tools,routing):
            captures.append(('primary',copy.deepcopy(s),copy.deepcopy(tools)))
            if {x['function']['name'] for x in tools}=={'report_frontier_state'}:
                hcount[0]+=1
                if hcount[0]==1:
                    handshake_started.set()
                    self.assertTrue(started.wait(2));self.assertTrue(generated.wait(2))
                    self.assertFalse((self.path/'out.txt').exists())
                    self.assertFalse(any(c.get('id')=='spec-write' for m in s.messages for c in m.get('tool_calls',[])))
                delta=empty_delta('inspect' if hcount[0]==1 else 'done')
                if hcount[0]==1:
                    delta['done_add']=['initial-read']
                return tool_turn('report_frontier_state',delta,f'h-{hcount[0]}')
            if not any(m.get('role')=='tool' for m in s.messages):return tool_turn('read_file',{'path':'README.md'},'initial-read')
            if not any(m.get('role')=='tool' and m.get('name')=='write_file' for m in s.messages):return tool_turn('write_file',{'path':'out.txt','content':'fallback'},'fresh-write')
            return final_turn()
        rt=self.runtime(FunctionProvider(primary,worker));self.assertEqual(rt.run('unit-test task'),'finished')
        rt.wait_for_handshake_speculation()
        self.assertEqual((self.path/'out.txt').read_text(encoding='utf-8'),'spec')
        es=self.events(rt);commit=next(e['sequence'] for e in es if e['event']=='handshake_speculation_committed')
        write=next(e['sequence'] for e in es if e['event']=='tool_result' and e.get('tool')=='write_file')
        self.assertLess(commit,write)
        self.assertTrue(all(protocol_complete(s.messages) for kind,s,tools in captures))
        self.assertEqual(rt.handshake_speculation_metrics()['committed'],1)
        self.assertEqual(rt.last_usage['prompt_tokens'],55)
        self.assertEqual(rt.handshake_speculation_metrics()['usage_discarded']['prompt_tokens'],11)
        report=self.path
        (report/'mock_runtime_overlap_trace.jsonl').write_text(rt.tracer.path.read_text(encoding='utf-8'),encoding='utf-8')

    def test_real_candidate_report_defers_to_the_offer_decision(self):
        predictions=[];reports=[0];seen_offer=[]
        class Predictor:
            def predict(self,ctx):
                predictions.append(ctx);return PredictionV2('parallel_ready',width=2)
        def candidate(unit):
            return {'work_unit_id':unit,'kind':'implementation','surface':unit,'goal':'Implement fixture',
              'needs':[],'read_set':['README.md'],'write_set':[unit+'.py'],'focused_check':'fixture check',
              'completion_contract':{'required_artifact_paths':[unit+'.py'],'required_test_targets':[]},
              'workload_hint':'medium','difficulty':'medium','length':'medium'}
        def primary(s,tools,routing):
            names={x['function']['name'] for x in tools}
            if s.pending_v2_offer is not None:
                seen_offer.append(s.pending_v2_offer.offer_id)
                return tool_turn('choose_execution_mode_v2',{'offer_id':s.pending_v2_offer.offer_id,'mode':'serial','reason':'unit-test fixture'},'offer-decision')
            if names=={'report_frontier_state'}:
                reports[0]+=1;delta=empty_delta('inspect' if reports[0]==1 else 'done')
                if reports[0]==1:delta['ready_upsert']=[candidate('left'),candidate('right')]
                return tool_turn('report_frontier_state',delta,f'report-{reports[0]}')
            if not any(m.get('role')=='tool' for m in s.messages):return tool_turn('read_file',{'path':'README.md'},'read-initial')
            if not any(m.get('role')=='tool' and m.get('name')=='write_file' for m in s.messages):return tool_turn('write_file',{'path':output_path,'content':'fresh'},'fresh-write')
            return final_turn()
        class SerialPredictor:
            def predict(self,ctx):
                predictions.append(ctx)
                return PredictionV2('serial')

        def worker(*args):
            return tool_turn('write_file',{'path':output_path,'content':'speculative'},'speculative-write')

        for predictor, expected_offers, disposition, content in (
            (Predictor(), 1, 'discarded', 'fresh'),
            (SerialPredictor(), 0, 'committed', 'speculative'),
        ):
            with self.subTest(disposition=disposition):
                output_path = f'out-{disposition}.txt'
                predictions.clear();seen_offer.clear();reports[0]=0
                rt = self.runtime(FunctionProvider(primary,worker))
                rt.parallel_controller_v2 = ControllerV2(ConfigV2(mode='active',max_offers=1),predictor)
                self.assertEqual(rt.run('Implement according to README.md'),'finished')
                rt.wait_for_handshake_speculation()
                self.assertTrue(predictions)
                self.assertEqual(len(seen_offer),expected_offers)
                self.assertEqual((self.path/output_path).read_text(encoding='utf-8'),content)
                first = rt._hs_generations[0]
                self.assertEqual(first.disposition,disposition)
                self.assertEqual(first.reason,'offer_pending' if expected_offers else '')
                self.assertTrue(any(e['event']=='parallel_v2_evaluated' for e in self.events(rt)))

    def test_disabled_mode_keeps_original_sequential_tool_semantics(self):
        reports=[0]
        def primary(s,tools,routing):
            if {x['function']['name'] for x in tools}=={'report_frontier_state'}:
                reports[0]+=1;return tool_turn('report_frontier_state',empty_delta('inspect' if reports[0]==1 else 'done'),f'report-{reports[0]}')
            if not any(m.get('role')=='tool' for m in s.messages):return tool_turn('read_file',{'path':'README.md'},'read-first')
            if not any(m.get('role')=='tool' and m.get('name')=='write_file' for m in s.messages):return tool_turn('write_file',{'path':'out.txt','content':'sequential'},'normal-write')
            return final_turn()
        def worker(*a):raise AssertionError('disabled worker must not run')
        rt=self.runtime(FunctionProvider(primary,worker));rt.handshake_speculation_enabled=False
        self.assertEqual(rt.run('task'),'finished');self.assertEqual(rt.handshake_speculation_metrics()['submitted'],0)
        self.assertEqual((self.path/'out.txt').read_text(encoding='utf-8'),'sequential')
        self.assertEqual(rt.last_usage['prompt_tokens'],55)

    def test_handshake_error_never_commits_speculative_write(self):
        def primary(s,tools,routing):
            if {x['function']['name'] for x in tools}=={'report_frontier_state'}:raise RuntimeError('handshake failed')
            return tool_turn('read_file',{'path':'README.md'},'read-initial')
        rt=self.runtime(FunctionProvider(primary,lambda *a:tool_turn('write_file',{'path':'out.txt','content':'wrong'})))
        with self.assertRaisesRegex(RuntimeError,'handshake failed'):rt.run('task')
        rt.wait_for_handshake_speculation();self.assertFalse((self.path/'out.txt').exists())
        self.assertTrue(all(t.disposition=='discarded' for t in rt._hs_generations))

    def test_native_provider_keeps_official_endpoint_and_thinking_disabled(self):
        provider=OpenAICompatibleProvider('https://api.deepseek.com/v1','deepseek-v4-pro','unit-test-secret')
        response={'model':'deepseek-v4-pro','choices':[{'finish_reason':'stop','message':{'role':'assistant','content':'ok'}}],
            'usage':{'prompt_tokens':2,'completion_tokens':1}}
        class Response:
            status=200
            headers={}
            def __enter__(self):return self
            def __exit__(self,*a):pass
            def read(self):return json.dumps(response).encode()
        requests=[]
        def urlopen(req,timeout):requests.append(req);return Response()
        rt=self.runtime(provider);s=self.state()
        with patch('sempu.providers.openai_compat.urlopen',side_effect=urlopen):
            rt._hs_prepare(s);self.authorize(rt,s);self.assertEqual(self.consume(rt,s).content,'ok')
        self.assertEqual(len(requests),1);payload=json.loads(requests[0].data)
        self.assertEqual(requests[0].full_url,'https://api.deepseek.com/v1/chat/completions')
        self.assertEqual(payload['thinking'],{'type':'disabled'})
        self.assertNotIn('chat_template_kwargs',payload)
        self.assertEqual(payload['model'],'deepseek-v4-pro')


if __name__=='__main__':unittest.main(verbosity=2)
