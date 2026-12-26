import {MAX_CORRECTIONS} from './prediction-window.js'
import { createHash, randomUUID } from 'node:crypto'
import {
  closeSync, fsyncSync, linkSync, mkdirSync, openSync, readFileSync,
  readdirSync, realpathSync, statSync, unlinkSync, writeFileSync,
} from 'node:fs'
import { isAbsolute, join, relative, resolve, sep } from 'node:path'
import {frontierRejections} from './frontier-rejections.mjs'
import {FRONTIER, ProposalError, checkText} from './frontier-rules.js'
import {validateProposedTargets} from './workspace.js'
import {bindPlan} from './offer-policy.mjs'
import {bindEvidence, conflicts, criticProfile, validationTargets} from './frontier-evidence.js'

const digest = value => createHash('sha256').update(value).digest('hex')
const copy = value => structuredClone(value)
const MAX_EVIDENCE = 24
const MAX_FILE_BYTES = 1024 * 1024

// Compare the committed read's bounded excerpt and the on-disk file version
// separately. A partial native read is never reported as a full-file observation.
function fileVersion(root, input) {
  if (typeof input !== 'string' || !input || input.includes('\0')) return null
  try {
    const actual = realpathSync(resolve(root, input))
    const rel = relative(root, actual)
    if (!rel || rel === '..' || rel.startsWith('..' + sep) || isAbsolute(rel)) return null
    const stat = statSync(actual)
    if (!stat.isFile() || stat.size > MAX_FILE_BYTES) return null
    return { path: rel.split(sep).join('/'), sha256: digest(readFileSync(actual)) }
  } catch {
    return null
  }
}

// Snapshots are private to a root session. Publish a new revision with link()
// so that even two recovering host processes cannot acquire the same item.
function store(directory, owner) {
  const dir = join(directory, 'm3-roots', digest(owner))
  mkdirSync(dir, { recursive: true, mode: 0o700 })
  const initial = {
    schema: 5, rootId: owner, revision: 0, generation: 0, lastSeq: -1,
    evidence: [], facts: [], reports: [], window: -1, windowStep: 0,
    stepCount: 0, lastStepSeq: -1, evaluated: -1, evaluations: [], offers: []
  }
  function read() {
    const revisions = readdirSync(dir).filter(f => /^\d{12}\.json$/.test(f)).sort()
    if (!revisions.length) return copy(initial)
    const last = revisions.at(-1)
    const value = JSON.parse(readFileSync(join(dir, last), 'utf8'))
    if (value.schema !== 5 || value.rootId !== owner || value.revision !== Number(last.slice(0, 12))) {
      throw new Error('Malformed M5 control journal')
    }
    return value
  }
  function change(fn) {
    for (let attempt = 0;attempt < 5;attempt++) {
      const state = read()
      const { value, save = true } = fn(state)
      if (!save) return copy(value)
      state.revision++
      const file = join(dir, String(state.revision).padStart(12, '0') + '.json')
      const temp = join(dir, randomUUID() + '.tmp')
      const fd = openSync(temp, 'wx', 0o600)
      try {
        try {
          writeFileSync(fd, JSON.stringify(state))
          fsyncSync(fd)
        } finally { closeSync(fd) }
        try { linkSync(temp, file) }
        catch (e) { if (e.code === 'EEXIST') continue; throw e }
        if (process.platform === 'linux') {
          const dirFd = openSync(dir, 'r')
          try { fsyncSync(dirFd) } finally { closeSync(dirFd) }
        }
        return copy(value)
      } finally { unlinkSync(temp) }
    }
    throw new Error('M5 journal is busy; no new action authorized')
  }
  return { read, change }
}

function short(value, limit) {
  if (typeof value !== 'string') return null
  const s = value.trim()
  return s.length && s.length <= limit ? s : null
}

const serial = (reason, fields={}) => ({status:'serial', reason, ...fields})
const ordered = (a,b) => a < b ? -1 : a > b ? 1 : 0
const hashOf = value => digest(JSON.stringify(value))
const MAX_EVALUATIONS = 2
const FACT_KINDS = new Set(['write','edit','public-check','contract-probe'])

export function createReceiptId(offerId, itemId, childId, result) {
  return 'receipt-' + digest(JSON.stringify([offerId, itemId, childId, result])).slice(0, 24)
}

