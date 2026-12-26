// Expand the registered assertions into addressable observations. Never infer
// an expected value from a candidate. Retain absent/extra keys across replays.
function keyPath(parent, key) {
  return parent + '/' + String(key).replaceAll('~','~0').replaceAll('/','~1')
}
const kind = x => x === null ? 'null' : Array.isArray(x) ? 'array' : typeof x
const isContainer = x => x !== null && typeof x === 'object'
const sample = x => {
  const json = JSON.stringify(x)
  return json.length > 192 ? {type:kind(x),preview:json.slice(0,160)} : x
}

function observeFields(receipt, spec, previous, wholeTolerance) {
  const observations = new Map()
  function add(id,path,pass,reason,values={}) {
    const before=previous.get(id)?.status
    const status=pass?'passed':'failed'
    const transition=!before?'new':before===status?'same':pass?'fixed':'regressed'
    observations.set(id,{id,path,status,transition,reason,...values})
  }
  for (const [index,check] of (receipt.checks||[]).entries()) {
    const assertion=spec.assertions[index]
    if(!assertion || assertion.path!==check.path) throw new Error('Unexpected receipt assertion order')
    if(assertion.comparison==='partition'){
      if(!check.partition) throw new Error('Missing partition comparison receipt')
      add(index+':'+check.path,check.path,check.passed,'partition', {detail:check.partition})
      continue
    }
    function descend(path, expected, actual, hasExpected, present) {
      const id=index+':'+path
      if(!hasExpected) {
        add(id,path,false,'unexpected',{actual:sample(actual)})
        return
      }
      if(isContainer(expected)) {
        const sameType=present && kind(expected)===kind(actual)
        add(id,path,sameType,present?'container-type':'missing',{expectedType:kind(expected),...(present?{actualType:kind(actual)}:{})})
        for(const key of Object.keys(expected)){
          const exists=sameType && Object.hasOwn(actual,key)
          descend(keyPath(path,key),expected[key],exists?actual[key]:null,true,exists)
        }
        if(sameType) for(const key of Object.keys(actual)){
          if(!Object.hasOwn(expected,key)) descend(keyPath(path,key),null,actual[key],false,true)
        }
        return
      }
      let pass=present && actual===expected
      if(present && typeof expected==='number' && typeof actual==='number'){
        const tol=assertion.absTolerance??(wholeTolerance && assertion.path===''?1e-8+1e-8*Math.abs(expected):0)
        pass=Math.abs(expected-actual)<=tol
      }
      add(id,path,pass,present?'value':'missing',{expected:sample(expected),...(present?{actual:sample(actual)}:{})})
    }
    descend(check.path,assertion.expected,check.actual,true,!!check.present)
    for(const item of previous.values()){
      if(item.id.startsWith(index+':') && !observations.has(item.id) &&
         (item.reason==='unexpected'||item.reason==='absent-as-expected')) {
        add(item.id,item.path,true,'absent-as-expected')
      }
    }
  }
  if(receipt.correspondence) add('@correspondence','',receipt.correspondence.passed,'cross-record-rule',
    {detail:receipt.correspondence.reason||'Registered correspondence check passed'})
  if(!receipt.checks?.length || previous.has('@execution'))
    add('@execution','',Boolean(receipt.checks?.length),'execution',{detail:String(receipt.error||receipt.status).slice(0,300)})
  // A failed CLI execution supplies no evidence that a formerly passing
  // output field still passes. Only compare output fields actually observed.
  return observations
}

export function fieldLedger(receipts,spec,{wholeTolerance=true}={}) {
  let previous=new Map(), observed=new Map()
  for(const r of receipts){
    observed=observeFields(r,spec,previous,wholeTolerance)
    for(const [id,v] of observed) previous.set(id,v)
  }
  const items=[...observed.values()]
  return {items,passed:items.filter(x=>x.status==='passed').length,failed:items.filter(x=>x.status==='failed').length,
    fixed:items.filter(x=>x.transition==='fixed').length,regressed:items.filter(x=>x.transition==='regressed').length}
}

export function digestView(ledger) {
  const {items,...counts}=ledger
  const failures=items.filter(x=>x.status==='failed')
  return {...counts,regressions:failures.filter(x=>x.transition==='regressed').slice(0,8),
    unresolved:failures.slice(0,12),repairs:items.filter(x=>x.transition==='fixed').slice(0,8),
    totalFields:items.length,moreFailures:failures.length>12}
}
