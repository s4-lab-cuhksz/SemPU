import {relative,resolve,sep} from 'node:path'
import {existsSync,readFileSync,writeFileSync,renameSync} from 'node:fs'
import {createHash,randomUUID} from 'node:crypto'

// Only disambiguate an explicitly witnessed object/array encoding. A legitimate
// scalar string or a root-pointer witness must retain its original meaning.
export function normalizeWitness(args,notify=()=>{}) {
  if(typeof args.input!=='string' || !args.coverage?.path?.startsWith('/'))return args
  let parsed
  try{parsed=JSON.parse(args.input)}catch{return args}
  if(parsed===null || typeof parsed!=='object')return args
  let at=parsed
  for(const raw of args.coverage.path.slice(1).split('/')){
    if(/~(?![01])/u.test(raw))return args
    const key=raw.replaceAll('~1','/').replaceAll('~0','~')
    if(at===null || typeof at!=='object' || !Object.hasOwn(at,key))return args
    at=at[key]
  }
  notify({original:args,normalizedInput:parsed,reason:'explicit-json-collection-witness'})
  return {...args,input:parsed}
}

export function branchWriteGuard(exec,root,claims,adopted){
  if(!['write','edit'].includes(exec.name))return
  const target=exec.arguments?.file_path??exec.arguments?.path
  if(typeof target!=='string')return
  const file=relative(resolve(root),resolve(root,target)).split(sep).join('/')
  if(file==='..'||file.startsWith('../'))return // Native permission guard remains authoritative.
  for(const claim of claims){
    if(adopted.includes(claim.item.id))continue
    if(claim.item.writes?.some(p=>file===p))return 'This file belongs to an unadopted child branch. Implement parent-owned integration first; wait for its checked delivery and use sp_apply_patch or sp_merge before editing this file. Existing conflict checks remain enforced.'
  }
}

export function createResolutionGate(file){
  const seen=existsSync(file)?JSON.parse(readFileSync(file,'utf8')):[]
  function save(row){
    seen.push(row)
    const tmp=file+'.'+randomUUID()
    writeFileSync(tmp,JSON.stringify(seen),{mode:0o600,flag:'wx'});renameSync(tmp,file)
  }
  return function(checks,source,deferred=[]){
    const unresolved=checks.filter(c=>(c.status==='failed'||c.status==='passed'&&!c.onSubmittedSource)&&!deferred.some(d=>d.role===c.role&&d.sourceDigest===source))
    if(!unresolved.length)return null
    const key=createHash('sha256').update(JSON.stringify([source,unresolved])).digest('hex')
    const repeated=seen.some(r=>r.key===key)
    // At most two repair reminders per case across source revisions: a wrong
    // self-authored expectation must never turn into an unlimited finish loop.
    const eligible=unresolved.filter(c=>seen.filter(r=>r.roles.includes(c.role)).length<2)
    if(!repeated&&eligible.length){
      save({key,source,roles:eligible.map(c=>c.role)})
      return {status:'parent-self-check-resolution-required',publicDeliveryVerified:false,sourceDigest:source,
        selfChecks:unresolved,next:'The public example passes but your frozen independent case still fails. Use sp_review_fields, then sp_diagnose_case to locate an implementation defect; edit and replay the identical input with sp_verify_root. If the expectation may be wrong, independently check its public rule using sp_check_expectation before changing it. Preserve the original case and passing fields. If independent evidence is inconclusive, record the unresolved result explicitly; do not claim that this case passed. This reminder is bounded and does not change official grading.'}
    }
    return {status:'self-check-unresolved',unresolved:true,selfChecks:unresolved}
  }
}
