import {request} from 'node:http'

const DECISION_FRESH_MS = 5000
const unavailable = reason => ({schema:'dsh-sp-capacity/1',canOverlapTwo:false,reason})

export function modelCapacity(config, {socketPath='/model-ipc/model.sock', now=Date.now}={}) {
  return async (ownerSession) => {
    try {
      if (!config.capacityTrial || !config.capacityBudgetBinding) return unavailable('unbound-capacity')
      const raw = await new Promise((resolve,reject) => {
        const req=request({socketPath,path:ownerSession?'/sp/dispatch-capacity/'+encodeURIComponent(ownerSession):'/sp/capacity',method:'GET',agent:false,
          signal:AbortSignal.timeout(2000)}, res=>{
          if (res.statusCode!==200) {res.resume(); reject(new Error('status')); return}
          const chunks=[]; let bytes=0
          res.on('data', chunk=>{
            if ((bytes+=chunk.length)>8192) return res.destroy(new Error('size'))
            chunks.push(chunk)
          })
          res.on('error',reject)
          res.on('end',()=>resolve(Buffer.concat(chunks).toString('utf8')))
        })
        req.on('error',reject); req.end()
      })
      return validateCapacity(JSON.parse(raw), config, now())
    } catch {return unavailable('capacity-unavailable')}
  }
}

export function validateCapacity(c, config, time=Date.now()) {
  if (c?.schema!=='dsh-sp-capacity/1' || c.trial!==config.capacityTrial ||
      !config.capacityBudgetBinding || c.budgetBinding!==config.capacityBudgetBinding ||
      !Number.isSafeInteger(c.checkedAtUnixMs) || c.checkedAtUnixMs>time+200 ||
      time-c.checkedAtUnixMs>DECISION_FRESH_MS) return unavailable('stale-or-mismatched-capacity')
  const currency = v => (typeof v==='string' && /^\d+(?:\.\d+)?$/.test(v)) ||
    (typeof v==='number' && Number.isFinite(v) && v>=0)
  if (typeof c.canOverlapTwo!=='boolean' || !Number.isSafeInteger(c.availableSlots) || c.availableSlots<0 ||
      !Number.isSafeInteger(c.envelopeBytes) || c.envelopeBytes<1 || !Number.isSafeInteger(c.maxOutputTokens) ||
      c.maxOutputTokens<1 || c.availableUsd!==null || !currency(c.perChildReserveUsd) ||
      !(Number(c.perChildReserveUsd)>0) || typeof c.reason!=='string' || c.reason.length>160 ||
      (c.canOverlapTwo && c.availableSlots<2)) {
    return unavailable('invalid-capacity')
  }
  return Object.fromEntries(['schema','trial','budgetBinding','checkedAtUnixMs','canOverlapTwo','availableSlots',
    'availableUsd','envelopeBytes','maxOutputTokens','perChildReserveUsd','reason'].map(k=>[k,c[k]]))
}
