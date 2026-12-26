import { createHash, randomUUID } from 'node:crypto'
import {
  closeSync, fsyncSync, linkSync, mkdirSync, openSync, readFileSync,
  readdirSync, realpathSync, statSync, unlinkSync, writeFileSync,
} from 'node:fs'
import { isAbsolute, join, relative, resolve, sep } from 'node:path'

const digest = value => createHash('sha256').update(value).digest('hex')
const copy = value => structuredClone(value)
const MAX_EVIDENCE = 24
const MAX_FILE_BYTES = 1024 * 1024

// Compare the committed read's bounded excerpt and the on-disk file version
// separately. A partial native read is never reported as a full-file observation.
function fileVersion(root, input) {
  if (typeof input !== 'string' || !input || input.includes('\0')) return null
  try {
    const actual = realpathSync(resolve(root, input))
    const rel = relative(root, actual)
    if (!rel || rel === '..' || rel.startsWith('..' + sep) || isAbsolute(rel)) return null
    const stat = statSync(actual)
    if (!stat.isFile() || stat.size > MAX_FILE_BYTES) return null
    return { path: rel.split(sep).join('/'), sha256: digest(readFileSync(actual)) }
  } catch {
    return null
  }
}

// Snapshots are private to a root session. Publish a new revision with link()
// so that even two recovering host processes cannot acquire the same item.
function store(directory, owner) {
  const dir = join(directory, 'm2-roots', digest(owner))
  mkdirSync(dir, { recursive: true, mode: 0o700 })
  const initial = {    
schema: 1, rootId: owner, revision: 0, generation: 0, lastSeq: -1,
    evidence: [], window: -1, windowStep: 0, stepCount: 0, lastStepSeq: -1, evaluated: -1, evaluations: [], offers: []  
}
  function read() {
    const revisions = readdirSync(dir).filter(f => /^\d{12}\.json$/.test(f)).sort()
    if (!revisions.length) return copy(initial)
    const last = revisions.at(-1)
    const value = JSON.parse(readFileSync(join(dir, last), 'utf8'))
    if (value.schema !== 1 || value.rootId !== owner || value.revision !== Number(last.slice(0, 12))) {
      throw new Error('Malformed M2 control journal')
    }
    return value
  }
  function change(fn) {
    for (let attempt = 0;attempt < 5;attempt++) {
      const state = read()
      const { value, save = true } = fn(state)
      if (!save) return copy(value)
      state.revision++
      const file = join(dir, String(state.revision).padStart(12, '0') + '.json')
      const temp = join(dir, randomUUID() + '.tmp')
      const fd = openSync(temp, 'wx', 0o600)
      try {
        try {
          writeFileSync(fd, JSON.stringify(state))
          fsyncSync(fd)
        } finally { closeSync(fd) }
        try { linkSync(temp, file) }
        catch (e) { if (e.code === 'EEXIST') continue; throw e }
        if (process.platform === 'linux') {
          const dirFd = openSync(dir, 'r')
          try { fsyncSync(dirFd) } finally { closeSync(dirFd) }
        }
        return copy(value)
      } finally { unlinkSync(temp) }
    }
    throw new Error('M2 journal is busy; no new action authorized')
  }
  return { read, change }
}

function short(value, limit) {
  if (typeof value !== 'string') return null
  const s = value.trim()
  return s.length && s.length <= limit ? s : null
}

