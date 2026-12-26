import {verifyTransfers,correspondenceSchema} from './transfer-contract.js'
import {sameOutput} from './runnable-case.js'
import {invalidBasis, MAX_BASIS} from './prediction-window.js'
import {createHash, randomUUID} from 'node:crypto'
import {closeSync, existsSync, fsyncSync, linkSync, mkdirSync, openSync, readFileSync, unlinkSync, writeFileSync} from 'node:fs'
import {join} from 'node:path'
import {isDeepStrictEqual} from 'node:util'
import {sandboxRequest} from './sandbox-client.mjs'

import {validatePartition,comparePartition} from './partition.js'
import {makeOmissionCheck,validatePredictions} from './prediction.js'
import {measure} from './output-proof.js'
import {withoutAction,boundaryRun} from './boundary.js'
const MAX_CASES = 3, MAX_RETESTS = 1, MAX_BYTES = 32768, MAX_ASSERTIONS = 8
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/
const forbidden = new Set(['__proto__', 'prototype', 'constructor'])
const jsonValue = {description:'A JSON literal, object or array. Case limit is 32 KiB.'}
export const probeParameters = {type:'object', additionalProperties:false,
  description:'For a new case provide only basis, input and assertions. For exact retest after a repair provide only retestId.',
  properties:{basis:{type:'string',description:'The public requirement and prediction. Nonempty basis, at most 512 UTF-16 code units (JavaScript string.length).'},
    correspondence:correspondenceSchema, input:jsonValue, assertions:{type:'array',minItems:1,maxItems:MAX_ASSERTIONS,items:{type:'object',additionalProperties:false,
      required:['path'],properties:{derive:{type:'object',required:['quote','derivation'],additionalProperties:false,properties:{quote:{type:'string'},derivation:{type:'string'}}},comparison:{type:'string',enum:['partition']},path:{type:'string',description:'RFC 6901 JSON Pointer into actual CLI output; empty string selects the entire output.'},
        expected:jsonValue,absTolerance:{type:'number',minimum:0,maximum:0.0001,description:'Optional absolute tolerance for a numeric scalar.'}}}},
    retestId:{type:'string',description:'Only this field for an exact replay of the original case, after changing the implementation.'}}}

