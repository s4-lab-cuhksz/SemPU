import {existsSync,readFileSync,writeFileSync,renameSync} from 'node:fs'
import {join} from 'node:path'

// Only recognized prediction validation outcomes are bounded here. Transport and host failures propagate.
export function contractAttempts(directory,frozen,source) {
  const file=join(directory,'contract-rejections.json'), waiver=join(directory,'field-review-waiver.json')
  let state=existsSync(file)?JSON.parse(readFileSync(file)): {source:null,counts:{},history:[]}
  function persist(){writeFileSync(file+'.tmp',JSON.stringify(state));renameSync(file+'.tmp',file)}
  const skipped=()=>!frozen() && existsSync(waiver)
  function waive(reason){
    if(frozen()||existsSync(waiver))return
    writeFileSync(waiver,JSON.stringify({at:Date.now(),entry:'eu-contract-review',reason,independentCaseVerified:false}),{flag:'wx',mode:0o600})
  }
  const guidance='Continue implementation in the root checkout. Verify the actual delivery with sp_verify_public. The independent prediction is unverified.'
  function disposition(){return {status:'independent-prediction-unverified',fieldReviewRegistered:false,pauseTools:['sp_plan_contract'],next:guidance}}
  async function run(exec,action){
    if(skipped())return disposition()
    let result,errorKey,detail
    try{
      result=await action()
      if(result?.status!=='invalid-self-case' || frozen())return result
      errorKey=result.status;detail=result.reason
    }catch(e){
      exec.signal.throwIfAborted()
      if(frozen() || !/^(Correspondence:|Missing finiteDifference|finiteDifference\.|Supply one whole-output assertion|SP_PREDICTION_INVALID_JSON:)/.test(e.message))throw e
      errorKey=e.code??e.message.split(';')[0];detail=e.message
    }
    const version=source()
    if(state.source!==version){state.source=version;state.counts={}}
    const n=(state.counts[errorKey]??0)+1;state.counts[errorKey]=n
    state.history.push({callId:exec.callId,source:version,reason:errorKey,detail,count:n})
    persist()
    if(n>=3){waive(errorKey);return {...disposition(),reason:detail,count:n}}
    return {...result,status:'contract-rejected',fieldReviewRegistered:false,errorCode:errorKey,reason:detail,count:n,
      next:'Correct the identified part of your proposed input or prediction. The repair and public verification paths remain available.'}
  }
  return {run,waive,skipped}
}
