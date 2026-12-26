import {test} from 'node:test'
import assert from 'node:assert/strict'
import {mkdtempSync, realpathSync, writeFileSync} from 'node:fs'
import {join} from 'node:path'
import {tmpdir} from 'node:os'
import {createHash} from 'node:crypto'
import {discoveryState} from '../dist/SemPU-Desktop/evidence.js'
import {instruction,materialize,projector} from '../dist/SemPU-Desktop/h3a.js'
import {capacityPool,propose} from '../dist/SemPU-Desktop/wave.js'
import {createSession} from '../dist/SemPU-Desktop/session.js'

const decode=p=>materialize(JSON.parse(p.text.slice(instruction.length)))
const contract=JSON.stringify({name:'part',operation:'extract',inputs:['data/i.json'],output:'out/a.json'})
const row=(path,text,seq)=>{
  const hash=createHash('sha256').update(text).digest('hex')
  return {path,text,seq,hash,id:'ev-'+seq+'-'+hash.slice(0,12)}
}
const snapshot=rows=>discoveryState('Implement the specified interfaces',rows,[])
const task=row('TASK.md','Build the components',1), spec=row('README.md','Stable rules',2)
const api=row('contract.json',contract,3)
const source=i=>row('part'+i+'.py','# implement '+i,i+4)
const many=[task,spec,api,...Array.from({length:35},(_,i)=>source(i))]
const root=()=>realpathSync(mkdtempSync(join(tmpdir(),'sempu-evidence-')))

test('an interface indexes verified content, never its unread dependencies',()=>{
  const bad=row('other/schema.json',contract.replace('out/a.json','../out.json'),4)
  const state=snapshot([api,bad,row('input.json',contract,5),row('other/contract.json','{',6)])
  const packet=projector().project(state,{})
  const view=decode(packet)
  assert.deepEqual(view,state)
  assert.deepEqual(view.runtime_current_state.interfaces,[
    {id:api.id,path:api.path,name:'part',operation:'extract',inputs:['data/i.json'],output:'out/a.json'}])
  assert.ok(!view.delta_evidence.some(e=>e.path==='data/i.json'))
})

test('large read batches preserve the original prefix, complete receipts and exact state',()=>{
  const v=projector()
  const first=v.project(snapshot(many.slice(0,3)),{})
  const last=v.project(snapshot(many),{})
  assert.equal(last.meta.baseDigest,first.meta.baseDigest)
  assert.equal(last.meta.batches,1)
  assert.deepEqual(decode(last),snapshot(many))
  assert.deepEqual(last.ids,many.map(e=>e.id))
  assert.equal(last.meta.omitted,0)
  assert.equal(last.meta.interfaces,1)
})

test('budget rebuild pins specs and contracts, persists omissions, and reconsiders them on rebase',()=>{
  const fit=snapshot([task,spec,api])
  const budget=projector().project(fit,{}).text.length+180
  const v=projector({budget})
  const big=row('data.json','a'.repeat(500),4)
  const rows=[task,spec,api,big,source(2)]
  const a=v.project(snapshot(rows),{})
  assert.equal(a.meta.omitted,1)
  assert.deepEqual(a.ids,[task.id,spec.id,api.id,source(2).id])
  assert.ok(a.text.length<=budget)
  assert.deepEqual(decode(a),snapshot(rows.filter(r=>r!==big)))
  const b=v.project(snapshot(rows),{})
  assert.equal(b.meta.rebase,null)
  assert.equal(b.meta.batches,0)
  assert.equal(b.text,a.text)
  const c=v.project(snapshot([big]),{})
  assert.equal(c.meta.rebase,'budget')
  assert.deepEqual(c.ids,[big.id])
  assert.deepEqual(decode(c),snapshot([big]))
})

test('a budget omission cannot leak an interface via the runtime index',()=>{
  const large=row('contract.json',contract+' '.repeat(1800),7)
  const v=projector({budget:instruction.length+650})
  const p=v.project(snapshot([spec,large]),{})
  assert.deepEqual(p.ids,[spec.id])
  assert.deepEqual(decode(p).runtime_current_state.interfaces,[])
})

