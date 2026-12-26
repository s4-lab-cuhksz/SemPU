import { sandboxRequest } from './sandbox-client.mjs'
import { validCommand } from './workspace.js'

/** A delivered patch requires successful, attributed and child-owned work after the inherited prefix. */
export function localProof(agent, record) {
  const cut = agent.session.inheritedEventCount
  if (!Number.isSafeInteger(cut) || cut < 0) throw new Error('Missing native child inheritance boundary')
  const calls = new Map()
  let read=false, wrote=false, checked=null
  for (const event of agent.session.snapshotEvents(cut)) {
    if (event.type === 'tool/call') {
      calls.set(event.seq,event.data)
      if (event.data.name === 'sp_branch_write' || event.data.name === 'sp_branch_check') checked=null
      continue
    }
    if (event.type !== 'tool/result' || event.sourceEventSeqs?.length !== 1) continue
    const call = calls.get(event.sourceEventSeqs[0]), msg=event.data.message
    if (!call || msg?.isError || msg?.source?.callId !== call.callId || msg?.toolCallId !== call.callId ||
        call.turn !== event.data.turn || call.step !== event.data.step) continue
    let response
    try {response=JSON.parse(msg.content.find(b => b.type === 'text').text)} catch {continue}
    if (response.itemId !== record.item.id || response.offerId !== record.offerId || response.childId !== agent.id) continue
    if (call.name === 'sp_branch_read' && response.ok === true) read=true
    if (call.name === 'sp_branch_write' && response.ok === true) wrote=true
    if (call.name === 'sp_branch_check' && response.passed === true && response.exitCode === 0 &&
        /^[a-f0-9]{64}$/.test(response.checkedDigest)) checked=response.checkedDigest
  }
  if (!read || !wrote || !checked) throw new Error('A child-local read, write and subsequent passing check are required')
  return checked
}

export function commandMatches(reply, argv) {
  if (!validCommand(argv)) throw new Error('Missing registered check command')
  if (!validCommand(reply.argv)) throw new Error('Missing frozen sandbox command')
  if (argv.length !== reply.argv.length || !argv.every((arg,i) => arg === reply.argv[i])) throw new Error('Sandbox command does not match the registered check')
  if (!Number.isInteger(reply.exitCode)) throw new Error('Missing check exit status')
}

export async function branchOperation(kind, agent, record, state, config, args, signal) {
  if (!record || record.childId !== agent.id || record.status !== 'accepted' || record.receipt) throw new Error('No active writable branch')
  const itemId=record.item.id, offerId=record.offerId
  const key={offerId:state.book.wave,itemId}, identity={offerId,itemId,childId:agent.id}
  if (state.merge.receipt(key)) throw new Error('Branch already sealed')
  const request={branchId:itemId,op:kind}
  if (kind === 'read' || kind === 'write') request.path=args.path
  if (kind === 'write') {
    if (!record.item.writes.includes(args.path)) throw new Error('Outside registered branch write scope')
    request.content=args.content
  }
  const before=kind === 'check' ? state.merge.branchDigest(key) : null
  const reply=await sandboxRequest(config.brokerSocket,request,{signal})
  signal.throwIfAborted()
  if (kind !== 'check') return {...reply,...identity}
  commandMatches(reply,config.slots[itemId].argv)
  const after=state.merge.branchDigest(key)
  if (before !== after) throw new Error('Branch source changed during check')
  return {...identity,passed:reply.exitCode===0,checkedDigest:after,exitCode:reply.exitCode,
    stdout:String(reply.stdout??'').slice(-2500),stderr:String(reply.stderr??'').slice(-2500)}
}

/** The recorded root decision is the only authority for the serial verification route. */
export function verificationRoute(controller, offerId) {
  const offer=controller.offer()
  if (!offer || offer.offerId!==offerId) throw new Error('Unknown M3 verification offer')
  if (offer.status==='delivered') return {offerId,serial:false}
  if (['declined','closed_partial','closed_unfulfilled'].includes(offer.status)) return {offerId,serial:true}
  throw new Error('Await both deliveries or explicitly close the incomplete offer before root verification')
}

export function finishRoot(state, offerId) {
  const route=verificationRoute(state.controller,offerId)
  const result=state.merge.requireVerified(route)
  if (result.route !== (route.serial ? 'serial' : 'merged')) throw new Error('Verifier receipt route mismatch')
  return {...result,status:route.serial ? 'verified_serial' : 'verified'}
}

export async function rootCheck(state, config, offerId, signal) {
  const route=verificationRoute(state.controller,offerId)
  const ticket=state.merge.prepareRootCheck(route)
  const reply=await sandboxRequest(config.brokerSocket,{branchId:config.rootCheck.workerId,op:'check'},{signal})
  signal.throwIfAborted()
  commandMatches(reply,config.rootCheck.argv)
  const output=String(reply.stdout??'')+'\n'+String(reply.stderr??'')
  const r=state.merge.recordRootCheck({...ticket,success:reply.exitCode===0,output})
  if (r.route !== (route.serial ? 'serial' : 'merged')) throw new Error('Verifier receipt route mismatch')
  return {...r,exitCode:reply.exitCode,passed:r.success}
}
