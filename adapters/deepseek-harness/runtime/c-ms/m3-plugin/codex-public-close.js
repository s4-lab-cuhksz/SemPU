import {existsSync, readFileSync, renameSync, writeFileSync} from 'node:fs'
import {join} from 'node:path'
import {randomUUID} from 'node:crypto'

function replace(path, value) {
  const temporary = path + '.' + randomUUID()
  writeFileSync(temporary, JSON.stringify(value), {flag:'wx',mode:0o600})
  renameSync(temporary,path)
}

import {mergeDisposition} from './control-contract.mjs'
import {finishPublicDelivery} from './lean-public.mjs'
export function advisoryCases(cases, source) {
  return Object.entries(cases).map(([role,c])=>{
    const r=c.receipts.at(-1)
    const history=c.fieldHistory?.at(-1)
    return {role,status:r?.status??'not-run',onSubmittedSource:!!r && r.sourceDigest===source,
      caseId:r?.probeId??null,...(r?.status==='failed'?{differences:(r.checks??[]).filter(x=>x.passed===false).slice(0,2).map(x=>({
        path:x.path??'',expected:JSON.stringify(x.expected??null).slice(0,140),actual:x.present===false?'<absent>':JSON.stringify(x.actual??null).slice(0,140)}))}:{}),failedFields:history && history.attemptId===r?.attemptId ?
        history.items.filter(i=>i.status==='failed').map(i=>i.path) : []}
  })
}

