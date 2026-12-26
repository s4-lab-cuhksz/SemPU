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
  dependsOn: strings,
}, ['id', 'goal', 'evidenceIds', 'acceptance'])

const definitions = {
  sp_report_frontier: {
    description: 'Report two independent read-only analysis outputs after a SemServe frontier notice. Cite observed evidence IDs, state each goal and acceptance criterion, and declare dependencies. The host may decline a proposal.',
    parameters: object({ items: { type: 'array', items: workItem } }),
  },
  sp_decide_offer: {
    description: 'Record whether to accept this specific current offer and why. Declining preserves serial work. Accepting permits a separate sp_fork for each offered item.',
    parameters: object({ offerId: string, accept: { type: 'boolean' }, reason: string }),
  },
  sp_fork: {
    description: 'After accepting an offer, start one native DSH fork teammate for the selected item and its read-only evidence. Invoke once per independent item; the lead owns integration.',
    parameters: object({ offerId: string, itemId: string }),
  },
  sp_close_offer: {
    description: 'Close an unfinished offer, record why and continue the unresolved work serially. This leaves existing native children running and preserves their evidence.',
    parameters: object({ offerId: string, reason: string }),
  },
  sp_deliver_result: {
    description: 'Submit your independently verified result for your assigned SemServe item to the lead.',
    parameters: object({ result: string }),
  },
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
