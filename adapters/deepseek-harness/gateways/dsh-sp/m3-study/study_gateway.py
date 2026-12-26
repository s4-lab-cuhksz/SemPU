"""Isolated V4 Pro normal-mode gateway. No SDK retries or key logging."""
import hashlib
from request_gate_008 import HttpRequestGate,RequestGateClosed
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

INPUT_MAX=1048576
OUTPUT_MAX=393216
RESERVATION=Decimal('3.0')
ALLOWED_PATHS={'/chat/completions','/v1/chat/completions','/responses','/v1/responses','/anthropic/v1/messages'}


def atomic_json(path,data):
    temporary=path.with_suffix(path.suffix+'.tmp')
    temporary.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    os.replace(str(temporary),str(path))


def safe_error_details(body,secrets):
    """Keep useful provider diagnostics without storing raw bodies or credentials."""
    text=body.decode('utf-8',errors='replace')
    try:obj=json.loads(text)
    except (ValueError,TypeError):obj={}
    error=obj.get('error',obj) if isinstance(obj,dict) else {}
    if not isinstance(error,dict):error={'message':str(error)}
    def clean(value):
        if value is None:return None
        value=str(value)
        for secret in secrets:
            if secret:value=value.replace(secret,'[REDACTED]')
        value=re.sub(r'(?i)(Bearer\s+)[^\s"\x27,;]+',r'\1[REDACTED]',value)
        return value[:2048]
    return dict(provider_error_type=clean(error.get('type')),provider_error_code=clean(error.get('code')),provider_error_message=clean(error.get('message') or 'non-JSON or absent provider error message'),error_body_captured_bytes=len(body),error_body_prefix_sha256=hashlib.sha256(body).hexdigest(),raw_error_body_stored=False)


