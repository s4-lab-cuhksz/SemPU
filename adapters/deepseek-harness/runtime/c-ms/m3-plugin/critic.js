import { criticRoute, criticSystem as baseSystem } from './critic-base.js'
import { bindValueCritic } from './wire-critic-audit.mjs'

// The original qualitative rubric is frozen. Only the description of available evidence changes.
export const criticSystem = baseSystem.replace(
  'using only their goals, acceptance criteria, write scopes, dependencies and observed evidence.',
  'using the public task, the current candidates and the verified state supplied in the snapshot.'
) + '\nThe candidate work estimates are estimates, not observed durations. Treat absent facts as unknown. Consider the remaining integration risk and shared logic before deciding. The decision key and ordinal are transport metadata.'

export { criticRoute }
export const createCritic = bindValueCritic(criticSystem, criticRoute)
