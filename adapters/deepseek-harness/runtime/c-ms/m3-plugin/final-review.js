import {advisoryCases} from './codex-public-close.js'
import {disputedSelfCheck} from './unresolved.js'
import {witness,witnessHelp,observed} from './retention.js'
import {deferred,resolveSelfCase} from './resolution.js'
import {streamStopReview} from './stream-stop.js'
import {inspectDelivery} from './delivery.js'
import {streamProfile,planFrames,freezeFrames} from './transcript.js'
import {profile,operation,markerPlan} from './output-proof.js'
import {recovery} from './recovery.js'
import {predictionHelp,checkPublicEnvelope} from './prediction.js'
import {streaming,help} from './boundary.js'
import {coverageAdvice} from './coverage.js'
import {reviewState} from './review-routing.js'
import {prepareCase} from './public-calculation.js'
import {evaluate as calculate} from './oracle-review.js'
import {createHash,randomUUID} from 'node:crypto'
import {existsSync,lstatSync,mkdirSync,readFileSync,realpathSync,renameSync,writeFileSync} from 'node:fs'
import {join,relative,resolve} from 'node:path'
import {isDeepStrictEqual} from 'node:util'
import {fieldFlow} from './field-flow.js'
import {validateCase} from './contract-probe.js'

const hash=bytes=>createHash('sha256').update(bytes).digest('hex')
const normalize=text=>text.trim().replace(/\s+/g,' ')
const read=file=>JSON.parse(readFileSync(file,'utf8'))
const edgeHelp=witnessHelp+' For byte streams only: '+predictionHelp+' '+help+' '+'Use sp_check_boundary. Quote a short exact passage of the public interface, explain which valid boundary differs from your first case and why. Supply a distinct legal input and expected output assertions derived from that rule before executing it.'

