// Keep strings intact, reject conflicting keys and never extract a substring
// from prose or try to invent the end of a truncated response.
export function decodeObject(text,normalized=()=>{}){
  const formats=[]
  const fail=kind=>{throw Object.assign(Error('Expected one JSON object'),{jsonIssue:kind})}
  if(text.startsWith('\uFEFF'))formats.push('bom')
  let body=text.trim()
  if(body.startsWith('\x60\x60\x60')){
    const fence=/^\x60{3}(?:json)?[ \t]*\r?\n([\s\S]*?)\r?\n[ \t]*\x60{3}$/i.exec(body)
    if(!fence)fail('fence')
    body=fence[1].trim()
    formats.push('fence')
  }
  if(!body.startsWith('{')||!body.endsWith('}'))fail('envelope')
  const stack=[]
  // Match whole JSON strings before looking at punctuation outside them.
  const clean=body.replace(/"(?:\\.|[^"\\])*"|[{}\[\]]|,(?=[ \t\r\n]*[}\]])/gu,(token,at)=>{
    if(token==='{'||token==='['){
      if(stack.length>=32)fail('depth')
      stack.push(token==='{'?new Set():null)
    }else if(token==='}'||token===']')stack.pop()
    else if(token===','){
      if(!/["}\]\dle]$/.test(body.slice(0,at).trimEnd()))fail('syntax')
      if(!formats.includes('trailing-comma'))formats.push('trailing-comma')
      return ''
    }else if(stack.at(-1)&&/^\s*:/.test(body.slice(at+token.length))){
      let key
      try{key=JSON.parse(token)}catch{fail('syntax')}
      if(stack.at(-1).has(key))fail('duplicate-key')
      stack.at(-1).add(key)
    }
    return token
  })
  let obj
  try{obj=JSON.parse(clean)}catch{fail('syntax')}
  if(formats.length)normalized(formats)
  return obj
}
