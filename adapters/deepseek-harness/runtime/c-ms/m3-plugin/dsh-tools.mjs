import {semanticBranches} from './branches.mjs'

// Bind to an existing lead and its DSH provider adapter, without opening a
// teammate session. The host owns the Offer, checkout and checker registry.
export function attachSemanticEU({parent,acceptedPlan,host,...options}) {
  const backend=semanticBranches({...options,root:parent.id,llm:parent.ctx.llm})
  let unregister
  try { unregister=registerSemanticTools({parent,backend,acceptedPlan,host}) }
  catch(e){void backend.dispose();throw e}
  return {audit:backend.audit,async dispose(){unregister();await backend.dispose()}}
}

export function registerSemanticTools({parent,backend,acceptedPlan,host}) {
  const dispose=[]
  const snapshot=()=>host.snapshot()
  function register(name,field,description,action) {
    const properties={[field]:{type:'string'}}
    if(field==='offerId')properties.revision={type:'integer',minimum:0}
    dispose.push(parent.ctx.tools.register({name,description,
      parameters:{type:'object',additionalProperties:false,properties,required:Object.keys(properties)},
      output:{schema:{type:'object',additionalProperties:true},render:(_args,v)=>[{type:'text',text:JSON.stringify(v)}]},
      async execute(args,exec) {
        if(exec.agent!==parent || parent.session.header.parentSession || !exec.token)throw Error('Lead tool authority required')
        exec.signal.throwIfAborted()
        return action(args[field],args.revision)
      }}))
  }
  try {
    register('sp_semantic_fork','offerId','Start the independent work in an accepted SP Offer revision.',(id,revision)=>{
      const plan=acceptedPlan()
      if(!plan || plan.offerId!==id || plan.revision!==revision || plan.status!=='accepted')throw Error('No matching accepted Offer')
      return backend.fork(plan,snapshot)
    })
    register('sp_semantic_join','wave','Join locally checked semantic units and return their evidence.',async wave=>{
      const result=await backend.join(wave,snapshot)
      if(result.status!=='joined')return result
      const {artifacts,...receipt}=result
      return {...receipt,files:artifacts.map(f=>f.path)}
    })
    register('sp_semantic_apply','wave','Apply joined artifacts to the parent checkout.',wave=>backend.apply(wave,host))
    register('sp_semantic_verify_root','wave','Check the integrated parent checkout and deferred obligations.',wave=>backend.verifyRoot(wave,host))
  } catch(e){for(const fn of dispose.reverse())fn();throw e}
  return ()=>{for(const fn of dispose.splice(0).reverse())fn()}
}