class Budget:
    def __init__(self,root,limit='50',resume_zero_send=False,resume_checkpoint=False,resume_quarantined=False,resume_risk_checkpoint=False,codex_admission_sha256=None,native14_admission_sha256=None,resume_native14_008=False,native14_resume_decision_sha256=None):
        self.root=Path(root);self.root.mkdir(parents=True,exist_ok=True)
        self.lock=threading.RLock();self.limit=Decimal(limit);self.settled=Decimal(0)
        self.pending={};self.unknown_tickets=set();self.sent_count=0;self.complete_count=0;self.unknown_count=0
        self.stopped=False;self.stop_reason=None
        self.quarantined_tickets=set();self.orphan_tickets=set();self.blocked_trials=set()
        self.paid_blocked_trials=set();self.conditional_held_trials=set();self.risk_policy=None
        self.native14_catalog=None;self.risk_policy_008=None
        if sum(map(bool,[resume_zero_send,resume_checkpoint,resume_quarantined,resume_risk_checkpoint,resume_native14_008]))>1:raise RuntimeError('Recovery modes are mutually exclusive')
        if resume_risk_checkpoint and not (self.root/'gateway-ledger.json').exists():raise RuntimeError('Risk recovery cannot create a new ledger')
        if codex_admission_sha256 is not None and not resume_risk_checkpoint:raise RuntimeError('Conditional admission requires the reviewed risk checkpoint')
        if native14_admission_sha256 is not None and not (resume_risk_checkpoint or resume_native14_008):raise RuntimeError('Native14 admission must use the existing risk checkpoint')
        if resume_native14_008 and (not (self.root/'gateway-ledger.json').exists() or native14_resume_decision_sha256 is None):raise RuntimeError('008 must resume original ledger with exact root decision')
        if native14_resume_decision_sha256 is not None and not resume_native14_008:raise RuntimeError('008 decision requires dedicated recovery scope')
        if (self.root/'gateway-ledger.json').exists():
            old=json.loads((self.root/'gateway-ledger.json').read_text(encoding='utf-8'))
            previous_sha=hashlib.sha256((self.root/'gateway-ledger.json').read_bytes()).hexdigest()
            if resume_native14_008:
                from risk_recovery_008 import load_state,preserve_checkpoint
                state=load_state(self.root,old,self.limit,native14_resume_decision_sha256,native14_admission_sha256)
                preserve_checkpoint(self.root,state['original'])
                self.risk_policy_008=state['policy'];self.native14_catalog=state['native14']
                self.settled=state['settled'];self.sent_count=state['sent_count'];self.complete_count=state['complete_count'];self.unknown_count=2
                self.quarantined_tickets=set(state['unknown_ids']);self.unknown_tickets=set(state['unknown_ids']);self.orphan_tickets=set(state['orphan_ids'])
                self.pending={ticket:RESERVATION for ticket in self.unknown_tickets|self.orphan_tickets}
                self.paid_blocked_trials=set(state['paid']);self.blocked_trials=(state['all_ids']-state['eligible'])|self.paid_blocked_trials
                self.receipt(dict(type='risk-checkpoint-recovery',decision_id='008',previous_ledger_sha256=previous_sha,
                    recovery_decision_sha256=native14_resume_decision_sha256,budget_unchanged=float(self.limit),
                    carried_settled_peak_usd=float(self.settled),carried_http_requests=self.sent_count,
                    retained_request_ids=sorted(self.pending),frozen_unknown_peak_usd=float(RESERVATION*2),
                    frozen_orphan_peak_usd=float(RESERVATION),frozen_risk_peak_usd=float(RESERVATION*3),usage=None))
            elif resume_risk_checkpoint:
                self.restore_risk_checkpoint(old,codex_admission_sha256,native14_admission_sha256)
                self.receipt(dict(type='risk-checkpoint-recovery',decision_id='005',previous_ledger_sha256=previous_sha,
                                  budget_unchanged=float(self.limit),carried_settled_peak_usd=float(self.settled),
                                  carried_http_requests=self.sent_count,frozen_unknown_peak_usd=float(RESERVATION),
                                  frozen_orphan_peak_usd=float(RESERVATION),usage=None))
            elif resume_quarantined:
                self.restore_quarantined(old)
                self.receipt(dict(type='quarantined-checkpoint-recovery',previous_ledger_sha256=previous_sha,budget_unchanged=float(self.limit),carried_settled_peak_usd=float(self.settled),carried_http_requests=self.sent_count,quarantined_request_ids=sorted(self.quarantined_tickets),frozen_unknown_peak_usd=float(sum(self.pending.values(),Decimal(0)))))
            elif resume_checkpoint:
                records=[json.loads(x) for x in (self.root/'gateway-requests.jsonl').read_text(encoding='utf-8').splitlines() if x.strip()]
                reserved=[r for r in records if r.get('type')=='reserved'];settled=[r for r in records if r.get('type')=='settled'];unknown=[r for r in records if r.get('type')=='unknown']
                if old['reserved_peak_usd']!=0 or old['unknown_count']!=0 or unknown or {r['request_id'] for r in reserved}!={r['request_id'] for r in settled}:
                    raise RuntimeError('Checkpoint has pending or unknown exposure')
                actual=sum((Decimal(str(r['estimated_peak_usd'])) for r in settled),Decimal(0))
                if actual!=Decimal(str(old['settled_peak_usd'])) or len(reserved)!=old['sent_count'] or len(settled)!=old['complete_count'] or Decimal(str(old['budget_usd']))!=self.limit:
                    raise RuntimeError('Checkpoint receipt reconciliation failed')
                self.settled=actual;self.sent_count=len(reserved);self.complete_count=len(settled)
                self.receipt(dict(type='checkpoint-recovery',previous_ledger_sha256=previous_sha,budget_unchanged=float(self.limit),carried_settled_peak_usd=float(actual),carried_http_requests=self.sent_count))
            elif resume_zero_send and all(old.get(k)==0 for k in ['sent_count','complete_count','unknown_count','settled_peak_usd','reserved_peak_usd']) and old.get('stop_reason')=='pilot infrastructure/usage failure':
                self.receipt(dict(type='zero-send-preflight-recovery',previous_ledger_sha256=previous_sha,budget_unchanged=50))
            else:raise RuntimeError('Refusing to reset an existing budget ledger')
        self.persist()

    def restore_risk_checkpoint(self,old,codex_admission_sha256=None,native14_admission_sha256=None):
        from risk_recovery_005 import load_state,preserve_original_checkpoint,conditional_admission,UNKNOWN,ORPHAN
        state=load_state(self.root,old,self.limit,native14_admission_sha256)
        self.native14_catalog=state['native14']
        admission=conditional_admission(self.root,state['policy'],state['conditional_held'],codex_admission_sha256)
        preserve_original_checkpoint(self.root,state['policy'])
        self.risk_policy=state['policy'];self.settled=state['settled']
        self.sent_count=state['sent_count'];self.complete_count=state['complete_count'];self.unknown_count=1
        self.quarantined_tickets={UNKNOWN};self.unknown_tickets={UNKNOWN};self.orphan_tickets={ORPHAN}
        self.pending={UNKNOWN:RESERVATION,ORPHAN:RESERVATION}
        self.paid_blocked_trials=set(state['paid']);self.conditional_held_trials=set() if admission else set(state['conditional_held'])
        self.blocked_trials=self.paid_blocked_trials|self.conditional_held_trials
        if state['event_to_append'] is not None:self.receipt(state['event_to_append'])
        if admission:self.receipt(admission)

    def restore_quarantined(self,old):
        """Recover exactly one reviewed unknown, permanently holding its full bound."""
        policy=json.loads((self.root/'unknown-quarantine.json').read_text(encoding='utf-8'))
        raw=(self.root/'gateway-requests.jsonl').read_bytes()
        if policy.get('schema')!='unknown-quarantine/1' or policy.get('budget_usd')!=50 or self.limit!=Decimal(50) or policy.get('usage') is not None or policy.get('unknown_policy')!='new_unknown_fail_closed':raise RuntimeError('Quarantine policy invalid')
        if policy.get('request_id')!='fcecf9a6fac64bddae2fe207fc394e68' or Decimal(str(policy['reserved_peak_usd']))!=RESERVATION:raise RuntimeError('Unknown identity or bound not approved')
        if policy.get('receipt_prefix_bytes')!=287817 or policy.get('receipt_prefix_sha256')!='a697b23e5ae0832d46b071bcbcb484fcc3710f39bed79a58958a1ad19adcc68a' or policy.get('unknown_receipt_sha256')!='6fecc1faa3781fc62d25c3584f6fef2ff9e467d7d269d812a9fc40cebdf8bbee':raise RuntimeError('Independent quarantine pins changed')
        if hashlib.sha256(raw[:policy['receipt_prefix_bytes']]).hexdigest()!=policy['receipt_prefix_sha256']:raise RuntimeError('Quarantine receipt prefix changed')
        rows=[json.loads(line) for line in raw.splitlines() if line.strip()]
        reserved=[r for r in rows if r.get('type')=='reserved'];settled=[r for r in rows if r.get('type')=='settled'];unknown=[r for r in rows if r.get('type')=='unknown']
        approved={policy['request_id']}
        if len(unknown)!=1 or {r['request_id'] for r in unknown}!=approved:raise RuntimeError('Additional or changed unknown cannot resume')
        unknown_line=next(line for line in raw.splitlines(keepends=True) if json.loads(line).get('type')=='unknown')
        if hashlib.sha256(unknown_line).hexdigest()!=policy['unknown_receipt_sha256'] or unknown[0]['trial_id']!=policy['trial_id']:raise RuntimeError('Unknown receipt changed')
        rs={r['request_id'] for r in reserved};ss={r['request_id'] for r in settled}
        if len(rs)!=len(reserved) or len(ss)!=len(settled) or ss&approved or rs!=ss|approved:raise RuntimeError('Quarantine request reconciliation failed')
        actual=sum((Decimal(str(r['estimated_peak_usd'])) for r in settled),Decimal(0))
        if actual!=Decimal(str(old['settled_peak_usd'])) or actual+RESERVATION>self.limit or old['sent_count']!=len(reserved) or old['complete_count']!=len(settled) or old['unknown_count']!=1 or Decimal(str(old['reserved_peak_usd']))!=RESERVATION or old['active_request_count']!=0 or Decimal(str(old['budget_usd']))!=self.limit or not old['stopped']:raise RuntimeError('Quarantine ledger reconciliation failed')
        manifest=json.loads((self.root/'manifest.json').read_text(encoding='utf-8'))
        all_codex={t['trial_id'] for t in manifest['trials'] if t['harness']=='codex'}
        if policy.get('blocked_harnesses')!=['codex'] or len(policy.get('blocked_trial_ids',[]))!=30 or set(policy['blocked_trial_ids'])!=all_codex:raise RuntimeError('Codex arm must remain held')
        prefix_rows=[json.loads(line) for line in raw[:policy['receipt_prefix_bytes']].splitlines() if line.strip()]
        frozen_paid={r['trial_id'] for r in prefix_rows if r.get('type')=='reserved'}
        # The frozen base8 are pinned by policy and the source prefix; later paid IDs also stay blocked.
        paid={r['trial_id'] for r in reserved}
        if set(policy['paid_identity_blocklist'])!=frozen_paid or len(policy['paid_identity_blocklist'])!=8:raise RuntimeError('Paid identity blocklist changed')
        self.settled=actual;self.sent_count=len(reserved);self.complete_count=len(settled);self.unknown_count=1
        self.quarantined_tickets=approved;self.unknown_tickets=set(approved);self.pending={policy['request_id']:RESERVATION}
        self.blocked_trials=set(policy['blocked_trial_ids'])|paid

    def snapshot(self):
        with self.lock:
            frozen=sum((self.pending[t] for t in self.quarantined_tickets),Decimal(0))
            orphan=sum((self.pending[t] for t in self.orphan_tickets),Decimal(0))
            return dict(budget_usd=float(self.limit),settled_peak_usd=float(self.settled),
                        reserved_peak_usd=float(sum(self.pending.values(),Decimal(0))),
                        frozen_unknown_peak_usd=float(frozen),quarantined_unknown_count=len(self.quarantined_tickets),
                        orphan_count=len(self.orphan_tickets),quarantined_orphan_count=len(self.orphan_tickets),
                        frozen_risk_count=len(self.quarantined_tickets|self.orphan_tickets),
                        frozen_orphan_peak_usd=float(orphan),frozen_risk_peak_usd=float(frozen+orphan),
                        active_reserved_peak_usd=float(sum(self.pending.values(),Decimal(0))-frozen-orphan),
                        sent_count=self.sent_count,complete_count=self.complete_count,
                        unknown_count=self.unknown_count,active_request_count=self.sent_count-self.complete_count-self.unknown_count-len(self.orphan_tickets),
                        stopped=self.stopped,stop_reason=self.stop_reason,updated_at=time.time())

    def persist(self):
        atomic_json(self.root/'gateway-ledger.json',self.snapshot())

    def stop(self,reason):
        with self.lock:
            self.stopped=True;self.stop_reason=self.stop_reason or reason;self.persist()

    def reserve(self,trial):
        with self.lock:
            if trial in self.blocked_trials:raise RuntimeError('trial-blocked-by-restricted-recovery')
            if (self.root/'STOP').exists():self.stop('STOP file')
            if self.stopped:raise RuntimeError('batch-stopped')
            if self.settled+sum(self.pending.values(),Decimal(0))+RESERVATION>self.limit:
                self.stop('budget-reservation-limit');raise RuntimeError('budget-reservation-limit')
            ticket=uuid.uuid4().hex;self.pending[ticket]=RESERVATION;self.sent_count+=1;self.persist()
            self.receipt(dict(type='reserved',request_id=ticket,trial_id=trial,reserved_peak_usd=float(RESERVATION)))
            return ticket

    def receipt(self,data):
        with (self.root/'gateway-requests.jsonl').open('a',encoding='utf-8') as handle:
            handle.write(json.dumps(dict(ts=time.time(),**data),ensure_ascii=False)+'\n')

    def unknown(self,ticket,trial,reason):
        with self.lock:
            if ticket not in self.pending or ticket in self.unknown_tickets or ticket in self.orphan_tickets:return
            self.unknown_tickets.add(ticket)
            self.unknown_count+=1;self.stopped=True;self.stop_reason='unknown-usage:'+reason
            self.receipt(dict(type='unknown',request_id=ticket,trial_id=trial,reason=reason,reservation_retained=True))
            self.persist()

    def settle(self,ticket,trial,usage,metadata):
        with self.lock:
            if ticket in self.unknown_tickets or ticket in self.orphan_tickets:return
            inp,out,cache=usage['input_tokens'],usage['output_tokens'],usage.get('billing_cache_tokens',usage['cache_tokens'])
            if inp<0 or out<0 or cache<0 or cache>inp or inp>INPUT_MAX or out>OUTPUT_MAX:
                self.unknown(ticket,trial,'usage-outside-platform-bounds');return
            # Conservative 2026-11-02 official peak prices, USD per million tokens.
            cost=(Decimal(inp-cache)*Decimal('1.32')+Decimal(cache)*Decimal('.044')+Decimal(out)*Decimal('3.96'))/Decimal(1000000)
            if cost>self.pending[ticket]:
                self.unknown(ticket,trial,'reservation-contract-breach');return
            self.pending.pop(ticket);self.settled+=cost;self.complete_count+=1
            self.receipt(dict(type='settled',request_id=ticket,trial_id=trial,usage=usage,estimated_peak_usd=float(cost),**metadata))
            self.persist()