function readyItems(inputs, evidence) {
  if (!Array.isArray(inputs) || inputs.length < 2 || inputs.length > 8) throw new Error('expected-2-to-8-items')
  const byId = new Map(evidence.map(e => [e.id, e]))
  const seen = new Set()
  const normalized = inputs.map(row => {
    const id = row?.id
    if (typeof id !== 'string' || !/^[a-zA-Z0-9_-]{1,48}$/.test(id) ||
      Object.hasOwn(Object.prototype, id) || seen.has(id)) throw new Error('invalid-or-duplicate-item')
    seen.add(id)
    const goal = short(row.goal, 360), acceptance = short(row.acceptance, 420)
    if (!goal || !acceptance) throw new Error('missing-goal-or-acceptance')
    if (!Array.isArray(row.evidenceIds) || !row.evidenceIds.length || row.evidenceIds.length > 8) throw new Error('missing-evidence')
    const evidenceIds = [...new Set(row.evidenceIds)]
    if (evidenceIds.some(key => !byId.has(key))) throw new Error('unknown-evidence')
    const dependsOn = row.dependsOn ?? []
    if (!Array.isArray(dependsOn) || dependsOn.some(value => typeof value !== 'string')) throw new Error('invalid-dependency')
    if (!Array.isArray(row.writes) || !row.writes.length || row.writes.some(v => typeof v !== 'string')) throw new Error('missing-writes')
    return { id, goal, acceptance, evidenceIds, dependsOn, writes: [...row.writes], evidence: evidenceIds.map(key => byId.get(key)) }
  })
  if (normalized.some(row => row.dependsOn.some(id => !seen.has(id)))) throw new Error('unknown-dependency')
  // In this first wave the producer must finish before its consumer can be delegated.
  // Each child owns a report keyed by item ID; it has no writable file set.
  const ready = normalized.filter(i => i.dependsOn.length === 0)
  for (let a = 0;a < ready.length;a++) {
    for (const b of ready.slice(a + 1)) {
      const left = ready[a]
      const externalRead = (consumer, producer) => consumer.evidence.some(e => producer.writes.includes(e.path))
      if (externalRead(left,b) || externalRead(b,left)) continue
      if (left.goal.toLowerCase() === b.goal.toLowerCase()) continue
      const rightKeys = new Set(b.evidenceIds)
      if (left.evidenceIds.some(id => !rightKeys.has(id)) && b.evidenceIds.some(id => !left.evidenceIds.includes(id))) {
        return [left, b]
      }
    }
  }
  throw new Error('independent-width-below-two')
}

const serial = reason => ({ status: 'serial', reason })
const fixtureCritic = () => ({ worth_parallel: true, reason: 'Two ready implementation outputs have distinct evidence and deployment-registered write scopes.' })

export function createReceiptId(offerId, itemId, childId, result) {
  return 'receipt-' + digest(JSON.stringify([offerId, itemId, childId, result])).slice(0, 24)
}

