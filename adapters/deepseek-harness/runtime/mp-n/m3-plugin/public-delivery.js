import {pairProof} from './integration-pair.mjs'
import {deliveryProof,chooseCandidate,artifactRepairs} from './candidate-retention.mjs'
import {retainedReceipt} from './retained-receipt.js'
import {createHash,randomUUID} from 'node:crypto'
import {existsSync,lstatSync,readFileSync,readdirSync,realpathSync,openSync,closeSync,fsyncSync,linkSync,renameSync,unlinkSync,mkdirSync,rmdirSync,writeFileSync} from 'node:fs'
import {join,dirname,relative,sep} from 'node:path'
import {safePath} from './workspace.js'
import {sandboxRequest} from './sandbox-client.mjs'
import {commandMatches} from './operations.js'
import {ImmutablePublicInput} from './delivery-guard.mjs'

const hash=b=>createHash('sha256').update(b).digest('hex')
const same=(a,b)=>JSON.stringify(a)===JSON.stringify(b)
function save(file,data,replace=true) {
  const tmp=join(dirname(file),'.m3-'+randomUUID()),fd=openSync(tmp,'wx',0o600)
  try{try{writeFileSync(fd,data);fsyncSync(fd)}finally{closeSync(fd)}
    if(replace)renameSync(tmp,file);else linkSync(tmp,file)
  }finally{if(existsSync(tmp))unlinkSync(tmp)}
}
function readJSON(path){return JSON.parse(readFileSync(path,'utf8'))}
function safeFile(path) {
  const s=lstatSync(path)
  if(!s.isFile()||s.nlink!==1||s.size>4*1024*1024)throw new Error('Unsupported solver input or output file')
  return s
}
function paths(dir,exports,source,directories) {
  let bytes=0,count=0
  const out=[]
  const walk=p=>{
    for(const name of readdirSync(join(dir,p)).sort()){
      const rel=p?p+'/'+name:name, full=join(dir,rel),stat=lstatSync(full)
      if(++count>4096||!safePath(rel)) throw new Error('Invalid public workspace tree')
      if(stat.isDirectory()){ directories?.push(rel);walk(rel);continue }
      safeFile(full)
      if(exports.has(rel))continue
      const data=readFileSync(full)
      bytes+=data.length
      if(bytes>64*1024*1024)throw new Error('Public input exceeds maximum')
      out.push({path:rel,sha256:hash(data),executable:!!(stat.mode&0o111)})
      source?.set(rel,data)
    }
  }
  walk('')
  return out
}
function secureParent(dir,rel){
  let p=dir
  for(const part of rel.split('/').slice(0,-1)){
    p=join(p,part); if(!existsSync(p))mkdirSync(p)
    if(!lstatSync(p).isDirectory()||realpathSync(p)!==p)throw new Error('Untrusted delivery ancestor')
  }
}
function flatMap(rows){return new Map(rows.map(x=>[x.path,x]))}
export function checkArtifacts(rows,exports,success) {
  if(!Array.isArray(rows))throw new Error('Missing trusted broker artifacts')
  const files=new Map()
  let size=0
  for(const r of rows){
    if(!r||!exports.has(r.path)||files.has(r.path)||!(/^[a-f0-9]{64}$/.test(r.sha256))||
      typeof r.base64!=='string'||r.base64.length>6*1024*1024)throw new Error('Invalid broker artifact record')
    const b=Buffer.from(r.base64,'base64')
    if(b.toString('base64')!==r.base64||hash(b)!==r.sha256||(size+=b.length)>12*1024*1024)throw new Error('Invalid broker artifact content')
    files.set(r.path,b)
  }
  if(success&&files.size!==exports.size)throw new Error('Successful build missing registered artifact')
  return files
}

