import {createHash} from 'node:crypto'
import {existsSync,lstatSync,readFileSync,realpathSync} from 'node:fs'
import {join,resolve} from 'node:path'
import {isDeepStrictEqual} from 'node:util'

const hash=b=>createHash('sha256').update(b).digest('hex')
const kind=x=>x===null?'null':Array.isArray(x)?'array':typeof x
const esc=x=>String(x).replaceAll('~','~0').replaceAll('/','~1')
const invalid=new Set(['__proto__','constructor','prototype'])
const check=(condition,message)=>{if (!condition) throw new Error(message)}
const norm=x=>x.trim().replace(/\s+/gu,' ')
function segments(p) {
  check(typeof p==='string'&&p.length<=768&&(p===''||p.startsWith('/'))&&!/~(?![01])/u.test(p),'Use a valid RFC 6901 JSON Pointer')
  const keys=p===''?[]:p.slice(1).split('/').map(k=>k.replaceAll('~1','/').replaceAll('~0','~'))
  check(keys.every(k=>!invalid.has(k)),'Unsupported property')
  return keys
}
function lookup(root,p) {
  for(const key of segments(p)){
    if(!root||typeof root!=='object'||(Array.isArray(root)&&! /^(0|[1-9]\d*)$/u.test(key))||!Object.hasOwn(root,key))return {present:false}
    root=root[key]
  }
  return {present:true,value:root}
}
function expected(spec,p) {
  const matches=spec.assertions.filter(a=>a.path===p||p.startsWith(a.path+'/')).sort((a,b)=>b.path.length-a.path.length)
  if(!matches.length)return {covered:false}
  const first=lookup(matches[0].expected,p.slice(matches[0].path.length))
  if(!matches.every(a=>isDeepStrictEqual(lookup(a.expected,p.slice(a.path.length)),first)))return {covered:false}
  return {covered:true,...first}
}
function inspectInput(input,prefix='') {
  const node=lookup(input,prefix)
  if(!node.present)return {found:false,prefix,inputRootKeys:Object.keys(input??{}).slice(0,24)}
  const describe=(key,value)=>({path:key,type:kind(value),...((value&&typeof value==='object')?{size:Object.keys(value).length}:{})})
  return {found:true,prefix,selected:describe(prefix,node.value),
    children:(!node.value||typeof node.value!=='object')?[]:
      Object.entries(node.value).slice(0,24).map(([k,v])=>describe(prefix+'/'+esc(k),v))}
}
function snapshot(workspaceRoot,stateDirectory) {
  if(!workspaceRoot || !existsSync(join(stateDirectory,'public-baseline.json')))return null
  const baseline=JSON.parse(readFileSync(join(stateDirectory,'public-baseline.json'),'utf8'))
  const root=realpathSync(workspaceRoot)
  function file(name){
    const frozen=baseline.find(x=>x.path===name),location=join(root,name)
    if(!frozen||!existsSync(location)||realpathSync(location)!==resolve(location))return null
    const stat=lstatSync(location)
    if(!stat.isFile()||stat.nlink!==1||stat.size>1024*1024)return null
    const bytes=readFileSync(location)
    if(hash(bytes)!==frozen.sha256)return null
    try{return {value:JSON.parse(bytes),path:name,sha256:frozen.sha256}}catch{return null}
  }
  const input=file('public_input.json'),output=file('public_expected.json')
  return input && output?{input,output}:null
}
export const prepareHelp='Inspect FIRST when challenging a prediction or after an inconclusive check. Provide caseId, output path (or fieldId), and optionally inputPrefix such as "" then a child pointer to browse typed INPUT paths. Output pointers, frozen input pointers and public rules are distinct. This tool never proves a prediction. Respect confirmed fields; choose a currently failing output field.'
export const guidanceHelp=' If checking field membership, set claim="presence", derivation="[]"; use a quote and optionally matchKey (a sibling discriminator). Numeric values prove neither key presence nor absence. A compact function signature is not a closed record schema. A published sample for a different input only provides contextual evidence. For an ordinal in a public-order calculation use ["index","/a/0"] on a real array element selected by the stated public rule; arbitrary positions cannot establish a rule. For help after any error use sp_prepare_expectation.'

