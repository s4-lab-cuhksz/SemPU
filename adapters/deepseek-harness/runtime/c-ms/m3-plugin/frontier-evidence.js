import {FRONTIER, ProposalError} from './frontier-rules.js'

const maxEntries = FRONTIER.evidenceIds
const compare = (a,b) => a<b ? -1 : a>b ? 1 : 0

function stringList(target, field, value, limit, itemLength) {
  if (!Array.isArray(value) || value.length>limit ||
      value.some(v=>typeof v!=='string' || !v.trim() || v.length>itemLength)) {
    throw new ProposalError('invalid-candidate-field', [{target,field,problem:'expected-bounded-string-list',
      maxItems:limit,maxItemLength:itemLength}])
  }
  return [...new Set(value)].sort(compare)
}

/** Resolve only host-observed reads; an extra source cited as background is not necessarily read by a worker. */
export function bindEvidence(item, observed) {
  const target = item.id
  const byId = new Map(observed.map(e=>[e.id,e]))
  const byPath = new Map(observed.map(e=>[e.path,e]))
  const ids = stringList(target,'evidenceIds',item.evidenceIds===undefined ? [] : item.evidenceIds,maxEntries,100)
  const issues = []
  for (const id of ids) {
    if (byId.has(id)) continue
    const sequence = /^ev-(\d+)-/.exec(id)?.[1]
    const match = observed.find(e=>String(e.seq)===sequence)
    const issue = {target,field:'evidenceIds',problem:'unknown-id',value:id,fix:'Use an ID from the current frontier notice for a required read, or defer this target.'}
    if (match) Object.assign(issue,{observedId:match.id,observedPath:match.path})
    issues.push(issue)
  }
  const paths = [...new Set(ids.filter(id=>byId.has(id)).map(id=>byId.get(id).path))].sort(compare)
  if (item.readPaths !== undefined) issues.push({target,field:'readPaths',problem:'host-resolved-field'})
  if (!paths.length && !issues.length) issues.push({target,field:'evidenceIds',problem:'empty-required-reads',
    fix:'Use IDs for necessary observed reads, or report a narrower frontier.'})
  if (issues.length) throw new ProposalError('invalid-evidence-reference',issues)
  const cited = new Set([...paths.map(path=>byPath.get(path)),...ids.map(id=>byId.get(id))])
  const evidence = [...cited].sort((a,b)=>compare(a.path,b.path))
  return {readPaths:paths,evidenceIds:evidence.map(e=>e.id),evidence}
}

function overlaps(a,b) {
  return a===b || a.startsWith(b+'/') || b.startsWith(a+'/')
}

/** Explain genuine dependencies separately from a legitimate parent choice to report only zero/one items. */
export function conflicts(items) {
  if (items.length!==2) return []
  const [left,right] = items
  const issues=[]
  for (const item of items) {
    for (const needs of item.dependsOn) {
      issues.push({target:item.id,field:'dependsOn',problem:'declared-dependency',needs})
    }
  }
  if (left.goal.toLowerCase()===right.goal.toLowerCase()) {
    issues.push({target:right.id,field:'goal',problem:'duplicate-goal',otherTarget:left.id})
  }
  for (const path of left.writes) {
    for (const otherPath of right.writes.filter(p=>overlaps(p,path))) {
      issues.push({target:left.id,field:'writes',problem:'write-write-conflict',path,otherTarget:right.id,otherPath})
    }
  }
  for (const [reader,writer] of [[left,right],[right,left]]) {
    for (const path of reader.readPaths) {
      for (const otherPath of writer.writes.filter(p=>overlaps(p,path))) {
        issues.push({target:reader.id,field:'readPaths',problem:'read-write-conflict',path,otherTarget:writer.id,otherPath})
      }
    }
  }
  return issues
}

export function validationTargets(item) {
  return stringList(item.id,'validationTargets',item.validationTargets===undefined ? [] : item.validationTargets,4,240)
}

/** Commands are registered checks, never proof of a passing check. Estimates stay attributed to their author. */
export function criticProfile(item, target, actual) {
  const {id,goal,acceptance,writes,dependsOn,readPaths,remainingWork,sharedLogic,integrationRisk,validationRisk} = item
  const evidence = item.evidence.map(({path,sha256,observedSha256,summary})=>({path,sha256,observedSha256,summary}))
  const estimates = {remainingWork,sharedLogic,integrationRisk,validationRisk}
  return {id,goal,acceptance,writes,dependsOn,readPaths,evidence,...estimates,validationTargets:item.validationTargets,
    parentAssessment:{...estimates, validationTargets:item.validationTargets,acceptance},
    hostObserved:{readPaths:readPaths.map(path=>({path,evidenceId:item.evidence.find(e=>e.path===path).id})),
      registeredLocalCheck:target.publicCheck??null,wholeTaskChecks:actual.facts.filter(f=>f.kind==='contract-probe'||f.kind==='public-check')},
    unknownAssessmentFields:Object.keys(estimates).filter(k=>estimates[k]==='unknown').concat(item.validationTargets.length?[]:['validationTargets'])}
}
