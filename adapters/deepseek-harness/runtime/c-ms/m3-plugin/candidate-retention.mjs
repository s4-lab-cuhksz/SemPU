import {consumerProof} from './parent-verification.mjs'
import {promotion} from './retention.js'

const sha = value => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value)
const attributable = new Set(['duplicate-regular-path','unreadable-commit'])

// Bind archive observations to the bytes of the actual public delivery receipt.
// Earlier registrations have no artifact ledger and retain their ordinary proof rules.
export function deliveryProof(parentProof, report) {
  const review = report.consumerReview
  const rows = review?.checks ?? []
  const artifacts = new Map((report.artifacts ?? []).map(a=>[a.path,a.sha256]))
  const archiveRows = rows.filter(r=>r.kind==='archive')
  const archiveKeys = new Set(archiveRows.map(r=>'consumer/'+r.caseId))
  const valid = r => sha(r.artifactSha256) && artifacts.get(r.path)===r.artifactSha256 && sha(r.caseId)
  const projected = consumerProof(parentProof, {...review,
    checks:rows.filter(r=>r.kind!=='archive' || valid(r)),
    repairedCases:(review?.repairedCases??[]).filter(k=>!archiveKeys.has('consumer/'+k))})
  const archives = archiveRows.filter(valid).map(r=>({id:r.caseId,path:r.path,sha:r.artifactSha256,
    status:r.status,defect:r.defect??null}))
  const frozen = new Set(review?.inputFingerprints ?? [])
  const passed = new Set(rows.filter(r=>r.status==='passed').map(r=>r.caseId))
  const complete = review?.status==='passed' && rows.length>0 && frozen.size===rows.length &&
    passed.size===frozen.size && [...frozen].every(k=>passed.has(k)) && archiveRows.every(valid)
  return {...projected,archives,complete,artifactDigests:Object.fromEntries(artifacts)}
}

export function artifactRepairs(saved,proof) {
  return (saved?.archives??[]).flatMap(old=>{
    const item=proof.archives.find(r=>r.id===old.id && r.path===old.path)
    return item && old.sha!==item.sha && old.status==='failed' && attributable.has(old.defect)
      && item.status==='passed' ? [{caseId:item.id,path:item.path,from:old.sha,to:item.sha,defect:old.defect}] : []
  })
}

export function chooseCandidate(saved,source,proof,{preferLatest=false}={}) {
  if (!saved) return promotion(saved,source,proof)
  const available = new Set(proof.green)
  if (saved.green.some(k=>!available.has(k))) return null
  const current = new Map(proof.archives.map(r=>[r.id,r]))
  const previousFiles=saved.artifactDigests
  let changedBytes=previousFiles && (
    Object.keys(previousFiles).length!==Object.keys(proof.artifactDigests).length ||
    Object.entries(previousFiles).some(([path,hash])=>proof.artifactDigests[path]!==hash))
  for (const old of saved.archives??[]) {
    const item=current.get(old.id)
    if (!item || item.path!==old.path) return null
    if (item.sha!==old.sha) {
      changedBytes=true
      if (!proof.complete) return null
    }
  }
  if (proof.complete && artifactRepairs(saved,proof).length) return 'artifact-repaired-and-replayed'
  if (proof.complete && !changedBytes && source===saved.sourceDigest && saved.artifactRepair?.length)
    return 'artifact-repaired-and-replayed'
  if (changedBytes && saved.sourceDigest===source) {
    // Identical producer source can emit different bytes. A refresh alone
    // cannot establish which delivery is better.
    return null
  }
  // A newly green archive cannot combine with an OLD, unrelated parent witness
  // to manufacture a second promotion route. All prior greens were checked above.
  const archiveGreen=proof.archives.filter(r=>r.status==='passed').map(r=>'consumer/'+r.id)
  const promoted=promotion({...saved,green:[...new Set([...saved.green,...archiveGreen])]},source,proof)
  return promoted??(preferLatest?'current-public-pass-no-known-regression':null)
}

