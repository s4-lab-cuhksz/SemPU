"""Text/tool protocol translation. No requests, no hidden nudges, no tool execution.

Responses/Anthropic remain client protocols; upstream is always GLM Chat low.
Buffering is explicitly reported; server heartbeat avoids a client idle timeout.
Agent messages use Codex 0.164's native plaintext argument marker. This module
is stateless: it does not guess, decrypt, or cache opaque inter-agent payloads.
"""
import copy, hashlib, json, time, uuid

def identifier(prefix):return prefix+'_'+uuid.uuid4().hex
def packed(x):return json.dumps(x,ensure_ascii=False,separators=(',',':'))
def text_content(value):
    if value is None:return ''
    if isinstance(value,str):return value
    if not isinstance(value,list):raise ValueError('unsupported-content-object')
    texts=[]
    for p in value:
        if p.get('type') in {'input_text','output_text','text'}:texts.append(p.get('text',''))
        elif p.get('type')=='refusal':texts.append(p.get('refusal',''))
        else:raise ValueError('unsupported-content-type:'+str(p.get('type')))
    return '\n'.join(texts)

def tool_registry(tools,protocol):
    converted=[];registry={}
    def add(rows,ns=''):
        for tool in rows or []:
            kind=tool.get('type')
            if kind=='namespace':
                add(tool.get('tools'),(ns+'__' if ns else '')+tool['name']);continue
            if kind=='function' or (protocol=='anthropic' and kind is None):
                d=tool.get('function') or tool;name=d['name'];form='function'
                parameters=d.get('parameters',d.get('input_schema',{'type':'object','properties':{}}))
            elif kind=='custom':
                d=tool;name=d['name'];form='custom'
                parameters={'type':'object','properties':{'input':{'type':'string','description':'Raw input for the original custom tool.'}},'required':['input'],'additionalProperties':False}
            else:raise ValueError('unsupported-tool:'+str(kind))
            full=(ns+'__' if ns else '')+name
            if len(full)>64:full='tool_'+hashlib.sha256(full.encode()).hexdigest()[:32]
            if full in registry:raise ValueError('duplicate-tool-mapping')
            registry[full]={'name':name,'namespace':ns.replace('__','.'),'type':form,'original':copy.deepcopy(tool)}
            converted.append({'type':'function','function':{'name':full,'description':d.get('description',''),'parameters':parameters}})
    add(tools)
    return converted,registry

def mapped_name(item,registry):
    name=item['name'];ns=item.get('namespace','')
    matches=[k for k,v in registry.items() if (v['name']==name and (not ns or v['namespace']==ns)) or ((v['namespace']+'.' if v['namespace'] else '')+v['name']==name)]
    if len(matches)==1:return matches[0]
    if name in registry:return name
    # Historical calls can be absent from a dynamically changed current tool set.
    if ns:return ns.replace('.','__')+'__'+name
    return name.replace('.','__')

def agent_message_text(item):
    """Represent a native inter-agent message as an attributed Chat user message.

    Keep it in sequence and below developer/system authority. The Codex-provided
    body already carries NEW_TASK/MESSAGE/FINAL_ANSWER semantics. Encode identity
    fields as JSON so embedded line breaks cannot forge another identity header.
    """
    for field in ('author', 'recipient'):
        if not isinstance(item.get(field), str) or not item[field]:
            raise ValueError('invalid-agent-message-' + field)
    parts = item.get('content')
    if not isinstance(parts, list) or not parts:
        raise ValueError('invalid-agent-message-content')
    for part in parts:
        if not isinstance(part, dict):
            raise ValueError('invalid-agent-message-content-part')
        if part.get('type') == 'encrypted_content':
            raise ValueError('opaque-agent-message-not-supported:restart-with-plaintext-bridge')
        if part.get('type') != 'input_text' or not isinstance(part.get('text'), str):
            raise ValueError('unsupported-agent-message-content-type:' + str(part.get('type')))
    identity = packed({'author': item['author'], 'recipient': item['recipient']})
    # Concatenation preserves Codex's split header/payload exactly, including blanks.
    return '[Codex agent message ' + identity + ']\n' + ''.join(p['text'] for p in parts)

