import {evaluate} from './contract-probe.js'

export const ruleSchema={type:'object',additionalProperties:false,required:['path','quote','program'],
  properties:{path:{type:'string'},quote:{type:'string'},program:{type:'string',description:
    'Small pure Python def solve(x, visit): return the field value derived from the public contract for input x. No filesystem, imports, candidate output or implementation.'}}}
const norm=value=>value.trim().replace(/\s+/gu,' ')
export function validateRule(rule,publicText){
  if(!rule)return null
  if(typeof rule.quote!=='string'||norm(rule.quote).length<8||!norm(publicText).includes(norm(rule.quote)))
    throw Error('Quote an exact public rule for the independent check.')
  if(typeof rule.path!=='string'||typeof rule.program!=='string'||!rule.program.includes('def solve(')||Buffer.byteLength(rule.program)>4000)
    throw Error('Supply an output JSON pointer and a small independent solve(x, visit) function.')
  evaluate([{path:rule.path,expected:null}],null)
  return {path:rule.path,quote:norm(rule.quote),program:rule.program}
}

export function compareRule(path,fields,actual,ref,wholeTolerance){
  if(!ref || !Object.hasOwn(ref,'expected'))return {path,verdict:'inconclusive',reason:'reference-unavailable'}
  const field=fields.find(f=>f.path===path)
  const whole=fields.find(f=>f.path==='')
  const projection=whole && evaluate([{path,expected:null}],whole.expected)[0]
  if(!field&&!projection?.present)return {path,verdict:'inconclusive',reason:'field-not-predicted'}
  const expected=field?field.expected:projection.actual
  const predicate={...(field??{}),path}
  const [pred]=evaluate([{...predicate,expected}],actual,wholeTolerance)
  const [ind]=evaluate([{...predicate,expected:ref.expected}],actual,wholeTolerance)
  const [agreement]=evaluate([{...predicate,path:'',expected}],ref.expected,wholeTolerance && path==='')
  const verdict=agreement.passed&&ind.passed?'consistent':
    agreement.passed?'implementation-disagreement':ind.passed?'expectation-disagreement':'inconclusive'
  return {path,verdict,reference:JSON.stringify(ref.expected).slice(0,180),present:ind.present}
}
