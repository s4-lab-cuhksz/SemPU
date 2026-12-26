"""Root exposure invariance plus actual fork and child authorization regressions."""
import ast
import copy
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

from sempu.runtime import AgentRuntime
from sempu.middleend.parallel_control_v2 import ControllerV2, ConfigV2, MockPredictorV2, OfferV2, PredictionV2
from sempu.tools.registry import ToolRegistry
from sempu.types import RuntimeState, ToolCall, ModelTurn
from sempu.backend.fork_only_prefix import apply_fork_envelope, schema_digest


class Tool:
    name='report_frontier_state'
    def schema(self):return {'type':'function','function':{'name':self.name,'parameters':{'type':'object','properties':{}}}}


class RepairTool(Tool):
    name="write_file_chunk"


def root():
    return AgentRuntime(SimpleNamespace(),ToolRegistry([Tool(), RepairTool()]),'unchanged system',
                        max_subtasks=8,max_parallelism=8,max_subtask_depth=1,max_plan_expansions=2,
                        require_file_branch_contract=True,fork_only_stable_prefix=True,
                        parallel_controller_v2=ControllerV2(ConfigV2(mode='active'),MockPredictorV2()))


def view(rt,state):
    legacy=rt._model_tool_schemas(state)
    return legacy,apply_fork_envelope(rt,state,legacy)


def offer(id='live',end=8):return OfferV2(id,'f',0,end,2,PredictionV2('parallel_ready',width=2),(),1.)


class ForkOnlyTests(unittest.TestCase):
    def test_root_does_not_advertise_decision_without_offer(self):
        rt=root();state=RuntimeState('task',[]);before=copy.deepcopy(state)
        legacy,result=view(rt,state)
        self.assertIs(result,legacy)
        self.assertNotIn('choose_execution_mode_v2',[s['function']['name'] for s in result])
        self.assertEqual(state,before)

    def test_dynamic_offer_id_width_and_expansion_visibility_retained(self):
        rt=root();s=RuntimeState('task',[]);_,plain=view(rt,s)
        s.pending_v2_offer=offer();legacy,pending=view(rt,s)
        self.assertIs(legacy,pending)
        dec=pending[-1]['function']['parameters']
        self.assertEqual(dec['properties']['offer_id']['enum'],['live'])
        self.assertEqual(dec['properties']['plan']['properties']['subtasks']['maxItems'],2)
        self.assertNotEqual(plain,pending)
        s.pending_v2_offer=None;s.plan_expansion_count=2
        _,spent=view(rt,s)
        self.assertNotIn('spawn_subtasks',[x['function']['name'] for x in spent])
        self.assertNotIn('choose_execution_mode_v2',[x['function']['name'] for x in spent])

    def test_handshake_and_repair_pass_through_without_overwriting_business_snapshot(self):
        rt=root();s=RuntimeState('task',[]);view(rt,s)
        original=copy.deepcopy(rt._fork_parent_tool_schemas)
        s.v2_frontier_handshake_pending=True
        legacy,result=view(rt,s)
        self.assertIs(legacy,result);self.assertEqual([x['function']['name'] for x in result],['report_frontier_state'])
        self.assertEqual(rt._fork_parent_tool_schemas,original)
        s.v2_frontier_handshake_pending=False;s.tool_repair_mode='write_file_chunk'
        legacy,result=view(rt,s);self.assertIs(legacy,result)
        self.assertEqual(rt._fork_parent_tool_schemas,original)

    def test_child_copies_actual_parent_envelope_but_has_no_control_authority(self):
        rt=root();s=RuntimeState('task',[],pending_v2_offer=offer());_,parent=view(rt,s)
        child=AgentRuntime(SimpleNamespace(),rt.tools,rt.system_prompt,depth=1,allow_subtasks=False,
                           max_subtasks=8,max_parallelism=8,max_subtask_depth=1,
                           fork_only_stable_prefix=True,fork_tool_schemas=rt._fork_parent_tool_schemas)
        legacy,result=view(child,RuntimeState('child',[]))
        self.assertEqual(parent,result)
        self.assertFalse(child.allow_subtasks)
        for name in ['spawn_subtasks','choose_execution_mode_v2']:
            node=child.dag.add_node(kind='tool_call',label=name,scope_id='child',status='pending')
            result,status,_=child._execute_one_call(RuntimeState('child',[]),ToolCall(name,name,{}),node)
            self.assertFalse(result['ok']);self.assertEqual(status,'failed');self.assertIn('not allowed',result['error'])

    def test_child_cannot_modify_parent_snapshot(self):
        rt=root();_,schemas=view(rt,RuntimeState('task',[]));before=schema_digest(schemas)
        schemas[0]['function']['description']='different'
        self.assertEqual(schema_digest(rt._fork_parent_tool_schemas),before)

    def test_invalid_and_expired_offers_are_rejected(self):
        rt=root();s=RuntimeState('task',[])
        for id,step in [('wrong',1),('live',9)]:
            s.pending_v2_offer=offer();s.step=step;rt.parallel_controller_v2._offers['live']='pending'
            node=rt.dag.add_node(kind='tool_call',label='decision',scope_id='root',status='pending')
            result,status,_=rt._execute_one_call(s,ToolCall('x','choose_execution_mode_v2',{'offer_id':id,'mode':'serial','reason':'test'}),node)
            self.assertFalse(result['ok']);self.assertEqual(status,'failed')

    def test_real_dispatch_has_full_history_and_matching_header(self):
        class Provider:
            def __init__(self):self.seen=[]
            def fork(self,**kw):return self
            def complete(self,state,tools,routing):
                self.seen.append((state.scope_id,copy.deepcopy(state.messages),copy.deepcopy(tools)))
                if not state.parent_task_id and state.plan_expansion_count==0:
                    plan={'policy_version':'semserve.dag-policy.v1','failure_policy':'continue','join_policy':'all_terminal',
                          'acceptance_policy':{'operator':'all','validators':[],'minimum_score':0},
                          'subtasks':[{'id':'a','task':'Analyze a'},{'id':'b','task':'Analyze b'}]}
                    call=ToolCall('fork-test','spawn_subtasks',plan)
                    return ModelTurn({'role':'assistant','content':'','tool_calls':[{'id':call.id,'type':'function',
                                      'function':{'name':call.name,'arguments':json.dumps(plan)}}]},'',[call])
                return ModelTurn({'role':'assistant','content':'done'},'done',[])
        p=Provider();rt=AgentRuntime(p,ToolRegistry([]),'unchanged system',max_steps=4,max_subtasks=8,
                                    max_parallelism=8,max_subtask_depth=1,fork_only_stable_prefix=True)
        rt.run('Original task')
        parent=next(x for x in p.seen if x[0]=='root');children=[x for x in p.seen if x[0]!='root']
        self.assertEqual(len(children),2)
        self.assertNotIn('choose_execution_mode_v2',[x['function']['name'] for x in parent[2]])
        for _,messages,tools in children:
            self.assertEqual(messages[:2],parent[1]);self.assertEqual(tools,parent[2])
            self.assertIn('ASSIGNED BRANCH OBJECTIVE',messages[-1]['content'])

    def test_no_snapshot_falls_back_without_inventing_tools(self):
        child=AgentRuntime(SimpleNamespace(),ToolRegistry([Tool(), RepairTool()]),'system',depth=1,allow_subtasks=False,
                           fork_only_stable_prefix=True)
        legacy,result=view(child,RuntimeState('child',[]));self.assertIs(legacy,result)


if __name__=='__main__':unittest.main(verbosity=2)
