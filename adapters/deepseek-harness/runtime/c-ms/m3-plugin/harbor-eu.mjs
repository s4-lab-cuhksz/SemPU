import {readFileSync,realpathSync,lstatSync,existsSync,writeFileSync,renameSync} from 'node:fs'
import {join,resolve} from 'node:path'
import {createHash} from 'node:crypto'
import {branchMaterial,checkPlanPaths} from './branch-material.mjs'
import {contracts,semanticBranches} from './branches.mjs'
import {stamp,digest,ensure} from './execution-unit.mjs'
import {fromAcceptedOffer} from './offer-binding.mjs'
import {sandboxRequest} from './sandbox-client.mjs'
import {commandMatches} from './operations.js'
import {conciseHandoff} from './frontier-admission.mjs'

const sha=s=>createHash('sha256').update(s).digest('hex')
export function harborEU({agent,config,controller,book,merge,directory,modelOptions,checkRoot,baselinePublic=()=>[]}){
  const life=new AbortController()
  const statusFile=join(directory,'semantic-eu-status.json')
  let state=existsSync(statusFile)?JSON.parse(readFileSync(statusFile)): {version:'semantic-eu2',phase:'idle',units:[]}
  function update(data){
    state={...state,...data}
    const tmp=statusFile+'.tmp'
    writeFileSync(tmp,JSON.stringify(state),{mode:0o600});renameSync(tmp,statusFile)
  }
  if(!existsSync(statusFile))update({backend:'semantic-eu'})
  const material=branchMaterial(config,baselinePublic())
  const publicNames=new Set()
  const slots=new Map(),checks=new Map()
  let engine,rootVerdict,draining
  function snapshot(names=publicNames){
    const map=new Map()
    for(const path of names){
      const full=resolve(config.workspaceRoot,path)
      ensure(full.startsWith(config.workspaceRoot+'/'),'Outside public checkout')
      if(!existsSync(full))continue
      const stat=lstatSync(full)
      ensure(realpathSync(full)===full && stat.isFile() && stat.nlink===1 && stat.size<=4194304,'Invalid public input')
      map.set(path,new TextDecoder('utf-8',{fatal:true}).decode(readFileSync(full)))
    }
    return map
  }
  function params(id){return {offerId:book.wave,itemId:id}}
  const selected=()=>state.summaries?.map(s=>s.item)??[]
  const host={snapshot,
    hasReceipt(wave,patch){return state.applied?.wave===wave && state.applied.patch===patch && selected().length>0 &&
      selected().every(id=>merge.importedItems().includes(id))},
    commit(wave,patch,base,files){
      if(stamp(snapshot())!==base || digest(files)!==patch)return false
      for(const id of selected()){
        const receipt=merge.receipt(params(id))
        ensure(receipt && receipt.files.every(f=>files.some(a=>a.path===f.path&&sha(a.text)===f.hash)),'EU patch differs from checked bytes')
      }
      merge.importDelivered({offerId:book.wave,itemIds:selected()})
      update({applied:{wave,patch}});return true
    }}
  function slotChecks(id,slot){
    const name='component/'+id
    checks.set(name,{version:sha(JSON.stringify(slot.argv)),async run(view,_input,signal){
      for(const path of slot.writes){
        ensure(view.has(path),'Missing owned file')
        await sandboxRequest(config.brokerSocket,{branchId:id,op:'write',path,content:view.get(path)},{signal})
      }
      const before=merge.branchDigest(params(id))
      const result=await sandboxRequest(config.brokerSocket,{branchId:id,op:'check'},{signal})
      commandMatches(result,slot.argv)
      ensure(before===merge.branchDigest(params(id)),'Component changed during check')
      if(result.exitCode===0){
        const unit=state.units.find(u=>u.item===id)
        ensure(unit,'Unbound EU')
        merge.seal({...params(id),childId:unit.id,checkedDigest:before})
      }
      return {passed:result.exitCode===0,detail:('exit='+result.exitCode+' '+String(result.stdout??'').slice(-480)+' '+String(result.stderr??'').slice(-480))}
    }})
    return [{id:name,input:{slot:id}}]
  }
  function describe(offer,names){
    const found=new Map()
    for(const item of offer.items){
      const slot=config.slots[item.id]
      ensure(slot,'Unknown registered slot')
      const required=material.forSlot(item.id)
      const reads=item.evidence.map(e=>e.path)
      for(const path of [...reads,...slot.writes,...required.map(x=>x.path)])names.add(path)
      found.set(item.id,{reads,writes:slot.writes,material:required,deferred:['registered-public-root']})
    }
    return found
  }
  function preview(offer,parentPlan=[]){
    const names=new Set(),candidateChecks=new Map()
    const candidateSlots=describe(offer,names)
    for(const [id,slot] of candidateSlots){
      const key='component/'+id
      slot.checks=[{id:key,input:{slot:id}}]
      candidateChecks.set(key,{version:sha(JSON.stringify(config.slots[id].argv)),run(){throw Error('Preview cannot execute')}})
    }
    const candidate={offer:()=>({...offer,status:'accepted'}),inspectClaim:()=>null}
    const plan=fromAcceptedOffer(candidate,{slots:candidateSlots,facts:[]},{snapshot:()=>snapshot(names)})
    contracts(plan,candidateChecks)
    checkPlanPaths(parentPlan,plan)
  }
  function init(offer){
    const route=modelOptions()
    ensure(route?.model==='deepseek-v4-pro' && route.provider,'No verified DeepSeek parent route')
    const scoped=describe(offer,publicNames)
    for(const [id,slot] of scoped){
      slots.set(id,{...slot,checks:slotChecks(id,config.slots[id])})
    }
    const llm={stream(options){
      // Same adapter and host wire controls as the observed root. No native session is created.
      const {reasoningEffort,...rest}=options
      return agent.ctx.llm.stream({...rest,provider:route.provider,model:route.model,
        ...(route.reasoningEffort!==undefined?{reasoningEffort:route.reasoningEffort}:{}),
        ...(route.maxTokens!==undefined?{maxTokens:route.maxTokens}:{})})
    }}
    engine=semanticBranches({database:join(directory,'semantic-eu.sqlite'),root:agent.id,task:config.capacityTrial,
      route:{provider:route.provider,model:route.model,reasoningEffort:'off'},signal:life.signal,llm,localChecks:checks,allowPartial:true,
      admit:async(id,item)=>{
        ensure(book.boundId(item)===id,'Missing bound EU identity')
        await sandboxRequest(config.brokerSocket,{op:'sp-branch-admit',parent:agent.id,child:id},{signal:life.signal})
      },
      verify:async()=>({passed:rootVerdict?.passed===true,detail:String(rootVerdict?.status??'public-check'),checked:['registered-public-root']})})
  }
  function dispatch(offer,exec,parentPlan=[]){
    if(offer?.status!=='accepted')return offer
    if(state.phase!=='idle')return {...offer,dispatch:{status:state.phase,backend:'semantic-eu',branches:state.units}}
    try{
      init(offer)
      const plan=fromAcceptedOffer(controller,{slots,facts:[]},host)
      contracts(plan,checks)
      checkPlanPaths(parentPlan,plan)
      const started=engine.fork(plan,snapshot)
      update({phase:'started',offer:offer.offerId,wave:started.wave,dispatchCallId:exec.callId,units:started.branches})
      for(const unit of started.branches){
        const claim=controller.claim({offerId:offer.offerId,itemId:unit.item})
        book.reserve({origin:'semantic-eu',name:claim.nativeName,callId:exec.callId,item:claim.item,offerId:offer.offerId,context:'semantic-checkpoint'})
        controller.bind({offerId:offer.offerId,itemId:unit.item,childId:unit.id})
        book.bind(claim.nativeName,unit.id)
      }
      return {...offer,dispatch:{status:'started',backend:'semantic-eu',branches:started.branches}}
    }catch(e){
      life.abort();update({phase:'failed',reason:String(e.message).slice(0,400)})
      if(controller.offer()?.status==='accepted')controller.close({offerId:offer.offerId,reason:'Semantic EU admission failed: '+state.reason})
      return {status:'serial',reason:state.reason}
    }
  }
  async function settle(){
    if(state.phase!=='started')return
    if(!engine)throw Error('Unreconciled former EU dispatch; inspect its trace')
    const result=await engine.join(state.wave,snapshot)
    const audit=engine.audit(state.wave)
    if(result.status==='pending-or-interrupted')throw Error('EU calls have not drained')
    const summaries=result.summaries??[]
    const takeover=[]
    for(const unit of state.units){
      const summary=summaries.find(s=>s.item===unit.item)
      if(!summary){
        const outcome=audit.outcomes.find(o=>o.id===unit.id)
        const log=audit.branches.find(b=>b.id===unit.id)?.events??[]
        const check=log.filter(e=>e.kind==='local-check').at(-1)?.data
        takeover.push({item:unit.item,unitId:unit.id,paths:slots.get(unit.item).writes,
          code:outcome?.code??(outcome?.state==='failed'?'EU_FAILED':'EU_STALE_BASE'),
          reason:outcome?.reason??result.status,lastAttempt:outcome?.recordedRequests,
          ...(check?{lastCheck:{id:check.id,passed:check.passed,detail:check.detail}}:{})})
        continue
      }
      const patch=merge.receipt(params(unit.item))
      ensure(patch?.childId===unit.id,'Missing checked receipt for EU')
      controller.deliver({offerId:state.offer,itemId:unit.item,childId:unit.id,
        result:JSON.stringify({patchReceiptId:patch.receiptId})})
    }
    if(takeover.length && controller.offer()?.status==='accepted')controller.close({offerId:state.offer,reason:'Parent takes over unfinished EU items; checked sibling receipts retained.'})
    update({phase:takeover.length?(summaries.length?'partial-joined':'failed'):'joined',
      join:result.status,outcomes:audit.outcomes,summaries,takeover})
    if(takeover.length && summaries.length)apply()
  }
  function apply(){if(['joined','partial-joined'].includes(state.phase)){
      const result=engine.apply(state.wave,host)
      ensure(result.status==='applied','EU import '+result.status)
    }}
  async function serialize(){draining??=settle().finally(()=>{draining=null});return draining}
  function handoff(){
    const offer=controller.offer()
    if(!['joined','partial-joined','failed'].includes(state.phase)||offer?.offerId!==state.offer)return null
    return conciseHandoff(state,offer,merge.importedItems())
  }
  return {preview,preflight:material.preflight,dispatch,settle:serialize,import:apply,
    handoff(offerId){return offerId===state.offer?handoff():null},
    async poll(){if(state.phase==='started' && engine?.ready(state.wave))await serialize();return state.notified?null:handoff()},
    markNotified(){update({notified:true})},
    claims(){return book.all().filter(c=>!state.takeover?.some(t=>t.item===c.item.id))},
    async root(result){if(state.applied && engine && typeof result?.passed==='boolean'){
      rootVerdict=result
      const receipt=await engine.verifyRoot(state.wave,host)
      update({rootCheck:receipt})
      return {...result,semanticEU:receipt}
    }return result},
    terminal(id){return state.outcomes?.find(o=>o.id===id)?.state??'running'},
    abandoned(){return state.phase==='failed'},
    dispose(){life.abort();return engine?.dispose()}}
}
