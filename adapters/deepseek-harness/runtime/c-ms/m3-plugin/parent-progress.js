import {createHash,randomUUID} from 'node:crypto'
import {existsSync,readFileSync,renameSync,writeFileSync} from 'node:fs'
import {join} from 'node:path'

function canonical(value) {
  if(Array.isArray(value))return value.map(canonical)
  if(value && typeof value==='object')
    return Object.fromEntries(Object.keys(value).sort().map(k=>[k,canonical(value[k])]))
  return value
}
const hash = value => createHash('sha256').update(JSON.stringify(canonical(value))).digest('hex')
const diagnosis = new Set(['sp_diagnose_case','sp_review_fields','sp_prepare_expectation','sp_check_expectation',
  'sp_plan_contract','sp_verify_root','sp_verify_public'])
const finish = new Set(['sp_finish','sp_submit'])

// Identity is taken from runtime evidence. Rephrasing a suspected cause or
// alternating the two submission aliases cannot manufacture a new obligation.
export function parentProgress(directory, evidence) {
  const file = join(directory,'parent-progress-v1.json')
  let journal = existsSync(file) ? JSON.parse(readFileSync(file,'utf8')) : {state:null,counts:{}}
  const active = new Set()
  function persist() {
    const tmp = file+'.'+randomUUID()
    writeFileSync(tmp,JSON.stringify(journal),{mode:0o600,flag:'wx'})
    renameSync(tmp,file)
  }
  function remember(name,state) {
    if (journal.state!==state) return
    const group=finish.has(name)?'submit':name
    journal.paused??={}
    journal.paused[group]=true
    persist()
  }
  async function run(name,args,action) {
    const closing = finish.has(name)
    if (!closing && !diagnosis.has(name)) return action()
    const state = hash(evidence())
    let inputs=args
    if(name==='sp_diagnose_case'){
      inputs=[args.caseId,args.input,args.path]
    } else if(name==='sp_check_expectation'){
      // Allow a corrected derivation on the second attempt. Rewording an
      // inconclusive argument alone cannot keep purchasing checks on this field.
      inputs=[args.caseId,args.path,args.claim??'value',args.matchKey]
    }
    const key = closing ? 'submit' : hash([name,inputs])
    const pending = state+'|'+key
    const suppressed = () => ({
      status:'unchanged-parent-evidence',officialStrict:null,...(closing && journal.state===state && journal.lastClose?{previousClose:journal.lastClose}:{}),
      pauseTools:closing?['sp_submit','sp_finish']:[name],
      next:closing?'Use the previous delivery receipt. End the turn, or act on its outstanding requirement.':
        'Use the previous diagnosis. Edit the implicated implementation, inspect new evidence, or test a different case.',
    })
    const alreadyPaused=journal.paused?.[closing?'submit':name]
    if (active.has(pending) || (journal.state===state && (alreadyPaused || (journal.counts[key]??0)>=2))) return suppressed()
    active.add(pending)
    try {
      if (journal.state !== state) journal = {state,counts:{}}
      journal.counts[key] = (journal.counts[key] ?? 0) + 1
      persist()
      const result = await action()
      if (closing && result?.consumerReview && journal.state===state) {
        journal.lastClose={status:result.status,checkId:result.selectedCheckId??result.checkId??null,
          consumerReview:result.consumerReview, candidateConsumerReview:result.candidateConsumerReview}
        persist()
      }
      // Public verification certifies only the registered public check.
      if (closing && (result?.retainedReady || result?.publicDeliveryVerified)){
        remember(name,state)
        return {...result,terminalDisposition:'end-with-public-receipt',selfCheckCertified:false,pauseTools:['sp_submit','sp_finish'],next:'The selected public receipt is recorded. Preserve unresolved evidence, and end this turn with plain text; no further close tool is available.'}
      }
      if (journal.state===state && journal.counts[key]>=2 && result && typeof result==='object'){
        // These no-argument actions have no alternative target on this state.
        // A diagnosis or prediction can legitimately select another field/input.
        if(closing||name==='sp_verify_public'||name==='sp_verify_root') remember(name,state)
        return {...result,pauseTools:closing?['sp_submit','sp_finish']:[name]}
      }
      return result
    } finally { active.delete(pending) }
  }
  run.menu=()=>{
    const groups=Object.keys(journal.paused??{})
    if(!groups.length||journal.state!==hash(evidence()))return []
    return groups.flatMap(g=>g==='submit'?['sp_submit','sp_finish']:[g])
  }
  return run
}
