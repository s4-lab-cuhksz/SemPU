const readable = new Set(['read','bash','grep','glob'])

export function readToolReceipt(session, callId, offset = 0) {
  if (typeof callId !== 'string' || !/^[A-Za-z0-9_.:-]{1,256}$/.test(callId) ||
      !Number.isSafeInteger(offset) || offset < 0) throw Error('Invalid receipt or offset')
  const events = session.snapshotEvents()
  const calls = events.filter(e=>e.type==='tool/call' && e.data?.callId===callId)
  if (calls.length!==1 || !readable.has(calls[0].data.name)) throw Error('No matching local tool call')
  const call = calls[0]
  const results = events.filter(e=>e.type==='tool/result' && e.seq>call.seq &&
    e.sourceEventSeqs?.length===1 && e.sourceEventSeqs[0]===call.seq &&
    e.data.turn===call.data.turn && e.data.step===call.data.step &&
    e.data.message?.role==='tool' && e.data.message.toolCallId===callId &&
    e.data.message.source?.kind==='tool' && e.data.message.source.callId===callId)
  const message = results[0]?.data.message
  if (results.length!==1 || !Array.isArray(message?.content) || !message.content.length ||
      message.content.some(x=>x.type!=='text'||typeof x.text!=='string')) throw Error('No matching text receipt')
  const text=Array.from(message.content.map(x=>x.text).join('\n'))
  if(offset>text.length)throw Error('Receipt offset is out of range')
  const end=Math.min(text.length,offset+2048)
  return {callId,offset,content:text.slice(offset,end).join(''),nextOffset:end<text.length?end:null,
    historical:true,originalToolError:Boolean(message.isError)}
}
