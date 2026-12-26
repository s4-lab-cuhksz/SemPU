import {createHash, randomUUID} from 'node:crypto'
import {mkdirSync, renameSync, writeFileSync} from 'node:fs'
import {join} from 'node:path'
import {isDeepStrictEqual} from 'node:util'

export const oracleHelp = [operationsHelp,
  'Independently check one frozen expectation using a quoted public rule and the frozen input. path is an absolute output JSON Pointer. Explain how the rule maps input to this output in rationale.',
  'derivation is a JSON string encoding an ordered array of steps; the last step is the result. Each expression is [op,...arguments]. Use ["input","/pointer"] or ["quoted",scalar from the quoted rule], ["const",0 or 1], ["ref",earlier zero-based step index].',
  'Numeric operations: add, sub, mul, div, pow take two expressions; neg, abs, exp, log, tanh take one; sum, min, max take one numeric array. Structure: len or keys takes one array or object; get or has takes a container and a key/index (literal selector or computed expression).',
  'Example derivation string for a mean: [["input","/weights"],["sum",["ref",0]],["len",["ref",0]],["div",["ref",1],["ref",2]]]. Every step must feed the last. No candidate output, arbitrary answer literals, code or workspace access. Cite an explicit public literal with quoted when the rule fixes a constant.',
  'A result concerns only this field and the supplied derivation. A disputed prediction remains frozen; never clear a failing field, overwrite a case, or edit a previously passing field on this evidence alone.',
].join(' ')

import {createGuidance} from './guidance.js'
import {stringOperation,operationsHelp} from './public-calculation.js'
const forbiddenKeys = new Set(['__proto__','constructor','prototype'])
const hash = value => createHash('sha256').update(value).digest('hex')
const compact = text => text.trim().replace(/\s+/gu,' ')
const vectorReducers = {
  sum: numbers => numbers.reduce((total, value) => total + value, 0),
  min: numbers => Math.min(...numbers),
  max: numbers => Math.max(...numbers),
}
const unary = {neg:x=>-x, abs:Math.abs, exp:Math.exp, log:Math.log, tanh:Math.tanh}
const binary = {add:(a,b)=>a+b, sub:(a,b)=>a-b, mul:(a,b)=>a*b, div:(a,b)=>a/b, pow:(a,b)=>a**b}

function requireValue(test, message) {
  if (!test) throw new Error(message)
}

function pointerParts(pointer) {
  requireValue(typeof pointer === 'string' && pointer.length <= 768 && (pointer === '' || pointer.startsWith('/')) && !/~(?![01])/u.test(pointer), 'Invalid JSON Pointer')
  const parts = pointer === '' ? [] : pointer.slice(1).split('/').map(key=>key.replaceAll('~1','/').replaceAll('~0','~'))
  requireValue(parts.every(key=>!forbiddenKeys.has(key)), 'Invalid JSON Pointer segment')
  return parts
}

function child(container,key) {
  requireValue(container !== null && typeof container === 'object', 'A path traverses a scalar')
  requireValue((typeof key === 'string' || Number.isInteger(key)) && !forbiddenKeys.has(String(key)), 'Invalid member selector')
  if (Array.isArray(container)) requireValue(/^(0|[1-9]\d*)$/u.test(String(key)), 'An array index is required')
  return Object.hasOwn(container,key) ? {present:true,value:container[key]} : {present:false}
}

function lookup(root,parts) {
  for (const key of parts) {
    const next = child(root,key)
    requireValue(next.present,'JSON Pointer has no value at this location')
    root = next.value
  }
  return root
}

function expectedAt(spec,target) {
  const parts=pointerParts(target)
  const matches=spec.assertions.map(assertion=>({assertion,parts:pointerParts(assertion.path)}))
    .filter(entry=>entry.parts.length<=parts.length && entry.parts.every((key,i)=>key===parts[i]))
    .sort((a,b)=>b.parts.length-a.parts.length)
  requireValue(matches.length>0,'This field was never covered by a frozen assertion')
  const values=matches.map(entry=>lookup(entry.assertion.expected,parts.slice(entry.parts.length)))
  requireValue(values.every(value=>isDeepStrictEqual(value,values[0])),'Overlapping frozen assertions disagree on this field')
  const {assertion}=matches[0]
  return {value:values[0],absTolerance:assertion.path===target?assertion.absTolerance:undefined}
}

