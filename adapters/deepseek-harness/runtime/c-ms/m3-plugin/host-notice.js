const SOURCE = 'semserve-m5-frontier'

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

function frontierText(view,targets){
  const evidence=view.evidence.map(({id,path,sha256})=>({id,path,sha256}))
  const items=targets.map(({id,writes})=>({id,writes}))
  return '[SP frontier] '+JSON.stringify({generation:view.generation,evidence,targets:items})+
    '\nReport every target once: add ready units to items and the others to deferred. For each item, copy the evidenceIds of only the reads it needs from this notice. The host binds paths and writes. Report any dependencies. After an accepted Offer continue parent work with the native tools.'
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
      source: { kind: SOURCE, form: 'notice', summary: 'Assess current work at this evidence window', generation: window.generation },
      content: [{ type: 'text', text: frontierText(window, targets) }],
    })
  }
  if (decision.messages.some(message => message.id === state.pending.id)) return decision
  return { ...decision, messages: [...decision.messages, state.pending] }
}
