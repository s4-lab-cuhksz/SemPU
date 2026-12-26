// Consent belongs to one root, Offer ID and revision. Native spawn authority
// exists only while the enclosing root tool is being executed.
export function dispatchMode(value = 'auto') {
  if (value !== 'auto' && value !== 'manual') throw new Error('dispatchMode must be auto or manual')
  return value
}

function acceptedRevision(offer, args) {
  return offer?.status === 'accepted' && args.accept === true && offer.offerId === args.offerId &&
    Number.isSafeInteger(args.offerRevision) && offer.revision === args.offerRevision
}

function priorBranch(controller, offerId, itemId) {
  const claim = controller.inspectClaim({offerId, itemId})
  if (!claim) return null
  return claim.childId ? {itemId, status:'already-started', childSessionId:claim.childId}
    : {itemId, status:'unresolved', reason:'Prior native spawn intent has no confirmed child; preserved for reconciliation.'}
}

export async function decideAndDispatch(controller, bridge, parent, args, exec, mode) {
  if (exec?.agent !== parent || !exec.token || !exec.signal || parent.session.header.parentSession) {
    throw new Error('A live native root tool execution is required')
  }
  exec.signal.throwIfAborted()
  const first = controller.decide(args)
  // A repeated *explicit* acceptance, e.g. following host restart, can resume
  // unclaimed items only. It cannot reopen a declined or obsolete revision.
  const offer = first.status === 'accepted' ? first : controller.offer()
  if (!acceptedRevision(offer, args)) return first
  if (mode === 'manual') return {...offer, dispatch:{mode, status:'manual', branches:[]}}
  if (mode !== 'auto') throw new Error('Unregistered dispatch mode')
  const branches = []
  for (const item of offer.items) {
    const itemId = item.id
    const prior = priorBranch(controller, offer.offerId, itemId)
    if (prior) {
      branches.push(prior)
      continue
    }
    if (exec.signal.aborted || !acceptedRevision(controller.offer(), args)) {
      branches.push({itemId, status:'cancelled'})
      continue
    }
    try {
      // Each nested native tool borrows the same DSH authority token. Wait
      // for its roster receipt before dispatching the next, not for child work.
      const result = await bridge.spawn(parent, {offerId:offer.offerId, itemId}, exec)
      branches.push({itemId, status:'spawned', childSessionId:result.childSessionId})
    } catch (error) {
      // The durable controller claim precedes the possibly ambiguous native send.
      const current = priorBranch(controller, offer.offerId, itemId)
      branches.push(current ?? {itemId, status:'blocked', reason:String(error.message ?? error).slice(0,240)})
    }
  }
  const started = branches.filter(b => b.status === 'spawned' || b.status === 'already-started').length
  const status = started === branches.length ? 'started' : started ? 'partial' : 'blocked'
  return {...offer, dispatch:{mode, status, branches}}
}