function quoteContains(quote,literal) {
  const scalar=literal===null || ['boolean','string'].includes(typeof literal) || Number.isFinite(literal)
  requireValue(scalar && String(literal).length>0 && String(literal).length<=256,'quoted expects one short scalar')
  const token=String(literal)
  // Match a whole public literal, including decimal signs, not a substring of another number or identifier.
  const isNumber=typeof literal==='number'
  for (let i=quote.indexOf(token);i!==-1;i=quote.indexOf(token,i+1)) {
    const left=quote[i-1]||'', right=quote[i+token.length]||''
    const embedded=ch=>/[\p{L}\p{N}_]/u.test(ch)
    const bound=isNumber?ch=>/[a-zA-Z_\p{N}]/u.test(ch):embedded
    if (bound(left)||bound(right)) continue
    if (isNumber && (left==='-' || left==='+' || left==='.' || right==='.'&&/\d/u.test(quote[i+token.length+1]||''))) continue
    return true
  }
  return false
}

export function evaluate(steps,input,quote) {
  requireValue(Array.isArray(steps) && steps.length>0 && steps.length<=512,'Supply one to 512 ordered steps')
  let nodes=0
  const values=[], refs=steps.map(()=>new Set()), evidence=steps.map(()=>[])
  function expr(node,index,depth=0) {
    requireValue(++nodes<=4096 && depth<=24,'Derivation exceeds bounded interpreter limits')
    requireValue(Array.isArray(node) && typeof node[0]==='string','Every expression must be an [op,...arguments] array')
    const [op,...args]=node
    const arity=n=>requireValue(args.length===n,op+' has incorrect arity')
    const ev=x=>expr(x,index,depth+1)
    const finite=x=>{requireValue(Number.isFinite(x),'A numeric operation requires finite numbers');return x}
    const extra=stringOperation(op,args,ev)
    if(extra!==undefined) return extra
    if(op==='index') {
      arity(1)
      const parts=pointerParts(args[0]), key=parts.pop()
      requireValue(typeof key==='string' && /^(0|[1-9]\d*)$/.test(key),'index must point to an input array element')
      const array=lookup(input,parts)
      requireValue(Array.isArray(array) && Object.hasOwn(array,key),'index must designate an existing frozen input array element')
      evidence[index].push({input:args[0]})
      return Number(key)
    }
    if(op==='input') {
      arity(1);const result=lookup(input,pointerParts(args[0]))
      evidence[index].push({input:args[0]});return result
    }
    if(op==='quoted') {
      arity(1);requireValue(quoteContains(quote,args[0]),'The requested literal is absent from the cited rule')
      evidence[index].push({quoted:args[0]});return args[0]
    }
    if(op==='const') {
      arity(1);requireValue(args[0]===0||args[0]===1,'Only mathematical zero and one are constants; cite or derive other values')
      return args[0]
    }
    if(op==='ref') {
      arity(1);const prior=args[0]
      requireValue(Number.isInteger(prior)&&prior>=0&&prior<index,'ref must refer to an earlier step')
      refs[index].add(prior);return values[prior]
    }
    if(Object.hasOwn(unary,op)) {arity(1);return finite(unary[op](finite(ev(args[0]))))}
    if(Object.hasOwn(binary,op)) {arity(2);return finite(binary[op](finite(ev(args[0])),finite(ev(args[1]))))}
    if(Object.hasOwn(vectorReducers,op)) {
      arity(1);const array=ev(args[0])
      requireValue(Array.isArray(array)&&array.every(Number.isFinite)&&(op==='sum'||array.length>0),'Use a numeric array for '+op)
      return finite(vectorReducers[op](array))
    }
    if(op==='len'||op==='keys') {
      arity(1);const value=ev(args[0])
      requireValue(value!==null && typeof value==='object','Use an array or object for '+op)
      return op==='len'?Object.keys(value).length:Object.keys(value)
    }
    if(op==='has'||op==='get') {
      arity(2);const selected=child(ev(args[0]),Array.isArray(args[1])?ev(args[1]):args[1])
      if (op==='has') return selected.present
      requireValue(selected.present,'Selected member is missing');return selected.value
    }
    throw new Error('Unsupported operation: '+op.slice(0,64))
  }
  steps.forEach((step,i)=>{
    try {values.push(expr(step,i))} catch(error) {
      throw new Error('Step '+i+' ('+String(step?.[0]??'invalid').slice(0,32)+'): '+error.message)
    }
  })
  const used=new Set([steps.length-1])
  for (let n=steps.length-1;n>=0;n--) if (used.has(n)) for (const ref of refs[n]) used.add(ref)
  requireValue(used.size===steps.length,'Unused steps cannot be cited as evidence')
  requireValue(evidence.some(s=>s.length),'The result must use frozen input or an exact public literal')
  return {value:values.at(-1),inputs:[...new Set(evidence.flat().filter(x=>Object.hasOwn(x,'input')).map(x=>x.input))],
    quoted:evidence.flat().filter(x=>Object.hasOwn(x,'quoted')).map(x=>x.quoted),steps:steps.length}
}

