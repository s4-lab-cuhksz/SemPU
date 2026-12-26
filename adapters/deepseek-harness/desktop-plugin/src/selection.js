import {digest,ensure} from './core/execution-unit.mjs'
import {checkText} from './core/frontier-rules.js'
import {conflicts} from './core/frontier-evidence.js'
import {bindReport,checkItems} from './planning.js'
import {capture,content} from './workspace.js'
import {propose} from './wave.js'

// Track actual publications across waves, independently of mutable report IDs
// and the short history shown to the model. A read alone is not a new input.
export function publicationIndex(){
  const entries=new Map()
  let failure=0
  return {
    clear(){entries.clear();failure=0},
    failed(){failure++},
    record(unit,path,text){
      const owner=unit.items.find(i=>i.writes.includes(path))
      const inputs=owner.readPaths.filter(p=>!owner.writes.includes(p))
        .map(p=>[p,digest(unit.base.get(p))])
      entries.set(path.toLowerCase(),{hash:digest(text),inputs,failure})
    },
    duplicate(root,paths,cited){
      return paths.some(path=>{
        const entry=entries.get(path.toLowerCase())
        if(!entry||entry.failure!==failure)return false
        const current=content(root,path)
        if(current===undefined||digest(current)!==entry.hash)return false
        return !entry.inputs.some(([key,hash])=>cited.includes(key)&&digest(content(root,key))!==hash)
      })
    }
  }
}

// Match native frontier admission in report order. Keep the entire file scope
// and the evidence bindings of each selected component.
export async function selectWave(t,report,ids,record){
  const byId=new Map(t.reads.map(r=>[r.id,r.path]))
  ensure(new Set(report.map(i=>i.id)).size===report.length,'Duplicate candidate ID')
  const ready=[],scope=[]
  let firstError,duplicates=0
  for(const [index,row] of report.entries()){
    try{
      checkItems([row])
      checkText([row])
      const [item]=bindReport([row],t.reads,ids)
      capture(t.root,[item],t.reads)
      const readPaths=item.evidenceIds.map(id=>byId.get(id))
      if(t.publications?.duplicate(t.root,item.writes,readPaths)){duplicates++;continue}
      if(item.dependsOn?.length)continue
      ready.push({index,item,profile:{...item,dependsOn:[],readPaths:readPaths.map(p=>p.toLowerCase()),
        writes:item.writes.map(p=>p.toLowerCase())}})
    }catch(e){
      if(e.scope)scope.push(...e.scope.map(s=>({...s,index})))
      firstError??=e
    }
  }
  const safe=[]
  for(const row of ready){
    if(safe.every(a=>!conflicts([a.profile,row.profile]).length))safe.push(row)
  }
  const {availableSlots=8}=await t.pool.capacity()
  const width=Math.min(safe.length,t.maxSubtasks??8,availableSlots)
  const stats={ready:ready.length,duplicates,safeWidth:safe.length,availableSlots}
  if(width>=2){
    ensure(t.current(),'Stale evidence')
    const selected=safe.slice(0,width)
    const candidate=await propose({...t,items:selected.map(r=>r.item)})
    record({...stats,selected:candidate.start?selected.map(r=>r.index):[],files:candidate.start?selected.map(r=>r.item.writes.length):[]})
    return candidate
  }
  record({...stats,selected:[]})
  if(safe.length>=2)return {reply:{status:'serial',reason:'two-model-requests-unavailable'}}
  if(firstError){
    if(firstError.scope)firstError.scope=scope
    throw firstError
  }
  return {reply:{status:'serial',reason:ready.length<2?'independent-width-below-two':'candidates-not-independent'}}
}
