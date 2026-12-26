"""Keep the DeepSeek-only singleton control view at the provider boundary."""

NOTICE = {
    'sp_report_frontier': (
        'Call sp_report_frontier now. This turn only reports work that is ready from the evidence IDs in the '
        'latest frontier notice. Put other targets in deferred. If none are ready, send an empty items array '
        'and explain why. Ordinary file reads and edits resume after this control turn.'
    ),
    'sp_decide_offer': (
        'Call sp_decide_offer now. Use the latest Offer receipt to submit accept=true, your reason, '
        'and a concrete plan for both items. Ordinary tool actions resume after this control turn.'
    ),
}


def bind(boundary):
    prepare=boundary.prepare

    def project(body):
        payload,session,names,forced,eligible,seen=prepare(body)
        if forced not in NOTICE:
            return payload,session,names,forced,eligible,seen
        match=[tool for tool in payload['tools'] if tool['name']==forced]
        if len(match)!=1:
            raise ValueError('DeepSeek control choice has no unique declared tool')
        payload['tools']=match
        block={'type':'text','text':'[DSH-SP CURRENT CONTROL TURN] '+NOTICE[forced]+' [/DSH-SP CURRENT CONTROL TURN]'}
        messages=payload['messages']
        if messages and messages[-1]['role']=='user':
            original=messages[-1]['content']
            if isinstance(original,str):
                original=[{'type':'text','text':original}]
            messages[-1]={**messages[-1],'content':[*original,block]}
        else:
            messages.append({'role':'user','content':[block]})
        return payload,session,{forced},forced,eligible,seen

    boundary.prepare=project
    return boundary
