// Reuse only completed verification of the current effective inputs. A new
// independent case or an output change can request a fresh verification.
export function verificationMemo(evidence) {
  const receipts = new Map()
  let tail = Promise.resolve()
  return (mode, signal, check) => {
    const work = tail.then(async () => {
      signal.throwIfAborted()
      const before = evidence()
      const key = JSON.stringify([mode, before])
      const prior = receipts.get(key)
      if(prior) return {
        ...prior, reused:true,
        next:prior.next ?? 'Use this verification receipt. Check again after changing the implementation, output or case.',
      }
      const result = await check()
      signal.throwIfAborted()
      // Transient sandbox/transport failures may be retried. The underlying
      // delivery also checks the actual artifact fingerprint before reuse.
      if (result.checkId && (result.passed || result.exitCode === 1)) {
        const {coveragePrompt, ...receipt} = result
        if(receipts.size >= 16) receipts.delete(receipts.keys().next().value)
        receipts.set(JSON.stringify([mode, evidence()]), receipt)
      }
      return result
    })
    tail = work.catch(() => {})
    return work
  }
}
