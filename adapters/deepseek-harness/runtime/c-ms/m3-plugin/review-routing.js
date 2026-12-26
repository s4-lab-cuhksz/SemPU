import {createHash} from 'node:crypto'

function receiptKey(c) {
  const r = c.receipts.at(-1)
  return JSON.stringify([r.attemptId, r.sourceDigest, r.caseSha256])
}

export function reviewState(c) {
  const key = receiptKey(c)
  if (c.reviewRouting?.key !== key) c.reviewRouting = {key, seen:[], deferred:[]}
  return c.reviewRouting
}

export function actionable(fields) {
  return fields.filter(f => f.status === 'failed' && !f.id.startsWith('@'))
}

export function routeField(c, fields, args, persist) {
  const failed = actionable(fields)
  const path = args.path
  const eligible = failed.some(f => f.path === path || path.startsWith(f.path + '/'))
  const passed = fields.some(f => f.path === path && f.status === 'passed' && !f.id.startsWith('@'))
  if (eligible && (!passed || failed.some(f => f.path === path))) return null
  const execution = fields.some(f => f.id === '@execution' && f.status === 'failed') && !failed.length
  const reason = execution ? 'no-observed-output' : 'choose-discrepant-field'
  const state = reviewState(c)
  const reused = state.seen.includes(reason)
  if (!reused) {
    state.seen.push(reason)
    persist({event:'expectation-routed', caseId:args.caseId, sourceDigest:c.receipts.at(-1).sourceDigest, reason})
  }
  return {status:'inconclusive', disposition:reason, reused, caseId:args.caseId, candidateAccess:false,
    chooseFrom:failed.slice(0,8).map(({id,path})=>({fieldId:id,path})), totalEligible:failed.length,
    next:execution ? 'Stop value checks on this receipt: the program returned no comparable fields. Inspect the execution error and compare the frozen input shape with the public contract. Diagnose @execution only with evidence of an implementation fault. Otherwise report this self-check unresolved.'
                   : 'Use one listed field or page sp_review_fields for the rest. Changing the quote for this ineligible path cannot resolve it.'}
}

export function evidenceKey(receipt, args) {
  let calculation = args.derivation
  try { calculation = JSON.stringify(JSON.parse(calculation)) } catch { /* Preserve invalid syntax verbatim. */ }
  const inputs = [receipt.attemptId, receipt.sourceDigest, args.caseId, args.path, args.claim ?? 'value',
                  args.matchKey ?? null, args.quote.trim().replace(/\s+/g, ' '), calculation]
  return createHash('sha256').update(JSON.stringify(inputs)).digest('hex')
}

export function deferField(c, fields, args, persist) {
  const receipt = c.receipts.at(-1)
  const field = actionable(fields).find(f => f.id === args.fieldId)
  if (!field || (args.path !== undefined && args.path !== field.path))
    throw new Error('Select one currently failed fieldId from sp_review_fields.')
  const proofs = (c.oracleMemo ?? []).filter(x=>x.receipt === receiptKey(c) && x.path === field.path)
  const proof = proofs.at(-1)
  if (!proof || proofs.some(x=>x.result.status !== 'inconclusive'))
    throw new Error('Deferral requires inconclusive evidence with no conclusive review of this field on the current receipt.')
  const state = reviewState(c)
  if (!state.deferred.includes(field.id)) {
    state.deferred.push(field.id)
    persist({event:'field-review-deferred',caseId:args.caseId,fieldId:field.id,sourceDigest:receipt.sourceDigest,evidenceId:proof.result.evidenceId})
  }
  return {status:'unresolved',fieldId:field.id,caseId:args.caseId,certified:false,permissionToEdit:false,
    next:'Continue other discrepancies. Reopen this field with a new citation or calculation, or replay a changed implementation.'}
}
