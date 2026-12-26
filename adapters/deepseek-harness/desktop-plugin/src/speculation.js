import {decodeObject} from './wire.js'
import {ensure} from './core/execution-unit.mjs'
import {prepareControl} from './core/control-input.mjs'
import {discoverySchema} from './tools.js'
import {checkItems} from './planning.js'

// Do not let an adapter ignoring cancellation keep the native loop waiting.
export function untilAbort(promise,signal){
  return new Promise((resolve,reject)=>{
    const stop=()=>reject(signal.reason)
    if(signal.aborted)stop()
    else signal.addEventListener('abort',stop,{once:true})
    Promise.resolve(promise).then(resolve,reject).finally(()=>signal.removeEventListener('abort',stop))
  })
}

export async function readReport(stream,signal,record,normalized=()=>{}){
  let result,terminal=false,size=0
  for await(const c of stream){
    signal.throwIfAborted()
    ensure(!terminal,'Unexpected control trailer')
    if(c.type==='usage')record(c.usage)
    if(c.type==='text-delta')size+=Buffer.byteLength(c.text)
    ensure(size<=32768&&c.type!=='tool-call-delta'&&c.blockType!=='tool-call','Invalid control stream')
    if(c.type==='block-end'&&c.block.type!=='reasoning'){
      ensure(c.block.type==='text'&&result===undefined&&Buffer.byteLength(c.block.text)<=32768,'Invalid control response')
      result=c.block.text
    }
    if(c.type==='finish'){
      ensure(c.reason.kind==='stop','Unsuccessful control request')
      terminal=true
    }
  }
  ensure(terminal&&result,'Incomplete control response')
  const obj=decodeObject(result,normalized)
  const parsed=prepareControl('sp_report_frontier',obj,discoverySchema,[])
  // Missing or mistyped writes otherwise produce only a generic schema error.
  if(!parsed.valid&&Array.isArray(obj.items)&&obj.items.length<=8&&
    obj.items.every(i=>typeof i?.goal==='string'&&typeof i.acceptance==='string'))checkItems(obj.items)
  ensure(parsed.valid&&!parsed.recovered&&parsed.input.items.length<=8,'Invalid frontier schema')
  return parsed.input.items
}

// No chunks reach the host's AssistantStreamAttempt (or its tool dispatcher) until authorization.
async function buffer(stream,request,signal,record,progress){
  const chunks=[],blocks=[],open=new Set()
  let bytes=0,done=false,terminal
  for await(const c of stream){
    signal.throwIfAborted()
    bytes+=Buffer.byteLength(JSON.stringify(c))
    ensure(!done&&bytes<=2*1024*1024&&chunks.length<32768,'Oversized or trailing shadow stream')
    if((c.type==='text-delta'&&c.text)||(c.type==='tool-call-delta'&&c.argumentsDelta)||
        (c.type==='reasoning-delta'&&c.text)||c.type==='block-end')progress()
    if(c.type==='usage')record(c.usage)
    if(c.type==='block-start')open.add(c.index)
    if(c.type==='block-end'){
      ensure(open.delete(c.index)&&c.block,'Unbalanced shadow stream')
      blocks.push(c.block)
    }
    if(c.type==='finish'){
      terminal=c.reason?.kind
      ensure(terminal==='stop'||terminal==='tool-calls','Shadow did not finish normally')
      done=true
    }
    chunks.push(c)
  }
  ensure(done&&!open.size&&blocks.length,'Incomplete shadow')
  const allowed=new Set(request.tools?.map(t=>t.name))
  const ids=new Set(request.messages.flatMap(m=>m.content.filter(b=>b.type==='tool-call').map(b=>b.id)))
  const calls=[]
  for(const b of blocks){
    if(b.type!=='tool-call'){
      ensure(['text','reasoning'].includes(b.type),'Unknown shadow block')
      continue
    }
    ensure(b.id&&!ids.has(b.id)&&allowed.has(b.name)&&!b.name.startsWith('sp_'),'Unbound shadow tool')
    ids.add(b.id)
    const args=JSON.parse(b.arguments)
    ensure(args&&typeof args==='object'&&!Array.isArray(args),'Invalid shadow tool input')
    calls.push(b.name)
  }
  ensure(terminal!=='tool-calls'||calls.length,'Missing shadow tool call')
  ensure(calls.length||blocks.some(b=>b.type==='text'&&b.text.trim()),'Empty shadow response')
  return {chunks,calls}
}

export function speculate({dispatch,request,signal,timeoutMs,record,idleMs=15000}){
  const cancel=new AbortController()
  const stop=AbortSignal.any([signal,cancel.signal])
  let timer=setTimeout(()=>cancel.abort(),timeoutMs)
  let promoted=false,done=false,idle=false,last=performance.now()
  function arm(){
    clearTimeout(timer)
    timer=setTimeout(()=>{
      const left=idleMs-(performance.now()-last)
      if(left>0)return arm()
      idle=true
      cancel.abort()
    },Math.max(1,Math.ceil(idleMs-(performance.now()-last))))
  }
  // A committed serial request keeps its existing stream. The host turn
  // controls cancellation; a stalled stream cannot hold the loop indefinitely.
  const job=Promise.resolve().then(()=>buffer(dispatch({...request,signal:stop}),request,stop,record,
    ()=>{last=performance.now()}))
  const settled=untilAbort(job,stop).catch(()=>null).finally(()=>{done=true;clearTimeout(timer)})
  return {settled,cancel:()=>cancel.abort(),get idle(){return idle},
    promote(){
      if(done||promoted||stop.aborted)return false
      promoted=true
      arm()
      return true
    }}
}
