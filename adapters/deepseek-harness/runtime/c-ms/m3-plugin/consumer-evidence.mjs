// The official verifier owns strict success. These receipts describe observed public checks only.
export function consumerEvidence(probe, previouslyOpen = []) {
  const status = probe?.status ?? probe?.kind ?? 'not-run'
  const checks = probe?.checks ?? []
  const unresolved = new Map([...previouslyOpen,...(probe?.lastKnownFailures ?? [])]
    .filter(row => row.status === 'failed').map(row => [row.caseId, {...row, current: false}]))
  for (const row of checks) {
    if (row.status === 'passed') unresolved.delete(row.caseId)
    else if (row.status === 'failed') unresolved.set(row.caseId, {...row, current: true})
  }
  const observed = new Set(checks.filter(row => ['passed','failed'].includes(row.status)).map(row => row.caseId))
  const known = new Set([...(probe?.inputFingerprints ?? []), ...checks.map(row => row.caseId), ...unresolved.keys()])
  const unverified = [...known].filter(id => !observed.has(id))
  return {status, reason:probe?.reason ?? null, stage:probe?.stage ?? null, detail:probe?.detail ?? null,
    repairReplayRemaining:probe?.repairReplayRemaining ?? null,
    versionFingerprint:probe?.versionFingerprint ?? null, checks, unresolved:[...unresolved.values()],
    unverifiedCaseIds:unverified, repairedCaseIds:probe?.repairedCases ?? []}
}

export function handoffEvidence(receipt, probe) {
  const rows = probe?.checks ?? []
  const files = (receipt?.files ?? []).map(file => {
    const path = typeof file === 'string' ? file : file.path
    const expectedHash = typeof file === 'string' ? null : file.hash ?? file.sha256
    const checkedHash = probe?.sourceHashes?.[path]
    const local = rows.filter(row => row.source === path)
    const failed = local.filter(row => row.status === 'failed').map(row => row.caseId)
    const passed = local.filter(row => row.status === 'passed').map(row => row.caseId)
    const unverified = local.filter(row => !['passed','failed'].includes(row.status)).map(row => row.caseId)
    let status = 'unverified'
    if (checkedHash && expectedHash && checkedHash !== expectedHash) status = 'different-file-version'
    else if (checkedHash && expectedHash && local.length) {
      if (failed.length) status = 'failed'
      else if (!unverified.length) status = 'passed'
    }
    return {path, status, passed, failed, unverified}
  })
  return {files:files.map(f => f.path), independentlyChecked:files.filter(f => f.status === 'passed').map(f => f.path),
    fileEvidence:files}
}

export function repairReminder(directoryState, review, writeState) {
  const failed = review.unresolved.filter(row => row.current)
    .map(row => JSON.stringify([row.caseId,row.path,row.expected,row.actual])).sort()
  if (!failed.length) return false
  // A cosmetic edit or switch between the two close aliases cannot renew the reminder.
  const identity = JSON.stringify(failed)
  const reminders = directoryState.reminders ?? []
  if (reminders.includes(identity)) return false
  writeState({...directoryState, reminders:[...reminders, identity]})
  return true
}

