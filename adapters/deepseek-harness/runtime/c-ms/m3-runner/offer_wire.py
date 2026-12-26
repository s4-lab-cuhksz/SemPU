"""Recognize unquoted array placeholders in concrete inputs of a forced SP plan."""
import gzip
import hashlib
import json
import os
from types import FunctionType

import prediction_wire as previous

TOOL = "sp_decide_offer"
MARKER = "__dsh_offer_ellipsis_rejected_v1"
LIMIT = previous.LIMIT


def matches_archived_shape(raw):
    """Public pure predicate. No classified object or substituted input is ever executed."""
    try:
        if isinstance(raw,bytes):
            raw = raw.decode("utf8")
        if not isinstance(raw,str) or len(raw.encode())>LIMIT:
            return False
        decoder = json.JSONDecoder(object_pairs_hook=previous._object,parse_constant=previous._not_number)
        try:
            decoder.decode(raw)
            return False
        except json.JSONDecodeError as first:
            if first.msg!="Expecting value" or not raw.startswith("...",first.pos):
                return False
        # Each temporary marker must parse as an entire JSON array element.
        # JSON strings (including escaped quotes) are opaque to this scan.
        fragments, markers, i, start = [], [], 0, 0
        key = "dsh-offline-typecheck-"+hashlib.sha256(raw.encode()).hexdigest()
        while i<len(raw):
            if raw[i]=='"':
                _,i=decoder.raw_decode(raw,i)
            elif raw.startswith("...",i):
                if len(markers)>=2:
                    return False
                marker=key+str(len(markers))
                markers.append(marker)
                fragments.extend([raw[start:i],json.dumps(marker)])
                i+=3
                start=i
            else:
                i+=1
        value=decoder.decode("".join(fragments)+raw[start:])
        if not (isinstance(value,dict) and set(value)=={"accept","reason","plan"} and value["accept"] is True and
                isinstance(value["reason"],str) and value["reason"].strip() and isinstance(value["plan"],list) and len(value["plan"])==2):
            return False
        def array_markers(v):
            if isinstance(v,dict):
                return [m for x in v.values() for m in array_markers(x)]
            if isinstance(v,list):
                return [m for x in v for m in ([x] if isinstance(x,str) and x in markers else array_markers(x))]
            return []
        found=[]
        ids=set()
        for item in value["plan"]:
            if not (isinstance(item,dict) and set(item)=={"itemId","task","inputs","writes"} and
                    all(isinstance(item[k],str) and item[k].strip() for k in ("itemId","task")) and
                    isinstance(item["inputs"],dict) and isinstance(item["writes"],list) and item["writes"] and
                    all(isinstance(p,str) and p.strip() for p in item["writes"])):
                return False
            ids.add(item["itemId"])
            found.extend(array_markers(item["inputs"]))
        return len(ids)==2 and bool(markers) and sorted(found)==sorted(markers)
    except (ValueError,IndexError,RecursionError,UnicodeError):
        return False


def parent_menu(body):
    log=body.get("dsh_session_log")
    session=log.get("session") if isinstance(log,dict) else None
    tools=body.get("tools")
    return bool(isinstance(session,dict) and session.get("id") and not session.get("parentSession") and
                session.get("origin")!="subagent" and body.get("tool_choice")=={"type":"tool","name":TOOL} and
                isinstance(tools,list) and len(tools)==1 and isinstance(tools[0],dict) and tools[0].get("name")==TOOL)


def _reserve(cache,wire,args_digest,request_id,call_id):
    directory=cache/"offer-ellipsis-wire-errors"
    directory.mkdir(mode=0o700,exist_ok=True)
    path=directory/"first-original.sse.gz"
    try:
        out=path.open("xb")
    except FileExistsError:
        return False
    with out:
        out.write(gzip.compress(wire,mtime=0))
        out.flush()
        os.fsync(out.fileno())
    record=dict(requestId=request_id,tool=TOOL,toolUseId=call_id,argumentSha256=args_digest,
                originalSseSha256=hashlib.sha256(wire).hexdigest(),diagnosticCount=1)
    with (directory/"receipt.json").open("x",encoding="utf8") as out:
        json.dump(record,out)
    return True


def specialize(fn, **bindings):
    return FunctionType(fn.__code__,dict(fn.__globals__,**bindings),fn.__name__,fn.__defaults__,fn.__closure__)


# The original complete-SSE / complete-HTTP state machine is identical. Only
# the tool, exact argument predicate, marker, and per-trial count directory vary.
_inspect=specialize(previous._inspect,TOOL=TOOL,matches_archived_shape=matches_archived_shape)
offer_lines=specialize(previous.prediction_lines,TOOL=TOOL,MARKER=MARKER,_inspect=_inspect,_reserve=_reserve)
