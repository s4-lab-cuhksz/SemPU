import {isDeepStrictEqual} from 'node:util'

export const help = 'For a stream or interactive boundary: freeze one exact assertion at path "" for the ENTIRE result after all actions, including the complete ordered output and final state. Choose stable inputs and a meaningful action whose omission still gives a legal input and changes the result. Supply actionPath, a JSON pointer to that item in an input array. Predict what would be lost if processing stopped early. The worker checks omission, ordinary delivery, and short reads with the SAME action input. Choose a case that actually exercises a stream read and a nonempty trailing effect.'

export function streaming(text) {
  return /\b(stream(?:ing)?|pty|pipe|socket|incremental delivery)\b|流式|字节流|分段到达|管道读取/iu.test(text)
}

export function withoutAction(spec) {
  if (spec.assertions.length !== 1 || spec.assertions[0].path !== '' ||
      !Object.hasOwn(spec.assertions[0], 'expected') || Object.hasOwn(spec.assertions[0], 'comparison') ||
      Object.hasOwn(spec.assertions[0], 'absTolerance')) throw new Error(help)
  const ptr = spec.actionPath
  if (typeof ptr !== 'string' || ptr.length > 512 || !ptr.startsWith('/') || /~(?![01])/.test(ptr)) throw new Error(help)
  const keys = ptr.slice(1).split('/').map(k => k.replaceAll('~1','/').replaceAll('~0','~'))
  const index = keys.pop()
  const before = structuredClone(spec.input)
  let array = before
  for (const k of keys) {
    if (!array || typeof array !== 'object' || !Object.hasOwn(array,k)) throw new Error(help)
    array = array[k]
  }
  if (!Array.isArray(array) || !/^(0|[1-9]\d*)$/.test(index) || Number(index) >= array.length) throw new Error(help)
  array.splice(Number(index),1)
  return before
}

// Each request is independently bound to the same immutable source digest by the caller.
export async function boundaryRun(spec, run, checkOmission) {
  const omission=await checkOmission()
  if(omission.status!=='admitted') throw new Error('Omitted control on current source: '+omission.status)
  const normal = await run(spec.input)
  const split = await run(spec.input, 'short-reads')
  const expected = spec.assertions[0].expected
  const exact = r => r.exitCode === 0 && Object.hasOwn(r,'actual') && isDeepStrictEqual(r.actual, expected)
  const evidence = {actionPath:spec.actionPath, omittedDiffers:true, omittedExact:true,
    ordinaryExact:exact(normal), fragmentedExact:exact(split), readEvidence:split.readEvidence??null}
  if (normal.exitCode === 0 && split.exitCode === 0 && evidence.ordinaryExact && evidence.fragmentedExact) {
    if (!evidence.omittedDiffers || !(evidence.readEvidence?.forcedSplits > 0))
      throw new Error('Boundary coverage inconclusive: '+JSON.stringify(evidence))
  }
  const result = !exact(normal) ? normal : split
  return {...result, boundaryEvidence:evidence}
}
