import {createHash,randomUUID} from 'node:crypto'
import {isDeepStrictEqual} from 'node:util'

const hash=x=>createHash('sha256').update(JSON.stringify(x)).digest('hex')
const object=x=>x!==null && typeof x==='object' && !Array.isArray(x)
const sole=xs=>xs.length===1?xs[0]:null
export function profile(text,examples,exampleOutput){
  const prompt=text.match(/\bPS1='([a-zA-Z0-9 _:>.-]{2,36})'/)?.[1]
  if(!prompt || !/\/bin\/bash\b/.test(text) || !/\bPTY\b/i.test(text) || !/TERM=dumb/.test(text) ||
     !/LC_ALL=C/.test(text) || !/CRLF/.test(text) || !/Enter.{0,16}\bCR\b/i.test(text) ||
     !/C-d.{0,16}0x04/i.test(text) || !object(exampleOutput)) return null
  const example=examples[0]
  if(!object(example)) return null
  const group=sole(Object.keys(example).filter(k=>Array.isArray(example[k])&&example[k].length&&example[k].every(object)))
  if(!group) return null
  const row=example[group][0]
  const keys=sole(Object.keys(row).filter(k=>Array.isArray(row[k])&&row[k].every(v=>typeof v==='string')))
  const until=sole(Object.keys(row).filter(k=>row[k]===prompt || row[k]===null))
  const output=sole(Object.keys(exampleOutput).filter(k=>Array.isArray(exampleOutput[k]) &&
    exampleOutput[k].length===example[group].length+1 && exampleOutput[k][0]===prompt))
  if(!keys||!until||!output||![group,keys,until,output].every(k=>/^[a-zA-Z_]\w*$/.test(k)&&text.includes(k))) return null
  return {prompt,group,keys,until,output}
}

export function operation(p,input){
  if(!p || !object(input) || !Array.isArray(input[p.group])) return null
  if(!Object.entries(input).every(([k,v])=>k===p.group || (k==='startup' && v==='') ||
      (k==='timeout_seconds' && typeof v==='number' && v>=1.5 && v<=30))) return null
  if(!input[p.group].every(f=>object(f)&&Object.keys(f).length===2&&Array.isArray(f[p.keys])&&Object.hasOwn(f,p.until))) return null
  return {prompt:p.prompt,frames:input[p.group].map(f=>({keys:f[p.keys],until:f[p.until]}))}
}

// A string computed from an input label cannot certify the value emitted by a process.
// The reference worker never receives candidate files, outputs or the proposed new value.
export async function independent({p,c,old,args,field,probe,persist,signal,sourceDigest}){
  const request=operation(p,c.spec.input)
  const segments=args.path.split('/')
  if(!request || segments.length!==3 || segments[1]!==p.output || !/^(0|[1-9]\d*)$/.test(segments[2]) ||
      Number(segments[2])>request.frames.length || typeof field.expected!=='string'){
    return {status:'inconclusive',reason:'This emitted field needs an independent public output witness.'}
  }
  const key=hash([c.spec.input,request])
  if(c.outputWitness?.key!==key){
    const measured=await probe.observeOutput(request,signal)
    if(sourceDigest()!==old.sourceDigest) throw Error('Source changed during independent observation')
    c.outputWitness={key,...measured}
    persist({event:'independent-output-observed',inputSha256:hash(c.spec.input),path:args.path,
      status:measured.status,repetitions:measured.repetitions??0,candidateAccess:false})
  }
  const w=c.outputWitness
  if(w.status!=='observed' || w.repetitions!==2 || !Array.isArray(w.chunks)) return {status:'inconclusive',reason:w.reason}
  const value=w.chunks[Number(segments[2])]
  if(typeof value!=='string') return {status:'inconclusive',reason:'Output field absent'}
  return {status:isDeepStrictEqual(value,field.expected)?'supports-frozen':'disputes-frozen',result:value,
    source:'observed-public-output',evidenceId:key,candidateAccess:false}
}

export function markerPlan(p){
  if(!p) return null
  const marker=p.prompt, n=Math.floor(marker.length/2), tail='tail'+randomUUID().replaceAll('-','').slice(0,10)
  const command="printf '%s%s%s\\n' '"+marker.slice(0,n)+"' '"+marker.slice(n)+"' '"+tail+"'"
  if(command.includes(marker)) return null
  const input={[p.group]:[{[p.keys]:[command,'Enter'],[p.until]:marker}]}
  return {marker,tail,output:p.output,index:1,input,
    spec:{basis:'A single public producer write places a unique suffix immediately behind the delimiter. Preserve that suffix in the same output frame.',
      input,assertions:[{path:'/retainedTail',expected:true}]}}
}

export function measure(plan,reply,reference){
  const token=plan.marker+plan.tail
  const text=reply.actual?.[plan.output]?.[plan.index]
  const ref=reference.chunks?.[plan.index]
  const queued=reply.readEvidence?.queuedAtMarker??[]
  // The later delimiter observation is from the commanded response, after the initial prompt.
  const demonstrated=reference.status==='observed'&&reference.repetitions===2&&ref?.includes(token)&&
    queued.slice(1).some(n=>n>=Buffer.byteLength(plan.tail))&&reply.exitCode===0&&typeof text==='string'
  return {demonstrated:!!demonstrated,retained:typeof text==='string'&&text.includes(token),readEvidence:reply.readEvidence??null,
    expectedSuffix:plan.tail,marker:plan.marker,referenceChunk:ref??null,observedChunk:text??null}
}
