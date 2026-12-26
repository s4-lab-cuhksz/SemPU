"""Preserve SP decisions when the only wire defect is one redundant closing brace."""
import gzip
import hashlib
import json


def decision_prefix(raw):
    def unique(pairs):
        result={}
        for k,v in pairs:
            if k in result:
                raise ValueError('ambiguous duplicate key')
            result[k]=v
        return result
    def invalid_number(_):
        raise ValueError('non-JSON number')
    try:
        decoder=json.JSONDecoder(object_pairs_hook=unique,parse_constant=invalid_number)
        value,end=decoder.raw_decode(raw,len(raw)-len(raw.lstrip(' \t\r\n')))
    except (ValueError,RecursionError):
        return None
    if not isinstance(value,dict) or raw[end:].strip(' \t\r\n') != '}':
        return None
    return raw[:end]


def blocks(response):
    lines=[]
    for line in response:
        lines.append(line)
        if not line.rstrip(b'\r\n'):
            yield b''.join(lines)
            lines=[]
    if lines:
        yield b''.join(lines)


def data(block):
    lines=[line[5:].lstrip(b' ') for line in block.splitlines() if line.startswith(b'data:')]
    try:
        value=json.loads(b'\n'.join(lines))
    except (ValueError,RecursionError):
        return {}
    return value if isinstance(value,dict) else {}


def stream(response,sink,wire_dir,request_id):
    # Gate, tool choice, TTL and all DSH validation remain downstream. Ordinary tools
    # and arbitrary malformed JSON pass through to the native failure path verbatim.
    pending={}
    for block in blocks(response):
        event=data(block)
        index=event.get('index')
        typ=event.get('type')
        if typ=='content_block_start':
            tool=event.get('content_block') or {}
            if tool.get('type')=='tool_use' and tool.get('name')=='sp_decide_offer' and type(index) is int:
                pending[index]=[]
        if index in pending and typ=='content_block_delta':
            delta=event.get('delta') or {}
            if delta.get('type')=='input_json_delta' and isinstance(delta.get('partial_json'),str):
                pending[index].append((block,delta['partial_json']))
                continue
        if index in pending and typ=='content_block_stop':
            held=pending.pop(index)
            raw=''.join(chunk for _,chunk in held)
            fixed=decision_prefix(raw)
            if fixed is None:
                for line,_ in held:
                    sink.write(line)
            else:
                digest=hashlib.sha256(raw.encode()).hexdigest()
                archive=wire_dir/'control-arguments'
                archive.mkdir(mode=0o700,exist_ok=True)
                path=archive/(request_id+'-'+str(index)+'-'+digest+'.json.gz')
                with path.open('xb') as f:
                    f.write(gzip.compress(raw.encode(),mtime=0))
                body={'type':'content_block_delta','index':index,'delta':{'type':'input_json_delta','partial_json':fixed}}
                sink.write(b'event: content_block_delta\ndata: '+json.dumps(body,ensure_ascii=False).encode()+b'\n\n')
        sink.write(block)
        sink.flush()
    for held in pending.values():
        for line,_ in held:
            sink.write(line)
    sink.flush()
