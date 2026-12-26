// The parent chooses all public field names, event labels, directions and predicted values.
// A receipt checks whether its proposed interpretation can distinguish and join work items.
const string = {type:'string'}
const record = properties => ({type:'object',properties,required:Object.keys(properties),additionalProperties:false})
const phase = record({producer:string,transfer:string,consumer:string})
export const correspondenceSchema = record({
  publicQuote:{type:'string',description:'Copy a short exact excerpt from TASK.md that supports the relation.'},
  inputList:string,recordList:string,kindKey:string,workKey:string,actorKey:string,fromKey:string,toKey:string,
  routes:{type:'array',minItems:2,maxItems:6,items:phase}
})
export const correspondenceHelp = 'Independently derive the schema from public TASK.md and examples. Before freezing, supply correspondence with an exact publicQuote, the top-level input work-list and output record-list names (inputList, recordList), and your chosen native field names for record kind, work identity, local participant and transfer endpoints (kindKey,workKey,actorKey,fromKey,toKey). In routes give producer/transfer/consumer kind labels for each direction. A consumer may be a local operation that consumes a transfer; do not invent a separate acknowledgement. Use at least two distinct input work items and predict the complete output. Check that each transfer uniquely joins the producer and consumer for that work item in sequence. Explain inferred fields and any ambiguity in basis. No expected events are supplied.'

function requireThat(condition,message) {
  if (!condition) throw new Error('Correspondence: '+message)
}
const field = (object,key) => object && Object.hasOwn(object,key) ? object[key] : undefined
const text = v => typeof v==='string' && v.trim().length>0 && v.length<=160
const participant = v => Number.isSafeInteger(v) || text(v)

export function verifyTransfers(spec, output, publicText) {
  const map=spec.correspondence
  requireThat(map && typeof map==='object','supply a mapping derived from the public interface')
  const {publicQuote,inputList,recordList,kindKey,workKey,actorKey,fromKey,toKey,routes}=map
  requireThat(typeof publicQuote==='string' && publicQuote.trim().length>=12 && publicQuote.length<=800 &&
    (publicText===undefined || publicText.includes(publicQuote.trim())), 'quote an exact public requirement from TASK.md')
  requireThat([inputList,recordList,kindKey,workKey,actorKey,fromKey,toKey].every(text) &&
    new Set([kindKey,workKey,fromKey,toKey]).size===4 && actorKey!==kindKey && actorKey!==workKey,
    'choose distinct fields for the participants, kind and work identity')
  const work=field(spec.input,inputList), events=field(output,recordList)
  requireThat(Array.isArray(work) && work.length>=2 && new Set(work.map(item=>JSON.stringify(item))).size>=2,
    'the input must contain at least two distinct work items')
  function reject(code,detail){throw Object.assign(new Error('Correspondence: '+detail),{code})}
  if(!Array.isArray(events)||events.length===0)reject('predicted-record-list',
    'recordList '+JSON.stringify(recordList)+' must select a nonempty top-level array in your predicted structural output; supplied keys: '+Object.keys(output??{}).slice(0,16).join(', '))
  if(!Array.isArray(routes)||routes.length<2||routes.length>6)reject('route-count','routes must contain 2 to 6 entries')
  if(routes.some(r=>!r||typeof r!=='object')||new Set(routes.map(r=>r.transfer)).size!==routes.length)
    reject('transfer-labels','each declared route needs a distinct transfer label')
  const labels=new Set()
  const covered=new Set()
  const pairs=[]
  for (const route of routes) {
    const {producer,transfer,consumer}=route
    requireThat([producer,transfer,consumer].every(text) && producer!==transfer && transfer!==consumer,
      'supply producer, transfer and consumer labels from the public interface')
    labels.add(producer); labels.add(transfer); labels.add(consumer)
    const usedProducers=new Set(), usedConsumers=new Set(), seenWork=new Set()
    const at=(kind,endpoint,id)=>events.flatMap((row,i)=>
      field(row,kindKey)===kind && field(row,actorKey)===endpoint && field(row,workKey)===id ? [i] : [])
    for(const [index,event] of events.entries()) {
      if(field(event,kindKey)!==transfer) continue
      const id=field(event,workKey), src=field(event,fromKey), dst=field(event,toKey)
      requireThat(Number.isSafeInteger(id) && id>=0 && id<work.length && participant(src) &&
        participant(dst) && src!==dst, 'each transfer needs a resolvable work identity and distinct endpoints')
      const before=at(producer,src,id), after=at(consumer,dst,id)
      requireThat(before.length===1 && after.length===1 && before[0]<index && index<after[0] &&
        !usedProducers.has(before[0]) && !usedConsumers.has(after[0]),'transfer has no unique ordered producer/consumer match')
      usedProducers.add(before[0]); usedConsumers.add(after[0]); seenWork.add(id)
      for(const n of [before[0],index,after[0]]) covered.add(n)
      pairs.push({work:id,kind:transfer,source:src,target:dst,producerIndex:before[0],transferIndex:index,consumerIndex:after[0]})
    }
    requireThat(seenWork.size===work.length,'each work item must exercise every declared direction')
  }
  requireThat(covered.size===events.length && events.every(e=>labels.has(field(e,kindKey))),
    'the mapping leaves an event unmatched')
  const edges=new Set(pairs.map(p=>JSON.stringify([p.work,p.source,p.target])))
  requireThat(pairs.every(p=>edges.has(JSON.stringify([p.work,p.target,p.source]))),
    'each work item must exercise both directions across its participating endpoints')
  return {workItems:work.length,matchedTransfers:pairs.length,pairs}
}
