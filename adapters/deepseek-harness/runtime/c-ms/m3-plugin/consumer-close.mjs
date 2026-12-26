import {existsSync, readFileSync} from 'node:fs'
import {join} from 'node:path'
import {consumerEvidence, repairReminder} from './consumer-evidence.mjs'

export function submitPublicAfterJoin({directory, joined, delivery, visible, review, resolveSelfCheck, record, replace}) {
  const result = delivery.checkedPublic()
  const file = join(directory,'consumer-repair-opportunity.json')
  const state = existsSync(file) ? JSON.parse(readFileSync(file,'utf8')) : {}
  const evidence = consumerEvidence(result.consumerReview, state.unresolved ?? state.checks)
  if (JSON.stringify(state.unresolved ?? []) !== JSON.stringify(evidence.unresolved)) {
    state.unresolved = evidence.unresolved
    replace(file,state)
  }
  const report = fields => record({consumerReview:evidence, ...fields})
  if (!result.passed) return report({status:result.status, checkId:result.checkId ?? null,
    publicDeliveryVerified:false, reason:result.reason ?? null})

  if (repairReminder(state, evidence, next => replace(file,next))) {
    return report({status:'public-consumer-divergence', publicDeliveryVerified:false, joined,
      checks:evidence.unresolved.filter(row => row.current),
      next:'Inspect the recorded discrepancy, correct the implicated implementation and replay the same frozen case.'})
  }
  const guard = visible.beforeSubmit(result.sourceDigest)
  if (guard) return report({...guard, publicDeliveryVerified:false})
  const selfChecks = review.advisory(result.sourceDigest)
  const resolution = resolveSelfCheck(selfChecks,result.sourceDigest,review.deferredCases?.() ?? [])
  if (resolution && !resolution.unresolved) return report({...resolution, joined})

  const retained = delivery.retain(result,review.proof())
  if (retained.status === 'candidate-isolated') {
    const selected = delivery.retainedReceipt(retained.selected)
    return record({status:'retained-prior-public-candidate', publicDeliveryVerified:false,
      sourceDigest:result.sourceDigest, candidateConsumerReview:evidence, ...selected,
      selfChecks, selfCheckResolution:resolution, joined})
  }
  const receipt = delivery.submit()
  const consumerReview = consumerEvidence(receipt.consumerReview, evidence.unresolved)
  let status = 'public-delivery-verified'
  if (resolution?.unresolved) status = 'public-delivery-with-unresolved-self-checks'
  if (consumerReview.unresolved.length || !['passed','uncovered'].includes(consumerReview.status)) {
    status = 'public-delivery-with-unresolved-consumer-checks'
  }
  return record({status, joined, integrationPair:receipt.integrationPair??null, consumerReview, selfChecks, selfCheckResolution:resolution,
    checkId:receipt.checkId, sourceDigest:receipt.sourceDigest, artifactCount:receipt.artifacts.length,
    publicDeliveryVerified:true})
}

