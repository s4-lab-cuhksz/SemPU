"""Keep the production DeepSeek Messages route and correlate denied tool calls."""
from contextvars import ContextVar
import gzip
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request


MODEL = 'deepseek-v4-pro'
URL = 'https://api.deepseek.com/anthropic/v1/messages'
RECEIVER = 'sp_local_rejection'
CURRENT = ContextVar('deepseek_messages_request',default=None)
NAME = re.compile(r'[A-Za-z0-9_.:-]{1,80}\Z')
MAX_RESPONSE = 32*1024*1024


def packed(value):
    return json.dumps(value,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()


def hash_value(value):
    return sha256(packed(value)).hexdigest()


def packets(raw):
    result=[]
    for part in re.split(rb'\r?\n\r?\n',raw):
        if not part:
            continue
        data=b'\n'.join(line[5:].lstrip() for line in part.splitlines() if line.startswith(b'data:'))
        try:
            value=json.loads(data) if data else None
        except (ValueError,TypeError):
            value=None
        result.append((part+b'\n\n',value if isinstance(value,dict) else None))
    return result


def event(value):
    return b'event: '+value['type'].encode()+b'\ndata: '+packed(value)+b'\n\n'


def archive(directory,ticket,raw):
    path=directory/'provider-responses'
    path.mkdir(mode=0o700,exist_ok=True)
    with gzip.open(path/(ticket+'.sse.gz'),'wb') as out:
        out.write(raw)


class Response(BytesIO):
    def __init__(self, original, raw):
        super().__init__(raw)
        self.headers=original.headers
        self.status=original.status


class MenuBoundary:
    def __init__(self,directory,stop,terminal_receipt):
        self.directory=Path(directory)
        self.stop=Path(stop)
        self.terminal_receipt=terminal_receipt
        self.lock=threading.Lock()
        self.histories={}
        self.rejections={}

    def record(self,**row):
        with self.lock, (self.directory/'deepseek-provider-events.jsonl').open('ab') as out:
            out.write(packed(dict(row,unix=time.time()))+b'\n')

    def prepare(self,body):
        if body.get('model')!=MODEL or body.get('thinking')!={'type':'disabled'}:
            raise ValueError('DeepSeek model or thinking mode differs from registration')
        payload=dict(body)
        native=(body.get('dsh_session_log') or {}).get('session') or {}
        session=native.get('id') if not native.get('parentSession') else None
        tools=body.get('tools') or []
        names={tool['name'] for tool in tools if tool['name']!=RECEIVER}
        has_receiver=any(tool['name']==RECEIVER for tool in tools)
        if has_receiver:
            payload['tools']=[tool for tool in tools if tool['name']!=RECEIVER]
        choice=body.get('tool_choice')
        kind=choice.get('type') if isinstance(choice,dict) else choice
        forced=choice.get('name') if kind=='tool' else None
        with self.lock:
            history=dict(self.histories.get(session,{}))
        seen=set()
        messages=[]
        for message in payload.get('messages',[]):
            content=message['content']
            if message['role']=='assistant' and isinstance(content,list):
                revised=[]
                for block in content:
                    if block.get('type')=='tool_use':
                        ident=block.get('id')
                        seen.add(ident)
                        if block.get('name')==RECEIVER and ident in history:
                            block=history[ident]
                    revised.append(block)
                message={**message,'content':revised}
            messages.append(message)
        payload['messages']=messages
        eligible=bool(session and names and has_receiver and kind in (None,'auto','any'))
        return payload,session,names,forced,eligible,seen

    @staticmethod
    def stopped_answer(frames,message):
        output=[]
        for raw,data in frames:
            kind=(data or {}).get('type')
            if kind and kind.startswith('content_block_'):
                continue
            if kind=='message_delta':
                output.extend([
                    event({'type':'content_block_start','index':0,'content_block':{'type':'text','text':''}}),
                    event({'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':message}}),
                    event({'type':'content_block_stop','index':0}),
                    event({**data,'delta':{**data['delta'],'stop_reason':'end_turn'}}),
                ])
            else:
                output.append(raw)
        return b''.join(output)

    def rewrite(self,body,raw,ticket,session,names,forced,eligible,seen):
        frames=packets(raw)
        starts,arguments,ended={}, {}, set()
        for _,data in frames:
            if not data:
                continue
            index=data.get('index')
            kind=data.get('type')
            if kind=='content_block_start' and data.get('content_block',{}).get('type')=='tool_use':
                if index in starts:
                    raise ValueError('Duplicate native tool block index')
                starts[index]=data['content_block']
                arguments[index]=[]
            if kind=='content_block_delta' and index in starts and data.get('delta',{}).get('type')=='input_json_delta':
                arguments[index].append(data['delta']['partial_json'])
            if kind=='content_block_stop':
                ended.add(index)
        illegal={i:block for i,block in starts.items() if block['name'] not in names or (forced and block['name']!=forced)}
        if not illegal:
            return raw
        archive(self.directory,ticket,raw)
        terminal=next((data for _,data in reversed(frames) if data),{})
        if terminal.get('type')!='message_stop' or not set(starts)<=ended:
            # Keep the missing terminal visible to accounting and remove partial actions.
            return b''.join(part for part,data in frames if not data or
                            not data['type'].startswith('content_block_'))
        ids=[block.get('id') for block in starts.values()]
        ambiguous=not all(isinstance(x,str) and x.strip() for x in ids) or len(set(ids))!=len(ids) or bool(seen.intersection(ids))
        limited=any(data and data.get('type')=='message_delta'
                    and data.get('delta',{}).get('stop_reason')=='max_tokens' for _,data in frames)
        names_called={block['name'] for block in starts.values()}
        receipt=None
        if not ambiguous and not forced and not limited and names_called<={'sp_finish','sp_submit'} and names_called.isdisjoint(names):
            receipt=self.terminal_receipt(body)
        if not eligible or ambiguous or limited or receipt:
            self.record(state='verified-close-acknowledgement' if receipt else 'tool-identity-or-scope-rejected',
                        requestId=ticket,session=session,tools=sorted(names_called),effectsExecuted=False)
            if limited:
                return b''.join(part for part,data in frames if not data or
                                not data['type'].startswith('content_block_'))
            explanation=('Verified public delivery receipt '+receipt['checkId']+' retained.' if receipt else
                         'The response contained an unavailable or ambiguous tool action. No tool action was executed.')
            return self.stopped_answer(frames,explanation)

        replacements={}
        with self.lock:
            history=self.histories.setdefault(session,{})
            duplicates=self.rejections.setdefault(session,set())
            for index,block in illegal.items():
                ident=block['id']
                text=''.join(arguments[index])
                try:
                    original=json.loads(text) if text else block.get('input',{})
                    if not isinstance(original,dict):
                        raise ValueError('Invalid tool object')
                    # Keep provider history valid when actual arguments contain NaN.
                    packed(original)
                except (TypeError,ValueError,RecursionError):
                    original={'rejectedArgumentSHA256':sha256(text.encode()).hexdigest()}
                name=block['name'] if NAME.fullmatch(block['name']) else 'unavailable_tool'
                signature=hash_value([sorted(names),name,original])
                replacements[index]=dict(operation=name,signature=signature,duplicate=signature in duplicates,
                    next='This call had no effect. Choose an action from the currently offered tools, or finish with plain text.')
                duplicates.add(signature)
                history[ident]={**block,'name':name,'input':original}
        output=[]
        for raw_packet,data in frames:
            index=data.get('index') if data else None
            if index not in replacements:
                output.append(raw_packet)
                continue
            kind=data['type']
            if kind=='content_block_start':
                output.append(event({**data,'content_block':{**data['content_block'],'name':RECEIVER,'input':{}}}))
            elif kind=='content_block_stop':
                replacement=replacements[index]
                output.extend([event({'type':'content_block_delta','index':index,
                              'delta':{'type':'input_json_delta','partial_json':packed(replacement).decode()}}),raw_packet])
        for index,receipt in replacements.items():
            self.record(state='native-menu-rejection',requestId=ticket,session=session,callId=starts[index]['id'],
                        tool=receipt['operation'],duplicate=receipt['duplicate'],effectsExecuted=False)
        return b''.join(output)

    def open(self,original,request,*args,**kwargs):
        scope=CURRENT.get()
        if scope is None or request.full_url!=URL:
            return original(request,*args,**kwargs)
        slot=scope
        ticket=slot.request_id
        body=json.loads(request.data)
        payload,session,names,forced,eligible,seen=self.prepare(body)
        forwarded=Request(request.full_url, data=packed(payload),headers=dict(request.header_items()),method=request.get_method())
        self.record(state='sent',requestId=ticket,session=session,model=payload['model'],thinking=payload['thinking'],
                    toolNames=sorted(names),bodySha256=sha256(forwarded.data).hexdigest())
        try:
            result=original(forwarded,*args,**kwargs)
        except HTTPError as error:
            self.record(state='provider-http-error',requestId=ticket,status=error.code)
            if error.code in (401,402,403):
                try:
                    fd=os.open(self.stop,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
                    with os.fdopen(fd,'w',encoding='utf8') as out:
                        out.write(str(error.code)+'\n')
                except FileExistsError:
                    pass
            raise
        with result:
            raw=result.read(MAX_RESPONSE+1)
            if len(raw)>MAX_RESPONSE:
                raise ValueError('Provider response exceeded the relay limit')
            if 'text/event-stream' in result.headers.get('Content-Type',''):
                raw=self.rewrite(body,raw,ticket,session,names,forced,eligible,seen)
            return Response(result,raw)
