"""Training loader for the SAME projection as ThreeHeadAdapterV2. No training."""
import json
from .classifier_input_v2 import INPUT_VERSION, project_training_row, adapt_legacy_training_row

def input_parts(row):
    p=project_training_row(row)
    return list(p.text_parts),list(p.numeric_features)

def load_rows(path, *, allow_legacy=False):
    result=[]
    with open(path,encoding='utf-8') as stream:
        for line in stream:
            if not line.strip():continue
            row=json.loads(line)
            if row.get('input_version')!=INPUT_VERSION:
                if not allow_legacy:raise ValueError('explicit legacy migration required')
                old=row;row=adapt_legacy_training_row(old)
                # Preserve weighting/splits/groups; these NEVER enter input_parts.
                for key,value in old.items():
                    if key not in ('features','targets','loss_mask','head_sample_weight','input_version','input_sha256','migration'):
                        row['source_features_sha256' if key=='features_sha256' else key]=value
                if 'head_sample_weight' in old:
                    row['head_sample_weight']={('workload_level' if k=='workload' else k):v for k,v in old['head_sample_weight'].items()}
            p=project_training_row(row)
            if row.get('input_sha256')!=p.fingerprint():raise ValueError('training input hash mismatch')
            if set(row['targets'])!={'action','width','workload_level'}:raise ValueError('wrong target schema')
            for key,n in [('action',3),('width',4),('workload_level',3)]:
                y=row['targets'][key]
                if type(y) is not int or (y!=-100 and not 0<=y<n):raise ValueError('invalid target')
                if row['loss_mask'][key]!=(y>=0):raise ValueError('invalid loss mask')
            if row['targets']['action']<0:raise ValueError('action supervision required')
            if row['targets']['action']!=2 and row['targets']['width']!=-100:
                raise ValueError('nonparallel width must be masked')
            result.append(row)
    return result
