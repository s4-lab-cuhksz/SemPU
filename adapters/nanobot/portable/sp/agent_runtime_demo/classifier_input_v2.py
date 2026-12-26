"""One pure projection for offline training and online three-head predictors.

No inferred operations/edges, gold labels, prompts, budgets or IDs are injected.
Version is deliberately new: old checkpoints require explicit compatibility review.
"""
import copy
import hashlib
import json
import math
import re
from dataclasses import dataclass, asdict

INPUT_VERSION = 'semserve.classifier-input.v2.1'
ACTION_LABELS = ('serial', 'wait_for_input', 'parallel_ready')
WIDTH_LABELS = ('2', '3-4', '5-8', '9-20')
WORKLOAD_LABELS = ('easy', 'medium', 'hard')

def stable(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)

def normalize(x):
    if isinstance(x, dict):
        return {k: normalize(v) for k,v in x.items() if k not in ('evidence_id','sha256','batch','source_hashes')}
    if isinstance(x, (list,tuple)):
        return [normalize(v) for v in x]
    if isinstance(x,str):
        x=re.sub(r'new-\d{3}','[TASK]',x)
        x=re.sub(r'交付批次\s*\d+','交付批次',x)
        return re.sub(r'\b[0-9a-f]{64}\b','[HASH]',x)
    return x

@dataclass(frozen=True)
class ClassifierInput:
    input_version: str
    features: dict
    text_parts: tuple
    numeric_features: tuple
    def to_dict(self): return asdict(self)
    def fingerprint(self): return hashlib.sha256(stable(self.to_dict()).encode()).hexdigest()

def project_context(context):
    c=context.to_dict() if hasattr(context,'to_dict') else context
    for key in ('task','event','observations','dag_nodes','tool_names'):
        if key not in c: raise ValueError('missing classifier input field: '+key)
    if not isinstance(c['task'],str): raise ValueError('task must be text')
    if c['event'] not in ('task_started','tool_results','join_completed'): raise ValueError('unknown event')
    observations=[]
    for row in c['observations']:
        if not isinstance(row,dict) or 'tool' not in row or 'result' not in row:
            raise ValueError('invalid tool observation')
        observations.append({'tool':row['tool'],'arguments':copy.deepcopy(row.get('arguments',{})),
                             'result':copy.deepcopy(row['result'])})
    # DAG objects remain factual metadata; the current numeric feature uses count only.
    nodes=[{k:copy.deepcopy(n[k]) for k in ('id','kind','scope_id','status') if k in n} for n in c['dag_nodes']]
    features=normalize(dict(task=c['task'],event=c['event'],observations=observations,
                            dag_nodes=nodes,tool_names=sorted(set(c['tool_names']))))
    task=features['task'];obs=features['observations'];history=stable(obs)
    numbers=(math.log1p(len(obs)),math.log1p(len(task)),math.log1p(len(history)),
        math.log1p(len(set(re.findall(r'unit_\d+',task+history)))),math.log1p(len(nodes)),
        math.log1p(len(features['tool_names'])),float(c['event']=='tool_results'),float(c['event']=='join_completed'))
    return ClassifierInput(INPUT_VERSION,features,(task,history,stable(obs[-1]) if obs else ''),numbers)

def project_training_row(row):
    if row.get('input_version') not in (None,INPUT_VERSION): raise ValueError('incompatible input version')
    return project_context(row['features'])

def training_example(context, labels):
    """Labels are supplied separately; never available to project_context/model."""
    p=project_context(context)
    if set(labels)!= {'action','width','workload_level'}: raise ValueError('exactly three targets required')
    targets={}
    for key,values in [('action',ACTION_LABELS),('width',WIDTH_LABELS),('workload_level',WORKLOAD_LABELS)]:
        value=labels[key]
        if value is not None and value not in values: raise ValueError('invalid '+key)
        targets[key]=-100 if value is None else values.index(value)
    if targets['action']<0: raise ValueError('action supervision required')
    if labels['action']!='parallel_ready' and labels['width'] is not None: raise ValueError('nonparallel width must be masked')
    return dict(input_version=INPUT_VERSION,features=p.features,targets=targets,
                loss_mask={k:v>=0 for k,v in targets.items()},input_sha256=p.fingerprint())

def adapt_legacy_training_row(row):
    """Explicit migration, not a claim that synthetic fixtures are Runtime traces."""
    y=row['targets']
    labels={k:(None if y[old]<0 else values[y[old]]) for k,old,values in [
        ('action','action',ACTION_LABELS),('width','width',WIDTH_LABELS),
        ('workload_level','workload',WORKLOAD_LABELS)]}
    result=training_example(row['features'],labels)
    result['migration']={'source_sample_id':row.get('sample_id'),
        'source_kind':'legacy_fixture_not_verified_runtime_capture',
        'missing_observation_arguments':sum('arguments' not in o for o in row['features']['observations']),
        'incomplete_runtime_node_records':sum(not {'id','kind','scope_id','status'}<=set(n) for n in row['features']['dag_nodes']),
        'old_checkpoint_compatibility':'not_certified; input/schema checks required'}
    return result
