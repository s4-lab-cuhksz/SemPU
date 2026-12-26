// Exercise the installed host with deterministic model outputs and real workspace operations.
import fs from 'node:fs'
import {createRequire} from 'node:module'
import {pathToFileURL} from 'node:url'
import {join} from 'node:path'
import {randomUUID} from 'node:crypto'
import assert from 'node:assert/strict'
const host=spec=>import(pathToFileURL(createRequire(process.argv[1]).resolve(spec)).href)
const {LlmAdapter}=await host('@deepseek-ai/dsh-llm')
const {createUserMessage}=await host('@deepseek-ai/dsh-llm/message')
export const name='desktop-observer'
export const inject=['agents','tools','agentLoop','workingDirectory','llm']
const log=process.env.SP_REPORT,cwd=process.env.SP_CWD
const reference=new URL('reference.json',import.meta.url)
const required=fs.existsSync(new URL('mandatory.test',import.meta.url))
const checkScopeRepair=fs.existsSync(new URL('scope.test',import.meta.url))
const single=fs.existsSync(new URL('single.test',import.meta.url))
const desk=fs.existsSync(reference)
const answers=desk?JSON.parse(fs.readFileSync(reference,'utf8')):{alpha:'// alpha',beta:'// beta'}
const components=required&&!desk
if(components)answers.gamma='// gamma'
const ids=Object.keys(answers).slice(0,components?3:2),output=id=>id+(desk?'.py':'.js')
const paths=id=>components?[output(id),id+'-helper.js']:[output(id)]
const publish=ids.flatMap(paths)
const inputs=desk?['TASK.md','check.py']:['interface.txt','requirements.txt']
const summary={mode:'isolated desktop host, scripted offline model',task:desk?'DispatchDesk':components?'three components':'two files',tests:[],calls:[]}
const wait=ms=>new Promise(r=>setTimeout(r,ms))
function check(label,test){assert.ok(test,label);summary.tests.push(label)}
function* result(text,name,args){
  const block=name?{type:'tool-call',name,id:randomUUID(),arguments:JSON.stringify(args)}:{type:'text',text}
  yield {type:'block-start',blockType:block.type,index:0}
  if(name)yield {type:'tool-call-delta',index:0,id:block.id,name,argumentsDelta:block.arguments}
  else yield {type:'text-delta',index:0,text}
  yield {type:'block-end',index:0,block}
  yield {type:'usage',usage:{inputTokens:1,outputTokens:1}}
  yield {type:'finish',reason:{kind:name?'tool-calls':'stop'}}
}
async function run(ctx){
  let parent,inControl=false,overlaps=0,peak=0,active=0,base,serial=0,shadow=0,packetCount=0,schema
  const model='desktop-alias',provider='offline-test'
  const events=()=>parent.session.snapshotEvents()
  const outputs=()=>events().filter(e=>e.type==='tool/result').map(e=>e.data.message)
  const parsed=m=>{try{return JSON.parse(m.content[0].text)}catch{return {}}}
  class Fixture extends LlmAdapter {
    async *stream(opts){
      try{
        if(opts.purpose||opts.messages?.some(m=>m.source?.kind==='dsh-session-title-llm')){
          yield* result('Host test')
          return
        }
        const text=opts.messages[0].content[0].text
        const n=outputs().length
        if(text?.startsWith('SemPU H3A |')){
          const packet=JSON.parse(text.split('\n').at(-1))
          summary.calls.push('control')
          packetCount++
          check('remaining expansion budget '+packetCount,packet.control.width===8&&
            packet.control.remainingExpansions===(single?1:2)-Number(packetCount>2))
          check('isolated discovery '+packetCount,opts.messages.length===1&&!opts.tools?.length&&!opts.sessionId)
          check('only the actual user task is projected '+packetCount,packet.base.task===goal)
          if(!base)base=packet.base
          else if(packetCount===2){
            check('frozen base',JSON.stringify(base)===JSON.stringify(packet.base))
            check('new read appended once',packet.deltas.length===1&&packet.deltas[0].some(([op,path,v])=>
              op==='append'&&path[0]==='delta_evidence'&&v[0].path===inputs[1]))
          }
          else check('Join recorded before integration',JSON.stringify(packet.deltas).includes('published'))
          const evidence=base.delta_evidence[0]
          assert.equal(evidence.path,inputs[0])
          inControl=true
          await wait(125)
          inControl=false
          assert.equal(n,outputs().length)
          const candidates=ids.map(id=>({
            id,goal:'Implement '+id,acceptance:'Respect the '+id+' specification',evidencePaths:[evidence.path],
            difficulty:'medium',length:'long',remainingWork:'Implement the core logic',writes:paths(id)}))
          if(components)candidates.push({...candidates[0],id:'conflict',goal:'Build another helper',writes:[output(ids[0])]})
          yield* result(JSON.stringify({items:packetCount===2?candidates:[]}))
          return
        }
        if(opts.sessionId!==parent.id){
          const item=JSON.parse(text)
          assert.ok(!JSON.stringify(opts.messages).includes('SemPU semantic parallelism.'))
          summary.calls.push('item:'+item.id)
          assert.equal(item.inputs[0].path,inputs[0])
          peak=Math.max(peak,++active)
          await wait(85)
          active--
          yield* result(JSON.stringify({summary:'Completed '+item.id,files:item.writes.map(path=>({path,text:answers[item.id]})),issues:[]}))
          return
        }
        const history=JSON.stringify(opts.messages)
        const pluginSchema=JSON.stringify(opts.tools.filter(t=>t.name.startsWith('sp_')))
        schema??=pluginSchema
        assert.equal(pluginSchema,schema)
        assert.ok(!pluginSchema.includes('sp_apply_patch'))
        if(n===0){
          const systems=opts.messages.filter(m=>m.role==='system')
          check('root semantic item policy in system prompt',systems.some(m=>JSON.stringify(m).includes('SemPU semantic parallelism.')))
        }
        if(!opts.messages.at(-1)?.content?.[0]?.text?.startsWith('SemPU Offer.'))
          assert.ok(!history.includes('Two independent codecs'))
        assert.ok(!history.includes('SemPU H3A |')&&!history.includes('sp_report_frontier'))
        if(inControl)overlaps++
        const offer=history.match(/sp-[a-f0-9]{24}/)?.[0]
        const wave=outputs().map(parsed).find(o=>o.wave)?.wave
        let action
        if(n===0)action=['read',{file_path:join(cwd,inputs[0])}]
        else if(n===1){
          serial++
          action=['read',{file_path:join(cwd,inputs[1])}]
        }else if(n===2&&!offer){
          shadow++
          action=['write',{file_path:join(cwd,'discard-me.txt'),content:'MUST NEVER BE COMMITTED'}]
        }else if(n===2){
          const notice=opts.messages.at(-1).content[0].text
          if(required){
            check('planning uses stable root tools',opts.tools.some(t=>t.name==='sp_decide_offer'))
            check('mandatory Offer asks for implementation only',notice.includes('mandatory')&&!/accept=false|trivial alias|Evaluate this wave|Judge this wave/.test(history))
          }else check('examples only in the Offer',notice.includes('Two independent codecs')&&notice.includes('trivial alias'))
          const live=JSON.parse(notice.split('\n').at(-1))
          check('Offer retains acceptance and estimates',live.width===ids.length&&live.items.every(i=>
            i.acceptance&&i.readPaths.includes(inputs[0])&&i.difficulty==='medium'&&i.length==='long'))
          action=['sp_decide_offer',{offerId:offer,...(required?{}:{accept:true,reason:'Independent outputs'}),
            plan:ids.map(itemId=>({itemId,task:checkScopeRepair?'Modify unrelated.py':components?'a'.repeat(556):'Implement '+itemId,inputs:{}}))}]
        }
        else if(components&&n===3){
          const short=parsed(outputs()[2])
          const repairOk=checkScopeRepair?short.itemId===ids[0]&&short.owned.includes(output(ids[0])):short.lengths.length===ids.length
          check('one '+(checkScopeRepair?'scope':'overlength')+' repair on same Offer before issue',short.offerId===offer&&repairOk&&
            short.status==='blocked'&&!wave&&opts.tools.some(t=>t.name==='sp_decide_offer'))
          action=['sp_decide_offer',{offerId:offer,plan:ids.map(itemId=>({itemId,task:'Implement '+itemId,inputs:{}}))}]
        }
        else if(n===3+Number(components))action=['sp_join',{wave}]
        else if(n===4&&desk)action=['write',{file_path:join(cwd,'dispatch.py'),content:answers.dispatch}]
        else if(n===4+Number(desk)+Number(components))action=['pwsh',{command:desk?'python -B check.py':"if ((Get-Content -Raw './alpha.js') -ne '// alpha' -or (Get-Content -Raw './beta.js') -ne '// beta') {exit 1} else {Write-Output 'PASS'}",description:'Run acceptance checks',timeoutMs:10000}]
        else if(n===5+Number(desk)+Number(components))action=['sp_verify_public',{wave}]
        else if(n===6+Number(desk)+Number(components))action=['sp_status',{}]
        else {yield* result('Done');return}
        summary.calls.push((inControl?'shadow:':'root:')+action[0])
        assert.ok(opts.tools?.some(t=>t.name===action[0]),'Tool unavailable: '+action[0])
        yield* result('',...action)
      }catch(e){summary.adapterError=e.message.slice(0,180);fs.writeFileSync(log+'.failure',JSON.stringify(summary));throw e}
    }
  }
  ctx.llm.registerAdapter([provider],new Fixture())
  parent=await ctx.agentLoop.create(randomUUID(),{provider,model},{cwd,agentPreset:'standard'})
  await ctx.get('agentPresets').select(parent,'standard')
  const goal='Read the requirements, implement the requested files with SemPU and run the tests.'
  parent.followup(createUserMessage({source:{kind:'user',form:'message'},content:[{type:'text',text:goal}]}))
  for(let i=0;i<300&&!events().some(e=>e.type==='turn/end');i++)await wait(70)
  const out=outputs()
  const status=parsed(out.at(-1))
  summary.control=status.control
  if(required)check('mandatory planning enabled',status.requirePlan===true)
  const start=2+Number(components)
  summary.errors=out.filter((m,i)=>m.isError||parsed(m).status==='blocked'&&!(components&&i===2)).map(m=>m.content[0].text.slice(0,220))
  summary.metrics={peak,overlaps,serial,shadow,packetCount,joined:parsed(out[start+1]).status,public:out.at(-3)?.content[0].text.slice(0,130),
    end:events().find(e=>e.type==='turn/end')?.data?.reason?.kind}
  check('standard session complete',summary.metrics.end==='completed'&&!summary.adapterError&&summary.errors.length===0)
  check('handshakes stop at the expansion cap',overlaps===packetCount&&packetCount===(single?2:3))
  check('serial shadows reused once per generation',serial===1&&status.control.shadow.reused===(single?1:2))
  check('offer discards proposed write before execution',shadow===1&&status.control.shadow.discarded===1&&
    !fs.existsSync(join(cwd,'discard-me.txt'))&&!JSON.stringify(events()).includes('MUST NEVER BE COMMITTED'))
  check('no raw frontier in parent transcript',!JSON.stringify(events()).includes('SemPU H3A |'))
  check('no value predictor',status.expansions===1&&status.maxExpansions===(single?1:2)&&status.predictor==='disabled'&&status.control.offers===1)
  check('overlapping items, Join and publication',peak===ids.length&&summary.metrics.joined==='joined'&&ids.every(id=>
    paths(id).every(path=>fs.readFileSync(join(cwd,path),'utf8')===answers[id])))
  const started=parsed(out[start])
  const joined=parsed(out[start+1])
  check('compact Join includes every published path with no file bodies',!!started.wave&&
    started.wave===joined.wave&&!joined.artifacts&&joined.rootValidation==='pending'&&
    publish.every(path=>joined.published.some(f=>f.path===path&&!f.text&&f.sha256.length===64)))
  check('native acceptance receipt',parsed(out.at(-2)).commandSucceeded&&summary.metrics.public.includes(desk?'PASS 15/15':'PASS'))
}
export function apply(ctx){
 const timer=setInterval(async()=>{
   if(!fs.existsSync(log+'.ready'))return
   clearInterval(timer)
   try{await run(ctx);summary.success=true}
   catch(e){summary.error=e.stack?.slice(0,580)??String(e)}
   fs.writeFileSync(log,JSON.stringify(summary))
 },80)
 ctx.effect(()=>()=>clearInterval(timer))
}