def responses_messages(payload,registry):
    out=[]
    if payload.get('instructions'):out.append({'role':'system','content':payload['instructions']})
    source=payload.get('input',[])
    if isinstance(source,str):return out+[{'role':'user','content':source}]
    pending_reasoning=''
    for item in source:
        kind=item.get('type','message' if 'role' in item else None)
        if kind=='reasoning':
            pending_reasoning+='\n'.join(x.get('text','') for x in item.get('summary',[]))
            continue
        if kind=='agent_message':
            out.append({'role':'user','content':agent_message_text(item)})
        elif kind=='message':
            role=item.get('role','user');role='system' if role=='developer' else role
            msg={'role':role,'content':text_content(item.get('content'))}
            if role=='assistant' and pending_reasoning:msg['reasoning_content']=pending_reasoning;pending_reasoning=''
            out.append(msg)
        elif kind in {'function_call','custom_tool_call'}:
            name=mapped_name(item,registry)
            args=item.get('arguments','{}') if kind=='function_call' else packed({'input':item.get('input','')})
            call={'id':item.get('call_id') or item.get('id'),'type':'function','function':{'name':name,'arguments':args}}
            if out and out[-1]['role']=='assistant':msg=out[-1]
            else:msg={'role':'assistant','content':None};out.append(msg)
            msg.setdefault('tool_calls',[]).append(call)
            if pending_reasoning:msg['reasoning_content']=pending_reasoning;pending_reasoning=''
        elif kind in {'function_call_output','custom_tool_call_output'}:
            out.append({'role':'tool','tool_call_id':item['call_id'],'content':text_content(item.get('output'))})
        else:raise ValueError('unsupported-responses-input:'+str(kind))
    return out

def anthropic_messages(payload,registry):
    out=[]
    if payload.get('system'):out.append({'role':'system','content':text_content(payload['system'])})
    for item in payload.get('messages',[]):
        role=item['role'];content=item.get('content','')
        if isinstance(content,str):out.append({'role':role,'content':content});continue
        if role=='assistant':
            msg={'role':'assistant','content':''};texts=[];reasoning=[];calls=[]
            for p in content:
                kind=p.get('type')
                if kind=='text':texts.append(p.get('text',''))
                elif kind=='thinking':reasoning.append(p.get('thinking',''))
                elif kind=='tool_use':calls.append({'id':p['id'],'type':'function','function':{'name':mapped_name(p,registry),'arguments':packed(p.get('input',{}))}})
                else:raise ValueError('unsupported-anthropic-assistant-block:'+str(kind))
            msg['content']='\n'.join(texts) or None
            if calls:msg['tool_calls']=calls
            if reasoning:msg['reasoning_content']='\n'.join(reasoning)
            out.append(msg)
        else:
            texts=[]
            for p in content:
                if p.get('type')=='tool_result':out.append({'role':'tool','tool_call_id':p['tool_use_id'],'content':text_content(p.get('content'))})
                elif p.get('type')=='text':texts.append(p.get('text',''))
                else:raise ValueError('unsupported-anthropic-user-block:'+str(p.get('type')))
            if texts:out.append({'role':'user','content':'\n'.join(texts)})
    return out

def to_chat(payload,protocol):
    if payload.get('model')!='glm-5.3':raise ValueError('unregistered-model')
    if protocol=='chat':
        result=copy.deepcopy(payload);registry={}
        tools=payload.get('tools') or []
        for t in tools:
            if t.get('type')!='function':raise ValueError('chat-server-tool-not-authorized')
    else:
        tools,registry=tool_registry(payload.get('tools'),protocol)
        messages=responses_messages(payload,registry) if protocol=='responses' else anthropic_messages(payload,registry)
        result={'model':'glm-5.3','messages':messages}
        for k in ['temperature','top_p','stop']:
            if k in payload:result[k]=copy.deepcopy(payload[k])
        if tools:result['tools']=tools
        choice=payload.get('tool_choice','auto')
        if isinstance(choice,dict):
            typ=choice.get('type')
            if typ=='tool':choice={'type':'function','function':{'name':mapped_name(choice,registry)}}
            elif typ=='any':choice='required'
            elif typ in {'auto','none'}:choice=typ
            elif typ=='function':choice={'type':'function','function':{'name':mapped_name(choice,registry)}}
            else:raise ValueError('unsupported-tool-choice')
        if tools:result['tool_choice']=choice
        result['max_tokens']=payload.get('max_output_tokens',payload.get('max_tokens',65536))
    if any(result.get(x) for x in ['enable_search','web_search','web_search_options']):raise ValueError('server-tools-not-authorized')
    cap=result.pop('max_completion_tokens',result.get('max_tokens',65536))
    result['max_tokens']=min(int(cap),131072)
    result['thinking']={'type':'enabled'};result['reasoning_effort']='low'
    result.pop('output_config',None);result.pop('reasoning',None)
    result['stream']=True;result['stream_options']={'include_usage':True};result['tool_stream']=True
    return result,registry

