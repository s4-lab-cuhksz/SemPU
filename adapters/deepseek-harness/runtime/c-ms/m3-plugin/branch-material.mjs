import {createHash} from 'node:crypto'
import {lstatSync, readFileSync, realpathSync} from 'node:fs'
import {resolve} from 'node:path'

const MAX_ORDER_BYTES = 16384
const hash = bytes => createHash('sha256').update(bytes).digest('hex')

function declaredMaterial(id, slot) {
  if (slot.argv?.slice(-3).join(' ') !== `component_runtime.py check ${id}`) return []
  if (!/^[A-Za-z0-9_-]+$/.test(id) || !slot.writes?.includes(`components/${id}/work.py`)) {
    throw Error('Component check does not match the registered write scope')
  }
  return [`components/${id}/README.md`, `components/${id}/input.json`, `components/${id}/expected.json`]
}

function frozenReader(workspaceRoot, frozenPublic) {
  const root = realpathSync(workspaceRoot)
  const baseline = new Map(frozenPublic.map(({path, sha256}) => [path, sha256]))
  return path => {
    if (!baseline.has(path)) throw Error(`Required public material was not registered: ${path}`)
    const file = resolve(root, path)
    if (!file.startsWith(root + '/') || realpathSync(file) !== file) throw Error(`Unsafe public material: ${path}`)
    const stat = lstatSync(file)
    if (!stat.isFile() || stat.nlink !== 1 || !stat.size || stat.size > MAX_ORDER_BYTES) {
      throw Error(`Missing or oversized public material: ${path}`)
    }
    const bytes = readFileSync(file)
    if (hash(bytes) !== baseline.get(path)) throw Error(`Changed public material: ${path}`)
    return {path, text: new TextDecoder('utf-8', {fatal: true}).decode(bytes)}
  }
}

// This inventory comes from the host's initial public checkout. Parent-authored
// plans cannot add paths to it or turn references into read permissions.
export function branchMaterial(config, frozenPublic) {
  const slots = new Map(Object.entries(config.slots).map(([id, slot]) => [id, declaredMaterial(id, slot)]))
  const read = frozenReader(config.workspaceRoot, frozenPublic)
  function forSlot(id) {
    if (!slots.has(id)) throw Error('Unknown registered slot')
    const files = slots.get(id).map(read)
    if (Buffer.byteLength(JSON.stringify(files)) >= MAX_ORDER_BYTES) throw Error(`Public material exceeds the EU envelope: ${id}`)
    return files
  }
  function preflight() {
    try {
      for (const id of slots.keys()) forSlot(id)
      return {ready: true}
    } catch (error) {
      return {ready: false, reason: 'eu-public-material-unavailable', detail: String(error.message).slice(0, 240)}
    }
  }
  return {forSlot, preflight}
}

// Authoritative quotes can live next to a component in the legacy layout.
// This text is a local validator input. It is never appended to the model prompt.
export function publicSpecText(workspaceRoot, frozenPublic) {
  const read = frozenReader(workspaceRoot, frozenPublic)
  const sections = []
  for (const {path} of frozenPublic) {
    if (!/^(?:(?:components|engines)\/[A-Za-z0-9_-]+\/)?(?:README\.md|SPEC\.md|contract\.json)$/.test(path)) continue
    try { sections.push(read(path).text) } catch { /* Unsafe or unavailable material cannot ground a quote. */ }
  }
  return sections.join('\n')
}

// Keep one copy per path. For optional _path / _file references in the
// structured parent plan just require that the registered payload contains it;
// do not use them to discover files. An unbound reference cannot reach the EU.
export function checkPlanPaths(plan, envelope) {
  for (const order of envelope.items) {
    const entry = plan.find(x => x.itemId === order.id)
    const received = new Set(order.inputs.map(x => x.path))
    for (const [key, value] of Object.entries(entry?.inputs ?? {})) {
      if (typeof value !== 'string' || !/(?:^|[_A-Z])(?:path|file)$/i.test(key) || !/\.[A-Za-z0-9]{1,8}$/.test(value)) continue
      const path = value.replace(/^\/work\//, '').replace(/^\.\//, '')
      if (!received.has(path) && !order.writes.includes(path)) throw Error(`Unbound public input for ${order.id}: ${path.slice(0, 160)}`)
    }
  }
}