test('publishing two files and rereading one only removes old IDs and appends the new receipt',()=>{
  const v=projector()
  v.project(snapshot(many),{})
  const revised=row(many[5].path,'# revised',101)
  const current=snapshot([...many.filter((_,i)=>i!==5&&i!==11),revised])
  const next=v.project(current,{})
  assert.deepEqual(decode(next),current)
  const [ops]=JSON.parse(next.text.slice(instruction.length)).deltas
  assert.deepEqual(ops.map(([op,path])=>[op,path]),[
    ['remove',['delta_evidence',11]],['remove',['delta_evidence',5]],['append',['delta_evidence']]])
  assert.ok(!JSON.stringify(ops).includes(spec.text))
  assert.ok(!next.ids.includes(many[5].id)&&next.ids.includes(revised.id))
})

const pair=()=>[source(1),source(32)].map((r,i)=>({
  id:'p'+i,goal:'Implement module '+i,acceptance:'Check module '+i,
  writes:[r.path],evidenceIds:[spec.id,api.id,r.id]}))
function fixture(){
  const ws=root()
  for(const r of many)writeFileSync(join(ws,r.path),r.text)
  return {root:ws,rootId:'unit',task:'Implement',reads:many,dir:root(),pool:capacityPool(1),items:pair()}
}
test('admission binds old and new cited reads beyond the compatibility window',async()=>{
  const f=fixture()
  const offer=await propose(f)
  assert.equal(offer.reply.status,'offered')
  for(const i of offer.reply.items)assert.deepEqual(i.readPaths.slice().sort(),['README.md','contract.json',i.writes[0]])
  writeFileSync(join(f.root,spec.path),'changed')
  await assert.rejects(propose(f),/Stale or unknown/)
})

test('missing output read and conflicting scopes cannot issue',async()=>{
  const f=fixture()
  f.items[0].evidenceIds.pop()
  await assert.rejects(propose(f),/Read and cite existing output/)
  const other=fixture()
  other.items[1].evidenceIds.push(source(1).id)
  const result=await propose(other)
  assert.equal(result.start,undefined)
})

