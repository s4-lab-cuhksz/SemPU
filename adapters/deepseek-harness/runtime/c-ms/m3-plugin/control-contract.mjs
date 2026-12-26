// Ownership comes from the current host registration. Keep an explicit claim
// intact so the original validator can reject any disagreement.
export function registeredWrites(entries, targets, idKey) {
  if (!Array.isArray(entries) || !Array.isArray(targets)) return entries
  const byId = new Map(targets.map(item => [item.id, item.writes]))
  return entries.map(entry => {
    if (!entry || typeof entry !== 'object' || Object.hasOwn(entry, 'writes')) return entry
    const writes = byId.get(entry[idKey])
    return Array.isArray(writes) ? {...entry, writes: [...writes]} : entry
  })
}

export function childView(ctx, bridge, {sessionId, purpose, body}) {
  if (!sessionId || purpose || !body?.tools?.length) return
  const agent = ctx.agents.get(sessionId)
  if (!agent?.session?.header?.parentSession) return
  if (bridge.hasBoundSpWorker(agent)) return {value:'registered-sp-child-v1'}
}

export function linkedPatch(merge, book, id, expectedOffer) {
    const claim=book.all().find(c=>c.item.id===id)
    const native=book.received(id)
    const patch=merge.receipt({offerId:book.wave,itemId:id})
    const child=book.boundId(id)
    let reference
    try { reference=JSON.parse(native?.result)?.patchReceiptId } catch {}
    if (!child || !claim || !patch || !native ||
        claim.offerId!==native.offerId || (expectedOffer && claim.offerId!==expectedOffer) ||
        native.itemId!==id || native.childId!==child ||
        patch.itemId!==id || patch.offerId!==book.wave || patch.childId!==child || reference!==patch.receiptId)
      throw new Error('Unconfirmed native-to-patch receipt for registered item: '+id)
    return patch
}

export function checkedImport(merge, book, ids, expectedOffer) {
  const children=ids.map(id=>linkedPatch(merge,book,id,expectedOffer).childId)
  if (new Set(children).size!==children.length) throw new Error('Repeated child in returned receipts')
  return merge.importDelivered({offerId:book.wave,itemIds:ids})
}

export function prepareMergedCheck(controller, merge, book, boundary) {
  const offer=controller.offer()
  if (offer?.status!=='delivered') return
  const ids=offer.items.map(i=>i.id)
  if (ids.every(id=>merge.importedItems().includes(id))) return
  if (!boundary.integration(offer).ready)
    throw new Error('Complete the registered parent integration before checking the returned child patches.')
  checkedImport(merge,book,ids,offer.offerId)
}

export function closeWithConflictEvidence(controller,merge,book,{offerId,reason},boundary) {
  const offer=controller.offer()
  if (offer?.status!=='delivered' || offer.offerId!==offerId) return controller.close({offerId,reason})
  if (typeof reason!=='string' || !reason.trim() || reason.length>500) throw new Error('A reason of 1–500 characters is required')
  const ids=offer.items.map(item=>item.id)
  for (const id of ids) linkedPatch(merge,book,id,offerId)
  const conflicts=merge.parentConflicts(book.wave,ids)
  if (!conflicts.length) throw new Error('All branches delivered. Verify the checked merge, or identify a real parent write conflict.')
  const kept=new Set(conflicts.map(c=>c.itemId))
  const clean=ids.filter(id=>!kept.has(id) && !merge.importedItems().includes(id))
  if (clean.length) {
    if (!boundary.integration(offer).ready) throw new Error('Complete parent integration before adopting the unaffected branch.')
    checkedImport(merge,book,clean,offerId)
  }
  return controller.close({offerId,reason,retainedConflicts:conflicts})
}

export function mergeDisposition(branches) {
  if (!branches.length) return 'serial'
  if (branches.every(b=>b.adopted && b.checkedPatchReceived)) return 'all-checked-patches-adopted'
  if (branches.some(b=>b.checkedPatchReceived && !b.adopted)) return 'checked-patches-unadopted'
  return 'incomplete-child-delivery'
}
