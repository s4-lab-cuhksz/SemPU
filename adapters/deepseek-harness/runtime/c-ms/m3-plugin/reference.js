import {coverageOf,WitnessError} from './witness.js'
export {coverageOf}
import {createHash} from 'node:crypto'
import {normalizeWitness} from './closure.js'
import {existsSync,readFileSync,appendFileSync} from 'node:fs'
import {join} from 'node:path'
import {isDeepStrictEqual} from 'node:util'

const text={type:'string'}
export const coverageSchema={type:'object',additionalProperties:false,required:['rule','path','minimum'],
  properties:{rule:{...text,description:'Public precondition needed to reach the target branch. State why the witness is sufficient.'},
    path:{...text,description:'JSON pointer to the input collection (or scalar) that exercises the branch.'},
    minimum:{type:'integer',minimum:0,description:'Number required by that precondition, or 0 for an intentionally empty negative case.'},
    measure:{type:'string',enum:['count','integer-value'],description:'Default count counts collection entries. Choose integer-value for a numeric threshold on a public input field.'},
    distinctBy:{...text,description:'For distinct entries, relative JSON pointer within each array item.'}}}
export const guidance='If your own implementation prunes, caps, deduplicates or stops a search early, use sp_reference_case. Derive a tiny unpruned solve(x, visit) from the public rules independently, visit each candidate at the branch under test, and return the complete public output. Cover competing alternatives and interacting constraints. Replay the same caseId after any repair. Before freezing any prediction supply coverage: rule, input JSON pointer path, minimum, and distinctBy when distinct elements are required. Keep invalid attempts; use their caseId as replaces in a fresh case.'
export const referenceDefinition={description:guidance+' Pure Python; product, permutations, combinations and ordinary builtins available, no imports. No candidate code or files. A new case requires basis,input,coverage,program. With only caseId, replay the identical case.',
  parameters:{type:'object',additionalProperties:false,properties:{basis:text,input:{},coverage:coverageSchema,
    program:text,caseId:text,replaces:text,correctedCoverage:coverageSchema}}}
