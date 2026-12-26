import {createHash} from 'node:crypto'

export const digest = value => createHash('sha256').update(JSON.stringify(value)).digest('hex')
export const bounded = (s,n) => typeof s==='string' && Buffer.byteLength(s)<=n
export function ensure(value, message) { if (!value) throw Error(message) }
export const compare = (a,b) => a<b?-1:a>b?1:0
export const stamp = files => digest([...files].sort(([a],[b])=>compare(a,b)))

const system='Implement the assigned independent work using only the checkpoint and owned outputs supplied here. Return one JSON object with summary, files (array of {path,text} for each owned file, with full contents), and issues (a list of unresolved observations for the parent, empty if none). If the evidence is insufficient return {"status":"insufficient"}. On repair, use the host check difference and the previous candidate. Local acceptance is determined by the host.'

async function propose({llm,route,signal,order,input,onUsage}) {
  const options={...route,signal,system,messages:[{role:'user',content:[{type:'text',text:JSON.stringify(input)}]}]}
  let answer=null, terminal=false, bytes=0
  for await(const chunk of llm.stream(options)){
    ensure(!terminal,'Unexpected event after terminal')
    if(chunk.type==='usage')onUsage(chunk.usage)
    if(chunk.type==='block-start')ensure(chunk.blockType==='text','Expected a text-only branch')
    if(chunk.type==='text-delta'){
      bytes+=Buffer.byteLength(chunk.text)
      ensure(bytes<=32768,'Branch response too large')
    }
    if(chunk.type==='tool-call-delta'||chunk.type==='reasoning-delta')throw Error('Unexpected branch capability')
    if(chunk.type==='block-end'){
      ensure(answer===null && chunk.block.type==='text' && bounded(chunk.block.text,32768),'Invalid branch output')
      answer=chunk.block.text
    }
    if(chunk.type==='finish'){
      const reason=chunk.reason
      ensure(reason.kind==='stop','Model terminal '+reason.kind+(reason.failure?.code?' ('+reason.failure.code+')':''))
      terminal=true
    }
  }
  ensure(terminal && answer!==null,'Incomplete model response')
  let value
  try { value=JSON.parse(answer) }
  catch { throw Object.assign(new Error('EU returned invalid JSON; no candidate files from this response were applied.'),{code:'EU_INVALID_JSON',responseDigest:digest(answer)}) }
  ensure(value?.status!=='insufficient','Insufficient branch evidence')
  ensure(bounded(value?.summary,1000) && value.summary.trim() && Array.isArray(value.files),'Invalid branch result')
  const files=value.files.map(f=>{
    ensure(order.writes.includes(f.path) && bounded(f.text,32768),'Undeclared or invalid branch output')
    return {path:f.path,text:f.text}
  }).sort((a,b)=>compare(a.path,b.path))
  ensure(digest(files.map(f=>f.path))===digest(order.writes),'Missing or duplicate output')
  const issues=value.issues??[]
  ensure(Array.isArray(issues) && issues.length<=8 && issues.every(i=>bounded(i,512)&&i.trim()),'Invalid unresolved observations')
  return {summary:value.summary,files,issues}
}

export async function runExecutionUnit({llm,route,signal,order,checkers,event,maxRepairs}){
  let prior=null
  for(let attempt=1;attempt<=1+maxRepairs;attempt++){
    signal?.throwIfAborted()
    // Supply public obligations but keep the host checker and frozen case out of model input.
    const payload={...order,checks:order.checks.map(c=>({id:c.id,version:c.version})),...(prior?{repair:prior}:{})}
    event('model-intent',{attempt,inputDigest:digest(payload)})
    let usage=null
    let result
    try {result=await propose({llm,route,signal,order,input:payload,onUsage:u=>{
      ensure(usage===null && [u?.inputTokens,u?.outputTokens].every(n=>Number.isSafeInteger(n)&&n>=0),'Invalid usage')
      usage=u
      event('model-usage',{attempt,usage:u})
    }})}catch(error){
      if(error.code!=='EU_INVALID_JSON' || !usage)throw error
      const rejection={attempt,code:error.code,responseDigest:error.responseDigest,
        reason:error.message,next:'Return exactly one JSON object with summary, files and issues. No introduction or markdown.'}
      event('response-rejected',rejection)
      if(attempt>maxRepairs)throw error
      prior={...prior,rejection}
      continue
    }
    ensure(usage,'Missing branch usage')
    event('model-candidate',{attempt,...result})
    const view=new Map(order.inputs.map(f=>[f.path,f.text]))
    for(const file of result.files)view.set(file.path,file.text)
    const receipts=[]
    for(const check of order.checks){
      signal?.throwIfAborted()
      // The same registered procedure, version and frozen case are used for every attempt.
      const outcome=await checkers.get(check.id).run(new Map(view),structuredClone(check.input),signal)
      ensure(typeof outcome?.passed==='boolean' && bounded(outcome.detail,1024),'Invalid local-check receipt')
      const receipt={id:check.id,caseDigest:digest(check),passed:outcome.passed,detail:outcome.detail}
      receipts.push(receipt)
      event('local-check',{attempt,...receipt})
    }
    if(receipts.every(r=>r.passed)){
      const delivery={...result,checks:receipts,deferred:order.deferred,checkpoint:order.checkpoint.digest}
      event('delivery',{attempt,artifactDigest:digest(result.files),deferred:order.deferred})
      return delivery
    }
    ensure(attempt<=maxRepairs,'Local obligations unresolved')
    prior={files:result.files,checks:receipts}
  }
}
