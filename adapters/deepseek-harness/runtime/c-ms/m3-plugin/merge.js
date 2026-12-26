// Trusted host only. Workers never mount this journal or the parent's checkout.
import { createHash, randomUUID } from 'node:crypto'
import {
  closeSync, existsSync, fsyncSync, linkSync, lstatSync, mkdirSync, openSync,
  readFileSync, readdirSync, realpathSync, renameSync, rmdirSync, unlinkSync, writeFileSync,
} from 'node:fs'
import { basename, dirname, isAbsolute, join, parse, relative, resolve, sep } from 'node:path'

const hash = bytes => createHash('sha256').update(bytes).digest('hex')
const stamp = value => hash(JSON.stringify(value))
const MAX_FILE = 4 * 1024 * 1024
const MAX_TREE = 64 * 1024 * 1024
const MAX_ENTRIES = 4096
const sorted = values => Array.from(values).sort()
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b)
const refuse = reason => { throw new Error(reason) }

function safeName(name) {
  if (typeof name !== 'string' || name.length > 240 || !name.length) refuse('invalid-artifact-path')
  for (const part of name.split('/')) {
    if (!/^[A-Za-z0-9_.-]+$/.test(part) || /^[.]+$|[.]$/.test(part) ||
        /^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)/i.test(part) ||
        /^(?:\.git|\.hg|\.svn)$/i.test(part)) refuse('unsupported-artifact-path: ' + name)
  }
  return name
}

function separate(dirs) {
  for (const [i, dir] of dirs.entries()) {
    for (const other of dirs.slice(i + 1)) {
      const inside = (a, b) => {
        const r = relative(a, b)
        return !r || (r !== '..' && !r.startsWith('..' + sep) && !isAbsolute(r))
      }
      if (inside(dir, other) || inside(other, dir)) refuse('overlapping-workspace-directories')
    }
  }
}

function directory(path) {
  if (typeof path !== 'string' || !isAbsolute(path) || resolve(path) === parse(path).root ||
      !lstatSync(path).isDirectory()) refuse('expected-dedicated-directory')
  return realpathSync(path)
}

function flushDir(dir) {
  if (process.platform !== 'linux') return
  const fd = openSync(dir, 'r')
  try { fsyncSync(fd) } finally { closeSync(fd) }
}

// The destination of a content blob or a one-time journal is never overwritten.
function save(path, bytes, replace = false, mode = 0o600) {
  const tmp = join(dirname(path), '.sp-stage-' + randomUUID())
  const fd = openSync(tmp, 'wx', mode)
  try {
    try { writeFileSync(fd, bytes); fsyncSync(fd) } finally { closeSync(fd) }
    if (replace) renameSync(tmp, path)
    else linkSync(tmp, path)
  } finally { if (existsSync(tmp)) unlinkSync(tmp) }
  flushDir(dirname(path))
}

function makeTree(dir, onFile) {
  const files = [], dirs = [], aliases = new Set()
  let bytes = 0
  function visit(parent) {
    for (const name of sorted(readdirSync(join(dir, parent)))) {
      const key = safeName(parent ? parent + '/' + name : name)
      if (aliases.has(key.toLowerCase()) || aliases.size >= MAX_ENTRIES) refuse('ambiguous-or-large-tree: ' + key)
      aliases.add(key.toLowerCase())
      const full = join(dir, key), st = lstatSync(full)
      if (st.isDirectory()) { dirs.push(key); visit(key); continue }
      if (!st.isFile() || st.nlink !== 1) refuse('non-regular-linked-artifact: ' + key)
      bytes += st.size
      if (st.size > MAX_FILE || bytes > MAX_TREE) refuse('snapshot-byte-limit')
      const data = readFileSync(full)
      if (data.length !== st.size) refuse('file-changed-while-snapshotting')
      const entry = { path: key, hash: hash(data), executable: Boolean(st.mode & 0o111) }
      files.push(entry)
      onFile?.(entry, data)
    }
  }
  visit('')
  return { dirs, files }
}

function byPath(tree) { return new Map(tree.files.map(entry => [entry.path, entry])) }
function changes(base, now) {
  const left = byPath(base), right = byPath(now)
  return sorted(new Set([...left.keys(), ...right.keys()])).filter(key => !same(left.get(key), right.get(key)))
}

