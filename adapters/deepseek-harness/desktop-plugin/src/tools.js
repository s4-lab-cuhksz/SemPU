import {planSchema} from './core/offer-policy.mjs'
const text={type:'string',minLength:1}
const list={type:'array',items:text}
const obj=(properties,required=Object.keys(properties))=>({type:'object',properties,required,additionalProperties:false})
const item=obj({id:text,goal:text,acceptance:text,evidenceIds:list,writes:list,dependsOn:list,
  remainingWork:text,integrationRisk:text},['id','goal','acceptance','evidenceIds','writes'])
// The manual tool continues to take receipt IDs. Only isolated discovery
// may name visible paths, resolved by the host before controller admission.
export const reportSchema=obj({items:{type:'array',maxItems:2,items:item},reason:text},['items'])
const discovered=obj({...item.properties,evidencePaths:list,
  difficulty:{type:'string',enum:['low','medium','high']},length:{type:'string',enum:['short','medium','long']},
  sharedLogic:text},['id','goal','acceptance','writes'])
export const discoverySchema=obj({items:{type:'array',maxItems:8,items:discovered},reason:text},['items'])
const wave=obj({wave:text})
const tools={
 sp_status:['SemPU parallel execution. Read a small project specification with native read before delegating independent items. Inspect session status, evidence IDs and next action here.',obj({})],
 sp_report_frontier:['After reading requirements, report two independent implementation items, or [] for serial work. Each needs a different id, a goal, an acceptance criterion, referenced evidenceIds and exactly one workspace-relative output in writes. Both must be ready. Do not call alongside another tool.',reportSchema],
 sp_decide_offer:['Only for a pending Offer. Decide the value of this partial wave now. Copy offerId. Explain the benefit vs coordination in reason. Accept with one entry per offered item (itemId, component task, inputs object) or decline with accept=false and omit plan. Acceptance starts isolated requests. Join before publication.',obj({offerId:text,accept:{type:'boolean'},reason:{...text,maxLength:500},plan:planSchema},['offerId','accept','reason'])],
 sp_join:['Wait for all SemPU items and inspect their checked output. Use sp_apply_patch per approved path, then run integration tests using the normal host tools.',wave],
 sp_apply_patch:['Publish one previously joined artifact through the native write tool, with normal permissions. Copy wave and path from sp_join. Verify the integration after all writes.',obj({wave:text,path:text})],
 sp_verify_root:['Recheck published files and return the last native test command receipt. A byte match does not prove task correctness.',wave],
 sp_verify_public:['Check all delivered artifacts against the last completed native pwsh or bash test run after publication. Run the public test with the host first.',wave],
 sp_cancel:['Stop the current SemPU wave or decline an outstanding Offer. Does not revert published files.',obj({})],
 sp_read_tool_receipt:['Retrieve part of a local read/search receipt from this session.',obj({callId:text,offset:{type:'integer',minimum:0}},['callId'])]
}
export function register(agent,s){
  const disposers=[]
  try{
    const catalog=s.requirePlan?{...tools,
      sp_decide_offer:['For a live Offer, submit exactly one plan per offered ID now. Each task must fit 512 characters and cover its assigned files. Use inputs {}. Then call sp_join.',obj({offerId:text,plan:planSchema})],
      sp_cancel:['Stop a running SemPU wave. Does not revert published files.',obj({})]
    }:{...tools}
    if(s.independent){
      delete catalog.sp_apply_patch
      catalog.sp_join=['Only for the running wave. Join once and publish each checked file through native write permissions. Run integration checks after delivery.',wave]
    }
    for(const [name,[description,parameters]] of Object.entries(catalog)){
      if(s.independent&&name==='sp_report_frontier')continue
      disposers.push(agent.ctx.tools.register({name,description,parameters,
        output:{schema:{type:'object',additionalProperties:true},render:(_,v)=>[{type:'text',text:JSON.stringify(v)}]},
        async execute(args,exec){
          if(exec.agent!==agent||exec.parent)throw Error('SemPU requires a direct call in its owning root session')
          exec.signal.throwIfAborted()
          // DSH tool results must be lossless JSON, including optional status fields.
          return JSON.parse(JSON.stringify(await s.call(name,args,exec)))
        },
      },{when:()=>s.independent||s.visible(name)}))
    }
    disposers.push(agent.ctx.tools.guard(exec=>{
      if(exec.agent!==agent)return
      if(s.requirePlan&&s.offered()&&exec.name!=='sp_decide_offer')return 'Submit the pending plan first.'
      if(s.offered()&&!['sp_status','sp_decide_offer','sp_cancel'].includes(exec.name)){
        return 'Resolve the SemPU Offer before proceeding with business work.'
      }
      if(s.active()&&['subagent','subagent_fork','spawn_teammate','workflow'].includes(exec.name)){
        return 'Resolve the current SemPU Offer or wave before delegating again.'
      }
      if(s.active()&&['edit','write'].includes(exec.name)&&!s.ownWrite(exec)&&s.conflict(exec.arguments?.file_path)){
        return 'SemPU owns this output until Join and publication. Cancel the wave to edit it directly.'
      }
      if(s.independent&&['edit','write'].includes(exec.name)&&!s.ownWrite(exec))
        return s.repairGuard(exec)
    }))
    return ()=>disposers.reverse().forEach(fn=>fn())
  }catch(e){disposers.reverse().forEach(fn=>fn());throw e}
}
