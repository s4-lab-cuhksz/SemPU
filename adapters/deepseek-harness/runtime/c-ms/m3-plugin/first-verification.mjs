import {existsSync,realpathSync,writeFileSync} from 'node:fs'
import {join,relative,resolve} from 'node:path'

const instruction='Freeze an input and predicted fields once with sp_plan_contract. Add a contrast and independent rule only when competing explanations affect adoption. If no defensible case exists, give publicOnlyReason to sp_verify_public.'
export function beforeFirstVerification(directory,ready){
  const prompt=join(directory,'before-first-public-verification.json'), waiver=join(directory,'field-review-waiver.json')
  const saveOnce=(file,value)=>{
    try{writeFileSync(file,JSON.stringify(value),{flag:'wx',mode:0o600});return true}
    catch(e){if(e.code==='EEXIST')return false;throw e}
  }
  const state=()=>ready()?'registered':existsSync(waiver)?'waived':existsSync(prompt)?'requested':'open'
  const gate=(entry,reason)=>{
    const phase=state()
    if(phase==='registered'){
      saveOnce(join(directory,'integration-pair-observed'),{entry,at:Date.now()})
      return null
    }
    if(phase==='waived')return null
    if(phase==='requested'&&(entry==='native-stop'||(entry==='verify'&&typeof reason==='string'&&reason.trim().length>=8))){
      saveOnce(waiver,{at:Date.now(),entry,reason:entry==='native-stop'?'native-stop-without-registration':reason.trim().slice(0,320)})
      return null
    }
    saveOnce(prompt,{at:Date.now(),entry})
    return {status:'field-prediction-requested',verified:false,outputExposed:false,next:instruction}
  }
  gate.state=state
  return gate
}

// Parent-only tools. Public specifications and source remain readable.
// Commands outside the small navigation subset can execute candidate code.
export function beforeParentOutput(exec,gate,workspace){
  if(gate.state()==='waived')return
  if(exec.name==='bash'){
    const cmd=String(exec.arguments?.command??'').trim()
    if(/^(?:pwd|ls(?: -[alh]+)?(?: \/work)?|find \/work -type f(?: \| head -\d{1,3})?)$/.test(cmd))return
  }else if(exec.name==='read'){
    let rel
    try{rel=relative(workspace,realpathSync(resolve(workspace,exec.arguments.file_path)))}catch{return}
    if(!rel.startsWith('..') && !/(^|\/)(?:outputs|result\.json)(?:\/|$)/.test(rel) &&
      (/\.(?:py|md|toml)$/.test(rel)||/(^|\/)(?:[^/]*expected|[^/]*input|contract|components|work_units)\.json$/.test(rel)))return
  }else if(!['sp_reference_case','sp_check_boundary','sp_probe_contract','wait_agent'].includes(exec.name))return
  return gate('tool:'+exec.name)?.next
}
