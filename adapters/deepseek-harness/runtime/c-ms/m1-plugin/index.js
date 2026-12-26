import { existsSync, mkdirSync, realpathSync, statSync } from 'node:fs'
import { createRequire } from 'node:module'
import { basename, dirname, isAbsolute, parse, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'
import { createController } from './controller.js'
import { createTeamBridge } from './team.js'
import { inside, observeNativeRead, rootMatchesWorkspace } from './host-evidence.js'
import { registerForAgent } from './host-tools.js'
import { appendNotice, observeNotice, recoveredNotice } from './host-notice.js'

export const name = 'semserve-m1'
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
      throw new Error('SemServe M1 requires explicit absolute workspaceRoot and journalDirectory')
    }
  }
  const workspace = realpathSync(config.workspaceRoot)
  if (!statSync(workspace).isDirectory()) throw new Error('M1 workspace must be a directory')
  let ancestor = resolve(config.journalDirectory)
  const missing = []
  while (!existsSync(ancestor)) {
    missing.unshift(basename(ancestor))
    ancestor = dirname(ancestor)
  }
  const journalDirectory = resolve(realpathSync(ancestor), ...missing)
  if (inside(workspace, journalDirectory) || inside(journalDirectory, workspace)) {
    throw new Error('M1 private journal and solver workspace must be separate directory trees')
  }
  mkdirSync(journalDirectory, { recursive: true, mode: 0o700 })
  if (!statSync(journalDirectory).isDirectory()) throw new Error('M1 journal must be a directory')
  return { workspaceRoot: workspace, journalDirectory }
}

export async function apply(ctx, config = {}) {
  if (config.mode === undefined || config.mode === 'off') return
  if (config.mode !== 'active') throw new Error('SemServe M1 supports off or active')
  const paths = checkedDirectories(config)
  const createUserMessage = await messageFactory()
  const roots = new Map()

  function controllerFor(agent) {
    // Cordis can activate a bundle while a live root and its restored
    // teammates are already present. Resolve the root before restoring claims.
    if (agent && !roots.has(agent)) installRoot(agent)
    return roots.get(agent)?.controller
  }
  const bridge = createTeamBridge(ctx, { ...config, ...paths }, {
    controllerFor,
    installChildTool(agent) {
      return registerForAgent(agent, 'sp_deliver_result', (args, exec) => bridge.deliver(agent, args, exec))
    },
  })
  function installRoot(agent) {
    if (roots.has(agent) || !rootMatchesWorkspace(agent, paths.workspaceRoot)) return
    const controller = createController({
      rootId: agent.session.id, workspace: paths.workspaceRoot, journalDirectory: paths.journalDirectory,
    })
    const state = { controller, calls: new Map(), notice: recoveredNotice(agent.session), disposers: [] }
    roots.set(agent, state)
    try {
      state.disposers.push(registerForAgent(agent, 'sp_report_frontier', args => controller.report(args)))
      state.disposers.push(registerForAgent(agent, 'sp_decide_offer', args => controller.decide(args)))
      state.disposers.push(registerForAgent(agent, 'sp_close_offer', args => controller.close(args)))
      state.disposers.push(registerForAgent(agent, 'sp_fork', (args, exec) => bridge.spawn(agent, args, exec)))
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
  ctx.on('agent/created', ({ agent }) => { installRoot(agent) })
  ctx.on('agent/disposed', ({ agent }) => { removeRoot(agent) })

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
    return appendNotice(state.notice, state.controller, decision, createUserMessage)
  })
  ctx.effect(() => () => {
    for (const agent of [...roots.keys()]) removeRoot(agent)
    bridge.dispose()
  }, 'semserve-m1.root-lifecycle')
}
