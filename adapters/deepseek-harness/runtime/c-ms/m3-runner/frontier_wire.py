"""Reject malformed root frontier arguments without inferring or executing their contents."""
import gzip
import hashlib
import json
import os

import offer_wire
import prediction_wire

TOOL = "sp_report_frontier"
MARKER = "__dsh_frontier_invalid_json_v1"


def root_report(body):
    log = body.get("dsh_session_log")
    session = log.get("session") if isinstance(log,dict) else None
    menu = body.get("tools")
    return (isinstance(session,dict) and bool(session.get("id")) and not session.get("parentSession")
            and session.get("origin") != "subagent" and body.get("tool_choice") == {"type":"tool","name":TOOL}
            and isinstance(menu,list) and len(menu)==1 and isinstance(menu[0],dict) and menu[0].get("name")==TOOL)


def malformed_report(raw):
    # Only syntax defects witnessed inside an otherwise terminated root object.
    # Broken transport, valid objects, ambiguous keys, and unfinished strings stay on the original path.
    if not isinstance(raw,str) or not raw.lstrip().startswith("{") or not raw.rstrip().endswith("}"):
        return False
    try:
        json.loads(raw,object_pairs_hook=prediction_wire._object,parse_constant=prediction_wire._not_number)
    except json.JSONDecodeError as e:
        return e.msg=="Expecting property name enclosed in double quotes" and raw[e.pos:e.pos+1] in ("[","{")
    except (ValueError,RecursionError):
        pass
    return False


def reserve(cache,wire,args_digest,request_id,call_id):
    out = cache / "frontier-wire-errors"
    out.mkdir(mode=0o700,exist_ok=True)
    try:
        raw_file=(out/"first-original.sse.gz").open("xb")
    except FileExistsError:
        return False
    with raw_file:
        raw_file.write(gzip.compress(wire,mtime=0))
        raw_file.flush()
        os.fsync(raw_file.fileno())
    with (out/"receipt.json").open("x",encoding="utf-8") as f:
        json.dump(dict(requestId=request_id,tool=TOOL,toolUseId=call_id,argumentSha256=args_digest,
                       originalSseSha256=hashlib.sha256(wire).hexdigest(),diagnosticCount=1),f)
    return True


inspect_report = offer_wire.specialize(prediction_wire._inspect,TOOL=TOOL,matches_archived_shape=malformed_report)
lines = offer_wire.specialize(prediction_wire.prediction_lines,TOOL=TOOL,MARKER=MARKER,_inspect=inspect_report,_reserve=reserve)
