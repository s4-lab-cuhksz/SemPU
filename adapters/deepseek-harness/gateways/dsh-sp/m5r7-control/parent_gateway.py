"""Retain the frozen text reservation for a named, singleton client-tool request."""
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location('control_meter_r4', Path(__file__).resolve().parents[1]/'m5r4-study/parent_gateway.py')
r4 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r4)
original_text = r4.meter.native_text


def native_text(payload):
    choice = payload.get('tool_choice')
    if choice is None:
        return original_text(payload)
    tools = payload.get('tools')
    if not isinstance(tools,list) or len(tools) != 1 or not isinstance(tools[0],dict):
        return False
    name = tools[0].get('name')
    if name not in ('sp_report_frontier','sp_decide_offer') or choice != {'type':'tool','name':name}:
        return False
    return original_text({k:v for k,v in payload.items() if k != 'tool_choice'})


r4.meter.native_text = native_text
ParentGateway = r4.ParentGateway
if __name__ == '__main__':
    r4.meter.base.main()