function conflicts(paths) {
  const known = new Set()
  for (const path of paths) {
    const name = safeName(path).toLowerCase()
    if (known.has(name)) refuse('write-path-conflict: ' + path)
    known.add(name)
  }
  for (const name of known) {
    let parent = name
    while (parent.includes('/')) {
      parent = parent.slice(0, parent.lastIndexOf('/'))
      if (known.has(parent)) refuse('ancestor-write-conflict: ' + parent)
    }
  }
}

function readJson(file) { return JSON.parse(readFileSync(file, 'utf8')) }

export class MergeStore {
  constructor({ workspaceRoot, stateDirectory, slots, rootCheck }) {
    this.root = directory(workspaceRoot)
    // State is created by the trusted deployment outside all solver-visible directories.
    if (!isAbsolute(stateDirectory)) refuse('expected-private-state-directory')
    const statePath = resolve(stateDirectory), ancestor = []
    let existing = statePath
    while (!existsSync(existing)) { ancestor.unshift(basename(existing)); existing = dirname(existing) }
    this.state = join(realpathSync(existing), ...ancestor)
    this.checkDir = directory(rootCheck.directory)
    this.slots = new Map(Object.entries(slots).map(([id, slot]) => {
      if (!/^[a-zA-Z0-9_-]{1,48}$/.test(id) || !Array.isArray(slot.writes) || !slot.writes.length) refuse('invalid-slot')
      return [id, { dir: directory(slot.directory), writes: sorted(slot.writes.map(safeName)) }]
    }))
    separate([this.root, this.state, this.checkDir, ...[...this.slots.values()].map(slot => slot.dir)])
    conflicts([...this.slots.values()].flatMap(slot => slot.writes))
    this.repairs = new Set((rootCheck.repairPaths || []).map(safeName))
    for (const slot of this.slots.values()) for (const path of slot.writes) this.repairs.add(path)
    if (!Array.isArray(rootCheck.argv) || !rootCheck.argv.length || rootCheck.argv.some(x => typeof x !== 'string')) refuse('missing-root-check-argv')
    this.checkSpec = stamp(rootCheck.argv)
    this.registration = stamp([this.root, this.checkDir, this.checkSpec, sorted(this.repairs),
      sorted(this.slots.keys()).map(id => [id, this.slots.get(id)])])
    mkdirSync(join(this.state, 'blobs'), { recursive: true, mode: 0o700 })
  }
  file(name) { return join(this.state, name + '.json') }
  json(name, value) { save(this.file(name), JSON.stringify(value), true) }
  blob(entry) {
    const data = readFileSync(join(this.state, 'blobs', entry.hash))
    if (hash(data) !== entry.hash) refuse('private-artifact-hash-mismatch')
    return data
  }
  snapshot(dir) {
    return makeTree(dir, (entry, bytes) => {
      const p = join(this.state, 'blobs', entry.hash)
      if (!existsSync(p)) {
        try { save(p, bytes) } catch (e) { if (e.code !== 'EEXIST') throw e }
      }
    })
  }
  materialize(tree, dir) {
    const current = makeTree(dir), present = byPath(current), expected = byPath(tree)
    if (current.dirs.some(key => !tree.dirs.includes(key)) ||
        current.files.some(entry => !same(entry, expected.get(entry.path)))) refuse('checkout-conflict')
    for (const sub of tree.dirs) if (!current.dirs.includes(sub)) mkdirSync(join(dir, sub))
    for (const entry of tree.files) {
      if (!present.has(entry.path)) save(join(dir, entry.path), this.blob(entry), false, entry.executable ? 0o755 : 0o644)
    }
    if (!same(makeTree(dir), tree)) refuse('checkout-digest-mismatch')
  }
  wave(offerId) {
    const wave = readJson(this.file('wave'))
    if (wave.offerId !== offerId || wave.registration !== this.registration) refuse('offer-does-not-own-checkout')
    return wave
  }
  prepareSerial({ offerId }) {
    if (typeof offerId !== 'string' || !offerId) refuse('unregistered-wave')
    if (existsSync(this.file('wave'))) {
      const { baselineId } = this.wave(offerId)
      return { baselineId }
    }
    if (readdirSync(this.checkDir).length) refuse('unowned-checkout')
    const base = this.snapshot(this.root), baselineId = stamp(base)
    save(this.file('wave'), JSON.stringify({ offerId, registration: this.registration, baselineId, base, ready: false, serialOnly: true }))
    return { baselineId }
  }
  prepare({ offerId, items }) {
    if (typeof offerId !== 'string' || !offerId || !Array.isArray(items) || items.length !== this.slots.size) refuse('unregistered-wave')
    const ids = sorted(items.map(i => i.id))
    if (!same(ids, sorted(this.slots.keys()))) refuse('unexpected-wave-items')
    for (const { id, writes } of items) if (!Array.isArray(writes) || !same(sorted(writes), this.slots.get(id).writes)) refuse('unregistered-write-path')
    if (existsSync(this.file('wave'))) {
      const existing = this.wave(offerId)
      if (existing.serialOnly) refuse('serial-offer-has-no-branch')
      if (!existing.ready) {
        for (const slot of this.slots.values()) this.materialize(existing.base, slot.dir)
        this.json('wave', { ...existing, ready: true })
      }
      return { baselineId: existing.baselineId, items: ids }
    }
    for (const dir of [...this.slots.values()].map(s => s.dir)) {
      if (readdirSync(dir).length) refuse('checkout-not-empty')
    }
    const base = this.snapshot(this.root), files = byPath(base)
    const names = new Map([...base.dirs, ...files.keys()].map(key => [key.toLowerCase(), key]))
    for (const key of this.repairs) {
      const parent = key.slice(0, Math.max(0, key.lastIndexOf('/')))
      if ((parent && !base.dirs.includes(parent)) || base.dirs.includes(key) ||
          (names.has(key.toLowerCase()) && names.get(key.toLowerCase()) !== key)) refuse('invalid-registered-target: ' + key)
    }
    const wave = { offerId, registration: this.registration, baselineId: stamp(base), base, ready: false }
    save(this.file('wave'), JSON.stringify(wave))
    for (const slot of this.slots.values()) this.materialize(base, slot.dir)
    wave.ready = true
    this.json('wave', wave)
    return { baselineId: wave.baselineId, items: ids }
  }
  slot(offerId, itemId) {
    if (!this.wave(offerId).ready || !this.slots.has(itemId)) refuse('unknown-or-unready-branch')
    return this.slots.get(itemId)
  }
  importedItems() {
    return [...this.slots.keys()].filter(id=>existsSync(this.file('adopt-'+id)) && readJson(this.file('adopt-'+id)).done)
  }
  parentConflicts(offerId,itemIds) {
    const baseline=byPath(this.wave(offerId).base), current=byPath(makeTree(this.root)), conflicts=[]
    for (const itemId of itemIds) {
      const patch=this.receipt({offerId,itemId})
      if (!patch) continue
      const path=this.file('adopt-'+itemId), prior=existsSync(path)&&readJson(path)
      if (prior?.done) continue
      for (const f of patch.files) {
        const now=current.get(f.path)
        if (!same(now,baseline.get(f.path)) && !(prior && same(now,f)))
          conflicts.push({itemId,path:f.path,baselineHash:baseline.get(f.path)?.hash??null,
            parentHash:now?.hash??null,offeredHash:f.hash,patchReceiptId:patch.receiptId})
      }
    }
    return conflicts
  }
  importDelivered({offerId,itemIds}) {
    const wave=this.wave(offerId), baseline=byPath(wave.base), current=byPath(makeTree(this.root))
    if (!Array.isArray(itemIds) || !itemIds.length || new Set(itemIds).size !== itemIds.length) refuse('duplicate-or-empty-import')
    const children = new Set()
    const plans=itemIds.map(id=>{
      const receipt=this.receipt({offerId,itemId:id})
      if(!receipt)refuse('missing-branch-receipt')
      const {receiptId,...sealed}=receipt
      if(receipt.offerId!==offerId || receipt.itemId!==id || receipt.baselineId!==wave.baselineId ||
          !receipt.childId || children.has(receipt.childId) || receiptId!=='patch-'+stamp(sealed) ||
          !Array.isArray(receipt.files) || !receipt.files.length ||
          receipt.files.some(f=>!this.slots.get(id).writes.includes(f.path))) refuse('invalid-branch-receipt')
      children.add(receipt.childId)
      const path=this.file('adopt-'+id), prior=existsSync(path)&&readJson(path)
      if(prior && prior.receiptId!==receipt.receiptId)refuse('conflicting-patch')
      if(!prior?.done)for(const f of receipt.files){
        if(!same(current.get(f.path),baseline.get(f.path)) && !(prior && same(current.get(f.path),f)))refuse('parent-branch-write-conflict: '+f.path)
      }
      return {id,receipt,prior}
    })
    // Validate all pending content before changing any root file. Durable intents
    // still allow the original same-receipt recovery after a filesystem interruption.
    const contents=new Map()
    for(const {receipt,prior} of plans) if(!prior?.done) for(const f of receipt.files) {
      if(!contents.has(f.hash)) contents.set(f.hash,this.blob(f))
    }
    for(const {id,receipt,prior} of plans){
      if(prior?.done)continue
      const plan={done:false,receiptId:receipt.receiptId,files:receipt.files}
      this.json('adopt-'+id,plan)
      for(const f of receipt.files){
        if(same(current.get(f.path),f))continue
        save(join(this.root,f.path),contents.get(f.hash),current.has(f.path),f.executable?0o755:0o644)
      }
      this.json('adopt-'+id,{...plan,done:true})
    }
    return {adopted:this.importedItems(),receipts:plans.map(p=>p.receipt.receiptId)}
  }
  branchDigest({ offerId, itemId }) { return stamp(makeTree(this.slot(offerId, itemId).dir)) }
  receipt({ offerId, itemId }) {
    this.slot(offerId, itemId)
    const path = this.file('receipt-' + itemId)
    return existsSync(path) ? readJson(path) : null
  }
  seal({ offerId, itemId, childId, checkedDigest }) {
    const slot = this.slot(offerId, itemId), wave = this.wave(offerId)
    if (typeof childId !== 'string' || !childId.trim()) refuse('missing-child-identity')
    const prev = this.receipt({ offerId, itemId })
    if (prev) {
      if (prev.childId !== childId || prev.checkedDigest !== checkedDigest) refuse('conflicting-delivery')
      return prev
    }
    const tree = this.snapshot(slot.dir)
    if (stamp(tree) !== checkedDigest) refuse('branch-changed-after-local-check')
    if (!same(tree.dirs, wave.base.dirs)) refuse('unowned-directory-change')
    const delta = changes(wave.base, tree), next = byPath(tree), base = byPath(wave.base)
    if (!delta.length) refuse('empty-delivery')
    for (const key of delta) {
      if (!slot.writes.includes(key) || !next.has(key) || next.get(key).executable !== (base.get(key)?.executable ?? false)) refuse('unowned-or-unsupported-change: ' + key)
    }
    const value = { offerId, itemId, childId, checkedDigest, baselineId: wave.baselineId, files: delta.map(key => next.get(key)) }
    const receipt = { ...value, receiptId: 'patch-' + stamp(value) }
    save(this.file('receipt-' + itemId), JSON.stringify(receipt))
    return receipt
  }
  merge({ offerId }) {
    const wave = this.wave(offerId), journal = this.file('import'), base = byPath(wave.base)
    const receipts = sorted(this.slots.keys()).map(itemId => this.receipt({ offerId, itemId }) || refuse('missing-branch-receipt: ' + itemId))
    const files = receipts.flatMap(r => r.files)
    if (new Set(receipts.map(r => r.childId)).size !== receipts.length) refuse('duplicate-child-identity')
    let plan
    if (existsSync(journal)) {
      plan = readJson(journal)
      if (plan.offerId !== offerId || !same(plan.files, files)) refuse('import-receipt-mismatch')
      if (plan.done) return { ...plan, replay: true }
    } else {
      if (!same(makeTree(this.root), wave.base)) refuse('stale-root-baseline')
      plan = { offerId, receipts: receipts.map(r => r.receiptId), files, done: false }
      save(journal, JSON.stringify(plan))
    }
    // Resume an interrupted import only if every path is either its recorded old
    // or new version. Check the whole tree before resuming even the first write.
    const current = makeTree(this.root), currentFiles = byPath(current), desired = new Map(files.map(f => [f.path, f]))
    if (!same(current.dirs, wave.base.dirs)) refuse('root-directories-changed')
    for (const key of changes(wave.base, current)) {
      if (!desired.has(key) || !same(currentFiles.get(key), desired.get(key))) refuse('root-import-conflict: ' + key)
    }
    const contents = new Map(files.map(f => [f.path, this.blob(f)]))
    for (const file of files) {
      if (same(currentFiles.get(file.path), file)) continue
      const target = join(this.root, file.path)
      const mode = base.has(file.path) ? lstatSync(target).mode & 0o777 : 0o644
      save(target, contents.get(file.path), base.has(file.path), mode)
    }
    plan.done = true
    this.json('import', plan)
    return { ...plan, replay: false }
  }
  prepareRootCheck({ offerId, serial = false }) {
    const wave = this.wave(offerId)
    if (serial) {
      if (existsSync(this.file('import'))) refuse('serial-check-after-import')
    } else {
      const imported = existsSync(this.file('import')) && readJson(this.file('import'))
      if (!imported || !imported.done || imported.offerId !== offerId) refuse('root-import-incomplete')
    }
    const snapshot = this.snapshot(this.root)
    if (!same(wave.base.dirs, snapshot.dirs) || changes(wave.base, snapshot).some(path => !this.repairs.has(path))) refuse('protected-root-input-changed')
    // Finish an interrupted refresh before allocating another ticket. The worker
    // is launched only after the old and new file manifests have been reconciled.
    const intent = this.file('root-refresh')
    if (existsSync(intent)) {
      const prior = this.finishRefresh(readJson(intent))
      if (prior.sourceDigest === stamp(snapshot) && !Object.hasOwn(prior, 'success')) return prior
    }
    const priorFile = this.file('root-check'), old = makeTree(this.checkDir)
    if (existsSync(priorFile)) {
      if (readJson(priorFile).sourceDigest !== stamp(old)) refuse('dirty-checkout')
    } else if (old.files.length || old.dirs.length) refuse('unowned-checkout')
    const ticket = { offerId, checkId: randomUUID(), sourceDigest: stamp(snapshot), commandDigest: this.checkSpec,
      route: serial ? 'serial' : 'merged' }
    const refresh = { old, next: snapshot, ticket }
    save(intent, JSON.stringify(refresh))
    return this.finishRefresh(refresh)
  }
  finishRefresh({ old, next, ticket }) {
    const current = makeTree(this.checkDir), before = byPath(old), after = byPath(next)
    if (current.dirs.some(d => !old.dirs.includes(d) && !next.dirs.includes(d)) ||
        current.files.some(f => !same(f, before.get(f.path)) && !same(f, after.get(f.path)))) refuse('conflicting-checkout-during-refresh')
    for (const f of current.files) if (!same(f, after.get(f.path))) unlinkSync(join(this.checkDir, f.path))
    for (const d of current.dirs.slice().reverse()) if (!next.dirs.includes(d)) rmdirSync(join(this.checkDir, d))
    this.materialize(next, this.checkDir)
    const pointer = this.file('root-check')
    const previous = existsSync(pointer) && readJson(pointer)
    if (previous?.checkId !== ticket.checkId) this.json('root-check', ticket)
    unlinkSync(this.file('root-refresh'))
    flushDir(this.state)
    return readJson(pointer)
  }
  recordRootCheck({ offerId, checkId, sourceDigest, success, output }) {
    const ticket = readJson(this.file('root-check'))
    if (ticket.offerId !== offerId || ticket.checkId !== checkId || ticket.sourceDigest !== sourceDigest ||
        ticket.commandDigest !== this.checkSpec || typeof success !== 'boolean' ||
        sourceDigest !== stamp(makeTree(this.root)) || sourceDigest !== stamp(makeTree(this.checkDir))) refuse('stale-root-check-result')
    const result = { ...ticket, success, output: String(output ?? '').slice(-8192) }
    const history = this.file('check-' + checkId)
    if (existsSync(history)) {
      if (!same(readJson(history), result)) refuse('conflicting-root-check-result')
    } else save(history, JSON.stringify(result))
    this.json('root-check', result)
    return result
  }
  requireVerified({ offerId, serial = false }) {
    const path = this.file('root-check')
    this.wave(offerId)
    const receipt = existsSync(path) && readJson(path)
    if (!receipt || receipt.offerId !== offerId || receipt.route !== (serial ? 'serial' : 'merged') ||
        receipt.success !== true || receipt.commandDigest !== this.checkSpec ||
        receipt.sourceDigest !== stamp(makeTree(this.root))) refuse('current-root-has-no-passing-check')
    return receipt
  }
}