const hash=value=>createHash('sha256').update(JSON.stringify(value)).digest('hex')
const kind=x=>x===null?'null':Array.isArray(x)?'array':typeof x
const invalidPath=Symbol('missing')
function at(root,path){
  if(typeof path!=='string'||path!==''&&(!path.startsWith('/')||/~(?![01])/u.test(path))) return invalidPath
  for(const token of path===''?[]:path.slice(1).split('/')){
    const key=token.replaceAll('~1','/').replaceAll('~0','~')
    if(root===null||typeof root!=='object'||!Object.hasOwn(root,key))return invalidPath
    root=root[key]
  }
  return root
}
export function shapeCheck(assertions,sample){
  if(sample===undefined)return
  for(const a of assertions??[]){
    const known=at(sample,a.path)
    if(known!==invalidPath&&known!==null&&Object.hasOwn(a,'expected')&&a.expected!==null&&
      kind(known)!==kind(a.expected)&&a.comparison!=='partition')
      throw Error('Predicted type at '+(a.path||'<root>')+' differs from the public output example. Use a reference derived from the public variant if its type legitimately differs.')
  }
}
export function makeReview({directory,sample,compute,observe,digest,searchHint}){
  const file=join(directory,'search-reference-events.jsonl')
  const rows=existsSync(file)?readFileSync(file,'utf8').trim().split('\n').filter(Boolean).map(JSON.parse):[]
  let busy=false
  const save=(event,data)=>{const r={event,...data};appendFileSync(file,JSON.stringify(r)+'\n',{mode:0o600});rows.push(r);return r}
  function invalid(args,error){
    const reason=error.message, diagnostic=error.diagnostic
    const id=hash(args)
    if(!rows.some(r=>r.event==='invalid'&&r.caseId===id))save('invalid',{caseId:id,args,reason,diagnostic})
    return {status:'invalid-self-case',caseId:id,reason,...(diagnostic?{diagnostic}:{}),frozen:false,next:'The original is retained. Register a corrected case; pass replaces with this ID.'}
  }
  function validateLink(id,corrected){
    if(!id||rows.some(r=>r.event==='invalid'&&r.caseId===id))return
    const old=rows.find(r=>['admitted-self-case','frozen-reference'].includes(r.event)&&r.caseId===id)
    if(old&&corrected){
      try{coverageOf(old.args.input,corrected)}
      catch(e){save('invalid',{caseId:id,args:old.args,reason:e.message,correctedCoverage:corrected});return}
    }
    const reason='Replacement requires an archived invalid case, or correctedCoverage showing why the previous input missed its branch'
    const archived=rows.filter(r=>r.event==='invalid' && r.reason!==reason).slice(-4).map(r=>r.caseId)
    throw new WitnessError(reason,{field:'replaces',recentInvalidCaseIds:archived,
      next:'Compare the rejected case with its archived receipt. Copy its exact caseId if correcting that case; omit replaces for a new independent case.'})
  }
  async function preflight(args,register){
    args=normalizeWitness(args,event=>save('input-normalized',event))
    const {coverage,replaces,...spec}=args
    let evidence
    try{validateLink(replaces);shapeCheck(spec.assertions,sample);evidence=coverageOf(spec.input,coverage)}
    catch(e){return invalid(args,e)}
    const record=await register(spec)
    if(!record || record.frozen===false || ['invalid-prediction','rejected'].includes(record.status))return record
    const caseId=hash(spec)
    save('admitted-self-case',{caseId,args:spec,replaces:replaces??null,evidence})
    return {...record,caseId,coverage:evidence}
  }
  async function check(args,signal){
    args=normalizeWitness(args,event=>save('input-normalized',event))
    if(busy)throw Error('Independent case already running')
    busy=true
    try{
      let frozen
      if(args.caseId){
        if(Object.keys(args).length!==1)throw Error('Exact replay takes caseId only')
        frozen=rows.find(r=>r.event==='frozen-reference'&&r.caseId===args.caseId)
        if(!frozen)throw Error('Unknown frozen reference case')
      }else{
        let ref,evidence
        try{
          validateLink(args.replaces,args.correctedCoverage)
          if(!args.basis?.trim()||!args.program||!Object.hasOwn(args,'input'))throw Error('Supply basis, program and input')
          evidence=coverageOf(args.input,args.coverage)
          const id=hash(args)
          frozen=rows.find(r=>r.event==='frozen-reference'&&r.caseId===id)
          if(!frozen){
            ref=await compute(args.input,args.program,signal)
            if(!Object.hasOwn(ref,'expected')||!Number.isSafeInteger(ref.visits)||ref.visits<2)throw Error('The independent search must visit at least two alternatives')
            // The reference may legitimately select a variant absent in a single public sample.
            frozen=save('frozen-reference',{caseId:id,args,expected:ref.expected,visits:ref.visits,evidence,replaces:args.replaces??null})
          }
        }catch(e){return invalid(args,e)}
      }
      const source=digest()
      const prior=rows.findLast(r=>r.event==='compared'&&r.caseId===frozen.caseId&&r.source===source)
      if(prior)return {...prior,reused:true}
      const run=await observe(frozen.args.input,source,signal)
      if(run.sourceDigest!==source||digest()!==source||run.exitCode!==0||!Object.hasOwn(run,'actual'))
        return save('unavailable',{caseId:frozen.caseId,reason:run.error??'Candidate failed or source changed; exact replay remains available'})
      const passed=isDeepStrictEqual(run.actual,frozen.expected)
      return save('compared',{caseId:frozen.caseId,source,passed,visits:frozen.visits,expected:frozen.expected,actual:run.actual,
        next:passed?'Complete public delivery.':'Inspect the first mismatch in the parent implementation, repair and replay using only caseId.'})
    }finally{busy=false}
  }
  function reminder(){
    const source=digest(),checks=rows.filter(r=>r.event==='compared'&&r.source===source)
    if(checks.length&&checks.every(r=>r.passed)||!checks.length&&!searchHint())return null
    const reason=checks.some(r=>!r.passed)?'reference-mismatch':'search-reference-missing'
    if(rows.some(r=>r.event==='reminder'&&r.reason===reason))return null
    save('reminder',{reason,source})
    return {status:reason,publicDeliveryVerified:false,next:guidance}
  }
  return {preflight,check,reminder,events:()=>rows.slice()}
}