export function createController({ rootId, workspace, journalDirectory, critic = fixtureCritic,
  criticTimeoutMs = 3000, maxOffers = 1 }) {
  if (!short(rootId, 512) || !isAbsolute(journalDirectory) || !isAbsolute(workspace)) throw new Error('Invalid M2 root context')
  const root = realpathSync(workspace)
  mkdirSync(journalDirectory, { recursive: true, mode: 0o700 })
  const relJournal = relative(root, realpathSync(journalDirectory))
  if (relJournal === '' || (!isAbsolute(relJournal) && relJournal !== '..' && !relJournal.startsWith('..' + sep))) {
    throw new Error('M2 journal must be outside the task workspace')
  }
  const journal = store(journalDirectory, rootId)
  const latest = s => s.offers.at(-1) ?? null
  const current = (s, id) => {
    const o = s.offers.find(v => v.offerId === id)
    if (!o) throw new Error('unknown-offer')
    return o
  }
  function pathsCurrent(items) {
    return items.every(i => i.evidence.every(e => fileVersion(root, e.path)?.sha256 === e.sha256))
  }
  const view = s => ({    
generation: s.generation, evidence: s.evidence, eligible: s.evidence.length >= 2 &&
      s.evaluated < s.generation && s.offers.length < maxOffers && !s.offers.some(o => o.status === 'offered' || o.status === 'accepted')  
})
  const publicOffer = o => o && {    
status: o.status, offerId: o.offerId, generation: o.generation, items: o.items,
    critic: o.critic, reason: o.reason ?? o.critic.reason  
}
  return {
    observeRead({ seq, path, text }) {
      if (!Number.isSafeInteger(seq) || seq < 0 || typeof text !== 'string' || !text.trim()) return null
      const file = fileVersion(root, path)
      if (!file) return null
      const textDigest = digest(text)
      return journal.change(s => {
        const previous = s.evidence.find(e => e.path === file.path)
        if (seq <= s.lastSeq) return { value: previous?.seq === seq ? previous : null, save: false }
        s.lastSeq = seq
        if (previous?.sha256 === file.sha256 && previous.observedSha256 === textDigest) return { value: previous }
        const e = {          
...file, seq, id: 'ev-' + seq + '-' + textDigest.slice(0, 12),
          observedSha256: textDigest, summary: text.slice(0, 320)        
}
        s.evidence = s.evidence.filter(old => old.path !== file.path).concat(e).slice(-MAX_EVIDENCE)
        s.generation++
        const oldOffer = latest(s)
        if (oldOffer?.status === 'offered') { oldOffer.status = 'expired'; oldOffer.reason = 'new-evidence' }
        return { value: e }
      })
    },
    advanceStep({ seq }) {
      if (!Number.isSafeInteger(seq) || seq < 0) return
      journal.change(s => {
        if (seq <= s.lastStepSeq) return { value: null, save: false }
        s.lastStepSeq = seq
        s.stepCount++
        const o = latest(s)
        if (o?.status === 'offered' && s.stepCount - o.offeredAt > 3) {
          o.status = 'expired'; o.reason = 'offer-window-expired'
        }
        return { value: null }
      })
    },
    frontier: () => copy(view(journal.read())),
    recoverWindow() {
      const s = journal.read()
      return view(s).eligible && s.window === s.generation && s.stepCount - s.windowStep <= 3 ? copy(view(s)) : null
    },
    takeWindow() {
      return journal.change(s => {
        if (s.window >= s.generation || !view(s).eligible) return { value: null, save: false }
        s.window = s.generation
        s.windowStep = s.stepCount
        return { value: view(s) }
      })
    },
    async report({ items }) {
      const prep = journal.change(s => {
        if (!view(s).eligible) return { value: serial('window-ineligible'), save: false }
        s.evaluated = s.generation
        if (s.window !== s.generation || s.stepCount - s.windowStep > 3) {
          s.evaluations.push({ generation: s.generation, reason: 'no-live-report-window' })
          return { value: serial('no-live-report-window') }
        }
        let selected
        try { selected = readyItems(items, s.evidence) } catch (e) {
          s.evaluations.push({ generation: s.generation, reason: e.message })
          return { value: serial(e.message) }
        }
        if (!pathsCurrent(selected)) {
          s.evaluations.push({ generation: s.generation, reason: 'stale-file' })
          return { value: serial('stale-file') }
        }
        s.evaluations.push({ generation: s.generation, reason: 'critic-pending' })
        return { value: { generation: s.generation, selected } }
      })
      if (prep.status === 'serial') return prep
      let choice, timer
      try {
        choice = await Promise.race([Promise.resolve().then(() => critic(copy(prep))),
        new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('critic-timeout')), criticTimeoutMs) })])
      } catch (e) {
        choice = { worth_parallel: false, reason: e.message === 'critic-timeout' ? 'critic-timeout' : 'critic-error' }
      } finally { clearTimeout(timer) }
      return journal.change(s => {
        const evaluation = s.evaluations.find(r => r.generation === prep.generation)
        if (s.generation !== prep.generation || !pathsCurrent(prep.selected)) choice = { worth_parallel: false, reason: 'stale-evidence' }
        if (typeof choice?.worth_parallel !== 'boolean' || !short(choice.reason, 500)) choice = { worth_parallel: false, reason: 'invalid-critic' }
        evaluation.reason = choice.reason
        if (!choice.worth_parallel) return { value: serial(choice.reason) }
        const o = {          
status: 'offered', offerId: 'sp-' + digest(rootId + '|' + s.generation).slice(0, 24),
          generation: s.generation, offeredAt: s.stepCount, items: prep.selected, critic: { worth_parallel: true, reason: choice.reason }, claims: {}        
}
        s.offers.push(o)
        return { value: publicOffer(o) }
      })
    },
    offer: () => copy(publicOffer(latest(journal.read()))),
    decide({ offerId, accept, reason }) {
      if (typeof accept !== 'boolean' || !short(reason, 500)) throw new Error('A decision requires a boolean and a reason')
      return journal.change(s => {
        const o = current(s, offerId)
        if (o.status !== 'offered') return { value: serial('offer-already-decided'), save: false }
        if (s.generation !== o.generation || !pathsCurrent(o.items)) {
          o.status = 'expired'; o.reason = 'stale-evidence'; return { value: serial(o.reason) }
        }
        o.status = accept ? 'accepted' : 'declined'; o.reason = reason.trim()
        return { value: publicOffer(o) }
      })
    },
    close({ offerId, reason }) {
      if (!short(reason, 500)) throw new Error('Closing an offer requires a reason')
      return journal.change(s => {
        const o = current(s, offerId)
        if (o.closure) return { value: o.closure, save: false }
        if (o.status !== 'accepted') throw new Error('Only an accepted incomplete offer can be closed')
        const received = [], missing = []
        for (const item of o.items) {
          const receipt = Object.hasOwn(o.claims, item.id) && o.claims[item.id].receipt
          if (receipt) received.push({ itemId: item.id, receiptId: receipt.receiptId })
          else missing.push(item.id)
        }
        o.status = received.length ? 'closed_partial' : 'closed_unfulfilled'
        o.closure = { offerId, status: o.status, reason: reason.trim(), received, missing }
        return { value: o.closure }
      })
    },
    claim({ offerId, itemId }) {
      return journal.change(s => {
        const o = current(s, offerId), item = o.items.find(i => i.id === itemId)
        if (o.status !== 'accepted' || !item || Object.hasOwn(o.claims, itemId)) throw new Error('claim-not-available')
        if (!pathsCurrent([item])) throw new Error('stale-evidence')
        const nativeName = 'sp-m2-' + digest(JSON.stringify([offerId, itemId])).slice(0, 24)
        o.claims[itemId] = { nativeName, childId: null, receipt: null }
        return { value: { status: 'claimed', item, offerId, nativeName } }
      })
    },
    lookupClaim(nativeName) {
      for (const o of journal.read().offers) {
        const item = o.items.find(i => Object.hasOwn(o.claims, i.id) && o.claims[i.id].nativeName === nativeName)
        if (item) return { offerId: o.offerId, itemId: item.id, item, childId: o.claims[item.id].childId }
      }
      return null
    },
    bind({ offerId, itemId, childId }) {
      if (!short(childId, 512) || childId === rootId) throw new Error('invalid-child')
      return journal.change(s => {
        const o = current(s, offerId), claim = Object.hasOwn(o.claims, itemId) && o.claims[itemId]
        if (!claim) throw new Error('no-claim')
        if (claim.childId === childId) return { value: { childId }, save: false }
        if (claim.childId || s.offers.some(v => Object.values(v.claims).some(c => c.childId === childId))) throw new Error('child-already-bound')
        claim.childId = childId
        return { value: { childId } }
      })
    },
    branch(childId) {
      if (!childId) return null
      for (const o of journal.read().offers) {
        const item = o.items.find(i => Object.hasOwn(o.claims, i.id) && o.claims[i.id].childId === childId)
        if (item) return { offerId: o.offerId, status: o.status, item, childId, receipt: o.claims[item.id].receipt }
      }
      return null
    },
    deliver({ offerId, itemId, childId, result }) {
      if (!short(result, 3000) || !short(childId, 512)) throw new Error('invalid-delivery')
      return journal.change(s => {
        const o = current(s, offerId), claim = Object.hasOwn(o.claims, itemId) && o.claims[itemId]
        if (!claim || claim.childId !== childId) throw new Error('delivery-identity-mismatch')
        if (claim.receipt) {
          if (claim.receipt.result !== result) throw new Error('conflicting-delivery')
          return { value: claim.receipt, save: false }
        }
        if (o.status !== 'accepted') throw new Error('offer-closed-before-delivery')
        claim.receipt = {          
receiptId: createReceiptId(offerId, itemId, childId, result),
          offerId, itemId, childId, result        
}
        if (o.items.every(i => Object.hasOwn(o.claims, i.id) && o.claims[i.id].receipt)) o.status = 'delivered'
        return { value: claim.receipt }
      })
    },
  }
}