export function publicDelivery(config,stateDirectory) {
  const root=realpathSync(config.workspaceRoot),scratch=realpathSync(config.rootCheck.directory)
  const exports=new Set(config.exportPaths), writes=new Set(config.rootCheck.repairPaths||[])
  if(!exports.size||exports.size!==config.exportPaths?.length||![...exports].every(safePath)||
    [...exports].some(p=>writes.has(p)))throw new Error('Invalid public artifact registration')
  const baselinePath=join(stateDirectory,'public-baseline.json')
  if(!existsSync(baselinePath))save(baselinePath,JSON.stringify(paths(root,exports)),false)
  const base=flatMap(readJSON(baselinePath))
  const openHelper=rel=>safePath(rel)&&!base.has(rel)&&!exports.has(rel)&&
    /^[A-Za-z][A-Za-z0-9_]*\.py$/.test(rel.split('/').at(-1))&&!['sitecustomize.py','usercustomize.py','conftest.py'].includes(rel.split('/').at(-1))&&
    (rel.split('/').length===1||config.legacyImplementationDirs.includes(dirname(rel)))
  const current=()=>{
    const contents=new Map(),directories=[],tree=paths(root,exports,contents,directories),next=flatMap(tree)
    for(const key of new Set([...next.keys(),...base.keys()])){
      if(!writes.has(key)&&!openHelper(key)&&!same(base.get(key),next.get(key)))throw new ImmutablePublicInput(key)
    }
    return {contents,tree,directories,sourceDigest:hash(JSON.stringify(tree))}
  }
  const attemptPath=join(stateDirectory,'codex-public-attempt.json')
  let busy=false
  const checkPath=join(stateDirectory,'m3-public-latest.json')
  const scratchLedger=join(stateDirectory,'public-scratch.json')
  function artifactFingerprint(){
    return hash(JSON.stringify([...exports].sort().map(name=>{
      const path=join(root,name)
      if(!existsSync(path))return [name,null]
      safeFile(path)
      if(realpathSync(path)!==path)throw Error('Unsafe artifact fingerprint')
      return [name,hash(readFileSync(path))]
    })))
  }
  function verifyStored(outcome){
    if(outcome.outputFingerprint && artifactFingerprint()!==outcome.outputFingerprint)
      throw Error('Registered output set changed since public verification')
    if(current().sourceDigest!==outcome.sourceDigest)throw new Error('Source changed since public verification')
    for(const f of outcome.artifacts){
      const path=join(root,f.path)
      safeFile(path)
      if(realpathSync(path)!==path||hash(readFileSync(path))!==f.sha256)throw new Error('Delivered artifact changed')
    }
  }
  return {
    retainedReceipt:expected=>retainedReceipt(stateDirectory,expected,exports),
    checkedPublic() {
      if(busy || !existsSync(checkPath))return {status:'public-check-required',passed:false}
      const result=readJSON(checkPath)
      if(existsSync(attemptPath)) {
        const attempt=readJSON(attemptPath)
        if(attempt.status!=='ended' || attempt.checkId!==result.checkId)
          return {status:'public-attempt-unverified',passed:false,reason:attempt.reason??attempt.status}
      }
      try { verifyStored(result) }
      catch(e){return {status:'public-delivery-invalid',passed:false,checkId:result.checkId,reason:String(e.message)}}
      return result.passed ? result : {...result,status:'public-check-failed'}
    },
    closeDisputed(unresolved) {
      if(busy || !Array.isArray(unresolved) || !unresolved.length) return null
      const index=join(stateDirectory,'retention-selected.json')
      if(!existsSync(index) || !existsSync(checkPath)) return null
      const retained=readJSON(index),report=readJSON(checkPath)
      if(!report.passed || retained.sourceDigest!==report.sourceDigest || current().sourceDigest!==report.sourceDigest ||
         !existsSync(join(stateDirectory,'retention-'+retained.checkId+'.json'))) return null
      verifyStored(report)
      const outcome={status:'submitted_with_unresolved_self_check',certified:false,publicPassed:true,
        checkId:report.checkId,selectedCheckId:retained.checkId,sourceDigest:report.sourceDigest,unresolved}
      save(join(stateDirectory,'unresolved-submission-'+report.checkId+'.json'),JSON.stringify(outcome))
      return outcome
    },
    selectedSource() {
      const index=join(stateDirectory,'retention-selected.json')
      return existsSync(index)?readJSON(index).sourceDigest:null
    },
    retain(report,proof,options) {
      if(!report.passed) return null
      verifyStored(report)
      const index=join(stateDirectory,'retention-selected.json')
      const prior=existsSync(index)?readJSON(index):null
      proof=deliveryProof(proof,report)
      const paired=pairProof(stateDirectory,report)
      if(paired){
        proof.integrationPair=paired
        if(paired.status==='passed' && paired.independentRuleFrozen===true && !paired.regressions?.length){
          const key='paired/'+paired.caseId
          proof.green=[...new Set([...proof.green,key])].sort()
          if(paired.repaired)
            proof.discriminating=[...new Set([...proof.discriminating,key])].sort()
        }
      }
      const reason=chooseCandidate(prior,report.sourceDigest,proof,options)
      if(!reason) return {status:'candidate-isolated',selected:prior.sourceDigest}
      const bundle=join(stateDirectory,'retention-'+report.checkId+'.json')
      if(!existsSync(bundle)){
        const {contents,tree}=current()
        const all=tree.map(row=>({...row,bytes:contents.get(row.path).toString('base64')}))
        for(const a of report.artifacts)all.push({path:a.path,sha256:a.sha256,executable:false,bytes:readFileSync(join(root,a.path)).toString('base64')})
        save(bundle,JSON.stringify(all),false)
      }
      const decision={sourceDigest:report.sourceDigest,checkId:report.checkId,reason,...proof}
      if(reason==='artifact-repaired-and-replayed'){
        const transitions=artifactRepairs(prior,proof)
        decision.artifactRepair=transitions.length?transitions:prior.artifactRepair
      }
      save(index,JSON.stringify(decision))
      return {status:reason,selected:report.sourceDigest}
    },
    openHelper,
    baselinePublic:()=>[...base.values()].filter(f=>!writes.has(f.path)),
    ready(evidence) {
      const required=config.legacyPrerequisites
      if (!required.length) return true
      if(!existsSync(checkPath)) return false
      try {
        const receipt=readJSON(checkPath)
        if (receipt.sourceDigest!==current().sourceDigest) return false
        return required.every(p=>{
          const a=receipt.artifacts.find(x=>x.path===p), full=join(root,p)
          return a && evidence.some(e=>e.path===p && e.sha256===a.sha256) &&
            realpathSync(full)===full && hash(readFileSync(full))===a.sha256
        })
      } catch { return false }
    },
    frontierDigest:()=>hash(JSON.stringify(paths(root,new Set()))),
    sourceDigest:()=>current().sourceDigest,
    async verify(signal,route) {
      if(busy)throw new Error('Public verification already running')
      busy=true
      try{
        save(attemptPath,JSON.stringify({status:'checking'}))
        const {contents,tree,directories,sourceDigest}=current(), previous=existsSync(scratchLedger)?readJSON(scratchLedger):{tree:[],directories:[]}
        const oldDirs=[],actual=paths(scratch,new Set(),null,oldDirs)
        if(!same(previous.tree,actual)||!same(previous.directories,oldDirs))throw new Error('Public verification checkout was modified')
        // Only remove paths owned by this root's previous trusted snapshot.
        for(const f of actual)unlinkSync(join(scratch,f.path))
        for(const p of oldDirs.reverse())rmdirSync(join(scratch,p))
        for(const p of directories)mkdirSync(join(scratch,p))
        for(const f of tree){secureParent(scratch,f.path);writeFileSync(join(scratch,f.path),contents.get(f.path),{flag:'wx',mode:f.executable?0o755:0o644})}
        save(scratchLedger,JSON.stringify({tree,directories}))
        const reply=await sandboxRequest(config.brokerSocket,{branchId:config.rootCheck.workerId,op:'check'},{signal})
        signal.throwIfAborted()
        commandMatches(reply,config.rootCheck.argv)
        if(!same(paths(scratch,new Set()),tree)||current().sourceDigest!==sourceDigest)throw new Error('Public input changed during build')
        const passed=reply.exitCode===0, files=checkArtifacts(reply.artifacts,exports,passed)
        for(const [p,b] of files){
          secureParent(root,p)
          const path=join(root,p); if(existsSync(path))safeFile(path)
          save(path,b)
        }
        const report={outputFingerprint:artifactFingerprint(),consumerReview:reply.consumerReview??{kind:'consumer',status:'not-run',reason:passed?'missing-probe-receipt':'public-build-failed',checks:[]},checkId:randomUUID(),route,passed,exitCode:reply.exitCode,sourceDigest,artifacts:[...files].map(([path,b])=>({path,sha256:hash(b),size:b.length})),
          missingOutputs:[...exports].filter(p=>!files.has(p)),stdout:String(reply.stdout||'').slice(-4096),stderr:String(reply.stderr||'').slice(-4096)}
        verifyStored(report)
        save(join(stateDirectory,'public-check-'+report.checkId+'.json'),JSON.stringify(report),false)
        save(checkPath,JSON.stringify(report))
        save(attemptPath,JSON.stringify({status:'ended',checkId:report.checkId}))
        return report
      }catch(error){
        save(attemptPath,JSON.stringify({status:'failed',reason:String(error.message).slice(0,500)}))
        throw error
      }finally{busy=false}
    },
    submit() {
      if (busy||!existsSync(checkPath))throw new Error('Run the public build on this source before submitting')
      const report=readJSON(checkPath);verifyStored(report)
      const result={...report,integrationPair:pairProof(stateDirectory,report),status:report.passed?'verified':'submitted_with_public_failure'}
      save(join(stateDirectory,'submit-'+report.checkId+'.json'),JSON.stringify(result))
      return result
    }
  }
}
