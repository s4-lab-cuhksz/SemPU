import { createHash, randomUUID } from 'node:crypto'
import { closeSync, existsSync, fsyncSync, linkSync, lstatSync, mkdirSync, openSync, readFileSync, realpathSync, unlinkSync, writeFileSync } from 'node:fs'
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from 'node:path'
import { inside } from './host-evidence.js'
import { FRONTIER, ProposalError } from './frontier-rules.js'

export const digest = s => createHash('sha256').update(s).digest('hex')

export function safePath(s) {
  return typeof s === 'string' && s.length > 0 && s.length <= 512 &&
    !s.includes('\\') && !s.includes('\0') && !isAbsolute(s) && !/^[a-z]:/i.test(s) &&
    s.split('/').every(part => part && !part.startsWith('.') && !part.includes(':'))
}

export function validCommand(argv) {
  return Array.isArray(argv) && argv.length > 0 && typeof argv[0] === 'string' && argv[0].length > 0 &&
    Array.from(argv).every(arg => typeof arg === 'string' && !arg.includes('\0'))
}

export function registration(config) {
  if (!isAbsolute(config.brokerSocket ?? '') || inside(config.workspaceRoot, config.brokerSocket)) throw new Error('Expected protected M3 broker socket')
  if (!config.slots || typeof config.slots !== 'object' || ![0, FRONTIER.targets].includes(Object.keys(config.slots).length)) throw new Error('Expected two registered M3 slots')
  const targets = Object.entries(config.slots).map(([id, s]) => {
    if (!/^[a-zA-Z0-9_-]{1,48}$/.test(id) || Object.hasOwn(Object.prototype,id) ||
        !s || !Array.isArray(s.writes) || !s.writes.length || !s.writes.every(safePath) ||
        new Set(s.writes).size !== s.writes.length || !isAbsolute(s.directory ?? '')) throw new Error('Invalid M3 slot')
    if (!validCommand(s.argv)) throw new Error('Missing or invalid M3 slot check argv: ' + id)
    return {id, writes:[...s.writes].sort()}
  })
  const owned = targets.flatMap(t => t.writes)
  if (new Set(owned).size !== owned.length) throw new Error('M3 declared write scopes overlap')
  if (!config.rootCheck || !isAbsolute(config.rootCheck.directory ?? '') ||
      typeof config.rootCheck.workerId !== 'string' || !config.rootCheck.workerId || Object.hasOwn(config.slots,config.rootCheck.workerId)) throw new Error('Invalid M3 root check')
  if (!validCommand(config.rootCheck.argv)) throw new Error('Missing or invalid M3 root check argv')
  const repairPaths = config.rootCheck.repairPaths ?? owned
  if (!Array.isArray(repairPaths) || !repairPaths.length || !repairPaths.every(safePath)) throw new Error('Invalid root repair scope')
  const trees = [config.workspaceRoot,config.journalDirectory,...Object.values(config.slots).map(s=>s.directory),config.rootCheck.directory].map(realPath)
  for (let i=0;i<trees.length;i++) {
    if (trees.slice(i+1).some(t=>inside(t,trees[i]) || inside(trees[i],t))) throw new Error('Root, state, branches and validation directories must be disjoint')
  }
  return {targets,repairPaths}
}

function realPath(path) {
  return existsSync(path) ? realpathSync(path) : join(realPath(dirname(path)), basename(path))
}

/** Atomically acquire and retain the deployment's single root identity across Host restart. */
export function claimDeployment(config, rootId) {
  const tmp = join(config.journalDirectory,'.m3-owner-'+randomUUID())
  const target = join(config.journalDirectory,'m3-owner.json')
  const body = JSON.stringify({schema:1,rootId,workspace:config.workspaceRoot,slots:config.slots,rootCheck:config.rootCheck,brokerSocket:config.brokerSocket})
  const fd = openSync(tmp,'wx',0o600)
  try {
    try { writeFileSync(fd,body); fsyncSync(fd) } finally { closeSync(fd) }
    try { linkSync(tmp,target) } catch(e) {
      if (e.code !== 'EEXIST') throw e
      if (readFileSync(target,'utf8') !== body) throw new Error('M3 deployment already belongs to another root or registration')
    }
  } finally {unlinkSync(tmp)}
  const stateDirectory=join(config.journalDirectory,'m3-merge',digest(rootId))
  mkdirSync(stateDirectory,{recursive:true,mode:0o700})
  return stateDirectory
}

export function validateProposedTargets(items, targets) {
  if (!Array.isArray(items) || items.length !== targets.length) {
    throw new ProposalError('invalid-target-count', [{field:'items', actual:Array.isArray(items) ? items.length : null,
      required:targets.length, expectedIds:targets.map(t=>t.id)}])
  }
  for (const target of targets) {
    const item = items.find(i => i?.id === target.id)
    if (!item || !Array.isArray(item.writes) || !item.writes.every(safePath) ||
        JSON.stringify([...item.writes].sort()) !== JSON.stringify(target.writes)) {
      throw new ProposalError('invalid-target-or-scope', [{target:target.id, field:item?'writes':'id',
        expectedWrites:target.writes, expectedIds:targets.map(t=>t.id)}])
    }
  }
}

export function rootFileAllowed(agent, registeredRoot, name, path, repairPaths, helperAllowed) {
  try {
    if (typeof path !== 'string' || !path || path.includes('\0')) return false
    const cwd = agent.session.snapshotEvents().findLast(e => e.type === 'working-directory/change')?.data.cwd ?? agent.session.header.cwd ?? process.cwd()
    if (realpathSync(cwd) !== registeredRoot) return false
    const selected = resolve(cwd,path)
    const rel = relative(registeredRoot,selected).split(sep).join('/')
    if (!safePath(rel) || !inside(registeredRoot,selected)) return false
    if (name !== 'read' && !repairPaths.includes(rel) && !helperAllowed?.(rel)) return false
    if (realpathSync(dirname(selected)) !== dirname(selected)) return false
    try {
      const stat = lstatSync(selected)
      return stat.isFile() && stat.nlink === 1 && realpathSync(selected) === selected
    } catch (e) {
      return e.code === 'ENOENT' && name === 'write'
    }
  } catch { return false }
}
