import {lstatSync, realpathSync, readFileSync} from 'node:fs'
import {join, relative, sep} from 'node:path'
import {inside} from './core/host-evidence.js'
import {createHash} from 'node:crypto'
import {ensure} from './core/execution-unit.mjs'

// The wire format is always relative POSIX names. Keep absolute host paths local.
export function checked(root,name) {
  ensure(typeof name==='string'&&name.length<=256&&name.split('/').every(p=>
    /^[a-zA-Z0-9_-][a-zA-Z0-9_.-]*$/.test(p)&&!p.endsWith('.')&&
    !/^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)/i.test(p)), 'Unsafe or unsupported path')
  let here=root
  for(const part of name.split('/')){
    here=join(here,part)
    ensure(inside(root,here)&&here!==root,'Path outside workspace')
    const stat=lstatSync(here,{throwIfNoEntry:false})
    if(!stat)continue
    ensure(!stat.isSymbolicLink()&&realpathSync(here)===here,'Linked or noncanonical path')
    if(here===join(root,name)){
      ensure(stat.isFile()&&stat.nlink===1&&stat.size<=32768,'Expected a small regular file')
    }else ensure(stat.isDirectory(),'Invalid parent directory')
  }
  return here
}
export function content(root,name){
  const file=checked(root,name)
  if(!lstatSync(file,{throwIfNoEntry:false}))return undefined
  const bytes=readFileSync(file)
  const text=bytes.toString('utf8')
  ensure(!text.includes('\0')&&Buffer.from(text).equals(bytes),'Must be a UTF-8 text file')
  return text
}

// Accept only complete, unredacted reads returned by DSH. Never widen a partial read.
export function observed(root,event) {
  const {message,meta}=event.data
  if(!Array.isArray(meta?.lines)||!meta.lines.length||typeof meta.path!=='string')return
  const name=relative(root,meta.path).split(sep).join('/')
  const text=content(root,name)
  if(!text?.trim()||Buffer.byteLength(text)>16384)return
  const lines=text.replace(/\r\n/g,'\n').replace(/\n$/,'').split('\n')
  const rendered=message.content.filter(c=>c.type==='text').map(c=>c.text).join('\n')
  if(lines.length!==meta.lines.length||lines.some((s,i)=>meta.lines[i].number!==i+1||
    meta.lines[i].text!==s||!rendered.includes('\n'+(i+1)+': '+s+'\n')))return
  return {path:name,text,seq:event.seq,hash:createHash('sha256').update(text).digest('hex')}
}

export function capture(root,items,reads) {
  const known=new Map(reads.map(row=>[row.id,row]))
  const base=new Map()
  for(const item of items){
    ensure(/^[a-zA-Z][a-zA-Z0-9_-]{0,47}$/.test(item.id)&&!Object.hasOwn(Object.prototype,item.id),'Invalid item ID')
    ensure(Array.isArray(item.writes)&&item.writes.length,'Invalid component write set')
    ensure(Array.isArray(item.evidenceIds)&&item.evidenceIds.length>0,'Cite a verified read')
    const authorized=new Set()
    for(const key of item.evidenceIds){
      const read=known.get(key)
      ensure(read&&content(root,read.path)===read.text,'Stale or unknown evidence. Read again.')
      base.set(read.path,read.text)
      authorized.add(read.path)
    }
    for(const path of item.writes){
      const file=checked(root,path)
      if(lstatSync(file,{throwIfNoEntry:false}))ensure(authorized.has(path),'Read and cite existing output '+path+' before modifying it')
      if(!base.has(path))base.set(path,undefined)
    }
  }
  return base
}

export function snapshot(root,base,applied=new Map()){
  const live=new Map()
  for(const [p,prior] of base){
    const current=content(root,p)
    ensure(current===(applied.has(p)?applied.get(p):prior),'Workspace changed: '+p+'. Discard stale work and read again.')
    if(current!==undefined)live.set(p,current)
  }
  return live
}

export function checkOutput(path,text){
  ensure(typeof text==='string'&&text.trim()&&!text.includes('\0')&&Buffer.byteLength(text)<=32768,'Invalid or empty output')
  if(path.toLowerCase().endsWith('.json'))JSON.parse(text)
  ensure(!/^(?:<<<<<<< |=======\s*$|>>>>>>> )/m.test(text),'Unresolved merge markers')
}
