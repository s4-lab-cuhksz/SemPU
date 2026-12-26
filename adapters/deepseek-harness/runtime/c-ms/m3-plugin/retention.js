import {createHash} from 'node:crypto'
import {isDeepStrictEqual} from 'node:util'

const digest = value => createHash('sha256').update(JSON.stringify(value)).digest('hex')
export const witnessHelp = 'From the public contract choose a consequential choice between two plausible implementations. Consider collisions within one batch, preservation of untouched state, or a tie at all higher priorities; for a state transition or a handoff consider the complete new state or identity in both directions. Choose only applicable rules. Freeze one small input, its entire predicted result (path ""), and rivalOutput, the different ENTIRE output the alternative would give on that SAME input. Quote the public rule and explain your calculation. A second independent witness can be registered as additional:true while another prediction is disputed.'

export function witness(spec,rival) {
  const complete=spec.assertions.find(a=>a.path==='' && Object.hasOwn(a,'expected'))
  if(!complete || rival===undefined || isDeepStrictEqual(complete.expected,rival))
    throw Error('Need two distinguishable complete predictions before executing this case. '+witnessHelp)
  return {expectedHash:digest(complete.expected),rivalHash:digest(rival)}
}

// Every protection key identifies a frozen prediction AND one observed field.
// Never transfer credit between different inputs/expectations or versions.
export function observed(cases,source) {
  const green=[], discriminating=[]
  for(const c of Object.values(cases)){
    const r=c.receipts.at(-1), h=c.fieldHistory?.at(-1)
    if(!r || r.sourceDigest!==source || h?.attemptId!==r.attemptId) continue
    for(const f of h.items) if(f.status==='passed') green.push(r.caseSha256+'/'+f.id)
    if(r.status==='passed' && (c.witness || c.receipts.some(old=>old.status==='failed' && old.caseSha256===r.caseSha256)))
      discriminating.push(r.caseSha256)
  }
  return {green:[...new Set(green)].sort(),discriminating:[...new Set(discriminating)].sort()}
}
export function promotion(saved,source,proof) {
  if(!saved) return 'initial-public-pass'
  const available=new Set(proof.green)
  if(saved.green.some(k=>!available.has(k))) return null
  if(saved.sourceDigest===source) return 'refresh-evidence'
  if(!proof.discriminating.length || !(proof.green.some(k=>!saved.green.includes(k)) ||
     proof.discriminating.some(k=>!saved.discriminating.includes(k)))) return null
  return 'improved-and-replayed'
}
export function stagnation(c,path,identity) {
  const r=c.receipts.at(-1)
  const key=digest([r.sourceDigest,r.caseSha256,path])
  const routing=c.retentionAttempts??={}
  const s=routing[key]??={seen:[],duplicates:0}
  if(s.seen.includes(identity)) {
    s.duplicates++
    if(s.alternate) return 'defer-unresolved'
    return s.duplicates>=2?'needs-alternate':'cached'
  }
  if(s.duplicates>=2 && s.alternate) return 'defer-unresolved'
  if(s.duplicates>=2) s.alternate=identity
  s.seen.push(identity)
  return 'evaluate'
}

