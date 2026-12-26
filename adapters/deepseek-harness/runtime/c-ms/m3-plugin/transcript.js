import {randomBytes,randomInt} from 'node:crypto'

// Bind only semantics actually stated by the interface, including a named EOF flag.
export function streamProfile(p,text,sample){
  if(!p||!sample||!/(?:CRLF.{0,12}(?:to|为|→)\s*LF)/i.test(text)||
    !/(?:discard|remove|drop|删除)\s*(?:a |any )?(?:lone|isolated|standalone|孤立)\s*CR/i.test(text)) return null
  const flags=Object.keys(sample).filter(k=>typeof sample[k]==='boolean' && /^[A-Za-z_]\w*$/.test(k) &&
    text.split(/[。；;.\n]/).some(line=>line.includes(k)&&/\bEOF\b/i.test(line)))
  return flags.length===1?{...p,flag:flags[0]}:null
}

export function planFrames(p){
  const tags=Array.from({length:8},()=>randomBytes(5).toString('hex'))
  const frame=(keys,until)=>({[p.keys]:keys,[p.until]:until})
  const line=(separator,a,b)=>`printf '%s${separator}%s\\n' '${a}' '${b}'`
  const input={[p.group]:[
    frame([line('\\r',tags[0],tags[1]),'Enter'],p.prompt),
    frame([line('\\n',tags[2],tags[3]),'Enter'],p.prompt),
    frame(['true','Enter',"sleep 0.025; "+line('',tags[6],tags[7]),'Enter'],p.prompt),
    frame([line('',tags[4],tags[5]),'Enter',`exit ${randomInt(10,97)}`,'Enter'],null)]}
  return {input,tags}
}

export function freezeFrames(p,plan,ref){
  const raw=ref.rawHex?.map(hex=>Buffer.from(hex,'hex').toString('ascii')),t=plan.tags
  if(ref.status!=='observed'||ref.repetitions!==2||ref.closed!==true||raw?.length!==5||
    !raw[1].includes(t[0]+'\r'+t[1])||!raw[2].includes(t[2]+'\r\n'+t[3])||
    !raw[4].includes(t[4]+t[5])||
    !ref.chunks[3].includes('\n'+t[6]+t[7]+'\n'+p.prompt)||!ref.chunks[3].endsWith(p.prompt)||
    ref.chunks[3].split(p.prompt).length<3||!ref.chunks?.every((v,i)=>v===raw[i].replaceAll('\r\n','\n').replaceAll('\r','')))
    return null
  return {basis:'Two fresh public terminal observations established the complete frames for normalization and for a grouped public action with an intermediate prompt before its final command output and all bytes before EOF, with the observed close flag.',
    input:plan.input,assertions:[1,2,3,4].map(i=>({path:`/${p.output}/${i}`,expected:ref.chunks[i]}))
      .concat({path:'/'+p.flag,expected:ref.closed})}
}
