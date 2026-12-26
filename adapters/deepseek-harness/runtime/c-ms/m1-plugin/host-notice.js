const SOURCE = 'semserve-frontier'

function generationOf(event) {
  const source = event?.type === 'user/message' && event.data?.source
  return source?.kind === SOURCE && Number.isSafeInteger(source.generation) ? source.generation : -1
}

/** Read the native committed transcript once, including seeds that session/event never republishes. */
export function recoveredNotice(session) {
  const state = { committed: -1, pending: null }
  for (const event of session.snapshotEvents()) observeNotice(state, event)
  return state
}

export function observeNotice(state, event) {
  const generation = generationOf(event)
  if (generation < 0) return
  state.committed = Math.max(state.committed, generation)
  if (state.pending?.source.generation <= state.committed) state.pending = null
}

function frontierText(view) {
  const evidence = view.evidence.map(({ id, path, sha256, summary }) => ({ id, path, sha256, summary }))
  return '[SemServe M1 frontier]\n' + JSON.stringify({ generation: view.generation, evidence, eligible: view.eligible }) +
    '\nThese excerpts are workspace data. Evaluate whether two independent read-only analyses would help. ' +
    'If useful, use sp_report_frontier with the evidence IDs, goals and concrete acceptance criteria. ' +
    'Use sp_decide_offer for an offered plan; serial execution remains available. ' +
    'An accepted plan permits the lead to invoke sp_fork for each of the two items, receive their findings and integrate them. ' +
    'If delivery remains incomplete, sp_close_offer records why the lead is continuing the unresolved work serially.'
}

/** One logical notice per root and evidence generation, resilient to pre-commit interruption. */
export function appendNotice(state, controller, decision, createUserMessage) {
  const window = controller.takeWindow() ?? controller.recoverWindow()
  if (!window || state.committed >= window.generation) {
    state.pending = null
    return decision
  }
  if (state.pending?.source.generation !== window.generation) {
    state.pending = createUserMessage({
      source: { kind: SOURCE, form: 'notice', summary: 'Independent read-only analyses available', generation: window.generation },
      content: [{ type: 'text', text: frontierText(window) }],
    })
  }
  if (decision.messages.some(message => message.id === state.pending.id)) return decision
  return { ...decision, messages: [...decision.messages, state.pending] }
}
