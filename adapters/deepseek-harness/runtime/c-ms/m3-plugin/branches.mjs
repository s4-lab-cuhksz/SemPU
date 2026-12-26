// Opt-in SP execution backend; one durable namespace per frozen study.
import {randomUUID} from 'node:crypto'
import {DatabaseSync} from 'node:sqlite'
import {bounded,compare,digest,ensure,runExecutionUnit,stamp} from './execution-unit.mjs'

function filePath(p) {
  return bounded(p,256) && p.split('/').every(s=>
    /^[A-Za-z0-9_-][A-Za-z0-9_.-]*$/.test(s) && !s.endsWith('.') &&
    !/^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)/i.test(s))
}
const overlap=(a,b)=>a===b || a.startsWith(b+'/') || b.startsWith(a+'/')
function shortList(values,max=12) {
  ensure(Array.isArray(values) && values.length<=max && values.every(v=>bounded(v,512)&&v.trim()),'Invalid checkpoint notes or obligations')
  return [...values]
}
export function contracts(plan,checkers){
  ensure(plan?.status==='accepted' && bounded(plan.offerId,256) && plan.offerId.trim() &&
    Number.isSafeInteger(plan.revision) && plan.revision>=0,'Expected a host-accepted versioned Offer')
  ensure(bounded(plan.checkpoint?.revision,256) && plan.checkpoint.revision.trim(),'Missing parent checkpoint')
  const checkpoint={revision:plan.checkpoint.revision,facts:shortList(plan.checkpoint.facts)}
  ensure(Array.isArray(plan.items) && plan.items.length>=1 && plan.items.length<=4,'Invalid number of branches')
  const orders=plan.items.map(i=>{
    ensure(bounded(i.id,128) && i.id.trim() && bounded(i.goal,2048) && i.goal.trim(),'Invalid item')
    ensure(Array.isArray(i.inputs) && Array.isArray(i.writes),'Missing declared inputs or outputs')
    const inputs=i.inputs.map(({path,text})=>{
      ensure(filePath(path) && bounded(text,16384),'Invalid frozen input')
      return {path,text}
    }).sort((a,b)=>compare(a.path,b.path))
    const writes=[...i.writes].sort(compare)
    ensure(writes.every(filePath) && new Set(inputs.map(f=>f.path)).size===inputs.length &&
      new Set(writes).size===writes.length,'Invalid or repeated path')
    ensure(Array.isArray(i.checks) && i.checks.length>0 && i.checks.length<=12 &&
      new Set(i.checks.map(c=>c.id)).size===i.checks.length,'Missing or duplicate local checks')
    const checks=i.checks.map(c=>{
      const def=checkers.get(c.id)
      ensure(def && typeof def.run==='function' && bounded(def.version,128) && def.version.length &&
        bounded(JSON.stringify(c.input),4096),'Missing versioned checker or frozen case')
      return {id:c.id,version:def.version,input:structuredClone(c.input)}
    })
    ensure(i.acceptance===undefined || (bounded(i.acceptance,2048) && i.acceptance.trim()),'Invalid acceptance conditions')
    const order={id:i.id,goal:i.goal,...(i.acceptance?{acceptance:i.acceptance}:{}),inputs,writes,checks,deferred:shortList(i.deferred??[])}
    ensure(Buffer.byteLength(JSON.stringify({...order,checkpoint}))<=16384,'Branch input exceeds compact envelope')
    return order
  })
  ensure(new Set(orders.map(o=>o.id)).size===orders.length,'Repeated item')
  const owned=orders.flatMap(o=>o.writes.map(p=>({p:p.toLowerCase(),id:o.id})))
  for(const [n,a] of owned.entries()){
    ensure(!owned.slice(n+1).some(b=>overlap(a.p,b.p)),'Overlapping ownership')
    ensure(!orders.some(o=>o.id!==a.id && o.inputs.some(f=>overlap(a.p,f.path.toLowerCase()))),'Sibling dependency in independent wave')
  }
  return {checkpoint,orders}
}

function matchesBase(orders,files){
  ensure(files instanceof Map,'Expected a synchronous host snapshot')
  for(const o of orders){
    for(const f of o.inputs)if(files.get(f.path)!==f.text)return false
    for(const p of o.writes)if(files.has(p) && !o.inputs.some(f=>f.path===p))return false
  }
  return true
}

