// Root validation and native fork/join verification remain independent operations.
import {isDeepStrictEqual} from 'node:util'

export async function gateDispatch(controller, capacity, args,recovering=false) {
  const current=controller.offer()
  const expected=recovering?'accepted':'offered'
  const currentAndBound = o => args.accept===true && o?.status===expected && o.offerId===args.offerId && o.revision===args.offerRevision
  const resumable = o => !recovering || (isDeepStrictEqual(args.plan,controller.acceptedPlan(o.offerId,o.revision))
    && Array.isArray(args.plan) && o.items.some(i=>!controller.inspectClaim({offerId:o.offerId,itemId:i.id})))
  if(!currentAndBound(current) || !resumable(current)) {
    return {status:'serial',reason:'offer-not-current'}
  }
  const now=await capacity()
  if(!now.canOverlapTwo) {
    if(recovering) return {status:'serial',reason:'capacity-changed-before-resume',runtimeCapacity:now}
    return {...controller.decide({...args,accept:false,reason:'capacity-changed-before-dispatch'}),runtimeCapacity:now}
  }
  // A capacity receipt cannot revive a closed Offer. The following controller.decide
  // and claim operations also validate evidence, revision and target digests.
  const latest=controller.offer()
  if(!currentAndBound(latest) || !resumable(latest)) {
    return {status:'serial',reason:'offer-not-current'}
  }
  return null
}
