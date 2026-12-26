import { createHash, randomUUID } from 'node:crypto'
import { closeSync, fsyncSync, mkdirSync, openSync, readFileSync, realpathSync, statSync, writeFileSync } from 'node:fs'
import { isAbsolute, join, relative, resolve, sep } from 'node:path'
import {createReceiptId} from './controller.js'
import {observeNativeRead} from './host-evidence.js'

const prefix = 'sp-m1-'
const resultPrefix = 'SEMServe M1 RESULT\n'
const digest = value => createHash('sha256').update(value).digest('hex')

function requireLive(ctx, agent) {
  if (!agent || ctx.agents.get(agent.id) !== agent) throw new Error('SP requires the exact live DSH agent')
}

function readDenial(root, agent, filePath, item) {
  if (typeof filePath !== 'string' || !filePath || filePath.includes('\0')) return 'M1 read: invalid native file_path'
  try {
    const events = agent.session.snapshotEvents()
    const cwd = events.findLast(e=>e.type==='working-directory/change')?.data.cwd ?? agent.session.header.cwd
    if (!cwd || realpathSync(cwd) !== root) return 'M1 read: effective cwd outside the registered workspace'
    const selected = resolve(cwd, filePath)
    const actual = realpathSync(selected)
    const rel = relative(root, actual)
    if (!rel || rel === '..' || rel.startsWith('..' + sep) || isAbsolute(rel) || actual !== selected) return 'M1 read: path outside the direct workspace files'
    const stat = statSync(actual)
    if (!stat.isFile()) return 'M1 read: expected a regular file'
    if (!item) return
    if (stat.size > 1024 * 1024) return 'M1 read: evidence file exceeds the registered size limit'
    const file = item.evidence.find(entry => entry.path === rel.split(sep).join('/'))
    if (!file) return 'M1 read: file absent from the assigned work item'
    if (digest(readFileSync(actual)) !== file.sha256) return 'M1 read: file contents changed after the offer'
  } catch {
    return 'M1 read: failed to resolve the file or verify its contents'
  }
}

function localEvents(session) {
  const offset = session.inheritedEventCount
  if (!Number.isSafeInteger(offset) || offset < 0) throw new Error('Native session has no verified inheritance boundary')
  return session.snapshotEvents(offset)
}

function observedAssignedRead(agent, root, item) {
  let evidence = false
  const state = {calls:new Map(),controller:{observeRead({path}) {
    if (readDenial(root, agent, path, item) === undefined) evidence = true
  }}}
  for (const event of localEvents(agent.session)) observeNativeRead(state,event,root)
  return evidence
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
  const dir = join(config.journalDirectory, 'm1-send-intents')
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
  const handoff = { offerId, itemId:item.id, goal:item.goal, acceptance:item.acceptance, evidence:item.evidence }
  return ['SEMServe M1 READ-ONLY HANDOFF', JSON.stringify(handoff),
    'Use read on your listed evidence. Submit findings and evidence to the Team Lead with sp_deliver_result({result:"..."}). The result must be observational, up to 3000 characters.'].join('\n')
}

