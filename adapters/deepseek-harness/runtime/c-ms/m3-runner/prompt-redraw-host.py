"""A paired ordinary/fragmented check for intermediate prompts during a single public action."""
import hashlib,importlib.util,json,re,shutil,sys,types
from pathlib import Path
HERE=Path(__file__).resolve().parent
def load(name,p):
    spec=importlib.util.spec_from_file_location(name,p)
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m
prior=load('resolution_parent',HERE.parent/'review-resolution/run_cell.py')
replace=prior.replace
stream=prior.prior.base
tab=stream.prev
observer=replace(stream.terminal,'        if keys.count("Enter")>1:', '''        if (len(keys)==2 and keys[1]=="Enter" and isinstance(keys[0],str) and
            re.fullmatch(r"sleep 0[.]025; printf '%s%s\\\\n' '[0-9a-f]{10}' '[0-9a-f]{10}'",keys[0])):
            data=keys[0].encode("ascii")+b"\\r"
        elif keys.count("Enter")>1:''')
pinned=types.FunctionType(tab.with_observer.__code__,dict(tab.with_observer.__globals__,terminal=observer))
observer_class=pinned(tab.parent,'(HERE/"terminal.py").read_text()').broker_class()
shared_resources=pinned(tab.admitted,'(parent.HERE/"terminal.py").read_text()').shared_resources

def paired_driver(original,marker):
    reader=(HERE.parent/'output-witness/marker_reads.py').read_text()
    src=replace(original,'def run():','def run(case, fragmented, deadline):')
    src=replace(src,'base = Path("/tmp/probe")','base = Path("/tmp/probe" if fragmented else "/tmp/ordinary")')
    src=replace(src,'    case = json.load(sys.stdin)','')
    src=replace(src,'[sys.executable, "-B", "run_all.py",','[sys.executable, "-B"] + (["-c", '+repr(reader)+', '+repr(marker.encode().hex())+'] if fragmented else []) + ["run_all.py",')
    src=replace(src,'timeout=40','timeout=max(0.01,deadline-time.monotonic())')
    src=replace(src,'    print(json.dumps(run(), ensure_ascii=True, allow_nan=False))','''    import time
    case=json.load(sys.stdin)
    deadline=time.monotonic()+40
    ordinary=run(case,False,deadline)
    split=run(case,True,deadline)
    ev=Path("/tmp/probe/marker-reads.json")
    if ev.is_file(): split['readEvidence']=json.loads(ev.read_bytes())
    split['ordinary']=ordinary
    print(json.dumps(split,ensure_ascii=True,allow_nan=False))''')
    return src

def broker_class():
    older=prior.broker_class()
    method=next(c.__dict__['request'] for c in older.__mro__ if c.__name__=='ContractProbeBroker')
    class FrameBroker(older):
        def request(self,req):
            if isinstance(req,dict) and req.get('op')=='observe-public-output':
                return observer_class.request(self,req)
            if not isinstance(req,dict) or req.get('readSchedule')!='completion-pair':
                return super().request(req)
            msg=dict(req)
            marker=msg.pop('marker',None);del msg['readSchedule']
            if msg.get('op')!='probe' or not isinstance(marker,str) or not re.fullmatch('[a-zA-Z0-9 _:>.-]{2,36}',marker):
                raise ValueError('Invalid paired delimiter')
            src=paired_driver(method.__globals__['DRIVER'],marker)
            fn=types.FunctionType(method.__code__,dict(method.__globals__,DRIVER=src),method.__name__,method.__defaults__,method.__closure__)
            return fn(self,msg)
    return FrameBroker

def stage(dest):
    qfile=prior.HERE/'quota-offline.py'
    # Load the already accepted follow-up against its exact original actor.
    q=types.ModuleType('frozen_quota');q.__file__=str(qfile);q.formal=prior
    code=replace(replace(qfile.read_text(),'import run_cell as formal',''),'from trace_accept import OUT','')
    exec(compile(code,str(qfile),'exec'),q.__dict__)
    assert q.stage(dest)==json.loads((HERE.parents[2]/'outputs/dsh-sp-review-resolution-offline-20261127/quota-followup.json').read_bytes())['resolutionSha256']
    plugin=dest/'m3-plugin'
    def edit(name,old,new):
        p=plugin/name;p.write_text(replace(p.read_text(),old,new))
    # The independent reference must actually see the intermediate prompt, the independently
    # identifiable producer output and the final prompt twice before freezing this frame.
    edit('transcript.js','{length:6}','{length:8}')
    edit('transcript.js',"    frame([line('',tags[4]", """    frame(['true','Enter',"sleep 0.025; "+line('',tags[6],tags[7]),'Enter'],p.prompt),
    frame([line('',tags[4]""")
    edit('transcript.js','raw?.length!==4','raw?.length!==5')
    edit('transcript.js',"!raw[3].includes(t[4]+t[5])","""!raw[4].includes(t[4]+t[5])||
    !ref.chunks[3].includes('\\n'+t[6]+t[7]+'\\n'+p.prompt)||!ref.chunks[3].endsWith(p.prompt)||
    ref.chunks[3].split(p.prompt).length<3""")
    edit('transcript.js','[1,2,3].map','[1,2,3,4].map')
    edit('transcript.js','complete frame for each normalization form','complete frames for normalization and for a grouped public action with an intermediate prompt before its final command output')
    edit('contract-probe.js',"input:spec.input,readSchedule:'marker-cut',marker:delimiter","input:spec.input,readSchedule:'completion-pair',marker:delimiter")
    edit('contract-probe.js','const checks=completed?evaluate(spec.assertions,run.actual,config.c049Whole):[]',
        """const ordinaryOk=run.ordinary?.exitCode===0 && Object.hasOwn(run.ordinary,'actual')
      const regular=ordinaryOk?evaluate(spec.assertions,run.ordinary.actual,config.c049Whole):[]
      const split=completed?evaluate(spec.assertions,run.actual,config.c049Whole):[]
      const checks=completed&&ordinaryOk?regular.map((r,i)=>r.passed?split[i]:r):[]""")
    edit('contract-probe.js',"status:!completed?'inconclusive'","status:!completed||!ordinaryOk?'inconclusive'")
    edit('contract-probe.js','boundaryEvidence:{reads:run.readEvidence??null}','boundaryEvidence:{reads:run.readEvidence??null,ordinary:regular,fragmented:split,ordinaryExit:run.ordinary?.exitCode??null}')
    edit('final-review.js','Review lone CR, CRLF, the complete final frame before EOF, and the EOF flag separately in assertion order.',
        'Review each frame under ordinary and fragmented reads. A redraw or intermediate delimiter can precede completion of the same submitted action. Compare the independently observed command output and subsequent ready prompt; check the full frame, EOF and earlier passing fields on the same input after a repair.')
    (dest/'m3-runner/output-witness-terminal.py').write_text(observer)
    shutil.copyfile(__file__,dest/'m3-runner/prompt-redraw-host.py')
    return {p.relative_to(dest).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in dest.rglob('*') if p.is_file()}

if __name__=='__main__':
    sys.path[:0]=[str(HERE.parent/'release59'),str(HERE.parent/'m3-eval')]
    from public_units import register
    import official
    register(official,sys.argv[sys.argv.index('--task')+1])
    host=stream.prev.parent.base.frontier.previous.base
    host.safe_runtime=stage;host.shared_resources=shared_resources;host.ContractProbeBroker=broker_class()
    raise SystemExit(stream.prev.parent.base.frontier.offer.fixed.r7.r6.r5.r4.r2.old.main())
