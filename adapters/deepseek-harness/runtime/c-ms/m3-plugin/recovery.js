import {createHash} from 'node:crypto'
import {independent} from './output-proof.js'
import {isDeepStrictEqual} from 'node:util'

const hash = value => createHash('sha256').update(JSON.stringify(value)).digest('hex')
const help = 'Resolve the disputed field from public evidence. Retry sp_check_expectation with a new, input-dependent derivation; a supported public runtime observation runs automatically. A proven change to a prediction is versioned and replayed against all assertions on the same input. If the prediction is supported, diagnose the implementation, edit and replay.'

// Recognize a narrow public OS operation by its declared protocol and structural input,
// not by a benchmark ID, a command name or a known transcript.
function eofLine(spec, path, quote, publicText) {
  if (!/\/bin\/bash\b/.test(publicText) || !/\bPTY\b/i.test(publicText) || !/\bEOF\b/.test(publicText) ||
      !/TERM=dumb/i.test(publicText) || !/Enter.{0,12}\bCR\b/i.test(publicText) ||
      !/回显|echo/i.test(quote) || !publicText.includes(quote.trim()) || !/CRLF/.test(quote)) return null
  const action = spec.actionPath?.split('/').slice(1)
  const out = path.split('/').slice(1)
  if (action?.length !== 4 || action[1] !== '0' || action[3] !== '1' || out.length !== 2 || out[1] !== '1' ||
      !out[0] || !quote.includes(out[0]) || !/初始.{0,20}每步|initial.{0,100}(each|per.step)/i.test(quote)) return null
  const groups = spec.input && Object.entries(spec.input)
  if (groups?.length !== 1 || groups[0][0] !== action[0]) return null
  const frames = groups[0][1]
  if (!Array.isArray(frames) || frames.length !== 1 || !frames[0] || typeof frames[0] !== 'object') return null
  const frame = frames[0], keys = frame[action[2]]
  if (Object.keys(frame).length !== 2 || !Object.entries(frame).some(([k,v])=>v===null && publicText.includes(k)) ||
      !Array.isArray(keys) || keys.length !== 2 || keys[1] !== 'Enter' || typeof keys[0] !== 'string' ||
      !/^[a-zA-Z]{1,32}(?: [0-9]{1,3})?$/.test(keys[0])) return null
  return keys[0]
}

function parts(path) {
  if (typeof path !== 'string' || (path !== '' && !path.startsWith('/')) || /~(?![01])/.test(path)) throw Error('Invalid field pointer')
  const keys = path === '' ? [] : path.slice(1).split('/').map(x=>x.replaceAll('~1','/').replaceAll('~0','~'))
  if (keys.some(k=>['__proto__','constructor','prototype'].includes(k))) throw Error('Unsafe pointer')
  return keys
}

function revision(spec, path, value) {
  const copy = structuredClone(spec), keys = parts(path)
  let found = false
  for (const a of copy.assertions) {
    const prefix = parts(a.path)
    if (prefix.length > keys.length || !prefix.every((k,i)=>k===keys[i])) continue
    if (a.comparison || a.derive || !Object.hasOwn(a,'expected')) throw Error('This assertion requires a new independent case')
    let node = a, key = 'expected'
    for (const k of keys.slice(prefix.length)) {
      node = node[key]; key = k
      if (node == null || typeof node !== 'object' || !Object.hasOwn(node,key)) throw Error('Only an existing scalar prediction can be revised')
    }
    if (!['string','number','boolean'].includes(typeof node[key]) || typeof node[key] !== typeof value)
      throw Error('A reference must produce the same scalar type')
    node[key] = value
    found = true
  }
  if (!found || isDeepStrictEqual(copy,spec)) throw Error('No supported prediction changed')
  return copy
}

