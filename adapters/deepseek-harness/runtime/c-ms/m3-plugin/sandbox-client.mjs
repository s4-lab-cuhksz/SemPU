import {createConnection} from 'node:net'

/** Newline-framed JSON over the trusted Host's private local Unix socket. */
export function sandboxRequest(socketPath,request,{signal,timeoutMs=70000}={}) {
  return new Promise((resolve,reject)=>{
    signal?.throwIfAborted()
    const socket=createConnection({path:socketPath})
    let data='',size=0
    const fail=error=>{ socket.destroy();reject(error) }
    const abort=()=>fail(new Error('M2 sandbox call was interrupted'))
    signal?.addEventListener('abort',abort,{once:true})
    socket.setTimeout(timeoutMs,()=>fail(new Error('M2 sandbox request timed out')))
    socket.setEncoding('utf8')
    socket.once('connect',()=>socket.write(JSON.stringify(request)+'\n'))
    socket.on('data',chunk=>{
      size+=Buffer.byteLength(chunk)
      if (size>7*1024*1024) return fail(new Error('M2 broker reply too large'))
      data+=chunk
      const end=data.indexOf('\n')
      if (end<0) return
      try {
        const reply=JSON.parse(data.slice(0,end))
        if (reply.ok!==true) throw new Error(reply.error || 'M2 worker refused the request')
        socket.destroy()
        resolve(reply)
      } catch (e) { fail(e) }
    })
    socket.on('error',fail)
    socket.once('close',()=>{
      signal?.removeEventListener('abort',abort)
      reject(new Error('M2 broker connection closed before a reply'))
    })
  })
}
