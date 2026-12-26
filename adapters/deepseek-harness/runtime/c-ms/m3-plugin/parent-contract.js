import {createHash,randomUUID} from 'node:crypto'
import {closeSync,existsSync,fsyncSync,linkSync,mkdirSync,openSync,readFileSync,readdirSync,unlinkSync,writeFileSync} from 'node:fs'
import {join} from 'node:path'
import {isDeepStrictEqual} from 'node:util'
import {appendFileSync} from 'node:fs'
import {verifyTransfers} from './transfer-contract.js'
import {inspectPrediction} from './runnable-case.js'
import {validateCase} from './contract-probe.js'

const hash = bytes => createHash('sha256').update(bytes).digest('hex')
const read = file => JSON.parse(readFileSync(file,'utf8'))
function publish(file, value) {
  const tmp=file+'.'+randomUUID(), fd=openSync(tmp,'wx',0o600)
  try {
    try { writeFileSync(fd,JSON.stringify(value)); fsyncSync(fd) } finally {closeSync(fd)}
    try {linkSync(tmp,file)} catch(error) {if(error.code!=='EEXIST') throw error}
  } finally {unlinkSync(tmp)}
  return read(file)
}

// Register the prediction separately from executing it: no branch code or
// resulting CLI output can be substituted for an oracle after dispatch.
export function parentContract({hasAcceptedHistory,wholeNetworkCase,stateDirectory,baselineDirectory,workspaceRoot,publicInputs,parentPaths,sourceDigest,probe}) {
  const dir=join(stateDirectory,'parent-contract-r2'), file=join(dir,'prediction.json')
  const cases=join(stateDirectory,'contract-probes')
  mkdirSync(dir,{recursive:true,mode:0o700})
  const samples=publicInputs.map(p=>read(join(workspaceRoot,p)))
  const baseline=read(join(baselineDirectory??stateDirectory,'public-baseline.json'))
  const rootEdits=()=>parentPaths.filter(p=>{
    const start=baseline.find(r=>r.path===p)
    return start && existsSync(join(workspaceRoot,p)) && hash(readFileSync(join(workspaceRoot,p)))!==start.sha256
  })
  const plan=()=>existsSync(file)?read(file):null
  function prepare(args, offer, blindProof) {
    if(wholeNetworkCase && !blindProof) throw new Error('Independent prediction receipt required')
    const spec=validateCase(args)
    let inputSmoke
    if(wholeNetworkCase){
      const publicKeys=Object.keys(read(join(workspaceRoot,'public_expected.json')))
      const log=(rec)=>appendFileSync(join(dir,'input-smoke.jsonl'),JSON.stringify({time:Date.now(),caseSha256:hash(JSON.stringify(spec)),...rec})+'\n')
      try { inputSmoke=inspectPrediction(spec,publicKeys)
        inputSmoke.correspondence=verifyTransfers(spec,spec.assertions[0].expected,readFileSync(join(workspaceRoot,'TASK.md'),'utf8')) } catch(err) {
        log({status:'rejected',reason:err.message});throw err
      }
      log(inputSmoke)
    }
    if (!samples.length || samples.some(p=>isDeepStrictEqual(p,spec.input))) throw new Error('Use a distinct input derived from the public cross-component contract')
    const predictionTiming=hasAcceptedHistory() ? 'post-dispatch-blindness-unverified' : 'before-first-recorded-SP-acceptance'
    const record=publish(file,{version:1,predictionTiming,...(blindProof?{blindProof:{...blindProof,predictionTiming}}:{}),...(inputSmoke?{inputSmoke}:{}),caseSha256:hash(JSON.stringify(spec)),spec,registeredAtUnixMs:Date.now(),
      offerId:offer?.offerId??null,offerStatus:offer?.status??null})
    if (!isDeepStrictEqual(spec,record.spec)) throw new Error('The original prediction is frozen; verify the original case')
    return {status:'planned',...(inputSmoke?{inputSmoke}:{}),caseSha256:record.caseSha256,registeredAtUnixMs:record.registeredAtUnixMs}
  }
  function integration(offer) {
    const paths=rootEdits()
    if (paths.length && offer && ['accepted','delivered'].includes(offer.status)) {
      publish(join(dir,'parent-integration.json'),{observedAtUnixMs:Date.now(),offerId:offer.offerId,offerStatus:offer.status,
        paths:paths.map(p=>({path:p,sha256:hash(readFileSync(join(workspaceRoot,p)))}))})
    }
    return {ready:!parentPaths.length||paths.length>0,paths:parentPaths}
  }
  function receipts(p) {
    if(!p || !existsSync(cases)) return []
    return readdirSync(cases).filter(n=>/^[a-f0-9-]{36}\.json$/.test(n))
      .map(n=>read(join(cases,n))).filter(r=>r.caseSha256===p.caseSha256 && isDeepStrictEqual(r.spec,p.spec))
  }
  function result(r) {
    return {status:r.status,caseSha256:r.caseSha256,sourceDigest:r.sourceDigest,probeId:r.probeId,
      attemptId:r.attemptId,retest:r.retest,error:r.error,checks:r.checks??[],...(r.correspondence?{correspondence:r.correspondence}:{}),...(r.status==='failed'?{next:
        'Inspect this case versus the public rule. Repair an implementation defect and call sp_verify_root for the identical-case retest. If the prediction itself is defective, preserve it and explain.'}:{})}
  }
  async function execute(signal) {
    const p=plan()
    if(!p) return {status:'missing-plan',next:'Call sp_plan_contract with an independent visible specification case, then call sp_verify_root.'}
    const prior=receipts(p), current=prior.find(r=>r.sourceDigest===sourceDigest())
    if(current) return result(current)
    const unretested=prior.find(r=>r.status==='failed' && !r.retest && !prior.some(other=>other.retest && other.probeId===r.probeId))
    // The broker owns both case and exact-retest limits. Reuse its receipts on
    // restart and keep its original diagnostics if a case cannot be executed.
    try {return result(await probe.run(unretested?{retestId:unretested.probeId}:p.spec,signal))}
    catch(error) {return {status:'unavailable',caseSha256:p.caseSha256,reason:String(error.message).slice(0,240)}}
  }
  function currentResult() {
    const p=plan(), rows=receipts(p), current=rows.find(r=>r.sourceDigest===sourceDigest())
    return current?result(current):{status:p?'unexecuted-for-current-source':'missing-plan',...(p?{caseSha256:p.caseSha256}:{})}
  }
  return {prepare,plan,integration,execute,currentResult}
}
