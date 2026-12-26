import {join} from 'node:path'
import {randomUUID} from 'node:crypto'
import {createController} from './core/controller.js'
import {fixedVote} from './core/offer-policy.mjs'
import {semanticBranches, contracts} from './core/branches.mjs'
import {fromAcceptedOffer} from './core/offer-binding.mjs'
import {ensure, digest} from './core/execution-unit.mjs'
import {capture, checkOutput, snapshot} from './workspace.js'
import {checkItems,checkPlanScope} from './planning.js'

// Shared by all roots in one desktop host. Claim synchronously at issue, release on drain.
export function capacityPool(limit,maxParallelism=8){
  let active=0,running=0
  const available=()=>active<limit?maxParallelism-running:0
  return {
    capacity:async(width=2)=>({canOverlapTwo:available()>=width,availableSlots:available(),availableWaves:limit-active}),
    acquire(width=2){
      ensure(Number.isSafeInteger(width)&&width>=2&&available()>=width,'Desktop wave capacity exhausted')
      active++;running+=width
      let held=true
      return ()=>{if(held){held=false;active--;running-=width}}
    }
  }
}

export async function propose({root,rootId,task,dir,pool,reads,items}){
  checkItems(items)
  const base=capture(root,items,reads)
  const targets=items.map(({id,writes})=>({id,writes:[...writes].sort()}))
  const checks=new Map()
  const files=()=>snapshot(root,base)
  const makePlan=(offer,controller)=>{
    const slots=new Map(offer.items.map(i=>{
      const local=i.writes.map((path,n)=>{
        const id='format-'+i.id+'-'+n
        checks.set(id,{version:'desktop-format-v1',async run(view){
          try{checkOutput(path,view.get(path));return {passed:true,detail:'Text format checked'}}
          catch(e){return {passed:false,detail:path+': '+e.message.slice(0,320)}}
        }})
        return {id,input:{path}}
      })
      return [i.id,{writes:i.writes,reads:i.readPaths,checks:local,deferred:['parent-integration']}]
    }))
    const plan=fromAcceptedOffer(controller,{slots,facts:[]},{snapshot:files})
    contracts(plan,checks)
    return plan
  }
  const uid=randomUUID()
  const controller=createController({rootId,workspace:root,journalDirectory:join(dir,uid),
    targets,taskContext:task,capacity:()=>pool.capacity(items.length),critic:fixedVote,
    previewOffer(o){
      const offer={...o,status:'accepted'}
      makePlan(offer,{offer:()=>offer,inspectClaim:()=>null})
    }})
  // Bind only the selected set's receipts (up to 8 x 8), in observation order.
  const cited=new Set(items.flatMap(i=>i.evidenceIds))
  for(const read of reads)if(cited.has(read.id))controller.observeRead(read)
  const window=controller.takeWindow()
  ensure(window,'No live evidence')
  const offer=await controller.report({generation:window.generation,items})
  if(offer.status!=='offered')return {reply:offer}
  const profiles=new Map(items.map(i=>[i.id,i]))
  return {reply:{status:'offered',offerId:offer.offerId,revision:offer.revision,width:offer.items.length,
    items:offer.items.map(({id,goal,writes,readPaths,acceptance,remainingWork,sharedLogic,integrationRisk})=>{
      const {difficulty,length}=profiles.get(id)
      return {id,goal,writes,readPaths,acceptance,difficulty,length,remainingWork,sharedLogic,integrationRisk}
    }),
    next:'Evaluate this wave with sp_decide_offer. The lead retains remaining work and integration.'},
    validate:files,
    start({decision,route,stream,timeoutMs}){
      ensure(route?.model&&route?.provider,'Missing current DSH provider and model')
      ensure(decision.offerId===offer.offerId,'Wrong Offer identity')
      const plan=decision.plan?.map(i=>{
        const item=offer.items.find(row=>row.id===i.itemId)
        ensure(item,'Unknown item')
        ensure(!i.writes||JSON.stringify(i.writes)===JSON.stringify(item.writes),'Plan changed write scope')
        ensure(typeof i.task==='string'&&i.task.length<=512,'Item task must fit 512 characters')
        try{checkPlanScope(i.task,item,offer.items,base)}
        catch(error){
          if(error.message==='Item asks for writes outside its owned output')
            throw Object.assign(error,{code:'PLAN_SCOPE',itemId:item.id,owned:item.writes})
          throw error
        }
        return {...i,writes:item.writes}
      })
      files()
      const release=pool.acquire(offer.items.length)
      const life=new AbortController()
      let engine,timer
      try {
        const accepted=controller.decide({...decision,offerRevision:offer.revision,plan})
        ensure(accepted.status==='accepted',accepted.reason||'Offer was not accepted')
        const bound=makePlan(accepted,controller)
        timer=setTimeout(()=>life.abort(new Error('SemPU execution timed out')),timeoutMs)
        const signal=life.signal
        engine=semanticBranches({database:join(dir,uid,'units.sqlite'),task:uid,root:rootId,
          // The original EU contracts require an off marker. The host stream wrapper
          // maps it to the actual parent selection and projects only its text blocks.
          route:{model:route.model,provider:route.provider,reasoningEffort:'off'},
          signal,llm:{stream},localChecks:checks,maxLocalRepairs:1,
          verify:async()=>({passed:false,detail:'Root integration belongs to the parent agent',checked:[]})})
        const fork=engine.fork(bound,files)
        const {wave,branches}=fork
        for(const unit of branches){
          const key={offerId:offer.offerId,itemId:unit.item}
          controller.claim(key)
          controller.bind({...key,childId:unit.id})
        }
        const applied=new Map()
        const result=(async()=>{
          try {
            const delivery=await engine.join(wave,files)
            signal.throwIfAborted()
            ensure(delivery.status==='joined',delivery.outcomes?.find(v=>v.reason)?.reason||delivery.status)
            for(const unit of branches){
              const proof=delivery.summaries.find(s=>s.item===unit.item)
              controller.deliver({offerId:offer.offerId,itemId:unit.item,childId:unit.id,result:digest(proof)})
            }
            return delivery
          }catch(e){return {status:'failed',reason:e.message}}
          finally{clearTimeout(timer);try{await engine.dispose()}finally{release()}}
        })()
        return {wave,base,applied,result,items:offer.items,abort:()=>life.abort(),branches,
          validate:()=>snapshot(root,base,applied)}
      }catch(e){
        clearTimeout(timer)
        life.abort()
        if(engine)void engine.dispose().finally(release)
        else release()
        throw e
      }
    }}
}
