import {createHash} from 'node:crypto'
import {appendFileSync,readFileSync,realpathSync} from 'node:fs'
import {resolve,relative,join} from 'node:path'
import {sandboxRequest} from './sandbox-client.mjs'
import {verifyTransfers} from './transfer-contract.js'

const hash=bytes=>createHash('sha256').update(bytes).digest('hex')
const string={type:'string'}
export const finiteDifferenceSchema={type:'object',additionalProperties:false,
  properties:{source:{...string,description:'Independent Python def objective(payload) returning one scalar loss. NumPy is available. Only your input is mounted in memory; no workspace imports.'},parameterField:string,valueField:string,gradientField:string},
  required:['source','parameterField','valueField','gradientField']}
export const blindHelp='Before candidate output: read TASK.md and pristine public fixtures with native read (absolute /work paths). Report both ready units together as soon as evidence is available. Freeze via sp_plan_contract, in a separate parent step. Valid Offer decisions dispatch the children first. Supply finiteDifference={source,parameterField,valueField,gradientField}; write your own short Python def objective(payload) computing only the scalar objective from the public interface. Its argument is the complete test input at each perturbation. Pick a small smooth nonzero-gradient case with multiple distinct work items. Supply one root assertion, expected containing your nonnumerical predictions; omit the two numeric output fields: the isolated host fills them by evaluating your function and central differences over ALL parameters. Include your correspondence mapping and exact publicQuote. Freeze before inspecting candidate output. A later check cannot establish an independent pre-dispatch prediction. After freeze native tools resume; verify with sp_verify_root. Never fit expected values to candidate output.'

export function blindGuard(exec,root,stateDirectory,plan){
  if (plan()) return
  if (['sp_report_frontier','sp_plan_contract','sp_decide_offer'].includes(exec.name)) return
  if(exec.name==='read'){
    try {
      const path=realpathSync(resolve(root,exec.arguments.file_path)), rel=relative(root,path)
      const row=JSON.parse(readFileSync(join(stateDirectory,'public-baseline.json'),'utf8')).find(r=>r.path===rel)
      if(row && hash(readFileSync(path))===row.sha256) return
    }catch{}
  }
  appendFileSync(join(stateDirectory,'blind-guard.jsonl'),JSON.stringify({time:Date.now(),tool:exec.name,action:'blocked-before-freeze'})+'\n')
  return blindHelp
}

export function measuredBoundary(boundary,config,stateDirectory,request=sandboxRequest){
  if(!config.c049Whole) return boundary
  let busy=false
  return {...boundary,async prepare(args,offer){
    const requestSha256=hash(JSON.stringify(args))
    const prior=boundary.plan()
    if(prior){
      if(prior.blindProof?.requestSha256!==requestSha256) throw new Error('Prediction already frozen; use sp_verify_root on the frozen case')
      return {status:'planned',caseSha256:prior.caseSha256,registeredAtUnixMs:prior.registeredAtUnixMs}
    }
    if(busy) throw new Error('An independent reference is being calculated')
    const {finiteDifference:fd,...spec}=structuredClone(args??{})
    const key=k=>typeof k==='string' && /^[A-Za-z][A-Za-z0-9_]{0,63}$/.test(k) && !Object.hasOwn(Object.prototype,k)
    if(!fd || typeof fd!=='object') throw Error('Missing finiteDifference. Supply the public-interface reference and its three field names.')
    if(typeof fd.source!=='string'||!fd.source.trim()||fd.source.length>6000) throw Error('finiteDifference.source requires a nonempty reference, at most 6000 characters.')
    for(const field of ['parameterField','valueField','gradientField'])
      if(!key(fd[field])) throw Error('finiteDifference.'+field+' must name a valid field.')
    if(fd.valueField===fd.gradientField) throw Error('valueField and gradientField must differ.')
    if(!spec.input||typeof spec.input!=='object'||!Object.hasOwn(spec.input,fd.parameterField))
      throw Error('input must be a JSON object containing the declared parameterField. Send an object rather than serialized text.')
    const expected=spec.assertions?.[0]?.expected
    if(spec.assertions?.length!==1 || spec.assertions[0].path!=='' || !expected || typeof expected!=='object' || Array.isArray(expected))
      throw new Error('Supply one whole-output assertion with your predicted structural fields.')
    verifyTransfers(spec,expected,readFileSync(join(config.workspaceRoot,'TASK.md'),'utf8'))
    busy=true
    try{
      const began=Date.now()
      const result=await request(config.brokerSocket,{op:'blind-difference',branchId:'root-reference',input:spec.input,source:fd.source,parameterField:fd.parameterField})
      if(result.sourceSha256!==hash(fd.source) || !Number.isFinite(result.value) || !(result.nonzeroCoordinates>0) ||
        result.lossEvaluations!==2+4*result.coordinates || result.method!=='central-h-and-half-richardson')
        throw new Error('Incomplete independent numerical receipt')
      expected[fd.valueField]=result.value
      expected[fd.gradientField]=result.gradient
      const {gradient,ok,...evidence}=result
      return boundary.prepare(spec,offer,{requestSha256,referenceStartedMs:began,referenceCompletedMs:Date.now(),
        source:fd.source,parameterField:fd.parameterField,valueField:fd.valueField,gradientField:fd.gradientField,
        referenceNetwork:'none',referenceMounts:[],...evidence})
    }finally{busy=false}
  }}
}