for(const scenario of ['stale','denied','publish'])test('mandatory session rejects refusal and handles '+scenario,async t=>{
  const old=process.env.DSH_HOME
  process.env.DSH_HOME=root()
  t.after(()=>{if(old===undefined)delete process.env.DSH_HOME;else process.env.DSH_HOME=old})
  const ws=fixture().root,signal=new AbortController().signal
  const modelSelection={model:'offline',provider:'fixture'}
  let live
  const ctx={workingDirectory:{get:()=>ws},llm:{async *stream(opts){
    if(opts.tools){
      assert.deepEqual(opts.tools.map(x=>x.name),['write','sp_decide_offer'])
      live=JSON.parse(opts.messages.at(-1).content[0].text.split('\n').at(-1))
      return
    }
    assert.match(opts.messages[0].content[0].text,/^SemPU H3A/)
    const items=pair().map(({evidenceIds,...i})=>({...i,evidencePaths:[spec.path,api.path,i.writes[0]]}))
    yield {type:'block-end',block:{type:'text',text:JSON.stringify({items})}}
    yield {type:'finish',reason:{kind:'stop'}}
  }}}
  const prev=ctx.llm.stream
  let writes=0
  ctx.llm.stream=async function*(opts){
    const input=opts.messages[0]?.content[0]?.text
    if(!input?.startsWith('{')){yield* prev(opts);return}
    const item=JSON.parse(input)
    const text=JSON.stringify({summary:'done',files:item.writes.map(path=>({path,text:'# submitted'})),issues:[]})
    yield {type:'block-start',index:0,blockType:'text'}
    yield {type:'text-delta',index:0,text}
    yield {type:'block-end',index:0,block:{type:'text',text}}
    yield {type:'usage',usage:{inputTokens:1,outputTokens:1}}
    yield {type:'finish',reason:{kind:'stop'}}
  }
  class Pipeline{
    async prepare(exec){assert.equal(exec.name,'write');return {kind:'dispatch',exec}}
    async dispatch(exec){
      if(++writes===2&&scenario==='denied')return {isError:true}
      writeFileSync(exec.arguments.file_path,exec.arguments.content)
      return {isError:false}
    }
    async complete(exec,result){return result}
  }
  const s=createSession({id:'root',session:{},ctx},{ctx,pool:capacityPool(1),createUserMessage:m=>m,
    ToolExecutionPipeline:Pipeline,timeoutMs:5000,controlMode:'independent',requirePlan:true,shadowEnabled:false,controlTimeoutMs:5000})
  t.after(()=>s.dispose())
  s.event({type:'user/message',data:{message:{source:{kind:'user'},content:[{type:'text',text:task.text}]}}})
  const step=n=>s.preStep({turn:1,step:n,modelSelection,signal},{kind:'enter',messages:[]})
  step(1)
  for(const r of [spec,api,source(1),source(32)]){
    const path=join(ws,r.path),seq=r.seq*2,callId='r'+seq
    s.event({type:'tool/call',seq,data:{turn:1,step:1,name:'read',callId,arguments:JSON.stringify({file_path:path})}})
    const message={toolCallId:callId,role:'tool',source:{kind:'tool',callId},content:[{type:'text',text:'\n1: '+r.text+'\n'}]}
    s.event({type:'tool/result',seq:seq+1,sourceEventSeqs:[seq],data:{turn:1,step:1,message,meta:{path,lines:[{number:1,text:r.text}]}}})
  }
  step(2)
  for await(const _ of s.intercept({...modelSelection,signal,messages:[],tools:[{name:'write'},{name:'sp_decide_offer'}]},async function*(){})){}
  assert.ok(live.offerId)
  assert.equal(s.visible('sp_cancel'),false)
  const decline=await s.call('sp_decide_offer',{offerId:live.offerId,accept:false,reason:'short'},{signal})
  assert.equal(decline.status,'blocked')
  assert.ok(s.offered())
  assert.ok(step(3).messages[0].content[0].text.includes(live.offerId))
  if(scenario==='stale')writeFileSync(join(ws,spec.path),'stale')
  const plan=live.items.map(i=>({itemId:i.id,task:i.goal,inputs:{}}))
  const blocked=await s.call('sp_decide_offer',{offerId:live.offerId,plan},{signal})
  if(scenario==='stale'){
    assert.equal(blocked.status,'blocked')
    assert.match(blocked.reason,/changed/)
    assert.equal(writes,0)
  }else{
    assert.equal(blocked.status,'started',blocked.reason)
    const joined=await s.call('sp_join',{wave:blocked.wave},{signal,token:{},toolSet:{view:()=>new Set(['write'])}})
    assert.equal(joined.status,scenario==='denied'?'blocked':'joined',joined.reason)
    assert.equal(joined.published.length,scenario==='denied'?1:2)
    assert.equal(writes,2)
    assert.ok(!JSON.stringify(joined).includes('# submitted'))
    const file_path=join(ws,scenario==='denied'?joined.published[0]:joined.published[0].path)
    const write={name:'write',arguments:{file_path,content:'overwrite'}}
    const edit={name:'edit',arguments:{file_path}}
    assert.ok(s.repairGuard(write)&&s.repairGuard(edit))
    s.checked({name:'pwsh',callId:'failed',arguments:{}},{exitCode:1})
    assert.equal(s.repairGuard(edit),undefined)
    assert.ok(s.repairGuard(write))
    s.checked({name:'pwsh',callId:'passed',arguments:{}},{exitCode:0})
    assert.ok(s.repairGuard(edit))
    await assert.rejects(s.call('sp_join',{wave:blocked.wave},{signal}),/out of phase/)
  }
  assert.equal(s.active(),false)
})

