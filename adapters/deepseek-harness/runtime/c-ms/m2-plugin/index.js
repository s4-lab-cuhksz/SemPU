import { existsSync, mkdirSync, realpathSync, statSync } from 'node:fs'
import { createRequire } from 'node:module'
import { basename, dirname, isAbsolute, parse, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'
import { createController } from './controller.js'
import { createTeamBridge } from './team.js'
import { inside, observeNativeRead, rootMatchesWorkspace } from './host-evidence.js'
import { registerForAgent } from './host-tools.js'
import { MergeStore } from './merge.js'
import { registration, claimDeployment, validateProposedTargets } from './workspace.js'
import { branchOperation, finishRoot, localProof, rootCheck } from './operations.js'
import { certifyOrRemind } from './terminal.js'
import { appendNotice, observeNotice, recoveredNotice } from './host-notice.js'

export const name = 'semserve-m2'
export const inject = ['agents', 'agentTeams', 'tools', 'workingDirectory']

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
      throw new Error('SemServe M2 requires explicit absolute workspaceRoot and journalDirectory')
    }
  }
  const workspace = realpathSync(config.workspaceRoot)
  if (!statSync(workspace).isDirectory()) throw new Error('M2 workspace must be a directory')
  let ancestor = resolve(config.journalDirectory)
  const missing = []
  while (!existsSync(ancestor)) {
    missing.unshift(basename(ancestor))
    ancestor = dirname(ancestor)
  }
  const journalDirectory = resolve(realpathSync(ancestor), ...missing)
  if (inside(workspace, journalDirectory) || inside(journalDirectory, workspace)) {
    throw new Error('M2 private journal and solver workspace must be separate directory trees')
  }
  mkdirSync(journalDirectory, { recursive: true, mode: 0o700 })
  if (!statSync(journalDirectory).isDirectory()) throw new Error('M2 journal must be a directory')
  return { workspaceRoot: workspace, journalDirectory }
}

export async function apply(ctx, config = {}) {
  if (config.mode === undefined || config.mode === 'off') return
  if (config.mode !== 'active') throw new Error('SemServe M2 supports off or active')
  const paths = checkedDirectories(config)
  const registered = { ...config, ...paths }
  const { targets, repairPaths } = registration(registered)
  const createUserMessage = await messageFactory()
  const roots = new Map()

  function controllerFor(agent) {
    // Cordis can activate a bundle while a live root and its restored
    // teammates are already present. Resolve the root before restoring claims.
    if (agent && !roots.has(agent)) installRoot(agent)
    return roots.get(agent)?.controller
  }
  const bridge = createTeamBridge(ctx, registered, {
    controllerFor, repairPaths,
    sealFor(parent, child, record) {
      const state = roots.get(parent)
      const checkedDigest = localProof(child, record)
      return state.merge.seal({offerId:record.offerId,itemId:record.item.id,childId:child.id,checkedDigest})
    },
    installChildTool(agent) {
      for (const kind of ['read','write','check']) {
        registerForAgent(agent, 'sp_branch_' + kind, (args, exec) => {
          const record = bridge.branch(agent)
          const nativeParent = ctx.agents.get(agent.session.header.parentSession)
          if (!record || !nativeParent || !roots.has(nativeParent)) throw new Error('Unbound M2 child')
          return branchOperation(kind,agent,record,roots.get(nativeParent),registered,args,exec.signal)
        })
      }
      return registerForAgent(agent, 'sp_deliver_patch', (args, exec) => bridge.deliver(agent, args, exec))
    },
  })
  function installRoot(agent) {
    if (roots.has(agent) || !rootMatchesWorkspace(agent, paths.workspaceRoot)) return
    const stateDirectory = claimDeployment(registered,agent.id)
    const merge = new MergeStore({workspaceRoot:paths.workspaceRoot,stateDirectory,
      slots:config.slots,rootCheck:config.rootCheck})
    const controller = createController({
      rootId: agent.session.id, workspace: paths.workspaceRoot, journalDirectory: paths.journalDirectory,
    })
    const state = { controller, merge, stateDirectory, calls: new Map(), notice: recoveredNotice(agent.session), disposers: [] }
    roots.set(agent, state)
    try {
      bridge.guardRoot(agent)
      const add=(name,fn) => state.disposers.push(registerForAgent(agent,name,fn))
      add('sp_report_frontier', args => {
        try {validateProposedTargets(args.items,targets)} catch (error) {return {status:'serial',reason:error.message}}
        return controller.report(args)
      })
      add('sp_decide_offer', args => {
        const open = controller.offer()
        if (args.accept === false && typeof args.reason === 'string' && args.reason.trim() && args.reason.trim().length <= 500 &&
            open?.status === 'offered' && open.offerId === args.offerId) {
          merge.prepareSerial({offerId:open.offerId})
        }
        const decision = controller.decide(args)
        if (decision.status === 'accepted') {
          try {merge.prepare({offerId:decision.offerId,items:decision.items})}
          catch (error) { controller.close({offerId:decision.offerId,reason:'checkout-preparation-failed'}); throw error }
        }
        return decision
      })
      add('sp_close_offer', args => controller.close(args))
      add('sp_fork', (args, exec) => {
        const offer=controller.offer()
        if (!offer || offer.status !== 'accepted' || offer.offerId!==args.offerId) throw new Error('No accepted M2 offer')
        merge.prepare({offerId:offer.offerId,items:offer.items})
        return bridge.spawn(agent,args,exec)
      })
      add('sp_merge', ({offerId}) => {
        const offer=controller.offer()
        if (!offer || offer.status!=='delivered' || offer.offerId!==offerId) throw new Error('Both native parent patch deliveries are required')
        return merge.merge({offerId})
      })
      add('sp_verify_root', ({offerId},exec) => rootCheck(state,registered,offerId,exec.signal))
      add('sp_finish', ({offerId}) => finishRoot(state,offerId))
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
  ctx.on('agent/turn-stopping', ({ agent, turn, signal }) => {
    const state = roots.get(agent)
    if (state) certifyOrRemind(state,agent,turn,signal,createUserMessage)
  })

  // Observe committed source events only. No model/provider callbacks or surface
  // writes occur here. The prompt enters at the subsequent native pre-step boundary.
  ctx.on('session/event', (session, event) => {
    const agent = ctx.agents.get(session.id)
    const state = roots.get(agent)
    if (!state || session !== agent.session) return
    observeNotice(state.notice, event)
    observeNativeRead(state, event, paths.workspaceRoot)
    if (event.type === 'step/end') state.controller.advanceStep({ seq: event.seq })
  })
  ctx.on('agent/pre-step', async ({ agent, step, signal }, next) => {
    const decision = await next()
    const state = roots.get(agent)
    if (!state || signal.aborted || decision.kind !== 'enter' || (step === 1 && !decision.messages.length)) return decision
    return appendNotice(state.notice, state.controller, decision, createUserMessage, targets)
  })
  ctx.effect(() => () => {
    for (const agent of [...roots.keys()]) removeRoot(agent)
    bridge.dispose()
  }, 'semserve-m2.root-lifecycle')
}
