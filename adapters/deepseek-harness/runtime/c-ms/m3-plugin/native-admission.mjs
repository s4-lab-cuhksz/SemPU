// Load before the actor CLI. Team fork, fresh, workflow and nested local workers
// converge on the same createAgent method. DSH resumes existing sessions separately.
import {registerHooks} from 'node:module'
import {createHash} from 'node:crypto'
import {readFileSync} from 'node:fs'
import {pathToFileURL} from 'node:url'
import {sandboxRequest} from './sandbox-client.mjs'

const url = pathToFileURL('/installed-agent/dsh-cli/node_modules/@deepseek-ai/dsh-agent-loop/lib/index.js')
const expected = 'cf57e3ecd487ac5c2553455aaa5cef2c6fb41e6bd61be5aa455675d1d7193033'
const symbol = Symbol.for('dsh-sp.native-branch-admission.v1')
Object.defineProperty(globalThis,symbol,{value:async options=>{
  const parent = options.parentAgent?.id ?? options.meta?.parentSession
  if (parent == null) return
  throw Error('Native child creation is disabled in the semantic EU registration')
}})
let attached = false
const hook = registerHooks({load(target,context,next){
  if (target !== url.href) return next(target,context)
  const bytes = readFileSync(url)
  const source = bytes.toString('utf8')
  const anchor = 'async createAgent(ownerCtx, options) {'
  if (createHash('sha256').update(bytes).digest('hex') !== expected || source.split(anchor).length !== 2)
    throw Error('Unsupported native DSH create boundary')
  attached = true
  return {format:'module',shortCircuit:true,source:source.replace(anchor,
    anchor+"\n    await globalThis[Symbol.for('dsh-sp.native-branch-admission.v1')](options);")}
}})
await import(url.href)
hook.deregister()
if (!attached) throw Error('Branch limit not installed before DSH startup')
