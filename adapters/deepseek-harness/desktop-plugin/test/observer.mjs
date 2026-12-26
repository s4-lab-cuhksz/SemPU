import fs from 'node:fs'
import {createRequire} from 'node:module'
import {pathToFileURL} from 'node:url'
const host=spec=>import(pathToFileURL(createRequire(process.argv[1]).resolve(spec)).href)
const {LlmAdapter}=await host('@deepseek-ai/dsh-llm')
const {createUserMessage}=await host('@deepseek-ai/dsh-llm/message')
import {join} from 'node:path'
import {randomUUID} from 'node:crypto'
import assert from 'node:assert/strict'
export const name='desktop-observer'
export const inject=['agents','tools','agentLoop','workingDirectory','llm']
const log=process.env.SP_REPORT,cwd=process.env.SP_CWD
const summary={tests:[]}
const model='desktop-alias',provider='offline-test'
const select={provider,model}
const wait=ms=>new Promise(r=>setTimeout(r,ms))
function check(name,ok=true){assert.ok(ok,name);summary.tests.push(name)}
async function run(ctx){
 if(process.env.SP_CHECK==='inspect'){
   if(!fs.existsSync(log+'.installing')){
   const inspected=await ctx.get('pluginManager').inspect(process.env.SP_SOURCE)
   check('manager accepts local bundle',inspected.status==='accepted'&&inspected.name==='dsh-plugin-sempu'&&inspected.bundle)
   fs.writeFileSync(log+'.installing','1')
   const report=await ctx.get('pluginManager').installBundle(process.env.SP_SOURCE,{enabled:true})
   fs.writeFileSync(log+'.installed',JSON.stringify({applied:report.application,exit:report.packageResult?.exitCode}))
   if(report.application!=='applied')throw Error(JSON.stringify(report).slice(0,540))
   return 'reloaded'
   }
   for(let i=0;i<50&&!fs.existsSync(log+'.installed');i++)await wait(100)
   const result=JSON.parse(fs.readFileSync(log+'.installed'))
   check('manager accepted and installed package',result.exit===0&&result.applied==='applied')
   const a=await ctx.agentLoop.create(randomUUID(),select,{cwd,agentPreset:'standard'})
   await ctx.get('agentPresets').select(a,'standard')
   check('hot reload exposes SemPU in new session',[...a.ctx.tools.view(a).knownNames].includes('sp_status'))
   return
 }
 check('agentTeams absent',!ctx.get('agentTeams'))
 let inFlight=0,peak=0
 const seen=[]
 let parent,stepNo=0
 const names=['read','sp_report_frontier','sp_decide_offer','sp_join','sp_apply_patch','sp_apply_patch','finish']
 const trace=summary.parent=[]
 class Fixture extends LlmAdapter {
 async *stream(opts){
   if(opts.purpose||opts.messages?.some(m=>m.source?.kind==='dsh-session-title-llm')){
     yield {type:'block-end',index:0,block:{type:'text',text:'SemPU test'}}
     yield {type:'finish',reason:{kind:'stop'}}
     return
   }
   if(opts.sessionId===parent?.id && parent){
     const step=stepNo++,name=names[step]
     const log=JSON.stringify(opts.messages)
     const evidence=log.match(/ev-\d+-[a-f0-9]{12}/)?.[0]
     const offerId=log.match(/sp-[a-f0-9]{24}/)?.[0]
     const wave=parent.session.snapshotEvents().filter(e=>e.type==='tool/result').map(e=>{
       try{return JSON.parse(e.data.message.content[0].text).wave}catch{return null}
     }).find(Boolean)
     const ids=['alpha','beta']
     const args=[{file_path:join(cwd,'interface.txt')},
       {items:ids.map(id=>({id,goal:'Write '+id,acceptance:'Check '+id,evidenceIds:[evidence],writes:['auto-'+id+'.js']}))},
       {offerId,accept:true,reason:'Separate outputs',plan:ids.map(itemId=>({itemId,task:'Build '+itemId,inputs:{}}))},
       {wave},{wave,path:'auto-alpha.js'},{wave,path:'auto-beta.js'}][step]
     const visible=opts.tools?.map(t=>t.name)||[]
     if(name!=='finish')trace.push({name,visible:visible.includes(name)})
     if(step===1)summary.frontierNotice=Boolean(evidence)
     if(args&&visible.includes(name)){
       const block={type:'tool-call',name,id:randomUUID(),arguments:JSON.stringify(args)}
       yield {type:'block-start',blockType:'tool-call',index:0}
       yield {type:'tool-call-delta',index:0,id:block.id,name,argumentsDelta:block.arguments}
       yield {type:'block-end',index:0,block}
     }else{
       yield {type:'block-start',index:0,blockType:'text'}
       yield {type:'text-delta',index:0,text:'Done'}
       yield {type:'block-end',index:0,block:{type:'text',text:'Done'}}
     }
     yield {type:'usage',usage:{inputTokens:1,outputTokens:1}}
     yield {type:'finish',reason:{kind:'stop'}}
     return
   }
   assert.equal(opts.model,model)
   assert.equal(opts.provider,provider)
   const task=JSON.parse(opts.messages[0].content[0].text)
   const id=task.id
   assert.equal(task.inputs[0].path,'interface.txt')
   seen.push(id)
   peak=Math.max(peak,++inFlight)
   await wait(task.writes[0].startsWith('cancel-')?450:80)
   inFlight--
   const text=JSON.stringify({summary:'Deliver '+id,files:[{path:task.writes[0],text:'// '+id}],issues:[]})
   yield {type:'block-start',blockType:'text'}
   yield {type:'text-delta',text}
   yield {type:'block-end',block:{type:'text',text}}
   yield {type:'usage',usage:{inputTokens:1,outputTokens:1}}
   yield {type:'finish',reason:{kind:'stop'}}
 }
 }
 ctx.llm.registerAdapter([provider],new Fixture())
 async function session(){
   const a=await ctx.agentLoop.create(randomUUID(),select,{cwd,agentPreset:'standard'})
   await ctx.get('agentPresets').select(a,'standard')
   const signal=AbortSignal.timeout(17500)
   let step=0
   return {a,async call(name,args={}){
     step++
     const set=await a.ctx.tools.resolve({agent:a,signal,modelSelection:select})
     try{
       const decision=await a.dispatch.waterfall('agent/pre-step',{messages:[],turn:1,step,signal,modelSelection:select},async()=>({kind:'enter',messages:[]}))
       const id=randomUUID()
       assert.ok(set.view(a).has(name),name+' missing, visible: '+[...set.view(a).keys()].filter(k=>k.startsWith('sp_')))
       await a.ctx.tools.execute({agent:a,signal,toolSet:set,log:{turn:1,step},calls:[{type:'tool-call',name,id,arguments:JSON.stringify(args)}]})
       const msg=a.session.snapshotEvents().find(e=>e.type==='tool/result'&&e.data?.message?.toolCallId===id)?.data.message
       assert.ok(msg&&!msg.isError,name+': '+msg?.content[0].text)
       if(name==='read'||name==='pwsh')return
       const answer=JSON.parse(msg.content[0].text)
       if(name==='sp_report_frontier')assert.equal(decision.kind,'enter')
       return answer
     }finally{set.dispose()}
   }}
 }
 parent=(await session()).a
 parent.followup(createUserMessage({source:{kind:'user',form:'message'},content:[{type:'text',text:'Read interface.txt and write two independent modules.'}]}))
 for(let i=0;i<100&&!parent.session.snapshotEvents().some(e=>e.type==='turn/end');i++)await wait(70)
 const events=parent.session.snapshotEvents()
 const outputs=events.filter(e=>e.type==='tool/result').map(e=>e.data.message.content[0].text.slice(0,155))
 if(!fs.existsSync(join(cwd,'auto-beta.js'))){
    summary.diagnostics={outputs,seq:events.map(e=>e.type),meta:events.filter(e=>e.type==='tool/result').map(e=>[e.sourceEventSeqs,e.data.meta,e.data.message.source]),last:JSON.stringify(events.at(-1)).slice(0,550)}
    throw Error('Parent turn did not finish both outputs')
 }
 check('full standard agent turn',summary.frontierNotice&&events.find(e=>e.type==='turn/end')&&outputs.length===6)
 const first=await session(),second=await session()
 const read=s=>s.call('read',{file_path:join(cwd,'interface.txt')})
 await read(first)
 const status=await first.call('sp_status')
 if(!status.evidence.length)summary.diagnostic={status,meta:first.a.session.snapshotEvents().find(e=>e.type==='tool/result')?.data.meta}
 check('native read evidence',status.evidence.length===1)
 check('two independent sessions',(await second.call('sp_status')).evidence.length===0)
 async function issue(s,prefix){
   const row=await s.call('sp_status')
   const evidenceIds=[row.evidence[0].id]
   const items=['alpha','beta'].map(id=>({id,goal:'Write module '+id,acceptance:'Verify '+id,evidenceIds,writes:[prefix+id+'.js']}))
   const offer=await s.call('sp_report_frontier',{items})
   assert.equal(offer.status,'offered',JSON.stringify(offer))
   const plan=items.map(({id})=>({itemId:id,task:'Implement '+id,inputs:{file:'interface.txt'}}))
   const action=await s.call('sp_decide_offer',{offerId:offer.offerId,accept:true,reason:'Independent outputs',plan})
   assert.equal(action.status,'started',JSON.stringify(action))
   return action.wave
 }
 const wave=await issue(first,'')
 const joined=await first.call('sp_join',{wave})
 assert.equal(joined.status,'joined',JSON.stringify(joined))
 check('two concurrent units on selected route',peak===2&&seen.length===4)
 check('Join leaves workspace untouched',!fs.existsSync(join(cwd,'alpha.js')))
 for(const f of joined.artifacts){
   const res=await first.call('sp_apply_patch',{wave,path:f.path})
   assert.equal(res.status,'published',JSON.stringify(res))
   assert.equal(fs.readFileSync(join(cwd,f.path),'utf8'),f.text)
 }
 check('two native writes confirmed')
 const before=await first.call('sp_verify_root',{wave})
 check('no implicit public pass',before.filesMatch&&before.commandStatus==='pending')
 await first.call('pwsh',{command:"if ((Get-Content -Raw -LiteralPath './alpha.js') -ne '// alpha' -or (Get-Content -Raw -LiteralPath './beta.js') -ne '// beta') {exit 1} else {Write-Output 'outputs match'}",description:'Verify both SemPU test artifacts',timeoutMs:7000})
 const verified=await first.call('sp_verify_public',{wave})
 assert.equal(verified.exitCode,0,JSON.stringify(verified))
 check('native test exit bound to current files',verified.commandSucceeded)
 check('verification receipt reuse',(await first.call('sp_verify_root',{wave})).reused)
 await read(second)
 const next=await issue(second,'two-')
 const j2=await second.call('sp_join',{wave:next})
 assert.equal(j2.status,'joined',JSON.stringify(j2))
 check('second session on same workspace',wave!==next)
 fs.writeFileSync(join(cwd,'two-alpha.js'),'user edit')
 const stale=await second.call('sp_apply_patch',{wave:next,path:'two-alpha.js'})
 check('stale output preserved',stale.status==='blocked'&&fs.readFileSync(join(cwd,'two-alpha.js'),'utf8')==='user edit')
 const denied=await session()
 await read(denied)
 const deniedWave=await issue(denied,'guard-')
 await denied.call('sp_join',{wave:deniedWave})
 const removeGuard=denied.a.ctx.tools.guard(exec=>exec.name==='write'?'Test denies writes':undefined)
 const blocked=await denied.call('sp_apply_patch',{wave:deniedWave,path:'guard-alpha.js'})
 removeGuard()
 check('native write denial respected',blocked.status==='blocked'&&!fs.existsSync(join(cwd,'guard-alpha.js')))
 const cancel=await session()
 await read(cancel)
 const pending=await issue(cancel,'cancel-')
 const parallel=await session()
 await read(parallel)
 const form=async s=>{
    const e=(await s.call('sp_status')).evidence[0].id
    return ['alpha','beta'].map(id=>({id,goal:'Write '+id,acceptance:'Test '+id,writes:['item-'+id+'.js'],evidenceIds:[e]}))
 }
 const deniedByCapacity=await parallel.call('sp_report_frontier',{items:await form(parallel)})
 check('shared host capacity enforced',deniedByCapacity.status==='serial'&&deniedByCapacity.reason==='two-model-requests-unavailable')
 const cancelled=await cancel.call('sp_cancel')
 await wait(600)
 check('cancel prevents publication',pending&&cancelled.status==='cancelled'&&!fs.existsSync(join(cwd,'cancel-alpha.js')))
 const conflict=await session()
 await read(conflict)
 const items=await form(conflict)
 items[1].writes=items[0].writes
 const negative=await conflict.call('sp_report_frontier',{items})
 check('overlap rejected',negative.status==='serial'&&negative.reason==='candidates-not-independent')
 const invalid=await session()
 await read(invalid)
 const bad=await form(invalid)
 bad[1].writes=['../out.js']
 const retry=await invalid.call('sp_report_frontier',{items:bad})
 const closed=await invalid.call('sp_report_frontier',{items:bad})
 check('unsafe path rejected with bounded recovery',retry.disposition==='retry-control-once'&&closed.disposition==='continue-native')
 check('no value predictor',(await invalid.call('sp_status')).predictor==='disabled')
 const partial=await session()
 fs.writeFileSync(join(cwd,'long.txt'),'First line\nSecond line\n')
 await partial.call('read',{file_path:join(cwd,'long.txt'),limit:1})
 check('partial reads never expand to full file',(await partial.call('sp_status')).evidence.length===0)
 await read(partial)
 const mw=await issue(partial,'part-')
 const pj=await partial.call('sp_join',{wave:mw})
 const [one,two]=pj.artifacts
 const p1=await partial.call('sp_apply_patch',{wave:mw,path:one.path})
 assert.equal(p1.status,'published')
 fs.writeFileSync(join(cwd,two.path),'local change')
 const p2=await partial.call('sp_apply_patch',{wave:mw,path:two.path})
 check('partial publication disclosed on conflict',p2.status==='blocked'&&p2.published.includes(one.path)&&fs.readFileSync(join(cwd,two.path),'utf8')==='local change')
 const modifying=await session()
 await read(modifying)
 await modifying.call('read',{file_path:join(cwd,'auto-alpha.js')})
 const rows=await form(modifying)
 rows[0].writes=['auto-alpha.js']
 const unbound=await modifying.call('sp_report_frontier',{items:rows})
 check('existing targets need explicit read references',unbound.status==='blocked')
 const dependent=await session()
 await read(dependent)
 const depends=await form(dependent)
 depends[1].dependsOn=['alpha']
 const serial=await dependent.call('sp_report_frontier',{items:depends})
 check('declared dependency remains serial',serial.status==='serial'&&serial.reason==='candidates-not-independent')
}
export function apply(ctx){
 const timer=setInterval(async()=>{
   if(!fs.existsSync(log+'.ready'))return
   clearInterval(timer)
   try{if(await run(ctx)==='reloaded')return;summary.success=true}
   catch(e){summary.error=e.stack?.slice(0,860)??String(e)}
   fs.writeFileSync(log,JSON.stringify(summary))
 },80)
 ctx.effect(()=>()=>clearInterval(timer))
}
