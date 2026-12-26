"""Expose SP control actions only in their host-bound dedicated turn."""
import json
from parent_menu import pause_tools, SUPPORTED
CONTROL_TOOLS = {'sp_report_frontier', 'sp_decide_offer'}

from notice_view import project_notices
from model_view import project_model_view
from lean_wire import project_lean

def project_control(raw, body):
    receiver = [tool for tool in body.get('tools', []) if tool.get('name') == 'sp_local_rejection']
    notices=body.pop('dsh_sp_notice_index_v1', None)
    if notices is not None:
        if body.get('model')=='deepseek-v4-pro' and isinstance(body.get('messages'), list):
            body['messages']=project_notices(body['messages'],notices)
        raw=json.dumps(body,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()
    child_menu = body.pop('dsh_sp_child_view_v1', None)
    contract = body.pop('dsh_sp_contract_v1', None)
    lean = body.pop('dsh_sp_lean_parent_v1', None)
    raw = project_native(raw, body)
    if body.get('model') != 'deepseek-v4-pro' and child_menu is None and contract is None:
        return raw
    if contract is not None and body.get('model') == 'deepseek-v4-pro':
        choice = body.get('tool_choice')
        name = contract.get('tool') if isinstance(contract, dict) else None
        catalog = contract.get('catalog') if isinstance(contract, dict) else None
        if (child_menu is not None or name not in CONTROL_TOOLS
                or choice != {'type': 'tool', 'name': name}
                or not isinstance(catalog, list)
                or [tool.get('name') for tool in catalog] != ['sp_report_frontier', 'sp_decide_offer']):
            raise ValueError('Invalid shared SP control catalog')
        # The ordinary control notice and Offer receipt carry the live IDs and paths.
        # The host still owns phase, identity, evidence and write authorization.
        body['tools'] = catalog
        project_model_view(body, child_menu)
    else:
        project_model_view(body, child_menu, contract)
    project_lean(body, lean, child_menu, contract)
    session = (body.get('dsh_session_log') or {}).get('session') or {}
    choice = body.get('tool_choice')
    mode = choice.get('type') if isinstance(choice, dict) else choice
    if (session.get('id') and not session.get('parentSession') and child_menu is None
            and contract is not None and mode == 'tool' and choice.get('name') in CONTROL_TOOLS):
        if len(receiver) != 1:
            raise ValueError('Missing or ambiguous local control failure receiver')
        body['tools'] = [*body['tools'], *receiver]
    elif (contract is not None or child_menu is not None or not session.get('id')
            or session.get('parentSession') or mode not in (None, 'auto', 'any')):
        if isinstance(body.get('tools'), list):
            body['tools'] = [tool for tool in body['tools'] if tool.get('name') != 'sp_local_rejection']
    return json.dumps(body,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()

def project_native(raw, body):
    scoped = body.pop('dsh_sp_parent_pause_v1', None)
    if scoped is not None and (not isinstance(scoped,list) or not all(isinstance(n,str) and n in SUPPORTED for n in scoped)):
        raise ValueError('Malformed local parent menu')
    choice = body.get('tool_choice')
    name = choice.get('name') if isinstance(choice, dict) else None
    if name in CONTROL_TOOLS:
        if choice != {'type': 'tool', 'name': name}:
            raise ValueError('Invalid SP tool choice')
        tools = [t for t in body.get('tools', []) if t.get('name') == name]
        if len(tools) != 1:
            raise ValueError('Bound SP action missing or ambiguous on the wire')
    else:
        hidden = CONTROL_TOOLS | ((set(scoped or []) | pause_tools(body)) if name is None else set())
        tools = [t for t in body.get('tools', []) if t.get('name') not in hidden]
        if scoped is None and tools == body.get('tools', []):
            return raw
    for message in body.get('messages', []):
        parts = message.get('content')
        if isinstance(parts, list) and any(p.get('type') in ('tool_addition','tool_removal') for p in parts):
            raise ValueError('Unsupported dynamic SP control menu')
    if tools:
        body['tools'] = tools
    else:
        body.pop('tools',None)
        body.pop('tool_choice',None)
    return json.dumps(body,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()
