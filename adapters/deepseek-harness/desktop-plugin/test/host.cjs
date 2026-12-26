// Isolated test using the installed desktop host, no renderer or account state.
const fs=require('node:fs'),{join}=require('node:path'),{spawn}=require('node:child_process')
const {tmpdir}=require('node:os')
const assert=require('node:assert/strict')
const app=process.env.SEMPU_APP||join(process.env.LOCALAPPDATA,'Programs','DeepSeek Harness')
const runtime=join(app,'resources','app.asar','dsh')
const exe=join(app,'DeepSeek Harness.exe')
const pkg='dsh-plugin-sempu'
const src=fs.realpathSync(process.env.SEMPU_TEST_PACKAGE||join(__dirname,'..','dist','SemPU-Desktop'))
const dir=p=>(fs.mkdirSync(p,{recursive:true}),p)
const write=(p,v)=>fs.writeFileSync(p,typeof v==='string'?v:JSON.stringify(v))
async function test(inspect,discovery=false){
 const fixture=discovery&&process.env.SEMPU_DISPATCH_FIXTURE
 const h=fs.mkdtempSync(join(tmpdir(),'sp-desktop-'))
 const home=dir(join(h,'.dsh')),p=dir(join(home,'profiles','desktop'))
 const ws=dir(join(h,'ws')),obs=dir(join(p,'node_modules','desktop-observer'))
 const report=join(h,'report.json')
 const bundles=['@deepseek-ai/dsh-base','@deepseek-ai/dsh-web-app']
 const dependencies={'desktop-observer':'file:./test-observer'}
 if(!inspect){
    fs.cpSync(src,join(p,'node_modules',pkg),{recursive:true})
    if(!discovery||!process.argv.includes('--require-plan')){
      const patch=join(p,'node_modules',pkg,'cordis.patch.yml')
      write(patch,fs.readFileSync(patch,'utf8').replace('requirePlan: true','requirePlan: false'))
    }
    if(!discovery){
      const patch=join(p,'node_modules',pkg,'cordis.patch.yml')
      write(patch,fs.readFileSync(patch,'utf8').replace('controlMode: independent','controlMode: manual'))
    }
    bundles.push(pkg)
    dependencies[pkg]='file:./node_modules/'+pkg
 }
 fs.copyFileSync(join(__dirname,discovery?'discovery.mjs':'observer.mjs'),join(obs,'index.js'))
 if(discovery&&process.argv.includes('--require-plan')){
   const patch=join(p,'node_modules',pkg,'cordis.patch.yml')
   write(patch,fs.readFileSync(patch,'utf8').replace('requirePlan: false','requirePlan: true'))
   write(join(obs,'mandatory.test'),'enabled')
   if(process.argv.includes('--scope-repair'))write(join(obs,'scope.test'),'enabled')
   if(process.argv.includes('--single-expansion')){
     write(patch,fs.readFileSync(patch,'utf8').replace('maxExpansions: 2','maxExpansions: 1'))
     write(join(obs,'single.test'),'enabled')
   }
 }
 if(fixture){
   for(const file of ['TASK.md','check.py'])fs.copyFileSync(join(fixture,'DispatchDesk',file),join(ws,file))
   write(join(obs,'reference.json'),Object.fromEntries(['stock','routes','dispatch'].map(k=>
      [k,fs.readFileSync(join(fixture,'validation',k+'.py'),'utf8')])))
 }
 write(join(obs,'package.json'),{name:'desktop-observer',type:'module',version:'1.0.0',exports:'./index.js',dsh:{bundle:{patch:'./cordis.patch.yml'}}})
 write(join(obs,'cordis.patch.yml'),'- insert:\n    - id: desktop-observer\n      name: desktop-observer\n')
 fs.cpSync(obs,join(p,'test-observer'),{recursive:true})
 bundles.push('desktop-observer')
 write(join(p,'package.json'),{name:'dsh-profile-desktop',private:true,dependencies,dsh:{profile:{bundles}}})
 write(join(p,'cordis.yml'),'[]\n')
 write(join(p,'cordis.patch.yml'),[{id:'desktop-product-telemetry',disabled:true},{id:'product-analytics',disabled:true}])
 const env={}
 for(const k of ['SystemRoot','WINDIR','ComSpec','PATH','PATHEXT','ProgramFiles','ProgramFiles(x86)','PROCESSOR_ARCHITECTURE','NUMBER_OF_PROCESSORS','OS','SystemDrive','USERNAME'])if(process.env[k])env[k]=process.env[k]
 Object.assign(env,{ELECTRON_RUN_AS_NODE:'1',DSH_HOME:home,HOME:h,USERPROFILE:h,APPDATA:dir(join(h,'roaming')),LOCALAPPDATA:dir(join(h,'local')),TEMP:dir(join(h,'temp')),TMP:join(h,'temp'),SP_CWD:ws,SP_REPORT:report,SP_CHECK:inspect?'inspect':'run',SP_SOURCE:src,NO_COLOR:'1',CI:'1',DEEPSEEK_BASE_URL:'http://127.0.0.1:1'})
 if(!fixture){
   write(join(ws,'interface.txt'),'Build independent alpha and beta modules.\n')
   write(join(ws,'requirements.txt'),'Each module must export its own name.\n')
 }
 const host=join(runtime,'node_modules','@deepseek-ai','dsh-desktop-host','lib','index.js')
 const payload=join(app,'resources','runtime','primary-runtime')
 const pnpm=join(payload,'dependencies','pnpm','bin','pnpm.cjs')
 const bin=join(payload,'dependencies','node','bin')
 env.npm_config_offline='true'
 const child=spawn(exe,['--expose-internals',host,runtime,p,payload,pnpm,bin],{cwd:ws,env,windowsHide:true,stdio:['ignore','pipe','pipe','ipc']})
 let output='',ended=false,fatal=false
 child.stdout.on('data',v=>output+=v);child.stderr.on('data',v=>output+=v)
 child.on('message',m=>{if(m.type==='ready')write(report+'.ready','ok');if(m.type==='fatal')fatal=true})
 const done=new Promise(resolve=>child.on('exit',code=>{ended=true;resolve(code)}))
 const start=Date.now()
 while(!ended&&!fatal&&!fs.existsSync(report)&&Date.now()-start<35000)await new Promise(r=>setTimeout(r,150))
 if(child.connected)child.send({type:'shutdown'},()=>{})
 const kill=setTimeout(()=>{if(!ended)child.kill()},3000)
 const code=await done;clearTimeout(kill)
 console.log(h)
 console.log(output.replace(/https?:\/\/\S+/gi,'<local>').slice(0,790))
 assert.ok(fs.existsSync(report),'Desktop probe did not complete')
 const data=JSON.parse(fs.readFileSync(report))
 console.log(JSON.stringify(data))
 if(process.env.SEMPU_TEST_LOG)fs.appendFileSync(process.env.SEMPU_TEST_LOG,JSON.stringify(data)+'\n')
 assert.equal(data.error,undefined)
 assert.equal(data.success,true)
 assert.equal(code,0)
}
;(async()=>{
 if(!process.argv.includes('--discovery-only')){
   if(!process.argv.includes('--run-only'))await test(true)
   await test(false)
 }
 await test(false,true)
})().catch(e=>{console.error(e.message);process.exitCode=1})
