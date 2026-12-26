// Only complete reads attested by the desktop host enter this index. The
// classification mirrors classifier_state_memory and g1_discovery in SemPU.
import {posix} from 'node:path'

export function readKind(path=''){
  const file=posix.basename(path).toLowerCase()
  if(/^(task|spec|requirements|instructions)\.md$|^readme/.test(file))return 'spec'
  if(/(^|[-_])(contracts?|schemas?|interfaces?|protocols?|manifest)([-_.]|$)/.test(file))return 'contract'
  if(/^check(_module)?\.py$/.test(file))return 'check'
  if(/(^|\/)(inputs?|data|dataset|fixtures?)\//i.test(path)||/\.(jsonl?|ya?ml|csv|tsv)$/.test(file))return 'data'
  return 'source'
}

function relativePath(s){
  return typeof s==='string'&&s.length<=256&&!/[:\\\0]/.test(s)&&
    s.split('/').every(part=>part&&part!=='.'&&part!=='..')
}

function interfaceOf(row){
  if(row.kind!=='contract')return
  let value
  try{value=JSON.parse(row.text)}catch{return}
  if(!value||typeof value!=='object')return
  const inputs=value.inputs??[value.input]
  if(!Array.isArray(inputs)||!inputs.every(relativePath)||!relativePath(value.output)||
     typeof (value.name||value.operation)!=='string')return
  return {id:row.id,path:row.path,name:String(value.name??'').slice(0,120),
    operation:String(value.operation??'').slice(0,160),inputs,output:value.output}
}

export function discoveryState(task,reads,facts){
  const delta_evidence=reads.map(({id,path,text})=>({id,path,text,kind:readKind(path)}))
  const interfaces=delta_evidence.map(interfaceOf).filter(Boolean)
  return {task,delta_evidence,runtime_current_state:{facts:structuredClone(facts),interfaces}}
}

// Filtering the wire view cannot grant authority to omitted receipts via
// their entries in the interface index. Preserve observation order for H3.
export function projectReads(state,rows){
  const runtime={...state.runtime_current_state}
  if(runtime.interfaces){
    const ids=new Set(rows.map(r=>r.id))
    runtime.interfaces=runtime.interfaces.filter(i=>ids.has(i.id))
  }
  return {...state,delta_evidence:rows,runtime_current_state:runtime}
}

// Only during a rebuild. Prefer complete specifications and contracts over
// old implementation text. Do not bind an EU to a truncated file.
export function fitReads(state,available){
  const interfaces=new Map(state.runtime_current_state.interfaces?.map(i=>[i.id,i]))
  const rank={spec:0,contract:1,source:2,check:3,data:4}
  const tier=row=>rank[readKind(row.path)]??2
  const rows=state.delta_evidence
  const selected=new Set()
  let indexed=0
  for(const row of [...rows].reverse().sort((a,b)=>tier(a)-tier(b))){
    const item=interfaces.get(row.id)
    const size=JSON.stringify(row).length+Number(selected.size>0)+
      (item?JSON.stringify(item).length+Number(indexed>0):0)
    if(size>available)continue
    selected.add(row.id)
    available-=size
    if(item)indexed++
  }
  return projectReads(state,rows.filter(row=>selected.has(row.id)))
}