function exactKeys(obj, allow) {
  return obj && typeof obj === 'object' && !Array.isArray(obj) && Object.keys(obj).every(k=>allow.includes(k))
}
function checkJson(value, depth=0, seen={nodes:0}) {
  if (++seen.nodes>8192 || depth>24) throw new Error('Probe JSON nesting or node limit exceeded')
  if (value===null || typeof value==='boolean' || typeof value==='string' || Number.isFinite(value)) return
  if(!value || typeof value!=='object') throw new Error('Finite JSON data required')
  if(!Array.isArray(value) && ![Object.prototype,null].includes(Object.getPrototypeOf(value))) throw new Error('Invalid JSON object')
  for(const k of Object.keys(value)){
    if(forbidden.has(k)) throw new Error('Invalid JSON property')
    checkJson(value[k],depth+1,seen)
  }
}
function parts(pointer){
  if(typeof pointer!=='string'||pointer.length>512||(pointer!==''&&!pointer.startsWith('/'))||/~(?![01])/.test(pointer)) throw new Error('Invalid JSON Pointer')
  const keys=pointer===''?[]:pointer.slice(1).split('/').map(k=>k.replaceAll('~1','/').replaceAll('~0','~'))
  if(keys.some(k=>forbidden.has(k))) throw new Error('Forbidden JSON Pointer component')
  return keys
}
export function validateCase(args) {
  checkJson(args)
  const issue=invalidBasis(args?.basis)
  if (issue) throw new Error(`basis ${issue.reason}: actualLength=${issue.actualLength}, maxLength=${MAX_BASIS} UTF-16 code units`)
  if(!exactKeys(args,['input','basis','assertions','correspondence','actionPath','omittedExpected'])||!Object.hasOwn(args,'input')||
     typeof args.basis!=='string'||!args.basis.trim()||args.basis.length>512||
     !Array.isArray(args.assertions)||!args.assertions.length||args.assertions.length>MAX_ASSERTIONS||
     Buffer.byteLength(JSON.stringify(args))>MAX_BYTES) throw new Error('Expected basis, JSON input and 1–8 assertions within 32 KiB')
  for(const a of args.assertions){
    if(!exactKeys(a,['path','expected','absTolerance','comparison','derive']) || !Object.hasOwn(a,'expected')) throw new Error('Expected a JSON Pointer and expected value')
    parts(a.path)
    if (Object.hasOwn(a,'comparison')) {
      if(a.comparison!=='partition' || Object.hasOwn(a,'absTolerance')) throw new Error('Invalid partition comparison')
      validatePartition(a.expected)
    }
    if(Object.hasOwn(a,'absTolerance')&&(!Number.isFinite(a.expected)||!Number.isFinite(a.absTolerance)||a.absTolerance<0||a.absTolerance>1e-4))
      throw new Error('Absolute tolerance requires a numeric expected value and must be between 0 and 0.0001')
  }
  if(Object.hasOwn(args,'actionPath')) validatePredictions(args)
  // Separate from the caller's mutable arguments before the first asynchronous step.
  return JSON.parse(JSON.stringify(args))
}
export function evaluate(assertions,actual,wholeNetworkCase=false) {
  return assertions.map(a=>{
    let value=actual, found=true
    for(const key of parts(a.path)){
      if(value===null || typeof value!=='object' || !Object.hasOwn(value,key) ||
         (Array.isArray(value)&& !/^(0|[1-9][0-9]*)$/.test(key))){found=false;break}
      value=value[key]
    }
    if (a.comparison==='partition') {
      const partition=comparePartition(a.expected,found?value:null)
      return {path:a.path,expected:a.expected,present:found,passed:partition.passed,partition}
    }
    const matches=found && (Object.hasOwn(a,'absTolerance') ?
      Number.isFinite(value)&&Math.abs(value-a.expected)<=a.absTolerance : wholeNetworkCase && a.path==='' ? sameOutput(value,a.expected) : isDeepStrictEqual(value,a.expected))
    return {path:a.path,expected:a.expected,present:found,...(found?{actual:value}:{}),passed:matches}
  })
}
const hash=s=>createHash('sha256').update(s).digest('hex')
// Publish once. Atomic link is also a cross-process reservation; never reuse an ambiguous attempt.
function once(file, value){
  const tmp=file+'.'+randomUUID()+'.tmp',fd=openSync(tmp,'wx',0o600)
  try {try{writeFileSync(fd,JSON.stringify(value));fsyncSync(fd)}finally{closeSync(fd)};linkSync(tmp,file)}
  finally{unlinkSync(tmp)}
}
export function createContractProbe(config,stateDirectory,{sourceDigest,request=sandboxRequest}) {
  const dir=join(stateDirectory,'contract-probes')
  mkdirSync(dir,{recursive:true,mode:0o700})
  let busy=false
  const checkOmission=makeOmissionCheck((input,sourceDigest,signal)=>
    request(config.brokerSocket,{branchId:'root-contract-probe',op:'probe',sourceDigest,input},{signal}),sourceDigest)
  return {checkOmission,
    observeCandidate(input,digest,signal){return request(config.brokerSocket,{op:'probe',branchId:'root-contract-probe',sourceDigest:digest,input},{signal})},
    observeDelivery(input,digest,signal,mode){return request(config.brokerSocket,{op:'probe',branchId:'root-contract-probe',sourceDigest:digest,input,readSchedule:'arrival-'+mode},{signal})},
    observeOutput(profile,signal){return request(config.brokerSocket,{op:'observe-public-output',branchId:'root-contract-probe',profile},{signal})},
    async transcript(spec,delimiter,prior,signal){
      const digest=sourceDigest(),attemptId=randomUUID()
      const run=await request(config.brokerSocket,{op:'probe',branchId:'root-contract-probe',sourceDigest:digest,
        input:spec.input,readSchedule:'completion-pair',marker:delimiter},{signal})
      if(sourceDigest()!==digest || run.sourceDigest!==digest) throw Error('Source changed during fragmented transcript replay')
      const completed=run.exitCode===0 && Object.hasOwn(run,'actual') && run.readEvidence?.reads>1
      const ordinaryOk=run.ordinary?.exitCode===0 && Object.hasOwn(run.ordinary,'actual')
      const regular=ordinaryOk?evaluate(spec.assertions,run.ordinary.actual,config.c049Whole):[]
      const split=completed?evaluate(spec.assertions,run.actual,config.c049Whole):[]
      const checks=completed&&ordinaryOk?regular.map((r,i)=>r.passed?split[i]:r):[]
      const report={spec,attemptId,probeId:prior?.probeId??attemptId,caseSha256:hash(JSON.stringify(spec)),sourceDigest:digest,
        checks,status:!completed||!ordinaryOk?'inconclusive':checks.every(x=>x.passed)?'passed':'failed',
        error:completed?undefined:(run.error??'No fragmented CLI output'),boundaryEvidence:{reads:run.readEvidence??null,ordinary:regular,fragmented:split,ordinaryExit:run.ordinary?.exitCode??null}}
      once(join(dir,attemptId+'.json'),report)
      return report
    },
    async marker(p,reference,signal){
      const digest=sourceDigest(), attemptId=randomUUID()
      const split=await request(config.brokerSocket,{branchId:'root-contract-probe',op:'probe',sourceDigest:digest,
        input:p.input,readSchedule:'marker-cut',marker:p.marker},{signal})
      if(sourceDigest()!==digest || split.sourceDigest!==digest) throw Error('Source changed during marker replay')
      const observation=measure(p,split,reference)
      const r={spec:p.spec,attemptId,probeId:attemptId,sourceDigest:digest,caseSha256:hash(JSON.stringify(p.spec)),
        status:!observation.demonstrated?'inconclusive':observation.retained?'passed':'failed',
        checks:[{path:'/retainedTail',expected:true,actual:observation.retained,present:true,passed:observation.retained}],
        boundaryEvidence:observation}
      once(join(dir,attemptId+'.json'),r)
      return r
    },
    observeLine(line,signal) {
      return request(config.brokerSocket,{op:'public-pty-line',branchId:'root-contract-probe',line},{signal})
    },
    revise(spec,signal,original) {
      return this.run(spec,signal,{revision:original})
    },
    replay(spec,signal,previous) {
      return this.run({retestId:previous.probeId},signal,{spec,previous})
    },
    async run(args,signal,frozen){
    if(busy)throw new Error('Another contract probe is running')
    busy=true
    try{
      signal?.throwIfAborted()
      const digest=sourceDigest(), attemptId=randomUUID(), retest=Object.hasOwn(args??{},'retestId')
      let probeId, spec, reservation, originalSource
      if(retest){
        if(!exactKeys(args,['retestId'])||!uuid.test(args.retestId))throw new Error('An exact retest accepts only retestId')
        probeId=args.retestId
        const receipt=JSON.parse(readFileSync(join(dir,probeId+'.json'),'utf8'))
        if(frozen && (!isDeepStrictEqual(frozen.spec,receipt.spec) || frozen.previous.probeId!==probeId ||
           !uuid.test(frozen.previous.attemptId) || frozen.previous.sourceDigest===digest)) throw new Error('Frozen replay requires the original case and changed source.')
        if(receipt.attemptId!==probeId || (!frozen && receipt.status!=='failed'))throw new Error('An exact retest requires an earlier failed original case')
        if(!frozen && digest===receipt.sourceDigest)throw new Error('Change the implementation before retesting the identical case')
        spec=validateCase(receipt.spec);originalSource=receipt.sourceDigest
        reservation=frozen?join(dir,probeId+'-source-'+digest+'.intent'):join(dir,probeId+'-retest-1.intent')
        if(frozen) originalSource=frozen.previous.sourceDigest
        if(existsSync(reservation))throw new Error('This case has exhausted its '+MAX_RETESTS+' exact retest')
      }else{
        spec=validateCase(args);probeId=attemptId
        if(frozen?.revision) {
          const prior=frozen.revision
          if(!uuid.test(prior.attemptId)) throw Error('Invalid original receipt')
          const saved=JSON.parse(readFileSync(join(dir,prior.attemptId+'.json'),'utf8'))
          if(saved.status!=='failed'||saved.caseSha256!==prior.caseSha256||saved.sourceDigest!==digest||
             !isDeepStrictEqual(saved.spec.input,spec.input)) throw Error('Revision must replay a failed current input')
          reservation=join(dir,prior.attemptId+'-expectation-revision.intent')
          once(reservation,{attemptId,original:prior.attemptId,originalCaseSha256:prior.caseSha256,sourceDigest:digest,spec})
        } else
        for(let i=1;i<=MAX_CASES;i++){
          const file=join(dir,'case-'+i+'.intent')
          if(existsSync(file))continue
          try{once(file,{attemptId,probeId,sourceDigest:digest,spec});reservation=file;break}
          catch(e){if(e.code!=='EEXIST')throw e}
        }
        if(!reservation)throw new Error('Two new public-derived probe cases are already registered')
      }
      if(retest)once(reservation,{attemptId,probeId,sourceDigest:digest,originalSource,spec})
      const began=Date.now()
      const common={attemptId,probeId,retest,sourceDigest:digest,...(retest?{originalSource}:{}),caseSha256:hash(JSON.stringify(spec)),spec}
      let report
      try{
        const run=async(input,readSchedule)=>{
          const response=await request(config.brokerSocket,{branchId:'root-contract-probe',op:'probe',sourceDigest:digest,input,...(readSchedule?{readSchedule}:{})},{signal})
          signal?.throwIfAborted()
          if(response.sourceDigest!==digest || sourceDigest()!==digest) throw new Error('Source changed during boundary check')
          return response
        }
        const reply=Object.hasOwn(spec,'actionPath')?await boundaryRun(spec,run,()=>checkOmission(spec,signal)):await run(spec.input)
        signal?.throwIfAborted()
        if(reply.sourceDigest!==digest || sourceDigest()!==digest)throw new Error('Source changed during contract probe')
        if(!Number.isInteger(reply.exitCode))throw new Error('Invalid broker exit status')
        const completed=reply.exitCode===0&&Object.hasOwn(reply,'actual')
        const checks=completed?evaluate(spec.assertions,reply.actual,config.c049Whole):[]
        let correspondence
        if (completed && config.c049Whole && spec.correspondence) {
          try { correspondence={passed:true,...verifyTransfers(spec,reply.actual)} }
          catch(error) {correspondence={passed:false,reason:error.message}}
        }
        const passed=completed&&checks.every(x=>x.passed)&&correspondence?.passed!==false
        report={...common,...(reply.boundaryEvidence?{boundaryEvidence:reply.boundaryEvidence}:{}),status:passed?'passed':'failed',passed,exitCode:reply.exitCode,checks,...(correspondence?{correspondence}:{}),
          ...(reply.error?{error:String(reply.error).slice(0,500)}:{}),elapsedMs:Date.now()-began}
      }catch(e){
        report={...common,status:'inconclusive',passed:false,error:String(e.message).slice(0,500),elapsedMs:Date.now()-began}
        once(join(dir,attemptId+'.json'),report);throw e
      }
      once(join(dir,attemptId+'.json'),report)
      return report
    }finally{busy=false}
  }}
}
