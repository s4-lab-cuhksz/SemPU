import {createRequire} from 'node:module'
import {resolve} from 'node:path'
import {pathToFileURL} from 'node:url'
import {isRoot} from './core/host-evidence.js'
import {capacityPool} from './wave.js'
import {createSession} from './session.js'
import {register} from './tools.js'
import {rootInstruction,planningInstruction} from './planning.js'

export const name='sempu-desktop'
export const inject=['agents','tools','llm','workingDirectory','systemPrompt']
const host=specifier=>import(pathToFileURL(createRequire(resolve(process.argv[1])).resolve(specifier)).href)
export async function apply(ctx,config={}){
  if(config.enabled===false)return
  const controlMode=config.controlMode??'independent'
  const requirePlan=config.requirePlan??false
  if(typeof requirePlan!=='boolean'||(requirePlan&&controlMode!=='independent'))throw Error('requirePlan needs independent discovery')
  const controlTimeoutMs=config.controlTimeoutMs??90000
  const shadowEnabled=config.shadowEnabled??true
  if(!['independent','manual'].includes(controlMode)||typeof shadowEnabled!=='boolean'||
    !Number.isInteger(controlTimeoutMs)||controlTimeoutMs<1000||controlTimeoutMs>180000)throw Error('Invalid SemPU control settings')
  const limit=config.maxConcurrentWaves??1
  const timeoutMs=config.timeoutMs??180000
  if(!Number.isInteger(limit)||limit<1||limit>8||!Number.isInteger(timeoutMs)||timeoutMs<1000||timeoutMs>900000){
    throw Error('SemPU requires maxConcurrentWaves=1..8 and timeoutMs=1000..900000')
  }
  const {isAgentLoopRequest}=await host('@deepseek-ai/dsh-llm')
  if(controlMode==='independent'&&typeof isAgentLoopRequest!=='function')throw Error('Missing DSH request identity API')
  const {createUserMessage}=await host('@deepseek-ai/dsh-llm/message')
  const {ToolExecutionPipeline}=await host('@deepseek-ai/dsh-tools/pipeline')
  if(!createUserMessage||!ToolExecutionPipeline)throw Error('Unsupported DSH message or tool API')
  const {maxParallelism=8,maxSubtasks=8,maxExpansions=2}=config
  if(![maxParallelism,maxSubtasks].every(n=>Number.isInteger(n)&&n>=2&&n<=8)||
      !Number.isSafeInteger(maxExpansions)||maxExpansions<1)throw Error('Invalid desktop width or expansion budget')
  const pool=capacityPool(limit,maxParallelism),roots=new Map()
  // Contribute to the host's existing prompt only for our own lead agent.
  // Dynamic evidence, Offers and examples never enter the stable system prefix.
  if(controlMode==='independent')ctx.systemPrompt.section({name:'sempu:root',order:700,interpolate:false,
    text:({agent})=>roots.has(agent)?(requirePlan?planningInstruction:rootInstruction):''})
  function open(agent){
    if(roots.has(agent)||!isRoot(agent.session))return
    const s=createSession(agent,{ctx,pool,timeoutMs,ToolExecutionPipeline,createUserMessage,
      controlMode,controlTimeoutMs,shadowEnabled,requirePlan,maxSubtasks,maxExpansions})
    const free=register(agent,s)
    roots.set(agent,{s,free})
  }
  function close(agent){
    const item=roots.get(agent)
    if(!item)return
    roots.delete(agent)
    item.s.dispose()
    item.free()
  }
  ctx.effect(()=>()=>{for(const a of roots.keys())close(a)})
  ctx.on('agent/created',({agent})=>open(agent))
  ctx.on('agent/disposed',({agent})=>close(agent))
  ctx.on('session/event',(session,e)=>{
    const agent=ctx.agents.get(session.id)
    if(agent?.session===session)roots.get(agent)?.s.event(e)
  })
  ctx.on('tools/post-execute',async(exec,result,next)=>{
    const decision=await next()
    if(decision.kind==='accept'&&!result.isError&&['pwsh','bash'].includes(exec.name)){
      roots.get(exec.agent)?.s.checked(exec,result.value)
    }
    return decision
  })
  ctx.on('agent/pre-step',async (context,next)=>{
    const decision=await next()
    return roots.get(context.agent)?.s.preStep(context,decision)??decision
  })
  if(controlMode==='independent')ctx.on('llm/stream',(options,next)=>{
    if(!isAgentLoopRequest(options)||!options.sessionId)return next()
    const agent=ctx.agents.get(options.sessionId)
    return roots.get(agent)?.s.intercept(options,next)??next()
  })
  ctx.on('agent/turn-stopping',async({agent,signal})=>{roots.get(agent)?.s.stop(signal)})
  for(const a of ctx.agents.list())open(a)
}
