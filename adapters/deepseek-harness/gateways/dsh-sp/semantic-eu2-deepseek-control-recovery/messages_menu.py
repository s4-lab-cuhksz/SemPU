"""Recover identifiable DeepSeek control tool failures using native tool results."""
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path


FROZEN = Path(__file__).resolve().parent.parent / 'semantic-eu2-menu-recovery-deepseek'
spec = spec_from_file_location('dsh_sp_frozen_deepseek_messages', FROZEN / 'messages_menu.py')
native = module_from_spec(spec)
spec.loader.exec_module(native)
CURRENT, RECEIVER = native.CURRENT, native.RECEIVER
CONTROL_TOOLS = {'sp_report_frontier', 'sp_decide_offer'}


def inspect_calls(frames):
    calls, ended = {}, set()
    for _, block in frames:
        if block is None:
            continue
        index = block.get('index')
        kind = block.get('type')
        if kind == 'content_block_start' and block.get('content_block', {}).get('type') == 'tool_use':
            if index in calls:
                raise ValueError('Duplicate native tool block index')
            calls[index] = [block['content_block'], []]
        elif kind == 'content_block_delta' and index in calls:
            delta = block.get('delta', {})
            if delta.get('type') == 'input_json_delta':
                calls[index][1].append(delta['partial_json'])
        elif kind == 'content_block_stop':
            ended.add(index)
    return calls, ended


def valid_object(call):
    block, parts = call
    try:
        value = json.loads(''.join(parts)) if parts else block.get('input', {})
        native.packed(value)
        return isinstance(value, dict)
    except (ValueError, TypeError, RecursionError):
        return False


class MenuBoundary(native.MenuBoundary):
    def rewrite(self, body, raw, ticket, session, names, forced, eligible, seen):
        local_receiver = any(tool.get('name') == RECEIVER for tool in body.get('tools', []))
        if session is None or forced not in CONTROL_TOOLS or not local_receiver:
            return super().rewrite(body, raw, ticket, session, names, forced, eligible, seen)
        frames = native.packets(raw)
        calls, ended = inspect_calls(frames)
        if not calls:
            self.record(state='control-without-tool-call', requestId=ticket, session=session, control=forced)
            return raw

        # A mixed or multiple-action reply cannot execute even its legal part.
        # The frozen relay retains the original pair identity, raw response and
        # usage. It leaves missing terminals and ambiguous IDs unrecoverable.
        terminal = next((frame for _, frame in reversed(frames) if frame), {})
        reasons = [frame.get('delta', {}).get('stop_reason') for _, frame in frames
                   if frame and frame.get('type') == 'message_delta' and frame.get('delta', {}).get('stop_reason')]
        tool_terminal = terminal.get('type') == 'message_stop' and reasons == ['tool_use']
        if tool_terminal and len(calls) == 1 and set(calls) <= ended:
            call, = calls.values()
            identifier = call[0].get('id')
            if (call[0]['name'] == forced and isinstance(identifier, str) and identifier.strip()
                    and identifier not in seen and valid_object(call)):
                return raw
        rewritten = super().rewrite(body, raw, ticket, session, set(), forced, tool_terminal, seen)
        result, receiver_indexes = [], set()
        for packet, frame in native.packets(rewritten):
            if frame and frame['type'] == 'content_block_start' and frame.get('content_block', {}).get('name') == RECEIVER:
                receiver_indexes.add(frame['index'])
            if frame and frame['type'] == 'content_block_delta' and frame.get('index') in receiver_indexes:
                parameters = json.loads(frame['delta']['partial_json'])
                parameters.update(control=forced, next='The control call had no effect.')
                frame['delta']['partial_json'] = native.packed(parameters).decode()
                packet = native.event(frame)
            result.append(packet)
        if receiver_indexes:
            self.record(state='control-recovery-receipts', requestId=ticket, session=session,
                        control=forced, receipts=len(receiver_indexes), effectsExecuted=False)
        return b''.join(result)
