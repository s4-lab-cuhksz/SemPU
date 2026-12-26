import {closeSync,fsyncSync,linkSync,openSync,readFileSync,unlinkSync,writeFileSync} from 'node:fs'
import {join} from 'node:path'
import {randomUUID} from 'node:crypto'
import {finishRoot} from './operations.js'

function committedFinish(events, check) {
  const calls = new Map()
  for (const event of events) {
    if (event.type === 'tool/call' && event.data.name === 'sp_finish') calls.set(event.seq,event.data.callId)
    if (event.type !== 'tool/result' || event.sourceEventSeqs?.length !== 1) continue
    const callId=calls.get(event.sourceEventSeqs[0]), msg=event.data.message
    if (!callId || msg?.isError || msg?.toolCallId !== callId || msg.source?.callId !== callId) continue
    let data
    try {data=JSON.parse(msg.content[0].text)} catch {continue}
    if (data.status===check.status && data.route===check.route && data.sourceDigest===check.sourceDigest && data.checkId===check.checkId) return true
  }
  return false
}

function publish(dir,turn,row) {
  const bytes=JSON.stringify(row)
  const path=join(dir,'terminal-'+String(turn)+'-'+row.status+'.json')
  const tmp=join(dir,'.terminal-'+randomUUID())
  const fd=openSync(tmp,'wx',0o600)
  try {
    try {writeFileSync(fd,bytes);fsyncSync(fd)} finally {closeSync(fd)}
    try {linkSync(tmp,path)} catch(e) {
      if (e.code !== 'EEXIST' || readFileSync(path,'utf8')!==bytes) throw e
    }
  } finally {unlinkSync(tmp)}
}

/** A natural end_turn is not proof of success. Give the lead one bounded reminder. */
export function certifyOrRemind(state,agent,turn,signal,makeMessage) {
  const offer=state.controller.offer()
  if (!offer || !['accepted','delivered','declined','closed_partial','closed_unfulfilled'].includes(offer.status) || signal.aborted) return
  const events=agent.session.snapshotEvents()
  let verified
  try {verified=finishRoot(state,offer.offerId)} catch { /* verification may still be pending */ }
  if (verified && committedFinish(events,verified)) {
    publish(state.stateDirectory,turn,{status:verified.status,route:verified.route,offerId:offer.offerId,checkId:verified.checkId,sourceDigest:verified.sourceDigest})
    return
  }
  const sourceKind='semserve-m2-final-check'
  const reminded=state.reminder === offer.offerId || events.some(e=>e.type==='user/message' &&
    e.data.source?.kind===sourceKind && e.data.source.offerId===offer.offerId)
  if (!reminded) {
    state.reminder=offer.offerId
    agent.steer(makeMessage({source:{kind:sourceKind,form:'notice',summary:'Root verification pending',offerId:offer.offerId},
      content:[{type:'text',text:'The current offer has no certified finish. Merge both delivered patches, or explicitly close an incomplete offer and complete the implementation serially. For an already declined or closed offer continue serially. Run the root check, repair any failure and call sp_finish after it passes.'}]}))
    return
  }
  publish(state.stateDirectory,turn,{status:'uncertified',offerId:offer.offerId})
}
