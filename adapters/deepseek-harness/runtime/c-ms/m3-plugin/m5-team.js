import { createHash, randomUUID } from 'node:crypto'
import { closeSync, fsyncSync, mkdirSync, openSync, realpathSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import {setTimeout as delay} from 'node:timers/promises'
import {createReceiptId} from './controller.js'
import {rootFileAllowed} from './workspace.js'

const resultPrefix = 'SEMServe M3 PATCH\n'
const digest = value => createHash('sha256').update(value).digest('hex')
const privateTools = new Set(['sp_branch_read','sp_branch_write','sp_branch_check','sp_deliver_patch'])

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
  // Previously issued tickets retain their original wire format at restore.
  const expected = claim.handoffPrompt ?? legacyTaskPrompt(claim.offerId, claim.item)
  if (claim.handoffPrompt!==undefined && digest(expected)!==claim.handoffSha256) return false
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

const handoffInstructions='Use sp_branch_read to inspect your isolated branch, sp_branch_write on the registered output, then sp_branch_check. After a passing local check call sp_deliver_patch({summary:"..."}) so the lead can merge and verify the complete task.'
function formatHandoff(fields) {
  return ['SEMServe M3 WRITABLE HANDOFF',JSON.stringify(fields),handoffInstructions].join('\n')
}

function legacyTaskPrompt(offerId, item) {
  const handoff = { offerId, itemId:item.id, goal:item.goal, acceptance:item.acceptance, writes:item.writes, evidence:item.evidence }
  return formatHandoff(handoff)
}

// UTF-8 byte caps preserve complete characters. Do not copy the parent's
// transcript, model reasoning, sibling prompts, filesystem or arbitrary fact text.
const unknown = 'unknown'
export const maxHandoffBytes=16384
const sha=value=>typeof value==='string'&&/^[a-f0-9]{64}$/.test(value)?value:unknown
function excerpt(value,limit) {
  if(typeof value!=='string'||!value) return unknown
  let size=0,end=0
  for(const ch of value){
    size+=Buffer.byteLength(ch)
    if(size>limit) break
    end+=ch.length
  }
  return value.slice(0,end)
}
function publicFacts(facts) {
  const observations=[]
  for(const f of facts??[]){
    if(!['public-check','contract-probe'].includes(f.kind)) continue
    const m=/^(passed|failed|inconclusive) source=([a-f0-9]{64})(?: case=([a-f0-9]{64}))?$/.exec(f.summary)
    if(m) observations.push({kind:f.kind,status:m[1],sourceDigest:m[2],...(m[3]?{caseDigest:m[3]}:{})})
  }
  return observations.length?observations.slice(-4):unknown
}
export function branchHandoff({offerId,item,generation,offerRevision,peerWrites=[],facts=[]},parentSessionId,config) {
  const publicTask=config.publicTask
  const available=typeof publicTask==='string' && !!publicTask.trim()
  const command=config.slots?.[item.id]?.argv
  const executable=Array.isArray(command)&&command.length>0&&command.every(v=>typeof v==='string')&&
    Buffer.byteLength(JSON.stringify(command))<=1024
  const sources=item.evidence.map(e=>{
    const usage=item.readPaths?.includes(e.path)?'execution':'reference'
    const peer=peerWrites.some(p=>p===e.path||e.path.startsWith(p+'/')||p.startsWith(e.path+'/'))
    return {id:e.id,path:e.path,usage,fileSha256:sha(e.sha256),observedSha256:sha(e.observedSha256),
      excerpt:peer?unknown:excerpt(e.summary,180)}
  })
  const spContext={schema:'m5-sp-branch-context/1',parentSessionId,offerId,offerRevision,generation,itemId:item.id,
    publicTask:{sha256:available?digest(publicTask):unknown,excerpt:available?excerpt(publicTask,1200):unknown,
      truncated:available?Buffer.byteLength(publicTask)>1200:unknown},
    sources, validation:{targets:item.validationTargets?.length?item.validationTargets:unknown,
      registeredArgv:executable?command:unknown,wholeTaskFacts:publicFacts(facts)},
    parentAssessment:{integrationRisk:excerpt(item.integrationRisk,320),validationRisk:excerpt(item.validationRisk,320)}}
  const fields={offerId,itemId:item.id,goal:item.goal,acceptance:item.acceptance,writes:item.writes,
    evidence:sources.map(s=>({id:s.id,sha256:s.fileSha256})),spContext}
  let prompt=formatHandoff(fields)
  if(Buffer.byteLength(prompt)>maxHandoffBytes){
    // Prefer exact file names and digests to excerpts when paths are long.
    for(const s of sources) s.excerpt=unknown
    spContext.publicTask.excerpt=unknown
    if(available)spContext.publicTask.truncated=true
    prompt=formatHandoff(fields)
  }
  if(Buffer.byteLength(prompt)>maxHandoffBytes) throw new Error('Registered branch context exceeds 16 KiB; narrow the proposed sources')
  return prompt
}

/** Native DSH owns tool authority, scheduling and the parent inbox in both M5 policies. */
export function createTeamBridge(ctx, config, {controllerFor, hasRoot, bookFor, helperFor, installChildTool, repairPaths, sealFor}) {
  const workspaceRoot = realpathSync(config.workspaceRoot)
  const isolated = config.nativePolicy === 'benchmark'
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
    if (m?.role !== 'teammate' || m.root.id !== agent.session.header.parentSession || !hasRoot(m.root)) return null
    return bookFor(m.root)?.child(agent.id)
  }
  function belongsToDeployment(agent) {
    const parentId = agent?.session?.header?.parentSession
    return parentId ? hasRoot(ctx.agents.get(parentId)) : hasRoot(agent)
  }
  function managedChild(agent) {
    if (!agent?.session?.header?.parentSession || !belongsToDeployment(agent)) return false
    if (isolated) return true
    const parent = ctx.agents.get(agent.session.header.parentSession)
    // DSH publishes Team membership asynchronously on some restore paths.
    // Accept only a registered SP slot name belonging to this root.
    const m = member(agent)
    const name = m?.root === parent ? m.name : ctx.agentTeams.listMembers(parent).find(row => row.id===agent.id)?.name
    if (!name) return false
    const slot = bookFor(parent).byName(name)
    return slot?.origin === 'sp'
  }
  function enroll(agent) {
    if (!agent?.session?.header?.parentSession || ctx.agents.get(agent.id) !== agent || !managedChild(agent)) return
    // Own these guards in the child's Cordis scope. A plugin reload cannot widen
    // a live child's capabilities. Conflicting generations keep the safer deny.
    if (!restricted.has(agent)) {
      agent.ctx.tools.guard(exec=>guardManagedChild(agent,exec))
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
    const rows=ctx.agentTeams.listMembers(m.root).filter(row=>row.id===agent.id&&row.name===m.name&&
      row.role==='teammate'&&row.context===slot.context&&row.status!=='failed')
    // DSH durably registers "provisioning", then starts the child's first
    // turn, then commits "active". Publish the scoped schema at the first
    // event; tool execution still requires a committed, authenticated binding.
    const authorized = rows.length===1 && (slot.origin==='native' || (candidate &&
      (!candidate.childId || candidate.childId===agent.id) &&
      (candidate.childId===agent.id || pending.get(m.name)===m.root || authenticInitialHandoff(agent,candidate))))
    if (authorized && !installed.has(agent)) {
      installChildTool(agent,slot)
      installed.add(agent)
    }
    if (candidate && (!candidate.childId || candidate.childId === agent.id)) {
      if (authorized && rows[0].context==='fork' && rows[0].status!=='provisioning') {
        controller.bind({offerId:candidate.offerId,itemId:candidate.itemId,childId:agent.id})
      }
    }
    if(authorized && rows[0].status!=='provisioning' && (slot.origin==='native'||controller.branch(agent.id))) book.bind(m.name,agent.id)
  }
  function authorizedDispatch(exec) {
    const intent = nativeDispatch.get(exec.parent)
    return intent?.agent === exec.agent && intent.name === exec.name
      && intent.callId === exec.callId && intent.args === JSON.stringify(exec.arguments)
  }
  function guardManagedChild(agent,exec) {
    if (exec.agent !== agent) return
    try {
      const record = branch(agent)
      if (!record) return installed.has(agent)&&privateTools.has(exec.name) ? undefined : 'Unbound child is quarantined'
      if (privateTools.has(exec.name)) return
      if (exec.name === 'send_message' && exec.arguments?.target === 'lead' && (record.origin==='native'||authorizedDispatch(exec))) return
      return 'Managed children require their isolated branch tools'
    } catch { return 'Cannot establish child permissions' }
  }
  function guard(exec) {
    const agent = exec.agent
    if (!agent || !belongsToDeployment(agent)) return
    if (agent.session.header.parentSession) {
      if (managedChild(agent)) return guardManagedChild(agent,exec)
      return
    }
    if(exec.name==='spawn_teammate')return 'Use the registered semantic EU dispatch'
    if (isolated) {
      if (['sp_read_tool_receipt','sp_report_frontier','sp_decide_offer','sp_fork','sp_apply_patch','sp_merge','sp_verify_root','sp_verify_public','sp_plan_contract','sp_review_fields','sp_prepare_expectation','sp_check_expectation','sp_diagnose_case','sp_check_boundary','sp_probe_contract','sp_reference_case','sp_submit','sp_finish','sp_close_offer','list_agents','wait_agent'].includes(exec.name)) return
      if (['read','edit','write'].includes(exec.name) && rootFileAllowed(agent,workspaceRoot,exec.name,exec.arguments?.file_path,repairPaths,helperFor(agent))) return
      return 'M3 lead may use registered workspace files and controlled tools only'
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
    branch, enrollChild:enroll,
    hasBoundSpWorker(agent) {
      if (!installed.has(agent) || !restricted.has(agent)) return false
      const m = member(agent)
      return m?.role === 'teammate' && hasRoot(m.root) && m.root.id === agent.session.header.parentSession &&
        bookFor(m.root)?.byName(m.name)?.origin === 'sp' && Boolean(branch(agent))
    },
    async requireBranch(agent,signal) {
      const until=Date.now()+5000
      do {
        signal.throwIfAborted()
        requireLive(ctx,agent)
        enroll(agent)
        const record=branch(agent)
        if(record) return record
        if(!installed.has(agent)) break
        await delay(25,undefined,{signal})
      } while(Date.now()<until)
      throw new Error('DSH did not commit this registered branch identity')
    },
    restore() { for (const agent of ctx.agents.list()) enroll(agent) },
    isClaimedNestedSpawn(exec) {
      if(exec.name!=='spawn_teammate' || !exec.parent || !authorizedDispatch(exec)) return false
      const root=exec.agent, name=exec.arguments?.name
      if(pending.get(name)!==root || root.session.header.parentSession) return false
      const ctl=controllerFor(root), offer=ctl?.offer(), claim=ctl?.lookupClaim(name)
      return Boolean(offer?.status==='accepted' && claim && claim.offerId===offer.offerId && !claim.childId)
    },
    guardRoot(agent) {
      if (isolated) {
        agent.ctx.tools.guard(guard)
        agent.ctx.tools.restrict({allow:['read','edit','write']})
      }
    },
    async spawn(parent, {offerId,itemId}, exec) {
      const m = member(parent)
      if (m?.role !== 'lead' || m.root !== parent || parent.session.header.parentSession || exec?.agent !== parent || !exec.token) {
        throw new Error('Only the live root Team Lead may accept an SP handoff')
      }
      exec.signal.throwIfAborted()
      const controller = controllerFor(parent)
      if (bookFor(parent).all().some(s=>s.item.id===itemId)) throw new Error('Registered branch slot already occupied')
      const {item,nativeName:name,handoffPrompt} = controller.claim({offerId,itemId},record=>branchHandoff(record,parent.id,config))
      if (!/^sp-m3-[a-f0-9]{24}$/.test(name)) throw new Error('Controller has no durable native Team name')
      const args = {name, description:'Isolated implementation and local check', context:'fork', prompt:handoffPrompt}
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
