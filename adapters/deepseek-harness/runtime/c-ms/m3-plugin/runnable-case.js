// Run a dimension/finite-arithmetic smoke test based solely on the public network contract.
// Do not return model outputs: the parent must still author its prediction independently.
export function smoke(input) {
  const fail = msg => { throw new Error('Input smoke failed: '+msg) }
  const list = v => Array.isArray(v) && v.length > 0
  const vector = (v,n) => list(v) && v.length===n && v.every(Number.isFinite)
  const layers=input?.layers, batches=input?.microbatches
  if(!list(layers)||input.world_size!==2||layers.length<2||!list(batches)) fail('use a legal two-stage input to exercise a transfer')
  let width=layers[0]?.weight?.[0]?.length
  const first=width
  for (const [i,layer] of layers.entries()) {
    if(!list(layer?.weight)||!layer.weight.every(row=>vector(row,width))||!vector(layer.bias,layer.weight.length))
      fail('incompatible dimensions or non-finite layer parameters at layer '+i)
    width=layer.weight.length
  }
  if(width<2) fail('last layer needs at least two classes')
  for (const b of batches) {
    if(!list(b?.inputs)||!list(b.targets)||b.inputs.length!==b.targets.length||
        !b.targets.every(t=>Number.isInteger(t)&&t>=0&&t<width)) fail('invalid batch or class index')
    for(const sample of b.inputs) {
      if(!vector(sample,first)) fail('input feature width or non-finite values')
      let x=sample
      for (const [i,l] of layers.entries()) {
        const y=l.weight.map((r,k)=>r.reduce((sum,w,j)=>sum+w*x[j],l.bias[k]))
        if(!y.every(Number.isFinite)) fail('non-finite arithmetic in forward smoke')
        x=i===layers.length-1?y:y.map(Math.tanh)
      }
    }
  }
  return {status:'passed',kind:'public-input-forward-smoke',layers:layers.length,batches:batches.length}
}

export function inspectPrediction(spec, publicKeys) {
  const result=smoke(spec.input)
  const a=spec.assertions
  const want=a?.[0]?.expected
  if(a?.length!==1||a[0].path!==''||!want||Array.isArray(want)||typeof want!=='object'||
      JSON.stringify(Object.keys(want).sort())!==JSON.stringify([...publicKeys].sort())||
      !Array.isArray(want.events)||!want.events.length||!Array.isArray(want.partitions)||!want.partitions.length||
      !Array.isArray(want.gradients)||!want.gradients.length||!Number.isFinite(want.loss))
    throw new Error('Provide one root assertion, path "", with the complete independently predicted output: '+publicKeys.join(', ')+'. Include complete records and the identifiers tying transfers to their work items. Choose small hand-computable numbers.')
  return result
}

export function sameOutput(actual,expected) {
  if(typeof expected==='number') return Number.isFinite(actual)&&Math.abs(expected-actual)<=1e-8+1e-8*Math.abs(expected)
  if(expected===null||typeof expected!=='object') return actual===expected
  if(actual===null||typeof actual!=='object'||Array.isArray(actual)!==Array.isArray(expected)) return false
  const keys=Object.keys(expected)
  return keys.length===Object.keys(actual).length&&keys.every(k=>Object.hasOwn(actual,k)&&sameOutput(actual[k],expected[k]))
}