export function semanticBranches({database,task,root,route,llm,localChecks,verify,signal,maxLocalRepairs=1,admit,allowPartial=false}){
  ensure(task && root && route?.provider && route?.model && route.reasoningEffort==='off' &&
    typeof llm?.stream==='function' && localChecks instanceof Map && typeof verify==='function' &&
    Number.isInteger(maxLocalRepairs) && maxLocalRepairs>=0 && maxLocalRepairs<=1,'Incomplete EU host binding')
  localChecks=new Map([...localChecks].map(([id,def])=>[id,Object.freeze({version:def.version,run:def.run.bind(def)})]))
  route=Object.freeze({provider:route.provider,model:route.model,reasoningEffort:route.reasoningEffort})
  // Separate schema from earlier one-shot branch prototype.
  const db=new DatabaseSync(database)
  db.exec(`PRAGMA busy_timeout=5000;
    CREATE TABLE IF NOT EXISTS eu_waves(id TEXT PRIMARY KEY,task TEXT,root TEXT,binding TEXT,plan TEXT,joined TEXT,applied INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS eu_branches(id TEXT PRIMARY KEY,wave TEXT,item TEXT,state TEXT,result TEXT);
    CREATE TABLE IF NOT EXISTS eu_events(seq INTEGER PRIMARY KEY,branch TEXT,kind TEXT,time INTEGER,data TEXT);`)
  const pending=new Map()
  const atomic=fn=>{
    db.exec('BEGIN IMMEDIATE')
    try{const value=fn();db.exec('COMMIT');return value}catch(e){db.exec('ROLLBACK');throw e}
  }
  const event=(id,kind,data)=>db.prepare('INSERT INTO eu_events(branch,kind,time,data) VALUES(?,?,?,?)')
    .run(id,kind,Date.now(),JSON.stringify(data))
  const list=wave=>db.prepare('SELECT * FROM eu_branches WHERE wave=? ORDER BY rowid').all(wave)
  function read(wave){
    const w=db.prepare('SELECT * FROM eu_waves WHERE id=? AND task=? AND root=?').get(wave,task,root)
    ensure(w,'Unknown wave for this parent')
    return w
  }
  const events=id=>db.prepare('SELECT seq,kind,time,data FROM eu_events WHERE branch=? ORDER BY seq').all(id)
    .map(e=>({...e,data:JSON.parse(e.data)}))
  function outcomes(wave){
    return list(wave).map(b=>{
      const log=events(b.id),usage=log.filter(e=>e.kind==='model-usage')
      return {id:b.id,item:b.item,state:b.state,
        ...(b.state==='failed'?JSON.parse(b.result):{}),
        recordedRequests:log.filter(e=>e.kind==='model-intent').length,
        usageReceipts:usage.length,inputTokensKnown:usage.reduce((n,e)=>n+e.data.usage.inputTokens,0),
        outputTokensKnown:usage.reduce((n,e)=>n+e.data.usage.outputTokens,0)}
    })
  }
  async function execute(id,order){
    try{
      if(admit){
        await Promise.resolve()
        signal?.throwIfAborted()
        await admit(id,order.id)
      }
      const result=await runExecutionUnit({llm,route:{provider:route.provider,model:route.model,reasoningEffort:route.reasoningEffort},
        signal,order:{...order,executionUnit:id},checkers:localChecks,maxRepairs:maxLocalRepairs,event:(kind,value)=>event(id,kind,value)})
      db.prepare("UPDATE eu_branches SET state='returned',result=? WHERE id=?").run(JSON.stringify(result),id)
    }catch(e){
      const reason=String(e.message).slice(0,300)
      const failure={reason,...(e.code==='EU_INVALID_JSON'?{code:e.code}:{})}
      atomic(()=>{event(id,'failed',failure);db.prepare("UPDATE eu_branches SET state='failed',result=? WHERE id=?").run(JSON.stringify(failure),id)})
    }
  }
  function fork(plan,currentFiles){
    const {orders,checkpoint}=contracts(plan,localChecks)
    const wave=digest([task,root,plan.offerId,plan.revision])
    const binding=digest([route.provider,route.model,route.reasoningEffort,maxLocalRepairs,checkpoint,orders])
    const fresh=atomic(()=>{
      const old=db.prepare('SELECT binding FROM eu_waves WHERE id=?').get(wave)
      if(old){ensure(old.binding===binding,'Offer changed after dispatch');return false}
      const snapshot=currentFiles()
      ensure(matchesBase(orders,snapshot),'Checkpoint inputs differ from workspace')
      checkpoint.digest=digest([task,root,checkpoint.revision,checkpoint.facts,stamp(snapshot)])
      const count=db.prepare('SELECT count(*) AS n FROM eu_branches b JOIN eu_waves w ON w.id=b.wave WHERE w.task=?').get(task).n
      ensure(count+orders.length<=4,'Cumulative branch limit reached')
      db.prepare('INSERT INTO eu_waves(id,task,root,binding,plan) VALUES(?,?,?,?,?)')
        .run(wave,task,root,binding,JSON.stringify({checkpoint,orders}))
      for(const o of orders){
        const id=randomUUID()
        db.prepare("INSERT INTO eu_branches VALUES(?,?,?,'started',NULL)").run(id,wave,o.id)
        event(id,'fork',{checkpoint:checkpoint.digest,item:o.id})
      }
      return true
    })
    if(fresh){
      const running=Promise.all(list(wave).map((b,i)=>execute(b.id,{...orders[i],checkpoint})))
      pending.set(wave,running)
      running.then(()=>pending.delete(wave),()=>pending.delete(wave))
    }
    return {wave,branches:list(wave).map(b=>({id:b.id,item:b.item,state:b.state})),nativeTeamChildren:0}
  }
  async function join(wave,currentFiles){
    read(wave)
    if(pending.has(wave))await pending.get(wave)
    return atomic(()=>{
      const w=read(wave)
      if(w.joined)return JSON.parse(w.joined)
      const rows=list(wave)
      if(rows.some(b=>b.state==='started'))return {status:'pending-or-interrupted',outcomes:outcomes(wave)}
      const failed=rows.filter(b=>b.state!=='returned')
      if(failed.length && (!allowPartial || failed.length===rows.length))return {status:'partial',outcomes:outcomes(wave)}
      const {orders}=JSON.parse(w.plan),files=currentFiles()
      const kept=rows.filter(b=>b.state==='returned' && matchesBase(orders.filter(o=>o.id===b.item),files))
      if(!kept.length || (!allowPartial && kept.length!==rows.length))return {status:'stale-base',outcomes:outcomes(wave)}
      const deliveries=kept.map(row=>JSON.parse(row.result))
      const artifacts=deliveries.flatMap(d=>d.files)
      const summaries=deliveries.map((d,i)=>({item:kept[i].item,text:d.summary,checks:d.checks,deferred:d.deferred,
        issues:d.issues.map((text,n)=>({id:kept[i].id+'/issue/'+(n+1),text}))}))
      const receipt={status:kept.length===rows.length?'joined':'partial-joined',wave,artifacts,summaries,patchDigest:digest(artifacts),rootValidation:'pending'}
      for(const row of kept){
        event(row.id,'retired',{wave,kind:'logical'})
        db.prepare("UPDATE eu_branches SET state='retired' WHERE id=?").run(row.id)
      }
      db.prepare('UPDATE eu_waves SET joined=? WHERE id=?').run(JSON.stringify(receipt),wave)
      return receipt
    })
  }
  // commit must compare the supplied snapshot digest and atomically publish
  // all files. Its durable wave key permits recovery after host commit/DB crash.
  function apply(wave,host){
    const w=read(wave)
    ensure(w.joined,'Join required')
    const r=JSON.parse(w.joined)
    if(!host.hasReceipt(wave,r.patchDigest)){
      const files=host.snapshot()
      const adopted=new Set(r.summaries.map(s=>s.item))
      if(!matchesBase(JSON.parse(w.plan).orders.filter(o=>adopted.has(o.id)),files))return {status:'stale-base'}
      if(host.commit(wave,r.patchDigest,stamp(files),structuredClone(r.artifacts))!==true)return {status:'commit-conflict'}
      ensure(host.hasReceipt(wave,r.patchDigest),'Missing host commit receipt')
    }
    db.prepare('UPDATE eu_waves SET applied=1 WHERE id=?').run(wave)
    return {status:'applied',wave,patchDigest:r.patchDigest}
  }
  async function verifyRoot(wave,host){
    const w=read(wave)
    ensure(w.applied,'Parent integration required')
    const r=JSON.parse(w.joined)
    ensure(host.hasReceipt(wave,r.patchDigest),'Missing parent lineage')
    const files=host.snapshot(),base=stamp(files)
    const obligations=new Set(r.summaries.flatMap(s=>[...s.deferred,...s.issues.map(i=>i.id)]))
    const verdict=await verify(new Map(files),r.summaries,signal)
    ensure(typeof verdict?.passed==='boolean' && bounded(verdict.detail,2048),'Invalid root-check result')
    if(stamp(host.snapshot())!==base)return {status:'stale-root-check'}
    const checked=shortList(verdict.checked??[],96),missing=[...obligations].filter(id=>!checked.includes(id))
    const status=!verdict.passed?'root-check-failed':missing.length?'root-check-incomplete':'root-verified'
    const receipt={status,base,detail:verdict.detail,checked,missing}
    event(wave,'root-check',receipt)
    return receipt
  }
  return {fork,join,apply,verifyRoot,ready(wave){read(wave);return !pending.has(wave) && list(wave).every(b=>b.state!=='started')},audit(wave){read(wave);return {outcomes:outcomes(wave),root:events(wave),
    branches:list(wave).map(b=>({id:b.id,events:events(b.id)}))}},
    async dispose(){await Promise.allSettled(pending.values());db.close()}}
}
