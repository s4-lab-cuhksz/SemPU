import {createHash} from 'node:crypto'

// The model receives text only; the identity below is recovered from the
// committed native user/message, never inferred from that text.
export function noticeIndex(events){
  const entries=new Map(),other=new Set()
  for(const e of events){
    if(e.type!=='user/message')continue
    const d=e.data,s=d?.source,parts=d?.content
    if(!Array.isArray(parts))continue
    for(const b of parts){
      if(b.type!=='text'||typeof b.text!=='string')continue
      const key=createHash('sha256').update(b.text).digest('hex')
      if(s?.kind!=='semserve-m5-frontier'||s.form!=='notice'||!Number.isSafeInteger(s.generation)||
         !d.id||parts.length!==1||entries.has(key)){other.add(key);continue}
      entries.set(key,{generation:s.generation,id:d.id})
    }
  }
  for(const k of other)entries.delete(k)
  return Object.fromEntries(entries)
}

export function readFrontierNotice(session,id){
  if(typeof id!=='string'||!id||id.length>256)throw Error('A native notice ID is required')
  const event=session.snapshotEvents().find(e=>e.type==='user/message' && e.data?.id===id &&
    e.data.source?.kind==='semserve-m5-frontier' && e.data.source.form==='notice')
  if(!event)throw Error('Frontier notice not present in this parent session')
  return {status:'archived-frontier',generation:event.data.source.generation,
    nativeMessage:id,currentAuthority:false,content:event.data.content}
}