class ChatCollector:
    def __init__(self):
        self.usage=None;self.text='';self.reasoning='';self.calls={};self.model=None;self.id=None;self.finish=None;self.done=False
    def observe(self,x):
        if not isinstance(x,dict):return
        if x.get('error'):raise ValueError('provider-error-event')
        self.model=x.get('model',self.model);self.id=x.get('id',self.id)
        if isinstance(x.get('usage'),dict):self.usage=x['usage']
        for c in x.get('choices') or []:
            if c.get('index',0)!=0:raise ValueError('multiple-choice-not-supported')
            if c.get('finish_reason'):self.finish=c['finish_reason']
            d=c.get('delta') or c.get('message') or {}
            self.text+=d.get('content') or '';self.reasoning+=d.get('reasoning_content') or ''
            for t in d.get('tool_calls') or []:
                v=self.calls.setdefault(t.get('index',len(self.calls)),{'id':'','type':'function','function':{'name':'','arguments':''}})
                if t.get('id'):v['id']=t['id']
                for k in ['name','arguments']:
                    if (t.get('function') or {}).get(k):v['function'][k]+=t['function'][k]
    def message(self):
        m={'role':'assistant','content':self.text or None,'reasoning_content':self.reasoning}
        if self.calls:m['tool_calls']=[self.calls[k] for k in sorted(self.calls)]
        return m
    def normalized(self):
        u=self.usage or {}
        if not self.done or not self.finish or any(type(u.get(k)) is not int for k in ['prompt_tokens','completion_tokens']):return None
        details=u.get('prompt_tokens_details') or {};outdetails=u.get('completion_tokens_details') or {}
        cached=details.get('cached_tokens',u.get('prompt_cache_hit_tokens'))
        result={'input_tokens':u['prompt_tokens'],'output_tokens':u['completion_tokens'],'cache_tokens':cached,'reasoning_tokens':outdetails.get('reasoning_tokens'),'cache_observed':cached is not None,'reasoning_content_observed':bool(self.reasoning),'raw_usage':u}
        if min(result['input_tokens'],result['output_tokens'])<0 or (cached is not None and not 0<=cached<=result['input_tokens']):raise ValueError('invalid-usage-range')
        return result

def output_response(col,registry):
    output=[]
    if col.reasoning:output.append({'id':identifier('rs'),'type':'reasoning','summary':[{'type':'summary_text','text':col.reasoning}]})
    for call in col.message().get('tool_calls',[]):
        fn=call['function'];meta=registry.get(fn['name'])
        if meta is None:raise ValueError('model-returned-unoffered-tool')
        item={'id':identifier('fc'),'type':'function_call','status':'completed','call_id':call['id'],'name':meta['name'],'arguments':fn['arguments']}
        if meta['namespace']:item['namespace']=meta['namespace']
        # Chat upstream arguments are plaintext. An explicit empty list selects
        # ToolCallSource::DirectPlaintextMessage in Codex 0.164's collaboration
        # router. Omitting the field incorrectly labels the task as ciphertext.
        if meta['namespace']=='collaboration' and meta['name'] in {'spawn_agent','send_message','followup_task'}:
            item['encrypted_function_args']=[]
        if meta['type']=='custom':
            args=json.loads(fn['arguments']);item.pop('arguments');item.update(type='custom_tool_call',input=args['input'])
        output.append(item)
    if col.text:output.append({'id':identifier('msg'),'type':'message','role':'assistant','status':'completed','content':[{'type':'output_text','text':col.text,'annotations':[]}]})
    u=col.normalized();usage={'input_tokens':u['input_tokens'],'output_tokens':u['output_tokens'],'total_tokens':u['input_tokens']+u['output_tokens']}
    if u['cache_tokens'] is not None:usage['input_tokens_details']={'cached_tokens':u['cache_tokens']}
    if u['reasoning_tokens'] is not None:usage['output_tokens_details']={'reasoning_tokens':u['reasoning_tokens']}
    r={'id':identifier('resp'),'object':'response','created_at':int(time.time()),'status':'incomplete' if col.finish=='length' else 'completed','model':col.model,'output':output,'usage':usage,'parallel_tool_calls':True,'tool_choice':'auto','tools':[],'reasoning':{'effort':'low'},'end_turn':not bool(col.calls)}
    if col.finish=='length':r['incomplete_details']={'reason':'max_output_tokens'}
    return r

