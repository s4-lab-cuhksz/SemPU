import {randomBytes,createHash} from 'node:crypto'
const sha=x=>createHash('sha256').update(JSON.stringify(x)).digest('hex')
function plan(p){
  const word=()=>randomBytes(6).toString('hex')
  const tail=word(),next=word()
  const halves=s=>"'"+s.slice(0,s.length>>1)+"' '"+s.slice(s.length>>1)+"'"
  const line=s=>"printf '%s%s\\n' "+halves(s)
  const row=(cmd,stop)=>({[p.keys]:[cmd,'Enter'],[p.until]:stop})
  // No plaintext sentinel in echoed input. Delayed producer bytes and the later input carry separate markers.
  return {tail,next,input:{[p.group]:[
    row("printf '%s%s' "+halves(p.prompt)+"; sleep 0.04; "+line(tail),p.prompt),
    row(line(next)+"; exit",null)]}}
}
export async function inspectDelivery({p,state,probe,sourceDigest,signal,persist}){
  if(!p || !probe.observeDelivery) return null
  const sample=state.deliveryPlan??=plan(p), digest=sourceDigest(), caseSha256=sha(sample.input)
  if(state.delivery?.sourceDigest===digest && state.delivery.caseSha256===caseSha256) return state.delivery
  async function measure(mode) {
    try {
      const r=await probe.observeDelivery(sample.input,digest,signal,mode)
      if(r.sourceDigest!==digest || sourceDigest()!==digest) throw Error('source digest changed')
      const frames=r.actual?.[p.output], counts=r.ioEvidence?.counts??{}
      const position=token=>Array.isArray(frames)?frames.findIndex(x=>typeof x==='string'&&x.includes(token)):-1
      return {exitCode:r.exitCode,tailFrame:position(sample.tail),nextFrame:position(sample.next),
        flag:r.actual?.[p.flag]??null,frames:Array.isArray(frames)?frames.length:null,counts,
        readError:r.error?.slice(-250)??null,observedEOF:!!(counts['pty-end-eio']||counts['empty-read']),
        faultInjected:!!counts['injected-read-error']}
    } catch(e) {
      signal?.throwIfAborted()
      return {unknown:String(e.message).slice(0,200)}
    }
  }
  const ordinary=await measure('ordinary'), fault=await measure('fault')
  if(sourceDigest()!==digest) throw Error('Source changed during delivery observation')
  const arrival=ordinary.exitCode!==0 || !ordinary.counts?.data?'unobserved':
    ordinary.tailFrame===1?'same-frame':ordinary.tailFrame===2?'following-frame':ordinary.tailFrame===-1?'missing':'other-frame'
  const readError=!fault.faultInjected?'unobserved':fault.exitCode===0&&fault.flag===true?'reported-closed':
    fault.exitCode!==0&&/bad file descriptor|errno 9/i.test(fault.readError??'')?'error-propagated':'other-outcome'
  const result={sourceDigest:digest,caseSha256,ordinary,fault,arrival,readError,diagnosticOnly:true,
    guidance:'Distinguish bytes already pending at the delimiter from bytes arriving later and bytes produced by the following action. Check the public contract before assigning delayed output. A read error alone does not establish EOF. Recheck after an edit.'}
  state.delivery=result
  persist({event:'delivery-observed',...result})
  return result
}
