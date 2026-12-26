import {decodeObject} from './wire.js'

// Only a transport error switches the existing single repair attempt to raw
// code. The EU still checks the complete file set, ownership and every receipt.
export const repairHint='The previous JSON could not be decoded. Resend every owned file as literal text in the file blocks specified by the system.'
const repairing=input=>input.repair?.rejection?.code==='EU_INVALID_JSON'

export function itemPrompt(system,input){
  if(!repairing(input))return system+' Escape newlines, quotes and backslashes inside JSON strings. Use no Markdown fences.'
  return [
    'Implement the assigned item using only its checkpoint and inputs. Do not use tools.',
    'Use one compact JSON line with summary and issues only, e.g. {"summary":"Implemented the assigned files","issues":[]}.',
    'Then send one literal block per path in writes, in the given order. Each block uses three parts on separate lines:',
    '<<<FILE relative/path>>>','full unescaped file contents','<<<END>>>',
    'Replace relative/path with the exact path. Keep marker lines alone. No Markdown or extra text.',
    'If the evidence is insufficient return only {"status":"insufficient"}.'
  ].join('\n')
}

export function decodeItem(answer,input){
  if(!repairing(input)||!/^.*\r?\n<<<FILE /u.test(answer))return decodeObject(answer)
  // Never search for code inside prose or use paths supplied by the response.
  const lines=answer.split(/\r?\n/u)
  const header=decodeObject(lines[0])
  if(Object.keys(header).some(k=>k!=='summary'&&k!=='issues')||
     typeof header.summary!=='string'||!Array.isArray(header.issues))throw Error('Invalid file header')
  let pos=1
  const files=input.writes.map(path=>{
    if(lines[pos++]!=='<<<FILE '+path+'>>>')throw Error('Unexpected file path')
    const start=pos
    while(pos<lines.length&&lines[pos]!=='<<<END>>>'){
      if(lines[pos].startsWith('<<<FILE '))throw Error('Nested file')
      pos++
    }
    if(pos>=lines.length||pos===start)throw Error('Missing file body or terminator')
    const text=lines.slice(start,pos++).join('\n')+'\n'
    return {path,text}
  })
  if(lines.slice(pos).some(line=>line.trim()))throw Error('Extra data after files')
  return {...header,files}
}
