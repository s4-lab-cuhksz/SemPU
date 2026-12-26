// Only the admission vote is deterministic. The root must author the execution plan.
export const fixedVote = () => ({worth_parallel:true, reason:'runtime-fixed-positive'})

const text = {type:'string', minLength:1, maxLength:8192}
export const planSchema = {type:'array',minItems:2,maxItems:2,items:{
  type:'object',additionalProperties:false,required:['itemId','task','inputs'],
  properties:{itemId:text,task:text,inputs:{type:'object'},writes:{type:'array',items:text,minItems:1}}}}

export function bindPlan(offer, args) {
  if (!offer || args.accept !== true || typeof args.reason!=='string' || !args.reason.trim())
    throw new Error('A pending compulsory Offer requires accept=true, a reason and your own parallel plan.')
  if (!Array.isArray(args.plan) || args.plan.length<2 || args.plan.length!==offer.items.length)
    throw new Error('Supply one independent plan entry per offered item.')
  const tasks = new Map()
  for (const entry of args.plan) {
    const item=offer.items.find(i=>i.id===entry?.itemId)
    if (!item || tasks.has(item.id) || typeof entry.task!=='string' || !entry.task.trim() ||
        entry.task.length>8192 || !entry.inputs || typeof entry.inputs!=='object' ||
        Array.isArray(entry.inputs) || !Array.isArray(entry.writes) ||
        JSON.stringify([...entry.writes].sort())!==JSON.stringify([...item.writes].sort()))
      throw new Error('Each entry needs a unique offered item, task, object inputs and its exact owned paths.')
    tasks.set(item.id,entry)
  }
  return tasks
}
