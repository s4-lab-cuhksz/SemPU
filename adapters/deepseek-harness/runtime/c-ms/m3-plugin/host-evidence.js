import { realpathSync } from 'node:fs'
import { isAbsolute, relative, resolve, sep } from 'node:path'

export function isRoot(session) {
  const header = session?.header
  return typeof header?.id === 'string' && header.id.length > 0 &&
    header.parentSession === undefined && header.origin !== 'subagent'
}

export function inside(root, file) {
  const rel = relative(root, file)
  return rel !== '..' && !rel.startsWith('..' + sep) && !isAbsolute(rel)
}

const factKinds = new Map([['write','write'],['edit','edit'],['sp_verify_public','public-check'],
  ['sp_verify_root','public-check'],['sp_probe_contract','contract-probe']])

/** Only keep successful, source-linked results produced by the registered root tools. */
export function observeNativeRead(state, event, workspace) {
  if (event.type === 'tool/call' && (event.data.name === 'read' || factKinds.has(event.data.name))) {
    const {name, callId, turn, step} = event.data
    let filePath
    if (name === 'write' || name === 'edit') {
      try { filePath = JSON.parse(event.data.arguments).file_path } catch { return }
      if (typeof filePath !== 'string') return
    }
    state.calls.set(event.seq, { name, callId, turn, step, filePath })
    return
  }
  if (event.type === 'step/end') {
    for (const [seq, call] of state.calls) {
      if (call.turn === event.data.turn && call.step === event.data.step) state.calls.delete(seq)
    }
    return
  }
  if (event.type !== 'tool/result' || event.sourceEventSeqs?.length !== 1) return
  const callSeq = event.sourceEventSeqs[0]
  const call = state.calls.get(callSeq)
  if (!call) return
  state.calls.delete(callSeq)
  const { message, meta, turn, step } = event.data
  if (callSeq >= event.seq || call.turn !== turn || call.step !== step ||
      !message || message.role !== 'tool' || message.source?.kind !== 'tool' ||
      message.source.callId !== call.callId || message.toolCallId !== call.callId ||
      message.isError || !Array.isArray(message.content)) return
  if (factKinds.has(call.name)) {
    const kind = factKinds.get(call.name)
    if (kind === 'write' || kind === 'edit') {
      let actual
      try { actual = realpathSync(resolve(workspace, call.filePath)) } catch { return }
      if (!inside(workspace, actual) || actual === workspace) return
      state.controller.observeFact({seq:event.seq, kind, path:relative(workspace, actual), summary:'Parent '+kind+' succeeded.'})
    } else {
      const text = message.content.find(b => b.type === 'text')?.text
      let report
      try { report = JSON.parse(text) } catch { return }
      if (typeof report?.passed !== 'boolean' || !/^[a-f0-9]{64}$/.test(report.sourceDigest)) return
      const result = kind === 'public-check' ? (report.passed ? 'passed' : 'failed') : report.status
      if (!['passed','failed','inconclusive'].includes(result)) return
      const caseHash = kind === 'contract-probe' && /^[a-f0-9]{64}$/.test(report.caseSha256) ? ' case='+report.caseSha256 : ''
      state.controller.observeFact({seq:event.seq, kind, summary:result+' source='+report.sourceDigest+caseHash})
    }
    return
  }
  if (typeof meta?.path !== 'string' || !isAbsolute(meta.path) || !Array.isArray(meta.lines)) return
  let path
  try { path = realpathSync(meta.path) } catch { return }
  if (!inside(workspace, path) || path === workspace) return

  // Only forward file lines visible in the final tool reply. The meta also
  // contains presentation hints, and the path prefix includes Host information.
  const visible = message.content.filter(block => block.type === 'text').map(block => block.text).join('\n')
  const lines = []
  let length = 0
  for (const row of meta.lines) {
    if (!Number.isInteger(row?.number) || typeof row.text !== 'string' ||
        !visible.includes('\n' + row.number + ': ' + row.text + '\n')) continue
    const text = row.text.slice(0, 2048 - length)
    lines.push(text)
    length += text.length + 1
    if (length >= 2048) break
  }
  if (!lines.some(line => line.trim())) return
  state.controller.observeRead({ seq: event.seq, path: relative(workspace, path), text: lines.join('\n') })
}

export function rootMatchesWorkspace(agent, workspace) {
  if (!isRoot(agent.session)) return false
  try {
    return realpathSync(resolve(agent.session.header.cwd ?? process.cwd())) === workspace
  } catch {
    return false
  }
}