function workItems(items, targets, evidence) {
  if (!Array.isArray(items) || items.length > 2 || items.some(row=>!row || typeof row.id !== 'string')) {
    throw new ProposalError('invalid-target-list',[{field:'items',problem:'expected-up-to-two-registered-targets',expectedIds:targets.map(t=>t.id)}])
  }
  const ids = new Set(items.map(i=>i.id))
  const permitted = targets.filter(t=>ids.has(t.id))
  if (ids.size!==items.length || permitted.length!==items.length) {
    throw new ProposalError('invalid-target-list',[{field:'items',problem:'unknown-or-duplicate-target',expectedIds:targets.map(t=>t.id)}])
  }
  validateProposedTargets(items,permitted)
  checkText(items)
  const selected=[], issues=[]
  for (const row of items) {
    const dependsOn = row.dependsOn ?? []
    if (!Array.isArray(dependsOn) || dependsOn.some(id=>!targets.some(t=>t.id===id))) {
      issues.push({target:row.id,field:'dependsOn',problem:'expected-registered-ids',expectedIds:targets.map(t=>t.id)})
      continue
    }
    const profile = {}
    for (const key of ['remainingWork','sharedLogic','integrationRisk','validationRisk']) {
      if (row[key] != null && !short(row[key],320)) {
        issues.push({target:row.id,field:key,problem:'expected-nonempty-text',maxLength:320})
      } else profile[key] = row[key]?.trim() ?? 'unknown'
    }
    try {
      selected.push({id:row.id,goal:row.goal.trim(),acceptance:row.acceptance.trim(),...profile,
        writes:[...row.writes].sort(),dependsOn:[...new Set(dependsOn)].sort(),
        ...bindEvidence(row,evidence),validationTargets:validationTargets(row)})
    } catch (error) {
      if (!(error instanceof ProposalError)) throw error
      issues.push(...error.issues)
    }
  }
  if (issues.length) throw new ProposalError('invalid-candidate',issues)
  return selected.sort((a,b)=>ordered(a.id,b.id))
}

function publicOffer(o) {
  if (!o) return null
  return {status:o.status, offerId:o.offerId, revision:o.revision, offerRevision:o.revision, generation:o.generation,
    items:o.items, critic:o.critic, runtimeCapacity:o.runtimeCapacity, ...(o.closure?.resolution?{conflictResolution:o.closure.resolution}:{}), reason:o.reason ?? o.critic.reason}
}

