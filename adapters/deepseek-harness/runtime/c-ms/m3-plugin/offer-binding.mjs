import {createHash} from 'node:crypto'
import {attachSemanticEU} from './dsh-tools.mjs'
import {ensure} from './execution-unit.mjs'

// Convert the existing public controller receipt to a scoped EU contract.
// registration is host-owned and contains only the frozen public task paths/checks.
export function fromAcceptedOffer(controller,registration,host){
  const offer=controller.offer()
  if(offer?.status!=='accepted')return null
  const files=host.snapshot()
  const items=offer.items.map(item=>{
    ensure(!controller.inspectClaim({offerId:offer.offerId,itemId:item.id}),'Offer item already has a native dispatch intent')
    ensure(Array.isArray(item.dependsOn) && !item.dependsOn.length,'Dependent item is outside an independent wave')
    const slot=registration.slots.get(item.id)
    ensure(slot && Array.isArray(item.evidence) && item.evidence.length,'No host contract or bound public evidence')
    ensure(JSON.stringify([...item.writes].sort())===JSON.stringify([...slot.writes].sort()),'Offer write scope differs from registration')
    const approved=new Set([...slot.reads,...slot.writes]),inputs=new Map()
    for(const {path,sha256} of item.evidence){
      const text=files.get(path)
      ensure(approved.has(path) && typeof text==='string' && createHash('sha256').update(text).digest('hex')===sha256,
        'Offer public input unavailable or stale')
      if(!item.readPaths || item.readPaths.includes(path) || slot.writes.includes(path))inputs.set(path,text)
    }
    for(const {path,text} of slot.material??[]){
      ensure(files.get(path)===text,'Registered public material changed before binding')
      inputs.set(path,text)
    }
    for(const path of slot.writes)if(files.has(path))inputs.set(path,files.get(path))
    return {id:item.id,goal:item.goal,acceptance:item.acceptance,inputs:[...inputs].map(([path,text])=>({path,text})),
      writes:[...item.writes],checks:slot.checks,deferred:slot.deferred}
  })
  return {status:'accepted',offerId:offer.offerId,revision:offer.revision,
    checkpoint:{revision:JSON.stringify([offer.generation,offer.revision]),facts:registration.facts??[]},items}
}

// For an exclusively EU-configured lead. Use the existing controller's MANUAL
// decision path; it binds the actual parent plan without native Team dispatch.
export function attachOfferSemanticEU({controller,registration,host,parent,...runtime}){
  ensure(registration.dispatchMode==='manual' && registration.branchBackend==='semantic-eu','EU requires exclusive manual native dispatch')
  const unguard=parent.ctx.tools.guard(exec=>{
    if(exec.agent===parent && (exec.name==='sp_fork' || exec.name==='spawn_teammate'))
      return 'This lead uses the semantic EU backend exclusively'
  })
  try{
    const binding=attachSemanticEU({parent,host,...runtime,acceptedPlan:()=>fromAcceptedOffer(controller,registration,host)})
    return {audit:binding.audit,async dispose(){try{await binding.dispose()}finally{unguard()}}}
  }catch(e){unguard();throw e}
}
