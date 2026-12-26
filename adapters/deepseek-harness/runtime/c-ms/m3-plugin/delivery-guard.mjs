export class ImmutablePublicInput extends Error {
  constructor(path) {
    super('Immutable public input changed: ' + path)
    this.path = path
  }
}

export function immutableInputReceipt(error) {
  if (!(error instanceof ImmutablePublicInput)) throw error
  return {
    status: 'blocked-immutable-input', passed: false, difference: {path: error.path},
    publicDeliveryVerified: false, officialStrict: null,
    next: 'Restore this registered public input to its original bytes, then verify the delivery.',
  }
}

const hash = value => typeof value === 'string' && /^[0-9a-f]{64}$/.test(value)

export function sameDelivery(checked, report) {
  return Boolean(checked?.passed && report?.passed && checked.checkId &&
    checked.checkId === report.checkId && hash(report.sourceDigest) &&
    checked.sourceDigest === report.sourceDigest && hash(report.outputFingerprint) &&
    checked.outputFingerprint === report.outputFingerprint)
}

export function deliveryCoverage(report, evidence, coverage) {
  const consumer = report.consumerReview
  const cases = new Set(consumer?.inputFingerprints ?? [])
  const artifacts = new Map(report.artifacts.map(row => [row.path, row.sha256]))
  const checks = (consumer?.checks ?? []).filter(row => cases.has(row.caseId) &&
    (row.kind !== 'archive' || hash(row.artifactSha256) && artifacts.get(row.path) === row.artifactSha256))
  const failed = checks.find(row => row.status === 'failed')
  const consumerCovered = consumer?.status === 'passed' && cases.size > 0 &&
    [...cases].every(id => checks.some(row => row.caseId === id && row.status === 'passed'))
  const openCase = evidence?.regressions?.length || evidence?.confirmed?.length ||
    evidence?.status === 'inconclusive-known-repair'
  const scope = Object.hasOwn(coverage ?? {}, 'takeover') ? 'takeover' : 'independent'
  const covered = scope === 'takeover' ? coverage.takeover === 'covered' :
    consumerCovered || coverage?.independent === 'covered'
  return {
    status: openCase || failed ? 'unresolved-difference' : covered ? 'independent-covered' : 'public-only',
    scope,
    ...(failed ? {consumerIssue: {
      caseId: failed.caseId, path: failed.path ?? null,
      detail: String(failed.detail ?? failed.defect ?? '').slice(0, 240),
    }} : {}),
  }
}
