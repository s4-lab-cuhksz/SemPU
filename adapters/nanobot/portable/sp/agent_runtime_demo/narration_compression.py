"""Compress advisory narration while preserving executable calls byte-for-byte."""
import copy
import hashlib
import json
import re
import time

from .output_guard import narration,HARD_NARRATIVE_CHARS

VERSION='small-model-narration-v1'
SUMMARY_MAX_CHARS=768
PREFIX='[Advisory summary of model analysis; not verified execution evidence]\n'


def eligible(turn):
    return (turn.route_info.get('finish_reason')!='length'
            and not turn.route_info.get('output_budget_exhausted')
            and not any('_invalid_json' in c.arguments for c in turn.tool_calls)
            and len(narration(turn.content).strip())>HARD_NARRATIVE_CHARS)


def original_metadata(content):
    if narration(content)==content:return ''
    m=re.search(r'EXECUTION_DELTA_JSON:\s*',content)
    _,end=json.JSONDecoder().raw_decode(content[m.end():])
    return content[m.start():m.end()+end]


def compress_turn(turn,summarize,context,record):
    if not eligible(turn):return turn
    raw=narration(turn.content);metadata=original_metadata(turn.content)
    out=copy.deepcopy(turn);started=time.time();summary=None;error=None
    try:
        summary=summarize(raw,copy.deepcopy(context))
        if not isinstance(summary,str) or not summary.strip() or len(summary)>SUMMARY_MAX_CHARS:
            raise ValueError('unbounded_or_empty_narration_summary')
        if any(s in summary for s in ['EXECUTION_DELTA_JSON:','RUNTIME_FRONTIER_REPORT_JSON:']):
            raise ValueError('summary_must_not_create_control_metadata')
        out.content=PREFIX+summary.strip()+ ('\n'+metadata if metadata else '')
        out.assistant_message['content']=out.content
        status='compressed'
    except Exception as exc:
        # Availability must not destroy the pending code/repair action. A failed
        # auxiliary service keeps the ORIGINAL narration and original calls.
        status='fallback_original';error=type(exc).__name__
    assert out.tool_calls==turn.tool_calls
    assert out.assistant_message.get('tool_calls')==turn.assistant_message.get('tool_calls')
    out.route_info.update(narration_compression_version=VERSION,
        narration_compression_status=status,narration_original_chars=len(raw),
        narration_retained_chars=len(narration(out.content)),
        narration_compression_seconds=time.time()-started)
    record('narration_compressions.jsonl',{**context,'version':VERSION,'start':started,'end':time.time(),
        'status':status,'error_type':error,'original_chars':len(raw),
        'retained_chars':len(narration(out.content)),'summary':summary,
        'original_sha256':hashlib.sha256(raw.encode()).hexdigest(),
        'tool_calls_unchanged':True,'control_metadata_unchanged':original_metadata(out.content)==metadata})
    return out


def provider_class(base_provider,summarize,record,scope_getter):
    class NarrationProvider(base_provider):
        def complete(self,state,tools,routing_context):
            turn=super().complete(state,tools,routing_context)
            if not eligible(turn):return turn
            context={'scope':scope_getter() or state.scope_id,'logical_scope':state.scope_id,
                'step':state.step,'actions':[{'name':c.name,'path':c.arguments.get('path'),
                    'paths':c.arguments.get('paths')} for c in turn.tool_calls]}
            record('narration_raw_turns.jsonl',{**context,'content':turn.content,
                'assistant_message':copy.deepcopy(turn.assistant_message),
                'usage':turn.usage,'route_info':turn.route_info})
            return compress_turn(turn,summarize,context,record)
    return NarrationProvider
