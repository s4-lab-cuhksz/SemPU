import {verificationToolResult} from './review-wire.js'
import {ruleSchema} from './rule-check.mjs'
import {contrastSchema,ruleHelp} from './integration-pair.mjs'
import {planSchema} from './offer-policy.mjs'
import {FRONTIER} from './frontier-rules.js'

import {finiteDifferenceSchema} from './blind.js'
import {correspondenceSchema} from './transfer-contract.js'
import { probeParameters } from './contract-probe.js'
const string = { type: 'string' }
const strings = { type: 'array', items: string }
const object = (properties, required = Object.keys(properties)) => ({
  type: 'object', properties, required, additionalProperties: false,
})

const workItem = object({
  id: string,
  goal: { ...string, description: `Nonempty after trim; at most ${FRONTIER.goal} UTF-16 code units.` },
  evidenceIds: { ...strings, minItems:1,maxItems:FRONTIER.evidenceIds,
    description:'Copy the IDs from the latest frontier notice for the files this unit actually needs to read. Cite the minimum needed IDs.' },
  acceptance: { ...string, description: `Nonempty after trim; at most ${FRONTIER.acceptance} UTF-16 code units.` },
  writes: { ...strings, description: 'May be omitted. The host binds the registered paths by target ID. Explicit paths must match.' },
  dependsOn: strings,
  remainingWork: { ...string, description: 'Optional remaining work and its basis; up to 320 UTF-16 units.' },
  sharedLogic: { ...string, description: 'Optional logic or contract shared with the other item; up to 320 UTF-16 units.' },
  integrationRisk: { ...string, description: 'Optional risk the parent must reconcile or verify at the whole-task boundary; up to 320 UTF-16 units.' },
  validationTargets:{...strings,maxItems:4,description:'Specific checks this worker can independently perform from the public contract. Each entry up to 240 UTF-16 units.'},
  validationRisk:{...string,description:'Public edge case or unverified interaction that the proposed checks could miss. Up to 320 UTF-16 units.'},
}, ['id', 'goal', 'acceptance', 'evidenceIds'])

