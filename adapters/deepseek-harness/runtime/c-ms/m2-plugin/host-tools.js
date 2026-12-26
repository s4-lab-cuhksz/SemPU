const string = { type: 'string' }
const strings = { type: 'array', items: string }
const object = (properties, required = Object.keys(properties)) => ({
  type: 'object', properties, required, additionalProperties: false,
})

const workItem = object({
  id: string,
  goal: string,
  evidenceIds: strings,
  acceptance: string,
  writes: strings,
  dependsOn: strings,
}, ['id', 'goal', 'evidenceIds', 'acceptance', 'writes'])

const definitions = {
  sp_report_frontier: {
    description: 'Propose two independent registered implementation targets after a frontier notice. Include registered write scopes, observed evidence and acceptance criteria.',
    parameters: object({ items: { type: 'array', items: workItem } }),
  },
  sp_decide_offer: {
    description: 'Record whether to accept this specific current offer and why. Declining preserves serial work. Accepting permits a separate sp_fork for each offered item.',
    parameters: object({ offerId: string, accept: { type: 'boolean' }, reason: string }),
  },
  sp_fork: {
    description: 'Start one native DSH fork for an accepted writable target. Each child owns its own filesystem and local check.',
    parameters: object({ offerId: string, itemId: string }),
  },
  sp_close_offer: {
    description: 'Close an unfinished offer, record why and continue the unresolved work serially. This leaves existing native children running and preserves their evidence.',
    parameters: object({ offerId: string, reason: string }),
  },
  sp_branch_read: { description: 'Read an allowed file in your isolated branch.', parameters: object({path:string}) },
  sp_branch_write: { description: 'Replace one declared output file in your isolated branch.', parameters: object({path:string,content:string}) },
  sp_branch_check: { description: 'Run the registered local check against your current branch tree.', parameters: object({}) },
  sp_deliver_patch: { description: 'Seal your passing branch patch and send its receipt to the native Team Lead.', parameters: object({summary:string}) },
  sp_merge: { description: 'Merge the two returned and sealed patches into the registered root workspace.', parameters: object({offerId:string}) },
  sp_verify_root: { description: 'Run the frozen end-to-end check on a fresh copy of the root. The host uses the recorded merged or explicitly serial route. If it fails, inspect the output and repair the implementation.', parameters: object({offerId:string}) },
  sp_finish: { description: 'Certify the current root source after a passing end-to-end check. The returned status distinguishes successful merged and serial work.', parameters: object({offerId:string}) },
}

/** Native ToolDefinition; Cordis compiles and validates the JSON on execution. */
export function registerForAgent(agent, name, handler) {
  const spec = definitions[name]
  return agent.ctx.tools.register({
    name, ...spec,
    output: {
      schema: { type: 'object', additionalProperties: true },
      render: (_args, value) => [{ type: 'text', text: JSON.stringify(value) }],
    },
    async execute(args, exec) {
      if (exec.agent !== agent) throw new Error('SemServe tool caller scope mismatch')
      exec.signal.throwIfAborted()
      return await handler(args, exec)
    },
  })
}
