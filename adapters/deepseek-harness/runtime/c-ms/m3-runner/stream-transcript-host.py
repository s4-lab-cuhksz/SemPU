"""Add a public, independent CR/CRLF/EOF witness alongside the existing delimiter check."""
from pathlib import Path
import hashlib
import importlib.util
import shutil
import sys

HERE=Path(__file__).resolve().parent
def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    mod=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

prev=load("frozen_tab_actor",HERE.parent/"tab-witness/run_cell.py")
replace=prev.replace
terminal=replace(prev.terminal,'        if "Tab" in keys:', '''        if keys.count("Enter")>1:
            if len(keys)!=4 or keys[1::2]!=["Enter","Enter"] or "Tab" in keys:
                raise ValueError("unsupported command grouping")
            data=b"".join(validate({"prompt":prompt,"frames":[{"keys":keys[i:i+2],"until":until}]})[1][0][0] for i in (0,2))
        elif "Tab" in keys:''')
terminal=replace(terminal,"            chunks=[]","            chunks=[]\n            raw=[]\n            closed=False")
terminal=replace(terminal,"                    if not block:\n","                    if not block:\n                        closed=True\n")
terminal=replace(terminal,"                chunks.append(bytes(buf)", "                raw.append(buf.hex())\n                chunks.append(bytes(buf)")
terminal=replace(terminal,"            return chunks","            return dict(chunks=chunks,rawHex=raw,closed=closed)")
terminal=replace(terminal,'dict(status="observed",chunks=a,repetitions=2)','dict(status="observed",**a,repetitions=2)')
prev.terminal=terminal
broker_class=prev.with_observer(prev.parent,'(HERE/"terminal.py").read_text()').broker_class
shared_resources=prev.with_observer(prev.admitted,'(parent.HERE/"terminal.py").read_text()').shared_resources

def stage(dest):
    prev.stage(dest)
    plugin=dest/"m3-plugin"
    def edit(name,a,b):
        path=plugin/name
        path.write_text(replace(path.read_text(),a,b))
    import json
    shutil.copyfile(HERE/"transcript.js",plugin/"transcript.js")
    pkg=plugin/"package.json"
    data=json.loads(pkg.read_bytes())
    data["files"].append("transcript.js")
    pkg.write_text(json.dumps(data,indent=2)+"\n")
    edit("final-review.js","import {profile,", "import {streamProfile,planFrames,freezeFrames} from './transcript.js'\nimport {profile,")
    edit("final-review.js","  const recover=recovery(", """  const stream=streamProfile(terminal,publicText,existsSync(sampleFile)?read(sampleFile):null)
  const recover=recovery(""")
    edit("contract-probe.js","    async marker(p,reference,signal){","""    async transcript(spec,delimiter,prior,signal){
      const digest=sourceDigest(),attemptId=randomUUID()
      const run=await request(config.brokerSocket,{op:'probe',branchId:'root-contract-probe',sourceDigest:digest,
        input:spec.input,readSchedule:'marker-cut',marker:delimiter},{signal})
      if(sourceDigest()!==digest || run.sourceDigest!==digest) throw Error('Source changed during fragmented transcript replay')
      const completed=run.exitCode===0 && Object.hasOwn(run,'actual') && run.readEvidence?.reads>1
      const checks=completed?evaluate(spec.assertions,run.actual,config.c049Whole):[]
      const report={spec,attemptId,probeId:prior?.probeId??attemptId,caseSha256:hash(JSON.stringify(spec)),sourceDigest:digest,
        checks,status:!completed?'inconclusive':checks.every(x=>x.passed)?'passed':'failed',
        error:completed?undefined:(run.error??'No fragmented CLI output'),boundaryEvidence:{reads:run.readEvidence??null}}
      once(join(dir,attemptId+'.json'),report)
      return report
    },
    async marker(p,reference,signal){""")
    edit("final-review.js","try { receipt=c.markerPlan?", "try { receipt=c.streamPlan?await probe.transcript(c.spec,stream.prompt,prior,signal):c.markerPlan?")
    edit("final-review.js","      flow.completeReplay(sourceDigest())","""      let transcript=null
      if(stream){
        let c=state.cases.transcript
        if(!c){
          const plan=planFrames(stream)
          const reference=await probe.observeOutput(operation(stream,plan.input),signal)
          const spec=freezeFrames(stream,plan,reference)
          if(spec) {
            c=state.cases.transcript=entry(spec,{streamPlan:plan,reference})
            persist({event:'transcript-frozen',caseSha256:hash(JSON.stringify(spec)),referenceStatus:reference.status})
          } else {
            transcript={status:'unavailable',reason:reference.reason??'The public reference did not establish all four observations'}
            persist({event:'transcript-reference-unavailable',reason:transcript.reason})
          }
        }
        if(c) transcript=await execute(c,null,signal)
      }
      flow.completeReplay(sourceDigest())""")
    edit("final-review.js","return {primary,edge,...(marker?", """return {...(transcript?{transcript,
        transcriptAction:'Review lone CR, CRLF, the complete final frame before EOF, and the EOF flag separately in assertion order. Use sp_review_fields with transcript.caseId, diagnose and edit the failed field, then sp_verify_root replays the identical case and delimiter tail on the changed source.'}:{}),primary,edge,...(marker?""")
    edit("final-review.js","    const mc=state.cases.marker","""    const tc=state.cases.transcript
    if(stream && (!tc || last(tc)?.status!=='passed' || last(tc)?.sourceDigest!==sourceDigest()))
      return {status:'parent-verification-required',role:'transcript',certified:false,case:tc?describe(tc):null,
        next:'Use sp_verify_root. Resolve discrepancies on the frozen transcript and replay on the final source.'}
    const mc=state.cases.marker""")
    edit("recovery.js","      if(role==='marker')","""      if(role==='transcript') return {status:'supports-frozen',reason:'Two independent public PTYs agreed on the raw bytes, normalized frames and EOF. Diagnose the implementation and replay this frozen input.'}
      if(role==='marker')""")
    host=dest/"m3-runner"
    (host/"output-witness-terminal.py").write_text(terminal)
    shutil.copyfile(__file__,host/"stream-transcript-host.py")
    return {p.relative_to(dest).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in dest.rglob("*") if p.is_file()}

if __name__=="__main__":
    sys.path[:0]=[str(HERE.parent/"release59"),str(HERE.parent/"m3-eval")]
    from public_units import register
    import official
    register(official,sys.argv[sys.argv.index("--task")+1])
    host=prev.parent.base.frontier.previous.base
    host.shared_resources=shared_resources
    host.safe_runtime=stage
    host.ContractProbeBroker=broker_class()
    raise SystemExit(prev.parent.base.frontier.offer.fixed.r7.r6.r5.r4.r2.old.main())
