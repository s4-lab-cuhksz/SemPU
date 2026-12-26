"""Add a turn-local instruction after genuine tool replies. Never generate a plan or tool call."""
import json


def last_offer(messages):
    report_ids=set()
    latest=None
    for message in messages:
        parts=message.get('content')
        if not isinstance(parts,list): continue
        for b in parts:
            if not isinstance(b,dict): continue
            if message.get('role')=='assistant' and b.get('type')=='tool_use' and b.get('name')=='sp_report_frontier':
                report_ids.add(b.get('id'))
            if message.get('role')!='user' or b.get('type')!='tool_result' or b.get('tool_use_id') not in report_ids or b.get('is_error'): continue
            content=b.get('content',[])
            texts=[content] if isinstance(content,str) else [p.get('text','') for p in content if isinstance(p,dict)]
            for t in texts:
                try: obj=json.loads(t)
                except ValueError: continue
                if isinstance(obj,dict) and obj.get('status')=='offered' and obj.get('offerId'):
                    latest={k:obj[k] for k in ('offerId','revision','items')}
    return latest


def add_notice(body,name):
    if name=='sp_report_frontier':
        msg='Use sp_report_frontier now. Report all currently ready registered candidates from the observed evidence and account for deferred items. If none are ready, report that honestly. Ordinary tools resume after this control step.'
    elif name=='sp_decide_offer':
        offer=last_offer(body['messages'])
        msg=('Use sp_decide_offer now, with accept=true, your reason and your own concrete plan for both offered items. '
             'The verified candidate list defines file ownership. Submit only the parallel plan, decision and reason. The parent registers its independent verification separately. '
             'Do not read files, request ordinary tools or answer the business task on this decision turn.')
        if offer:
            items=[{k:item.get(k) for k in ('id','goal','writes','acceptance')} for item in offer['items']]
            msg+=' The last issued Offer receipt: '+json.dumps({'id':offer['offerId'],'revision':offer['revision'],'items':items},ensure_ascii=False)
    else:
        raise ValueError('Unexpected control tool')
    messages=body['messages']
    block={'type':'text','text':'[DSH-SP CURRENT CONTROL TURN] '+msg+' [/DSH-SP CURRENT CONTROL TURN]'}
    if messages and messages[-1].get('role')=='user':
        content=messages[-1]['content']
        if isinstance(content,str):
            content=[{'type':'text','text':content}]
        messages[-1]['content']=[*content,block]
    else:
        messages.append({'role':'user','content':[block]})