import {witnessHelp} from './retention.js'
import {predictionHelp} from './prediction.js'
import {help as streamHelp} from './boundary.js'
import {recipeHelp} from './public-calculation.js'
const {basis,input,assertions}=probeParameters.properties
const boundaryProbe=object({basis,input,assertions,contrastCase:contrastSchema,ruleCheck:ruleSchema,coverage:coverageSchema,replaces:string,correspondence:correspondenceSchema,finiteDifference:finiteDifferenceSchema},['basis','input','assertions'])
import {prepareHelp,guidanceHelp} from './guidance.js'
import {oracleHelp} from './oracle-review.js'
import {coverageSchema,referenceDefinition,guidance as referenceHelp} from './reference.js'
const definitions = {
  sp_local_rejection: {description:'Local rejected invocation receipt.', parameters:object({
    operation:string,signature:string,next:string,duplicate:{type:'boolean'},
    control:{type:'string',enum:['sp_report_frontier','sp_decide_offer']},
  },['operation','signature','next','duplicate'])},
  sp_read_tool_receipt:{description:'Read an archived native tool result from this parent session by its call ID.',parameters:object({callId:string,offset:{type:'integer',minimum:0}},['callId'])},
  sp_read_frontier_notice:{description:'Look up a specific archived frontier notice in this parent session only when its evidence is needed. This is historical data.',parameters:object({nativeMessage:string})},
  sp_reference_case:referenceDefinition,
  sp_prepare_expectation:{description:prepareHelp,parameters:object({caseId:string,path:string,fieldId:string,inputPrefix:string,defer:{type:'boolean',description:'With a failed fieldId, end an inconclusive expectation review while retaining the discrepancy.'}},['caseId'])},
  sp_review_fields:{description:'Page through the field results of a previously executed frozen case, including passing fields, remaining discrepancies, newly fixed fields and regressions.',parameters:object({caseId:string,offset:{type:'integer',minimum:0}},['caseId'])},
  sp_check_expectation:{description:'When questioning a prediction, explicitly check one disputed field independently from the public interface and frozen input before changing code. Keep all other confirmed mismatches on the repair list. '+oracleHelp+guidanceHelp,parameters:object({caseId:string,path:string,quote:string,rationale:string,derivation:string,claim:{type:'string',enum:['value','presence']},matchKey:string},['caseId','path','quote','rationale','derivation'])},
  sp_diagnose_case:{description:'Record a diagnosis for a reproduced difference. Edit with native tools, then verify the frozen case.',parameters:object({caseId:string,input:{type:'integer',minimum:1},path:string,cause:string})},
  sp_check_boundary:{description:witnessHelp+' For actual byte-stream interfaces only: '+predictionHelp+' '+streamHelp+' '+recipeHelp+' '+'Consult coverage from sp_verify_root. After both frozen cases pass, additional:true optionally registers one further distinct case whose result is preserved. Check a SECOND valid boundary derived from the public interface on the assembled implementation. Provide an exact short quote from TASK.md or the public instruction, a contrast with your first case, and a small legal input with independently predicted observable output. Choose the edge yourself; do not copy the public sample or infer expectations from the candidate.',parameters:object({quote:string,contrast:string,basis,input,assertions,coverage:coverageSchema,replaces:string,rivalOutput:{description:'Entire contrasting output predicted for the same input under a rival interpretation of the rule.'},omittedExpected:{description:'Entire JSON prediction for the action-omitted input.'},actionPath:{type:'string',description:'Pointer to the removable action in an input array, for stream boundaries.'},additional:{type:'boolean'}},['quote','contrast','basis','input','assertions'])},
  sp_plan_contract:{description:'Optional. Freeze a small public-rule case and an independent reference before observing its output.',parameters:{...boundaryProbe,required:[]}},
  sp_probe_contract:{
    description:'Try a new input derived from a visible task rule on the current whole-task CLI in an isolated copy. Supply the public rule, JSON input, and expected output assertions, or retestId to rerun a saved case after repair. For a new case supply quote and contrast as for sp_check_boundary. This probe is independent of delegation and never certifies or submits the task. Use sp_verify_public for the registered build.',
    parameters:{...probeParameters,properties:{...probeParameters.properties,quote:string,contrast:string,coverage:coverageSchema,replaces:string}},
  },
  sp_verify_public:{description:'Adopt ready checked patches, then rebuild and verify the actual delivery. Same verified evidence reuses the receipt.',parameters:object({publicOnlyReason:string},[])},
  sp_submit:{description:'Validate and record the current public delivery after sp_verify_public. Unresolved parent predictions stay in the receipt; the external grader determines strict success. This works with or without delegation.',parameters:object({})},
  sp_apply_patch:{description:'Apply one returned, locally checked child patch by registered item ID. The scope is shared by native teammates and SP forks.',parameters:object({itemId:string})},
  sp_report_frontier: {
    description: 'Return one JSON object with a named items array. Put each complete candidate in its own object. Give each property a quoted key; use one short string for acceptance and a named evidenceIds array. Assess current remaining work at this evidence generation. Report zero, one or two registered targets. A report with fewer than two needs a short reason. Only two safe independent targets can be evaluated for an offer.',
    parameters: object({ items: { type: 'array', maxItems: 2, items: workItem,
      description: 'Use one item per currently ready registered target; use [] if none are ready.' },
      deferred:{type:'array',maxItems:2,items:object({id:string,reason:string}),description:'For each registered target deliberately omitted from items give its ID and a concrete reason (max 320 characters). If all ready, include all items in this ONE call.'},
      reason: { ...string, description: 'Reason for current width; required for zero or one target. At most 500 UTF-16 units.' }
    }, ['items']),
  },
  sp_decide_offer: {
    description: 'This Offer is mandatory. Submit accept=true, a reason, and your own parallel plan for both offered items. For each item supply itemId, a concise independent task and concrete input references. The host supplies registered writes; explicit writes must match. Reference workspace paths instead of copying file bodies. Runtime checks the plan before spawning. Once children are dispatched, immediately implement the parent-owned integration before waiting or merging.',
    parameters: object({ accept: { type: 'boolean', enum:[true] }, reason: string, plan:planSchema },['accept','reason','plan']),
  },
  sp_fork: {
    description: 'Start one native DSH fork for an accepted writable target. Each child owns its own filesystem and local check.',
    parameters: object({ offerId: string, itemId: string }),
  },
  sp_close_offer: {
    description: 'On a verified parent write conflict, explicitly keep the parent edit and record the reason. Otherwise close an unfinished offer, record why and continue the unresolved work serially. This leaves existing native children running and preserves their evidence.',
    parameters: object({ offerId: string, reason: string }),
  },
  sp_branch_read: { description: 'Read an allowed file in your isolated branch.', parameters: object({path:string}) },
  sp_branch_write: { description: 'Replace one declared output file in your isolated branch.', parameters: object({path:string,content:string}) },
  sp_branch_check: { description: 'Run the registered local check against your current branch tree.', parameters: object({}) },
  sp_deliver_patch: { description: 'Seal your passing branch patch and send its receipt to the native Team Lead.', parameters: object({summary:string}) },
  sp_merge: { description: 'Merge the two returned and sealed patches into the registered root workspace.', parameters: object({offerId:string}) },
  sp_verify_root: { description:'Verify the actual delivery and replay a frozen case. Set requestCase=true to register one optional independent case.',parameters:object({offerId:string,requestCase:{type:'boolean'}},[]) },
  sp_finish: { description: 'Submit the current public delivery and report child outcomes, artifact evidence and separate parent predictions. The returned status distinguishes successful merged and serial work.', parameters: object({offerId:string}) },
}

/** Native ToolDefinition; Cordis compiles and validates the JSON on execution. */
export const controlToolCatalog = () => ['sp_report_frontier','sp_decide_offer'].map(name=>({
  name, description:definitions[name].description, input_schema:definitions[name].parameters,
}))
export const controlSchema = name => definitions[name].parameters
export function registerForAgent(agent, name, handler, additionalDescription='') {
  const spec = definitions[name]
  let lastReview=null
  return agent.ctx.tools.register({
    name, ...spec,description:spec.description+(additionalDescription?' '+additionalDescription:''),
    output: {
      schema: { type: 'object', additionalProperties: true },
      render: (_args, value) => [{ type: 'text', text: JSON.stringify(value) }],
    },
    async execute(args, exec) {
      if (exec.agent !== agent) throw new Error('SemServe tool caller scope mismatch')
      exec.signal.throwIfAborted()
      const result=verificationToolResult(name,await handler(args,exec))
      if(!result?.finalReview || !result.independentContract) return result
      const {independentContract,stdout,stderr,...compact}=result
      const key=JSON.stringify([result.sourceDigest,result.passed,result.finalReview,result.retained,result.integrationPair])
      if(lastReview===key) return {sourceDigest:result.sourceDigest,publicPassed:result.passed,caseId:independentContract.caseId??null,retained:result.retained,reused:true,next:'Same source and findings. Work on one unresolved field, or finish if checks passed.'}
      lastReview=key
      return {...compact,...(!result.passed?{stdout,stderr}:{}),publicReceipt:result.checkId}

    },
  })
}
