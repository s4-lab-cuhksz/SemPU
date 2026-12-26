import test from 'node:test'
import assert from 'node:assert/strict'
import {mkdtempSync,realpathSync,writeFileSync} from 'node:fs'
import {join} from 'node:path'
import {tmpdir} from 'node:os'
import {createHash} from 'node:crypto'
import {publicationIndex,selectWave} from '../dist/SemPU-Desktop/selection.js'
import {capacityPool} from '../dist/SemPU-Desktop/wave.js'
import {checkScope,checkPlanScope} from '../dist/SemPU-Desktop/planning.js'
import {decodeItem} from '../dist/SemPU-Desktop/item-output.js'
import {observed} from '../dist/SemPU-Desktop/workspace.js'
import {readReport} from '../dist/SemPU-Desktop/speculation.js'

const tmp=()=>realpathSync(mkdtempSync(join(tmpdir(),'sempu-components-')))
function fixture(){
  const root=tmp(),dir=tmp()
  const reads=['spec.md','a.js','a.json','b.js','b.json','c.js'].map((path,i)=>{
    const text=i?'pending':'Two public formats'
    writeFileSync(join(root,path),text)
    const hash=createHash('sha256').update(text).digest('hex')
    return {path,text,seq:i+1,hash,id:'ev-'+(i+1)+'-'+hash.slice(0,12)}
  })
  const items=['a','b','c'].map(id=>{
    const writes=[id+'.js',...(id==='c'?[]:[id+'.json'])]
    return {id,writes,goal:'Implement '+id,acceptance:'Check the '+id+' output',evidencePaths:['spec.md',...writes]}
  })
  const t={root,dir,reads,task:'Read two formats',current:()=>true,pool:capacityPool(1),rootId:'components',publications:publicationIndex()}
  let stats
  return {t,items,select:rows=>selectWave(t,rows,reads.map(r=>r.id),s=>stats=s),metrics:()=>stats}
}
test('wider discovery binds all compatible components in native order with an exact multi-output scope',async()=>{
  const {items:[a,b,c],select,metrics,t}=fixture()
  a.writes.reverse()
  const report=await readReport([{type:'block-end',block:{type:'text',text:JSON.stringify({items:[c,a,b]})}},
    {type:'finish',reason:{kind:'stop'}}],new AbortController().signal,()=>{})
  const offer=await select(report)
  // Controller serializes the admitted set in canonical ID order.
  assert.deepEqual(offer.reply.items.map(i=>i.id),['a','b','c'])
  assert.deepEqual(metrics().selected,[0,1,2])
  assert.equal(metrics().safeWidth,3)
  t.maxSubtasks=2
  assert.deepEqual((await select(report)).reply.items.map(i=>i.id),['a','c'])
  assert.deepEqual(metrics().selected,[0,1])
  checkScope('Implement a.js and a.json',a.writes)
  assert.throws(()=>checkScope('Modify a.js and b.json',a.writes),/outside/)
})
test('one missing read blocks the whole component and never widens another item',async()=>{
  const {items:[a,b,c],select}=fixture()
  a.evidencePaths.pop()
  await assert.rejects(select([a,b]),/cite existing output/)
  assert.deepEqual((await select([a,b,c])).reply.items.map(i=>i.id),['b','c'])
})
test('the host skips incompatible pairs and does not fork a lone item',async()=>{
  const {items:[a,b,c],select}=fixture()
  b.evidencePaths.push('a.json')
  assert.equal((await select([a,b])).reply.status,'serial')
  assert.deepEqual((await select([a,b,c])).reply.items.map(i=>i.id),['a','c'])
  assert.equal((await select([b])).reply.status,'serial')
  await assert.rejects(select([a,a]),/Duplicate/)
})
test('publication blocks reissue even under new IDs and releases on fresh failure or changed input',async()=>{
  const {items:[a,b,c],t,select,metrics}=fixture()
  const u={items:[{writes:a.writes,readPaths:a.evidencePaths}],base:new Map(t.reads.map(r=>[r.path,r.text]))}
  const prior=publicationIndex()
  for(const index of [prior,t.publications])index.record(u,'a.js','pending')
  a.id='renamed'
  assert.equal((await select([a,b])).reply.status,'serial')
  assert.equal(metrics().duplicates,1)
  assert.deepEqual((await select([a,b,c])).reply.items.map(i=>i.id),['b','c'])
  t.publications.failed()
  assert.equal((await select([a,b])).reply.status,'offered')
  writeFileSync(join(t.root,'spec.md'),'Updated')
  assert.equal(prior.duplicate(t.root,a.writes,a.evidencePaths),false)
  assert.equal(prior.duplicate(t.root,a.writes,a.writes),true)
})
test('a changed companion file invalidates an existing Offer before a repair can issue',async()=>{
  const {items,t,select}=fixture()
  const offer=await select(items)
  writeFileSync(join(t.root,'a.json'),'{}')
  assert.throws(offer.validate,/Workspace changed/)
  assert.equal((await t.pool.capacity()).availableWaves,1)
})
test('format check catches invalid second output and rechecks the repaired file before Join',async()=>{
  const {items,select}=fixture()
  const p=await select(items)
  let repairs=0
  const unit=p.start({decision:{offerId:p.reply.offerId,accept:true,reason:'required',
    plan:p.reply.items.map(i=>({itemId:i.id,task:'Implement '+i.id,inputs:{}}))},
    route:{provider:'test',model:'test'},timeoutMs:4000,async *stream(opts){
      const item=JSON.parse(opts.messages[0].content[0].text)
      if(item.repair)repairs++
      const files=item.writes.map(path=>({path,text:path==='a.json'&&!item.repair?'invalid':'{}'}))
      yield {type:'block-end',block:{type:'text',text:JSON.stringify({files,summary:'finished',issues:[]})}}
      yield {type:'usage',usage:{inputTokens:1,outputTokens:1}}
      yield {type:'finish',reason:{kind:'stop'}}
    }})
  const result=await unit.result
  assert.equal(result.status,'joined',result.reason)
  assert.equal(repairs,1)
  assert.equal(result.artifacts.length,5)
  assert.ok(result.artifacts.every(f=>f.text==='{}'))
})
const wide=()=>Array.from({length:8},(_,i)=>({id:'piece'+i,writes:['piece'+i+'.js'],
  goal:'Implement piece '+i,acceptance:'Test piece '+i,evidencePaths:['spec.md']}))