class UsageCollector:
    def __init__(self,anthropic=False):
        self.anthropic=anthropic;self.values={};self.response_model=None;self.response_id=None
        self.responses=False;self.final_response_usage=None
        self.terminal_seen=False;self.final_output_seen=False;self.terminal_event=None;self.contract_error=None
    def observe(self,value):
        if not isinstance(value,dict):return
        if str(value.get('type','')).startswith('response.'):self.responses=True
        if value.get('type') in {'response.completed','response.incomplete','message_stop'}:
            self.terminal_seen=True;self.terminal_event=value['type']
        if value.get('type') in {'response.completed','response.incomplete'}:
            usage=(value.get('response')or{}).get('usage')
            self.final_response_usage=usage if isinstance(usage,dict) and usage.get('input_tokens') is not None and usage.get('output_tokens') is not None else None
        if value.get('type')=='message_delta' and (value.get('usage')or{}).get('output_tokens') is not None:self.final_output_seen=True
        obj=value.get('response',value.get('message',value))
        if isinstance(obj,dict):
            self.response_model=obj.get('model',self.response_model);self.response_id=obj.get('id',self.response_id)
            usage=obj.get('usage') or value.get('usage')
            if isinstance(usage,dict):self.values.update({k:v for k,v in usage.items() if v is not None})
    def normalized(self,stream=False):
        if stream and (not self.terminal_seen or (self.anthropic and not self.final_output_seen)):return None
        if stream and self.responses and (self.terminal_event not in {'response.completed','response.incomplete'} or self.final_response_usage is None):
            self.contract_error='missing-response-terminal-usage';return None
        u=self.final_response_usage if stream and self.responses else self.values
        if self.anthropic:
            if 'input_tokens' not in u or 'output_tokens' not in u:return None
            if int(u.get('cache_creation_input_tokens',0))!=0:
                self.contract_error='anthropic-cache-creation-contract-violation';return None
            cache=int(u.get('cache_read_input_tokens',0))
            observed=cache if any(k in u for k in ['cache_read_input_tokens','cache_creation_input_tokens']) else None
            return dict(input_tokens=int(u['input_tokens'])+cache,output_tokens=int(u['output_tokens']),cache_tokens=observed,billing_cache_tokens=cache,
                        anthropic_input_tokens=u['input_tokens'],cache_read_input_tokens=u.get('cache_read_input_tokens'),cache_creation_input_tokens=u.get('cache_creation_input_tokens'),
                        cache_basis='Anthropic protocol cache buckets; omitted buckets mean no cache reported')
        inp=u.get('prompt_tokens',u.get('input_tokens'));out=u.get('completion_tokens',u.get('output_tokens'))
        if inp is None or out is None:return None
        details=u.get('prompt_tokens_details') or u.get('input_tokens_details') or {}
        cache=u.get('prompt_cache_hit_tokens',details.get('cached_tokens'))
        return dict(reasoning_tokens=(u.get('output_tokens_details') or u.get('completion_tokens_details') or {}).get('reasoning_tokens'),input_tokens=int(inp),output_tokens=int(out),cache_tokens=int(cache) if cache is not None else None,billing_cache_tokens=int(cache) if cache is not None else 0,
                    cache_basis='provider observed' if cache is not None else 'cache unavailable; all input conservatively billed as miss')


