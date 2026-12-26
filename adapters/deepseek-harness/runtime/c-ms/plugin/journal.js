import { createHash, randomUUID } from 'node:crypto'
import { closeSync, fsyncSync, linkSync, lstatSync, mkdirSync, openSync, readFileSync, unlinkSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'

// Never persist a model-authored free-form tool name. Extend this vocabulary
// only for reviewed names. Other valid tools are still counted and paired.
const knownTools = new Set([
  'read', 'read_image', 'glob', 'grep', 'bash', 'pwsh', 'edit', 'write', 'finish_task',
  'spawn_teammate', 'wait_agent', 'send_message', 'interrupt_agent', 'list_agents',
  'team_task_create', 'team_task_list', 'team_task_get', 'team_task_update',
  'subagent', 'subagent_fork',
  'list_subagent_models', 'workflow', 'web_fetch', 'web_search',
])
const observedTypes = new Set(['tool/call', 'tool/result', 'step/end'])
const digest = value => createHash('sha256').update(value).digest('hex')
const isIndex = value => Number.isSafeInteger(value) && value >= 0

function callKey(sessionKey, id) {
  if (typeof id !== 'string' || id.length === 0) throw new Error('Missing durable call identity')
  return digest(sessionKey + '\0' + id)
}

/** Select only the pinned DSH SessionEvent schema, before crossing the audit boundary. */
export function observeRootEvent(session, event) {
  const header = session.header
  if (!header || typeof header.id !== 'string' || header.id.length === 0) throw new Error('Missing DSH session header')
  if (header.parentSession !== undefined || header.origin === 'subagent' || !observedTypes.has(event.type)) return null

  const { turn, step } = event.data
  if (![event.seq, turn, step].every(isIndex)) throw new Error('Invalid durable event position')
  const sessionKey = digest(header.id)
  const record = { schemaVersion: 1, sessionKey, seq: event.seq, type: event.type, turn, step }
  switch (event.type) {
    case 'tool/call':
      return {
        ...record,
        toolName: knownTools.has(event.data.name) ? event.data.name : 'other',
        callKey: callKey(sessionKey, event.data.callId),
      }
    case 'tool/result': {
      const message = event.data.message
      const sources = event.sourceEventSeqs
      if (message?.role !== 'tool' || message.source?.kind !== 'tool' || message.source.callId !== message.toolCallId ||
          (message.isError !== undefined && typeof message.isError !== 'boolean') ||
          !Array.isArray(sources) || sources.length !== 1 || !isIndex(sources[0]) || sources[0] >= event.seq) {
        throw new Error('Invalid DSH tool-result lineage')
      }
      return { ...record, callKey: callKey(sessionKey, message.toolCallId), callSeq: sources[0], isError: message.isError === true }
    }
    default:
      return record
  }
}

/** Publish a complete snapshot once per (session, durable seq), also across Host processes. */
export function persistRecord(directory, record) {
  const sessionDir = join(directory, record.sessionKey)
  mkdirSync(sessionDir, { recursive: true, mode: 0o700 })
  if (!lstatSync(sessionDir).isDirectory()) throw new Error('Journal session directory is not private')
  const file = join(sessionDir, String(record.seq).padStart(16, '0') + '.json')
  const tmp = join(sessionDir, '.' + randomUUID() + '.tmp')
  const bytes = JSON.stringify(record) + '\n'
  const fd = openSync(tmp, 'wx', 0o600)
  try {
    try {
      writeFileSync(fd, bytes)
      fsyncSync(fd)
    } finally {
      closeSync(fd)
    }
    try {
      linkSync(tmp, file)
    } catch (error) {
      if (error.code !== 'EEXIST') throw error
      if (!lstatSync(file).isFile() || readFileSync(file, 'utf8') !== bytes) {
        throw new Error('Conflicting observations for one DSH event')
      }
    }
  } finally {
    unlinkSync(tmp)
  }
}
