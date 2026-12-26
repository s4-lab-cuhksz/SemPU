import {contractAttempts} from './contract-attempts.mjs'
import {harborEU} from './harbor-eu.mjs'
import {normalizeRegistration} from './registration.mjs'
import {publicSpecText} from './branch-material.mjs'
import {verificationCoverage} from './coverage.mjs'
import {leanPublic} from './lean-public.mjs'
import {verificationMemo} from './verification-memo.mjs'
import {registerRejection} from './rejected.mjs'
import {immutableInputReceipt} from './delivery-guard.mjs'
import {relevantPublicEvidence} from './frontier-rejections.mjs'
import {createFrontierAdmission} from './frontier-admission.mjs'
import {readToolReceipt} from './read-tool-receipt.mjs'
import {createHash} from 'node:crypto'
import {branchWriteGuard} from './closure.js'
import {prepareCase} from './public-calculation.js'
import {evaluate as calculate} from './oracle-review.js'
import {gateDispatch} from './dispatch-admission.js'
import {measuredBoundary} from './blind.js'
import {preparePrediction} from './prediction-window.js'
import { existsSync, mkdirSync, readFileSync, realpathSync, statSync } from 'node:fs'
import { createRequire } from 'node:module'
import { basename, dirname, isAbsolute, join, parse, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'
import { createController } from './controller.js'
import { createTeamBridge } from './m5-team.js'
import { decideAndDispatch, dispatchMode } from './dispatch.js'
import { inside, observeNativeRead, rootMatchesWorkspace } from './host-evidence.js'
import { registerForAgent } from './host-tools.js'
import { MergeStore } from './merge.js'
import { registration, claimDeployment } from './workspace.js'
import { branchOperation, localProof } from './operations.js'
import { sharedSlots } from './slots.js'
import {registerReview as registerContrast} from './register-review.mjs'
import {controlSchema} from './host-tools.js'
import {runControl} from './control-input.mjs'
import {createPairReview} from './integration-pair.mjs'
import {registeredWrites,childView,prepareMergedCheck,closeWithConflictEvidence} from './control-contract.mjs'
import {fixedVote,bindPlan} from './offer-policy.mjs'
import { createContractProbe } from './contract-probe.js'
import { publicDelivery } from './public-delivery.js'
import { appendNotice, observeNotice, recoveredNotice } from './host-notice.js'
import {parentProgress} from './parent-progress.js'
import { modelCapacity } from './capacity.js'
import { parentContract } from './parent-contract.js'

import {installControlRounds} from './control-rounds.js'

export const name = 'semserve-m5-port-v1'
export const inject = ['agents', 'agentTeams', 'tools', 'workingDirectory', 'deepseekLlmApiExtensions']

/** Match symlinked local bundles and ordinary packages to the Host's native message ABI. */
async function messageFactory() {
  const specifier = '@deepseek-ai/dsh-llm/message'
  try {
    return (await import(specifier)).createUserMessage
  } catch (error) {
    if (error.code !== 'ERR_MODULE_NOT_FOUND') throw error
    const installed = createRequire(resolve(process.argv[1])).resolve(specifier)
    return (await import(pathToFileURL(installed).href)).createUserMessage
  }
}

function checkedDirectories(config) {
  for (const key of ['workspaceRoot', 'journalDirectory']) {
    if (typeof config[key] !== 'string' || !isAbsolute(config[key]) || resolve(config[key]) === parse(config[key]).root) {
      throw new Error('SemServe M3 requires explicit absolute workspaceRoot and journalDirectory')
    }
  }
  const workspace = realpathSync(config.workspaceRoot)
  if (!statSync(workspace).isDirectory()) throw new Error('M3 workspace must be a directory')
  let ancestor = resolve(config.journalDirectory)
  const missing = []
  while (!existsSync(ancestor)) {
    missing.unshift(basename(ancestor))
    ancestor = dirname(ancestor)
  }
  const journalDirectory = resolve(realpathSync(ancestor), ...missing)
  if (inside(workspace, journalDirectory) || inside(journalDirectory, workspace)) {
    throw new Error('M3 private journal and solver workspace must be separate directory trees')
  }
  mkdirSync(journalDirectory, { recursive: true, mode: 0o700 })
  if (!statSync(journalDirectory).isDirectory()) throw new Error('M3 journal must be a directory')
  return { workspaceRoot: workspace, journalDirectory }
}

import {makeReview} from './reference.js'
import {sandboxRequest} from './sandbox-client.mjs'
import {createPublicClose} from './codex-public-close.js'
export async function apply(ctx, config = {}) {
  config=normalizeRegistration(config)
  if (config.mode === undefined || config.mode === 'off') return
  if (config.mode !== 'active') throw new Error('SemServe M5 supports off or active')
  const paths = checkedDirectories(config)
  const nativePolicy = config.nativePolicy ?? 'preserve'
  if (!['preserve','benchmark'].includes(nativePolicy)) throw new Error('nativePolicy must be preserve or benchmark')
  const scheduling = dispatchMode(config.dispatchMode)
  const registered = { ...config, ...paths, nativePolicy }
  // The runner mounts the released instruction beside the registration, read-only.
  // Its contents are also the native actor's initial user instruction.
  const taskContext = readFileSync('/cfg/instruction.md', 'utf8')
  if (!taskContext.trim()) throw new Error('Missing public task instruction')
  registered.publicTask=taskContext
  const { targets:baseTargets, repairPaths } = registration(registered)
  const targets = baseTargets.map(t => ({...t, publicCheck:registered.slots[t.id].argv}))
  const parentPaths=repairPaths.filter(p=>p==='run_all.py' && !targets.some(t=>t.writes.includes(p)))
  const gatewayCapacity=modelCapacity(registered)
  const capacity=async (owner,required=2)=>{
    let budget
    try {budget=await sandboxRequest(registered.brokerSocket,{op:'sp-branch-status'})}
    catch {return {canOverlapTwo:false,reason:'task-branch-ledger-unavailable'}}
    if(budget.remaining<required) return {canOverlapTwo:false,reason:'task-branch-limit',remaining:budget.remaining}
    return gatewayCapacity(owner)
  }
  const createUserMessage = await messageFactory()
  const roots = new Map()
  const observedRoutes=new Map()
  ctx.on('llm/stream',(options,next)=>{
    if(options.sessionId && options.model==='deepseek-v4-pro')observedRoutes.set(options.sessionId,
      {model:options.model,provider:options.provider,reasoningEffort:options.reasoningEffort,maxTokens:options.maxTokens})
    return next()
  })
  const rounds = installControlRounds(ctx,roots,targets)
  ctx.deepseekLlmApiExtensions.register('dsh_sp_lean_parent_v1',{prepare({sessionId,purpose}){
    if(!sessionId||purpose)return
    const state=roots.get(ctx.agents.get(sessionId))
    if(!state?.lean||rounds.isControl(ctx.agents.get(sessionId)))return
    const status=state.controller.offer()?.status
    const actions=['accepted','delivered'].includes(status)?['sp_merge','sp_apply_patch','sp_close_offer']:[]
    return {value:[...actions,...state.lean.optional(true)]}
  }})
  ctx.deepseekLlmApiExtensions.register('dsh_sp_parent_pause_v1',{prepare({sessionId,purpose}){
    if(!sessionId || purpose)return
    const menu=roots.get(ctx.agents.get(sessionId))?.progress?.menu()
    const paused=roots.get(ctx.agents.get(sessionId))?.activeAttempts?.().skipped()?['sp_plan_contract']:[]
    if(menu?.length || paused.length)return {value:[...new Set([...(menu??[]),...paused])]}
  }})

  function controllerFor(agent) {
    // Cordis can activate a bundle while a live root and its restored
    // teammates are already present. Resolve the root before restoring claims.
    if (agent && !roots.has(agent)) installRoot(agent)
    return roots.get(agent)?.controller
  }
  const bridge = createTeamBridge(ctx, registered, {
    controllerFor, hasRoot:agent=>roots.has(agent), repairPaths, bookFor:agent=>{controllerFor(agent);return roots.get(agent)?.book},helperFor:agent=>roots.get(agent)?.delivery.openHelper,
    sealFor(parent, child, record) {
      const state = roots.get(parent)
      const checkedDigest = localProof(child, record)
      return state.merge.seal({offerId:state.book.wave,itemId:record.item.id,childId:child.id,checkedDigest})
    },
    installChildTool(agent,assignment) {
      for (const kind of ['read','write','check']) {
        registerForAgent(agent, 'sp_branch_' + kind, async (args, exec) => {
          const record = await bridge.requireBranch(agent,exec.signal)
          const nativeParent = ctx.agents.get(agent.session.header.parentSession)
          if (!record || !nativeParent || !roots.has(nativeParent)) throw new Error('Unbound M3 child')
          return branchOperation(kind,agent,record,roots.get(nativeParent),registered,args,exec.signal)
        },'Your assigned output(s): '+assignment.item.writes.join(', ')+'. Item ID: '+assignment.item.id+'.')
      }
      return registerForAgent(agent, 'sp_deliver_patch', async (args, exec) => {
        await bridge.requireBranch(agent,exec.signal)
        return bridge.deliver(agent,args,exec)
      })
    },
  })
  ctx.deepseekLlmApiExtensions.register('dsh_sp_child_view_v1', {
    prepare(context) { return childView(ctx,bridge,context) },
  })
  function installRoot(agent) {
    if (roots.has(agent) || !rootMatchesWorkspace(agent, paths.workspaceRoot)) return
    const ownership = join(paths.journalDirectory,'m3-owner.json')
    const claimedByOther = () => existsSync(ownership) && JSON.parse(readFileSync(ownership,'utf8')).rootId !== agent.id
    if (claimedByOther()) return
    let stateDirectory
    try { stateDirectory=claimDeployment(registered,agent.id) }
    catch(error) {
      // Another native root may have acquired this deployment in a second host.
      if(claimedByOther()) return
      throw error
    }
    const merge = new MergeStore({workspaceRoot:paths.workspaceRoot,stateDirectory,
      slots:config.slots,rootCheck:config.rootCheck})
    const delivery=publicDelivery(registered,stateDirectory)
    const controller = createController({
      relevantEvidence:relevantPublicEvidence(registered,delivery.baselinePublic()),
      rootId: agent.session.id, workspace: paths.workspaceRoot, journalDirectory: paths.journalDirectory, targets,
      taskContext, previewOffer:offer=>eu.preview(offer), critic:fixedVote,criticTimeoutMs:80000,capacity,parentPaths,legacyReady:e=>delivery.ready(e),sourceStamp:()=>delivery.frontierDigest(),
    })
    const book=sharedSlots({directory:stateDirectory,slots:config.slots,store:merge,controller,rootId:agent.id})
    const coverage=verificationCoverage(stateDirectory)
    const takeoverDirectory=join(stateDirectory,'takeover-verification')
    mkdirSync(takeoverDirectory,{mode:0o700,recursive:true})
    const probe=createContractProbe(registered,stateDirectory,{sourceDigest:delivery.sourceDigest,
      request:(socket,request,options)=>{
        if(request.op==='probe' && Object.hasOwn(request,'input')){
          integrationPair.beforeObservation(request.input)
          takeoverPair.beforeObservation(request.input)
        }
        return sandboxRequest(socket,request,options)
      }})
    const openBoundary=(caseDirectory)=>parentContract({baselineDirectory:stateDirectory,hasAcceptedHistory:controller.hasAcceptedHistory,wholeNetworkCase:config.c049Whole,stateDirectory:caseDirectory,workspaceRoot:paths.workspaceRoot,publicInputs:config.publicProbeInputPaths??[],
      parentPaths,sourceDigest:delivery.sourceDigest,probe})
    const boundary=openBoundary(stateDirectory), takeoverBoundary=openBoundary(takeoverDirectory)
    const publicRules=(config.legacyPublicDocs??[]).map(p=>readFileSync(join(paths.workspaceRoot,p),'utf8')).join('\n')+'\n'+taskContext+'\n'+(existsSync(join(paths.workspaceRoot,'TASK.md'))?readFileSync(join(paths.workspaceRoot,'TASK.md'),'utf8'):'')+'\n'+publicSpecText(paths.workspaceRoot,delivery.baselinePublic())
    const samplePaths=config.publicProbeInputPaths??[]
    const expectedFile=join(paths.workspaceRoot,'public_expected.json')
    const publicExample=samplePaths.length===1 && existsSync(expectedFile) ? {
      input:JSON.parse(readFileSync(join(paths.workspaceRoot,samplePaths[0]),'utf8')),expected:JSON.parse(readFileSync(expectedFile,'utf8'))}:null
    const openPair=directory=>createPairReview({directory,publicText:publicRules,publicExample,wholeTolerance:!!config.c049Whole,
      observe:(input,source,signal)=>probe.observeCandidate(input,source,signal),sourceDigest:delivery.sourceDigest,
      derive:(input,program,signal)=>sandboxRequest(config.brokerSocket,{op:'small-exhaustive-reference',branchId:'root-contract-probe',input,program},{signal})})
    const integrationPair=openPair(stateDirectory), takeoverPair=openPair(takeoverDirectory)
    const sealed=measuredBoundary(boundary,registered,stateDirectory)
    const takeoverSealed=measuredBoundary(takeoverBoundary,registered,takeoverDirectory)
    const restoredOffer = controller.offer()
    const dispatchRecovery = scheduling === 'auto' && restoredOffer?.status === 'accepted' ? restoredOffer : null
    const state = { controller, merge, book, delivery, boundary, stateDirectory, dispatchRecovery,
      calls: new Map(), notice: recoveredNotice(agent.session), disposers: [] }
    const eu=harborEU({agent,config:registered,controller,book,merge,directory:stateDirectory,
      modelOptions:()=>observedRoutes.get(agent.id),baselinePublic:delivery.baselinePublic})
    const attempts=contractAttempts(stateDirectory,boundary.plan,delivery.sourceDigest)
    const takeoverAttempts=contractAttempts(takeoverDirectory,takeoverBoundary.plan,delivery.sourceDigest)
    const takingOver=()=>coverage.scope()==='takeover'
    state.activeAttempts=()=>takingOver()?takeoverAttempts:attempts
    state.eu=eu
    state.frontierAdmission=createFrontierAdmission({controller,capacity:()=>capacity(agent.session.id),directory:stateDirectory,material:eu.preflight})
    state.disposers.push(()=>eu.dispose())
    roots.set(agent, state)
    try {
      state.disposers.push(registerRejection(agent,(control,exec)=>rounds.protocolFailure(agent,control,exec)))
      state.disposers.push(agent.ctx.tools.guard(exec=>exec.agent===agent ? rounds.guard(exec) : undefined))
      bridge.guardRoot(agent)
      state.disposers.push(agent.ctx.tools.guard(exec=>exec.agent===agent ? branchWriteGuard(exec,paths.workspaceRoot,eu.claims(),merge.importedItems()) : undefined))
      const progress=parentProgress(stateDirectory,()=>{
        let source
        try {source=delivery.sourceDigest()} catch(error){source=immutableInputReceipt(error)}
        const control=controller.frontier()
        const pub=delivery.checkedPublic()
        return [source,control.generation,control.offer?.status,control.offer?.revision,close.branches(),
          boundary.plan()?.caseSha256,takeoverBoundary.plan()?.caseSha256,coverage.scope(),pub.checkId??null,pub.status,pub.passed,pub.sourceDigest]
      })
      state.progress=progress
      function shortCheck({status,passed,checkId,sourceDigest,exitCode,reused,difference,selfCheck,semanticCoverage,coveragePrompt,outputFingerprint,deliveryEvidence,next}){
        return {status,passed,checkId,sourceDigest,exitCode,...(reused?{reused}:{}),
          ...(difference?{difference}:{}),...(selfCheck?{selfCheck}:{}),semanticCoverage,...(coveragePrompt?{coveragePrompt}:{}),
           ...(outputFingerprint?{outputFingerprint}:{}),...(deliveryEvidence?{deliveryEvidence}:{}),...(next?{next}:{})}
      }
      const add=(name,fn) => state.disposers.push(registerForAgent(agent,name,
        (args,exec)=>progress(name,args,async()=>{
          try {return await runControl(name,args,exec,controller,targets,controlSchema,()=>rounds.bind(agent,name,{}),fn)}
          catch(error) {return immutableInputReceipt(error)}
        })))
      const expectedPath=join(paths.workspaceRoot,'public_expected.json')
      const reference=makeReview({directory:stateDirectory,
        sample:existsSync(expectedPath)?JSON.parse(readFileSync(expectedPath,'utf8')):undefined,
        digest:delivery.sourceDigest,
        searchHint:()=>parentPaths.some(p=>existsSync(join(paths.workspaceRoot,p)) &&
          /\b(prun\w*|dominance|cap(?:ped|ping)?|dedup\w*|early.stop|branch.and.bound)\b/i.test(readFileSync(join(paths.workspaceRoot,p),'utf8'))),
        compute:(input,program,signal)=>sandboxRequest(config.brokerSocket,{op:'small-exhaustive-reference',branchId:'root-contract-probe',program,input},{signal}),
        observe:(input,source,signal)=>probe.observeCandidate(input,source,signal)})
      add('sp_read_tool_receipt',({callId,offset})=>readToolReceipt(agent.session,callId,offset))
      add('sp_plan_contract',async (args,exec)=>lean.notePlan(await state.activeAttempts().run(exec,async ()=>{
        if (args && Object.keys(args).length===1 && /^[a-f0-9]{64}$/.test(args.__dsh_prediction_arguments_rejected_v1??'')) {
          throw new Error('SP_PREDICTION_INVALID_JSON: the completed sp_plan_contract response contained invalid JSON. No part of those arguments was applied. It was rejected before registration. Submit your complete prediction again as a single valid JSON object.')
        }
        const [prediction,owner,pair]=takingOver()?[takeoverSealed,takeoverBoundary,takeoverPair]:[sealed,boundary,integrationPair]
        return registerContrast(args,primary=>reference.preflight(prepareCase(primary,publicRules,calculate),
          spec=>preparePrediction(prediction,controller,spec,controller.offer())),owner.plan,pair,exec.signal)
      }),exec.callId))
      add('sp_report_frontier', args => {
        const bound=rounds.bind(agent,'sp_report_frontier',args)
        if (Object.keys(args).length===1 && /^[a-f0-9]{64}$/.test(args.__dsh_frontier_invalid_json_v1??'')) {
          return controller.invalidReport(bound.generation)
        }
        return controller.report({...bound,items:registeredWrites(bound.items,targets,'id')})
      })
      add('sp_decide_offer', async (args, exec) => {
        const rejectedEllipsis = args && Object.keys(args).length===1 &&
          /^[a-f0-9]{64}$/.test(args.__dsh_offer_ellipsis_rejected_v1??'')
        args=rounds.bind(agent,'sp_decide_offer',args)
        if (rejectedEllipsis) {
          const live=controller.offer()
          if (live?.status!=='offered' || live.offerId!==args.offerId || live.revision!==args.offerRevision)
            throw new Error('The original Offer is no longer available for a decision.')
          throw new Error('SP_OFFER_ELLIPSIS_INVALID_JSON: your decision contained an unquoted ... array placeholder. The plan was rejected before acceptance or dispatch. Re-submit a complete JSON decision for this Offer using concrete object inputs with no placeholders; concise descriptions and file paths are allowed.')
        }
        const pending=controller.offer()
        args={...args,plan:registeredWrites(args.plan,pending?.items,'itemId')}
        try { bindPlan(pending,args); eu.preview(pending,args.plan) } catch(error) {
          return controller.invalidPlan(args,error.message)
        }
        const recovering=rounds.isRecovery(agent,exec)
        const required=recovering ? pending?.items.filter(i=>!controller.inspectClaim({offerId:pending.offerId,itemId:i.id})).length : 2
        const blocked=await gateDispatch(controller,()=>capacity(agent.session.id,required),args,recovering)
        if(blocked) return blocked
        const r=eu.dispatch(await decideAndDispatch(controller,bridge,agent,args,exec,'manual'),exec,args.plan)
        if (r.status!=='accepted') return r
        const next=r.dispatch?.status==='started'
          ? 'Implement the parent-owned integration while EUs work. Use sp_verify_public to adopt checked patches and verify the actual delivery.'
          : 'Continue the parent integration and verify the actual delivery.'
        return {...r,parentWork:{paths:parentPaths,next}}
      })
      add('sp_close_offer', args => closeWithConflictEvidence(controller,merge,book,args,boundary))
      add('sp_fork', (args, exec) => {
        const offer=controller.offer()
        if (!offer || offer.status !== 'accepted' || offer.offerId!==args.offerId) throw new Error('No accepted M3 offer')
        throw Error('Accepted Offers are dispatched by the semantic EU backend')
      })
      const validationConfig=createHash('sha256').update(JSON.stringify([
        config.rootCheck,config.exportPaths,config.publicProbeInputPaths,config.legacyPrerequisites])).digest('hex')
      const lean=leanPublic({delivery,comparison:integrationPair,takeoverPair,coverage,directory:stateDirectory,
        route:()=>({validationConfig,adopted:[...merge.importedItems()].sort()})})
      state.lean=lean
      const verifyOnce=verificationMemo(()=>{
        const report=delivery.checkedPublic()
        const evidence=lean.currentEvidence(report)
        const offer=controller.offer()
        return [report.sourceDigest??delivery.sourceDigest(),report.status,report.checkId,report.outputFingerprint,
          offer?.status,offer?.revision,[...merge.importedItems()].sort(),coverage.scope(),
          boundary.plan()?.caseSha256,takeoverBoundary.plan()?.caseSha256,
          evidence?.evidenceKey,evidence?.status]
      })
      const verify=async (args,exec,includeCase=false)=>{
        exec.signal.throwIfAborted()
        await eu.settle()
        const offer=controller.offer()
        coverage.takeover(eu.handoff(offer?.offerId))
        if(offer?.status==='delivered' && boundary.integration(offer).ready)eu.import()
        prepareMergedCheck(controller,merge,book,boundary)
        const pair=takingOver()?takeoverPair:integrationPair
        const mode=includeCase && pair.registered()?'independent':'public'
        return verifyOnce(mode,exec.signal,async()=>shortCheck(await eu.root(await lean.check(exec,includeCase))))
      }
      const close=createPublicClose({directory:stateDirectory,integrationPair:{currentEvidence:lean.currentEvidence},book,merge,controller,delivery,
        verifyReturned:signal=>verify({}, {signal}),
        semanticState:id=>eu.terminal(id),childSession:id=>{
          const child=id && ctx.agents.get(id)
          return child?.session?.header.parentSession===agent.id ? child.session : null
        }})
      state.publicClose=close
      state.handoff=async (handoff,signal)=>{
        coverage.takeover(handoff)
        const handoffReceipt=handoff.status==='eu-parent-takeover'?{...handoff,takeoverBoundary:'pending',
          next:'Keep adopted files. Implement the failed work, then verify the delivery and one independent boundary.'}:handoff
        if(!handoff.applied.length)return handoffReceipt
        try{
          const checked=await eu.root(await lean.check({signal},false,false))
          return {...handoffReceipt,publicCheck:shortCheck(checked)}
        }catch(error){
          signal.throwIfAborted()
          return {...handoffReceipt,publicCheck:{status:'public-check-unavailable',detail:String(error.message).slice(0,200)}}
        }
      }
      add('sp_merge',async ({offerId},exec)=>{
        await eu.settle()
        const handoff=eu.handoff(offerId)
        if(handoff?.status==='eu-parent-takeover')return state.handoff(handoff,exec.signal)
        const offer=controller.offer()
        if(offer?.status!=='delivered'||offer.offerId!==offerId)throw Error('No matched checked delivery')
        const checked=await verify({},exec)
        return {...eu.handoff(offerId),publicCheck:shortCheck(checked)}
      })
      add('sp_apply_patch',async ({itemId},exec)=>{
        await eu.settle()
        if(!book.received(itemId))throw Error('No locally checked patch for this item')
        const checked=await verify({},exec)
        return {...eu.handoff(controller.offer()?.offerId),publicCheck:shortCheck(checked)}
      })
      const submit=async (_,exec)=>{
        await eu.settle()
        const handoff=await eu.poll()
        if(handoff?.status==='eu-parent-takeover'){
          const brief=await state.handoff(handoff,exec.signal)
          eu.markNotified()
          return brief
        }
        return close.submit(exec.signal,true)
      }
      add('sp_verify_public',(args,exec)=>verify(args,exec))
      add('sp_verify_root',async (args,exec)=>{
        if(args.requestCase===true)lean.requestCase()
        const result=await verify(args,exec,true)
        return {...result,...(args.requestCase===true&&!(takingOver()?takeoverPair:integrationPair).registered()&&!result.coveragePrompt?{
          next:'If you have a specific suspected difference, use sp_plan_contract to freeze a small independent case from the public rules.'
        }:{})}
      })
      add('sp_diagnose_case',args=>lean.diagnose(args))
      add('sp_submit',submit)
      add('sp_finish',submit)
      state.disposers.push(agent.ctx.tools.guard(exec=>{
        if(exec.agent!==agent || exec.name!=='wait_agent') return
        const offer=controller.offer()
        if (offer?.status==='accepted' && !boundary.integration(offer).ready) return 'Children are working. Use native write/edit to implement '+parentPaths.join(', ')+' from the public contracts before waiting.'
      }))
    } catch (error) {
      removeRoot(agent)
      throw error
    }
  }
  function removeRoot(agent) {
    const state = roots.get(agent)
    if (!state) return
    roots.delete(agent)
    for (const dispose of state.disposers.reverse()) dispose()
  }

  for (const agent of ctx.agents.list()) installRoot(agent)
  bridge.restore()
  ctx.on('agent/created', ({ agent }) => { installRoot(agent) })
  ctx.on('agent/disposed', ({ agent }) => { removeRoot(agent) })

  // Observe committed source events only. No model/provider callbacks or surface
  // writes occur here. The prompt enters at the subsequent native pre-step boundary.
  ctx.on('session/event', (session, event) => {
    if(session.header?.parentSession && (event.type==='turn/start' || event.type==='turn/end')) {
      roots.get(ctx.agents.get(session.header.parentSession))?.publicClose?.observe(session,event)
    }
    const agent = ctx.agents.get(session.id)
    const state = roots.get(agent)
    if (!state || session !== agent.session) return
    observeNotice(state.notice, event)
    observeNativeRead(state, event, paths.workspaceRoot)
    if(event.type==='tool/result' && state.controller.offer()?.status==='accepted') state.boundary.integration(state.controller.offer())
    if (event.type === 'step/end') { rounds.end(agent); state.controller.advanceStep({seq:event.seq}) }
  })
  ctx.on('agent/turn-stopping', async ({agent,signal})=>{
    if(signal.aborted) return
    const root=roots.get(agent)
    if(root){
      await root.eu.settle()
      const handoff=await root.eu.poll()
      if(handoff?.status==='eu-parent-takeover'){
        const brief=await root.handoff(handoff,signal)
        agent.steer(createUserMessage({source:{kind:'semantic-eu-return',form:'notice',summary:'Root takeover required'},
          content:[{type:'text',text:JSON.stringify(brief)}]}))
        root.eu.markNotified();return
      }
    }
    const message=await root?.publicClose?.stop(signal)
    if(message) agent.steer(createUserMessage({source:{kind:'sp-expectation-review',form:'notice',summary:'Resolve independent verification'},
      content:[{type:'text',text:message}]}))
  })
  ctx.on('agent/pre-step', async ({ agent, step, signal }, next) => {
    bridge.enrollChild(agent)
    const decision = await next()
    const state = roots.get(agent)
    if (!state || signal.aborted || decision.kind !== 'enter' || (step === 1 && !decision.messages.length)) return decision
    const handoff=await state.eu.poll()
    if(handoff){
      const brief=await state.handoff(handoff,signal)
      const message=createUserMessage({source:{kind:'semantic-eu-return',form:'notice',summary:'EU join result'},
        content:[{type:'text',text:JSON.stringify(brief)}]})
      state.eu.markNotified()
      return {...decision,messages:[...decision.messages,message]}
    }
    const restored = state.dispatchRecovery
    if (restored) {
      state.dispatchRecovery = null
      if (state.controller.offer()?.status === 'accepted' && restored.items.some(item =>
        !state.controller.inspectClaim({offerId:restored.offerId,itemId:item.id}))) {
        const notice = createUserMessage({source:{kind:'semserve-m5-recovery',form:'notice',summary:'Recover accepted work'},
          content:[{type:'text',text:'This root previously accepted '+restored.offerId+' revision '+restored.revision+
            '. Some items have no native spawn intent. To continue, reissue sp_decide_offer with the same offerId, offerRevision, accept=true and reason. Existing claims will not be spawned again. You can also close the unfinished offer.'}]})
        rounds.enter(agent,true)
        return {...decision,messages:[...decision.messages,notice]}
      }
    }
    if(state.controller.offer()?.status==='offered'){
      rounds.enter(agent)
      return decision
    }
    if(rounds.reportBypassed(agent)||!await state.frontierAdmission(signal)){rounds.end(agent);return decision}
    const notified=appendNotice(state.notice,state.controller,decision,createUserMessage,targets)
    rounds.enter(agent)
    return notified
  })
  ctx.effect(() => () => {
    for (const agent of [...roots.keys()]) removeRoot(agent)
    bridge.dispose()
  }, 'semserve-m3.root-lifecycle')
}
