import {createHash} from 'node:crypto'
import {closeSync, fsyncSync, openSync, writeFileSync} from 'node:fs'
import {join} from 'node:path'

const digest = value => createHash('sha256').update(value).digest('hex')
function exclusive(path, value) {
  const fd = openSync(path, 'wx', 0o600)
  try { writeFileSync(fd, JSON.stringify(value)); fsyncSync(fd) } finally { closeSync(fd) }
}

function invalid(code) {
  const e = new TypeError('Invalid Critic response')
  e.auditCode = code
  throw e
}

function classifyVerdict(text) {
  const verdict = JSON.parse(text)
  if (verdict === null || typeof verdict !== 'object' || Array.isArray(verdict)) invalid('verdict-not-object')
  if (typeof verdict.worth_parallel !== 'boolean') invalid('worth-parallel-not-boolean')
  if (typeof verdict.reason !== 'string') invalid('reason-not-string')
  if (!verdict.reason.trim()) invalid('reason-empty')
  if (verdict.reason.length > 500) invalid('reason-over-500-utf16-units')
  if (Object.keys(verdict).some(k => !['worth_parallel', 'reason'].includes(k))) invalid('unexpected-verdict-field')
  return verdict
}

// Do not persist arbitrary messages, headers, URI, generated reasoning, or environment values.
// A JSON parser's error.message can include the response body itself.
function errorFields(e, signal) {
  const names = new Set(['Error','TypeError','SyntaxError','AbortError','TimeoutError','RangeError'])
  const allowedCode = /^(?:EACCES|EEXIST|ENOENT|EPERM|ENOSPC|EROFS|EIO|ECONNRESET|ECONNREFUSED|ETIMEDOUT|EPIPE|UND_ERR_[A-Z_]{1,45})$/
  const code = [e?.code, e?.cause?.code].find(v => typeof v==='string' && allowedCode.test(v))
  return {exception:names.has(e?.name) ? e.name : 'OtherError', code:code ?? null,
          detail:e?.auditCode ?? null, timedOut:signal?.reason?.name==='TimeoutError' || e?.name==='TimeoutError'}
}

// This factory takes the original, frozen prompt and URL validator. Production uses native fetch
// and the same 75 second timeout as M3r2; dependency injection is for offline acceptance.
export function bindCritic(criticSystem, criticRoute, {fetchImpl=fetch, timeout=()=>AbortSignal.timeout(75000)}={}) {
  return function createCritic(config,stateDirectory) {
    const endpoint=criticRoute(config.criticUrl)
    const actorHeader=config.criticTokenEnv ?? 'SEMSERVE_CRITIC_TOKEN'
    if(!/^[A-Z][A-Z0-9_]{0,80}$/.test(actorHeader)) throw new Error('Invalid local gateway token environment name')
    return async ({selected})=>{
      const payload={model:'deepseek-v4-pro',max_tokens:512,thinking:{type:'disabled'},stream:false,
        system:criticSystem,messages:[{role:'user',content:JSON.stringify(selected.map(i=>({id:i.id,goal:i.goal,
          acceptance:i.acceptance,writes:i.writes,dependsOn:i.dependsOn,evidence:i.evidence.map(e=>({path:e.path,sha256:e.sha256,summary:e.summary}))}))) }]}
      const body=JSON.stringify(payload)
      const meta={schema:'critic-diagnostic/1',requestSha256:digest(body),promptSha256:digest(criticSystem),
                  startedMs:Date.now(),httpStatus:null,decodedResponseSha256:null,decodedResponseBytes:null}
      let stage='persist-intent', signal, duplicate=false
      function diagnostic(status,fields={}) {
        const detail={...meta,finishedMs:Date.now(),status,stage,...fields}
        try { exclusive(join(stateDirectory,'critic-diagnostic-v1.json'),detail) } catch (e) {
          // Last-resort protected host console contains only opaque, bounded diagnostic fields.
          // Original scoring and offer behavior survive a failure of the supplementary recorder.
          process.stderr.write('SEMSERVE_CRITIC_DIAGNOSTIC '+JSON.stringify({...detail,diagnosticPersistence:errorFields(e)})+'\n')
        }
      }
      try {
        try { exclusive(join(stateDirectory,'critic-intent.json'),{actor:'critic',requestSha256:meta.requestSha256,promptSha256:meta.promptSha256,mode:'disabled'}) }
        catch (e) {
          if(e.code==='EEXIST') {duplicate=true;return {worth_parallel:false,reason:'critic-already-consumed'}}
          throw e
        }
        stage='credential'
        const key=process.env[actorHeader]
        if(!key) invalid('missing-local-credential')
        stage='transport-before-headers'
        signal=timeout()
        const response=await fetchImpl(endpoint,{method:'POST',redirect:'error',signal,
          headers:{'content-type':'application/json','anthropic-version':'2023-06-01','x-api-key':key,'x-semserve-role':'critic'},body})
        meta.httpStatus=response.status
        stage='http-status'
        if(!response.ok) invalid('http-not-successful')
        stage='transport-body'
        const bytes=new Uint8Array(await response.arrayBuffer())
        meta.decodedResponseSha256=digest(bytes)
        meta.decodedResponseBytes=bytes.byteLength
        stage='outer-json'
        const result=JSON.parse(new TextDecoder().decode(bytes))
        stage='response-envelope'
        if(!result || !Array.isArray(result.content)) invalid('content-not-array')
        // Match the R2 extraction and coercion for valid and mixed text block arrays.
        const text=result.content.filter(b=>b.type==='text').map(b=>b.text).join('').trim()
        stage='verdict-json'
        let verdict
        try { verdict=classifyVerdict(text) } catch(e) { if(e.auditCode) stage='verdict-fields'; throw e }
        stage='persist-result'
        exclusive(join(stateDirectory,'critic-result.json'),{responseId:result.id??null,usage:result.usage??null,verdict})
        stage='completed'
        diagnostic('accepted')
        return verdict
      } catch(e) {
        if(!duplicate) diagnostic('failed',errorFields(e,signal))
        throw e
      }
    }
  }
}