import {argumentBudgetMethods} from './control-input.mjs'
export function createController({rootId, workspace, journalDirectory, targets, critic, taskContext='',
  legacyReady=()=>true, previewOffer=null, sourceStamp=null, capacity=async()=>({canOverlapTwo:false,reason:'unbound-capacity'}), parentPaths=[],
  criticTimeoutMs=75000, maxOffers=1, relevantEvidence}) {
  if (!short(rootId,512) || !isAbsolute(journalDirectory) || !isAbsolute(workspace) || typeof critic!=='function' ||
      maxOffers!==1 || typeof taskContext!=='string' || !Array.isArray(targets) || ![0,2].includes(targets.length)) {
    throw new Error('Invalid M5 root context')
  }
  const root = realpathSync(workspace)
  mkdirSync(journalDirectory,{recursive:true,mode:0o700})
  const rel = relative(root,realpathSync(journalDirectory))
  if (!rel || (!isAbsolute(rel) && rel!=='..' && !rel.startsWith('..'+sep))) throw new Error('Control journal must be outside workspace')
  const journal = store(journalDirectory,rootId)
  const argumentBudget=argumentBudgetMethods(journal)
  const task = {excerpt:taskContext.slice(0,4096), sha256:digest(taskContext), truncated:taskContext.length>4096}
  const latest = s => s.offers.at(-1)
  const current = (s,id) => {
    const offer = latest(s)
    if (!offer || offer.offerId !== id) throw new Error('unknown-offer')
    return offer
  }
  const freshEvidence=s=>s.evidence.filter(e=>fileVersion(root,e.path)?.sha256===e.sha256)
  const rejected=frontierRejections(freshEvidence,relevantEvidence)
  const reportView=s=>({...view(s),evidence:freshEvidence(s)})
  const pathsCurrent = items => items.every(i=>i.evidence.every(e=>fileVersion(root,e.path)?.sha256===e.sha256))
  const pending = s => s.evaluations.some(e=>e.status==='pending' || e.awaitingTransport)
  const closed = s => latest(s) && !['offered','refresh-required'].includes(latest(s).status)
  const view = s => ({generation:s.generation, evidence:s.evidence, facts:s.facts, offer:publicOffer(latest(s)),
    eligible:targets.length===2 && legacyReady(s.evidence) && s.evidence.length>0 && !closed(s) && s.evaluated<s.generation && !pending(s) && s.evaluations.length<MAX_EVALUATIONS})

  function material(s,items) {
    const reads = items.flatMap(i=>i.evidence.map(e=>e.path))
    const writes = items.flatMap(i=>i.writes)
    const paths = [...new Set([...reads,...writes])].sort()
    const files = paths.map(path=>({path, sha256:fileVersion(root,path)?.sha256 ?? null,
      observed:s.evidence.find(e=>e.path===path)?.observedSha256 ?? null}))
    const facts = s.facts.filter(f=>!f.path || paths.includes(f.path)).map(({seq,...fact})=>fact)
    return {files,facts,scope:items.map(({id,readPaths,writes,dependsOn})=>({id,readPaths,writes,dependsOn}))}
  }
  const deadline = o => o.offeredAt + FRONTIER.steps + (o.predictionCorrections?.length ?? 0)
  const parentVersions = () => parentPaths.map(p=>fileVersion(root,p)?.sha256??null)
  function graceCurrent(s,o) {
    return s.generation===o.generation && hashOf(parentVersions())===hashOf(o.parentVersions) &&
      pathsCurrent(o.items) && hashOf(material(s,o.items))===o.materialKey
  }
  function invalidateChanged(s) {
    const o = latest(s)
    if (o?.status==='offered' && hashOf(material(s,o.items))!==o.materialKey) o.status='refresh-required'
  }
  function stableStamp(s) {
    if(!sourceStamp) return null
    try {return hashOf([sourceStamp(),s.generation,s.evidence,s.facts])} catch {return null}
  }
  function stableGrace(s) {
    return Boolean(s.windowStamp && stableStamp(s)===s.windowStamp)
  }
  function remainingCorrections(s) {
    return Math.max(0, FRONTIER.steps + Number(stableGrace(s)) - (s.stepCount-s.windowStep))
  }
  function note(s,row) {
    s.reports.push(row)
    s.evaluated=s.generation
    return {value:row.reply}
  }
  function correction(s,reason,issues) {
    const exhausted=s.corrections.length>0 || remainingCorrections(s)<1
    const reply=serial(reason,{issues,remainingCorrections:exhausted?0:1,
      next:exhausted?'Continue the task with ordinary tools; a new observation can open a new report.':'Correct the report once using the bound schema.'})
    if(exhausted) return note(s,{generation:s.generation,reply})
    s.corrections.push({reason})
    return {value:reply}
  }
  return {
    argumentBudget,
    releaseBlockedDecision(){
      return journal.change(s=>{
        const o=latest(s)
        if(o?.status!=='offered')return {value:null,save:false}
        o.status='withdrawn';o.reason='decision-argument-limit'
        return {value:null}
      })
    },
    invalidReport(generation) {
      return journal.change(s=>generation===s.generation && s.window===generation && view(s).eligible
        ? correction(s,'SP_FRONTIER_INVALID_JSON',[])
        : {value:serial('no-live-report-window'),save:false})
    },
    observeRead({seq,path,text}) {
      if (!Number.isSafeInteger(seq) || seq<0 || typeof text!=='string' || !text.trim()) return null
      const file=fileVersion(root,path)
      if (!file) return null
      const observedSha256=digest(text)
      return journal.change(s=>{
        const prev=s.evidence.find(e=>e.path===file.path)
        if (seq<=s.lastSeq) return {value:prev?.seq===seq ? prev : null, save:false}
        s.lastSeq=seq
        if (prev?.sha256===file.sha256 && prev.observedSha256===observedSha256) return {value:prev}
        const e={...file, seq, id:'ev-'+seq+'-'+observedSha256.slice(0,12), observedSha256, summary:text.slice(0,320)}
        s.evidence=s.evidence.filter(old=>old.path!==e.path).concat(e).slice(-MAX_EVIDENCE)
        s.generation++
        invalidateChanged(s)
        return {value:e}
      })
    },
    observeFact({seq,kind,path,summary}) {
      if (!Number.isSafeInteger(seq) || seq<0 || !FACT_KINDS.has(kind) || !short(summary,4096)) return null
      const isWrite=kind==='write'||kind==='edit'
      const file=isWrite ? fileVersion(root,path) : null
      if (isWrite && !file) return null
      const fact={kind,path:file?.path??null,sha256:file?.sha256??null,summary:summary.slice(0,320)}
      return journal.change(s=>{
        if (seq<=s.lastSeq) return {value:null,save:false}
        s.lastSeq=seq
        const prev=s.facts.findLast(f=>f.path===fact.path && f.kind===kind)
        if (prev?.sha256===fact.sha256 && prev.summary===fact.summary) return {value:prev}
        const entry={...fact,seq}
        s.facts=s.facts.filter(f=>f.path!==fact.path || f.kind!==kind).concat(entry).slice(-MAX_EVIDENCE)
        s.generation++
        invalidateChanged(s)
        return {value:entry}
      })
    },
    advanceStep({seq}) {
      if (!Number.isSafeInteger(seq) || seq<0) return
      journal.change(s=>{
        if (seq<=s.lastStepSeq) return {value:null,save:false}
        s.lastStepSeq=seq
        s.stepCount++
        const o=latest(s)
        if (o && ['offered','refresh-required'].includes(o.status) && s.stepCount>deadline(o)) {
          o.status='expired'; o.reason='offer-window-expired'
        }
        return {value:null}
      })
    },
    frontier:()=>view(journal.read()),
    reportableEvidence(){
      const s=journal.read()
      if(targets.length!==2||!view(s).eligible)return null
      const evidence=freshEvidence(s)
      if(!evidence.length||!view({...s,evidence}).eligible||rejected.covers(s,evidence))return null
      const writable=targets.flatMap(t=>t.writes)
      const paths=[...new Set([...evidence.map(e=>e.path),...writable])].sort()
      const versions=paths.map(path=>[path,fileVersion(root,path)?.sha256??null])
      return {generation:s.generation,key:hashOf(versions)}
    },
    recoverWindow() {
      const s=journal.read()
      return !argumentBudget.blocked('sp_report_frontier',s) && !argumentBudget.blocked('sp_decide_offer',s) && view(s).eligible && !rejected.covers(s) && s.window===s.generation && (s.stepCount-s.windowStep<=FRONTIER.steps || (s.stepCount-s.windowStep===FRONTIER.steps+1 && stableGrace(s))) ? reportView(s) : null
    },
    takeWindow() {
      return journal.change(s=>{
        if (argumentBudget.blocked('sp_report_frontier',s) || argumentBudget.blocked('sp_decide_offer',s) || s.window>=s.generation || !view(s).eligible || rejected.covers(s)) return {value:null,save:false}
        s.window=s.generation; s.windowStep=s.stepCount; s.corrections=[]; s.windowStamp=stableStamp(s)
        return {value:reportView(s)}
      })
    },
    async report({generation,items,reason,deferred=[]}) {
      const proposalKey=hashOf([items??null,reason??null,deferred])
      const capacityBeforeCritic = items?.length===2 ? await capacity() : null
      const prep=journal.change(s=>{
        if (generation!==s.generation) return {value:serial('wrong-evidence-generation',{currentGeneration:s.generation}),save:false}
        const age=s.stepCount-s.windowStep
        const late=age===FRONTIER.steps+1 && items?.length===2 && targets.every(t=>items.some(i=>i?.id===t.id)) &&
          s.windowStamp && stableStamp(s)===s.windowStamp
        if (s.window!==generation || (age>FRONTIER.steps && !late)) return {value:serial('no-live-report-window'),save:false}
        const same=s.evaluations.find(e=>e.generation===generation && e.proposalKey===proposalKey)
        const o=latest(s)
        if (same) {
          if (same.status==='offered' && o?.status==='offered' && o.decisionKey===same.decisionKey && pathsCurrent(o.items) &&
              o.materialKey===hashOf(material(s,o.items))) return {value:publicOffer(o),save:false}
          return {value:serial(same.status==='offered'?'offer-no-longer-current':same.reason??'critic-pending'),save:false}
        }
        const prev=s.reports.find(r=>r.generation===generation && r.proposalKey===proposalKey)
        if (prev) return {value:prev.reply,save:false}
        if (!view(s).eligible) return {value:serial('window-ineligible'),save:false}
        let selected
        try {
          selected=workItems(items,targets,freshEvidence(s))
          const missing=targets.filter(t=>!items.some(i=>i.id===t.id)).map(t=>t.id)
          if (!Array.isArray(deferred) || missing.length!==deferred.length ||
              !missing.every(id=>deferred.some(d=>d?.id===id && short(d.reason,320)))) {
            throw new ProposalError('incomplete-target-disposition',[{field:'items/deferred',
              submitted:items.map(i=>i.id),unlisted:missing,
              fix:'Return ONE report for this generation. Include every ready target as a separate items entry. For each remaining target, include {id,reason} in deferred if you intentionally defer it. No targets have been dispatched.'}])
          }
          if (items.length<2 && !short(reason,500)) {
            throw new ProposalError('serial-reason-required',[{field:'reason',problem:'expected-serial-reason',maxLength:500}])
          }
        } catch(err) {
          if (!(err instanceof ProposalError)) throw err
          // A rewritten acceptance criterion must not spend a second correction on the same invalid reference.
          // Drop variable text lengths from the identity while returning the full current diagnostics.
          const missingReads = [...new Set(err.issues.filter(issue => issue.problem === 'unobserved-path').map(issue => issue.value))]
          if (missingReads.length) {
            // This control turn exposes only REPORT. Release the window so native reads can run.
            // note() persists the decision for this generation across host restarts.
            return note(s, {generation, proposalKey, reply:serial(err.message, {
              issues:err.issues, missingReads, recovery:'native-read', remainingCorrections:0,
              next:'Use the ordinary native read tool for the listed public files that your plan needs. Report a narrower plan if appropriate when fresh evidence opens the next window.'
            })})
          }
          return correction(s,err.message,err.issues)
        }
        const staleIssues = selected.flatMap(item=>item.evidence.filter(e=>fileVersion(root,e.path)?.sha256!==e.sha256)
          .map(e=>({target:item.id,field:'evidence',problem:'stale-file',path:e.path,
            fix:'Read this file again and report the new generation.'})))
        if (staleIssues.length) return note(s,{generation,proposalKey,reply:serial('stale-file',{issues:staleIssues})})
        const dependencyIssues=conflicts(selected)
        if (selected.length<2 || dependencyIssues.length) {
          const issue=dependencyIssues.length?'candidates-not-independent':'independent-width-below-two'
          rejected.remember(s)
          if (o?.status==='offered' || o?.status==='refresh-required') {
            o.status='withdrawn'; o.reason=issue
          }
          return note(s,{generation,proposalKey,reportedItems:items.map(i=>i.id),deferred,parentReason:reason??null,
            reply:serial(issue,{reportedTargets:items.length,issues:dependencyIssues,parentReason:reason??null})})
        }
        if (capacityBeforeCritic?.canOverlapTwo!==true) {
          if (o?.status==='offered') {o.status='withdrawn';o.reason='two-model-requests-unavailable'}
          return note(s,{generation,proposalKey,capacityBeforeCritic,
            reply:serial('two-model-requests-unavailable',{runtimeCapacity:capacityBeforeCritic})})
        }
        const present=material(s,selected)
        const materialKey=hashOf(present)
        if (s.evaluations.some(e=>e.materialKey===materialKey)) {
          if (o?.status==='offered' && o.materialKey===materialKey) return {value:publicOffer(o),save:false}
          return note(s,{generation,proposalKey,reply:serial('same-verified-state')})
        }
        const profiles=selected.map(item=>criticProfile(item,targets.find(t=>t.id===item.id),present))
        const snapshot={publicTask:task, candidates:profiles, verifiedState:present, runtimeCapacity:capacityBeforeCritic,
          parentIntegration:{registeredRootFiles:parentPaths,mode:'Parent precommits a cross-component case and can implement its integration while children run. Assess whether branch savings justify duplicate context, checks and merge given this capacity. An estimate for two bounded requests is not a guarantee for arbitrary future payloads.'}}
        const decisionKey=hashOf(snapshot)
        const ordinal=s.evaluations.length+1
        s.evaluated=generation
        s.evaluations.push({ordinal,generation,proposalKey,decisionKey,materialKey,status:'pending',capacityBeforeCritic,windowAge:age,lateStableReadmission:Boolean(late)})
        return {value:{ordinal,generation,selected,snapshot,decisionKey,materialKey,lateStamp:late?s.windowStamp:null,until:s.windowStep+FRONTIER.steps+(late?1:0)}}
      })
      if (!prep.selected) return prep
      let choice, error, timer, clockExpired=false, transportSettled=false
      const transport=Promise.resolve().then(()=>critic(copy(prep))).finally(()=>{
        transportSettled=true
        if (!clockExpired) return
        // The caller may have timed out while its underlying request was still
        // alive. Only the original dispatch can release that reservation.
        journal.change(s=>{
          const e=s.evaluations.find(row=>row.decisionKey===prep.decisionKey)
          if (!e?.awaitingTransport) return {value:null,save:false}
          e.awaitingTransport=false
          return {value:null}
        })
      })
      try {
        choice=await Promise.race([transport,new Promise((_,reject)=>{
          timer=setTimeout(()=>{clockExpired=true;reject(new Error('critic-timeout'))},criticTimeoutMs)
        })])
        if (!choice || typeof choice.worth_parallel!=='boolean' || !short(choice.reason,500)) error='invalid-critic'
      } catch(err) { error=err?.message==='critic-timeout'?'critic-timeout':'critic-error' }
      finally { clearTimeout(timer) }
      const capacityBeforeOffer = !error && choice?.worth_parallel ? await capacity() : null
      return journal.change(s=>{
        const e=s.evaluations.find(row=>row.decisionKey===prep.decisionKey)
        const o=latest(s)
        if (!e || e.status!=='pending') return {value:serial('decision-already-resolved'),save:false}
        const stale=!legacyReady(s.evidence) || (prep.lateStamp && stableStamp(s)!==prep.lateStamp) || !pathsCurrent(prep.selected) || hashOf(material(s,prep.selected))!==prep.materialKey
        const expired=s.stepCount>prep.until || closed(s)
        e.capacityBeforeOffer=capacityBeforeOffer
        const denied=choice?.worth_parallel && capacityBeforeOffer?.canOverlapTwo!==true
        if (error || stale || expired || denied || !choice.worth_parallel) {
          e.status=error?'error':stale||expired?'obsolete':denied?'capacity-denied':'negative'
          e.reason=error??(stale?'stale-evidence':expired?'no-live-report-window':denied?'two-model-requests-unavailable':choice.reason)
          if (clockExpired && !transportSettled) e.awaitingTransport=true
          if (o && ['offered','refresh-required'].includes(o.status)) {
            o.status='withdrawn'; o.reason=e.reason
          }
          return {value:serial(e.reason,{decisionStatus:e.status})}
        }
        const offer=o??{offerId:'sp-'+digest(rootId+'|M5|'+prep.decisionKey).slice(0,24),revision:0,claims:{}}
        try {
          previewOffer?.({...offer,revision:offer.revision+1,generation:prep.generation,items:prep.selected})
        } catch(error) {
          e.status='negative';e.reason='eu-input-not-admissible';e.detail=String(error.message).slice(0,240)
          if(o && ['offered','refresh-required'].includes(o.status)){o.status='withdrawn';o.reason=e.reason}
          return {value:serial(e.reason,{detail:e.detail,next:'Continue in the parent with native tools.'})}
        }
        Object.assign(offer,{status:'offered' ,revision:offer.revision+1,generation:prep.generation,
          decisionKey:prep.decisionKey,materialKey:prep.materialKey,offeredAt:s.stepCount,items:prep.selected,
          handoffFacts:prep.snapshot.verifiedState.facts.filter(f=>f.kind==='contract-probe'||f.kind==='public-check'),
          runtimeCapacity:capacityBeforeOffer,predictionCorrections:[],parentVersions:parentVersions(),
          writeBase:Object.fromEntries(prep.snapshot.verifiedState.files.map(f=>[f.path,f.sha256])),
          critic:{worth_parallel:true,reason:choice.reason}})
        if (!o) s.offers.push(offer)
        e.status='offered'; e.offerId=offer.offerId; e.offerRevision=offer.revision; e.reason=choice.reason
        return {value:publicOffer(offer)}
      })
    },
    recordBasisCorrection({offerId,revision},actualLength) {
      return journal.change(s=>{
        const o=latest(s)
        if (o?.offerId!==offerId || o.revision!==revision || o.status!=='offered' || pending(s) ||
            !Number.isSafeInteger(actualLength) || actualLength<=512 || s.stepCount>deadline(o) || !graceCurrent(s,o)) {
          return {value:{granted:false,reason:'offer-or-evidence-not-current'},save:false}
        }
        const rows=o.predictionCorrections
        if (rows.length>=MAX_CORRECTIONS || rows.some(r=>r.step===s.stepCount)) {
          return {value:{granted:false,deadline:deadline(o),used:rows.length,limit:MAX_CORRECTIONS},save:false}
        }
        rows.push({step:s.stepCount,field:'basis',actualLength,maxLength:512})
        return {value:{granted:true,deadline:deadline(o),used:rows.length,limit:MAX_CORRECTIONS}}
      })
    },
    offer:()=>publicOffer(latest(journal.read())),
    hasAcceptedHistory:()=>journal.read().offers.some(o=>Array.isArray(o.parentAuthoredPlan)),
    acceptedPlan(id,revision) {
      const o=latest(journal.read())
      return o?.status==='accepted' && o.offerId===id && o.revision===revision ? copy(o.parentAuthoredPlan) : null
    },
    invalidPlan({offerId,offerRevision},diagnostic) {
      return journal.change(s=>{
        const o=current(s,offerId)
        if(o.status!=='offered' || o.revision!==offerRevision) return {value:serial('offer-not-current'),save:false}
        o.planErrors??=[]
        o.planErrors.push({step:s.stepCount,diagnostic})
        if(o.planErrors.length>2) {o.status='withdrawn';o.reason='invalid-forced-plan'}
        return {value:{status:o.status,reason:diagnostic,repairsRemaining:Math.max(0,3-o.planErrors.length)}}
      })
    },
    decide({offerId,offerRevision,accept,reason,plan}) {
      if (typeof accept!=='boolean' || !short(reason,500)) throw new Error('A decision requires a boolean and a reason')
      return journal.change(s=>{
        const o=current(s,offerId)
        if (!Number.isSafeInteger(offerRevision) || offerRevision!==o.revision) return {value:serial('wrong-offer-revision'),save:false}
        if (o.status!=='offered' || pending(s)) return {value:serial('offer-not-current'),save:false}
        if (!legacyReady(s.evidence) || !pathsCurrent(o.items) || hashOf(material(s,o.items))!==o.materialKey ||
            (accept && o.predictionCorrections?.length && !graceCurrent(s,o))) {
          o.status='refresh-required'
          return {value:serial('stale-evidence')}
        }
        if(accept){
          const assignments=bindPlan(o,{accept,reason,plan})
          o.parentAuthoredPlan=plan
          for(const item of o.items) {
            const entry=assignments.get(item.id)
            item.goal=entry.task+'\nRuntime-verified goal: '+item.goal+'\nConcrete inputs: '+JSON.stringify(entry.inputs)
          }
        }
        o.status=accept?'accepted':'declined'; o.reason=reason.trim()
        return {value:publicOffer(o)}
      })
    },
    close({ offerId, reason, retainedConflicts }) {
      if (!short(reason, 500)) throw new Error('Closing an offer requires a reason')
      return journal.change(s => {
        const o = current(s, offerId)
        if (o.closure) return { value: o.closure, save: false }
        if (o.status==='delivered' && retainedConflicts?.length) {
          o.status='closed_partial'
          o.closure={offerId,status:o.status,resolution:'kept-parent-on-write-conflict',reason:reason.trim(),
            retainedConflicts,received:o.items.map(i=>({itemId:i.id,receiptId:o.claims[i.id].receipt.receiptId})),missing:[]}
          return {value:o.closure}
        }
        if (o.status !== 'accepted') throw new Error('Only an accepted incomplete offer can be closed')
        const received = [], missing = []
        for (const item of o.items) {
          const receipt = Object.hasOwn(o.claims, item.id) && o.claims[item.id].receipt
          if (receipt) received.push({ itemId: item.id, receiptId: receipt.receiptId })
          else missing.push(item.id)
        }
        o.status = received.length ? 'closed_partial' : 'closed_unfulfilled'
        o.closure = { offerId, status: o.status, reason: reason.trim(), received, missing }
        return { value: o.closure }
      })
    },
    claim({ offerId, itemId }, buildHandoff) {
      return journal.change(s => {
        const o = current(s, offerId), item = o.items.find(i => i.id === itemId)
        if (o.status !== 'accepted' || !item || Object.hasOwn(o.claims, itemId)) throw new Error('claim-not-available')
        if (!pathsCurrent([item])) throw new Error('stale-evidence')
        if (item.writes.some(path=>(fileVersion(root,path)?.sha256 ?? null)!==o.writeBase[path])) throw new Error('stale-target')
        const nativeName = 'sp-m3-' + digest(JSON.stringify([offerId, itemId])).slice(0, 24)
        const handoffPrompt=buildHandoff?.({offerId,item,generation:o.generation,offerRevision:o.revision,
          facts:o.handoffFacts??[],peerWrites:o.items.filter(x=>x.id!==itemId).flatMap(x=>x.writes)})
        const sealed=handoffPrompt===undefined ? {} : {handoffPrompt,handoffSha256:digest(handoffPrompt)}
        o.claims[itemId] = { nativeName, childId: null, receipt: null, ...sealed }
        return { value: { status: 'claimed', item, offerId, nativeName, ...sealed } }
      })
    },
    inspectClaim({offerId,itemId}) {
      const o=journal.read().offers.find(offer=>offer.offerId===offerId)
      return o && Object.hasOwn(o.claims,itemId) ? copy(o.claims[itemId]) : null
    },
    lookupClaim(nativeName) {
      for (const o of journal.read().offers) {
        const item = o.items.find(i => Object.hasOwn(o.claims, i.id) && o.claims[i.id].nativeName === nativeName)
        if (item) return { offerId: o.offerId, itemId: item.id, item, ...o.claims[item.id] }
      }
      return null
    },
    bind({ offerId, itemId, childId }) {
      if (!short(childId, 512) || childId === rootId) throw new Error('invalid-child')
      return journal.change(s => {
        const o = current(s, offerId), claim = Object.hasOwn(o.claims, itemId) && o.claims[itemId]
        if (!claim) throw new Error('no-claim')
        if (claim.childId === childId) return { value: { childId }, save: false }
        if (claim.childId || s.offers.some(v => Object.values(v.claims).some(c => c.childId === childId))) throw new Error('child-already-bound')
        claim.childId = childId
        return { value: { childId } }
      })
    },
    branch(childId) {
      if (!childId) return null
      for (const o of journal.read().offers) {
        const item = o.items.find(i => Object.hasOwn(o.claims, i.id) && o.claims[i.id].childId === childId)
        if (item) return { offerId: o.offerId, status: o.status, item, childId, receipt: o.claims[item.id].receipt }
      }
      return null
    },
    deliver({ offerId, itemId, childId, result }) {
      if (!short(result, 3000) || !short(childId, 512)) throw new Error('invalid-delivery')
      return journal.change(s => {
        const o = current(s, offerId), claim = Object.hasOwn(o.claims, itemId) && o.claims[itemId]
        if (!claim || claim.childId !== childId) throw new Error('delivery-identity-mismatch')
        if (claim.receipt) {
          if (claim.receipt.result !== result) throw new Error('conflicting-delivery')
          return { value: claim.receipt, save: false }
        }
        if (o.status !== 'accepted') throw new Error('offer-closed-before-delivery')
        claim.receipt = {          
receiptId: createReceiptId(offerId, itemId, childId, result),
          offerId, itemId, childId, result        
}
        if (o.items.every(i => Object.hasOwn(o.claims, i.id) && o.claims[i.id].receipt)) o.status = 'delivered'
        return { value: claim.receipt }
      })
    },
  }
}
