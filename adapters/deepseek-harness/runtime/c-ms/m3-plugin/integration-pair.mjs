import {createHash, randomUUID} from 'node:crypto'
import {existsSync, readFileSync, renameSync, writeFileSync} from 'node:fs'
import {join} from 'node:path'
import {isDeepStrictEqual} from 'node:util'
import {evaluate, validateCase} from './contract-probe.js'
import {checkReferences} from './register-contrast.mjs'
import {compareRule,validateRule} from './rule-check.mjs'
import {reproduce} from './lean-public.mjs'

const digest = value => createHash('sha256').update(JSON.stringify(value)).digest('hex')
const norm = text => text.trim().replace(/\s+/gu,' ')
const load = file => JSON.parse(readFileSync(file,'utf8'))
function save(file, value) {
  const tmp = file+'.'+randomUUID()
  writeFileSync(tmp, JSON.stringify(value), {flag:'wx',mode:0o600})
  renameSync(tmp,file)
}
export const ruleHelp = 'Before inspecting candidate output freeze your input and ordinary field assertions once. The host reuses them on the assembled delivery. For a contrast change one input field and give only the predicted output fields you can independently justify in contrastCase.assertions, e.g. [{path:"/count",expected:2}]. Unspecified fields have no prediction on the second input. Verify again after editing the implicated implementation.'
export const contrastSchema = {type:'object',additionalProperties:false,required:['quote','changePath','value'],
  properties:{quote:{type:'string'},changePath:{type:'string'},value:{},assertions:{type:'array',minItems:1,maxItems:8,items:{type:'object',required:['path','expected'],additionalProperties:false,properties:{path:{type:'string'},expected:{},absTolerance:{type:'number'}}}},expected:{},firstExpected:{}}}

function alternate(input,path,value) {
  if(typeof path!=='string'||!path.startsWith('/')||path.length>512||/~(?![01])/u.test(path)) throw Error('Select one existing input field.')
  const result=structuredClone(input)
  const keys=path.slice(1).split('/').map(k=>k.replaceAll('~1','/').replaceAll('~0','~'))
  let obj=result
  for(const [i,key] of keys.entries()){
    if(['__proto__','constructor','prototype'].includes(key)||obj===null||typeof obj!=='object'||!Object.hasOwn(obj,key)||
      (Array.isArray(obj)&&!/^(0|[1-9]\d*)$/u.test(key))) throw Error('Change an existing public input field.')
    if(i===keys.length-1){
      if(isDeepStrictEqual(obj[key],value)) throw Error('The second input must differ.')
      obj[key]=structuredClone(value)
    } else obj=obj[key]
  }
  return result
}

// Report a concrete field without transporting entire trees on every parent turn.
function difference(expected,actual,path='',present=true) {
  if(present && isDeepStrictEqual(expected,actual))return null
  const object=v=>v!==null && typeof v==='object'
  if(present && object(expected)&&object(actual)&&Array.isArray(expected)===Array.isArray(actual)){
    for(const k of new Set([...Object.keys(expected),...Object.keys(actual)])){
      const field=path+'/'+k.replaceAll('~','~0').replaceAll('/','~1')
      if(!Object.hasOwn(expected,k))return {path:field,expected:'<absent>',actual:preview(actual[k])}
      const diff=difference(expected[k],actual[k],field,Object.hasOwn(actual,k))
      if(diff)return diff
    }
  }
  return {path,expected:preview(expected),actual:present?preview(actual):'<absent>'}
}
const preview=value=>(JSON.stringify(value)??'<unavailable>').slice(0,160)
export function evidenceKey(report){
  return digest([report.sourceDigest,(report.artifacts??[]).map(r=>[r.path,r.sha256]).sort((a,b)=>a[0].localeCompare(b[0]))])
}
export function pairProof(directory,report) {
  const f=join(directory,'integration-pair-state.json')
  if(!existsSync(f)||!report?.passed)return null
  return load(f).receipts[evidenceKey(report)]??null
}

