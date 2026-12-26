"""Stage output-backed expectation repair and a same-input, marker-aligned delivery challenge."""
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from types import FunctionType

HERE=Path(__file__).resolve().parent
def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
base=load("frozen_syntax_actor",HERE.parent/"frontier-syntax-recovery/run_cell.py")
action=base.parent.previous.old
replace=action.replace


def broker_class():
    previous=base.parent.broker_class()
    method=next(c.__dict__["request"] for c in previous.__mro__ if c.__name__=="ContractProbeBroker")
    driver=method.__globals__["DRIVER"]
    reader=(HERE/"marker_reads.py").read_text()
    def run_split(broker,req,marker):
        argv='"-B", "-c", '+repr(reader)+', '+repr(marker.encode().hex())+', "run_all.py"'
        src=replace(driver,'"-B", "run_all.py"',argv)
        src=replace(src,'return {"exitCode": 0, "actual": actual}',
            'return {"exitCode": 0, "actual": actual, "readEvidence":json.loads((base/"marker-reads.json").read_bytes())}')
        fn=FunctionType(method.__code__,dict(method.__globals__,DRIVER=src),method.__name__,method.__defaults__,method.__closure__)
        return fn(broker,req)
    class OutputBroker(previous):
        def request(self,req):
            if isinstance(req,dict) and req.get("readSchedule")=="marker-cut":
                msg=dict(req)
                del msg["readSchedule"]
                marker=msg.pop("marker",None)
                if not isinstance(marker,str) or not re.fullmatch(r"[a-zA-Z0-9 _:>.-]{2,36}",marker) or msg.get("op")!="probe":
                    raise ValueError("Invalid bounded delimiter")
                return run_split(self,msg,marker)
            if not isinstance(req,dict) or req.get("op")!="observe-public-output":
                return super().request(req)
            if set(req)!={"op","branchId","profile"} or req["branchId"]!="root-contract-probe":
                raise ValueError("Invalid output observation")
            data=json.dumps(req["profile"])
            if len(data)>8192:
                raise ValueError("Oversized observation")
            with self.locks[self.root_id]:
                self.output_calls=getattr(self,"output_calls",0)+1
                if self.output_calls>12:
                    return dict(ok=True,status="inconclusive",reason="Observation limit reached")
                cmd=["docker","run","--pull=never","--rm","-i","--init","--network=none","--read-only","--cap-drop=ALL",
                     "--security-opt=no-new-privileges","--ipc=private","--pids-limit=48","--cpus=1","--memory=128m",
                     "--log-driver=none","--user","65532:65532","--tmpfs","/tmp:rw,noexec,nosuid,nodev,mode=1777,size=16m",
                     "--entrypoint","python3",self.image,"-I","-B","-c",(HERE/"terminal.py").read_text()]
                run=subprocess.run(cmd,input=data,text=True,capture_output=True,timeout=30)
                out=json.loads(run.stdout) if run.returncode==0 else dict(status="inconclusive",reason="Observer failed")
                with self.audit_lock:
                    self.audit.append(dict(op=req["op"],network="none",bindMounts=[],status=out["status"]))
                return dict(ok=True,**out)
    return OutputBroker


