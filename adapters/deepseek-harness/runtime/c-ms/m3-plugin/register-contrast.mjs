import {evaluate} from './contract-probe.js'

// Do not disclose predicted/reference values during admission. The parent must
// supply its own predictions before it can inspect a candidate result.
export async function checkReferences(plan, getReference, signal) {
  if (!plan?.rule || plan.cases.length !== 2)
    throw Error('Provide both inputs and an independent rule, or explicitly waive the blind review.')
  const {path, program} = plan.rule
  for (const [i, c] of plan.cases.entries()) {
    const fields = c.assertions ?? [{path:'', expected:c.expected}]
    const whole = fields.find(f => f.path === '')
    const covered = fields.some(f => f.path === path) ||
      (whole && evaluate([{path, expected:null}], whole.expected)[0].present)
    if (!covered) throw Error(`Input ${i + 1} has no prediction for ${path || '(whole output)'}. Supply a field prediction at the same path for both inputs.`)
  }
  const references = []
  for (const c of plan.cases) {
    signal?.throwIfAborted()
    try {
      const value = await getReference(c.input, program, signal)
      if (!value || !Object.hasOwn(value, 'expected')) throw Error('Missing result')
      references.push({expected:value.expected})
    } catch (err) {
      signal?.throwIfAborted()
      // The sandbox's stderr may include parent-authored text or computed
      // values. Keep the public error free from either.
      throw Error('Independent program could not run on input '+(references.length+1)+'. Use a smaller pure solve(x, visit) with indexing, loops or dictionary get, without imports, regex or unsupported string methods.', {cause:err})
    }
  }
  return references
}

export async function registerContrast(args, admitPrimary, readFrozen, comparison, signal) {
  const {contrastCase, ruleCheck, ...primary} = args
  const result = await admitPrimary(primary)
  if (result.status !== 'planned') return {...result, contrastCase:'primary-not-admitted'}
  const frozen = readFrozen()
  if (!frozen || frozen.caseSha256 !== result.caseSha256)
    return {...result, status:'field-case-unverified',fieldReviewRegistered:false}
  try {
    const plan = comparison.prepare(frozen.spec, contrastCase, ruleCheck)
    const registered = await comparison.freezeChecked(plan, signal)
    return {...result, primaryStatus:result.status, status:registered?'field-case-frozen':'field-case-not-admitted',
      fieldReviewRegistered:registered, independentRuleFrozen:registered, contrastCase:registered?'frozen':'already-observed',
      cases:registered?plan.cases.length:0}
  } catch (err) {
    signal?.throwIfAborted()
    return {...result, primaryStatus:result.status, status:'field-case-correction-required',
      fieldReviewRegistered:false, independentRuleFrozen:false, reason:err.message,
      next:'Keep your primary input and predictions. Correct the contrast prediction or the public-rule program and register again before reading candidate output. An explicit publicOnlyReason records a waiver.'}
  }
}
