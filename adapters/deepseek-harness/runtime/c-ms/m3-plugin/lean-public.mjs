import {deliveryCoverage, immutableInputReceipt, sameDelivery} from './delivery-guard.mjs'
import {appendFileSync} from 'node:fs'
import {join} from 'node:path'
import {evaluate} from './contract-probe.js'
import {isDeepStrictEqual} from 'node:util'

const clip = (value, length = 240) => typeof value === 'string' ? value.slice(0, length) : ''
const preview = value => clip(JSON.stringify(value))

// Reproduce the field on the same source and frozen input. A failed runner,
// stale source, or independently unconfirmed prediction cannot authorize diagnosis.
export async function reproduce(rule, first, observeAgain, stillCurrent, tolerance) {
  const read = actual => evaluate([{path:rule.path,expected:null}], actual, tolerance)[0]
  const before = read(first)
  const next = await observeAgain()
  if (!stillCurrent(next) || next.exitCode !== 0 || !Object.hasOwn(next, 'actual')) return null
  const after = read(next.actual)
  if (before.present !== after.present || !isDeepStrictEqual(before.actual, after.actual)) return null
  return {path:rule.path, expected:rule.reference, actual:after.present ? preview(after.actual) : '<absent>'}
}

export function caseEvidence(result) {
  if (!result || ['not-registered','awaiting-public-build'].includes(result.status)) return undefined
  const confirmed = result.confirmed ?? []
  const status = result.regressions?.length ? 'repair-regression' : confirmed.length ? 'reproduced-difference' :
    result.status==='inconclusive-known-repair' ? 'known-difference-needs-replay' :
    result.status === 'passed' && result.independentRuleFrozen ? 'passed' : 'unconfirmed-expectation'
  return {status, caseId:result.caseId ?? null,
    ...(confirmed.length ? {difference:confirmed[0]} : {}),
    ...(result.regressions?.length ? {regression:result.regressions[0]} : {}),
    ...(result.previousConfirmed ? {previousDifference:result.previousConfirmed} : {}),
    ...(result.repaired ? {replayedAfterRepair:true} : {}),
    ...(status === 'unconfirmed-expectation' ? {
      reason:clip(result.reason ?? result.status),
      next:'The original case is retained. Continue with native tools and the public delivery check.'
    } : status === 'reproduced-difference' ? {
      next:'Inspect the implicated implementation, repair it and run sp_verify_root to replay the original input.'
    } : {})}
}