def stage(dest):
    base.stage(dest)
    plugin=dest/"m3-plugin"
    def edit(file,old,new):
        p=plugin/file
        p.write_text(replace(p.read_text(),old,new))
    for file in ("terminal.py","marker_reads.py","run_cell.py"):
        shutil.copyfile(HERE/file,dest/"m3-runner"/("output-witness-"+file))
    shutil.copyfile(HERE/"output-proof.js",plugin/"output-proof.js")
    meta=plugin/"package.json"
    pkg=json.loads(meta.read_bytes());pkg["files"].append("output-proof.js")
    meta.write_text(json.dumps(pkg,indent=2)+"\n")
    edit("final-review.js","import {recovery}", "import {profile,operation,markerPlan} from './output-proof.js'\nimport {recovery}")
    edit("final-review.js","  const recover=recovery({state,", """  const sampleFile=join(workspaceRoot,'public_expected.json')
  const terminal=profile(publicText,examples,existsSync(sampleFile)?read(sampleFile):null)
  const recover=recovery({terminal,state,""")
    edit("recovery.js","import {isDeepStrictEqual}", "import {independent} from './output-proof.js'\nimport {isDeepStrictEqual}")
    edit("recovery.js","function recovery({state,","function recovery({terminal,state,")
    edit("field-flow.js","    const row=all(c).items.find(x=>x.path===args.path && x.status==='failed')",
         """    if(result.status==='disputes-frozen' && typeof result.result==='string') {
      result.status='inconclusive'
      result.reason='The expression is a proposed string. Measure the emitted value independently before revising it.'
    }
    const row=all(c).items.find(x=>x.path===args.path && x.status==='failed')""")
    edit("recovery.js","      if(result.status==='inconclusive'", """      if(role==='marker') return {status:'supports-frozen',reason:'An independent producer and measured pending bytes confirm the suffix. Diagnose the lost output, edit, then replay.'}
      const field=items.find(f=>f.path===args.path && f.status==='failed')
      if(terminal && typeof field?.expected==='string' && (args.claim??'value')==='value') {
        proof=await independent({p:terminal,c,old,args,field,probe,persist,signal,sourceDigest})
        if(proof.status==='inconclusive') return {...proof,certified:false,next:'The independent observer cannot certify this action. Preserve the frozen expectation.'}
      } else if(result.status==='inconclusive'""")
    edit("recovery.js","      const revised=revision(", """      if(typeof proof.result==='string' && proof.source!=='observed-public-output' && proof.source!=='isolated-public-pty') {
        return {status:'inconclusive',certified:false,reason:'String output revision requires an independent output observation.'}
      }
      const revised=revision(""")
    edit("recovery.js","(proof.source!=='isolated-public-pty' && !proof.inputPointers?.length)",
         "(!['observed-public-output','isolated-public-pty'].includes(proof.source) && !proof.inputPointers?.length)")
    edit("contract-probe.js","import {withoutAction,boundaryRun}", "import {measure} from './output-proof.js'\nimport {withoutAction,boundaryRun}")
    edit("contract-probe.js","  return {checkOmission,", """  return {checkOmission,
    observeOutput(profile,signal){return request(config.brokerSocket,{op:'observe-public-output',branchId:'root-contract-probe',profile},{signal})},
    async marker(p,reference,signal){
      const digest=sourceDigest(), attemptId=randomUUID()
      const split=await request(config.brokerSocket,{branchId:'root-contract-probe',op:'probe',sourceDigest:digest,
        input:p.input,readSchedule:'marker-cut',marker:p.marker},{signal})
      if(sourceDigest()!==digest || split.sourceDigest!==digest) throw Error('Source changed during marker replay')
      const observation=measure(p,split,reference)
      const r={spec:p.spec,attemptId,probeId:attemptId,sourceDigest:digest,caseSha256:hash(JSON.stringify(p.spec)),
        status:!observation.demonstrated?'inconclusive':observation.retained?'passed':'failed',
        checks:[{path:'/retainedTail',expected:true,actual:observation.retained,present:true,passed:observation.retained}],
        boundaryEvidence:observation}
      once(join(dir,attemptId+'.json'),r)
      return r
    },""")
    edit("final-review.js","receipt=prior?await replay", "receipt=c.markerPlan?await probe.marker(c.markerPlan,c.reference,signal):prior?await replay")
    edit("final-review.js","      flow.completeReplay(sourceDigest())", """      let marker=null
      if(terminal){
        let c=state.cases.marker
        if(!c){
          const plan=markerPlan(terminal)
          if(plan){
            const reference=await probe.observeOutput(operation(terminal,plan.input),signal)
            c=state.cases.marker=entry(plan.spec,{markerPlan:plan,reference})
            persist({event:'marker-tail-plan',caseSha256:hash(JSON.stringify(plan.spec)),referenceStatus:reference.status})
          }
        }
        if(c) marker=await execute(c,()=>probe.marker(c.markerPlan,c.reference,signal),signal)
      }
      flow.completeReplay(sourceDigest())""")
    edit("final-review.js","return {primary,edge,...(challenge?", """return {primary,edge,...(marker?{markerTail:marker,
        markerAction:marker.status==='failed'?'Pending bytes were measured after the delimiter. Use sp_review_fields and sp_diagnose_case on markerTail.caseId, edit the reader, then sp_verify_root will replay the same input.':null}:{}),...(challenge?""")
    edit("final-review.js","    const pending=recover.open()", """    const mc=state.cases.marker
    if(mc && (last(mc)?.status!=='passed'||last(mc)?.sourceDigest!==sourceDigest())) return {status:'parent-verification-required',
      role:'marker',certified:false,case:describe(mc),next:'Check the frozen delimiter/suffix result, diagnose its failed field, edit and replay with sp_verify_root.'}
    const pending=recover.open()""")
    return {p.relative_to(dest).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in dest.rglob("*") if p.is_file()}


if __name__=="__main__":
    sys.path[:0]=[str(HERE.parent/"release59"),str(HERE.parent/"m3-eval")]
    from public_units import register
    import official
    task=sys.argv[sys.argv.index("--task")+1]
    register(official,task)
    base.frontier.previous.base.safe_runtime=stage
    base.frontier.previous.base.ContractProbeBroker=broker_class()
    raise SystemExit(base.frontier.offer.fixed.r7.r6.r5.r4.r2.old.main())
