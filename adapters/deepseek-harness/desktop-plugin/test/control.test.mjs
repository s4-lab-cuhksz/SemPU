import {test} from 'node:test'
import assert from 'node:assert/strict'
import {mkdtempSync} from 'node:fs'
import {tmpdir} from 'node:os'
import {join} from 'node:path'
import {instruction,materialize,projector} from '../dist/SemPU-Desktop/h3a.js'
import {frontEnd} from '../dist/SemPU-Desktop/frontend.js'
import {readReport,speculate} from '../dist/SemPU-Desktop/speculation.js'

const state={task:'Build',delta_evidence:[{id:'r1',text:'one'}],runtime_current_state:{facts:[]}}
const packet=p=>JSON.parse(p.text.slice(instruction.length))
test('H3A exact tail operations, immutable prefix and no-op',()=>{
  const v=projector(), s=structuredClone(state), a=v.project(s,{generation:1})
  s.delta_evidence.push({id:'r2',text:'二'})
  s.runtime_current_state.mode='inspection'
  const b=v.project(s,{generation:2})
  assert.deepEqual(materialize(packet(b)),s)
  assert.equal(b.meta.batches,1)
  assert.equal(a.meta.baseDigest,b.meta.baseDigest)
  const c=v.project(s,{generation:3})
  assert.equal(c.meta.batches,1)
  delete s.runtime_current_state.mode
  s.delta_evidence[0].text='new'
  const d=v.project(s,{generation:4})
  assert.deepEqual(materialize(packet(d)),s)
  assert.ok(d.text.startsWith(b.text.slice(0,b.text.indexOf('],"c4_advisory"'))))
  assert.equal(d.meta.operations,2)
})
test('summary every four commits, rebuild only at 12 changed batches',()=>{
  const v=projector(),s=structuredClone(state)
  for(let i=0;i<=12;i++){
    if(i)s.runtime_current_state.facts.push({seq:i,kind:'published'})
    const p=v.project(s,{generation:i+1})
    assert.equal(p.meta.summaryGeneration,Math.floor(i/4)*4)
    assert.equal(p.meta.batches,i%12)
    assert.equal(p.meta.rebase,i===0?'initial':i===12?'interval':null)
    assert.deepEqual(materialize(packet(p)),s)
    v.commit(s.runtime_current_state.facts)
  }
})
test('control budget collapses deltas and never clips a receipt in place',()=>{
  const v=projector({budget:instruction.length+600}),s=structuredClone(state)
  s.delta_evidence[0].text='a'.repeat(260)
  v.project(s,{})
  s.delta_evidence[0].text='b'.repeat(260)
  const b=v.project(s,{})
  assert.equal(b.meta.rebase,'budget')
  assert.deepEqual(materialize(packet(b)),s)
  s.delta_evidence.push({id:'r2',text:'c'.repeat(260)})
  const c=v.project(s,{})
  assert.deepEqual(c.ids,['r2'])
  assert.equal(c.meta.omitted,1)
  assert.equal(s.delta_evidence.length,2)
  assert.throws(()=>v.project({...state,task:'x'.repeat(1024)},{}),/budget/)
})
const stop={type:'finish',reason:{kind:'stop'}}
function* response(text){
  yield {type:'block-start',index:0,blockType:'text'}
  yield {type:'block-end',index:0,block:{type:'text',text}}
  yield stop
}
const abort=new AbortController()
test('a control response cannot execute a tool or use extra fields',async()=>{
  for(const bad of [[{type:'tool-call-delta'},stop],response('{"items":[],"write":true}'),response('{"items":[{}]}'),response('bad')])
    await assert.rejects(readReport(bad,abort.signal,()=>{}))
})
const sleep=n=>new Promise(r=>setTimeout(r,n))
async function round({broken=false,stale=false,badCall=false,denied=false,timeout=false,cancel=false,shadowEnabled=true,repair=false}={}){
  const abort=new AbortController()
  const request={provider:'fake',model:'small',messages:[],tools:[{name:'read'}],signal:abort.signal}
  let controls=0,parents=0,valid=true
  const ctx={llm:{async *stream(opts){
    if(!opts.tools){
      controls++
      if(timeout||cancel)await sleep(65)
      if(stale)valid=false
      yield* response(broken||repair&&controls===1?'not json':'{"items":[]}')
    }else{
      const name=badCall?'sp_decide_offer':'read'
      yield {type:'block-start',index:0,blockType:'tool-call'}
      yield {type:'block-end',index:0,block:{type:'tool-call',id:'u1',name,arguments:'{}'}}
      yield {type:'finish',reason:{kind:'tool-calls'}}
    }
  }}}
  const plane=frontEnd({ctx,controlTimeoutMs:timeout?10:1000,timeoutMs:1000,shadowEnabled,createUserMessage:v=>v})
  const dir=mkdtempSync(join(tmpdir(),'sempu-control-'))
  const t={dir,state,current:()=>valid,authorized:async()=>!denied}
  const out=[]
  if(cancel)setTimeout(()=>abort.abort(),5)
  try{
    for await(const c of plane.route(t,request,()=>{parents++;return response('fresh')}))out.push(c)
    assert.ok(!cancel)
  }catch(e){if(!cancel)throw e;assert.equal(e.name,'AbortError')}
  return {stats:plane.status(),controls,parents,calls:out.filter(c=>c.block?.type==='tool-call').length}
}
for(const how of ['broken','stale','badCall','denied','timeout','cancel']){
  test(how+' does not commit a shadow tool',async()=>{
    const r=await round({[how]:true})
    assert.equal(r.calls,0)
    assert.equal(r.stats.shadow.discarded,1)
    assert.equal(r.parents,how==='cancel'?0:1)
    assert.equal(r.controls,how==='broken'?2:1)
  })
}
test('one control correction reuses only one shadow',async()=>{
  const r=await round({repair:true})
  assert.equal(r.controls,2)
  assert.equal(r.stats.shadow.submitted,1)
  assert.equal(r.stats.shadow.reused,1)
  assert.equal(r.parents,0)
  assert.equal(r.calls,1)
})
test('shadow switch does not disable discovery',async()=>{
  const r=await round({shadowEnabled:false})
  assert.equal(r.stats.shadow.submitted,0)
  assert.equal(r.controls,1)
  assert.equal(r.parents,1)
})