test('issue eight concurrent items, reserve every slot and join all outputs',async()=>{
  const {t,select}=fixture()
  const p=await select(wide())
  assert.equal(p.reply.width,8,JSON.stringify(p.reply))
  let active=0,peak=0
  const unit=p.start({decision:{offerId:p.reply.offerId,accept:true,reason:'required',
    plan:p.reply.items.map(i=>({itemId:i.id,task:'Implement '+i.id,inputs:{}}))},
    route:{provider:'test',model:'test'},timeoutMs:4000,async *stream(opts){
      const item=JSON.parse(opts.messages[0].content[0].text)
      peak=Math.max(peak,++active)
      await new Promise(r=>setTimeout(r,45))
      active--
      const files=item.writes.map(path=>({path,text:'// '+item.id}))
      yield {type:'block-end',block:{type:'text',text:JSON.stringify({files,summary:'finished',issues:[]})}}
      yield {type:'usage',usage:{inputTokens:1,outputTokens:1}}
      yield {type:'finish',reason:{kind:'stop'}}
    }})
  assert.equal((await t.pool.capacity()).availableSlots,0)
  const result=await unit.result
  assert.equal(result.status,'joined',result.reason)
  assert.equal(result.artifacts.length,8)
  assert.equal(peak,8)
  assert.equal((await t.pool.capacity()).availableSlots,8)
})
test('admission checks nonadjacent conflicts, slot limits and configured subtask limit',async()=>{
  const {t,select,metrics}=fixture()
  const items=wide()
  items[7].writes=items[0].writes
  t.pool=capacityPool(2,8)
  const release=t.pool.acquire(3)
  assert.equal((await select(items)).reply.width,5)
  assert.equal(metrics().safeWidth,7)
  release()
  t.maxSubtasks=4
  assert.equal((await select(items)).reply.width,4)
  const busy=t.pool.acquire(7)
  assert.equal((await select(items)).reply.status,'serial')
  busy()
  assert.throws(()=>t.pool.acquire(9),/capacity/)
})

test('a complete cited bundle can exceed one file without dropping any evidence at offer or fork',async()=>{
  const {t,items,select}=fixture()
  for(const [i,text] of ['A'.repeat(11000),'规'.repeat(3900)].entries()){
    const path='example'+i+'.md',hash=createHash('sha256').update(text).digest('hex')
    writeFileSync(join(t.root,path),text)
    t.reads.push({path,text,seq:t.reads.length+1,hash,id:'ev-'+(t.reads.length+1)+'-'+hash.slice(0,12)})
    items[0].evidencePaths.push(path)
  }
  const offer=await select(items)
  assert.equal(offer.reply.width,3)
  const seen=[]
  const run=offer.start({decision:{offerId:offer.reply.offerId,accept:true,reason:'required',
    plan:offer.reply.items.map(i=>({itemId:i.id,task:'Implement '+i.id,inputs:{}}))},
    route:{provider:'test',model:'test'},timeoutMs:4000,async *stream(opts){
      const order=JSON.parse(opts.messages[0].content[0].text)
      if(order.id==='a')seen.push(...order.inputs)
      yield {type:'block-end',block:{type:'text',text:JSON.stringify({files:order.writes.map(path=>({path,text:'{}'})),summary:'ok',issues:[]})}}
      yield {type:'usage',usage:{inputTokens:1,outputTokens:1}}
      yield {type:'finish',reason:{kind:'stop'}}
    }})
  assert.equal((await run.result).status,'joined')
  assert.ok(Buffer.byteLength(JSON.stringify(seen))>16384)
  assert.deepEqual(seen.map(i=>i.path).sort(),[...items[0].evidencePaths].sort())
  for(const i of seen)assert.equal(i.text,t.reads.find(r=>r.path===i.path).text)
})