export function createOracleReview({publicText,stateDirectory,workspaceRoot}) {
  const publicRules=compact(publicText)
  const recordDir=join(stateDirectory,'oracle-review')
  mkdirSync(recordDir,{recursive:true,mode:0o700})
  const helper=createGuidance({publicText,stateDirectory,workspaceRoot})
  return {prepare:helper.prepare,check(args,frozenSpec,allFields) {
    const activeDiffs=allFields.filter(f=>f.status==='failed'&&!f.id.startsWith('@'))
    const {caseId,path,quote,rationale,derivation}=args
    requireValue(typeof caseId==='string'&&caseId.length>0&&caseId.length<=128,'Expected an observed case ID')
    pointerParts(path)
    requireValue(typeof quote==='string' && quote.length<=600 && typeof rationale==='string' && rationale.trim().length>=8 && rationale.length<=1200,'Provide a short public quote and an explicit derivation rationale')
    requireValue(typeof derivation==='string' && Buffer.byteLength(derivation)<=32768,'Derivation must be a JSON string at most 32 KiB')
    const evidenceId=randomUUID()
    const entry={caseId,path,evidenceId,caseSha256:hash(JSON.stringify(frozenSpec)),inputSha256:hash(JSON.stringify(frozenSpec.input)),
      publicTextSha256:hash(publicText),quote,rationale,derivation,candidateAccess:false,claim:args.claim??'value'}
    try {
      const publicQuote=compact(quote)
      requireValue(publicQuote.length>=8 && publicRules.includes(publicQuote),'Citation is absent from the registered public interface')
      requireValue(!allFields.some(f=>f.path===path && f.status==='passed' && !f.id.startsWith('@')) || allFields.some(f=>f.path===path&&f.status==='failed'&&!f.id.startsWith('@')),'Choose a field within an observed discrepancy; this field already passed')
      requireValue(Array.isArray(activeDiffs) && activeDiffs.some(row=>{
        const p=typeof row==='string'?row:row?.path
        return typeof p==='string' && (path===p || path.startsWith(p+'/'))
      }),'Choose a field within an observed discrepancy')
      if(entry.claim==='presence'){
        Object.assign(entry,helper.presence(args,frozenSpec))
      } else {
      requireValue(entry.claim==='value','Choose value or presence')
      const expected=expectedAt(frozenSpec,path)
      const computed=evaluate(JSON.parse(derivation),frozenSpec.input,publicQuote)
      const type=v=>v===null?'null':Array.isArray(v)?'array':typeof v
      requireValue(type(computed.value)===type(expected.value),'Computed type '+type(computed.value)+' differs from frozen field type '+type(expected.value)+'; verify the intended field and claim before drawing a conclusion')
      const numeric=typeof computed.value==='number'&&typeof expected.value==='number'
      // Numeric independent checks allow roundoff; never change the registered trial assertion.
      const tolerance=numeric?(expected.absTolerance??(1e-8+1e-8*Math.abs(expected.value))):null
      const agree=numeric?Math.abs(computed.value-expected.value)<=tolerance:isDeepStrictEqual(computed.value,expected.value)
      Object.assign(entry,{status:agree?'supports-frozen':'disputes-frozen',result:computed.value,
        frozenExpected:expected.value,tolerance,steps:computed.steps,inputPointers:computed.inputs,quotedLiterals:computed.quoted,
        limitation:'Conditional on the cited rule and the parent-authored derivation. The calculation does not validate the interpretation of that rule, change the original expectation, or clear a failing check.'})
      }
    } catch(error) {Object.assign(entry,{status:'inconclusive',reason:error.message})}
    if(entry.status==='inconclusive')entry.guidance=helper.recover(args,frozenSpec,allFields,entry)
    const final=join(recordDir,evidenceId+'.json'), tmp=final+'.tmp'
    writeFileSync(tmp,JSON.stringify(entry),{flag:'wx',mode:0o600})
    renameSync(tmp,final)
    const {derivation:stored,...response}=entry
    return response
  }}
}