test('promote the same stream and retain steady progress beyond the idle threshold',async()=>{
  let requests=0
  const ticket=speculate({request:{messages:[]},signal:new AbortController().signal,timeoutMs:500,
    idleMs:100,record(){},dispatch:async function*(){
      requests++
      yield {type:'block-start',index:0,blockType:'text'}
      for(let n=0;n<6;n++){await sleep(25);yield {type:'text-delta',index:0,text:'z'}}
      yield {type:'block-end',index:0,block:{type:'text',text:'zzzzzz'}}
      yield {type:'finish',reason:{kind:'stop'}}
    }})
  assert.ok(ticket.promote())
  assert.ok(!ticket.promote())
  assert.equal((await ticket.settled).chunks.length,9)
  assert.equal(ticket.idle,false)
  assert.equal(requests,1)
})
test('idle promoted shadow aborts without releasing a partial tool even when the provider ignores abort',async()=>{
  let streamSignal
  const ticket=speculate({request:{messages:[]},signal:new AbortController().signal,timeoutMs:500,
    idleMs:25,record(){},dispatch:async function*({signal}){
      streamSignal=signal
      yield {type:'block-start',index:0,blockType:'tool-call'}
      await new Promise(()=>{})
    }})
  ticket.promote()
  assert.equal(await ticket.settled,null)
  assert.ok(ticket.idle&&streamSignal.aborted)
})