test('full reads remain byte-limited per file, including UTF-8 multibyte text',()=>{
  const root=tmp(),path=join(root,'limit.md')
  function read(text){
    writeFileSync(path,text)
    return observed(root,{seq:1,data:{meta:{path,lines:[{number:1,text}]},
      message:{content:[{type:'text',text:'\n1: '+text+'\n'}]}}})
  }
  const full='界'.repeat(5461)+'a'
  assert.equal(Buffer.byteLength(full),16384)
  assert.equal(read(full).text,full)
  assert.equal(read(full+'b'),undefined)
})

test('documented runtime data in a plan never expands or replaces source ownership',()=>{
  const item={writes:['summary.py'],acceptance:'summary.json contains the counts',readPaths:['spec.md']}
  const spec=new Map([['spec.md','Program emits output/summary.json']])
  const plan=(text,items=[item],base=spec)=>checkPlanScope(text,item,items,base)
  plan('Implement summary.py to read input.json, write output/summary.json with counts.')
  plan('Read input.json, write summary.json with counts.')
  for(const text of ['Write other/summary.json','Change summary.json','Write another.py','Edit spec.md','Write ../summary.json'])
    assert.throws(()=>plan(text),/outside/)
  assert.throws(()=>plan('Write summary.json',[item,{writes:['summary.json']}]),/outside/)
  assert.throws(()=>plan('Write summary.json',[item],new Map()),/outside/)
  assert.deepEqual(item.writes,['summary.py'])
})

test('invalid JSON gets a single file-block retry and the whole wave can join',async()=>{
  const {items,select}=fixture()
  const p=await select(items)
  const sent=[]
  const u=p.start({decision:{offerId:p.reply.offerId,accept:true,reason:'required',
    plan:p.reply.items.map(i=>({itemId:i.id,task:'Implement '+i.id,inputs:{}}))},
    route:{provider:'test',model:'test'},timeoutMs:4000,async *stream(opts){
      const o=JSON.parse(opts.messages[0].content[0].text)
      sent.push(o.id)
      let text=JSON.stringify({summary:'ok',files:o.writes.map(path=>({path,text:'{}'})),issues:[]})
      if(o.id==='a'){
        if(!o.repair)text='{"summary":"invalid\njson"}'
        else {
          assert.equal(o.repair.rejection.code,'EU_INVALID_JSON')
          assert.match(opts.system,/<<<FILE/)
          text=['{"summary":"fixed","issues":[]}',...o.writes.map(path=>'<<<FILE '+path+'>>>\n{}\n<<<END>>>')].join('\n')
        }
      }
      yield {type:'block-end',block:{type:'text',text}}
      yield {type:'usage',usage:{inputTokens:1,outputTokens:1}}
      yield {type:'finish',reason:{kind:'stop'}}
    }})
  const result=await u.result
  assert.equal(result.status,'joined',result.reason)
  assert.equal(result.artifacts.length,5)
  assert.deepEqual(sent.sort(),['a','a','b','c'])
})

test('retry cannot add, omit or duplicate files or recover incomplete data',()=>{
  const o={writes:['a.js'],repair:{rejection:{code:'EU_INVALID_JSON'}}}
  const block='{"summary":"ok","issues":[]}\n<<<FILE a.js>>>\nlet x = "a";\n<<<END>>>'
  assert.equal(decodeItem(block,o).files[0].text,'let x = "a";\n')
  assert.throws(()=>decodeItem(block,{writes:o.writes}))
  for(const s of [block+'\nprose',block+block,block.slice(0,-2),block.replace('a.js','b.js'),
    block.replace('let x','<<<FILE b.js>>>\nlet x'),block.replace('"issues"', '"issues":[],"issues"'),
    '{"files":[],"files":[]}', 'prefix {"files":[]}'])assert.throws(()=>decodeItem(s,o))
  const body='{"summary":"ok","issues":[],"files":[{"path":"a.js","text":"a,}"}],}'
  assert.equal(decodeItem('\x60\x60\x60json\n'+body+'\n\x60\x60\x60',{}).files[0].text,'a,}')
})
