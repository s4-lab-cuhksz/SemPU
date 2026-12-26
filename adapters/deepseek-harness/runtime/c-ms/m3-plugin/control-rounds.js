import {appendFileSync} from 'node:fs'
import {join} from 'node:path'
import {controlToolCatalog} from './host-tools.js'

import {controlRecovery} from './control-recovery.mjs'

const REPORT = 'sp_report_frontier'
const DECIDE = 'sp_decide_offer'
const controls = new Set([REPORT, DECIDE])

// One binding per root per admitted step. Never recover an identity from model text.
export function installControlRounds(ctx, roots, targets) {
  const active = new WeakMap()
  const recoveries = new WeakMap()
  function recovery(agent) {
    if (!recoveries.has(agent)) recoveries.set(agent, controlRecovery(roots.get(agent).stateDirectory))
    return recoveries.get(agent)
  }
  function activate(agent, round) {
    if (!recovery(agent).bypassed(round.name, round.ids)) active.set(agent, round)
  }
  ctx.deepseekLlmApiExtensions.register('tool_choice', {
    prepare({sessionId, purpose, body}) {
      if (!sessionId || purpose || !body.tools?.length) return
      const agent = ctx.agents.get(sessionId)
      const round = active.get(agent)
      if (!round || !roots.has(agent)) return
      return {value:{type:'tool', name:round.name}}
    },
  })
  ctx.deepseekLlmApiExtensions.register('dsh_sp_contract_v1', {
    prepare({sessionId,purpose,body}) {
      if (!sessionId || purpose || !body?.tools?.length) return
      const agent=ctx.agents.get(sessionId)
      const contract=active.get(agent)?.contract
      if (contract && roots.has(agent)) return {value:{...contract,catalog:controlToolCatalog()}}
    },
  })
  return {
    enter(agent, recovery) {
      active.delete(agent)
      const state = roots.get(agent)
      if (!state) return
      if(state.controller.argumentBudget.blocked(DECIDE)){
        state.controller.releaseBlockedDecision()
        return
      }
      const offer = state.controller.offer()
      if (offer?.status === 'offered' || (recovery && offer?.status === 'accepted')) {
        activate(agent,{name:DECIDE, contract:{tool:DECIDE,ids:offer.items.map(i=>i.id)}, recovery:recovery===true && offer.status==='accepted', ids:{offerId:offer.offerId,offerRevision:offer.revision}})
        return
      }
      const window = state.controller.recoverWindow()
      if (window) activate(agent,{name:REPORT, contract:{tool:REPORT,ids:targets.map(i=>i.id),readPaths:[...new Set(window.evidence.map(e=>e.path))].sort()}, ids:{generation:window.generation}})
    },
    isRecovery(agent,exec) {
      const round=active.get(agent)
      return !!exec?.token && exec.agent===agent && round?.recovery===true && round.token===exec.token
    },
    isControl(agent) { return active.has(agent) },
    end(agent) { active.delete(agent) },
    reportBypassed(agent) {
      return recovery(agent).bypassed(REPORT, {generation:roots.get(agent).controller.frontier().generation})
    },
    protocolFailure(agent, control, exec) {
      const round = active.get(agent)
      if (!round || round.name!==control || exec.agent!==agent || exec.parent || round.token ||
          typeof exec.callId!=='string' || !exec.callId) throw Error('No live control call to recover')
      return round.protocolReceipt ??= recovery(agent).failed(round.name, round.ids, exec.callId)
    },
    guard(exec) {
      const round = active.get(exec.agent)
      if (!round) return controls.has(exec.name) ? 'This action needs its own current SP control step.' : undefined
      // The gateway-only receiver has no business effects. Each original
      // tool ID gets a result, while the entire failed reply consumes one try.
      if (exec.name==='sp_local_rejection' && !exec.parent && !round.token) return
      if (round.protocolReceipt) return 'This control reply was rejected before execution.'
      // The accepted decision calls the native dispatcher under its existing authority token.
      if (exec.parent && exec.parent === round.token && exec.name === 'spawn_teammate' && round.name === DECIDE) return
      if (exec.name !== round.name || exec.parent || round.token) return 'Only the single bound SP control action can run in this step.'
      round.token = exec.token
    },
    bind(agent, name, args) {
      const round = active.get(agent)
      if (!round || round.name !== name) throw new Error('No matching SP control step')
      const supplied=Object.fromEntries(Object.keys(round.ids).filter(k=>args[k]!==undefined).map(k=>[k,args[k]]))
      if(Object.keys(supplied).length){
        const directory=roots.get(agent)?.stateDirectory
        if(!directory)throw new Error('Missing host control journal')
        appendFileSync(join(directory,'control-identity-events.jsonl'),JSON.stringify({event:'host-owned-identity',name,supplied,bound:round.ids})+'\n',{mode:0o600})
      }
      if(Object.keys(supplied).some(key=>supplied[key]!==round.ids[key])) {
        throw new Error('Stale SP control identity for the current round.')
      }
      // Native guard authorizes this exact round/token. Model values are never
      // authority: the host always binds its own IDs and archives supplied text.
      return {...args,...round.ids}
    },
  }
}
