// Reuse the host-admitted prediction. An executable rule is stronger evidence;
// failure to register that rule does not invalidate the already frozen prediction.
export async function registerReview(args,admitPrimary,readFrozen,comparison,signal){
  const {contrastCase,ruleCheck,...primary}=args
  const existing=readFrozen()
  const result=!Object.keys(primary).length && existing
    ? {status:'planned',caseSha256:existing.caseSha256}
    : await admitPrimary(primary)
  if(result.status!=='planned')return {...result,fieldReviewRegistered:false}
  const frozen=readFrozen()
  if(!frozen || frozen.caseSha256!==result.caseSha256)
    return {...result,status:'field-case-unverified',fieldReviewRegistered:false}
  const base=comparison.prepare(frozen.spec,undefined,undefined)
  const basic={...base,changePath:null,cases:[base.cases[0]]}
  let advisory
  if(contrastCase || ruleCheck){
    try{
      const plan=comparison.prepare(frozen.spec,contrastCase,ruleCheck)
      const saved=plan.rule ? await comparison.freezeChecked(plan,signal) : comparison.freeze(plan)
      if(saved)return {...result,status:'field-case-frozen',fieldReviewRegistered:true,
        independentRuleFrozen:Boolean(plan.rule),cases:plan.cases.length}
      advisory='This prediction is already frozen or the candidate was already observed.'
    }catch(error){signal?.throwIfAborted();advisory=error.message}
  }
  const saved=comparison.freeze(basic)
  return {...result,status:saved?'primary-fields-frozen':'field-case-not-admitted',fieldReviewRegistered:saved,
    independentRuleFrozen:false,cases:saved?1:0,...(advisory?{ruleDiagnostic:advisory}:{}),
    next:saved?'Verify the frozen fields on the delivery. Add a contrast or an independent calculation before observing output only if it can distinguish competing explanations.':
      'Use the existing frozen case and its receipt. Do not replace a prediction after observing output.'}
}

export async function verifyAfterImport(imported,exec,{controller,merge,integrationPair,beforePublic,parentVerify}){
  const offer=controller.offer()
  if(!integrationPair.registered()||!offer?.items.every(i=>merge.importedItems().includes(i.id)))return imported
  beforePublic('verify')
  const checked=await parentVerify.public({},exec)
  return {imported,publicPassed:checked.passed,publicReceipt:checked.checkId,sourceDigest:checked.sourceDigest,
    consumerReview:checked.consumerReview,integrationPair:checked.integrationPair,next:checked.reviewOpportunity}
}