export function leanPublic({delivery, comparison, route, directory, coverage, takeoverPair}) {
  const journal = join(directory, 'lean-self-checks.jsonl')
  let tail = Promise.resolve()
  let requested=false
  const record = row => appendFileSync(journal, JSON.stringify(row)+'\n', {mode:0o600})
  function cacheable(prior,source,tags) {
    return prior.checkId && prior.sourceDigest === source && isDeepStrictEqual(prior.route, tags) &&
      (prior.passed || (prior.status === 'public-check-failed' && prior.exitCode===1))
  }
  const takingOver=()=>coverage?.scope()==='takeover'
  const selectEvidence=(ordinary,replacement)=>{
    const evidence=[ordinary,replacement].filter(Boolean)
    return evidence.find(e=>e.regressions?.length || e.status==='inconclusive-known-repair') ??
      evidence.find(e=>e.confirmed?.length) ?? replacement ?? ordinary
  }
  const currentEvidence=report=>selectEvidence(comparison.currentEvidence(report),takeoverPair?.currentEvidence(report))
  function check(exec, includeCase = false, allowPrompt = true) {
    const work = tail.then(async () => {
      exec.signal.throwIfAborted()
      const tags = route()
      const prior = delivery.checkedPublic()
      let source
      try { source = delivery.sourceDigest() } catch (error) { return immutableInputReceipt(error) }
      const reuse = cacheable(prior,source,tags)
      const report = reuse ? prior : await delivery.verify(exec.signal, tags)
      exec.signal.throwIfAborted()
      const observe = pair => report.passed && (includeCase || pair.registered() || pair.hasConfirmed())
        ? pair.execute(report, exec.signal) : pair.currentEvidence(report)
      const ordinary = await observe(comparison)
      const replacement = takingOver() ? await observe(takeoverPair) : undefined
      const original = selectEvidence(ordinary,replacement)
      const semanticCoverage = coverage?.view(report,ordinary,replacement,comparison.registered(),takeoverPair?.registered())
      const deliveryEvidence = report.passed ? deliveryCoverage(report,original,semanticCoverage) : undefined
      const coveragePrompt = allowPrompt && deliveryEvidence?.status==='public-only' &&
        semanticCoverage && coverage.prompt(report,semanticCoverage)
      const selfCheck = caseEvidence(original)
      if (report.passed && deliveryEvidence.status!=='unresolved-difference')
        delivery.retain(report, {green:[],discriminating:[]}, {preferLatest:!original?.confirmed?.length})
      const failed=deliveryEvidence?.consumerIssue
      const firstError=(report.stderr||report.stdout||'').trim().split(/\r?\n/).filter(Boolean).at(-1)
      return {
        status:report.passed ? 'public-verified' : 'public-check-failed',
        passed:report.passed, checkId:report.checkId, sourceDigest:report.sourceDigest,
        outputFingerprint:report.outputFingerprint, deliveryEvidence,
        exitCode:report.exitCode, ...(reuse?{reused:true}:{}),
        ...(!report.passed || failed ? {difference:{
          path:failed?.path??report.missingOutputs?.[0]??null,
          detail:clip(failed?.detail??failed?.defect??firstError)
        }} : {}),
        ...(selfCheck ? {selfCheck} : {}), ...(semanticCoverage?{semanticCoverage}:{}),
        ...(coveragePrompt?{coveragePrompt}:{}), officialStrict:null
      }
    })
    tail = work.catch(() => {})
    return work
  }
  function diagnose({caseId, input, path, cause}) {
    const report=delivery.checkedPublic()
    const proof=[comparison.currentEvidence(report),takeoverPair?.currentEvidence(report)].find(e=>e?.caseId===caseId)
    if (proof?.caseId !== caseId || !proof?.confirmed?.some(r => r.input === input && r.path === path))
      return {status:'difference-not-reproduced',next:'Use the public result or continue with native tools. No diagnosis was registered.'}
    if (typeof cause !== 'string' || !cause.trim()) throw Error('Give a concrete suspected implementation cause.')
    const key = {caseId,input,path,sourceDigest:proof.sourceDigest}
    record({event:'diagnosed',...key,cause:clip(cause)})
    return {status:'diagnosed',...key,next:'Repair with native tools, then use sp_verify_root to replay the original input.'}
  }
  function notePlan(result, callId) {
    if (!result?.independentRuleFrozen) record({event:'independent-expectation-unconfirmed',callId,
      caseId:result?.caseSha256 ?? null,status:result?.status ?? 'unknown',
      reason:clip(result?.ruleDiagnostic ?? result?.reason)})
    return result
  }
  return {check, diagnose, notePlan, currentEvidence,
    requestCase(){requested=true},
    optional(consume=false){
      const report=delivery.checkedPublic(), active=takingOver()?takeoverPair:comparison
      const proofs=[comparison.currentEvidence(report),takeoverPair?.currentEvidence(report)]
      const suggest=!active.registered() && (coverage?.offered(consume) || requested)
      if(consume)requested=false
      return [...(suggest?['sp_plan_contract']:[]),
        ...(proofs.some(p=>p?.confirmed?.length)?['sp_diagnose_case']:[])]
    }}
}

export function finishPublicDelivery({joined, delivery, comparison, checked, record}) {
  const fields = {joined, officialStrict:null}
  if (!checked?.passed) return record({...fields,
    status:checked?.status??'public-check-required', publicDeliveryVerified:false,
    ...(checked?.difference?{difference:checked.difference}:{}), ...(checked?.next?{next:checked.next}:{})})
  const report = delivery.checkedPublic()
  if (!sameDelivery(checked,report)) return record({...fields,
    status:'public-delivery-invalid', publicDeliveryVerified:false,
    reason:report.reason??'Candidate or artifacts changed after the public check.'})
  const evidence = comparison.currentEvidence(report)
  const selfCheck = caseEvidence(evidence)
  const deliveryEvidence = deliveryCoverage(report,evidence,checked.semanticCoverage)
  const details = {...fields, checkId:report.checkId, sourceDigest:report.sourceDigest,
    outputFingerprint:report.outputFingerprint, deliveryEvidence, ...(selfCheck?{selfCheck}:{})}
  if (deliveryEvidence.status==='unresolved-difference') return record({...details,
    status:'public-delivery-with-unresolved-difference',publicDeliveryVerified:false,
    next:'Repair the recorded difference with native tools, then run sp_verify_public to replay the original check.'})
  const retained = delivery.retain(report, {green:[],discriminating:[]}, {preferLatest:true})
  if (retained?.status==='candidate-isolated') return record({...details,
    status:'retained-prior-public-candidate',publicDeliveryVerified:false,
    ...delivery.retainedReceipt(retained.selected)})
  const receipt = delivery.submit()
  if (retained?.selected !== receipt.sourceDigest || !sameDelivery(checked,receipt))
    throw Error('Submission differs from the verified public delivery')
  return record({...details,status:deliveryEvidence.status==='independent-covered' ?
    'public-delivery-verified' : 'public-delivery-public-only', artifactCount:receipt.artifacts.length,
    publicDeliveryVerified:true})
}
