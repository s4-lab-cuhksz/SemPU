import { createHash, randomUUID } from 'node:crypto'
import { closeSync, fsyncSync, mkdirSync, openSync, realpathSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import {createReceiptId} from './controller.js'
import {rootFileAllowed} from './workspace.js'

const prefix = 'sp-m3-'
const resultPrefix = 'SEMServe M3 PATCH\n'
const digest = value => createHash('sha256').update(value).digest('hex')

function requireLive(ctx, agent) {
  if (!agent || ctx.agents.get(agent.id) !== agent) throw new Error('SP requires the exact live DSH agent')
}

function localEvents(session) {
  const offset = session.inheritedEventCount
  if (!Number.isSafeInteger(offset) || offset < 0) throw new Error('Native session has no verified inheritance boundary')
  return session.snapshotEvents(offset)
}

function nativeParentAcceptance(parent, childId, envelope) {
  const events = localEvents(parent.session)
  const matches = message =>
    message?.source?.kind === 'agent-message' && message.source.form === 'relay'
    && message.source.senderSessionId === childId
    && message.content?.some(block => block.type === 'text' && block.text === envelope)
  for (const event of events) {
    if (event.type === 'user/message' && matches(event.data)) return true
    if (event.type === 'agent/inbox/spliced' && event.data.inserted?.some(matches)) return true
  }
  return false
}

function authenticInitialHandoff(agent, claim) {
  const expected = taskPrompt(claim.offerId, claim.item)
  for (const event of localEvents(agent.session)) {
    const candidates = event.type === 'user/message' ? [event.data]
      : event.type === 'agent/inbox/spliced' ? event.data.inserted ?? [] : []
    for (const message of candidates) {
      if (message?.source?.kind !== 'user') continue
      return message.content?.some(block => block.type === 'text' && block.text === expected) === true
    }
  }
  return false
}

// An incomplete write (e.g. power loss) remains a closed intent. Native inbox
// evidence can reconcile a successful send even if the receipt was never journaled.
function reserveSend(config, rootId, childId, offerId, itemId, envelope) {
  const key = digest(JSON.stringify([rootId, childId, offerId, itemId]))
  const dir = join(config.journalDirectory, 'm3-send-intents')
  mkdirSync(dir, { recursive: true, mode: 0o700 })
  const target = join(dir, key + '.json')
  let fd
  try {
    fd = openSync(target, 'wx', 0o600)
  } catch (error) {
    if (error.code !== 'EEXIST') throw error
    throw new Error('Prior send intent unresolved; check native parent inbox')
  }
  try {
    writeFileSync(fd, JSON.stringify({rootId, childId, offerId, itemId, envelopeHash:digest(envelope)}))
    fsyncSync(fd)
  } finally { closeSync(fd) }
}

function taskPrompt(offerId, item) {
  const handoff = { offerId, itemId:item.id, goal:item.goal, acceptance:item.acceptance, writes:item.writes, evidence:item.evidence }
  return ['SEMServe M3 WRITABLE HANDOFF', JSON.stringify(handoff),
    'Use sp_branch_read to inspect your isolated branch, sp_branch_write on the registered output, then sp_branch_check. After a passing local check call sp_deliver_patch({summary:"..."}) so the lead can merge and verify the complete task.'].join('\n')
}

/** Mount only in the isolated active M3 profile. Native DSH owns tool permission, scheduling and the parent inbox. */
export function createTeamBridge(ctx, config, {controllerFor, bookFor, helperFor, installChildTool, repairPaths, sealFor}) {
  const workspaceRoot = realpathSync(config.workspaceRoot)
  const nativeDispatch = new Map()
  const pending = new Map()
  const installed = new WeakSet()
  const restricted = new WeakSet()
  function member(agent) {
    requireLive(ctx, agent)
    return ctx.agentTeams.tryMembership(agent)
  }
  function branch(agent) {
    const m = member(agent)
    if (m?.role !== 'teammate' || m.root.id !== agent.session.header.parentSession) return null
    return bookFor(m.root)?.child(agent.id)
  }
  function enroll(agent) {
    if (!agent?.session?.header?.parentSession || ctx.agents.get(agent.id) !== agent) return
    // Own these guards in the child's Cordis scope. A plugin reload cannot widen
    // a live child's capabilities. Conflicting generations keep the safer deny.
    if (!restricted.has(agent)) {
      agent.ctx.tools.guard(guard)
      // Empty allowlist hides all native global tools. DSH-scoped Team and
      // branch tools remain registered and are individually guarded below.
      agent.ctx.tools.restrict({allow:[]})
      restricted.add(agent)
    }
    const m = member(agent)
    if (m?.role !== 'teammate' || m.root.id !== agent.session.header.parentSession) return
    const book=bookFor(m.root), slot=book?.byName(m.name)
    if(!slot)return
    const controller = controllerFor(m.root)
    const candidate = controller.lookupClaim(m.name)
    if (candidate && (!candidate.childId || candidate.childId === agent.id)) {
      const rows = ctx.agentTeams.listMembers(m.root).filter(row=>row.id === agent.id && row.name === m.name
        && row.role === 'teammate' && row.context === 'fork' && row.status !== 'failed')
      if (rows.length === 1 && (candidate.childId === agent.id
        || pending.get(m.name) === m.root || authenticInitialHandoff(agent,candidate))) {
        controller.bind({offerId:candidate.offerId,itemId:candidate.itemId,childId:agent.id})
      }
    }
    const actual=ctx.agentTeams.listMembers(m.root).filter(row=>row.id===agent.id&&row.name===m.name&&row.role==='teammate'&&row.status!=='failed')
    if(actual.length===1&&(slot.origin==='native'||controller.branch(agent.id))) book.bind(m.name,agent.id)
    if (book.child(agent.id) && !installed.has(agent)) {
      installChildTool(agent)
      installed.add(agent)
    }
  }
  function authorizedDispatch(exec) {
    const intent = nativeDispatch.get(exec.parent)
    return intent?.agent === exec.agent && intent.name === exec.name
      && intent.callId === exec.callId && intent.args === JSON.stringify(exec.arguments)
  }
  function guard(exec) {
    const agent = exec.agent
    const delegated = !!agent?.session?.header?.parentSession
    if (!agent) return 'M3 requires a scoped native agent'
    if (exec.name === 'spawn_teammate') {
      if(authorizedDispatch(exec))return
      if(delegated)return 'Child delegation is outside the registered two-slot budget'
      try{
        if(member(agent)?.role!=='lead')return 'Native team lead required'
        bookFor(agent).reserveNative(exec.arguments,exec.callId)
        return
      }catch(error){return error.message}
    }
    if (!delegated) {
      if (['sp_report_frontier','sp_decide_offer','sp_fork','sp_apply_patch','sp_merge','sp_verify_root','sp_verify_public','sp_probe_contract','sp_submit','sp_finish','sp_close_offer','list_agents','wait_agent'].includes(exec.name)) return
      if (['read','edit','write'].includes(exec.name) && rootFileAllowed(agent,workspaceRoot,exec.name,exec.arguments?.file_path,repairPaths,helperFor(agent))) return
      return 'M3 lead may use registered workspace files and controlled tools only'
    }
    try {
      const record = branch(agent)
      if (!record) return 'Unbound child is quarantined'
      if (['sp_branch_read','sp_branch_write','sp_branch_check','sp_deliver_patch'].includes(exec.name)) return
      if (exec.name === 'send_message' && exec.arguments?.target === 'lead' && (record.origin==='native'||authorizedDispatch(exec))) return
      return 'M3 children require their isolated branch tools'
    } catch {
      return 'Cannot establish child permissions'
    }
  }
  const releaseGuard = ctx.tools.guard(guard)
  const releaseCreated = ctx.on('agent/created', ({agent}) => { enroll(agent) })

  async function dispatch(agent, exec, nativeName, args) {
    requireLive(ctx,agent)
    if (exec?.agent !== agent || !exec.token || !exec.signal) throw new Error('Missing enclosing native tool authority')
    const callId = 'sp-' + randomUUID()
    if (nativeDispatch.has(exec.token)) throw new Error('Enclosing native call is already occupied')
    nativeDispatch.set(exec.token, {agent, name:nativeName, args:JSON.stringify(args), callId})
    try {
      const response = await agent.ctx.tools.execute({ name:nativeName, arguments:args,
        agent, parent:exec.token, rootCallId:exec.rootCallId, callId, signal:exec.signal })
      if (response.isError) throw new Error(nativeName + ' refused: ' + (response.error?.message ?? 'tool error'))
      return response.value
    } finally { nativeDispatch.delete(exec.token) }
  }
  return {
    branch,
    restore() { for (const agent of ctx.agents.list()) enroll(agent) },
    guardRoot(agent) {
      agent.ctx.tools.guard(guard)
      agent.ctx.tools.restrict({allow:['read','edit','write']})
    },
    async spawn(parent, {offerId,itemId}, exec) {
      const m = member(parent)
      if (m?.role !== 'lead' || m.root !== parent || parent.session.header.parentSession || exec?.agent !== parent || !exec.token) {
        throw new Error('Only the live root Team Lead may accept an SP handoff')
      }
      exec.signal.throwIfAborted()
      const controller = controllerFor(parent)
      const {item,nativeName:name} = controller.claim({offerId,itemId})
      if (!/^sp-m3-[a-f0-9]{24}$/.test(name)) throw new Error('Controller has no durable native Team name')
      const args = {name, description:'Isolated implementation and local check', context:'fork', prompt:taskPrompt(offerId,item)}
      bookFor(parent).reserve({origin:'sp',name,callId:exec.callId,item,offerId,context:'fork'})
      let reply
      pending.set(name,parent)
      try { reply = await dispatch(parent,exec,'spawn_teammate',args) }
      finally { pending.delete(name) }
      if (reply?.member?.target !== name) throw new Error('Unresolved native Team spawn receipt')
      const rows = ctx.agentTeams.listMembers(parent).filter(row =>
        row.name === name && row.role === 'teammate' && row.context === 'fork' && !['failed','provisioning'].includes(row.status))
      if (rows.length !== 1) throw new Error('Expected one committed native fork in this Team roster')
      const childSessionId = rows[0].id
      controller.bind({offerId,itemId,childId:childSessionId})
      const live = ctx.agents.get(childSessionId)
      if (live) enroll(live)
      return {offerId,itemId,childSessionId,context:'fork'}
    },
    async deliver(agent, {summary}, exec) {
      if (typeof summary !== 'string' || !summary.trim() || summary.length > 400) throw new Error('Invalid SP delivery summary')
      if (exec?.agent !== agent || !exec.token || !exec.signal) throw new Error('Missing original child execution')
      const record = branch(agent)
      if (!record) throw new Error('Only the bound native child may deliver')
      const parent = member(agent).root
      const controller = controllerFor(parent)
      if (!record.receipt && record.status !== 'accepted') throw new Error('M3 offer is closed')
      const patch = sealFor(parent,agent,record)
      const result = JSON.stringify({summary:summary.trim(),patchReceiptId:patch.receiptId})
      const entry = {offerId:record.offerId, itemId:record.item.id, childId:agent.id, result, patchReceiptId:patch.receiptId}
      const receiptId = createReceiptId(entry.offerId,entry.itemId,entry.childId,result)
      const envelope = resultPrefix + JSON.stringify({...entry,receiptId})
      if (record.receipt && record.receipt.result !== result) throw new Error('Conflicting delivery')
      if (!record.receipt && record.status !== 'accepted') throw new Error('SP offer no longer accepts a new delivery')
      if (!nativeParentAcceptance(parent,agent.id,envelope)) {
        if (record.receipt) throw new Error('Controller receipt has no matching parent native acceptance')
        reserveSend(config,parent.id,agent.id,entry.offerId,entry.itemId,envelope)
        const value = await dispatch(agent,exec,'send_message',{target:'lead',message:envelope})
        if (value?.sent !== true || !nativeParentAcceptance(parent,agent.id,envelope)) {
          throw new Error('Native parent acceptance is unresolved')
        }
      }
      return bookFor(parent).deliver(entry)
    },
    dispose() { releaseCreated?.(); releaseGuard?.() },
  }
}
