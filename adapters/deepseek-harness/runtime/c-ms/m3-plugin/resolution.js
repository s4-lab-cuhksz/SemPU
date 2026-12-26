import {isDeepStrictEqual} from 'node:util'
import {createHash} from 'node:crypto'
import {withoutAction} from './boundary.js'
import {operation} from './output-proof.js'

const fingerprint = obj => createHash('sha256').update(JSON.stringify(obj)).digest('hex')
const ambiguous = 'Omitted control on current source: check-omitted-prediction-or-implementation'

export function deferred(c, source) {
  const r = c?.resolution
  return r?.status === 'unresolved-self-check' && r.sourceDigest === source && r.caseSha256 === fingerprint(c.spec)
}

// Only an authored action/omission experiment can be deferred. A hard reference counterexample
// and a worker/transport failure always remain visible to the normal submission guard.
export async function resolveSelfCase({c, state, source, sourceDigest, terminal, probe, signal, persist}) {
  // A bounded optional probe can finish unverified when all mandatory receipts are current.
  // A failed substantive check or an outstanding recovery/edit keeps its existing disposition.
  if (terminal && [state.cases.edge,state.cases.challenge].includes(c) && c.quote && c.contrast &&
      c.spec.actionPath && c.receipts.length===0 && !state.pendingFieldEdit && !c.recoveryPending && !c.invalidControl &&
      c.unavailable?.reason==='Contract probe worker limit reached' && c.unavailable.sourceDigest===source &&
      ['primary','transcript','marker'].every(k=>{const r=state.cases[k]?.receipts.at(-1);return r?.sourceDigest===source && r.status==='passed'})) {
    if(!deferred(c,source)) {
      c.resolution={status:'unresolved-self-check',certified:false,reason:'local-probe-quota-exhausted',sourceDigest:source,
        caseSha256:fingerprint(c.spec),observations:[],next:'The authored case was not executed on this source. Finish with this limitation recorded. No local checks remain for the case.'}
      persist({event:'self-case-reviewed',...c.resolution})
    }
    return
  }
  if (!terminal || ![state.cases.edge,state.cases.challenge].includes(c) || !c.quote || !c.contrast ||
      c.invalidControl || c.recoveryPending || !c.spec.actionPath || c.unavailable?.reason !== ambiguous ||
      c.unavailable.sourceDigest !== source) return
  const caseSha256 = fingerprint(c.spec)
  if (c.resolution?.sourceDigest === source && c.resolution.caseSha256 === caseSha256) return
  const observations = []
  for (const [form,input] of [['omitted',withoutAction(c.spec)],['full',c.spec.input]]) {
    const subject = await probe.observeCandidate(input,source,signal)
    signal?.throwIfAborted()
    if (sourceDigest() !== source || subject.sourceDigest !== source) throw Error('Source changed during self-case review')
    if (subject.exitCode !== 0 || !Object.hasOwn(subject,'actual')) {
      observations.push({form,status:'worker-unavailable'})
      break
    }
    const request = operation(terminal,input)
    const reference = request ? await probe.observeOutput(request,signal) : null
    if (sourceDigest() !== source) throw Error('Source changed during independent observation')
    const measured = reference?.status==='observed' && reference.repetitions===2
    const comparable = measured && Array.isArray(reference.chunks) && typeof reference.closed==='boolean'
    const output = subject.actual
    const verdict = comparable ? (isDeepStrictEqual(output?.[terminal.output],reference.chunks) &&
        (!terminal.flag || output?.[terminal.flag]===reference.closed) ? 'matches-reference':'public-counterexample') : 'reference-inconclusive'
    observations.push({form,status:verdict,inputSha256:fingerprint(input),actualSha256:fingerprint(output),
      predictionMatched:isDeepStrictEqual(output,form==='full'?c.spec.assertions[0].expected:c.spec.omittedExpected),
      referenceReason:reference?.reason??null, ...(comparable?{expectedFrames:reference.chunks,expectedClosed:reference.closed,actual:output}:{})})
  }
  const blocked = observations.find(o=>['public-counterexample','worker-unavailable'].includes(o.status))
  c.resolution = {status:blocked?.status??'unresolved-self-check',certified:false,sourceDigest:source,caseSha256,observations,
    next:blocked?'Inspect the recorded discrepancy or worker error before submitting.':
      'This authored prediction is unconfirmed. Its original remains archived. Submit with this limitation or register an independently justified replacement. Repeating sp_verify_root on unchanged evidence adds nothing.'}
  persist({event:'self-case-reviewed',...c.resolution})
}