// A public example can supply the second observation when the authored input
// changed exactly one scalar. Larger, unrelated inputs do not form a pair.
function oneChangedField(a,b){
  const paths=[]
  function visit(x,y,path){
    if(paths.length>1||isDeepStrictEqual(x,y))return
    if(x!==null&&y!==null&&typeof x==='object'&&typeof y==='object'&&Array.isArray(x)===Array.isArray(y)&&
       isDeepStrictEqual(Object.keys(x).sort(),Object.keys(y).sort())){
      for(const key of Object.keys(x))visit(x[key],y[key],path+'/'+key.replaceAll('~','~0').replaceAll('/','~1'))
    }else if(x===null||y===null||typeof x!=='object'&&typeof y!=='object'){paths.push(path)}
    else paths.push(null,null)
  }
  visit(a,b,'')
  return paths.length===1&&paths[0]?paths[0]:null
}
export function createPairReview({directory,publicText,observe,sourceDigest,publicExample,wholeTolerance=false,derive}){
  const file=join(directory,'integration-pair-state.json')
  const state=existsSync(file)?load(file):{plan:null,receipts:{},repairOffered:false}
  let running=null
  function prepare(spec,variant,independent){
    const rule=validateRule(independent,publicText)
    const primary={input:structuredClone(spec.input),assertions:structuredClone(spec.assertions)}
    if(!primary.assertions?.length)throw Error('No accepted primary field assertions.')
    if(!variant){
      const path=publicExample && oneChangedField(spec.input,publicExample.input)
      return {...(rule?{rule}:{}),quote:spec.basis,changePath:path||null,cases:path?[primary,{input:publicExample.input,expected:publicExample.expected}]:[primary]}
    }
    if(!Object.hasOwn(spec,'input')||typeof variant.quote!=='string'||norm(variant.quote).length<8||
       !norm(publicText).includes(norm(variant.quote))) throw Error('Cite an exact excerpt from the public contract.')
    if(Object.hasOwn(variant,'firstExpected')&&evaluate(primary.assertions,variant.firstExpected,wholeTolerance).some(a=>!a.passed))
      throw Error('firstExpected contradicts an accepted primary field. Give a prediction for the changed input under assertions.')
    if(!Object.hasOwn(variant,'value'))throw Error('The changed input value is required.')
    if(Buffer.byteLength(JSON.stringify([spec,variant]))>32768)throw Error('Keep the input and predictions within 32 KiB.')
    const input=alternate(spec.input,variant.changePath,variant.value)
    let assertions=variant.assertions
    if(Object.hasOwn(variant,'expected')){
      if(assertions)throw Error('Use assertions or expected, once.')
      // Preserve all checks supplied by a legacy caller, including extra fields.
      assertions=[{path:'',expected:variant.expected}]
    }
    if(!assertions)throw Error('Supply at least one predicted output field for the changed input.')
    const checked=validateCase({basis:spec.basis,input,assertions})
    const plan={...(rule?{rule}:{}),quote:norm(variant.quote),changePath:variant.changePath,
      cases:[primary,{input:checked.input,assertions:checked.assertions}]}
    return plan
  }
  function freeze(plan,references){
    if(!plan || existsSync(join(directory,'field-review-waiver.json')))return false
    if(state.plan){
      if(isDeepStrictEqual(state.plan,plan))return true
      if((state.plan.rule || (state.plan.cases.length!==1 && !isDeepStrictEqual(state.plan.cases,plan.cases))) ||plan.cases.length!==2||
        !isDeepStrictEqual(state.plan.cases[0],plan.cases[0])||running||Object.keys(state.receipts).length)return false
    }
    if(existsSync(join(directory,'integration-pair-observed'))||
       plan.cases.some(c=>state.observedInputs?.includes(digest(c.input))))return false
    if(references){
      state.references??={}
      for(const [i,c] of plan.cases.entries())state.references[digest([plan.rule,c.input])]=references[i]
    }
    state.plan=plan
    state.registeredAtUnixMs=Date.now()
    save(file,state)
    return true
  }
  async function freezeChecked(plan,signal){
    const cached=input=>state.references?.[digest([plan.rule,input])]
    const references=await checkReferences(plan,(input,program,s)=>{
      const known=cached(input)
      return known && Object.hasOwn(known,'expected') ? known : derive(input,program,s)
    },signal)
    signal?.throwIfAborted()
    return freeze(plan,references)
  }
  function beforeObservation(input){
    state.observedInputs??=[]
    const id=digest(input)
    if(!state.observedInputs.includes(id)){state.observedInputs.push(id);save(file,state)}
  }
  async function execute(report,signal){
    if(!report?.passed||!state.plan)return {status:state.plan?'awaiting-public-build':'not-registered'}
    if(report.sourceDigest!==sourceDigest())return {status:'stale-source'}
    const key=evidenceKey(report)
    if(state.receipts[key])return state.receipts[key]
    if(running)return (await running).evidenceKey===key?state.receipts[key]??{status:'unavailable'}:{status:'recheck-current-source'}
    async function check(){
      const plan=state.plan,caseId=digest(plan),diffs=[], confirmed=[], passing=[]
      const receipt={caseId,evidenceKey:key,sourceDigest:report.sourceDigest,status:'passed',independentRuleFrozen:Boolean(plan.rule),quote:plan.quote,changePath:plan.changePath,
        registeredAtUnixMs:state.registeredAtUnixMs,startedAtUnixMs:Date.now(),inputs:[]}
      try{
        for(const [i,c] of plan.cases.entries()){
          signal?.throwIfAborted()
          const fields=c.assertions??[{path:'',expected:c.expected}]
          const refKey=digest([plan.rule??null,c.input])
          if(plan.rule&&!Object.hasOwn(state.references??{},refKey)){
            state.references??={}
            try {
              const value=await derive(c.input,plan.rule.program,signal)
              if(!value || !Object.hasOwn(value,'expected'))throw Error('Reference returned no result')
              state.references[refKey]={expected:value.expected}
            }catch(error){signal?.throwIfAborted();state.references[refKey]={reason:String(error.message).slice(0,180)}}
            save(file,state)
          }
          const r=await observe(c.input,report.sourceDigest,signal)
          if(r?.sourceDigest!==report.sourceDigest||sourceDigest()!==report.sourceDigest||r.exitCode!==0||!Object.hasOwn(r,'actual')){
            receipt.status='inconclusive'; break
          }
          const rows=evaluate(fields,r.actual,wholeTolerance)
          passing.push(...rows.filter(x=>x.passed).map(x=>[i+1,x.path]))
          receipt.inputs.push({inputSha256:digest(c.input),assertionsSha256:digest(fields),passed:rows.filter(a=>a.passed).length,total:rows.length})
          if(plan.rule){
            receipt.ruleChecks??=[]
            const verdict=compareRule(plan.rule.path,fields,r.actual,state.references[refKey],wholeTolerance)
            receipt.ruleChecks.push({input:i+1,...verdict})
            if(verdict.verdict==='implementation-disagreement'){
              const duplicate=await reproduce(verdict,r.actual,()=>observe(c.input,report.sourceDigest,signal),
                again=>again?.sourceDigest===report.sourceDigest&&sourceDigest()===report.sourceDigest,wholeTolerance)
              if(duplicate)confirmed.push({input:i+1,...duplicate})
            }
          }
          for(const row of rows.filter(a=>!a.passed)){
            const d=difference(row.expected,row.actual,row.path,row.present)
            diffs.push({input:i+1,...(d??{path:row.path,expected:preview(row.expected),actual:'<comparison failed>'})})
          }
        }
      }catch(e){signal?.throwIfAborted();receipt.status='inconclusive';receipt.reason=String(e.message).slice(0,160)}
      if(receipt.status!=='inconclusive'&&diffs.length)receipt.status='difference'
      if(receipt.status==='passed'&&receipt.ruleChecks?.some(r=>r.verdict!=='consistent')){
        receipt.status='inconclusive'
        receipt.reason='Original fields matched, but the independent calculation did not confirm them.'
      }
      if(diffs.length)receipt.differences=diffs
      receipt.passingFields=passing
      receipt.confirmed=confirmed
      const former=Object.values(state.receipts).filter(r=>r.caseId===caseId&&r.evidenceKey!==key)
      const baseline=former.filter(r=>r.confirmed?.length||r.repaired).flatMap(r=>r.passingFields??[])
      if(receipt.inputs.length===plan.cases.length){
        const keys=new Set(passing.map(x=>JSON.stringify(x)))
        receipt.regressions=[...new Set(baseline.map(x=>JSON.stringify(x)))].filter(x=>!keys.has(x)).map(x=>JSON.parse(x))
      }
      const provedCurrentFields=new Set([...passing,...confirmed.map(row=>[row.input,row.path])].map(x=>JSON.stringify(x)))
      const unresolvedHistory=former.flatMap(row=>row.confirmed??[])
        .find(row=>!provedCurrentFields.has(JSON.stringify([row.input,row.path])))
      if(unresolvedHistory || (receipt.status==='inconclusive' && former.some(r=>r.confirmed?.length||r.repaired))){
        receipt.status='inconclusive-known-repair'
        if(unresolvedHistory)receipt.previousConfirmed=unresolvedHistory
      }
      receipt.repaired=receipt.status==='passed'&&!receipt.regressions?.length&&former.some(r=>r.confirmed?.length)
      if(receipt.status==='difference'){
        receipt.next=receipt.ruleChecks?.some(r=>r.verdict==='implementation-disagreement')
          ? 'The independent public rule supports the frozen prediction on the indicated field. Inspect its owning implementation, repair it, and call sp_verify_root again on the unchanged case.'
          : receipt.ruleChecks?.some(r=>r.verdict==='expectation-disagreement')
          ? 'On the indicated field the independent public rule agrees with the delivery. Retain the original failed expectation. Preserve the implementation unless other evidence contradicts it.'
          : 'The frozen fields disagree. Verify the public rule independently before changing the implementation; run the same frozen input after a relevant edit.'
      }
      receipt.finishedAtUnixMs=Date.now()
      state.receipts[key]=receipt;save(file,state)
      return receipt
    }
    running=check()
    try{return await running}finally{running=null}
  }
  function repair(receipt){
    if(receipt?.status!=='difference'||state.lastRepairEvidence===receipt.evidenceKey)return null
    if(receipt.differences?.every(d=>receipt.ruleChecks?.some(r=>r.input===d.input&&r.path===d.path&&r.verdict==='expectation-disagreement')))return null
    state.lastRepairEvidence=receipt.evidenceKey;save(file,state)
    return {status:'review-integration-difference',publicDeliveryVerified:false,integrationPair:receipt,
      next:receipt.next}
  }
  return {prepare,freeze,freezeChecked,execute,repair,beforeObservation,registered:()=>Boolean(state.plan),
    currentEvidence:report=>report?.passed?state.receipts[evidenceKey(report)]:null,
    hasConfirmed:()=>Object.values(state.receipts).some(r=>r.confirmed?.length)}
}

