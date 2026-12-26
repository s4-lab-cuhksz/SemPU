"""Dependency-light label, metric and selection functions used by the GPU job."""
import json
def decision(raw):
 try:x=json.loads(raw.strip())
 except (ValueError,TypeError,AttributeError):return None
 return x['worth_parallel'] if isinstance(x,dict) and set(x)=={'worth_parallel'} and type(x['worth_parallel']) is bool else None
def metrics(rows):
 c={'tp':0,'fp':0,'tn':0,'fn':0,'invalid':0,'invalid_negative':0}
 for r in rows:
  y,p=r['label'],r['prediction']
  if p is None:
   c['invalid']+=1
   if y:c['fn']+=1
   else:c['invalid_negative']+=1
  elif y:c['tp' if p else 'fn']+=1
  else:c['fp' if p else 'tn']+=1
 tp,fp,tn,fn=(c[k] for k in ('tp','fp','tn','fn'));n=len(rows)
 negatives=sum(not r['label'] for r in rows);positives=sum(r['label'] for r in rows)
 scored_fp=fp+c['invalid_negative']
 return {**c,'total':n,'positive':positives,'negative':negatives,
  'accuracy':(tp+tn)/n if n else 0,'precision':tp/(tp+scored_fp) if tp+scored_fp else 0,
  'recall':tp/positives if positives else 0,'f1':2*tp/(2*tp+scored_fp+fn) if 2*tp+scored_fp+fn else 0,
  'false_positive_rate':fp/negatives if negatives else 0,'format_valid_rate':1-c['invalid']/n if n else 0}
def selection_key(checkpoint):
 m=checkpoint['validation_metrics']
 return (m['f1'],m['recall'],-m['false_positive_rate'],-checkpoint['step'])
