// Advisory only. Inventory explicit alternatives in the immutable public instruction.
// Seeing a value in an executed input is not evidence that every related rule passed.
const word = '[A-Za-z][A-Za-z0-9_-]*'
const mapping = new RegExp('(' + word + ')\\s*(?:映射(?:为)?|maps? to)\\s*([A-Za-z0-9]+)', 'gi')
const boolField = new RegExp('(' + word + ')\\s*=\\s*(true|false)\\b', 'gi')

function observations(value, key, scalars, booleans) {
  if (Array.isArray(value)) {
    for (const child of value) observations(child, key, scalars, booleans)
  } else if (value !== null && typeof value === 'object') {
    for (const [field, child] of Object.entries(value)) observations(child, field, scalars, booleans)
  } else if (typeof value === 'boolean') {
    booleans.add(JSON.stringify([key, value]))
  } else if (typeof value === 'string') {
    scalars.add(value)
  }
}

export function coverageAdvice(publicInstruction, cases, sourceDigest) {
  const scalars = new Set(), booleans = new Set(), observedCases = []
  for (const [role, c] of Object.entries(cases)) {
    const receipt = c.receipts.at(-1)
    if (receipt?.sourceDigest !== sourceDigest || !receipt.checks?.length) continue
    observations(c.spec.input, '', scalars, booleans)
    observedCases.push(role)
  }
  const gaps = new Map()
  function add(kind, label, evidence) {
    const key = kind + ':' + label
    if (!gaps.has(key)) gaps.set(key, {kind, label, publicPassage:evidence.slice(0, 300)})
  }
  for (const sentence of publicInstruction.split(/[。！？.!?\n]/u)) {
    for (const match of sentence.matchAll(mapping)) {
      if (!scalars.has(match[1])) add('mapped-input', match[1], match[0])
    }
    for (const match of sentence.matchAll(boolField)) {
      const field = match[1]
      const stated = match[2].toLowerCase() === 'true'
      // A bare complementary branch following a delimiter may refer to this assignment.
      // Do not borrow a boolean from an assignment to a different field.
      const tail = sentence.slice(match.index + match[0].length).split(/\b[A-Za-z][\w-]*\s*=/u)[0]
      const alternate = new RegExp('[；;，,]\\s*(?:otherwise\\s+)?' + !stated + '\\b','i')
      for (const value of alternate.test(tail) ? [stated, !stated] : [stated]) {
        if (!booleans.has(JSON.stringify([field, value]))) {
          add('boolean-input', field + '=' + value, sentence.trim())
        }
      }
    }
  }
  return {observedCases, inputGaps:[...gaps.values()].slice(0, 8), totalInputGaps:gaps.size,
    scope:'Literal presence in parent case inputs with observed output on the current source. This is a partial inventory, not a coverage score.',
    next:'Select one consequential public behavior. Change one legal input condition or event ordering, and predict an observable effect independently. Use sp_check_boundary for the edge. If both frozen cases already pass, additional:true permits one distinct optional challenge. If no coverage hint applies, choose a condition from the public contract yourself.'}
}
