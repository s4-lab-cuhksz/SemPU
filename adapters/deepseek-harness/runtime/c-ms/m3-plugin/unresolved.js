// Only parent-authored oracle uncertainty may reach this disposition. Keep
// every mismatched field in the record, including fields not yet diagnosed.
export function disputedSelfCheck(state, source) {
  if(state.pendingFieldEdit || state.fieldFocus) return null
  const cases=Object.entries(state.cases)
  if(!cases.some(([,c])=>c.witness && c.receipts.at(-1)?.sourceDigest===source &&
     c.receipts.at(-1).status==='passed')) return null
  const unresolved=[]
  for(const [role,c] of cases){
    const r=c.receipts.at(-1)
    if(!r || r.sourceDigest!==source || c.invalidControl || c.streamPlan || c.markerPlan) return null
    if(r.status==='passed') continue
    const fields=c.fieldHistory?.at(-1)
    if(r.status!=='failed' || fields?.attemptId!==r.attemptId || !r.checks?.length ||
       c.diagnoses.some(d=>d.attemptId===r.attemptId) ||
       c.recoveryPending?.reason || c.recoveryPending?.attemptId!==r.attemptId) return null
    const failed=fields.items.filter(f=>f.status==='failed')
    if(!failed.length || failed.some(f=>f.id.startsWith('@'))) return null
    const identity=JSON.stringify([r.attemptId,r.sourceDigest,r.caseSha256])
    const oracle=(c.oracleMemo??[]).filter(x=>x.receipt===identity)
    if(!oracle.length || oracle.some(x=>x.result.status!=='inconclusive')) return null
    const path=c.recoveryPending.path
    const checked=oracle.filter(x=>x.path===path)
    const deferred=c.reviewRouting?.key===identity && failed.some(f=>f.path===path && c.reviewRouting.deferred.includes(f.id))
    if(!failed.some(f=>f.path===path) || !checked.length ||
       (!deferred && !(new Set(checked.map(x=>x.identity)).size>=2 && c.stopReminders>=1))) return null
    unresolved.push({role,caseId:r.probeId,caseSha256:r.caseSha256,attemptId:r.attemptId,
      reviewedPath:path,failedFields:failed.map(f=>({id:f.id,path:f.path})),independentReviews:checked.length})
  }
  return unresolved.length?unresolved:null
}

export function finishDisputed(review,delivery,offer,policy) {
  if(offer?.status==='accepted' || policy==='require') return null
  const unresolved=review.disputed()
  return unresolved ? delivery.closeDisputed(unresolved) : null
}

export function stopReview(root) {
  if(root?.closeDisputed?.()) return null
  return root?.review.stopMessage()
}