export function createGuidance({publicText,workspaceRoot,stateDirectory}) {
  const sample=snapshot(workspaceRoot,stateDirectory)
  function prepare(args,spec,fields) {
    const path=args.path??fields.find(f=>f.id===args.fieldId)?.path??''
    segments(path)
    const requested=fields.find(f=>f.path===path)
    const unresolved=fields.filter(f=>f.status==='failed'&&!f.id.startsWith('@'))
    const parent=path.split('/').slice(0,-1).join('/')
    const closest=unresolved.filter(f=>f.path.startsWith(parent+'/'))
    const choices=[...closest,...unresolved.filter(f=>!closest.includes(f))].slice(0,10)
    return {status:'guidance-only',caseId:args.caseId,path,selected:requested?{fieldId:requested.id,status:requested.status}:null,
      chooseFrom:choices.map(f=>({fieldId:f.id,path:f.path})),input:inspectInput(spec.input,args.inputPrefix??''),
      publishedExampleAvailable:!!sample,permissionToEdit:false,provesExpectation:false,
      next:requested?.status==='passed'?'This field passed. Preserve it and choose an unresolved fieldId.':
        'Choose value or presence first. Browse inputPrefix for typed sources. Explain the rule connecting your chosen input to that output field. Do not copy candidate or frozen-output values into a derivation.'}
  }
  function presence(args,spec){
    const {path,quote,derivation,matchKey}=args
    check(norm(quote).length>=8&&norm(publicText).includes(norm(quote)),'Citation is absent from the registered public interface')
    check(isDeepStrictEqual(JSON.parse(derivation),[]),'For membership supply [] and a public schema/example, not a value calculation')
    const target=expected(spec,path)
    const report={claim:'presence',status:'inconclusive',frozenAssertionCoversField:target.covered,
      frozenPresence:target.covered?target.present:null,publicSample:null,
      reason:'Textual omission or a value derivation does not establish allowed keys. The original case remains open.'}
    if(!sample||!target.covered)return report
    const identicalInput=isDeepStrictEqual(spec.input,sample.input.value)
    const at=lookup(sample.output.value,path)
    const facts={inputPath:sample.input.path,inputSha256:sample.input.sha256,outputPath:sample.output.path,outputSha256:sample.output.sha256,identicalInput}
    report.publicSample=facts
    if(identicalInput){
      Object.assign(facts,{sameInputPresence:at.present})
      return {...report,status:at.present===target.present?'supports-frozen':'disputes-frozen',
        reason:'The host-frozen published input is identical to this case. Its paired published output directly witnesses field presence for this input only.'}
    }
    if(typeof matchKey!=='string'||!matchKey||invalid.has(matchKey))return report
    const keys=segments(path)
    if(keys.length<3)return report
    const collectionPath=keys.slice(0,-2).map(k=>'/'+esc(k)).join(''), parentPath=keys.slice(0,-1).map(k=>'/'+esc(k)).join('')
    const selector=expected(spec,parentPath+'/'+esc(matchKey))
    const coll=lookup(sample.output.value,collectionPath)
    if(!selector.present || kind(selector.value)==='object'||kind(selector.value)==='array'||!Array.isArray(coll.value))return report
    const records=coll.value.filter(item=>item && typeof item==='object' && Object.hasOwn(item,matchKey)&&isDeepStrictEqual(item[matchKey],selector.value))
    Object.assign(facts,{collectionPath,matchKey,matchingRecords:records.length,withField:records.filter(x=>Object.hasOwn(x,keys.at(-1))).length})
    report.reason=records.length?'This differently shaped input supplied matching records. Their field presence is an observation about that sample, not proof of this frozen record schema.':
      'The published sample contains no matching record kind. Neither matching array position nor omitted words in the quote determine the schema of this record.'
    return report
  }
  function recover(args,spec,fields,result) {
    const guide=prepare(args,spec,fields)
    if(guide.selected?.status==='passed')return guide
    if(result.claim==='presence')return {...guide,next:'Keep this membership question unresolved unless a bound public source directly decides it. Mathematical equality at this path is a separate question. Move to another observed implementation discrepancy if needed.'}
    let next=guide.next
    if(/finite numbers/.test(result.reason))next='A numeric operator received a non-number or produced a nonfinite result. quoted textual labels remain strings. Inspect the failed step and input types; select a numeric source only if the public rule calls for its value.'
    if(/location|traverses|index is required/.test(result.reason))next='input pointers address the frozen input root shown below. Output ledger pointers do not address that root. Select a real input field or element using the public rule.'
    if(/result must use|Unused steps/.test(result.reason))next='Constants or discarded inputs cannot justify a result. Cite a public scalar or select an actual frozen input property. If the public rule concerns an ordinal, index can bind it to a real input array element.'
    return {...guide,next}
  }
  return {prepare,presence,recover}
}
