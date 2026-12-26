import {createHash} from 'node:crypto'
import {closeSync, fsyncSync, mkdirSync, openSync, writeFileSync} from 'node:fs'
import {join} from 'node:path'

const sha = data => createHash('sha256').update(data).digest('hex')
const idPattern = /^[0-9a-f]{64}$/
const names = new Set(['Error', 'TypeError', 'SyntaxError', 'AbortError', 'TimeoutError', 'RangeError'])
const safeCode = /^(?:EACCES|EEXIST|ENOENT|EPERM|ENOSPC|EROFS|EIO|ECONNRESET|ECONNREFUSED|ETIMEDOUT|EPIPE|UND_ERR_[A-Z_]{1,45})$/

function exclusive(path, value) {
  const fd = openSync(path, 'wx', 0o600)
  try { writeFileSync(fd, JSON.stringify(value)); fsyncSync(fd) } finally { closeSync(fd) }
}

function invalid(code) {
  const error = new TypeError('Invalid M5 Critic contract')
  error.auditCode = code
  throw error
}

function describeError(error, signal) {
  const code = [error?.code, error?.cause?.code].find(v => typeof v === 'string' && safeCode.test(v))
  return {exception: names.has(error?.name) ? error.name : 'OtherError', code: code ?? null,
          detail: error?.auditCode ?? null, timedOut: signal?.reason?.name === 'TimeoutError' || error?.name === 'TimeoutError'}
}

function parseVerdict(text) {
  const value = JSON.parse(text)
  if (value === null || typeof value !== 'object' || Array.isArray(value)) invalid('verdict-not-object')
  if (typeof value.worth_parallel !== 'boolean') invalid('worth-parallel-not-boolean')
  if (typeof value.reason !== 'string') invalid('reason-not-string')
  if (!value.reason.trim()) invalid('reason-empty')
  if (value.reason.length > 500) invalid('reason-over-500-utf16-units')
  if (Object.keys(value).some(k => !['worth_parallel','reason'].includes(k))) invalid('unexpected-verdict-field')
  return value
}

export function bindValueCritic(system, route, {fetchImpl=fetch, timeout=()=>AbortSignal.timeout(75000)}={}) {
  return function createCritic(config, stateDirectory) {
    const endpoint = route(config.criticUrl)
    const model = config.criticModel ?? 'deepseek-flash'
    if (typeof model !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9./_:-]{0,127}$/.test(model)) invalid('invalid-model-id')
    const mode = config.criticMode ?? 'deepseek-disabled'
    if (!['deepseek-disabled','provider-default'].includes(mode)) invalid('invalid-critic-mode')
    const credentialName = config.criticTokenEnv ?? 'SEMSERVE_CRITIC_TOKEN'
    if (!/^[A-Z][A-Z0-9_]{0,80}$/.test(credentialName)) invalid('invalid-credential-environment')
    return async ({selected, snapshot, decisionKey, ordinal}) => {
      if (![1, 2].includes(ordinal) || !idPattern.test(decisionKey)) invalid('unregistered-decision')
      if (!snapshot || !Array.isArray(selected) || selected.length !== 2 || !Array.isArray(snapshot.candidates)) {
        invalid('missing-candidate-state')
      }
      const targetIds = selected.map(t => t.id).sort()
      if (new Set(targetIds).size !== 2 || JSON.stringify(targetIds) !== JSON.stringify(snapshot.candidates.map(t => t.id).sort())) {
        invalid('target-mismatch')
      }
      const snapshotSha256 = sha(JSON.stringify(snapshot))
      if (snapshotSha256 !== decisionKey) invalid('snapshot-hash-mismatch')
      // snapshot is the first field so the gateway can hash its exact UTF-8 JSON substring,
      // independently of Python's string and number serialization.
      const content = JSON.stringify({snapshot, schema:'m5-offer-value/1', decisionKey, ordinal, targets:targetIds})
      if (Buffer.byteLength(content) > 256 * 1024) invalid('snapshot-too-large')
      const body = JSON.stringify({model, max_tokens:512, ...(mode==='deepseek-disabled'?{thinking:{type:'disabled'}}:{}), stream:false,
                                   system, messages:[{role:'user',content}]})
      const evaluations = join(stateDirectory, 'critic-evaluations')
      mkdirSync(evaluations, {mode:0o700, recursive:true})
      const folder = join(evaluations, String(ordinal))
      // A reused ordinal, even after a crash before dispatch, never silently issues another call.
      mkdirSync(folder, {mode:0o700})
      const identity = {actor:'critic', decisionKey, ordinal, snapshotSha256, requestSha256:sha(body),
                        promptSha256:sha(system), model, mode}
      const meta = {...identity, startedMs:Date.now(), httpStatus:null, decodedResponseSha256:null, decodedResponseBytes:null}
      let stage = 'persist-intent', signal
      const diagnostic = (status, fields={}) => {
        const value = {schema:'critic-diagnostic/2', ...meta, status, stage, finishedMs:Date.now(), ...fields}
        try { exclusive(join(folder,'critic-diagnostic-v1.json'),value) }
        catch(error) {
          process.stderr.write('SEMSERVE_CRITIC_DIAGNOSTIC ' + JSON.stringify({...value, diagnosticPersistence:describeError(error)}) + '\n')
        }
      }
      try {
        exclusive(join(folder, 'critic-intent.json'), identity)
        stage = 'credential'
        const key = process.env[credentialName]
        if (!key) invalid('missing-local-credential')
        stage = 'transport-before-headers'
        signal = timeout()
        const response = await fetchImpl(endpoint, {method:'POST', redirect:'error', signal,
          headers:{'content-type':'application/json', 'anthropic-version':'2023-06-01', 'x-api-key':key, 'x-semserve-role':'critic'}, body})
        meta.httpStatus = response.status
        stage = 'http-status'
        if (!response.ok) invalid('http-not-successful')
        stage = 'transport-body'
        const bytes = new Uint8Array(await response.arrayBuffer())
        meta.decodedResponseSha256 = sha(bytes)
        meta.decodedResponseBytes = bytes.byteLength
        stage = 'outer-json'
        const result = JSON.parse(new TextDecoder().decode(bytes))
        stage = 'response-envelope'
        if (!result || !Array.isArray(result.content)) invalid('content-not-array')
        const text = result.content.filter(b => b.type === 'text').map(b => b.text).join('').trim()
        stage = 'verdict-json'
        let verdict
        try { verdict = parseVerdict(text) } catch(error) { if (error.auditCode) stage='verdict-fields'; throw error }
        stage = 'persist-result'
        exclusive(join(folder,'critic-result.json'), {...identity, responseId:result.id??null, usage:result.usage??null, verdict})
        stage = 'completed'
        diagnostic('accepted')
        return verdict
      } catch (error) {
        diagnostic('failed', describeError(error, signal))
        throw error
      }
    }
  }
}
