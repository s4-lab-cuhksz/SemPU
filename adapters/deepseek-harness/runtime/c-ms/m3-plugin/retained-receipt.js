import {createHash} from 'node:crypto'
import {readFileSync} from 'node:fs'
import {join} from 'node:path'
import {safePath} from './workspace.js'
const digest = bytes => createHash('sha256').update(bytes).digest('hex')
import {pairProof} from './integration-pair.mjs'
import {consumerEvidence} from './consumer-evidence.mjs'
export function retainedReceipt(directory,expected,exportPaths) {
  const read = name => JSON.parse(readFileSync(join(directory,name),'utf8'))
  const decision=read('retention-selected.json'), id=decision.checkId
  if(typeof id!=='string'||!(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/).test(id)||
     decision.sourceDigest!==expected) throw Error('Invalid retained identity')
  const check=read('public-check-'+id+'.json')
  if(check.checkId!==id||check.sourceDigest!==expected||check.passed!==true) throw Error('Missing passing retained public check')
  const artifacts=new Map(check.artifacts.map(r=>[r.path,r.sha256]))
  if(artifacts.size!==exportPaths.size || artifacts.size!==check.artifacts.length ||
     [...exportPaths].some(p=>!artifacts.has(p))) throw Error('Retained artifact manifest differs')
  const tree=[],seen=new Set()
  for(const row of read('retention-'+id+'.json')) {
    if(!safePath(row.path)||seen.has(row.path)||typeof row.executable!=='boolean'||typeof row.bytes!=='string')
      throw Error('Malformed retained snapshot')
    seen.add(row.path)
    const bytes=Buffer.from(row.bytes,'base64')
    if(bytes.toString('base64')!==row.bytes || digest(bytes)!==row.sha256) throw Error('Retained snapshot digest mismatch')
    if(artifacts.has(row.path)){
      if(artifacts.get(row.path)!==row.sha256) throw Error('Retained artifact digest mismatch')
      artifacts.delete(row.path)
    } else tree.push({path:row.path,sha256:row.sha256,executable:row.executable})
  }
  if(artifacts.size || digest(JSON.stringify(tree))!==expected) throw Error('Incomplete retained source tree')
  return {integrationPair:pairProof(directory,check),consumerReview:consumerEvidence(check.consumerReview),selectedCheckId:id,selectedDigest:expected,retainedReady:true}
}
