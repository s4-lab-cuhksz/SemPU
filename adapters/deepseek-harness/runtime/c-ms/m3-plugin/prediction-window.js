// The registration phase has a fixed two-correction allowance per Offer revision.
// Each recorded model step can consume at most one; this never authorizes a fork.
export const MAX_BASIS = 512
export const MAX_CORRECTIONS = 2

export function invalidBasis(value) {
  if (typeof value === 'string' && value.trim() && value.length <= MAX_BASIS) return null
  return {field:'basis', actualLength:typeof value==='string'?value.length:null, maxLength:MAX_BASIS,
    unit:'UTF-16 code units', reason:typeof value!=='string'?'expected-string':value.trim()?'too-long':'empty'}
}

export function preparePrediction(boundary, controller, args, offer) {
  const issue=invalidBasis(args?.basis)
  if (!issue) return boundary.prepare(args,offer)
  const correction=issue.reason==='too-long' && offer?.status==='offered' ?
    controller.recordBasisCorrection(offer,issue.actualLength) : null
  return {status:'invalid-prediction',issue,correction,next:'Shorten basis to 1–512 UTF-16 units. Preserve the input and assertions. Then accept with boundaryProbe, or register and explicitly decide; the Offer requires a valid parallel plan.'}
}

export async function gatePredictionDecision(boundary,controller,capacity,args) {
  const offer=controller.offer()
  if (!args.accept || offer?.offerId!==args.offerId || offer.revision!==args.offerRevision || offer.status!=='offered') return null
  const now=await capacity()
  if (!now.canOverlapTwo) return {...controller.decide({...args,accept:false,reason:'capacity-changed-before-dispatch'}),runtimeCapacity:now}
  if (args.boundaryProbe) {
    const r=await preparePrediction(boundary,controller,args.boundaryProbe,offer)
    if(r.status==='invalid-prediction') return r
  }
  if(!boundary.plan()) return {status:'prediction-required',offerId:offer.offerId,offerRevision:offer.revision,
    next:'Accept again with boundaryProbe containing basis (1–512 UTF-16 units), a distinct input, and independent expected assertions. No child has started.'}
  return null
}
