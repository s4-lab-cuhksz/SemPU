import {createHash} from 'node:crypto'
import {isDeepStrictEqual} from 'node:util'
import {withoutAction} from './boundary.js'

export const predictionHelp = 'Before freezing, read the public input envelope and exact quote. Supply input WITH its public top-level fields; actionPath removes one list item from that envelope. Predict BOTH complete JSON outputs yourself: omittedExpected for the input WITHOUT the action, assertions:[{path:"",expected:...}] for the input WITH it. Make their observable difference explicit. Pick a small deterministic, publicly justified input. Rejected proposals can be corrected; the worker reveals neither output until acceptance.'

const kind = v => v === null ? 'null' : Array.isArray(v) ? 'array' : typeof v
function encode(value) {
  if (Array.isArray(value)) return '[' + value.map(encode).join(',') + ']'
  if (kind(value) === 'object')
    return '{' + Object.keys(value).sort().map(k => JSON.stringify(k)+':'+encode(value[k])).join(',') + '}'
  return JSON.stringify(value)
}
const fingerprint = v => createHash('sha256').update(encode(v)).digest('hex')

// Use public examples as evidence for the envelope and action path, without requiring optional example fields.
export function checkPublicEnvelope(input, actionPath, examples) {
  const parts = typeof actionPath === 'string' ? actionPath.slice(1).split('/').map(s=>s.replaceAll('~1','/').replaceAll('~0','~')) : []
  let observed = examples, current = input, pointer = ''
  for (let i = 0; observed.length && i <= parts.length; i++) {
    const types = new Set(observed.map(kind))
    if (!types.has(kind(current)) && types.size === 1 && (types.has('object') || types.has('array'))) {
      const keys = types.has('object') ? Object.keys(observed[0]).slice(0,10) : []
      throw new Error('Public input envelope mismatch at '+(pointer || 'root')+': public example uses '+[...types][0]+
        (keys.length?' with fields such as '+keys.join(', '):'')+'. Inspect the public input and update input and actionPath. No case frozen or output shown.')
    }
    if (i===parts.length) break
    const key=parts[i]
    if (current===null || typeof current!=='object' || !Object.hasOwn(current,key)) break
    observed=observed.flatMap(v=>Array.isArray(v)?v.slice(0,16):kind(v)==='object'&&Object.hasOwn(v,key)?[v[key]]:[])
    current=current[key]
    pointer+='/'+key
  }
}

export function validatePredictions(spec) {
  withoutAction(spec)
  if (!Object.hasOwn(spec,'omittedExpected') || isDeepStrictEqual(spec.omittedExpected,spec.assertions[0].expected))
    throw new Error(predictionHelp)
}

// Only the omitted input can reach this worker. The parent receives a classification, never values or worker stderr.
export function makeOmissionCheck(run, sourceDigest) {
  const cache = new Map()
  return async function check(spec, signal) {
    validatePredictions(spec)
    const input=withoutAction(spec)
    const source=sourceDigest()
    const cacheKey=source+':'+fingerprint(input)
    let observed=cache.get(cacheKey)
    if (observed===undefined) {
      const reply=await run(input,source,signal)
      signal?.throwIfAborted()
      if (reply.sourceDigest!==source || sourceDigest()!==source) throw new Error('Source changed before freeze; verify current source.')
      if (reply.exitCode!==0 || !Object.hasOwn(reply,'actual'))
        return {status:'correct-input-or-investigate-omitted-execution',afterOutputRevealed:false}
      observed=fingerprint(reply.actual)
      cache.set(cacheKey,observed)
    }
    const status=observed===fingerprint(spec.omittedExpected)?'admitted':
      observed===fingerprint(spec.assertions[0].expected)?'check-swapped-predictions':'check-omitted-prediction-or-implementation'
    return {status,sourceDigest:source,afterOutputRevealed:false}
  }
}
