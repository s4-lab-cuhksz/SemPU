import {createHash} from 'node:crypto'

export const recipeHelp = 'For deterministic fields put derive:{quote,derivation} in the assertion instead of guessing expected. Quote the actual public formula; derivation is a JSON string of ordered steps using input/quoted/ref and the operations described in sp_check_expectation. The host computes and freezes expected before running the candidate. For unordered partitions use comparison="partition", expected=complete groups of distinct IDs. Include a hard same-entity pair with a weakened identifier AND a similar different-entity pair; vary evidence in the second case. Inspect falseMerges and missedMerges separately.'
export const operationsHelp = 'Public string operations: text (string or safe integer), tuple (1–32 scalar expressions), minTuple (two equal-length string tuples in Unicode code-point order), jsonAscii (compact ASCII-escaped JSON of a scalar or tuple), sha256 (UTF-8 string to lowercase hex), prefix (string and computed length), concat (two strings). For quoted constants use a verbatim public passage. Use ref to reuse prior steps.'

const ops = new Set(['text','tuple','minTuple','jsonAscii','sha256','prefix','concat'])
const scalar = x => typeof x === 'string' || Number.isSafeInteger(x)
const text = x => {
  if (typeof x !== 'string' || Buffer.byteLength(x)>32768) throw new Error('Expected a string within 32 KiB')
  return x
}
export function stringOperation(op,args,ev) {
  if (!ops.has(op)) return undefined
  const arity = {text:1,minTuple:2,jsonAscii:1,sha256:1,prefix:2,concat:2}
  if (op==='tuple' ? !args.length || args.length>32 : args.length!==arity[op]) throw new Error('Invalid arity for '+op)
  const values=args.map(ev), [a,b]=values
  if (op==='text') {
    if (!scalar(a)) throw new Error('text expects a safe integer or string')
    return text(String(a))
  }
  if (op==='tuple') {
    if (!values.every(scalar)) throw new Error('tuple requires scalar items')
    return values
  }
  if (op==='minTuple') {
    if (![a,b].every(row=>Array.isArray(row)&&row.length>0&&row.length<=32&&row.every(x=>typeof x==='string')) || a.length!==b.length)
      throw new Error('Expected two equal-length string tuples')
    for (let i=0;i<a.length;i++) {
      const cmp=Buffer.compare(Buffer.from(text(a[i])),Buffer.from(text(b[i])))
      if(cmp) return cmp<0?a:b
    }
    return a
  }
  if (op==='jsonAscii') {
    if (!(scalar(a) || (Array.isArray(a) && a.length<=32 && a.every(scalar)))) throw new Error('jsonAscii expects a scalar or flat tuple')
    return text(JSON.stringify(a).replace(/[\u007f-\uffff]/g,ch=>'\\u'+ch.charCodeAt(0).toString(16).padStart(4,'0')))
  }
  if (op==='sha256') return createHash('sha256').update(text(a),'utf8').digest('hex')
  if (op==='concat') return text(text(a)+text(b))
  if (!Number.isSafeInteger(b) || b<0 || b>32768) throw new Error('Expected a bounded nonnegative prefix length')
  return [...text(a)].slice(0,b).join('')
}

const normalize=t=>t.trim().replace(/\s+/gu,' ')
export function prepareCase(args,publicText,evaluate) {
  if (!Array.isArray(args?.assertions) || !args.assertions.some(a=>a?.derive)) return args
  if(args.assertions.length>8 || Buffer.byteLength(JSON.stringify(args))>32768) throw new Error('Oversized derivation case')
  const rules=normalize(publicText)
  return {...args,assertions:args.assertions.map(a=>{
    if (!a.derive) return a
    const {quote,derivation}=a.derive
    if (Object.hasOwn(a,'expected') || Object.keys(a.derive).some(k=>k!=='quote'&&k!=='derivation'))
      throw new Error('Supply only a public recipe or a manual expectation')
    if(typeof quote!=='string'||normalize(quote).length<8||quote.length>600||!rules.includes(normalize(quote)))
      throw new Error('Quote an exact passage of the registered public interface')
    if(typeof derivation!=='string') throw new Error('Supply ordered derivation steps as a JSON string')
    const proof=evaluate(JSON.parse(derivation),args.input,normalize(quote))
    if(!proof.inputs.length) throw new Error('A precomputed expectation must depend on the frozen input')
    return {...a,expected:proof.value}
  })}
}
