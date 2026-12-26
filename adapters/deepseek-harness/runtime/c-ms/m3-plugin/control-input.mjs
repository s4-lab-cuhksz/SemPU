// The provider transcript is immutable. Only this validated tool invocation may change.
export const ERROR_LIMIT = 20
const report = 'sp_report_frontier'
const decide = 'sp_decide_offer'
const own = (o,k) => Object.hasOwn(o,k)
const object = v => v !== null && typeof v === 'object' && !Array.isArray(v)

// JSON.parse alone silently accepts repeated keys. After parsing syntax, walk the
// token boundaries, checking names (including escaped names) before any repair.
function parseEnvelope(text) {
  if (Buffer.byteLength(text)>32768) throw Error('size')
  const value=JSON.parse(text), stack=[]
  for(const m of text.matchAll(/"(?:\\.|[^"\\])*"|[{}\[\]]/gu)){
    const token=m[0]
    if(token==='{' || token==='['){
      if(stack.length>=32)throw Error('depth')
      stack.push(token==='{'?new Set():null)
    } else if(token==='}' || token===']')stack.pop()
    else if(stack.at(-1) && /^\s*:/u.test(text.slice(m.index+token.length))){
      const key=JSON.parse(token), keys=stack.at(-1)
      if(keys.has(key))throw Error('duplicate')
      keys.add(key)
    }
  }
  return value
}

// Validate the vocabulary used by the actual two host definitions. The live
// candidate controller still owns evidence, paths, identities and independence.
function invalid(schema,v,path) {
  if (!schema || !Object.keys(schema).length)return null
  const t=Array.isArray(v)?'array':v===null?'null':typeof v
  if(schema.type && !(schema.type==='integer'?Number.isSafeInteger(v):t===schema.type))return path+'.type'
  if(schema.enum && !schema.enum.includes(v))return path+'.enum'
  if(t==='string'){
    const length=Array.from(v).length
    if(length<(schema.minLength??0)||length>(schema.maxLength??Infinity))return path+'.length'
    if(schema.pattern&&!new RegExp(schema.pattern,'u').test(v))return path+'.pattern'
  }
  if(t==='number' && (!Number.isFinite(v)||v<(schema.minimum??-Infinity)||v>(schema.maximum??Infinity)))
    return path+'.range'
  if(schema.type==='array'){
    if(v.length>(schema.maxItems??Infinity)||v.length<(schema.minItems??0))return path+'.length'
    for(const x of v){const err=invalid(schema.items,x,path+'[]');if(err)return err}
  }
  if(schema.type==='object'){
    for(const k of schema.required??[])if(!own(v,k))return path+'.'+k+'.required'
    for(const k of Object.keys(v)){
      if(!own(schema.properties??{},k)){if(schema.additionalProperties===false)return path+'.extra';continue}
      const err=invalid(schema.properties[k],v[k],path+'.'+k);if(err)return err
    }
  }
  return null
}

export function prepareControl(name,raw,schema,ids) {
  if(!object(raw))return {error:'arguments.type'}
  let input=raw, recovered=false
  const field=name===report?'items':'plan'
  if(typeof raw[field]==='string'){
    if(name!==report || own(raw,'reason'))return {error:field+'.type'}
    try {
      const o=parseEnvelope('{"items":'+raw.items.trimStart())
      if(!object(o)||Object.keys(o).length!==2||!own(o,'reason')||typeof o.reason!=='string'||
          !Array.isArray(o.items)||o.items.length!==2||!o.items.every(x=>object(x)&&ids.includes(x.id))||
          new Set(o.items.map(x=>x.id)).size!==2)throw Error('shape')
      input={...raw,items:o.items,reason:o.reason}; recovered=true
    } catch {return {error:'items.type'}}
  }
  const err=invalid(schema,input,'args')
  return {input,error:err??(recovered?'items.type':null),encodingError:recovered?'items.type':null,
    valid:!err,recovered:recovered&&!err}
}

export function argumentBudgetMethods(journal) {
  const used=(s,tool)=>Object.values(s.argumentErrors?.[tool]??{}).some(ids=>ids.length>=ERROR_LIMIT)
  return {
    blocked:(tool,state)=>used(state??journal.read(),tool),
    record(tool,kind,callId){
      if(![report,decide].includes(tool)||typeof callId!=='string'||!callId || !/^[\w.\[\]-]{1,128}$/u.test(kind))
        throw Error('Missing host argument-error identity')
      return journal.change(s=>{
        s.argumentErrors??={};const errors=s.argumentErrors[tool]??={}
        const ids=errors[kind]??=[]
        if(ids.includes(callId)||used(s,tool))return {value:ids.length,save:false}
        ids.push(callId)
        return {value:ids.length}
      })
    }
  }
}

export async function runControl(name,args,exec,controller,targets,schemaFor,binding,invoke){
  if(name!==report && name!==decide)return invoke(args,exec)
  const budget=controller.argumentBudget
  const stop=()=>({status:'serial',reason:'argument-error-limit',tool:name,limit:ERROR_LIMIT,
    next:'Continue the task using ordinary tools.'})
  if(budget.blocked(name))return stop()
  const ids=binding()
  const expected=name===report?targets:controller.offer()?.items??[]
  const record=kind=>budget.record(name,kind,exec.callId)
  const reject=(kind,count)=> count>=ERROR_LIMIT ? stop() : {
    ...(name===report ? controller.invalidReport(ids.generation) : controller.invalidPlan(ids,kind)),
    argumentError:kind,taskErrorCount:count,taskErrorLimit:ERROR_LIMIT}
  if(!object(args))return reject('arguments.type',record('arguments.type'))
  for(const key of Object.keys(ids))
    if(own(args,key)&&args[key]!==ids[key])return reject('identity.'+key,record('identity.'+key))
  const raw=Object.fromEntries(Object.entries(args).filter(([k])=>!own(ids,k)))
  const marker=name===report?'__dsh_frontier_invalid_json_v1':'__dsh_offer_ellipsis_rejected_v1'
  if(Object.keys(raw).length===1 && /^[a-f0-9]{64}$/u.test(raw[marker]??raw.__dsh_control_invalid_json_v68??''))
    return reject('arguments.json',record('arguments.json'))
  const parsed=prepareControl(name,raw,schemaFor(name),expected.map(t=>t.id))
  if(parsed.encodingError && parsed.encodingError!==parsed.error)record(parsed.encodingError)
  const count=parsed.error ? record(parsed.error):0
  if(!parsed.valid)return reject(parsed.error,count)
  // The registered handler binds its own live IDs. Do not insert host values
  // here as though the model supplied them in the original response.
  const result=await invoke(parsed.input,exec)
  if(result?.issues?.length && !result.missingReads && !parsed.error){
    // Neither the target name nor model-generated explanation defines the class.
    const kind='proposal.'+(result.reason??'invalid').replace(/[^a-zA-Z0-9-]/gu,'-').slice(0,70)
    return {...result,taskErrorCount:record(kind),taskErrorLimit:ERROR_LIMIT}
  }
  return parsed.recovered ? {...result,recoveredArgument:parsed.error,taskErrorCount:count} : result
}