def validate_payload(path,payload,mode,output_limit=32768):
    if path not in ALLOWED_PATHS:raise ValueError('endpoint-not-allowed')
    if payload.get('model')!='deepseek-v4-pro':raise ValueError('model-not-authorized')
    if mode not in {'normal','thinking-high'}:raise ValueError('unregistered-mode')
    enabled = mode == 'thinking-high'
    if path.endswith('/responses'):
        reasoning=payload.get('reasoning') or {}
        if not isinstance(reasoning,dict):raise ValueError('invalid-reasoning-object')
        payload['reasoning']=dict(reasoning,effort='high' if enabled else 'none')
        payload['max_output_tokens']=output_limit
    else:
        payload['thinking']={'type':'enabled' if enabled else 'disabled'}
        if path.startswith('/anthropic/'):
            payload.pop('reasoning_effort',None)
            payload['output_config']=dict(payload.get('output_config') or {},effort='high' if enabled else 'none')
            if not enabled:payload.pop('output_config',None)
        elif enabled:payload['reasoning_effort']='high'
        else:payload.pop('reasoning_effort',None)
        payload['max_tokens']=output_limit
    choice=payload.get('tool_choice')
    if isinstance(choice,dict) and choice.get('type') not in {None,'auto','any','none','tool','function','custom'}:
        raise ValueError('server-tool-choice-not-authorized')
    if any(payload.get(k) for k in ['web_search_options','enable_search','web_search','web_fetch']):
        raise ValueError('server-tool-option-not-authorized')
    count=[0]
    def validate_tools(tools,depth=1):
        if not isinstance(tools,list) or depth>4:raise ValueError('tool-schema-depth-or-list-invalid')
        for tool in tools:
            count[0]+=1
            if count[0]>512 or not isinstance(tool,dict):raise ValueError('tool-schema-size-or-object-invalid')
            kind=tool.get('type')
            if kind=='namespace':
                if not isinstance(tool.get('name'),str) or not tool['name'] or not isinstance(tool.get('tools'),list) or not tool['tools']:
                    raise ValueError('namespace-schema-invalid')
                validate_tools(tool['tools'],depth+1)
            elif kind in {'function','custom'}:
                detail=tool.get('function') or {}
                if not isinstance(detail,dict):raise ValueError('client-tool-schema-invalid')
                name=tool.get('name') or detail.get('name')
                if not isinstance(name,str) or not name:raise ValueError('client-tool-name-invalid')
            elif kind is None:
                if depth!=1 or not tool.get('name') or not isinstance(tool.get('input_schema'),dict):raise ValueError('unrecognized-tool-contract')
            elif kind=='web_search':raise ValueError('server-search-not-in-this-study')
            else:raise ValueError('server-tools-not-authorized')
    validate_tools(payload.get('tools',[]) if payload.get('tools') is not None else [])
    # Usage in Chat streaming is required for settlement, but the requested token caps are not trusted.
    if path.endswith('/chat/completions') and payload.get('stream'):
        payload['stream_options']=dict(payload.get('stream_options') or {},include_usage=True)
    return payload