export function recovery({terminal,state, persist, flow, probe, publicText, sourceDigest, lock, entry, saveReceipt}) {
  const latest = c=>c.receipts.at(-1)
  const open = ()=>Object.values(state.cases).find(c=>c.recoveryPending || c.invalidControl)
  function stopMessage() {
    const c = open()
    if (!c) return null
    if ((c.stopReminders ?? 0) >= 2) throw Error('SP_UNRESOLVED_PARENT_VERIFICATION: independent verification or same-input replay is still open.')
    c.stopReminders = (c.stopReminders ?? 0) + 1
    persist({event:'recovery-stop-intercepted',number:c.stopReminders})
    return c.invalidControl ? 'The action was checked, but the omitted control did not reach its required terminal state. Register a different valid boundary with sp_check_boundary; the old evidence is archived.' : help
  }
  async function check(args, signal) {
    return lock(async()=>{
      const pair=Object.entries(state.cases).find(([,c])=>latest(c)?.probeId===args.caseId)
      const result=flow.expectation(args)
      if (!pair || ['retention-cached','retention-deferred','replay-current-source'].includes(result.disposition)) return result
      const [role,c]=pair, old=latest(c)
      const failed=flow.page({caseId:args.caseId,offset:0})
      const items=c.fieldHistory.at(-1).items
      if (failed.sourceDigest!==sourceDigest() || !items.some(f=>f.path===args.path && f.status==='failed' && !f.id.startsWith('@'))) return result
      c.recoveryPending={path:args.path,caseId:args.caseId,attemptId:old.attemptId}
      persist({event:'independent-review-open',...c.recoveryPending})
      let proof=result
      if(role==='transcript') return {status:'supports-frozen',reason:'Two independent public PTYs agreed on the raw bytes, normalized frames and EOF. Diagnose the implementation and replay this frozen input.'}
      if(role==='marker') return {status:'supports-frozen',reason:'An independent producer and measured pending bytes confirm the suffix. Diagnose the lost output, edit, then replay.'}
      const field=items.find(f=>f.path===args.path && f.status==='failed')
      if(terminal && typeof field?.expected==='string' && (args.claim??'value')==='value') {
        proof=await independent({p:terminal,c,old,args,field,probe,persist,signal,sourceDigest})
        if(proof.status==='inconclusive') return {...proof,certified:false,next:'The independent observer cannot certify this action. Preserve the frozen expectation.'}
      } else if(result.status==='inconclusive' && (args.claim??'value')==='value') {
        const line=eofLine(c.spec,args.path,args.quote,publicText)
        if(line===null) return {...result,next:help,deferAction:'Supply a different independent calculation; deferral leaves the case open.',certified:false}
        const witnessKey=hash([old.attemptId,args.path,line])
        if(c.observation?.key!==witnessKey) {
          const observation=await probe.observeLine(line,signal)
          if(sourceDigest()!==old.sourceDigest) throw Error('Source changed during independent observation')
          c.observation={key:witnessKey,...observation}
          persist({event:'public-runtime-observation',path:args.path,attemptId:old.attemptId,...c.observation})
        }
        if(c.observation.status!=='observed') return {...result,next:help,observation:c.observation}
        const field=items.find(f=>f.path===args.path && f.status==='failed')
        if(typeof field.expected!=='string') return {...result,next:help}
        proof={status:c.observation.result===field.expected?'supports-frozen':'disputes-frozen',result:c.observation.result,
          evidenceId:witnessKey,source:'isolated-public-pty',candidateAccess:false,omittedReachedEof:c.observation.omittedReachedEof}
      }
      if (proof.status==='supports-frozen') return {...proof,next:'Diagnose this implementation field, edit it, then use sp_verify_root to replay the frozen case.',certified:false}
      if(proof.status!=='disputes-frozen' || ((proof.claim??'value')!=='value') ||
          (!['observed-public-output','isolated-public-pty'].includes(proof.source) && !proof.inputPointers?.length)) return {...result,next:help,certified:false}
      if(typeof proof.result==='string' && proof.source!=='observed-public-output' && proof.source!=='isolated-public-pty') {
        return {status:'inconclusive',certified:false,reason:'String output revision requires an independent output observation.'}
      }
      const revised=revision(c.spec,args.path,proof.result)
      persist({event:'expectation-revision-planned',path:args.path,attemptId:old.attemptId,evidenceId:proof.evidenceId,
        originalCaseSha256:old.caseSha256,revisedCaseSha256:hash(revised),inputSha256:hash(c.spec.input)})
      const r=await probe.revise(revised,signal,old)
      if(!['passed','failed'].includes(r.status) || r.sourceDigest!==old.sourceDigest || r.sourceDigest!==sourceDigest() ||
          r.caseSha256!==hash(revised)) throw Error('No valid same-input revision replay receipt')
      const fresh=entry(revised,{quote:c.quote,contrast:c.contrast})
      // The archive contains the original frozen spec, all receipts and the independent evidence.
      fresh.originalSpec=c.originalSpec??c.spec
      fresh.previousVersion=c
      if(proof.omittedReachedEof===false) fresh.invalidControl=true
      if(r.status==='failed') fresh.recoveryPending={caseId:r.probeId,attemptId:r.attemptId,path:args.path}
      state.cases[role]=fresh
      const replay=saveReceipt(fresh,r)
      persist({event:'expectation-revised-and-replayed',role,path:args.path,oldAttemptId:old.attemptId,
        newAttemptId:r.attemptId,sourceDigest:r.sourceDigest,inputSha256:hash(revised.input),status:r.status,
        invalidControl:!!fresh.invalidControl})
      return {status:fresh.invalidControl?'action-replayed-invalid-omission':'expectation-revised-and-replayed',
        proof,replay,certified:false,next:fresh.invalidControl?'Register a new legally terminating omitted control; the original pair remains recorded.':r.status==='passed'?'Verify all remaining cases and submit.':help}
    })
  }
  return {check,stopMessage,open}
}
