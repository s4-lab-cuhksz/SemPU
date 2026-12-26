// Both public tool names return the identical consumer receipt and adoption evidence.
import {linkedPatch} from './control-contract.mjs'
import {handoffEvidence} from './consumer-evidence.mjs'
export function parentVerification({delivery,integrationPair,controller,merge,book,branches,review,visible,config,referenceHelp}){
  let lastVerificationKey=null
  async function check(exec){
    const joined=branches()
    const route={offer:controller.offer()?.status??'none',adopted:merge.importedItems(),
      children:book.all().map(c=>({id:c.item.id,origin:c.origin})),branches:joined}
    const key=JSON.stringify([route,integrationPair?.registered?.()??false])
    const prior=lastVerificationKey===key ? delivery.checkedPublic() : null
    const result=prior?.passed ? prior : await delivery.verify(exec.signal,route)
    lastVerificationKey=result.passed ? key : null
    const probe=result.consumerReview
    const handoff=joined.filter(branch=>branch.adopted).map(branch=>({
      item:branch.item, ...handoffEvidence(linkedPatch(merge,book,branch.item),probe)
    }))
    let next
    if(probe?.failed)next='Use the reported path, frozen input, expected and actual to locate the discrepancy. Correct the implicated implementation and run this verification again on the same case.'
    else if(probe?.status==='inconclusive')next='The consumer probe did not establish a result. Inspect its stage and detail; preserve this uncertainty.'
    else if(probe?.status==='not-run')next='The consumer check did not run. Resolve the public build or its prerequisites first.'
    else if(probe?.status==='probe-budget-exhausted')next=probe.repairReplayRemaining
      ? 'No result on this context change. A replay is reserved for a change to the implicated implementation; use the same frozen case.'
      : 'No consumer result on these bytes. Report unverified cases and any last known discrepancy.'
    else if(probe?.kind==='uncovered')next='If no equivalent assertion exists, derive one distinguishing case from the public rules and check the complete returned state.'
    const comparison=await integrationPair?.execute(result,exec.signal)
    if(comparison?.next)next=comparison.next
    return {...result,...(comparison?{integrationPair:comparison}:{}),handoff,branches:joined,...(next?{reviewOpportunity:next}:{})}
  }
  return {
    async root(_,exec){
      const result=await check(exec)
      delivery.retain(result,review.proof())
      const partial=config.legacyPrerequisites.length && !merge.importedItems().length && !result.passed &&
        result.artifacts?.some(a=>config.legacyPrerequisites.includes(a.path))
      const finalReview=partial?{primary:{status:'waiting-for-registered-prerequisites'}}:await review.verify(exec.signal)
      return {...result,retained:delivery.retain(result,review.proof()),finalReview,visibleSelfCheck:visible.assess(result.sourceDigest,result.passed)}
    },
    async public(_,exec){
      const result=await check(exec)
      if(result.passed)delivery.retain(result,review.proof())
      return {...result,referenceGuidance:referenceHelp,officialStrict:null}
    }
  }
}

export function consumerProof(proof,review){
  const green=(review?.checks??[]).filter(r=>r.status==='passed').map(r=>'consumer/'+r.caseId)
  const repaired=(review?.repairedCases??[]).map(id=>'consumer/'+id)
  return {green:[...new Set([...proof.green,...green])].sort(),discriminating:[...new Set([...proof.discriminating,...repaired])].sort()}
}
