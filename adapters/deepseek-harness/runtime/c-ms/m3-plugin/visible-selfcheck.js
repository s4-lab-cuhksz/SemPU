import {existsSync, lstatSync, readFileSync, realpathSync} from 'node:fs'
import {join, resolve, sep} from 'node:path'
import {isDeepStrictEqual} from 'node:util'
import {createHash} from 'node:crypto'

const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/
const hash = value => createHash('sha256').update(JSON.stringify(value)).digest('hex')
const read = path => JSON.parse(readFileSync(path, 'utf8'))

// Use the protected broker's case reservations and completed receipts. A public build
// and a model statement cannot supply evidence for an independent-case pass.
export function visibleSelfcheck({stateDirectory, workspaceRoot, policy = 'advise', publicInputs = []}) {
  if (!['advise','require'].includes(policy)) throw new Error('visibleCheckPolicy must be advise or require')
  if (!Array.isArray(publicInputs) || publicInputs.length > 16) throw new Error('Invalid registered public inputs')
  const root = realpathSync(workspaceRoot)
  const samples = publicInputs.map(p => {
    if (typeof p !== 'string' || !p || p.split('/').some(v => !v || v==='.' || v==='..') || /[:\\]/.test(p))
      throw new Error('Expected a relative path to a registered public JSON input')
    const file = resolve(root, p)
    if (!file.startsWith(root + sep) || realpathSync(file)!==file || !lstatSync(file).isFile() || lstatSync(file).size > 4194304)
      throw new Error('Invalid public input file')
    return read(file)
  })
  if (policy==='require' && !samples.length) throw new Error('Required self-check needs registered public inputs')
  const dir = join(stateDirectory, 'contract-probes')
  function evidence(intentPath, origin) {
    if (!existsSync(intentPath)) return null
    const intent = read(intentPath)
    if (!uuid.test(intent.attemptId) || !uuid.test(intent.probeId)) throw new Error('Invalid host probe identity')
    const path = join(dir, intent.attemptId + '.json')
    if (!existsSync(path)) return {status:'incomplete'}
    const r = read(path)
    if (r.probeId!==intent.probeId || r.attemptId!==intent.attemptId || r.sourceDigest!==intent.sourceDigest ||
        r.retest!==Boolean(origin) || !isDeepStrictEqual(r.spec,intent.spec) || r.caseSha256!==hash(r.spec) ||
        (origin ? r.probeId!==origin.probeId || r.originalSource!==origin.sourceDigest ||
                  r.caseSha256!==origin.caseSha256 || r.sourceDigest===origin.sourceDigest :
                  r.probeId!==r.attemptId) || !['passed','failed','inconclusive'].includes(r.status)) {
      throw new Error('Inconsistent protected contract probe receipt')
    }
    if (r.status==='passed' && (r.exitCode!==0 || r.passed!==true || !r.spec.assertions?.length ||
        r.checks.length!==r.spec.assertions.length || !r.checks.every(c=>c.passed===true)))
      throw new Error('Missing successful broker assertions')
    return r
  }
  function frozenReplay(initial,source,seen=new Set()) {
    if(!/^[0-9a-f]{64}$/.test(source) || seen.has(source)) throw new Error('Invalid replay lineage')
    if(source===initial.sourceDigest) return initial
    const path=join(dir,initial.probeId+'-source-'+source+'.intent')
    if(!existsSync(path)) return null
    seen.add(source)
    const intent=read(path), parent=frozenReplay(initial,intent.originalSource,seen)
    if(!parent || parent.status==='incomplete') throw new Error('Missing predecessor of exact replay')
    return evidence(path,parent)
  }
  function assess(sourceDigest, publicPassed) {
    const cases = [], unresolved = []
    let currentPass = false
    for (const slot of [1,2]) {
      const initial = evidence(join(dir,'case-'+slot+'.intent'))
      if (!initial) continue
      if (initial.status==='incomplete') { cases.push({slot,status:'incomplete'}); continue }
      const comparable = samples.length>0
      const repeated = samples.some(original=>isDeepStrictEqual(original, initial.spec.input))
      const retest = initial.status==='failed' ? evidence(join(dir,initial.probeId+'-retest-1.intent'),initial) : null
      const latest = frozenReplay(initial,sourceDigest) ?? retest ?? initial
      const current = latest.sourceDigest===sourceDigest
      if (comparable && !repeated && latest.status==='passed' && current) currentPass = true
      if ((initial.status==='failed' || latest.status==='failed') && !(latest.status==='passed' && current)) unresolved.push(initial.probeId)
      cases.push({probeId:initial.probeId,inputKind:comparable ? (repeated?'registered-public-input':'distinct-input') :
        'public-input-set-unknown',initialStatus:initial.status,exactRetest:latest.retest?latest.status:null,
        currentSource:current,status:latest.status})
    }
    const status = !publicPassed ? 'public-failure' : unresolved.length ? 'unresolved-failure' :
      currentPass ? 'observed-distinct-case-pass' : 'no-current-distinct-case-pass'
    const next = !publicPassed ? 'Inspect the public failure, repair the implementation and verify the whole task again.' :
      unresolved.length ? 'Inspect the failed case and its prediction. After a repair use its retestId for an identical rerun, then verify the current whole task.' :
      currentPass ? 'Current source has a passing public build and a distinct, observed case.' :
      'Use sp_probe_contract for a different input derived from a visible requirement, with an independent expected value. The public check alone does not test this case.'
    return {policy,status,cases,unresolvedCases:unresolved,next}
  }
  return {assess,beforeSubmit(sourceDigest) {
    if (policy !== 'require') return null
    const p = join(stateDirectory,'m3-public-latest.json')
    if (!existsSync(p)) return null // Preserve native delivery's missing-check diagnostic.
    const outcome = read(p)
    if (outcome.sourceDigest!==sourceDigest || !outcome.passed) return null
    const visibleSelfCheck = assess(sourceDigest,true)
    return visibleSelfCheck.status==='observed-distinct-case-pass' ? null :
      {status:'visible-selfcheck-required',publicCheckPassed:true,sourceDigest,visibleSelfCheck}
  }}
}
