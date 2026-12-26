import {existsSync, readFileSync, renameSync, writeFileSync} from 'node:fs'
import {join} from 'node:path'

const ordinaryPrompt = 'Use sp_plan_contract for one public boundary with contrastCase and ruleCheck, then verify.'
const takeoverPrompt = 'Use sp_plan_contract for one boundary of the taken-over work with contrastCase and ruleCheck, then verify.'

function independentStatus(receipt, registered) {
  if (receipt?.regressions?.length) return 'regression'
  if (receipt?.confirmed?.length) return 'difference'
  if (receipt?.status === 'passed' && receipt.independentRuleFrozen) return 'covered'
  return receipt ? 'unconfirmed' : registered ? 'pending' : 'uncovered'
}

export function verificationCoverage(directory) {
  const file = join(directory, 'verification-coverage.json')
  let state = existsSync(file) ? JSON.parse(readFileSync(file, 'utf8')) : {notices: {}}
  function save(next) {
    writeFileSync(file + '.tmp', JSON.stringify(next), {mode: 0o600})
    renameSync(file + '.tmp', file)
    state = next
  }
  function takeover(handoff) {
    if (handoff?.status !== 'eu-parent-takeover' || !handoff.takeover?.length || state.takeover) return
    save({...state, takeover: {offer: handoff.offer, items: handoff.takeover.map(x => x.item).sort()}})
  }
  const scope = () => state.takeover ? 'takeover' : 'public'
  function view(report, ordinary, replacement, registered, takeoverRegistered) {
    const coverage = {
      independent: independentStatus(ordinary, registered),
      consumer: report?.consumerReview?.status ?? 'uncovered',
    }
    if (state.takeover) coverage.takeover = independentStatus(replacement, takeoverRegistered)
    return coverage
  }
  function prompt(report, value) {
    const lane = scope()
    if (!report?.passed || state.notices[lane] || (lane === 'takeover' ? value.takeover : value.independent) !== 'uncovered') return
    save({...state, notices: {...state.notices, [lane]: report.checkId}})
    return lane === 'takeover' ? takeoverPrompt : ordinaryPrompt
  }
  function offered(consume = false) {
    const lane = scope()
    if (!state.notices[lane] || state.shown?.[lane]) return false
    if (consume) save({...state, shown: {...state.shown, [lane]: true}})
    return true
  }
  return {takeover, scope, view, prompt, offered,
    takeoverItems: () => [...(state.takeover?.items ?? [])]}
}