export function createFinalReview({stateDirectory,workspaceRoot,repairPaths,publicInputs,publicText,publicInstruction=publicText,wholeTolerance=false,sourceDigest,boundary,probe,replay,openHelper=()=>false,requireRootEdit=true}) {
  const dir=join(stateDirectory,'final-review'), file=join(dir,'state.json')
  mkdirSync(dir,{recursive:true,mode:0o700})
  const examples=publicInputs.map(x=>typeof x==='string'?read(join(workspaceRoot,x)):x)
  const documents=normalize(publicText)
  const state=existsSync(file)?read(file):{version:1,cases:{},events:[]}
  const coverage=()=>coverageAdvice(publicInstruction,state.cases,sourceDigest())
  const flow=fieldFlow({state,persist,sourceDigest,workspaceRoot,stateDirectory,publicText,wholeTolerance})
  const sampleFile=join(workspaceRoot,'public_expected.json')
  const terminal=profile(publicText,examples,existsSync(sampleFile)?read(sampleFile):null)
  const stream=streamProfile(terminal,publicText,existsSync(sampleFile)?read(sampleFile):null)
  const streamIO=!!terminal || /(?:short reads?|partial reads?|分段读取|短读)/iu.test(publicText) && /(?:bytes? from|byte stream|read\(|字节流|字节读取)/iu.test(publicText)
  const recover=recovery({terminal,state,persist,flow,probe,publicText,sourceDigest,lock,entry,saveReceipt})
  let busy=false
  const writes=new Map()
  function observe(event) {
    if(event.type==='tool/call' && ['write','edit'].includes(event.data.name)) {
      let args
      try {args=JSON.parse(event.data.arguments)} catch {return}
      const filename=args?.file_path??args?.path??args?.filePath
      if(typeof filename!=='string') return
      const path=relative(workspaceRoot,resolve(workspaceRoot,filename))
      const interested=Object.values(state.cases).flatMap(c=>c.diagnoses.filter(d=>d.attemptId===last(c)?.attemptId&&d.path===path))
      if(interested.length) writes.set(event.data.callId,{path,interested,beforeCallHash:implementationHash(path)})
    }
    if(event.type!=='tool/result') return
    const message=event.data.message
    flow.release(message?.toolCallId)
    const write=writes.get(message?.toolCallId)
    if(!write) return
    writes.delete(message.toolCallId)
    if(message.isError) return
    const after=implementationHash(write.path)
    if(after===write.beforeCallHash) return
    for(const diagnosis of write.interested) diagnosis.parentEdit={callId:message.toolCallId,beforeCallSha256:write.beforeCallHash,after}
    flow.written({callId:message.toolCallId,path:write.path})
    persist({event:'parent-source-edit',path:write.path,beforeCallSha256:write.beforeCallHash,after,callId:message.toolCallId})
  }
  function persist(event) {
    state.events.push({...event,at:Date.now()})
    const tmp=file+'.'+randomUUID()
    writeFileSync(tmp,JSON.stringify(state),{flag:'wx',mode:0o600})
    renameSync(tmp,file)
  }
  function implementationHash(path) {
    if(typeof path!=='string'||path.split('/').some(x=>!x||x==='.'||x==='..')||
       (!repairPaths.includes(path)&&!openHelper(path))) throw new Error('Select a registered implementation file or its permitted source helper.')
    const full=resolve(workspaceRoot,path)
    if(!full.startsWith(realpathSync(workspaceRoot)+'/')||realpathSync(full)!==full||!lstatSync(full).isFile()) throw new Error('Invalid implementation file')
    return hash(readFileSync(full))
  }
  function last(c) {return c?.receipts.at(-1)}
  function describe(c) {
    const r=last(c)
    if(!r) return {status:'unexecuted'}
    return {...(r.boundaryEvidence?{boundaryEvidence:r.boundaryEvidence}:{}),partitionChecks:(r.checks??[]).filter(x=>x.partition).map(x=>({path:x.path,...x.partition})),
      fieldLedger:flow.view(c),status:r.status,caseId:r.probeId,caseSha256:r.caseSha256,sourceDigest:r.sourceDigest,
      checks:r.checks?.filter(x=>!x.passed).slice(0,4),error:r.error,correspondence:r.correspondence,next:
        r.status==='failed'?'Inspect fieldLedger.unresolved and regressions, use sp_review_fields to page through everything. Select one failed fieldId. Diagnose its specific implementation cause with sp_diagnose_case before one edit, then call sp_verify_root immediately. Repeat while actionable discrepancies remain. If you suspect the frozen expectation, call sp_check_expectation with a fresh public-rule calculation before changing anything on that basis. Do not remove passing fields.':undefined}
  }
  function saveReceipt(c,r) {
    if(!['passed','failed'].includes(r?.status)) return r
    if(!r.probeId||r.caseSha256!==hash(JSON.stringify(c.spec))||r.sourceDigest!==sourceDigest()) throw new Error('Verification receipt identity changed')
    if(r.status==='passed') delete c.recoveryPending
    c.receipts.push(r)
    flow.record(c,r)
    persist({event:'case-result',caseId:r.probeId,status:r.status,caseSha256:r.caseSha256,sourceDigest:r.sourceDigest})
    return describe(c)
  }
  async function execute(c,initial,signal) {
    const prior=last(c)
    const current=sourceDigest()
    async function resolveUnavailable(){
      await resolveSelfCase({c,state,source:current,sourceDigest,terminal:stream??terminal,probe,signal,persist})
      return c.resolution?.sourceDigest===current?c.resolution:c.unavailable
    }
    if(c.unavailable?.sourceDigest===current) return resolveUnavailable()
    if(prior?.sourceDigest===current) return describe(c)
    if(prior?.status==='failed') {
      const d=c.diagnoses.find(x=>{
        if(x.attemptId!==prior.attemptId) return false
        const after=implementationHash(x.path)
        return after!==x.before && (!requireRootEdit||x.parentEdit?.after===after)
      })
      if(!d && !state.pendingFieldEdit && !(c.recoveryPending && !streamIO)) return {...describe(c),status:'diagnosis-and-implementation-repair-required'}
    }
    let receipt
    try { receipt=c.streamPlan?await probe.transcript(c.spec,stream.prompt,prior,signal):c.markerPlan?await probe.marker(c.markerPlan,c.reference,signal):prior?await replay(c.spec,signal,prior):await initial() }
    catch(error) {
      signal?.throwIfAborted()
      receipt={status:'unavailable',reason:String(error.message)}
    }
    if(['passed','failed'].includes(receipt?.status)) return saveReceipt(c,receipt)
    c.unavailable={status:'unavailable',reason:String(receipt?.reason??receipt?.error??receipt?.status).slice(0,500),
      sourceDigest:current,next:'Inspect the saved verification issue. If the frozen worker limit is exhausted, finish with unresolved verification and report the limitation.'}
    persist({event:'case-unavailable',...c.unavailable})
    return resolveUnavailable()
  }
  async function lock(operation) {
    if(busy) throw new Error('Parent verification in progress; await its result.')
    busy=true
    try {return await operation()} finally {busy=false}
  }
  function entry(spec,extra={}) {return {spec,receipts:[],diagnoses:[],...extra}}
  function diagnose({caseId,path,cause,fieldId,hypothesis='implementation'}) {
    if(busy) throw new Error('Wait for the current check.')
    const c=Object.values(state.cases).find(c=>last(c)?.probeId===caseId)
    if(!c||last(c).status!=='failed') throw new Error('Choose an observed failing case ID.')
    if(typeof cause!=='string'||cause.trim().length<8||cause.length>1200) throw new Error('State a specific suspected cause and the relevant observed mismatch.')
    const reviewFirst=flow.select(c,fieldId,hypothesis)
    if(reviewFirst) return reviewFirst
    const r=last(c), before=implementationHash(path)
    state.fieldFocus={caseId,attemptId:r.attemptId,path,fieldId}
    if(!c.diagnoses.some(d=>d.attemptId===r.attemptId&&d.path===path&&d.fieldId===fieldId)) {
      c.diagnoses.push({attemptId:r.attemptId,path,before,cause,fieldId})
      persist({event:'diagnosed',caseId,attemptId:r.attemptId,path,before,cause,fieldId})
    }
    persist({event:'field-selected',...state.fieldFocus})
    return {status:'diagnosed',caseId,path,fieldId,next:'Use native write/edit on this implementation file and run sp_verify_root. The original input and expected output will be reused.'}
  }
  function verify(signal) {
    return lock(async()=>{
      const p=boundary.plan()
      if(!p) return {primary:{status:'missing-plan'},next:'First use sp_plan_contract to freeze the main case.'}
      const c=state.cases.primary??=entry(p.spec)
      if(!isDeepStrictEqual(c.originalSpec??c.spec,p.spec)) throw new Error('Original root prediction changed')
      const primary=await execute(c,()=>boundary.execute(signal),signal)
      const edge=state.cases.edge?await execute(state.cases.edge,()=>probe.run(state.cases.edge.spec,signal),signal):{status:'not-registered'}
      const challenge=state.cases.challenge
        ? await execute(state.cases.challenge,()=>probe.run(state.cases.challenge.spec,signal),signal) : null
      let marker=null
      if(terminal){
        let c=state.cases.marker
        if(!c){
          const plan=markerPlan(terminal)
          if(plan){
            const reference=await probe.observeOutput(operation(terminal,plan.input),signal)
            c=state.cases.marker=entry(plan.spec,{markerPlan:plan,reference})
            persist({event:'marker-tail-plan',caseSha256:hash(JSON.stringify(plan.spec)),referenceStatus:reference.status})
          }
        }
        if(c) marker=await execute(c,()=>probe.marker(c.markerPlan,c.reference,signal),signal)
      }
      let transcript=null
      if(stream){
        let c=state.cases.transcript
        if(!c){
          const plan=planFrames(stream)
          const reference=await probe.observeOutput(operation(stream,plan.input),signal)
          const spec=freezeFrames(stream,plan,reference)
          if(spec) {
            c=state.cases.transcript=entry(spec,{streamPlan:plan,reference})
            persist({event:'transcript-frozen',caseSha256:hash(JSON.stringify(spec)),referenceStatus:reference.status})
          } else {
            transcript={status:'unavailable',reason:reference.reason??'The public reference did not establish all four observations'}
            persist({event:'transcript-reference-unavailable',reason:transcript.reason})
          }
        }
        if(c) transcript=await execute(c,null,signal)
      }
      const delivery=await inspectDelivery({p:stream,state,probe,sourceDigest,signal,persist})
      flow.completeReplay(sourceDigest())
      return {...(delivery?{delivery}:{}),...(transcript?{transcript,
        transcriptAction:'Review each frame under ordinary and fragmented reads. A redraw or intermediate delimiter can precede completion of the same submitted action. Compare the independently observed command output and subsequent ready prompt; check the full frame, EOF and earlier passing fields on the same input after a repair. Use sp_review_fields with transcript.caseId, diagnose and edit the failed field, then sp_verify_root replays the identical case and delimiter tail on the changed source.'}:{}),primary,edge,...(marker?{markerTail:marker,
        markerAction:marker.status==='failed'?'Pending bytes were measured after the delimiter. Use sp_review_fields and sp_diagnose_case on markerTail.caseId, edit the reader, then sp_verify_root will replay the same input.':null}:{}),...(challenge?{challenge}:{}),coverage:coverage(),next:primary.next??edge.next??challenge?.next??(edge.status==='not-registered'?edgeHelp:undefined)}
    })
  }
  function checkBoundary({quote,contrast,rivalOutput,additional=false,...args},signal) {
    return lock(async()=>{
      const p=boundary.plan()
      if(!p||!last(state.cases.primary)) throw new Error('Run sp_verify_root with the primary prediction first.')
      if(!streamIO) { delete args.actionPath; delete args.omittedExpected }
      if(streamIO) {
        checkPublicEnvelope(args.input,args.actionPath,examples)
        if(!Object.hasOwn(args,'actionPath') || !Object.hasOwn(args,'omittedExpected')) throw new Error(predictionHelp)
      }
      const spec=validateCase(prepareCase(args,publicText,calculate))
      if(typeof quote!=='string'||normalize(quote).length<8||quote.length>600||!documents.includes(normalize(quote))) throw new Error('quote must match an exact public interface passage (8–600 characters).')
      if(typeof contrast!=='string'||contrast.trim().length<8||contrast.length>600) throw new Error('Explain the valid boundary, what changes relative to the primary case, and the predicted consequence.')
      if([p.spec.input,...examples].some(x=>isDeepStrictEqual(x,spec.input))) throw new Error('Choose a different legal input from both the registered primary case and published examples.')
      if(streamIO && !Object.hasOwn(spec,'actionPath')) throw new Error(help)
      const competing=streamIO?null:witness(spec,rivalOutput)
      const role=additional?'challenge':'edge'
      const c=state.cases[role]
      if(additional && !c) {
        const current=sourceDigest()
        if(!(!streamIO && competing && Object.values(state.cases).some(c=>c.recoveryPending || c.oracleMemo?.some(m=>m.result.status==='inconclusive'))) && !['primary','edge'].every(k=>last(state.cases[k])?.status==='passed' && last(state.cases[k]).sourceDigest===current))
          throw new Error('Replay and pass the two existing cases on this source before adding a challenge.')
        if(isDeepStrictEqual(spec.input,state.cases.edge?.spec.input))
          throw new Error('Change an input condition relative to the frozen edge case.')
      }
      const replaceInvalid=(deferred(c,sourceDigest()) && !isDeepStrictEqual(spec,c.spec)) || c?.invalidControl && last(c)?.status==='passed' && !isDeepStrictEqual(c.spec.input,spec.input)
      if(c&&!replaceInvalid&&!isDeepStrictEqual(spec,c.spec)) throw new Error('The second case is frozen. Use sp_verify_root to replay it.')
      if(!c || replaceInvalid) {
        if(Object.hasOwn(spec,'actionPath')) {
          const result=await probe.checkOmission(spec,signal)
          persist({event:'boundary-prefreeze',role,proposalSha256:hash(JSON.stringify(spec)),...result})
          if(result.status!=='admitted') return {...result,frozen:false,next:predictionHelp}
        }
        state.cases[role]=entry(spec,{quote,contrast,...(competing?{witness:competing}:{}),...(replaceInvalid?{
          supersededInvalidControl:c,previousVersion:c,recoveryPending:{reason:'replacement-awaits-successful-replay'}
        }:{})})
        persist({event:'boundary-frozen',role,quote,contrast,caseSha256:hash(JSON.stringify(spec))})
      }
      const result=await execute(state.cases[role],()=>probe.run(spec,signal),signal)
      return {...result,coverage:coverage()}
    })
  }
  function beforeSubmit() {
    const tc=state.cases.transcript
    if(stream && (!tc || last(tc)?.status!=='passed' || last(tc)?.sourceDigest!==sourceDigest()))
      return {status:'parent-verification-required',role:'transcript',certified:false,case:tc?describe(tc):null,
        next:'Use sp_verify_root. Resolve discrepancies on the frozen transcript and replay on the final source.'}
    const mc=state.cases.marker
    if(mc && (last(mc)?.status!=='passed'||last(mc)?.sourceDigest!==sourceDigest())) return {status:'parent-verification-required',
      role:'marker',certified:false,case:describe(mc),next:'Check the frozen delimiter/suffix result, diagnose its failed field, edit and replay with sp_verify_root.'}
    const pending=recover.open()
    if(pending) return {status:'parent-verification-required',certified:false,
      next:pending.invalidControl?'Register a new valid boundary; the omitted action could not reach EOF.':
        'Complete the independent field check, then replay the same input with sp_verify_root.'}
    const source=sourceDigest()
    for(const role of (state.cases.challenge?['primary','edge','challenge']:['primary','edge'])) {
      const c=state.cases[role], r=last(c)
      if(deferred(c,source) || c?.retentionDeferred?.sourceDigest===source) continue
      if(c?.unavailable?.sourceDigest===source) return {role,...(c.resolution?.sourceDigest===source?c.resolution:c.unavailable)}
      if(!busy && r?.status==='failed' && r.sourceDigest===source) {
        const routed=reviewState(c)
        if(routed.seen.includes('no-observed-output') || routed.deferred.length) {
          return {status:'parent-verification-required',role,case:describe(c),certified:false,
            deferredFields:routed.deferred,noObservedOutput:routed.seen.includes('no-observed-output'),
            next:'Keep this self-check unresolved. Repair only with new evidence, review other fields, or end the trial with unresolved verification. Do not repeat the same value check.'}
        }
      }
      if(busy||!r||r.status!=='passed'||r.sourceDigest!==source)
        return {status:'parent-verification-required',role,...(r?{case:describe(state.cases[role])}:{}),
          next:!r&&role==='edge'?edgeHelp:r?.status==='failed'?describe(state.cases[role]).next:'Run sp_verify_root on the final implementation.'}
    }
    return null
  }
  function progressFacts(){
    return Object.entries(state.cases).map(([role,c])=>[role,hash(JSON.stringify(c.spec??null)),
      c.recoveryPending?.path,c.observation?.key,c.resolution?.status,c.unavailable?.status,
      [...new Set(state.events.filter(e=>e.event==='field-oracle-review'&&e.caseId===last(c)?.probeId)
        .map(e=>JSON.stringify([e.path,e.status,e.status==='inconclusive'?null:e.evidenceId])))].sort()])
  }
  return {progressFacts,advisory:source=>advisoryCases(state.cases,source),disputed:()=>{
      if(busy || streamIO || !Object.values(state.cases).some(c=>c.receipts.at(-1)?.status==='failed')) return null
      return disputedSelfCheck(state,sourceDigest())
    },proof:()=>observed(state.cases,sourceDigest()),deferredCases:()=>Object.values(state.cases).filter(c=>deferred(c,sourceDigest()) || c.retentionDeferred?.sourceDigest===sourceDigest()).map(c=>c.retentionDeferred??c.resolution),diagnose,verify,checkBoundary,beforeSubmit,observe,fields:flow.page,stopMessage:streamStopReview({active:stream,state,currentSource:sourceDigest,planned:()=>boundary.plan(),last,persist,fallback:recover.stopMessage}),checkExpectation:recover.check,prepareExpectation:flow.prepareExpectation,guard:flow.guard}
}
