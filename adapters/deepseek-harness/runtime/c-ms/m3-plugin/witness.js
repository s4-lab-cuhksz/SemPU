// Diagnostics use only the parent's proposed input. No candidate or verifier is run here.
export class WitnessError extends Error {
  constructor(message, diagnostic) {
    super(message)
    this.diagnostic = diagnostic
  }
}

const missing = Symbol('missing')
function pointer(root, path) {
  if (typeof path !== 'string' || (path !== '' && !path.startsWith('/')) || /~(?![01])/u.test(path)) return missing
  for (const part of path === '' ? [] : path.slice(1).split('/')) {
    const key = part.replaceAll('~1','/').replaceAll('~0','~')
    if (root === null || typeof root !== 'object' || !Object.hasOwn(root,key)) return missing
    root = root[key]
  }
  return root
}

export function coverageOf(input, c) {
  if (!c || typeof c.rule !== 'string' || !c.rule.trim() || typeof c.path !== 'string' ||
      !Number.isSafeInteger(c.minimum) || c.minimum < 0) {
    throw new WitnessError('Supply a public precondition and countable input witness', {
      field:'coverage', required:['rule','path','minimum'], next:'Describe the public precondition, point into your input with a JSON pointer, and state its nonnegative integer threshold.'
    })
  }
  const value = pointer(input, c.path)
  if (value === missing) throw new WitnessError('Coverage input pointer is absent', {
    field:'coverage.path', pointer:c.path, next:'Choose an existing JSON pointer relative to your own input. The empty string addresses the root.'
  })
  const measure = c.measure === undefined ? 'count' : c.measure
  let count
  if (measure === 'integer-value') {
    if (!Number.isSafeInteger(value) || value < 0 || c.distinctBy !== undefined) {
      throw new WitnessError('Integer threshold requires a nonnegative integer input without distinctBy', {
        field:'coverage.measure', pointer:c.path, measure, next:'Use integer-value only for a public numeric precondition on this input field.'
      })
    }
    count = value
  } else if (measure === 'count') {
    const items = Array.isArray(value) ? value : value !== null && typeof value === 'object' ? Object.keys(value) : [value]
    count = items.length
    if (c.distinctBy !== undefined) {
      const keys = items.map(item => pointer(item, c.distinctBy))
      const firstMissing = keys.indexOf(missing)
      if (firstMissing !== -1 || typeof c.distinctBy !== 'string' ||
          (c.distinctBy !== '' && !c.distinctBy.startsWith('/')) || /~(?![01])/u.test(c.distinctBy)) {
        throw new WitnessError('Coverage distinct key missing', {field:'coverage.distinctBy', pointer:c.distinctBy,
          firstMissing, next:'Use a relative JSON pointer such as /label for a field, or the empty string for the entire item. Each item must supply that key.'})
      }
      count = new Set(keys.map(key => JSON.stringify(key))).size
    }
  } else {
    throw new WitnessError('Unknown coverage measure',{field:'coverage.measure', allowed:['count','integer-value']})
  }
  if (c.minimum === 0 ? count !== 0 : count < c.minimum) {
    throw new WitnessError('Coverage precondition fails: observed '+count+', required '+c.minimum, {
      field:'coverage', pointer:c.path, measure, observed:count, required:c.minimum,
      inputKind:Array.isArray(value)?'array':typeof value, ...(c.distinctBy===undefined?{}:{distinctBy:c.distinctBy}),
      next:'Count measures entries or distinct keys; a scalar is one entry. For a public numeric threshold use integer-value. For an entry-count precondition supply enough matching entries. Recheck your rule before changing the witness.'
    })
  }
  return {count,minimum:c.minimum,path:c.path,rule:c.rule,...(measure==='count'?{}:{measure})}
}