// Read only native turn events. A patch message, local build, or import cannot
// establish that a native child turn finished.
export function createPublicClose({directory,integrationPair,book,merge,controller,delivery,verifyReturned,childSession,semanticState,joinTimeoutMs=600_000}) {
  if(!Number.isFinite(joinTimeoutMs) || joinTimeoutMs<=0 || joinTimeoutMs>3_600_000) throw Error('Invalid join deadline')
  const latest=join(directory,'codex-public-close.json')
  const timeline=join(directory,'codex-child-turns.json')
  const deadlineFile=join(directory,'codex-join-deadlines.json')
  const turns=existsSync(timeline)?JSON.parse(readFileSync(timeline,'utf8')):{}
  const listeners=new Set()
  const members=()=>book.all()
  function observe(session,event) {
    if(!['turn/start','turn/end'].includes(event.type) || !Number.isSafeInteger(event.seq)) return
    const id=session.id
    if(!book.child(id) || (turns[id]?.seq??-1)>=event.seq) return
    if(event.type==='turn/start' && turns[id] && !['running','unobserved'].includes(turns[id].state) && existsSync(deadlineFile)){
      const deadlines=JSON.parse(readFileSync(deadlineFile,'utf8'))
      delete deadlines[id]
      replace(deadlineFile,deadlines)
    }
    turns[id]={seq:event.seq,turn:event.data?.turn??null,
      state:event.type==='turn/start'?'running':(event.data?.reason?.kind??'ended-unknown')}
    replace(timeline,turns)
    for(const changed of [...listeners]) changed()
  }
  function branches() {
    const adopted=new Set(merge.importedItems())
    return members().map(c=>{
      const item=c.item.id, receipt=book.received(item)
      const id=book.boundId(item)
      return {item,childId:id,nativeTurn:c.origin==='semantic-eu'?'not-applicable':id?(turns[id]?.state??'unobserved'):'unbound',...(c.origin==='semantic-eu'?{semanticState:semanticState(id)}:{}),
        checkedPatchReceived:!!receipt,adopted:adopted.has(item)}
    })
  }
  function record(fields) {
    const rows=branches()
    const result={...fields,branches:rows,mergeDisposition:mergeDisposition(rows),
      selectedSource:fields.retainedReady?'retained-snapshot':fields.publicDeliveryVerified?'current-verified-source':'unconfirmed',
      conflictResolution:controller.offer()?.conflictResolution??null,officialStrict:null}
    replace(latest,result)
    return result
  }
  async function awaitOutcomes(signal) {
    const unfinished=()=>branches().filter(b=>b.childId && ['running','unobserved'].includes(b.nativeTurn))
    const pending=unfinished()
    if(!pending.length)return {status:'settled',pending:[]}
    const deadlines=existsSync(deadlineFile)?JSON.parse(readFileSync(deadlineFile,'utf8')):{}
    for(const b of pending) deadlines[b.childId]??=Date.now()+joinTimeoutMs
    replace(deadlineFile,deadlines)
    const stopAt=Math.max(...pending.map(b=>deadlines[b.childId]))
    if(stopAt>Date.now()) await new Promise((resolve,reject)=>{
      const done=()=>{
        clearTimeout(timer)
        listeners.delete(changed)
        signal?.removeEventListener('abort',done)
        if(signal?.aborted) reject(signal.reason??Error('Join aborted'))
        else resolve()
      }
      const changed=()=>{if(!unfinished().length)done()}
      const timer=setTimeout(done,Math.max(0,stopAt-Date.now()))
      listeners.add(changed)
      signal?.addEventListener('abort',done,{once:true})
      if(signal?.aborted)done()
      else changed()
    })
    const remaining=unfinished().map(b=>b.childId)
    return {status:remaining.length?'timed-out':'settled',pending:remaining}
  }
  async function finishPublic(joined,signal,checked) {
    try {checked??=await verifyReturned(signal)}
    catch(error){
      signal.throwIfAborted()
      return record({status:'public-check-unavailable',joined,publicDeliveryVerified:false,
        reason:String(error.message??error).slice(0,260),next:'Check the reported error and retry the public verification.'})
    }
    signal.throwIfAborted()
    if(checked?.coveragePrompt) return record({status:'semantic-check-requested',joined,
      publicDeliveryVerified:false,checkId:checked.checkId,sourceDigest:checked.sourceDigest,
      semanticCoverage:checked.semanticCoverage,next:checked.coveragePrompt})
    return finishPublicDelivery({joined,delivery,comparison:integrationPair,checked,record:fields=>
      record({...fields,...(checked?.semanticCoverage && fields.sourceDigest===checked.sourceDigest && fields.publicDeliveryVerified
        ? {semanticCoverage:checked.semanticCoverage}:{})})})
  }
  async function submit(signal,atStop=false) {
    signal?.throwIfAborted()
    for(const claim of members()){
      const session=childSession?.(book.boundId(claim.item.id))
      const cut=session?.inheritedEventCount
      if(Number.isSafeInteger(cut) && cut>=0){
        for(const e of session.snapshotEvents(cut))observe(session,e)
      }
    }
    if(branches().some(b=>!b.childId))return record({status:'unconfirmed-child-identity',publicDeliveryVerified:false})
    const joined=await awaitOutcomes(signal)
    signal?.throwIfAborted()
    if(joined.pending.length)
      return record({status:'join-timed-out',joined,publicDeliveryVerified:false})
    if(controller.offer()?.status==='accepted')
      return record({status:'offer-awaiting-delivery-or-closure',joined,publicDeliveryVerified:false})
    const unadopted=branches().filter(b=>b.checkedPatchReceived && !b.adopted)
    if (unadopted.length && controller.offer()?.status==='delivered') {
      if (atStop && verifyReturned) {
        try {
          const checked=await verifyReturned(signal)
          signal?.throwIfAborted()
          if (branches().every(b=>b.checkedPatchReceived && b.adopted))
            return finishPublic(joined,signal,checked)
        } catch (error) {
          signal?.throwIfAborted()
          return record({status:'checked-merge-unresolved-at-stop',joined,submissionBlocked:true,publicDeliveryVerified:false,
            items:unadopted.map(b=>b.item),reason:String(error.message??error).slice(0,500)})
        }
      }
      return record({status:'checked-patches-awaiting-import',joined,publicDeliveryVerified:false,items:unadopted.map(b=>b.item),
        next:'Run sp_verify_public to adopt and rebuild. On a parent write conflict, inspect the path and use sp_close_offer with a reason to keep the parent edit.'})
    }
    return finishPublic(joined,signal)
  }
  let reminded=false
  async function stop(signal) {
    const result=await submit(signal,true)
    if(result.status==='semantic-check-requested')return result.next
    if(result.publicDeliveryVerified || result.retainedReady || reminded)return null
    reminded=true
    return 'Current public delivery status: '+result.status+
      '. '+(result.next??'')+' Resolve any open branch or delivery issue, then run sp_verify_public and sp_submit. The journal preserves unresolved evidence.'
  }
  return {branches,observe,submit,stop}
}