def redacted_request_observation(path, payload, raw):
    """Actual gateway egress intent; hashes and names only, never prompt or keys."""
    def digest(value):
        packed=json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),default=str).encode('utf-8')
        return hashlib.sha256(packed).hexdigest()
    tools=[]
    def visit(items,prefix=''):
        for tool in items:
            if not isinstance(tool,dict):continue
            if tool.get('type')=='namespace':
                visit(tool.get('tools') or [],prefix+str(tool.get('name'))+'.')
                continue
            detail=tool.get('function') if isinstance(tool.get('function'),dict) else tool
            tools.append(dict(type=tool.get('type') or 'anthropic-client-tool',name=prefix+str(detail.get('name')),schema_sha256=digest(tool)))
    visit(payload.get('tools') or [])
    prompts=[]
    for field in ('instructions','system'):
        if field in payload:
            prompts.append(dict(source=field,sha256=digest(payload[field])))
    messages=payload.get('messages')
    if not isinstance(messages,list):
        messages=payload.get('input') if isinstance(payload.get('input'),list) else []
    for index,item in enumerate(messages):
        if isinstance(item,dict) and item.get('role') in ('system','developer'):
            prompts.append(dict(source='message',index=index,role=item['role'],sha256=digest(item.get('content'))))
    # Text hashes permit exact native inbox -> later model input matching without
    # storing prompt content. Presence is not proof the model understood the result.
    text_hashes=[];line_hashes=[]
    def text_leaves(value):
        if isinstance(value,str):
            text_hashes.append(hashlib.sha256(value.encode()).hexdigest());line_hashes.extend(hashlib.sha256(line.strip().encode()).hexdigest() for line in value.splitlines() if line.strip())
        elif isinstance(value,list):
            for v in value:text_leaves(v)
        elif isinstance(value,dict):
            for k in ('text','content'):
                if k in value:text_leaves(value[k])
    for item in messages:
        if isinstance(item,dict):text_leaves(item.get('content'))
    packed=json.dumps(payload,ensure_ascii=False)
    policies={}
    for label in ['common','single','guided']:
        p=Path(__file__).resolve().parent/(label+'.txt')
        if p.exists():
            v=p.read_text()
            policies[label]=dict(sha256=hashlib.sha256(v.encode()).hexdigest(),exact_text_present=v in packed or json.dumps(v,ensure_ascii=False)[1:-1] in packed)
    record=next((t for t in payload.get('tools',[]) if t.get('name')=='record_delegation_decision'),None)
    record_props=(record or {}).get('input_schema',{}).get('properties',{})
    return dict(schema='gateway-actual-request-observation/2',boundary='gateway-egress-before-upstream-acceptance',
                path=path,model=payload.get('model'),request_sha256=hashlib.sha256(raw).hexdigest(),
                tools_status='observed' if 'tools' in payload else 'omitted-by-client',
                tools=tools,tool_count=len(tools),prompt_fingerprints=prompts,tool_choice=payload.get('tool_choice'),
                checkpoint_context_bound=(bool(record) and 'checkpoint_id' not in record_props and 'evidence_refs' not in record_props and 'R3_RUNTIME_CONTEXT_BOUND' in record.get('description','') and {'decision','reason_code','brief_reason'}<=set(record.get('input_schema',{}).get('required',[]))) if record else None,
                checkpoint_schema_bound=(bool(record_props.get('checkpoint_id',{}).get('enum')) and bool(record_props.get('evidence_refs',{}).get('items',{}).get('enum'))) if record else None,
                request_kind=('delegation_decision' if [t['name'] for t in tools]==['record_delegation_decision'] else ('reference_handoff' if [t['name'] for t in tools]==['spawn_teammate'] else 'native_business_or_auxiliary')),
                thinking_type=(payload.get('thinking') or {}).get('type') if isinstance(payload.get('thinking'),dict) else None,
                reasoning_effort=((payload.get('reasoning') or {}).get('effort') or (payload.get('output_config') or {}).get('effort') or payload.get('reasoning_effort')),
                message_list_sha256=digest(messages),message_count=len(messages),message_text_sha256=sorted(set(text_hashes)),message_line_sha256=sorted(set(line_hashes)),study_policies=policies,
                permission_evidence='unavailable-at-gateway',raw_prompt_stored=False,authorization_headers_stored=False,
                controlled_single_present='Controlled single-agent execution arm (S):' in json.dumps(payload),controlled_multi_present='Controlled useful multi-agent execution arm (M):' in json.dumps(payload),state_triggered_policy_present='State-triggered delegation policy (root coordinator only):' in json.dumps(payload),optional_reminder_present='Native multi-agent delegation is available for this task.' in json.dumps(payload),
                codex_optional_permission_present='Creating sub-agents is not required' in json.dumps(payload),
                guided_rationale_instruction_present='Optional structure-guided delegation' in json.dumps(payload),
                explicit_delegation_instruction_present='Delegate at least two meaningful pieces of actual work to distinct subordinate agents' in json.dumps(payload),
                explicit_only_guard_present=any(s in json.dumps(payload) for s in ('Do not spawn sub-agents unless','Do not spawn subagents unless')))


