import {stagnation} from './retention.js'
import {deferred} from './resolution.js'
import {routeField,reviewState,deferField,evidenceKey} from './review-routing.js'
import {resolve,relative} from 'node:path'
import {fieldLedger,digestView} from './fields.js'
import {createOracleReview} from './oracle-review.js'

const guide='Inspect unresolved and newly regressed fields. Choose one failed fieldId, register sp_diagnose_case, change one implementation file with native edit/write, then immediately sp_verify_root on the identical frozen input and predictions. Preserve passing fields. When you suspect the expectation, independently compute that field from a quoted public rule with sp_check_expectation before acting on that suspicion. A disputed prediction remains frozen.'

export function fieldFlow({state,persist,sourceDigest,workspaceRoot,stateDirectory,publicText,wholeTolerance}) {
  const oracle=createOracleReview({publicText,stateDirectory,workspaceRoot})
  const recent=c=>c.receipts.at(-1)
  const all=c=>c.fieldHistory?.at(-1)??fieldLedger(c.receipts,c.spec,{wholeTolerance})
  const toCase=id=>{
    const c=Object.values(state.cases).find(x=>recent(x)?.probeId===id)
    if(!c) throw new Error('Choose a caseId from the parent verification result.')
    return c
  }
  const failing=()=>Object.values(state.cases).filter(c=>recent(c)?.status==='failed' && !deferred(c,sourceDigest()) && c.retentionDeferred?.sourceDigest!==sourceDigest())
  let writeId=null
  function record(c,r){
    const metrics=fieldLedger(c.receipts,c.spec,{wholeTolerance})
    c.fieldHistory??=[]
    c.fieldHistory.push({...metrics,attemptId:r.attemptId,sourceDigest:r.sourceDigest,caseId:r.probeId,caseSha256:r.caseSha256})
  }
  function view(c){
    return {...digestView(all(c)),next:guide}
  }
  function page({caseId,offset=0}){
    const c=toCase(caseId), ledger=all(c)
    if(!Number.isSafeInteger(offset)||offset<0||offset>ledger.items.length) throw new Error('Invalid field offset')
    return {caseId,sourceDigest:recent(c).sourceDigest,offset,total:ledger.items.length,
      items:ledger.items.slice(offset,offset+32),nextOffset:offset+32<ledger.items.length?offset+32:null}
  }
  function select(c,id,hypothesis){
    if(state.pendingFieldEdit||writeId) throw new Error('Replay the preceding edit with sp_verify_root before another diagnosis.')
    const item=all(c).items.find(x=>x.id===id)
    if(item?.status!=='failed') throw new Error('Select an unresolved fieldId from this case. Preserve fields already passing.')
    if(!['implementation','expectation','uncertain'].includes(hypothesis)) throw new Error('Choose an implementation or an expectation hypothesis.')
    if(hypothesis!=='implementation'){
      delete state.fieldFocus
      const r=recent(c)
      const proof=state.events.filter(e=>e.event==='field-oracle-review'&&e.caseId===r.probeId&&e.path===item.path&&['supports-frozen','disputes-frozen'].includes(e.status)).at(-1)
      persist({event:'expectation-questioned',caseId:r.probeId,fieldId:id,path:item.path,hypothesis})
      return {status:proof?'expectation-review-recorded':'independent-expectation-check-required',
        caseId:r.probeId,path:item.path,fieldId:id,priorEvidence:proof?.evidenceId??null,
        next:proof?'Keep the frozen expectation. Repair a specific independently identified implementation defect, or move to another unresolved field.':'Use sp_check_expectation with a public citation and a calculation from the frozen input. No source edit is authorized by an uncertain diagnosis.'}
    }
  }
  function publicFields(c){
    return all(c).items.map(({id,path,status,transition})=>({id,path,status,transition}))
  }
  function prepareExpectation(args){
    const c=toCase(args.caseId)
    if(args.defer===true) {
      if(state.pendingFieldEdit || writeId || recent(c).sourceDigest!==sourceDigest()) throw new Error('Replay the current source first.')
      const decision=deferField(c,publicFields(c),args,persist)
      if(state.fieldFocus?.caseId===args.caseId && state.fieldFocus.fieldId===args.fieldId) {
        delete state.fieldFocus
        persist({event:'deferred-field-focus-cleared',caseId:args.caseId,fieldId:args.fieldId})
      }
      return decision
    }
    return oracle.prepare(args,c.spec,publicFields(c))
  }
  function expectation(args){
    if(state.pendingFieldEdit||writeId) throw new Error('Replay the preceding edit before reviewing its expectation.')
    const c=toCase(args.caseId)
    const active=publicFields(c)
    if(recent(c).sourceDigest!==sourceDigest()) return {status:'inconclusive',disposition:'replay-current-source',next:'Use sp_verify_root on the changed implementation before reviewing fields.'}
    const route=routeField(c,active,args,persist)
    if(route) {
      if(state.fieldFocus?.caseId===args.caseId) {
        delete state.fieldFocus
        persist({event:'ineligible-review-focus-cleared',caseId:args.caseId})
      }
      return route
    }
    const identity=evidenceKey(recent(c),args)
    const priorEntry=c.oracleMemo?.find(x=>x.identity===identity)
    if(!priorEntry || priorEntry.result.status==='inconclusive') {
      const decision=stagnation(c,args.path,identity)
      if(decision==='defer-unresolved' && !state.pendingFieldEdit) {
        const field=active.find(f=>f.path===args.path && f.status==='failed')
        if(field && active.filter(f=>f.status==='failed'&&!f.id.startsWith('@')).every(f=>f.path===args.path) && c.oracleMemo?.some(m=>m.identity!==identity && m.receipt===reviewState(c).key && m.path===args.path && m.result.status==='inconclusive')){
          c.retentionDeferred={status:'unresolved-self-check',certified:false,sourceDigest:sourceDigest(),path:args.path,caseId:args.caseId}
          delete c.recoveryPending
          persist({event:'retention-deferred',...c.retentionDeferred})
          return {...c.retentionDeferred,disposition:'retention-deferred',next:'Other independent cases remain available.'}
        }
      }
      if(decision==='needs-alternate' || decision==='cached' || decision==='defer-unresolved' && priorEntry)
        return {status:'inconclusive',caseId:args.caseId,disposition:'retention-cached',next:'Use one independent calculation or register a distinct discriminating boundary.'}
    }
    const prior=c.oracleMemo?.find(x=>x.identity===identity)
    if(prior && prior.result.status==='inconclusive')
      return {status:'inconclusive',caseId:args.caseId,evidenceId:prior.result.evidenceId,reused:true,
        disposition:'unchanged-evidence',reason:prior.result.reason,
        next:'Use a different public derivation or defer this failed field via sp_prepare_expectation with defer:true and its fieldId.'}
    if(prior) return {...prior.result,reused:true}
    const result=oracle.check(args,c.spec,active)
    if(result.status==='disputes-frozen' && typeof result.result==='string') {
      result.status='inconclusive'
      result.reason='The expression is a proposed string. Measure the emitted value independently before revising it.'
    }
    const row=all(c).items.find(x=>x.path===args.path && x.status==='failed')
    if(result.status==='disputes-frozen' && row && typeof result.result==='string' && row.actual===result.result)
      result.next='The independent value agrees with the observed field. Preserve the failed original assertion, stop repeating this check and do not edit the implementation for this discrepancy. Review other fields or report the unresolved original self-test.'
    c.oracleMemo??=[]
    const routing=reviewState(c)
    if(result.status!=='inconclusive') routing.deferred=routing.deferred.filter(id=>!active.some(f=>f.id===id&&f.path===args.path))
    else result.deferAction='If no new evidence exists, use sp_prepare_expectation with this caseId, the failed fieldId, and defer:true.'
    c.oracleMemo.push({identity,receipt:routing.key,path:args.path,result})
    if(c.oracleMemo.length>24)c.oracleMemo.shift()
    delete state.fieldFocus
    persist({event:'field-oracle-review',caseId:args.caseId,path:args.path,sourceDigest:recent(c).sourceDigest,status:result.status,evidenceId:result.evidenceId})
    return result
  }
  function guard(exec){
    if(exec.name==='sp_reference_case') return // read-only frozen public-input comparison
    const open=failing()
    if(!open.length && !state.pendingFieldEdit) return
    if(['write','edit'].includes(exec.name)){
      if(writeId && writeId!==exec.callId) return 'Await the active edit, then replay the same case before a second edit.'
      if(state.pendingFieldEdit) return 'Use sp_verify_root now. A previous source edit is awaiting same-case verification.'
      const raw=exec.arguments?.file_path??exec.arguments?.path
      const path=typeof raw==='string'?relative(workspaceRoot,resolve(workspaceRoot,raw)):null
      const selected=state.fieldFocus
      const c=selected && toCase(selected.caseId)
      if(!selected || selected.path!==path || recent(c)?.attemptId!==selected.attemptId ||
          !all(c).items.some(x=>x.status==='failed'&&x.id===selected.fieldId)) return guide
      writeId=exec.callId
      return
    }
    if(['bash','sp_apply_patch','sp_merge'].includes(exec.name))
      return 'During an open case repair use read/glob/grep for inspection and sp_check_expectation for public-only recalculation. Use one diagnosed native edit, then sp_verify_root.'
    if(state.pendingFieldEdit && ['sp_check_boundary','sp_probe_contract'].includes(exec.name)) return 'Replay the pending edit first with sp_verify_root.'
  }
  function written({callId,path}){
    if(!state.fieldFocus||state.fieldFocus.path!==path) return
    state.pendingFieldEdit={...state.fieldFocus,callId}
    persist({event:'field-edit-awaits-replay',...state.pendingFieldEdit})
  }
  function release(callId){if(callId===writeId) writeId=null}
  function completeReplay(digest){
    if(!state.pendingFieldEdit) return
    if(Object.values(state.cases).some(c=>c.receipts.length && recent(c).sourceDigest!==digest && !deferred(c,digest))) return
    persistCompletion()
  }
  function persistCompletion(){
    const edit=state.pendingFieldEdit
    delete state.pendingFieldEdit
    delete state.fieldFocus
    persist({event:'field-edit-replayed',...edit})
  }
  return {record,view,page,select,expectation,prepareExpectation,guard,written,release,completeReplay,guide}
}
