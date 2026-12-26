// Host notices, tool descriptions and runtime validation share this contract.
// JSON Schema maxLength counts Unicode code points. The runtime budget here
// counts UTF-16 code units, so expose the unit without substituting maxLength.
export const FRONTIER = Object.freeze({
  targets: 2, goal: 360, acceptance: 420, evidenceIds: 8, steps: 3, corrections: 1,
})

export const frontierHelp = `The host binds the live generation. Submit exactly ${FRONTIER.targets} targets, one per registered ID, with host-bound write paths (omit writes or match the registration exactly) and 1 to ${FRONTIER.evidenceIds} current evidence IDs each. Use only ready, independent targets. Goal and acceptance must be nonempty after trim; limits are ${FRONTIER.goal} and ${FRONTIER.acceptance} UTF-16 code units respectively. Format corrections keep the current generation eligible within ${FRONTIER.steps} steps of the notice. A duplicate does not renew the window.`

export class ProposalError extends Error {
  constructor(reason, issues) {
    super(reason)
    this.issues = issues
  }
}

export function checkText(items) {
  const issues = []
  for (const [index, item] of items.entries()) {
    for (const field of ['goal', 'acceptance']) {
      const value = typeof item?.[field] === 'string' ? item[field].trim() : ''
      if (!value || value.length > FRONTIER[field]) {
        issues.push({target: item?.id ?? index, field, problem: value ? 'too-long' : 'missing-or-empty',
          actual: value.length, limit: FRONTIER[field], unit: 'UTF-16 code units after trim'})
      }
    }
  }
  if (issues.length) throw new ProposalError('invalid-proposal-text', issues)
}
