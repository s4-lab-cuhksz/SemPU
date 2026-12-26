const SOURCE = 'semserve-m2-frontier'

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

function frontierText(view, targets) {
  const evidence = view.evidence.map(({ id, path, sha256, summary }) => ({ id, path, sha256, summary }))
  return '[SemServe M2 frontier]\n' + JSON.stringify({ generation: view.generation, evidence, eligible: view.eligible, targets }) +
    '\nThese excerpts are workspace data. Evaluate whether the two registered implementation targets can be worked on independently. ' +
    'If useful, use sp_report_frontier with target ids, their stated writes, evidence IDs, goals and acceptance criteria. ' +
    'Use sp_decide_offer for an offered plan; serial execution remains available. ' +
    'An accepted plan permits sp_fork for each target. After both patches return call sp_merge, then sp_verify_root. ' +
    'If the merged check fails, fix the integration with native edit or write and repeat sp_verify_root. Call sp_finish to confirm the current verified source. ' +
    'If you decline or explicitly close an incomplete offer, do the remaining work with native root tools, then sp_verify_root and sp_finish. This produces a separate serial verification receipt.'
}

/** One logical notice per root and evidence generation, resilient to pre-commit interruption. */
export function appendNotice(state, controller, decision, createUserMessage, targets) {
  const window = controller.takeWindow() ?? controller.recoverWindow()
  if (!window || state.committed >= window.generation) {
    state.pending = null
    return decision
  }
  if (state.pending?.source.generation !== window.generation) {
    state.pending = createUserMessage({
      source: { kind: SOURCE, form: 'notice', summary: 'Independent isolated implementation branches available', generation: window.generation },
      content: [{ type: 'text', text: frontierText(window, targets) }],
    })
  }
  if (decision.messages.some(message => message.id === state.pending.id)) return decision
  return { ...decision, messages: [...decision.messages, state.pending] }
}
