// Apply desktop-only adaptations to the pinned benchmark modules at build time.
// Check each hunk, so upstream drift fails the build instead of silently retaining
// a narrower guard. Never write to the two historical benchmark runtime trees.
const hunks={
  'controller.js':[
    ['const MAX_EVIDENCE = 24','const MAX_EVIDENCE = 8 * FRONTIER.evidenceIds'],
    ['items.length > 2','items.length > targets.length'],
    ['expected-up-to-two-registered-targets','expected-registered-targets'],
    ['targets.length!==2) {','targets.length<2 || targets.length>8) {'],
    ['targets.length!==2||!view','targets.length<2||!view'],
    ['items?.length===2','items?.length===targets.length',2],
    ['An estimate for two bounded requests','An estimate for concurrent requests']
  ],
  'frontier-evidence.js':[
    ['if (items.length!==2) return []',
     'if (items.length>2) return items.flatMap((a,i)=>items.slice(i+1).flatMap(b=>conflicts([a,b])))\n  if (items.length!==2) return []']
  ],
  'branches.mjs':[
    ['plan.items.length<=4','plan.items.length<=8'],
    ['count+orders.length<=4','count+orders.length<=8'],
    // Each visible read already has a 16 KiB limit. The complete set of cited
    // reads, checks and metadata must not compete for one file's byte budget.
    ["ensure(Buffer.byteLength(JSON.stringify({...order,checkpoint}))<=16384,'Branch input exceeds compact envelope')",
     "ensure(inputs.length<=8,'Too many frozen inputs')"]
  ],
  'execution-unit.mjs':[
    ["import {createHash} from 'node:crypto'",
     "import {createHash} from 'node:crypto'\nimport {decodeItem, itemPrompt, repairHint} from '../item-output.js'"],
    ['...route,signal,system,messages:', '...route,signal,system:itemPrompt(system,input),messages:'],
    ['value=JSON.parse(answer)', 'value=decodeItem(answer,input)'],
    ["next:'Return exactly one JSON object with summary, files and issues. No introduction or markdown.'",
     'next:repairHint']
  ],
  'offer-policy.mjs':[
    ['minItems:2,maxItems:2','minItems:2,maxItems:8']
  ]
}
export function adaptWidth(name,source){
  for(const [before,after,n=1] of hunks[name]??[]){
    if(source.split(before).length-1!==n)throw Error('Desktop overlay mismatch: '+name+' / '+before)
    source=source.replaceAll(before,after)
  }
  return source
}
