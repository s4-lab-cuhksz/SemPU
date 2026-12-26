// Pair counts via contingency cells, linear in the number of identifiers.
// An opt-in comparison for partitions; ordinary array assertions stay ordered.
function groups(value) {
  if (!Array.isArray(value)) throw new Error('Expected an array of groups')
  const membership = new Map()
  for (const [index, group] of value.entries()) {
    if (!Array.isArray(group) || !group.length) throw new Error('Invalid or empty group')
    for (const id of group) {
      if (!(typeof id === 'string' || Number.isSafeInteger(id))) throw new Error('Expected scalar identifiers')
      if (membership.has(id)) throw new Error('Repeated identifier in partition')
      membership.set(id, index)
    }
  }
  return membership
}

export function validatePartition(value) {
  groups(value)
  if (value.length < 2 || !value.some(group => group.length > 1))
    throw new Error('Author both a same-entity pair and a different-entity pair in the same case')
}

export function comparePartition(expected, actual) {
  const truth = groups(expected)
  let observed
  try { observed = groups(actual) } catch (error) { return {passed:false, reason:error.message} }
  const missing = [...truth.keys()].filter(id => !observed.has(id))
  const extra = [...observed.keys()].filter(id => !truth.has(id))
  if (missing.length || extra.length) return {passed:false, reason:'Identifier coverage differs',
    missingCount:missing.length, extraCount:extra.length, missing:missing.slice(0,4), extra:extra.slice(0,4)}
  const truthCounts = new Map(), outputCounts = new Map(), intersections = new Map()
  let positives = 0, predicted = 0, matched = 0
  let falseMergeExample = null, missedMergeExample = null
  function count(map, key, id) {
    const prior = map.get(key)
    if (prior) { prior.count++; return prior.count - 1 }
    map.set(key,{id,count:1}); return 0
  }
  for (const [id,t] of truth) {
    const o = observed.get(id)
    const truthPeer = truthCounts.get(t), outputPeer = outputCounts.get(o)
    if (!missedMergeExample && truthPeer && observed.get(truthPeer.id) !== o) missedMergeExample = [truthPeer.id,id]
    if (!falseMergeExample && outputPeer && truth.get(outputPeer.id) !== t) falseMergeExample = [outputPeer.id,id]
    positives += count(truthCounts,t,id)
    predicted += count(outputCounts,o,id)
    matched += count(intersections,t+'/'+o,id)
  }
  const falseMerges = predicted-matched, missedMerges = positives-matched
  return {passed:falseMerges===0 && missedMerges===0, truePairs:matched, falseMerges, missedMerges,
    falseMergeExample, missedMergeExample, precision:predicted?matched/predicted:1, recall:positives?matched/positives:1}
}