def responses_events(response):
    start={**response,'status':'in_progress','output':[],'usage':None}
    yield {'type':'response.created','response':start}
    yield {'type':'response.in_progress','response':start}
    for i,item in enumerate(response['output']):
        empty={**item}
        if item['type']=='message':empty['content']=[]
        if item['type']=='function_call':empty['arguments']=''
        if item['type']=='custom_tool_call':empty['input']=''
        yield {'type':'response.output_item.added','output_index':i,'item':empty}
        if item['type']=='function_call':yield {'type':'response.function_call_arguments.delta','item_id':item['id'],'output_index':i,'delta':item['arguments']}
        if item['type']=='custom_tool_call':yield {'type':'response.custom_tool_call_input.delta','item_id':item['id'],'output_index':i,'delta':item['input']}
        if item['type']=='message':
            for j,p in enumerate(item['content']):
                yield {'type':'response.content_part.added','item_id':item['id'],'output_index':i,'content_index':j,'part':{**p,'text':''}}
                yield {'type':'response.output_text.delta','item_id':item['id'],'output_index':i,'content_index':j,'delta':p['text']}
                yield {'type':'response.output_text.done','item_id':item['id'],'output_index':i,'content_index':j,'text':p['text']}
                yield {'type':'response.content_part.done','item_id':item['id'],'output_index':i,'content_index':j,'part':p}
        yield {'type':'response.output_item.done','output_index':i,'item':item}
    yield {'type':'response.'+response['status'],'response':response}

def anthropic_output(col,registry):
    blocks=[]
    if col.reasoning:blocks.append({'type':'thinking','thinking':col.reasoning,'signature':''})
    if col.text:blocks.append({'type':'text','text':col.text})
    for call in col.message().get('tool_calls',[]):
        fn=call['function'];meta=registry[fn['name']]
        blocks.append({'type':'tool_use','id':call['id'],'name':meta['name'],'input':json.loads(fn['arguments'])})
    u=col.normalized();cache=u['cache_tokens'];usage={'input_tokens':u['input_tokens']-(cache or 0),'output_tokens':u['output_tokens']}
    if cache is not None:usage.update(cache_read_input_tokens=cache,cache_creation_input_tokens=0)
    return {'id':identifier('msg'),'type':'message','role':'assistant','model':col.model,'content':blocks,'stop_reason':'max_tokens' if col.finish=='length' else ('tool_use' if col.calls else 'end_turn'),'stop_sequence':None,'usage':usage}

def anthropic_events(message):
    yield {'type':'message_start','message':{**message,'content':[],'stop_reason':None,'usage':{**message['usage'],'output_tokens':0}}}
    for i,block in enumerate(message['content']):
        typ=block['type'];empty={**block}
        if typ=='tool_use':empty['input']={};delta={'type':'input_json_delta','partial_json':packed(block['input'])}
        elif typ=='thinking':empty['thinking']='';delta={'type':'thinking_delta','thinking':block['thinking']}
        else:empty['text']='';delta={'type':'text_delta','text':block['text']}
        yield {'type':'content_block_start','index':i,'content_block':empty}
        yield {'type':'content_block_delta','index':i,'delta':delta}
        yield {'type':'content_block_stop','index':i}
    yield {'type':'message_delta','delta':{'stop_reason':message['stop_reason'],'stop_sequence':None},'usage':{'output_tokens':message['usage']['output_tokens']}}
    yield {'type':'message_stop'}
