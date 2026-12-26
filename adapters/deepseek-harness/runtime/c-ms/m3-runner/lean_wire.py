"""Parent request view. The native registry and trace keep their original tool pairs."""
from collections import Counter

CUT = 4096
LONG_TOOL_NAMES = {"read", "bash", "grep", "glob"}
OPTIONAL = {"sp_plan_contract", "sp_diagnose_case", "sp_merge", "sp_apply_patch", "sp_close_offer"}
ARCHIVED = {"sp_review_fields", "sp_prepare_expectation", "sp_check_expectation", "sp_check_boundary",
            "sp_probe_contract", "sp_reference_case", "sp_fork", "sp_read_frontier_notice"}


def narrow_parent_menu(body, optional):
    if not isinstance(optional, list) or not all(isinstance(v, str) and v in OPTIONAL for v in optional):
        raise ValueError("Malformed local lean parent menu")
    hidden = ARCHIVED | (OPTIONAL - set(optional))
    if isinstance(body.get("tools"), list):
        body["tools"] = [tool for tool in body["tools"] if tool.get("name") not in hidden]


def shorten_receipts(body):
    messages=body.get("messages",[])
    call_counts=Counter(block.get("id") for m in messages if m.get("role")=="assistant"
                       for block in (m["content"] if isinstance(m.get("content"),list) else [])
                       if block.get("type")=="tool_use")
    reply_counts=Counter(block.get("tool_use_id") for m in messages if m.get("role")=="user"
                        for block in (m["content"] if isinstance(m.get("content"),list) else [])
                        if block.get("type")=="tool_result")
    names = {}
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for i, block in enumerate(content):
            if block.get("type") == "tool_use" and message.get("role") == "assistant" and block.get("id"):
                cid = block["id"]
                names[cid] = block.get("name") if cid not in names else None
            if block.get("type") != "tool_result" or message.get("role") != "user":
                continue
            cid = block.get("tool_use_id")
            name = names.pop(cid, None)
            if call_counts[cid]!=1 or reply_counts[cid]!=1 or name not in LONG_TOOL_NAMES:
                continue
            value = block.get("content")
            if isinstance(value, str):
                text = value
            elif (isinstance(value, list) and len(value) == 1 and value[0].get("type") == "text"
                  and isinstance(value[0].get("text"), str)):
                text = value[0]["text"]
            else:
                continue
            limit = 2048 if name == "bash" and not block.get("is_error") else CUT
            if len(text) <= limit:
                continue
            # Keep headings, line numbers, tracebacks, and exit status where the
            # native renderer put them. Preserve the original is_error bit and ID.
            half = limit // 2
            marker = f"\n[output omitted: {len(text)-limit} characters. Use sp_read_tool_receipt({cid}, offset) for the native record.]\n"
            brief = text[:half] + marker + text[-half:]
            if len(brief) >= len(text):
                continue
            content[i] = {**block,"content":brief if isinstance(value,str) else [{**value[0],"text":brief}]}


def project_lean(body, optional, child_menu, contract):
    if optional is None:
        return
    if child_menu is not None or body.get("model") != "deepseek-v4-pro":
        return
    choice = body.get("tool_choice")
    name = choice.get("name") if isinstance(choice, dict) else None
    if contract is None and name is None:
        narrow_parent_menu(body, optional)
    shorten_receipts(body)
