"""Deliver one non-executable diagnostic for a witnessed parent prediction encoding error."""
import gzip
import hashlib
import http.client
import json
import os


LIMIT = 1024 * 1024
TOOL = 'sp_plan_contract'
MARKER = '__dsh_prediction_arguments_rejected_v1'


def _object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError('duplicate key')
        result[name] = value
    return result


def _not_number(text):
    raise ValueError('nonfinite number')


def matches_archived_shape(raw):
    """Accept only one superfluous ] immediately before the final outer object close.

    The trial selection layer may call this directly with the *original* argument
    bytes. A proof of the shape is never used to execute the hypothetical object.
    """
    try:
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8')
        if not isinstance(raw, str) or len(raw.encode('utf-8')) > LIMIT:
            return False
        try:
            json.loads(raw, object_pairs_hook=_object, parse_constant=_not_number)
        except json.JSONDecodeError as error:
            pos = error.pos
            if error.msg != "Expecting ',' delimiter" or raw[pos] != ']' or raw[pos+1:].strip() != '}':
                return False
        else:
            return False
        check = json.loads(raw[:pos]+raw[pos+1:], object_pairs_hook=_object, parse_constant=_not_number)
        return isinstance(check, dict) and {'basis','input','assertions'}.issubset(check)
    except (ValueError, IndexError, RecursionError, UnicodeError):
        return False


def parent_menu(body):
    session = (body.get('dsh_session_log') or {}).get('session') or {}
    names = [t.get('name') for t in body.get('tools', []) if isinstance(t,dict)]
    return (isinstance(session,dict) and bool(session.get('id')) and not session.get('parentSession') and
            body.get('tool_choice') is None and names.count(TOOL) == 1 and
            'sp_decide_offer' in names and 'sp_deliver_patch' not in names)


def _event(block):
    if not block.endswith((b'\n\n', b'\r\n\r\n')):
        return None
    rows = block.splitlines()
    data = [s[5:].lstrip(b' ') for s in rows if s.startswith(b'data:')]
    names = [s[6:].strip() for s in rows if s.startswith(b'event:')]
    if not data and all(not s or s.startswith(b':') for s in rows):
        return {'type':'ping'}
    try:
        event = json.loads(b'\n'.join(data), object_pairs_hook=_object, parse_constant=_not_number)
        if not isinstance(event,dict) or names and names != [event['type'].encode('ascii')]:
            return None
        return event
    except (ValueError, KeyError, AttributeError, UnicodeError, RecursionError):
        return None


def _inspect(blocks):
    """Check all original SSE content indices and the terminal envelope before changing bytes."""
    state, current, expected = 'start', None, 0
    found = None
    chunks = []
    for n, block in enumerate(blocks):
        event = _event(block)
        if not event:
            return None
        typ = event.get('type')
        if typ == 'ping':
            continue
        if typ == 'message_start' and state == 'start' and isinstance(event.get('message'),dict):
            state = 'content'
        elif typ == 'content_block_start' and state == 'content' and type(event.get('index')) is int and event['index']==expected:
            item = event.get('content_block')
            if not isinstance(item,dict):
                return None
            if item.get('type')=='text' and found is None:
                current='text'
            elif (item.get('type')=='tool_use' and item.get('name')==TOOL and item.get('input')=={}
                    and isinstance(item.get('id'),str) and item['id'] and found is None):
                current=TOOL
                found=(n,expected,item['id'])
            else:
                return None
            state='in-block'
        elif typ in ('content_block_delta','content_block_stop') and state=='in-block' and type(event.get('index')) is int and event['index']==expected:
            if typ=='content_block_stop':
                state='content'; current=None; expected+=1
                continue
            delta=event.get('delta')
            if not isinstance(delta,dict):
                return None
            if current=='text' and delta.get('type')=='text_delta' and isinstance(delta.get('text'),str):
                continue
            if current!=TOOL or delta.get('type')!='input_json_delta' or not isinstance(delta.get('partial_json'),str):
                return None
            chunks.append((n,delta['partial_json']))
        elif typ=='message_delta' and state=='content' and found and isinstance(event.get('delta'),dict) and event['delta'].get('stop_reason')=='tool_use':
            state='stop'
        elif typ=='message_stop' and state=='stop':
            state='done'
        else:
            return None
    if state!='done' or not chunks:
        return None
    raw=''.join(text for _,text in chunks)
    if not matches_archived_shape(raw):
        return None
    return found, [n for n,_ in chunks], raw.encode('utf-8')


def _reserve(cache, wire, args_digest, request_id, call_id):
    directory = cache/'prediction-wire-errors'
    directory.mkdir(mode=0o700,exist_ok=True)
    # This file doubles as the single per-trial reservation across relay threads/restarts.
    path=directory/'first-original.sse.gz'
    try:
        dest=path.open('xb')
    except FileExistsError:
        return False
    with dest:
        dest.write(gzip.compress(wire,mtime=0))
        dest.flush()
        os.fsync(dest.fileno())
    record={'requestId':request_id,'tool':TOOL,'toolUseId':call_id,'argumentSha256':args_digest,
            'originalSseSha256':hashlib.sha256(wire).hexdigest(),'diagnosticCount':1}
    with (directory/'receipt.json').open('x',encoding='utf-8') as f:
        json.dump(record,f)
    return True


def prediction_lines(response, cache, request_id):
    """Forward ordinary response lines immediately. Hold only the possible tool tail.

    Socket framing is decoded by HTTPResponse. A short fixed-length response,
    incomplete chunked transfer or unfinished SSE cannot authorize a diagnostic.
    """
    blocks=[]; lines=[]; size=0; sent=0; holding=False; inspecting=True
    source=iter(response)
    transport_error=None
    while True:
        try:
            line=next(source)
        except StopIteration:
            break
        except (OSError,http.client.HTTPException) as error:
            transport_error=error
            break
        if not inspecting:
            yield line
            continue
        size+=len(line)
        lines.append(line)
        if size>LIMIT:
            for prior in blocks[sent:]:
                yield from prior.splitlines(keepends=True)
            yield from lines
            lines=[]; blocks=[]; inspecting=False
            continue
        if line.rstrip(b'\r\n'):
            continue
        block=b''.join(lines); lines=[]
        blocks.append(block)
        e=_event(block) or {}
        if e.get('type')=='content_block_start' and isinstance(e.get('content_block'),dict) and e['content_block'].get('name')==TOOL:
            holding=True
        if not holding:
            yield from block.splitlines(keepends=True)
            sent+=1
    if not inspecting:
        if transport_error:
            raise transport_error
        return
    valid = None if transport_error or lines or getattr(response,'length',None) not in (0,None) or not holding else _inspect(blocks)
    if valid:
        (_,index,call_id),positions,raw=valid
        args_digest=hashlib.sha256(raw).hexdigest()
        if _reserve(cache,b''.join(blocks),args_digest,request_id,call_id):
            args=json.dumps({MARKER:args_digest},separators=(',',':'))
            delta={'type':'content_block_delta','index':index,'delta':{'type':'input_json_delta','partial_json':args}}
            first=positions[0]
            for pos in positions:
                blocks[pos]=b''
            blocks[first]=b'event: content_block_delta\ndata: '+json.dumps(delta,separators=(',',':')).encode()+b'\n\n'
    for block in blocks[sent:]:
        yield from block.splitlines(keepends=True)
    yield from lines
    if transport_error:
        raise transport_error
