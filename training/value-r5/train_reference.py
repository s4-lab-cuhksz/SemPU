"""GPU-only R5 optimization and validation-based checkpoint selection."""
import argparse,contextlib,hashlib,json,math,os,random,time
from pathlib import Path
import torch
from torch.nn import functional as F
from transformers import AutoModelForCausalLM,AutoTokenizer
from peft import LoraConfig,PeftModel,get_peft_model
from pilot_common import decision,metrics,selection_key
HERE=Path(__file__).resolve().parent
CFG=json.loads((HERE/'pilot_config.json').read_text(encoding='utf-8'))
def sha(p):return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def save(name,x):
 path=HERE/name;tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(x,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');tmp.replace(path)
def emit(event,**kw):print(json.dumps({'event':event,'time':time.time(),**kw},ensure_ascii=False),flush=True)
def load_rows(split,tok):
 path=HERE/f'{split}.messages.jsonl';assert sha(path)==CFG['data_sha256'][path.name]
 rows=[]
 for line in path.open(encoding='utf-8'):
  x=json.loads(line);ms=x['messages'];assert [m['role'] for m in ms]==['system','user','assistant']
  label=decision(ms[-1]['content']);assert label is not None
  prompt=tok.apply_chat_template(ms[:2],tokenize=True,add_generation_prompt=True,enable_thinking=False)
  if not isinstance(prompt,list):prompt=prompt['input_ids']
  suffix=tok.encode(ms[-1]['content']+'<|im_end|>\n',add_special_tokens=False)
  assert len(prompt)+len(suffix)<=CFG['max_seq_length']
  rows.append({'id':x['id'],'source':x.get('source_id',x['id']),'prompt':prompt,'suffix':suffix,'label':label})
 assert len(rows)==(CFG['fixed_train_size'] if split=='fixed_train' else CFG['sizes'][split])
 emit('data_loaded',split=split,rows=len(rows),max_tokens=max(len(r['prompt'])+len(r['suffix']) for r in rows))
 return rows
def load_model(model_path):
 assert torch.cuda.is_available(),'GPU required; never silently train on CPU'
 cap=float(os.environ.get('SEMSERVE_TRAIN_CUDA_CAP_GIB','0'))
 if cap:
  free,total=torch.cuda.mem_get_info(0)
  assert 0<cap<=19 and free>=(cap+2)*2**30,'Shared run requires cap plus 2 GiB free headroom'
  torch.cuda.set_per_process_memory_fraction(cap*2**30/total,0)
  emit('bounded_gpu_allocation',allocator_cap_gib=cap,free_gib=free/2**30,
   policy='fail this training process on OOM; never stop serving processes')
 else:assert torch.cuda.mem_get_info(0)[0]>=32*2**30,'Require an idle GPU with at least 32 GiB free'
 m=AutoModelForCausalLM.from_pretrained(model_path,local_files_only=True,dtype=torch.bfloat16,
  device_map={'':0},attn_implementation='sdpa')
 assert m.config.model_type=='qwen3' and 7e9<sum(p.numel() for p in m.parameters())<10e9
 return m
def loss(m,row):
 # One logit per supervised answer token; no full-context vocabulary tensor.
 ids=torch.tensor([row['prompt']+row['suffix'][:-1]],device='cuda:0')
 with torch.autocast('cuda',dtype=torch.bfloat16):
  logits=m(input_ids=ids,use_cache=False,logits_to_keep=len(row['suffix'])).logits[0]
 y=torch.tensor(row['suffix'],device=logits.device)
 assert logits.shape[0]==len(row['suffix'])
 v=F.cross_entropy(logits.float(),y,reduction='sum');assert torch.isfinite(v)
 return v
def chunks(batch):
 items=sorted(batch,key=lambda x:len(x['prompt']),reverse=True)
 while items:
  longest=len(items[0]['prompt'])+len(items[0]['suffix'])-1
  n=max(1,CFG['train_max_padded_tokens']//longest)
  if len(items)>1 and longest>1.6*(len(items[1]['prompt'])+len(items[1]['suffix'])):n=1
  yield items[:n]
  items=items[n:]
def batch_loss(m,rows,tok):
 seq=[r['prompt']+r['suffix'][:-1] for r in rows]
 length=max(map(len,seq));k=len(rows[0]['suffix'])
 assert all(len(r['suffix'])==k for r in rows)
 ids=torch.tensor([[tok.pad_token_id]*(length-len(s))+s for s in seq],device='cuda:0')
 mask=torch.arange(length,device='cuda:0')[None,:]>=torch.tensor([length-len(s)for s in seq],device='cuda:0')[:,None]
 pos=(mask.long().cumsum(-1)-1).clamp(min=0)
 with torch.autocast('cuda',dtype=torch.bfloat16):
  logits=m(input_ids=ids,attention_mask=mask.long(),position_ids=pos,use_cache=False,logits_to_keep=k).logits
 y=torch.tensor([r['suffix']for r in rows],device=logits.device)
 assert logits.shape[:2]==y.shape
 v=F.cross_entropy(logits.float().reshape(-1,logits.shape[-1]),y.flatten(),reduction='none').view(len(rows),k).mean(dim=1)
 assert torch.isfinite(v).all()
 return v
@torch.no_grad()
def nll(m,rows):
 m.eval();return sum(loss(m,r).item() for r in rows)/sum(len(r['suffix']) for r in rows)
@torch.no_grad()
def fixed_nll(m,rows,tok):
 m.eval()
 ordered=sorted(rows,key=lambda r:len(r['prompt']))
 assert len(set(len(x['suffix'])for x in ordered))==1
 return sum(batch_loss(m,part,tok).sum().item() for i in range(0,len(rows),16) for part in chunks(ordered[i:i+16]))/len(rows)
@torch.no_grad()
def predict(m,rows,tok,arm,log=True):
 m.eval();out=[]
 for row in rows:
  ids=torch.tensor([row['prompt']],device='cuda:0')
  result=m.generate(input_ids=ids,attention_mask=torch.ones_like(ids),do_sample=False,
   temperature=None,top_p=None,top_k=None,max_new_tokens=CFG['max_new_tokens'],
   pad_token_id=tok.pad_token_id,eos_token_id=tok.eos_token_id,use_cache=True,logits_to_keep=1)
  raw=tok.decode(result[0,ids.shape[1]:],skip_special_tokens=True)
  r={'id':row['id'],'label':row['label'],'prediction':decision(raw),'raw':raw,'input_tokens':ids.shape[1]}
  out.append(r)
  if log:emit('prediction',arm=arm,**r)
 return out
def run_train(model_path,tok):
 assert not (HERE/'test.messages.jsonl').exists(),'Test must not be uploaded during training'
 assert not (HERE/'training_result.json').exists(),'Preserve completed pilot'
 train=load_rows('train',tok);val=load_rows('validation',tok);fixed=train
 assert sha(HERE/'order.json')==CFG['order_sha256']
 plans=json.loads((HERE/'order.json').read_bytes())
 y={r['id']:r['label']for r in fixed}
 assert all(r['label']==y[r['source']]for r in train)
 assert len(set(len(r['suffix'])for r in train))==1
 assert len(plans)==CFG['epochs']==8
 used=[0]*len(train)
 for ep,plan in enumerate(plans):
  indices=[i for b in plan for i in b]
  assert len(plan)==35 and len(indices)==len(set(indices))==280
  assert sum(train[i]['label'] for i in indices)==224
  for i in indices: used[i]+=1
  if ep>=4: assert set(indices)=={i for b in plans[ep-4]for i in b}
  assert all(len(b)==len({train[i]['source'] for i in b})==8 and sum(train[i]['label']for i in b)in (6,7)for b in plan)
 assert all(k==(8 if r['label'] else 2)for k,r in zip(used,train))
 assert not {tuple(r['prompt']) for r in train}&{tuple(r['prompt']) for r in val}
 base=load_model(model_path)
 previous=HERE/'previous-lora'
 lock=json.loads((HERE/'previous_adapter_lock.json').read_text(encoding='utf-8'))
 assert all(sha(previous/name)==value for name,value in lock['files'].items())
 m=PeftModel.from_pretrained(base,previous,is_trainable=True)
 positives=sum(r['label'] for r in train)
 assert positives==224 and len(train)-positives==224
 emit('warm_start',adapter_sha256=sha(previous/'adapter_model.safetensors'),
  init='pinned prior-adapter snapshot',positive=positives,negative=len(train)-positives,
  pos_weight=1,neg_weight=1)
 m.eval()
 with torch.no_grad():
  sample=[train[i] for i in plans[0][0]]
  serial=torch.stack([loss(m,r)/len(r['suffix'])for r in sample])
  batched=torch.cat([batch_loss(m,part,tok)for part in chunks(sample)])
  ref=torch.stack([loss(m,r)/len(r['suffix'])for part in chunks(sample)for r in part])
  assert torch.allclose(batched,ref,rtol=.08,atol=.08),(batched,ref)
  emit('batch_test',single_nll=serial.mean().item(),padded_nll=batched.mean().item(),max_abs_delta=float((batched-ref).abs().max()))
 m.enable_input_require_grads();m.gradient_checkpointing_enable(gradient_checkpointing_kwargs={'use_reentrant':False})
 parameters=[p for name,p in m.named_parameters() if p.requires_grad and 'lora_' in name]
 assert len(parameters)==sum(p.requires_grad for p in m.parameters())
 assert sum(p.numel()for p in parameters)==7667712
 optimizer=torch.optim.AdamW(parameters,lr=CFG['learning_rate'],weight_decay=CFG['weight_decay'])
 initial_predictions=predict(m,val,tok,'previous_lora_validation');initial_nll=fixed_nll(m,fixed,tok)
 save('baseline.validation.json',{'metrics':metrics(initial_predictions),'predictions':initial_predictions,
  'fixed_train_nll':initial_nll,'validation_nll':nll(m,val)})
 emit('training_ready',trainable_parameters=sum(p.numel() for p in parameters),fixed_train_nll=initial_nll)
 rng=random.Random(CFG['seed']);step=0;checkpoints=[];started=time.monotonic();history=[]
 for epoch in range(1,CFG['epochs']+1):
  for indices in plans[epoch-1]:
   batch=[train[i]for i in indices];m.train();optimizer.zero_grad(set_to_none=True)
   count=len(batch);total=0
   for part in chunks(batch):
    v=batch_loss(m,part,tok).sum();(v/count).backward();total+=v.item()
   norm=torch.nn.utils.clip_grad_norm_(parameters,CFG['max_grad_norm'],error_if_nonfinite=True)
   optimizer.step();step+=1
   record={'step':step,'epoch':epoch,'train_nll':total/count,'positives':sum(r['label']for r in batch),'gradient_norm':float(norm),
    'elapsed_seconds':time.monotonic()-started,'peak_gpu_gib':torch.cuda.max_memory_allocated(0)/2**30}
   history.append(record);emit('optimizer_step',**record)
  predictions=predict(m,val,tok,f'epoch_{epoch}_validation');vm=metrics(predictions)
  name=f'checkpoint-{step:03d}';m.save_pretrained(HERE/name,save_embedding_layers=False)
  point={'step':step,'epoch':epoch,'name':name,'validation_metrics':vm,'validation_nll':nll(m,val),'previous_domain_metrics':metrics(predictions[:CFG['legacy_validation_rows']]),'new_domain_metrics':metrics(predictions[CFG['legacy_validation_rows']:]),
   'fixed_train_nll':fixed_nll(m,fixed,tok),'adapter_sha256':sha(HERE/name/'adapter_model.safetensors')}
  save(name+'/validation.json',{'checkpoint':point,'predictions':predictions})
  checkpoints.append(point);emit('checkpoint',**point)
  save('training_progress.json',{'step':step,'checkpoints':checkpoints,'test_uploaded':False})
 selected=max(checkpoints,key=selection_key)
 result={'selected':selected,'checkpoints':checkpoints,'history':history,'seconds':time.monotonic()-started,
  'selection_rule':CFG['selection'],'test_available_during_training':False,'base_model_path':str(model_path),
  'config_sha256':sha(HERE/'pilot_config.json'),'online_predictor_replaced':False}
 assert not (HERE/'test.messages.jsonl').exists()
 save('training_result.json',result);emit('training_complete',selected=selected,steps=step)
def main():
 parser=argparse.ArgumentParser(description='R5 reference training loop; run in a staged directory')
 parser.add_argument('--model',required=True)
 args=parser.parse_args();model_path=Path(args.model)
 assert model_path.is_dir() and (model_path/'model.safetensors.index.json').is_file()
 torch.set_num_threads(4);torch.manual_seed(CFG['seed']);random.seed(CFG['seed'])
 tok=AutoTokenizer.from_pretrained(model_path,local_files_only=True)
 run_train(model_path,tok)
if __name__=='__main__':main()
