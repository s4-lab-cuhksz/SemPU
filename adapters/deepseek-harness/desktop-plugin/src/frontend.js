import {appendFileSync} from 'node:fs'
import {join} from 'node:path'
import {H3_BUDGET,projector} from './h3a.js'
import {readReport,speculate,untilAbort} from './speculation.js'
import {ensure} from './core/execution-unit.mjs'
import {selectWave} from './selection.js'
import {evidenceHint,offerText,planRequest,MAX_FILES} from './planning.js'

const empty=()=>({requests:0,commits:0,offers:0,failures:0,shadow:{submitted:0,reused:0,discarded:0}})
const usage=u=>({input:u?.inputTokens,output:u?.outputTokens,cacheRead:u?.cacheReadTokens,cacheWrite:u?.cacheWriteTokens})
// Keep raw model text and workspace paths out of both retries and telemetry.
function reportFailure(error){
  const message=error?.message??''
  if(message==='Item asks for writes outside its owned output'||message==='Invalid component write set')return 'item-scope'
  if(message==='Expected one evidence representation'||message==='Expected one to eight references')return 'evidence-format'
  if(message==='Sibling dependency in independent wave'||message==='Overlapping ownership')return 'item-conflict'
  if(message==='Check evidence, item IDs and output paths')return 'candidate-contract'
  if(message.startsWith('Read and cite existing output'))return 'missing-output-read'
  if(message==='Unknown or omitted evidence')return 'unknown-evidence'
  if(message==='Expected one JSON object')return 'invalid-json'
  if(message==='Invalid frontier schema')return 'invalid-schema'
  if(message==='Stale evidence'||message==='Stale generation')return 'stale'
  if(message==='Unsuccessful control request')return 'provider'
  if(message.includes('budget'))return 'view-budget'
  if(error?.issues?.length)return 'invalid-fields'
  return 'invalid-or-unavailable'
}
function correction(code,lengths,rows,ids,text,error){
  if(['missing-output-read','unknown-evidence','evidence-format'].includes(code))
    return evidenceHint(rows,ids,H3_BUDGET-text.length-480)
  if(code==='item-scope'){
    const fields=(error.scope??[]).map(({index,field,count})=>
      'items['+index+'].'+field+(field==='writes'
        ?' must list 1-'+MAX_FILES+' distinct owned paths'+(count===null?'':' (received '+count+')')
        :' assigns a write outside the declared write set'))
    return fields.join('. ')+'. Keep each component independent. Describe the owned behavior and local success. Cite read-only inputs and every existing target in evidencePaths. Defer all other writes.'
  }
  if(code==='invalid-json')return 'Invalid JSON ('+error.jsonIssue+'). Use double-quoted keys and strings, escape embedded quotes and backslashes, and close each array and object. No duplicate keys or trailing commas.'
  if(code==='item-conflict')return 'Ensure disjoint writes and no reads of a sibling output. Defer dependent work.'
  if(lengths.length)return 'Rejected fields (UTF-16 units): '+JSON.stringify(lengths)+'. Regenerate all items. Use just one short sentence each for goal and acceptance.'
  return 'Invalid report. Use distinct ASCII item IDs, current evidencePaths and disjoint component outputs. If unsure return {"items":[]}.'
}
export function frontEnd({ctx,createUserMessage,controlTimeoutMs,timeoutMs,shadowEnabled,requirePlan=false}){
  let view=projector(),stats=empty(),epoch=new AbortController()
  function reset(){
    epoch.abort()
    epoch=new AbortController()
    view=projector()
    stats=empty()
  }
  async function* route(t,request,next){
    const snapshot=view,counts=stats
    const signal=AbortSignal.any([request.signal,epoch.signal])
    const generation=++counts.requests
    const started=Date.now()
    const log=(event,detail={})=>{
      const row={generation,event,ms:Date.now()-started,...detail}
      try{appendFileSync(join(t.dir,'handshake.jsonl'),JSON.stringify(row)+'\n',{mode:0o600})}
      catch{counts.journalUnavailable=true}
    }
    const dispatch=opts=>ctx.llm.stream(opts)
    let ticket,outcome,finished=false
    function settle(reused,reason){
      if(!ticket||finished)return
      finished=true
      ticket.cancel()
      const action=reused?'reused':'discarded'
      counts.shadow[action]++
      counts.shadow.last=reason
      log('shadow-'+action,{reason})
    }
    async function discover(){
      let feedback=''
      const controlSignal=AbortSignal.any([signal,AbortSignal.timeout(controlTimeoutMs)])
      for(let attempt=0;attempt<2;attempt++){
        const {text,meta,ids}=snapshot.project(t.state,{generation,phase:'discovery',width:t.maxSubtasks??8,remainingExpansions:t.remainingExpansions},feedback)
        counts.lastView=meta
        log('control-input',{...meta,attempt})
        const control={provider:request.provider,model:request.model,signal:controlSignal,
          ...(request.reasoningEffort===undefined?{}:{reasoningEffort:request.reasoningEffort}),
          messages:[createUserMessage({source:{kind:'sempu-h3a',form:'notice',summary:'SemPU discovery'},
            content:[{type:'text',text}]})]}
        try{
          const report=await untilAbort(readReport(dispatch(control),controlSignal,u=>log('control-usage',usage(u)),
            formats=>log('control-normalized',{attempt,formats})),controlSignal)
          controlSignal.throwIfAborted()
          ensure(t.current(),'Stale evidence')
          log('control-report',{attempt,candidates:report.length})
          if(!report.length)return {reply:{status:'serial',reason:'empty-frontier'}}
          const candidate=await selectWave(t,report,ids,detail=>log('control-selection',detail))
          controlSignal.throwIfAborted()
          if(candidate.reply.remainingCorrections)throw Error('Check evidence, item IDs and output paths')
          return candidate
        }catch(e){
          if(attempt||!t.current()||controlSignal.aborted||e.message==='Unsuccessful control request')throw e
          const lengths=e.issues?.filter(i=>['goal','acceptance'].includes(i.field))
            .map(({field,actual,limit})=>({field,actual,limit}))??[]
          const code=reportFailure(e)
          feedback=correction(code,lengths,t.state.delta_evidence,ids,text,e)+
            ' Return only one complete JSON object with all ready items or {"items":[]}. No Markdown, explanation, ellipses or patch.'
          log('control-correction',{code,lengths,scope:e.scope,jsonIssue:e.jsonIssue})
        }
      }
    }
    try{
      const control=discover()
      if(shadowEnabled){
        counts.shadow.submitted++
        log('shadow-start')
        ticket=speculate({dispatch,request,signal,timeoutMs,record:u=>log('shadow-usage',usage(u))})
      }
      try{
        outcome=await control
        signal.throwIfAborted()
        ensure(t.current(),'Stale generation')
        if(outcome.start){
          t.setOffer(outcome)
          counts.offers++
        }
        counts.commits++
        snapshot.commit(t.state.runtime_current_state.facts)
        counts.lastDecision=outcome.reply.status
        log('control-commit',{decision:outcome.reply.status,reason:outcome.reply.reason})
      }catch(e){
        signal.throwIfAborted()
        counts.failures++
        counts.lastDecision='unavailable'
        const code=e?.name==='TimeoutError'?'timeout':!t.current()?'stale':reportFailure(e)
        log('control-rejected',{code,scope:e.scope,jsonIssue:e.jsonIssue})
        settle(false,'uncommitted')
        yield* next()
        return
      }
      if(outcome.start){
        settle(false,'offer')
        // Send only the validated Offer. Neither the H3A packet nor the raw report is a host turn.
        const message=createUserMessage({source:{kind:'sempu-desktop',form:'notice',summary:'SemPU Offer'},
          content:[{type:'text',text:offerText(outcome.reply,requirePlan)}]})
        if(requirePlan)log('plan-required',{width:outcome.reply.width})
        yield* dispatch({...(requirePlan?planRequest(request):request),messages:[...request.messages,message]})
        return
      }
      if(ticket){
        // The commit was serial. Promote the same in-flight generation and
        // still withhold executable blocks until the final authority check.
        if(ticket.promote())log('shadow-promoted',{idleMs:15000})
        const result=await ticket.settled
        signal.throwIfAborted()
        if(result&&t.current()&&await t.authorized(result.calls,signal)&&t.current()){
          signal.throwIfAborted()
          settle(true,'committed-serial')
          yield* result.chunks
          return
        }
        settle(false,result?'stale-or-permissions':ticket.idle?'shadow-idle':'invalid-shadow')
      }
      signal.throwIfAborted()
      yield* next()
    }finally{settle(false,'cancelled')}
  }
  return {route,reset,status:()=>({mode:'independent',view:'H3A',shadowEnabled,...structuredClone(stats)})}
}
