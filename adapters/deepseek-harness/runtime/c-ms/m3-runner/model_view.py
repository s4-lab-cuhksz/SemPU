"""Qwen request views. Changes here never create tool calls or receipts."""
import json
from copy import deepcopy


def bound_schema(tools, choice, contract):
    """Expose the live host vocabulary for this one forced call."""
    name=contract.get("tool") if isinstance(contract,dict) else None
    ids=contract.get("ids") if isinstance(contract,dict) else None
    if (name not in {"sp_report_frontier","sp_decide_offer"} or choice!={"type":"tool","name":name}
            or len(tools)!=1 or tools[0].get("name")!=name
            or not isinstance(ids,list) or len(ids)!=2 or not all(isinstance(i,str) and i for i in ids)
            or ids[0]==ids[1]):
        raise ValueError("SP control contract does not match the live menu")
    tool=deepcopy(tools[0])
    props=tool["input_schema"]["properties"]
    if name=="sp_report_frontier":
        item=props["items"]["items"]["properties"]
        item["id"]["enum"]=ids
        props["deferred"]["items"]["properties"]["id"]["enum"]=ids
        paths=contract.get("readPaths")
        if not isinstance(paths,list) or not paths or not all(isinstance(p,str) and p for p in paths):
            raise ValueError("Missing live frontier evidence")
        item["readPaths"]["items"]={**item["readPaths"]["items"],"enum":paths}
        item["readPaths"]["description"]="Declare the observed files this job needs. If a prerequisite is missing, defer that target, read the file, and reassess."
    else:
        props["plan"]["items"]["properties"]["itemId"]["enum"]=ids
    return [tool]

RECEIPT_TOOLS = {"sp_report_frontier", "sp_decide_offer", "sp_verify_public",
                 "sp_verify_root", "sp_submit", "sp_finish"}


def share_evidence(value, originals, call_id, path=()):
    """Refer only to a verbatim original in a previous successful SP tool result."""
    if isinstance(value,list):
        return [share_evidence(v, originals, call_id, (*path,str(i))) for i,v in enumerate(value)]
    if not isinstance(value,dict):
        return value
    out={}
    for key,v in value.items():
        shareable=(not path and key in {"artifacts","parentWork","referenceGuidance"}) or (
            len(path)==2 and path[0]=="items" and path[1].isdigit() and key=="evidence")
        if shareable and isinstance(v,(list,dict,str)):
            encoded=json.dumps(v,ensure_ascii=False,sort_keys=True,separators=(",",":"))
            if len(encoded)>=400:
                pointer="/"+"/".join(s.replace("~","~0").replace("/","~1") for s in (*path,key))
                old=originals.setdefault((key,encoded),(call_id,pointer))
                if old[0]!=call_id:
                    out[key]={"sameAsEarlierToolResult":old[0],"jsonPointer":old[1]}
                    continue
                # Store the entire first value verbatim for the lifetime of this request.
                out[key]=v
                continue
        out[key]=share_evidence(v, originals, call_id, (*path,key)) if not path and key=="items" else v
    return out


def compact_tools(tools):
    """Share verbatim documentation when both SP tools are in the current menu."""
    by_name = {t.get("name"):t for t in tools}
    plan = by_name.get("sp_plan_contract")
    reference = by_name.get("sp_reference_case")
    if not plan or not reference:
        return tools
    guidance = reference.get("description", "")
    description = plan.get("description", "")
    if len(guidance) < 256 or not description.startswith(guidance + " "):
        return tools
    replacement = {**plan, "description":"For search/pruning checks see sp_reference_case. "
                   + description[len(guidance)+1:]}
    return [replacement if t is plan else t for t in tools]


def compact_history(messages):
    """Reference only an identical, earlier successful read in this request.

    Preserve every call ID, user instruction, error, changed result and the first
    complete copy. Rebuild the table per request, including after context truncation.
    """
    calls = {}
    first = {}
    originals = {}
    result = []
    for message in messages:
        parts = message.get("content")
        if not isinstance(parts, list):
            result.append(message)
            continue
        updated = []
        for part in parts:
            role = message.get("role")
            if role == "assistant" and part.get("type") == "tool_use":
                name = part.get("name")
                if name in ("read", "sp_branch_read") or name in RECEIPT_TOOLS:
                    calls[part.get("id")] = (name, json.dumps(part.get("input"), sort_keys=True))
            if role == "user" and part.get("type") == "tool_result":
                call_id = part.get("tool_use_id")
                signature = calls.pop(call_id, None)
                data = part.get("content")
                if (signature and signature[0] in ("read","sp_branch_read") and isinstance(call_id, str) and not part.get("is_error")
                        and isinstance(data, list) and len(data) == 1
                        and isinstance(data[0], dict) and set(data[0]) == {"type", "text"} and data[0]["type"] == "text"
                        and isinstance(data[0]["text"], str) and len(data[0]["text"]) >= 512):
                    key = (*signature, data[0]["text"])
                    prior = first.setdefault(key, call_id)
                    if prior != call_id:
                        part = {**part, "content": [{"type": "text", "text":
                            "Read completed again. The full output is identical to the earlier "
                            "tool result " + prior + " in this conversation."}]}
                elif (signature and signature[0] in RECEIPT_TOOLS and isinstance(call_id,str)
                      and not part.get("is_error") and isinstance(data,list) and len(data)==1
                      and isinstance(data[0],dict) and set(data[0])=={"type","text"} and data[0]["type"]=="text"):
                    try:
                        receipt=json.loads(data[0]["text"])
                    except (ValueError,TypeError):
                        receipt=None
                    if isinstance(receipt,dict) and (receipt.get("status") in ("offered","accepted")
                                                     or receipt.get("passed") is True or receipt.get("publicDeliveryVerified") is True):
                        view=share_evidence(receipt,originals,call_id)
                        if view!=receipt:
                            part={**part,"content":[{"type":"text","text":json.dumps(view,ensure_ascii=False,separators=(",",":"))}]}
            updated.append(part)
        result.append(message if all(a is b for a,b in zip(updated,parts)) else {**message,"content":updated})
    return result


def project_model_view(body, child_menu, contract=None):
    if contract is not None:
        if child_menu: raise ValueError("Worker cannot receive a root control contract")
        body["tools"]=bound_schema(body.get("tools",[]),body.get("tool_choice"),contract)
    if child_menu is not None:
        if child_menu != "registered-sp-child-v1":
            raise ValueError("Unknown local SP child view")
        # Intersect the current native menu. Internal dispatch of send_message
        # by sp_deliver_patch still uses the original host registry and token.
        allowed = {"sp_branch_read", "sp_branch_write", "sp_branch_check", "sp_deliver_patch"}
        tools = [t for t in body.get("tools", []) if t.get("name") in allowed]
        choice = body.get("tool_choice")
        if isinstance(choice, dict) and choice.get("name") and choice["name"] not in {t["name"] for t in tools}:
            raise ValueError("Forced tool incompatible with registered child role")
        if tools:
            body["tools"] = tools
        else:
            body.pop("tools", None)
            body.pop("tool_choice", None)
    if isinstance(body.get("messages"), list):
        body["messages"] = compact_history(body["messages"])
    if body.get("tools"):
        body["tools"] = compact_tools(body["tools"])
    return body
