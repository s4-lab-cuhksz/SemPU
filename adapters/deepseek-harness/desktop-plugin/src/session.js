import {frontEnd} from './frontend.js'
import {homedir} from 'node:os'
import {join,resolve,relative} from 'node:path'
import {mkdirSync,realpathSync,mkdtempSync} from 'node:fs'
import {randomUUID,createHash} from 'node:crypto'
import {inside,observeNativeRead} from './core/host-evidence.js'
import {readToolReceipt} from './core/read-tool-receipt.mjs'
import {ensure,digest} from './core/execution-unit.mjs'
import {content,observed,checked} from './workspace.js'
import {propose} from './wave.js'
import {publicationIndex} from './selection.js'
import {discoveryState} from './evidence.js'
import {offerText,planRequest} from './planning.js'
import {verificationMemo} from './core/verification-memo.mjs'
import {controlRecovery} from './core/control-recovery.mjs'

function sessionDir(root,id){
  const home=process.env.DSH_HOME||join(homedir(),'.dsh')
  const parent=join(home,'sempu','sessions',digest([root,id]))
  ensure(!inside(root,parent),'Choose a project folder distinct from DSH_HOME')
  mkdirSync(parent,{recursive:true,mode:0o700})
  ensure(!inside(root,realpathSync(parent)),'Workspace overlaps private journal')
  return mkdtempSync(join(parent,'run-'))
}
function shortError(e){return String(e?.message||e).slice(0,400)}
const hint='Continue with native tools. Never claim checks passed without running them.'
const integrate='Root integration checkpoint. Files are already in the workspace. Do not copy or regenerate them. Finish remaining integration, run the public checks, inspect any failure, then repair only affected lines and retest. Format checks leave behavior unverified.'
const sha256=text=>createHash('sha256').update(text).digest('hex')
export function createSession(agent,options){
  const {ctx,pool,timeoutMs,ToolExecutionPipeline,createUserMessage,controlMode,requirePlan=false}=options
  const independent=controlMode==='independent',front=frontEnd(options)
  const publications=publicationIndex()
  const delivered=new Map()
  let failedCheck
  const {maxSubtasks=8,maxExpansions=2}=options
  let expansions=0
  let armed,revision=0,facts=[],lastFailure=''
  function fact(row){facts=[...facts.slice(-47),row];revision++}
  function resetFront(){
    expansions=0
    front.reset()
    publications.clear()
    delivered.clear()
    failedCheck=undefined
    revision++
    armed=undefined
    facts=[]
    lastFailure=''
  }
  let root,dir,route,task='',offer,unit,delivery,turn,issued=false,busy=false,token,closed=false
  let notice='',last='',attempts=0,reads=[],edge='',notes='',freshTask=false
  const calls=new Map()
  let recent,pendingCheck,receipt,recovery
  const verify=verificationMemo(()=>[recent?.wave,receipt?.callId])
  const cwd=()=>realpathSync(ctx.workingDirectory.get(agent.session))
  const active=()=>!!(offer||unit)
  const abort=()=>{
    unit?.abort()
    unit=delivery=offer=undefined
    last=edge
  }
  const clear=()=>{
    abort()
    resetFront()
    calls.clear()
    reads=[]
    dir=root=recent=pendingCheck=receipt=recovery=undefined
    last=notice=edge=notes=''
    attempts=0
  }
  const sync=()=>{
    const next=cwd()
    if(root!==next){clear();root=next}
    ensure(!closed,'Session closed')
    return root
  }
  const evidence=()=>reads.map(({path,id})=>({path,id}))
  const eligible=()=>!active()&&(!independent||expansions<maxExpansions)&&reads.length>0&&Boolean(edge)&&edge!==last&&attempts<2
  const visible=name=>{
    switch(name){
      case 'sp_report_frontier':return !independent&&eligible()
      // DSH resolves the step's tool set before pre-step. Execution still requires a live matching Offer.
      case 'sp_decide_offer':return !!offer||(independent&&eligible())
      case 'sp_join':return !!unit
      case 'sp_verify_public':case 'sp_verify_root':return Boolean(recent)
      case 'sp_cancel':return requirePlan?!!unit:active()
      case 'sp_apply_patch':return !independent&&!!delivery
      case 'sp_read_tool_receipt':return reads.length>0
      default:return true
    }
  }
  function event(e){
    if(closed)return
    if(['tool/call','tool/result','user/message','model/selected','request/header'].includes(e.type))revision++
    if(e.type==='user/message'){
      // DSH also emits time-context, runtime-context and skill-catalog as user/message.
      // Only operator intent can replace the task at the head of the H3A snapshot.
      const msg=e.data?.message??e.data
      if(msg.source?.kind==='user'&&msg.source.form!=='notice'){
        task=(msg.content??[]).filter(x=>x.type==='text').map(x=>x.text).join('\n').slice(0,4096)
        freshTask=true
      }
    }
    if(!['tool/call','tool/result','step/end'].includes(e.type))return
    try{
      sync()
      if(e.type==='tool/result'&&pendingCheck?.callId&&pendingCheck.callId===e.data?.message?.toolCallId){
        if(!e.data.message.isError&&e.sourceEventSeqs?.length===1)receipt=pendingCheck
        pendingCheck=undefined
      }
      if(e.type==='tool/call'&&['write','edit','bash','pwsh'].includes(e.data?.name))receipt=undefined
      observeNativeRead({calls,controller:{
        observeRead(){
          const row=observed(root,e)
          if(!row||reads.some(r=>r.path===row.path&&r.hash===row.hash))return
          row.id='ev-'+row.seq+'-'+row.hash.slice(0,12)
          // One current receipt per path. H3 limits the outbound projection,
          // never the source ledger, even for a batched native read step.
          reads=reads.filter(r=>r.path!==row.path).concat(row)
          edge=row.id
          attempts=0
        },
        observeFact(f){
          if(!f.path)return
          fact({seq:f.seq,kind:f.kind,path:f.path.replaceAll('\\','/')})
          reads=reads.filter(r=>r.path!==f.path.replaceAll('\\','/'))
        }
      }},e,root)
    }catch(e){notes=shortError(e)}
  }
  function preStep(context,decision){
    if(closed||decision.kind!=='enter')return decision
    try {sync()}catch(e){notes=shortError(e);return decision}
    route=context.modelSelection
    if(turn!==context.turn){
      if(turn!==undefined&&!active()){
        // DSH can deliver the new operator message before its first pre-step.
        resetFront()
        if(!freshTask)task=''
        reads=[]
        last=notice=edge=''
        attempts=0
      }
      turn=context.turn
      issued=false
    }
    freshTask=false
    // Give a missed or malformed plan one retry on the same Offer.
    if(requirePlan&&offer&&++offer.retries>1){
      notes='Mandatory plan not supplied after retry. No items started.'
      abort()
    }
    armed=independent&&eligible()?{turn,step:context.step,root,edge,signal:context.signal}:undefined
    const key=offer?.reply.offerId||unit?.wave||edge
    if(!key||notice===key||!context.modelSelection?.model||!context.modelSelection?.provider)return decision
    let text
    if(offer)text=offerText(offer.reply,requirePlan)
    else if(unit)text='SemPU wave '+unit.wave+' is running. Finish independent parent work then call sp_join before finalizing.'
    else if(visible('sp_report_frontier'))text='SemPU: assess the remaining task using these current read receipts '+JSON.stringify(evidence())+
      '. If two independent implementation items are ready, use sp_report_frontier now. Give each item exactly one relative output path. Cite existing outputs as inputs before changing them. If work is serial continue normally. Do not invent parallel work.'
    if(!text)return decision
    notice=key
    const message=createUserMessage({source:{kind:'sempu-desktop',form:'notice',summary:'SemPU workspace control'},content:[{type:'text',text}]})
    return {...decision,messages:[...decision.messages,message]}
  }
  function intercept(request,next){
    if(requirePlan&&offer)return ctx.llm.stream(planRequest(request))
    const window=armed
    if(!window||!task.trim()||window.signal!==request.signal||!eligible()||window.root!==root||window.edge!==edge||
      window.turn!==turn||closed||busy||request.model!==route?.model||request.provider!==route?.provider||
      !request.tools?.some(t=>t.name==='sp_decide_offer'))return next()
    armed=undefined
    last=edge
    const version=revision,workspace=root
    const live=row=>{try{return content(workspace,row.path)===row.text}catch{return false}}
    reads=reads.filter(live)
    if(!reads.length||(edge.startsWith('ev-')&&!reads.some(r=>r.id===edge)))return next()
    const bound=reads.slice()
    const current=()=>{
      try{return !closed&&!active()&&!busy&&version===revision&&window.turn===turn&&window.edge===edge&&
        workspace===cwd()&&bound.every(live)}catch{return false}
    }
    try{dir??=sessionDir(workspace,agent.id)}catch(e){notes=shortError(e);return next()}
    return front.route({dir,root:workspace,rootId:agent.id,task,pool,reads:bound,current,publications,maxSubtasks,remainingExpansions:maxExpansions-expansions,
      state:discoveryState(task,bound,facts),
      setOffer(candidate){ensure(current(),'Stale Offer');offer=candidate;offer.retries=0},
      async authorized(names,signal){
        if(!current())return false
        let set
        try{
          set=await agent.ctx.tools.resolve({agent,modelSelection:route,signal})
          const allowed=set.view(agent)
          return names.every(n=>allowed.has(n))
        }catch{return false}finally{set?.dispose()}
      }
    },request,next)
  }
  async function publish(path,exec){
    const u=unit
    const selected=delivery.artifacts.find(a=>a.path===path)
    ensure(selected,'Unknown artifact')
    ensure(exec.toolSet?.view(agent).has('write'),'The current DSH preset does not allow write')
    ensure(!u.applied.has(path),'Already published')
    const file=checked(root,path)
    const pipeline=new ToolExecutionPipeline(agent.ctx)
    token=exec.token
    try {
      u.validate()
      const prepared=await pipeline.prepare({parent:token,agent,signal:exec.signal,toolSet:exec.toolSet,
        callId:'sempu-'+randomUUID(),name:'write',arguments:{file_path:file,content:selected.text}})
      let outcome=prepared
      if(prepared.kind==='dispatch'){
        exec.signal.throwIfAborted()
        ensure(unit===u&&cwd()===root&&!closed,'Session or workspace changed')
        u.validate()
        outcome=await pipeline.dispatch(prepared.exec)
      }
      const result=await pipeline.complete(prepared.exec,outcome)
      ensure(!result.isError,'DSH write failed or permission denied. No automatic retry.')
      ensure(unit===u&&content(root,path)===selected.text,'Write could not be confirmed. Check the workspace.')
      u.applied.set(path,selected.text)
      publications.record(u,path,selected.text)
      fact({kind:'published',path})
      reads=reads.filter(r=>r.path!==path)
    }finally{token=undefined}
    const remaining=delivery.artifacts.map(a=>a.path).filter(p=>!u.applied.has(p))
    u.validate()
    if(!remaining.length){
      recent=u
      pendingCheck=receipt=unit=delivery=undefined
      last=edge
      // A joined wave becomes new, actionable evidence only after all files were published.
      if(independent)edge='join-'+u.wave
    }
    return {status:'published',wave:u.wave,path,remaining,rootValidation:'pending',
      next:remaining.length?'Publish the next approved path individually or cancel.':'Run the project’s normal integration tests with native tools and inspect results.'}
  }
  async function call(name,args,exec){
    sync()
    if(name==='sp_status')return {status:closed?'closed':delivery?'joined':unit?'running':offer?'offered':'idle',
      predictor:'disabled',requirePlan,expansions,maxSubtasks,maxExpansions,control:independent?front.status():{mode:'manual'},evidence:evidence(),offerId:offer?.reply.offerId,wave:unit?.wave,
      published:unit?[...unit.applied.keys()]:[],model:route?.model,detail:notes,
      latestDelivery:recent?.wave,latestCommand:receipt?.callId,
      next:offer?'Call sp_decide_offer.':unit?'Call sp_join for the current wave.':
        independent?'Use native read on the project specification. Discovery runs separately after new evidence.':
        visible('sp_report_frontier')?'Report two independent items if ready.':'Use native read on a small project file to discover independent work.'}
    ensure(visible(name),'SemPU call out of phase. Check sp_status.')
    if(name==='sp_read_tool_receipt')return readToolReceipt(agent.session,args.callId,args.offset)
    if(name==='sp_verify_root'||name==='sp_verify_public'){
      const u=recent
      ensure(args.wave===u.wave,'Wrong published wave')
      u.validate()
      const check=receipt
      const integrity={wave:u.wave,filesMatch:true,files:[...u.applied.keys()]}
      if(!check)return {...integrity,commandStatus:'pending',next:'Run the public tests through the native shell.'}
      const result=await verify('native-receipt',exec.signal,async()=>{
        u.validate()
        ensure(receipt===check,'Test receipt has changed')
        return {...integrity,...check,checkId:check.callId,commandStatus:check.exitCode===0?'exited-zero':'failed',
          passed:check.exitCode===0,next:'Inspect the command and its output for actual test coverage.'}
      })
      const {passed,...evidence}=result
      return {...evidence,commandSucceeded:passed,scope:'file-integrity-and-native-command-only'}
    }
    if(name==='sp_cancel'&&!token){
      const published=unit?[...unit.applied.keys()]:[]
      abort()
      return {status:'cancelled',published,next:hint}
    }
    ensure(!busy,'SemPU operation in progress')
    busy=true
    try{
      if(name==='sp_report_frontier'){
        attempts++
        if(args.items.length!==2){last=edge;return {status:'serial',reason:'Need two ready items',next:hint}}
        const before=edge
        dir??=sessionDir(root,agent.id)
        recovery??=controlRecovery(dir)
        const candidate=await propose({root,rootId:agent.id,dir,task,pool,reads,items:args.items})
        exec.signal.throwIfAborted()
        ensure(!closed&&cwd()===root&&before===edge,'Evidence changed')
        if(candidate.start)offer=candidate
        else if(!candidate.reply.remainingCorrections)last=edge
        return candidate.reply
      }
      if(name==='sp_decide_offer'){
        if(requirePlan&&offer){
          if(offer.reply.offerId!==args.offerId||Object.keys(args).some(k=>!['offerId','plan'].includes(k))||
             !Array.isArray(args.plan)||args.plan.length!==offer.reply.width)
            return {status:'blocked',reason:'Supply the live offerId and exactly '+offer.reply.width+' item plans.',next:'Call sp_decide_offer with the pending Offer.'}
          args={offerId:args.offerId,plan:args.plan,accept:true,reason:'Runtime policy requires planning for every admitted frontier.'}
        }
        ensure(offer&&offer.reply.offerId===args.offerId,'No matching live Offer')
        ensure(typeof args.accept==='boolean'&&typeof args.reason==='string'&&args.reason.trim()&&args.reason.length<=500,'Expected a decision and a concise reason')
        if(!args.accept){abort();return {status:'declined',next:hint}}
        const current=offer
        // No claim or capacity reservation before a valid plan. Keep exactly
        // one repair opportunity on this Offer, with its original snapshot.
        if(requirePlan){
          current.validate()
          const lengths=args.plan.flatMap((entry,index)=>typeof entry?.task==='string'&&entry.task.length>512
            ?[{index,actual:entry.task.length,limit:512}]:[])
          if(lengths.length){
            ensure(!current.retries&&!current.lengthRetry&&!current.scopeRetry,'Plan length retry exhausted')
            current.lengthRetry=true
            return {status:'blocked',reason:'Plan too long',offerId:current.reply.offerId,lengths,
              next:'Retry sp_decide_offer once on this same offerId with all item plans. One short sentence per task, maximum 512 UTF-16 units. No files started.'}
          }
        }
        last=edge
        const selected=route
        unit=current.start({decision:args,route:selected,timeoutMs,stream:async function*({reasoningEffort,...options}){
          // Keep the desktop-selected effort where supported. Never inject "off" on providers without an effort setting.
          if(selected.reasoningEffort!==undefined)options.reasoningEffort=selected.reasoningEffort
          for await(const chunk of ctx.llm.stream(options)){
            if(chunk.blockType==='reasoning'||chunk.type==='reasoning-delta'||chunk.block?.type==='reasoning')continue
            yield chunk
          }
        }})
        offer=undefined
        issued=true
        if(independent)expansions++
        return {status:'started',wave:unit.wave,branches:unit.branches,next:independent?'Call sp_join alone to publish through native writes.':'Call sp_join to inspect results before publication.'}
      }
      ensure(args.wave===unit?.wave,'Stale wave')
      if(name==='sp_join'){
        const u=unit
        const stop=()=>u.abort()
        exec.signal.addEventListener('abort',stop,{once:true})
        try{
          const result=await u.result
          ensure(u===unit&&cwd()===root&&!closed,'Wave cancelled')
          if(result.status!=='joined'){abort();return {...result,next:hint}}
          u.validate()
          delivery=result
          fact({kind:'joined',paths:result.artifacts.map(a=>a.path)})
          if(independent){
            // Keep file bodies in the EU journal. Use the very same DSH
            // permission pipeline as manual publication, never raw fs writes.
            const files=[]
            for(const {path,text} of result.artifacts){
              exec.signal.throwIfAborted()
              await publish(path,exec)
              const hash=sha256(text)
              delivered.set(path.toLowerCase(),{path,hash})
              failedCheck=undefined
              files.push({path,sha256:hash})
            }
            ensure(files.length&&!unit,'Incomplete publication')
            return {status:'joined',wave:u.wave,published:files,checked:'format-and-file-integrity',
              rootValidation:'pending',next:integrate}
          }
          return {...result,next:'Review changes and use sp_apply_patch once per file. Format checks only. Run integration tests after publishing.'}
        }finally{exec.signal.removeEventListener('abort',stop)}
      }
      if(name==='sp_apply_patch')return await publish(args.path,exec)
      throw Error('Unsupported SemPU action')
    }catch(e){
      notes=shortError(e)
      if(name==='sp_decide_offer'&&requirePlan&&offer&&e.code==='PLAN_SCOPE'&&
         !offer.retries&&!offer.lengthRetry&&!offer.scopeRetry){
        offer.scopeRetry=true
        return {status:'blocked',reason:notes,offerId:offer.reply.offerId,itemId:e.itemId,owned:e.owned,
          next:'Retry once on this same offerId with every item. For the flagged item, describe the behavior of the owned sources only. Omit other filenames. No items started.'}
      }
      const published=unit?[...unit.applied.keys()]:[]
      if(name==='sp_report_frontier'&&recovery){
        const advice=recovery.failed(name,{turn,edge},exec.callId)
        if(advice.disposition==='continue-native')last=edge
        return {status:'blocked',reason:notes,...advice}
      }
      if(name==='sp_join'||name==='sp_apply_patch'||name==='sp_decide_offer')abort()
      return {status:'blocked',reason:notes,published,...(name==='sp_join'?{wave:args.wave}:{}),next:hint}
    }finally{busy=false}
  }
  return {call,event,preStep,visible,active,intercept,independent,requirePlan,offered:()=>!!offer,ownWrite:exec=>token&&exec.parent===token,
    repairGuard(exec){
      const path=exec.arguments?.file_path
      if(!root||!delivered.size||typeof path!=='string'||cwd()!==root)return
      const entry=delivered.get(relative(root,resolve(root,path)).replaceAll('\\','/').toLowerCase())
      if(!entry)return
      const current=content(root,entry.path)
      if(current===undefined)return // A missing file is itself evidence.
      if(exec.name==='write'&&exec.arguments.content===current)return 'File already present. Run integration checks.'
      const inspected=reads.some(r=>r.path===entry.path&&r.text===current)
      if(exec.name==='edit'&&(failedCheck||inspected))return
      if(exec.name==='write'&&failedCheck&&inspected)return
      return 'Already delivered. Run integration checks first. For a specific mismatch read the affected file and use a targeted edit, then recheck. Full replacement requires a failed check and a current read.'
    },
    checked(exec,value){
      if(!Number.isInteger(value?.exitCode)||!exec.callId)return
      if(delivered.size)failedCheck=value.exitCode!==0?exec.callId:undefined
      fact({kind:'command',tool:exec.name,exitCode:value.exitCode})
      if(independent&&!active()&&value.exitCode!==0){
        const key=digest([exec.name,exec.arguments?.command,value.exitCode,reads.map(r=>r.id),recent?.wave])
        if(key!==lastFailure){lastFailure=key;edge='failure-'+exec.callId;publications.failed()}
      }else if(value.exitCode===0)lastFailure=''
      if(!recent)return
      pendingCheck={callId:exec.callId,tool:exec.name,exitCode:value.exitCode,
        commandDigest:digest(exec.arguments?.command??'')}
    },
    conflict:path=>typeof path==='string'&&unit?.base.has(relative(root,resolve(root,path)).replaceAll('\\','/')),
    stop(signal){
      if(signal.aborted){abort();return}
      if(requirePlan&&offer&&offer.retries===0){
        agent.steer(createUserMessage({source:{kind:'sempu-desktop',form:'notice',summary:'Plan required'},
          content:[{type:'text',text:'The pending SemPU Offer still requires your plan.'}]}))
        return
      }
      if(issued&&unit){
        issued=false
        agent.steer(createUserMessage({source:{kind:'sempu-desktop',form:'notice',summary:'Pending SemPU delivery'},
          content:[{type:'text',text:'SemPU '+unit.wave+' still has pending work. Join, publish or cancel it. Check sp_status first.'}]}))
      }else if(active())abort()
    },
    dispose(){closed=true;clear()}}
}
