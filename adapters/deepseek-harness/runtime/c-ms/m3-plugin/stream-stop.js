export function streamStopReview({active, state, currentSource, planned, last, persist, fallback}) {
  return function stopMessage() {
    if (!active) return fallback()
    const source = currentSource()
    const reviews = ['marker', 'transcript'].map(role => {
      const c = state.cases[role]
      return {role, result: last(c), unavailable: c?.unavailable?.sourceDigest === source}
    })
    if (reviews.every(({result}) => result?.sourceDigest === source && result.status === 'passed')) {
      return fallback()
    }
    const hasPlan = Boolean(planned())
    const key = JSON.stringify([source, hasPlan, ...reviews.map(({result, unavailable}) => [result?.attemptId, unavailable])])
    const count = state.streamStop?.key === key ? state.streamStop.count + 1 : 1
    state.streamStop = {key, count}
    persist({event:'stream-review-stop', count, hasPlan, sourceDigest:source,
      reviews:reviews.map(({role,result,unavailable}) => ({role,status:unavailable?'unavailable':result?.status??'unverified'}))})
    if (count > 2) throw Error('SP_UNRESOLVED_PARENT_VERIFICATION: no progress on the frozen stream checks after two reminders.')
    const firstStep = hasPlan ? '' : 'Use sp_plan_contract to freeze a public input and an independently predicted result. '
    return firstStep + 'Call sp_verify_root on the final source using the active offer ID, or no-offer if working alone. The registered verifier can observe a terminal even when the shell cannot. Inspect the frozen frame and close-state evidence, diagnose any mismatch, edit the implementation, and replay the same input with the delimiter check.'
  }
}
