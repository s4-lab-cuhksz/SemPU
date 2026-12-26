import {appendFileSync,existsSync,readFileSync,renameSync,writeFileSync} from 'node:fs'
import {join} from 'node:path'

export function createFrontierAdmission({controller, capacity, directory, material=()=>({ready:true})}) {
  const manifest=join(directory,'lean-frontier-window.json')
  let previous=existsSync(manifest)?JSON.parse(readFileSync(manifest,'utf8')).key:undefined
  let lastBlocked
  function record(reason, evidence) {
    const key=JSON.stringify([reason,evidence])
    if(key===lastBlocked)return
    lastBlocked=key
    appendFileSync(join(directory,'lean-frontier-admission.jsonl'),JSON.stringify({reason,evidence})+'\n',{mode:0o600})
  }
  return async signal=>{
    signal.throwIfAborted()
    const candidate=controller.reportableEvidence()
    if(!candidate)return false
    if(previous===candidate.key && !controller.recoverWindow())return false
    const readiness=material()
    if(!readiness.ready){
      record(readiness.reason,[candidate.key,readiness.detail])
      return false
    }
    const available=await capacity()
    signal.throwIfAborted()
    if(!available.canOverlapTwo){
      record(available.reason??'capacity-unavailable',candidate.key)
      return false
    }
    const current=controller.reportableEvidence()
    if(current?.key!==candidate.key || current.generation!==candidate.generation)return false
    previous=candidate.key
    writeFileSync(manifest+'.tmp',JSON.stringify({key:previous}),{mode:0o600})
    renameSync(manifest+'.tmp',manifest)
    lastBlocked=null
    return true
  }
}

export function conciseHandoff(status, offer, imported) {
  const paths = values => values.slice(0,6).map(p=>p.length<=180?p:p.slice(0,177)+'...')
  const takeover=(status.takeover??[]).map(r=>({item:r.item,unitId:r.unitId,files:paths(r.paths),
    code:r.code,reason:String(r.lastCheck?.detail??r.reason??'').slice(0,140)}))
  return {status:takeover.length?'eu-parent-takeover':'eu-joined',offer:status.offer,dispatchCallId:status.dispatchCallId,
    branches:offer.items.map(item=>({item:item.id,files:paths(item.writes),
      state:imported.includes(item.id)?'adopted':takeover.some(r=>r.item===item.id)?'parent-takeover':'checked-awaiting-import'})),
    applied:imported,takeover,
    next:takeover.length?'Keep adopted files and implement unfinished files. Verify the actual delivery.':
      'Finish any parent-owned integration and run sp_verify_public to adopt and check the assembled delivery.'}
}
