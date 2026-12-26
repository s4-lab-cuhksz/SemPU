import {createHash} from 'node:crypto'
import {posix} from 'node:path'

const key = ({path, sha256}) =>
  createHash('sha256').update(JSON.stringify([path, sha256])).digest('hex')

// Only files in the host's public baseline can reopen a rejected window.
// The registered write scopes identify owning directories, not read authority.
export function relevantPublicEvidence(config, baseline) {
  const slots = Object.values(config.slots)
  const owners = new Set(slots.flatMap(slot => slot.writes.map(path => posix.dirname(path))))
  owners.delete('.')
  const inputs = new Set([
    ...(config.publicProbeInputPaths ?? []), ...config.rootCheck.argv,
    ...slots.flatMap(slot => slot.argv),
    'public_expected.json', 'work_units.json', 'components.json',
  ])
  const exports = new Set(config.exportPaths)
  const rootSpecs = /^(?:TASK|README|SPEC|CONTRACT)(?:\.[\w-]+)?$/i
  const generated = /(?:^|\/)(?:outputs?|dist|build|__pycache__|\.cache)(?:\/|$)/i
  const publicPaths = new Set(baseline.filter(({path}) =>
    !exports.has(path) && (inputs.has(path) ||
      (!generated.test(path) && (rootSpecs.test(path) ||
        [...owners].some(dir => path.startsWith(dir + '/')))))
  ).map(({path}) => path))
  return evidence => publicPaths.has(evidence.path)
}

export function frontierRejections(fresh, relevant = () => true) {
  // Keep the union across restarts and evidence-window eviction.
  const keys = rows => rows.filter(relevant).map(key)
  return {
    covers(state, evidence = fresh(state)) {
      if (!Array.isArray(state.rejectedFrontierEvidence)) return false
      const seen = new Set(state.rejectedFrontierEvidence)
      return keys(evidence).every(hash => seen.has(hash))
    },
    remember(state) {
      state.rejectedFrontierEvidence = [...new Set([
        ...(state.rejectedFrontierEvidence ?? []), ...keys(fresh(state)),
      ])]
    },
  }
}
