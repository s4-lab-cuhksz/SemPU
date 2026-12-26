"""Drop repeat actions from the next ordinary actor request using native tool history."""
import json

SUPPORTED = {"sp_submit", "sp_finish", "sp_diagnose_case", "sp_review_fields",
             "sp_prepare_expectation", "sp_check_expectation", "sp_plan_contract",
             "sp_verify_root", "sp_verify_public"}


def pause_tools(body):
    # Only accept markers from the corresponding issued tool call, never from
    # plain user text, tool arguments or candidate stdout.
    calls = {}
    paused = set()
    for message in body.get("messages", []):
        content = message.get("content")
        if not isinstance(content, list):
            if message.get("role") == "user":
                paused.clear()
            continue
        for part in content:
            if not isinstance(part,dict):
                continue
            if message.get("role") == "assistant" and part.get("type") == "tool_use":
                calls[part.get("id")] = part.get("name")
            elif message.get("role") == "user" and part.get("type") == "tool_result":
                name = calls.get(part.get("tool_use_id"))
                if name not in SUPPORTED:
                    paused.clear()
                    continue
                value = part.get("content")
                if isinstance(value,list) and len(value)==1 and isinstance(value[0],dict) and value[0].get("type")=="text":
                    value=value[0].get("text")
                try:
                    result=json.loads(value) if isinstance(value,str) and '"pauseTools"' in value else None
                except ValueError:
                    result=None
                allowed={"sp_submit","sp_finish"} if name in {"sp_submit","sp_finish"} else {name}
                marker=result.get("pauseTools") if isinstance(result,dict) else None
                if isinstance(marker,list) and name in marker and all(isinstance(n,str) and n in allowed for n in marker):
                    paused.update(marker)
            elif message.get("role") == "user" and part.get("type") == "text":
                paused.clear()
    return paused
