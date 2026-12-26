const reviewTools=new Set(['sp_check_expectation','sp_verify_public','sp_verify_root','sp_submit','sp_finish','sp_diagnose_case','sp_check_boundary','sp_probe_contract'])
const optional=new Set(['next','checks','error','correspondence'])

// Omit only absent optional metadata. Keep all defined application values;
// reject values that a JSON round trip would silently coerce or drop.
function encode(value,ancestors) {
  if(value===null || typeof value==='string' || typeof value==='boolean' || Number.isFinite(value)) return value
  if(!value || typeof value!=='object'||ancestors.has(value)||Object.getOwnPropertySymbols(value).length)
    throw new TypeError('Non-JSON parent verification result')
  ancestors.add(value)
  try {
    const names=Object.getOwnPropertyNames(value)
    if(Array.isArray(value)) {
      if(names.length!==value.length+1) throw new TypeError('Invalid JSON verification array')
      return Array.from({length:value.length},(_,i)=>{
        const d=Object.getOwnPropertyDescriptor(value,i)
        if(!d?.enumerable||!Object.hasOwn(d,'value')) throw new TypeError('Invalid JSON verification element')
        return encode(d.value,ancestors)
      })
    }
    if(![Object.prototype,null].includes(Object.getPrototypeOf(value))) throw new TypeError('Non-JSON verification object')
    const entries=[]
    for(const key of names) {
      const d=Object.getOwnPropertyDescriptor(value,key)
      if(!d.enumerable||!Object.hasOwn(d,'value')) throw new TypeError('Invalid JSON verification property')
      if(d.value===undefined && optional.has(key) && (Object.hasOwn(value,'status')||Object.hasOwn(value,'primary')&&Object.hasOwn(value,'edge'))) continue
      entries.push([key,encode(d.value,ancestors)])
    }
    return Object.fromEntries(entries)
  } finally {ancestors.delete(value)}
}

export function verificationToolResult(tool,result) {
  return reviewTools.has(tool)?encode(result,new Set()):result
}
