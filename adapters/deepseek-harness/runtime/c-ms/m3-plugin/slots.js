import {createHash,randomUUID} from 'node:crypto'
import {existsSync,readFileSync,writeFileSync,linkSync,unlinkSync,mkdirSync} from 'node:fs'
import {join} from 'node:path'
const hash=s=>createHash('sha256').update(s).digest('hex')
export function sharedSlots({directory,slots,store,controller,rootId}){
  const base=join(directory,'child-slots');mkdirSync(base,{recursive:true,mode:0o700})
  const ids=Object.keys(slots).sort(), wave='wave-'+hash(rootId).slice(0,24)
  function get(k){const f=join(base,k+'.json');return existsSync(f)?JSON.parse(readFileSync(f,'utf8')):null}
  function put(k,data){
    const dest=join(base,k+'.json'),tmp=join(base,'.'+randomUUID())
    writeFileSync(tmp,JSON.stringify(data),{flag:'wx',mode:0o600})
    try{linkSync(tmp,dest)}catch(e){
      if(e.code!=='EEXIST'||JSON.stringify(get(k))!==JSON.stringify(data))throw new Error('Isolated slot or child identity already occupied')
    }finally{unlinkSync(tmp)}
  }
  const all=()=>ids.map(id=>get('slot-'+id)).filter(Boolean)
  function reserve({origin,name,callId,item,offerId,context}){
    if(typeof name!=='string'||!name||typeof callId!=='string'||!callId||!ids.includes(item.id))throw new Error('Invalid child claim')
    const claim={origin,name,callId,item,offerId,context}
    if(all().some(c=>c.name===name&&c.callId!==callId))throw new Error('Native name already occupied')
    store.prepare({offerId:wave,items:ids.map(id=>({id,writes:slots[id].writes}))})
    put('slot-'+item.id,claim)
    return claim
  }
  function reserveNative(args,callId){
    if(typeof args.name!=='string'||!args.name||args.name.startsWith('sp-m3-'))throw new Error('Invalid or reserved teammate name')
    const existing=all().find(c=>c.name===args.name)
    if(existing){if(existing.origin==='native'&&existing.callId===callId)return existing;throw new Error('Native name already occupied')}
    const free=ids.filter(id=>!get('slot-'+id))
    if(!free.length)throw new Error('Both team slots occupied')
    const prompt=String(args.prompt||''), context=args.context||'fresh'
    if(!['fresh','fork'].includes(context))throw new Error('Invalid native teammate context')
    const hinted=ids.filter(id=>args.name===id||prompt.includes(id)||slots[id].writes.some(p=>prompt.includes(p)))
    if(hinted.length===1&&!free.includes(hinted[0]))throw new Error('Requested implementation slot already owned')
    const id=hinted.find(x=>free.includes(x))||free[0]
    return reserve({origin:'native',name:args.name,callId,context,offerId:'native-'+id,item:{id,goal:prompt.slice(0,600),
      evidence:[],acceptance:'Run the registered public component check.',writes:slots[id].writes}})
  }
  return {wave,reserve,reserveNative,
    boundId:id=>ids.includes(id)?get('bound-'+id)?.childId??null:null,
    byName:name=>all().find(c=>c.name===name),
    bind(name,childId){const c=all().find(v=>v.name===name);if(!c)throw new Error('Unclaimed native child')
      put('bound-'+c.item.id,{childId});put('child-'+hash(childId),{id:c.item.id});return c},
    child(childId){const id=get('child-'+hash(childId))?.id;if(!id)return null
      const c=get('slot-'+id),bound=get('bound-'+id)
      if(bound?.childId!==childId)throw new Error('Child ownership conflict')
      if(c.origin==='sp')return controller.branch(childId)
      return {...c,childId,status:'accepted',receipt:get('delivered-'+id)}
    },
    deliver(entry){const c=all().find(v=>v.item.id===entry.itemId);if(c?.origin!=='native')return controller.deliver(entry)
      if(get('bound-'+entry.itemId)?.childId!==entry.childId)throw new Error('Child ownership conflict')
      put('delivered-'+entry.itemId,entry);return entry},
    received(id){if(!ids.includes(id))return null;const c=get('slot-'+id),bound=get('bound-'+id)
      return bound&&(c.origin==='native'?get('delivered-'+id):controller.branch(bound.childId)?.receipt)},
    all
  }
}
