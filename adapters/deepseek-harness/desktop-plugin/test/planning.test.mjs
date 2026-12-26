import {test} from 'node:test'
import assert from 'node:assert/strict'
import {mkdtempSync,realpathSync,writeFileSync,readFileSync} from 'node:fs'
import {join} from 'node:path'
import {tmpdir} from 'node:os'
import {createHash} from 'node:crypto'
import {rootInstruction,offerText,checkScope,checkItem,bindReport,evidenceHint} from '../dist/SemPU-Desktop/planning.js'
import {capacityPool,propose} from '../dist/SemPU-Desktop/wave.js'
import {frontEnd} from '../dist/SemPU-Desktop/frontend.js'
import {discoveryState} from '../dist/SemPU-Desktop/evidence.js'
import {instruction} from '../dist/SemPU-Desktop/h3a.js'
import {readReport} from '../dist/SemPU-Desktop/speculation.js'
import {planningInstruction,planRequest} from '../dist/SemPU-Desktop/planning.js'
import {register} from '../dist/SemPU-Desktop/tools.js'

const tmp=()=>realpathSync(mkdtempSync(join(tmpdir(),'sempu-scope-')))
test('mandatory mode has no value fields or pending cancellation and preserves the native request',()=>{
  const schemas=new Map()
  let guard
  const agent={ctx:{tools:{
    register(t){schemas.set(t.name,t);return ()=>{}},
    guard(fn){guard=fn;return ()=>{}}
  }}}
  const free=register(agent,{independent:true,requirePlan:true,offered:()=>true,active:()=>true})
  const tool=schemas.get('sp_decide_offer')
  assert.deepEqual(Object.keys(tool.parameters.properties),['offerId','plan'])
  assert.deepEqual(tool.parameters.required,['offerId','plan'])
  assert.equal(tool.parameters.additionalProperties,false)
  for(const name of ['sp_cancel','sp_status','read','write'])assert.ok(guard({name,agent}))
  assert.equal(guard({name:'sp_decide_offer',agent}),undefined)
  const request={tools:[{name:'write'},tool],model:'test',reasoningEffort:'off'}
  assert.notEqual(planRequest(request),request)
  assert.equal(planRequest(request).tools,request.tools)
  assert.equal(request.tools.length,2)
  assert.throws(()=>planRequest({tools:[]}),/Missing planning/)
  const text=offerText({next:'Evaluate this wave',offerId:'live'},true)
  assert.doesNotMatch(text+planningInstruction,/accept=false|declin|Evaluate this wave|Judge this wave|trivial alias/i)
  assert.equal(JSON.parse(text.split('\n').at(-1)).offerId,'live')
  free()
})
function fixture(){
  const root=tmp(),dir=tmp()
  const reads=['README.md','sparse.py','packed.py'].map((path,i)=>{
    const text=i?'# pending\n':'Two known formats'
    const hash=createHash('sha256').update(text).digest('hex')
    writeFileSync(join(root,path),text)
    return {path,text,seq:i+1,hash,id:'ev-'+(i+1)+'-'+hash.slice(0,12)}
  })
  const items=reads.slice(1).map(({path},i)=>({
    id:'decoder'+i,goal:'Implement '+path+' using README.md',acceptance:'Reject invalid lengths',
    writes:[path],evidencePaths:['README.md',path],difficulty:'medium',length:'long',
    remainingWork:'Decode malformed input',integrationRisk:'Driver joins later'}))
  const task='Implement formats'
  return {root,dir,rootId:'local',pool:capacityPool(1),task,items,reads,
    ids:reads.map(r=>r.id),state:discoveryState(task,reads,[]),current:()=>true}
}
test('reject explicit multi-output goals and plans while admitting input references',()=>{
  for(const goal of ['Implement pkg model.py, transform.py and render.py per contract.',
    'Update pkg/model.py and pkg/index.py','修改 model.py、index.py','Implement model.py and update sibling.py']){
    assert.throws(()=>checkScope(goal,'pkg/model.py'),/outside/)
  }
  for(const text of ['Implement model.py using config.json','Fix model.py against test.py',
    'Implement model.py that parses data.csv','Implement format handling in pkg/model.py']){
    assert.doesNotThrow(()=>checkScope(text,'pkg/model.py'))
  }
  assert.throws(()=>checkItem({goal:'Compute',acceptance:'Edit other.py',writes:['x.py']}),/outside/)
  assert.doesNotThrow(()=>checkItem({goal:'Compute',acceptance:'Value',writes:['x.py','z.py']}))
  assert.throws(()=>checkItem({goal:'Compute',acceptance:'Value',writes:['x.py','X.py']}),/component write set/)
})
test('paths bind exactly to visible current receipts, never by basename or stale ID',()=>{
  const {items,reads,ids}=fixture()
  assert.deepEqual(bindReport(items,reads,ids)[0].evidenceIds,ids.slice(0,2))
  assert.throws(()=>bindReport(items,reads,ids.slice(1)),/omitted/)
  for(const path of ['other/sparse.py','../sparse.py','SPARSE.py','missing.py']){
    assert.throws(()=>bindReport([{evidencePaths:[path]}],reads,ids),/omitted/)
  }
  assert.throws(()=>bindReport([{evidenceIds:['ev-1-stale']}],reads,ids),/omitted/)
  assert.throws(()=>bindReport([{evidenceIds:ids,evidencePaths:['README.md']}],reads,ids),/representation/)
  assert.throws(()=>bindReport([{}],reads,ids),/representation/)
  assert.throws(()=>bindReport([{evidencePaths:Array(9).fill('README.md')}],reads,ids),/one to eight/)
  assert.ok(!evidenceHint(reads,ids.slice(1)).includes('README.md'))
  assert.ok(!evidenceHint(reads,ids,0).includes('README.md'))
})
test('current same-path replacement binds to its new verified ID only',()=>{
  const {items,reads,ids}=fixture()
  const latest=reads.map(r=>({...r,id:r.id+'-new'})),fresh=latest.map(r=>r.id)
  assert.deepEqual(bindReport(items,latest,fresh)[0].evidenceIds,fresh.slice(0,2))
  assert.throws(()=>bindReport([{evidenceIds:ids}],latest,fresh),/omitted/)
})
test('partial-wave advice and both examples are separate from the live payload',async()=>{
  const f=fixture()
  const p=await propose({...f,items:bindReport(f.items,f.reads,f.ids)})
  const text=offerText(p.reply),live=JSON.parse(text.split('\n').at(-1))
  assert.equal(live.status,'offered')
  assert.ok(text.includes('"accept":false')&&text.includes('"accept":true'))
  assert.ok(!rootInstruction.includes('codecs')&&!instruction.includes('codecs'))
  assert.equal(live.items[0].length,'long')
  assert.equal(live.items[0].acceptance,f.items[0].acceptance)
  assert.ok(live.items.every(i=>i.writes.length===1&&!i.evidenceIds&&!i.evidencePaths))
  assert.ok(!JSON.stringify(live).includes('Two known formats'))
  const decision={offerId:live.offerId,accept:true,reason:'different formats',
    plan:live.items.map(i=>({itemId:i.id,task:'Change sibling.py',inputs:{}}))}
  assert.throws(()=>p.start({route:{model:'offline',provider:'test'},decision}),/outside/)
  assert.equal((await f.pool.capacity()).availableWaves,1)
})
async function retry(kind,correct=true,encode=JSON.stringify){
  const t=fixture(),control=[],offers=[]
  let accepted,parents=0
  const ctx={llm:{async *stream(opts){
    if(opts.tools){offers.push(opts.messages.at(-1).content[0].text);return}
    const packet=JSON.parse(opts.messages[0].content[0].text.slice(instruction.length))
    control.push(packet)
    const items=structuredClone(t.items)
    if(control.length===1||!correct){
      if(kind==='path')items[0].evidencePaths.push('old.py')
      if(kind==='missing')items[0].evidencePaths=['README.md']
      if(kind==='wide')items[0].goal='Implement sparse.py, driver.py and writer.py'
      if(kind==='both'){
        items[0].goal='Implement sparse.py and secret.py'
        items[0].acceptance='Write secret.py'
        items[1].writes.push('other.py','a.py','b.py','c.py')
      }
      if(kind==='missing-writes')delete items[1].writes
    }
    yield {type:'block-end',index:0,block:{type:'text',text:encode({items},control.length)}}
    yield {type:'finish',reason:{kind:'stop'}}
  }}}
  const plane=frontEnd({ctx,controlTimeoutMs:5000,timeoutMs:5000,shadowEnabled:false,createUserMessage:m=>m})
  const request={model:'offline',provider:'fixture',messages:[],signal:new AbortController().signal,tools:[]}
  for await (const _ of plane.route({...t,setOffer:p=>accepted=p},request,async function*(){parents++})){}
  const journal=readFileSync(join(t.dir,'handshake.jsonl'),'utf8').trim().split('\n').map(JSON.parse)
  return {control,offers,accepted,parents,journal}
}
for(const [kind,code] of [['path','unknown-evidence'],['missing','missing-output-read'],['wide','item-scope']]){
  test('one correction preserves the frozen generation and fixes '+code,async()=>{
    const {control,offers,accepted,parents,journal}=await retry(kind)
    assert.equal(control.length,2)
    assert.deepEqual(control[1].base,control[0].base)
    assert.deepEqual(control[1].deltas,control[0].deltas)
    assert.equal(journal.find(e=>e.event==='control-correction').code,code)
    const feedback=control[1].latest_report_request.feedback
    assert.ok(feedback.includes(kind==='wide'?'component':'sparse.py')&&!feedback.includes('old.py'))
    assert.equal(offers.length,1)
    assert.equal(accepted.reply.status,'offered')
    assert.equal(parents,0)
  })
}
test('a second invalid report falls back without issue or retry loop',async()=>{
  const {control,offers,accepted,parents}=await retry('path',false)
  assert.equal(control.length,2)
  assert.equal(offers.length,0)
  assert.equal(accepted,undefined)
  assert.equal(parents,1)
})
test('one field-specific repair of both items with a fenced, trailing-comma response issues a real Offer',async()=>{
  const result=await retry('both',true,(obj,n)=>n===1?JSON.stringify(obj):
    '\uFEFF\x60\x60\x60json\r\n'+JSON.stringify(obj).slice(0,-1)+',}\r\n\x60\x60\x60')
  const {control,offers,parents,journal}=result
  assert.equal(control.length,2)
  assert.deepEqual(control[0].base,control[1].base)
  assert.deepEqual(control[0].control,control[1].control)
  const hint=control[1].latest_report_request.feedback
  for(const key of ['items[0].goal','items[0].acceptance','items[1].writes','received 5'])assert.ok(hint.includes(key))
  assert.doesNotMatch(hint+JSON.stringify(journal),/secret\.py|other\.py/)
  assert.deepEqual(journal.find(e=>e.event==='control-normalized').formats,['bom','fence','trailing-comma'])
  assert.equal(offers.length,1)
  assert.equal(parents,0)
})
test('missing writes identifies the item even on schema failure',async()=>{
  const {control,offers}=await retry('missing-writes')
  assert.match(control[1].latest_report_request.feedback,/items\[1\]\.writes/)
  assert.equal(offers.length,1)
})
test('syntax correction requests the full report and never invents a missing item',async()=>{
  const {control,offers,parents,journal}=await retry('none',true,(obj,n)=>n===1?'{"items":[':'{"items":[{},...]}')
  assert.equal(control.length,2)
  assert.match(control[1].latest_report_request.feedback,/one complete JSON object/)
  assert.equal(offers.length,0)
  assert.equal(parents,1)
  assert.equal(journal.at(-1).jsonIssue,'syntax')
})
test('normalized corrections must still pass ownership checks',async()=>{
  const {control,offers,parents,journal}=await retry('wide',false,obj=>JSON.stringify(obj).slice(0,-1)+',}')
  assert.equal(control.length,2)
  assert.equal(offers.length,0)
  assert.equal(parents,1)
  assert.equal(journal.at(-1).code,'item-scope')
  assert.equal(journal.at(-1).scope[0].field,'goal')
})
function decode(text){
  return readReport([{type:'block-end',block:{type:'text',text}},{type:'finish',reason:{kind:'stop'}}],
    new AbortController().signal,()=>{})
}
test('the prompt demonstrates a complete parsable two-item envelope',async()=>{
  const line=instruction.split('\n').find(s=>s.startsWith('Otherwise emit'))
  assert.equal((await decode(line.slice(line.indexOf('{')))).length,2)
})
test('format cleanup preserves strings, nested commas and correctly escaped quotes',async()=>{
  const {items}=fixture()
  items[0].acceptance='Handle ",}" and ",]" and \\x and "quotes" and a {brace}'
  const text=JSON.stringify({items}).replace('"sparse.py"]','"sparse.py",]').replace('}]}','},],}')
  assert.deepEqual(await decode('\x60\x60\x60\n'+text+'\n\x60\x60\x60'),items)
})
test('duplicate keys including escapes, extra objects, prose, missing values or truncated outputs fail closed',async()=>{
  const raw=JSON.stringify({items:fixture().items})
  for(const bad of ['{"items":[],"it\\u0065ms":[]}',raw.replace('"id":','"id":"first","id":'),
    '{"items":[,]}','{"items":[],,"reason":"empty"}','{"items":[],"reason":,}',
    '{"items":[]}{"items":[]}',raw.slice(0,-1),'Result: '+raw,raw+' Done',
    '\x60\x60\x60json\n'+raw+'\n\x60\x60\x60\ncomment',JSON.stringify(raw),raw+' '.repeat(33000)])
    await assert.rejects(decode(bad))
})