class GatewayServer(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,address,budget,key,master,upstream='https://api.deepseek.com'):
        super().__init__(address,Handler);self.budget=budget;self.key=key;self.master=master;self.upstream=upstream
        self.active_trials=set();self.accepting_requests=True;self.trial_modes={}
        self.request_gate=HttpRequestGate(4,self.budget.lock,self.request_permitted,self.gate_event)
    def request_permitted(self,trial):
        return (self.accepting_requests and trial in self.active_trials and not self.budget.stopped
                and not (self.budget.root/'STOP').exists())
    def gate_event(self,row):
        try:self.budget.receipt(row)
        except Exception:
            # Audit I/O failure stops new sends; never abort an existing usage drain.
            self.budget.stopped=True;self.accepting_requests=False
            try:self.budget.stop('http-slot-audit-persist-failed')
            except Exception:pass
    def activate(self,trial):
        with self.budget.lock:
            if not self.accepting_requests:raise RuntimeError('Gateway admission already closed')
            self.active_trials.add(trial)
    def deactivate(self,trial):
        with self.budget.lock:
            self.active_trials.discard(trial);self.request_gate.notify()
    def close_admission(self):
        with self.budget.lock:
            self.accepting_requests=False;self.active_trials.clear();self.request_gate.close()


class Handler(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    def log_message(self,*args):pass
    def answer(self,code,value):
        raw=json.dumps(value).encode();self.send_response(code);self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(raw)));self.send_header('Connection','close');self.end_headers()
        try:self.wfile.write(raw)
        except (BrokenPipeError,ConnectionResetError):pass
        self.close_connection=True
    def do_GET(self):
        if self.path=='/health':self.answer(200,dict(ok=True,**self.server.budget.snapshot(),request_gate=self.server.request_gate.snapshot()))
        else:self.answer(404,{'error':'endpoint-not-allowed'})
    def do_POST(self):
        header=self.headers.get('Authorization','')
        token=header[7:] if header.startswith('Bearer ') else self.headers.get('x-api-key','')
        prefix=self.server.master+':'
        if not token.startswith(prefix):self.answer(401,{'error':'local-gateway-auth-required'});return
        trial=token[len(prefix):]
        if not trial or len(trial)>200:self.answer(401,{'error':'invalid-trial-identity'});return
        with self.server.budget.lock:
            permitted=self.server.accepting_requests and trial in self.server.active_trials
        if not permitted:self.answer(403,{'error':'trial-not-active-or-authorized'});return
        length=int(self.headers.get('Content-Length','0'))
        if not 0<length<16*1024*1024:self.answer(413,{'error':'request-size-limit'});return
        raw_payload=None
        try:
            raw_payload=json.loads(self.rfile.read(length))
            original = raw_payload.get('thinking') if isinstance(raw_payload,dict) else None
            payload=validate_payload(self.path,raw_payload,self.server.trial_modes[trial],self.server.budget.allowed[trial]['max_output_tokens'])
            # Registered native root tool is the sole runtime-approved schema.
            # DeepSeek Messages supports named client tools with thinking disabled.
            # This transport choice is an explicit research intervention, not an
            # undocumented native CLI setting. The separately registered
            # reference-assigned handoff also names the real spawn tool below;
            # no assistant response or child event is fabricated.
            if self.path=='/anthropic/v1/messages' and [t.get('name') for t in payload.get('tools',[])]==['record_delegation_decision']:
                payload['tool_choice']={'type':'tool','name':'record_delegation_decision'}
            if self.path=='/anthropic/v1/messages' and [t.get('name') for t in payload.get('tools',[])]==['spawn_teammate']:
                payload['tool_choice']={'type':'tool','name':'spawn_teammate'}
            if self.path.startswith('/anthropic/') and original not in (None, {'type':'disabled'}):
                with self.server.budget.lock:
                    self.server.budget.receipt(dict(type='mode-normalized-local',trial_id=trial,path=self.path,
                        original_thinking_type=original.get('type') if isinstance(original,dict) else type(original).__name__,
                        upstream_thinking_type=payload['thinking']['type'],content_stored=False))
        except (ValueError,TypeError,AttributeError) as error:
            reason=str(error) if isinstance(error,ValueError) and not isinstance(error,json.JSONDecodeError) else 'invalid-json-or-tool-schema'
            tool_types=[str(t.get('type')) for t in (raw_payload.get('tools') or []) if isinstance(t,dict)] if isinstance(raw_payload,dict) and isinstance(raw_payload.get('tools'),list) else []
            with self.server.budget.lock:self.server.budget.receipt(dict(type='rejected-local',trial_id=trial,path=self.path,rejection_reason=reason,tool_types=tool_types[:64],tool_count=len(tool_types)))
            self.answer(400,{'error':'request-contract-not-authorized'});return
        try:slot=self.server.request_gate.acquire(trial)
        except RequestGateClosed:
            self.answer(503,{'error':'local-http-queue-stopped-no-upstream-send'});return
        try:self.forward_with_slot(trial,payload,slot)
        finally:slot.release()

    def forward_with_slot(self,trial,payload,slot):
        raw=json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode('utf-8')
        try:
            with self.server.budget.lock:
                if not self.server.request_permitted(trial):raise RuntimeError('gateway-draining-no-new-requests')
                ticket=self.server.budget.reserve(trial,payload_bytes=len(raw),output_limit=payload.get('max_tokens',32768));slot.request_id=ticket
        except RuntimeError:self.answer(429,{'error':'batch-budget-gate-stopped'});return
        raw=json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode('utf-8')
        headers={'Content-Type':'application/json','Accept-Encoding':'identity','Authorization':'Bearer '+self.server.key,'x-api-key':self.server.key,
                 'anthropic-version':self.headers.get('anthropic-version','2023-06-01')}
        if self.headers.get('User-Agent'):headers['User-Agent']=self.headers['User-Agent']
        if self.headers.get('anthropic-beta'):headers['anthropic-beta']=self.headers['anthropic-beta']
        request=urllib.request.Request(self.server.upstream+self.path,data=raw,headers=headers,method='POST')
        collector=UsageCollector(anthropic=self.path.startswith('/anthropic/'));started=time.time()
        collector.responses=self.path.endswith('/responses')
        upstream=None
        try:
            with self.server.budget.lock:
                observation=redacted_request_observation(self.path,payload,raw)
                observation['tool_results']=[dict(tool_call_id=m.get('tool_call_id'),content_sha256=hashlib.sha256((m.get('content') if isinstance(m.get('content'),str) else json.dumps(m.get('content'),sort_keys=True)).encode()).hexdigest()) for m in payload.get('messages',[]) if isinstance(m,dict) and m.get('role')=='tool']
                self.server.gate_event(dict(type='request-observation',request_id=ticket,trial_id=trial,**observation))
                self.server.gate_event(dict(type='http-request-dispatch',gate_schema='http-inflight-gate/1',slot_id=slot.slot_id,request_id=ticket,trial_id=trial,capacity=4))
                if self.server.budget.stopped:raise RuntimeError('http-slot-audit-persist-failed-before-send')
            upstream=urllib.request.urlopen(request,timeout=600)
            content_type=upstream.headers.get('Content-Type','application/json')
            if 'text/event-stream' in content_type:
                client_connected=True
                try:
                    self.send_response(upstream.status);self.send_header('Content-Type',content_type)
                    self.send_header('Cache-Control','no-cache');self.send_header('Connection','close');self.end_headers()
                except (BrokenPipeError,ConnectionResetError):client_connected=False
                self.close_connection=True
                while True:
                    line=upstream.readline()
                    if not line:break
                    if line.startswith(b'data:'):
                        body=line[5:].strip()
                        if body==b'[DONE]':
                            if not collector.anthropic and not collector.responses:collector.terminal_seen=True;collector.terminal_event='[DONE]'
                        elif body:
                            try:collector.observe(json.loads(body))
                            except (ValueError,TypeError):pass
                    if client_connected:
                        try:self.wfile.write(line);self.wfile.flush()
                        except (BrokenPipeError,ConnectionResetError):client_connected=False
            else:
                response=upstream.read()
                try:collector.observe(json.loads(response))
                except (ValueError,TypeError):pass
                self.close_connection=True
                try:
                    self.send_response(upstream.status);self.send_header('Content-Type',content_type)
                    self.send_header('Content-Length',str(len(response)));self.send_header('Connection','close');self.end_headers()
                    self.wfile.write(response)
                except (BrokenPipeError,ConnectionResetError):pass
            upstream.close()
            usage=collector.normalized(stream='text/event-stream' in content_type)
            if usage is None:self.server.budget.unknown(ticket,trial,collector.contract_error or 'missing-final-input-output')
            else:self.server.budget.settle(ticket,trial,usage,dict(path=self.path,requested_model=payload['model'],returned_model=collector.response_model,
                      thinking_type=(payload.get('thinking') or {}).get('type') if not self.path.endswith('/responses') else (payload.get('reasoning') or {}).get('effort'),reasoning_effort=(payload.get('reasoning') or {}).get('effort') if self.path.endswith('/responses') else (payload.get('output_config') or {}).get('effort',payload.get('reasoning_effort')),
                      provider_request_id=collector.response_id,request_sha256=hashlib.sha256(raw).hexdigest(),request_bytes=len(raw),elapsed_sec=time.time()-started,
                      streaming='text/event-stream' in content_type,protocol='anthropic' if collector.anthropic else ('responses' if self.path.endswith('/responses') else 'chat'),
                      terminal_verified=True,terminal_event=collector.terminal_event or 'non_stream_complete'))
        except urllib.error.HTTPError as error:
            self.server.budget.unknown(ticket,trial,'upstream-http-'+str(error.code))
            try:diagnostic=safe_error_details(error.read(65536),[self.server.key,self.server.master,self.server.master+':'+trial])
            except Exception:diagnostic={'provider_error_message':'Error body unavailable','raw_error_body_stored':False}
            finally:error.close()
            with self.server.budget.lock:self.server.budget.receipt(dict(type='upstream-error-diagnostic',request_id=ticket,trial_id=trial,status=error.code,**diagnostic))
            self.answer(error.code,{'error':'upstream-http-error','status':error.code,'diagnostic':diagnostic})
        except Exception as error:
            self.server.budget.unknown(ticket,trial,'transport-'+type(error).__name__)
            self.answer(502,{'error':'upstream-transport-failed'})
        finally:
            if upstream is not None:upstream.close()
