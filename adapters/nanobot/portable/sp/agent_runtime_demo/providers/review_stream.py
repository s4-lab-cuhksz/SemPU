"""Internal D2 submission stream: bound prose, never truncate executable arguments.

This is not a user-facing streaming mode or a provider/server cancellation API.
No partial message is returned to Runtime, even when a tool call arrives first.
"""
import json
import re

from agent_runtime_demo.selfcheck_deadline import bounded_timeout

VERSION = 'd2-review-tool-stream-v1'
NARRATION_LIMIT = 1024
TOOL = 'submit_self_check'


class ReviewStreamError(RuntimeError):
    def __init__(self, code, message, **details):
        self.details = dict(code=code, version=VERSION, partial_actions_committed=False,
                            usage_complete=False, server_abort_confirmed=False, **details)
        super().__init__(code + ': ' + message)


def applies(state, tools):
    """Only Runtime-created D2 workers; excludes business, D1 and planner calls."""
    return (bool(re.fullmatch(r'root/selfcheck/[^/]+/[^/]+/generation-\d+', state.scope_id))
            and len(tools) == 1 and tools[0].get('function', {}).get('name') == TOOL)


def read_submission(response):
    content = []
    content_chars = 0
    calls = {}
    usage = {}
    metadata = {}
    finish = None
    done = False
    events = 0
    for raw in response:
        bounded_timeout(1)  # Check the inherited absolute deadline on every line.
        line = raw.decode('utf-8').strip()
        if not line or line.startswith(':'):
            continue
        if not line.startswith('data:'):
            raise ReviewStreamError('D2_REVIEW_INVALID_STREAM', 'Expected SSE data; no partial submission accepted.')
        text = line[5:].strip()
        if text == '[DONE]':
            done = True
            break
        try:
            item = json.loads(text)
        except ValueError as exc:
            raise ReviewStreamError('D2_REVIEW_INVALID_STREAM', 'Invalid SSE JSON; resubmit complete source.') from exc
        events += 1
        if item.get('error'):
            raise ReviewStreamError('D2_REVIEW_PROVIDER_ERROR', str(item['error'])[:1000])
        for key in ('id', 'model', 'system_fingerprint', 'created'):
            if key in item:
                metadata[key] = item[key]
        if item.get('usage') is not None:
            usage = item['usage']
        for choice in item.get('choices', []):
            if choice.get('index', 0) != 0:
                raise ReviewStreamError('D2_REVIEW_INVALID_STREAM', 'Only one completion choice is admitted.')
            delta = choice.get('delta') or {}
            if delta.get('reasoning_content'):
                raise ReviewStreamError('D2_REVIEW_REASONING_FORBIDDEN', 'Thinking must remain disabled.')
            piece = delta.get('content') or ''
            content_chars += len(piece)
            if content_chars > NARRATION_LIMIT:
                raise ReviewStreamError('D2_REVIEW_NARRATION_EXCEEDED',
                    f'Ordinary content exceeded {NARRATION_LIMIT} characters. This request was discarded, '
                    'not submitted. In the replacement, emit no narration and call submit_self_check '
                    'directly with COMPLETE source and required failure_reviews. Code/tool arguments '
                    'retain their original output budget. The original shared deadline still applies.',
                    received_narration_chars=content_chars, limit=NARRATION_LIMIT, events_received=events)
            if piece:
                content.append(piece)
            for part in delta.get('tool_calls') or []:
                index = part.get('index', 0)
                call = calls.setdefault(index, dict(id='', type='function', function=dict(name='', arguments='')))
                if part.get('id'):
                    call['id'] += part['id']
                function = part.get('function') or {}
                for key in ('name', 'arguments'):
                    if function.get(key):
                        call['function'][key] += function[key]
            if choice.get('finish_reason') is not None:
                finish = choice['finish_reason']
    if not done or finish is None:
        raise ReviewStreamError('D2_REVIEW_INCOMPLETE_STREAM', 'Missing terminal response; partial code is not executable.')
    if finish not in {'tool_calls', 'length'}:
        raise ReviewStreamError('D2_REVIEW_MISSING_SUBMISSION', f'Expected submit_self_check, received finish={finish!r}.')
    ordered = [calls[k] for k in sorted(calls)]
    if finish != 'length' and (len(ordered) != 1 or ordered[0]['function']['name'] != TOOL or not ordered[0]['id']):
        raise ReviewStreamError('D2_REVIEW_INVALID_SUBMISSION', 'Exactly one named submit_self_check call is required.')
    # Existing output-budget and schema validation still reject truncated/invalid arguments.
    message = dict(role='assistant', content=''.join(content))
    if ordered:
        message['tool_calls'] = ordered
    data = dict(metadata, choices=[dict(index=0, message=message, finish_reason=finish)], usage=usage)
    receipt = dict(review_response_guard_version=VERSION, review_stream=True,
                   review_narration_chars=content_chars, review_narration_limit=NARRATION_LIMIT,
                   review_tool_argument_chars=sum(len(c['function']['arguments']) for c in ordered),
                   review_usage_complete=bool(usage), review_partial_actions_committed=False)
    return data, receipt
