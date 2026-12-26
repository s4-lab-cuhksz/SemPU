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

/** Adapt committed DSH read events without interpreting shell, model prose or hidden files. */
export function observeNativeRead(state, event, workspace) {
  if (event.type === 'tool/call' && event.data.name === 'read') {
    state.calls.set(event.seq, { callId: event.data.callId, turn: event.data.turn, step: event.data.step })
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
      message.isError || typeof meta?.path !== 'string' || !isAbsolute(meta.path) ||
      !Array.isArray(meta.lines) || !Array.isArray(message.content)) return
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
