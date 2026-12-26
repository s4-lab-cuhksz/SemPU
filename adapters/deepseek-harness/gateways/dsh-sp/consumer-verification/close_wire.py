"""Handle correlated out-of-menu requests without executing them or losing settled usage."""
import inspect
import json
import re
CLOSE={"sp_finish","sp_submit"}
def terminal_receipt(body):
    calls={}
    terminal=None
    for msg in body.get("messages",[]):
        if not isinstance(msg.get("content"),list):
            if msg.get("role")=="user": terminal=None
            continue
        for block in msg["content"]:
            if not isinstance(block,dict):return None
            kind=block.get("type")
            if kind=="tool_use" and msg["role"]=="assistant":
                calls[block.get("id")]=block
                if block.get("name")!="sp_prepare_expectation" or not block.get("input",{}).get("defer"):
                    terminal=None
            if msg["role"]!="user":continue
            if kind!="tool_result":
                terminal=None
                continue
            call=calls.pop(block.get("tool_use_id"),{})
            name=call.get("name")
            raw=block.get("content")
            if isinstance(raw,list) and len(raw)==1: raw=raw[0].get("text")
            try: data=json.loads(raw)
            except (TypeError,ValueError):data={}
            if not isinstance(data,dict) or block.get("is_error"):
                terminal=None
                continue
            if name=="sp_prepare_expectation" and call.get("input",{}).get("defer") and data.get("status")=="unresolved" and data.get("permissionToEdit") is False:
                continue
            terminal=None
            if name not in CLOSE or not CLOSE.issubset(data.get("pauseTools",[])):continue
            if data.get("joined",{}).get("status")!="settled" or data["joined"].get("pending")!=[]:continue
            if data.get("publicDeliveryVerified") is True:
                receipt,version=data.get("checkId"),data.get("sourceDigest")
            elif data.get("retainedReady") is True and data.get("status")=="retained-prior-public-candidate":
                receipt,version=data.get("selectedCheckId"),data.get("selectedDigest")
            else:continue
            if re.fullmatch(r"[0-9a-f-]{36}",str(receipt)) and re.fullmatch(r"[0-9a-f]{64}",str(version)):
                terminal={"checkId":receipt,"sourceDigest":version,"selfCheckCertified":False,"status":data["status"]}
    return terminal

def disposition(body,calls,registry):
    ids=[c.get("id") for c in calls]
    if not calls or any(not isinstance(i,str) or not i for i in ids) or len(ids)!=len(set(ids)):
        return "uncorrelated",None
    names={c["function"]["name"] for c in calls}
    if not names.difference(registry):return "ordinary",None
    if names.issubset(CLOSE) and names.isdisjoint(registry):
        receipt=terminal_receipt(body)
        if receipt:return "acknowledge-public-receipt",receipt
    return "reject-with-current-menu",None

def install(transport):
    source=inspect.getsource(transport.collect)
    marker="            if protocol_retries<1 and attempt<8:"
    assert source.count(marker)==1
    source=source.replace(marker,'''            if str(error)=="provider returned an unoffered tool":
                msg=collector.message()
                calls=msg.get("tool_calls",[])
                registry={t["function"]["name"] for t in wire.get("tools",[])}
                disposition,receipt=decide(body,calls,registry)
                ids=[c.get("id") for c in calls]
                server.record(dict(id=identity,logical_id=logical_id,state=disposition,call_ids=ids,receipt=receipt,
                                   tool_effects_exposed=False,usage_already_settled=True))
                if disposition=="acknowledge-public-receipt":
                    collector.calls={}
                    collector.finish="stop"
                    collector.text="Public delivery receipt "+receipt["checkId"]+" retained. Unresolved self-check evidence remains recorded."
                    collector.validated_anthropic_message=server.bridge.anthropic_output(collector,{})
                    return collector
                if disposition=="reject-with-current-menu" and protocol_retries==0 and attempt<8:
                    protocol_retries+=1
                    feedback=json.dumps({"status":"local-protocol-rejection","effectsExecuted":False,
                        "availableTools":sorted(registry),"instruction":"Select an offered action or finish with plain text."})
                    follow=[{"role":"tool","tool_call_id":i,"content":feedback} for i in ids]
                    wire={**wire,"messages":[*wire["messages"],msg,*follow]}
                    payload=packed(wire_payload(wire))
                    continue
                raise ProtocolResponseError("correlated menu recovery exhausted or missing identity") from error
'''+marker)
    ns=dict(transport.collect.__globals__,decide=disposition)
    exec(compile(source,"<consumer-protocol-v5>","exec"),ns)
    transport.collect=ns["collect"]