/** Mount only in the isolated active M1 profile. Native DSH owns tool permission, scheduling and the parent inbox. */
export function createTeamBridge(ctx, config, {controllerFor, installChildTool}) {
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
    if (m?.role !== 'teammate' || m.root.id !== agent.session.header.parentSession || !m.name.startsWith(prefix)) return null
    return controllerFor(m.root).branch(agent.id)
  }
  function enroll(agent) {
    if (!agent?.session?.header?.parentSession || ctx.agents.get(agent.id) !== agent) return
    // Own these guards in the child's Cordis scope. A plugin reload cannot widen
    // a live child's capabilities. Conflicting generations keep the safer deny.
    if (!restricted.has(agent)) {
      agent.ctx.tools.guard(guard)
      // DSH validates names against the GLOBAL registry. send_message and
      // sp_deliver_result are scoped contributions; keep each under guard.
      agent.ctx.tools.restrict({allow:['read']})
      restricted.add(agent)
    }
    const m = member(agent)
    if (m?.role !== 'teammate' || m.root.id !== agent.session.header.parentSession || !m.name.startsWith(prefix)) return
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
    if (controller.branch(agent.id) && !installed.has(agent)) {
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
    // Reserve the namespace even for otherwise-unconstrained root calls.
    if (exec.name === 'spawn_teammate' && exec.arguments?.name?.startsWith?.(prefix) && !authorizedDispatch(exec)) {
      return 'SP teammate names are reserved for accepted work items'
    }
    if (!delegated) return
    try {
      const m = member(agent)
      if (m?.role !== 'teammate' || m.root.id !== agent.session.header.parentSession) return 'Unregistered child is quarantined'
      const reserved = m.name.startsWith(prefix)
      const record = reserved ? branch(agent) : null
      if (reserved && !record) return 'Unbound SP child is quarantined'
      if (exec.name === 'read') return readDenial(workspaceRoot,agent,exec.arguments?.file_path,record?.item)
      if (exec.name === 'sp_deliver_result' && record) return
      if (exec.name === 'send_message' && exec.arguments?.target === 'lead' && (!reserved || authorizedDispatch(exec))) return
      return 'M1 children may only read permitted files and report to their Team Lead'
    } catch {
      return 'Cannot establish child permissions'
    }
  }
  const releaseGuard = ctx.tools.guard(guard)
  const releaseCreated = ctx.on('agent/created', ({agent}) => { enroll(agent) })
  for (const agent of ctx.agents.list()) enroll(agent)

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
    async spawn(parent, {offerId,itemId}, exec) {
      const m = member(parent)
      if (m?.role !== 'lead' || m.root !== parent || parent.session.header.parentSession || exec?.agent !== parent || !exec.token) {
        throw new Error('Only the live root Team Lead may accept an SP handoff')
      }
      exec.signal.throwIfAborted()
      const controller = controllerFor(parent)
      const {item,nativeName:name} = controller.claim({offerId,itemId})
      if (!/^sp-m1-[a-f0-9]{24}$/.test(name)) throw new Error('Controller has no durable native Team name')
      const args = {name, description:'Read-only SP evidence review', context:'fork', prompt:taskPrompt(offerId,item)}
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
    async deliver(agent, {result}, exec) {
      if (typeof result !== 'string' || !result.trim() || result.length > 3000) throw new Error('Invalid SP result')
      if (exec?.agent !== agent || !exec.token || !exec.signal) throw new Error('Missing original child execution')
      const record = branch(agent)
      if (!record) throw new Error('Only the bound native child may deliver')
      const parent = member(agent).root
      const controller = controllerFor(parent)
      const entry = {offerId:record.offerId, itemId:record.item.id, childId:agent.id, result}
      const receiptId = createReceiptId(entry.offerId,entry.itemId,entry.childId,result)
      const envelope = resultPrefix + JSON.stringify({...entry,receiptId})
      if (record.receipt && record.receipt.result !== result) throw new Error('Conflicting delivery')
      if (!record.receipt && record.status !== 'accepted') throw new Error('SP offer no longer accepts a new delivery')
      if (!nativeParentAcceptance(parent,agent.id,envelope)) {
        if (record.receipt) throw new Error('Controller receipt has no matching parent native acceptance')
        if (!observedAssignedRead(agent,workspaceRoot,record.item)) throw new Error('A successful child-local native read of an assigned evidence file is required')
        reserveSend(config,parent.id,agent.id,entry.offerId,entry.itemId,envelope)
        const value = await dispatch(agent,exec,'send_message',{target:'lead',message:envelope})
        if (value?.sent !== true || !nativeParentAcceptance(parent,agent.id,envelope)) {
          throw new Error('Native parent acceptance is unresolved')
        }
      }
      return controller.deliver(entry)
    },
    dispose() { releaseCreated?.(); releaseGuard?.() },
  }
}
