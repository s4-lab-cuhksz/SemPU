import { isAbsolute, parse, resolve } from 'node:path'
import { observeRootEvent, persistRecord } from './journal.js'

/** Cordis Host entry. Native DSH owns the request loop, tools and session surface. */
export function apply(ctx, config = {}) {
  const mode = config.mode === undefined ? 'off' : config.mode
  if (mode === 'off') return
  if (mode !== 'shadow') throw new Error('SemServe M0 supports only off and shadow')

  const directory = config.journalDirectory
  if (typeof directory !== 'string' || !isAbsolute(directory) || resolve(directory) === parse(directory).root) {
    throw new Error('SemServe shadow requires a private absolute journalDirectory')
  }
  let errorReported = false
  ctx.on('session/event', (session, event) => {
    try {
      const record = observeRootEvent(session, event)
      if (record) persistRecord(directory, record)
    } catch {
      // DSH already committed the event. Keep the native run moving and fail the
      // offline evidence gate on this fixed marker or on a journal/log mismatch.
      if (!errorReported) {
        console.error('SEMSERVE_SHADOW_EVIDENCE_ERROR')
        errorReported = true
      }
    }
  })
}
