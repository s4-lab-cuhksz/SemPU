import {existsSync, readFileSync, renameSync, writeFileSync} from 'node:fs'
import {join} from 'node:path'

export function controlRecovery(directory) {
  const path = join(directory, 'control-protocol-v1.json')
  const rounds = new Map(existsSync(path) ? JSON.parse(readFileSync(path, 'utf8')) : [])
  const identity = (name, ids) => JSON.stringify([name, ids])

  return {
    bypassed(name, ids) {
      return (rounds.get(identity(name, ids))?.length ?? 0) >= 2
    },
    failed(name, ids, callId) {
      const key = identity(name, ids)
      const calls = rounds.get(key) ?? []
      if (!calls.includes(callId) && calls.length < 2) {
        rounds.set(key, [...calls, callId])
        writeFileSync(path + '.tmp', JSON.stringify([...rounds]), {mode:0o600})
        renameSync(path + '.tmp', path)
      }
      const exhausted = this.bypassed(name, ids)
      return {
        control: name,
        disposition: exhausted ? 'continue-native' : 'retry-control-once',
        next: exhausted
          ? 'This control round is closed. Continue the task using the ordinary tools.'
          : 'If the same control round is still offered, call its single tool with complete JSON. Otherwise continue with ordinary tools.',
      }
    },
  }
}