test('a desktop session keeps distinct reads, deduplicates and invalidates changed versions',async t=>{
  const old=process.env.DSH_HOME
  process.env.DSH_HOME=root()
  t.after(()=>{if(old===undefined)delete process.env.DSH_HOME;else process.env.DSH_HOME=old})
  const ws=fixture().root
  const s=createSession({id:'root',session:{}},{ctx:{workingDirectory:{get:()=>ws}},
    pool:capacityPool(1),controlMode:'independent'})
  t.after(()=>s.dispose())
  let seq=0
  function record(name,r){
    const callId='call-'+(++seq),path=join(ws,r.path)
    const data={callId,turn:1,step:1,name,arguments:JSON.stringify({file_path:path})}
    s.event({type:'tool/call',seq,data})
    const message={toolCallId:callId,role:'tool',source:{kind:'tool',callId},
      content:[{type:'text',text:'\n1: '+r.text+'\n'}]}
    s.event({type:'tool/result',sourceEventSeqs:[seq],seq:++seq,
      data:{turn:1,step:1,message,meta:{path,lines:[{number:1,text:r.text}]}}})
  }
  for(const r of many)record('read',r)
  const status=async()=> (await s.call('sp_status',{},{})).evidence
  const before=await status()
  assert.equal(before.length,many.length)
  record('read',spec)
  assert.deepEqual(await status(),before)
  writeFileSync(join(ws,spec.path),'changed')
  record('edit',spec)
  assert.ok(!(await status()).some(e=>e.path===spec.path))
  record('read',row(spec.path,'changed',0))
  assert.notEqual((await status()).at(-1).id,before[1].id)
})

test('new desktop turn retains its user task but drops the preceding read set',async t=>{
  const old=process.env.DSH_HOME
  process.env.DSH_HOME=root()
  t.after(()=>{if(old===undefined)delete process.env.DSH_HOME;else process.env.DSH_HOME=old})
  const ws=fixture().root,views=[]
  const ctx={workingDirectory:{get:()=>ws},llm:{async *stream(request){
    views.push(decode(request.messages[0].content[0]))
    yield {type:'block-start',index:0,blockType:'text'}
    yield {type:'block-end',index:0,block:{type:'text',text:'{"items":[]}'}}
    yield {type:'finish',reason:{kind:'stop'}}
  }}}
  const s=createSession({id:'root',session:{}},{ctx,createUserMessage:m=>m,controlTimeoutMs:5000,
    pool:capacityPool(1),controlMode:'independent',shadowEnabled:false})
  t.after(()=>s.dispose())
  const modelSelection={model:'offline',provider:'fixture'}
  for(const [turn,r] of [[1,task],[2,spec],[3,api]]){
    const signal=new AbortController().signal
    const callId='read-'+turn,path=join(ws,r.path),seq=10*turn
    if(turn<3)s.event({type:'user/message',data:{message:{source:{kind:'user',form:'message'},
      content:[{type:'text',text:'task '+turn}]}}})
    s.preStep({turn,step:1,signal,modelSelection},{kind:'enter'})
    s.event({type:'tool/call',seq,data:{callId,turn,step:1,name:'read',arguments:JSON.stringify({file_path:path})}})
    const message={toolCallId:callId,role:'tool',source:{kind:'tool',callId},
      content:[{type:'text',text:'\n1: '+r.text+'\n'}]}
    s.event({type:'tool/result',seq:seq+1,sourceEventSeqs:[seq],
      data:{turn,step:1,message,meta:{path,lines:[{number:1,text:r.text}]}}})
    s.preStep({turn,step:2,signal,modelSelection},{kind:'enter'})
    const request={...modelSelection,messages:[],tools:[{name:'sp_decide_offer'}],signal}
    for await(const chunk of s.intercept(request,async function*(){}))assert.fail('unexpected response')
  }
  assert.deepEqual(views.map(v=>[v.task,v.delta_evidence.map(r=>r.path)]),
    [['task 1',['TASK.md']],['task 2',['README.md']]])
})
