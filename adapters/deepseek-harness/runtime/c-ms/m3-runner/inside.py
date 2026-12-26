"""Run the frozen DSH CLI once in its isolated network namespace; retain an audit even on failure."""
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

from relay import solver_relay

ROOT = Path("/src")
sys.path.insert(0,str(ROOT))
from prepare_m1 import m0


def find_native_sessions(home):
    import zstandard
    sessions, errors = {}, []
    for p in (home / "sessions").rglob("session.v4.jsonl.zstd"):
        try:
            with p.open("rb") as f,zstandard.ZstdDecompressor().stream_reader(f) as stream:
                rows = [json.loads(line) for line in stream.read().splitlines() if line.strip()]
            if not rows or rows[0].get("id") in sessions:
                raise ValueError("Empty or duplicate session")
            sessions[rows[0]["id"]] = rows
        except (ValueError,KeyError,OSError,zstandard.ZstdError) as e:
            errors.append({"path":str(p.relative_to(home)),"kind":type(e).__name__})
    return sessions,errors


def summarize(home, root_id):
    sessions,errors = find_native_sessions(home)
    out = []
    intervals = []
    for sid,rows in sessions.items():
        parent = rows[0].get("parentSession")
        boundary = next((k+1 for k,r in enumerate(rows) if r["type"]=="session/end-seed"),1)
        own = rows[boundary:]
        def kind(r):
            return r.get("data",{}).get("message",{}).get("source",{}).get("kind")
        calls = [r for r in own if r["type"]=="tool/call"]
        span = []
        for r in own:
            if r["type"]=="turn/start":
                span.append([r.get("time"),None])
            elif r["type"]=="turn/end" and span and span[-1][1] is None:
                span[-1][1]=r.get("time")
        if parent:
            intervals.extend(s for s in span if all(isinstance(t,(int,float)) for t in s) and s[1]>s[0])
        received = [r.get("data",{}) for r in own if r["type"]=="user/message" and
                    r.get("data",{}).get("source",{}).get("kind")=="agent-message"]
        desc = [r["data"] for r in own if r["type"]=="subagent/descriptor"]
        owner="root" if not parent else "unclassified"
        if parent and any("SEMServe M3 WRITABLE HANDOFF" in json.dumps(r.get("data",{})) for r in own
                          if r["type"] in ("user/message","agent/inbox/spliced")):
            owner="sp"
        elif parent and desc:
            owner="native"
        out.append({"session":sid,"parent":parent,"origin":owner,"fork_provider":next((x.get("provider") for x in desc),None),
                    "inherited_event_count":max(0,boundary-2),"own_model_messages":sum(
                        r["type"]=="assistant/message" and kind(r)=="model" for r in own),
                    "own_calls":[{"seq":r.get("seq"),"name":r["data"].get("name"),
                                  "call_id":r["data"].get("callId")} for r in calls],
                    "received_from":[x["source"]["senderSessionId"] for x in received
                                     if x["source"].get("senderSessionId")],
                    "turn_windows_ms":span})
    n,peak=0,0
    for _,delta in sorted((t,d) for s,e in intervals for t,d in ((s,1),(e,-1))):
        n += delta
        peak = max(n,peak)
    return {"root_id":root_id,"root_present":root_id in sessions,"sessions":out,"errors":errors,
            "children":sum(r["parent"] is not None for r in out),"observed_child_turn_peak":peak,
            "closed_turn_windows":all(end is not None for r in out for _,end in r["turn_windows_ms"])}


def main():
    reg=json.loads(Path("/cfg/registration.json").read_text())
    task,arm,deadline=reg["task"],reg["arm"],reg["timeout_seconds"]
    config=reg["plugin"]
    real_image=reg["image"]
    if sorted(x.name for x in Path("/sys/class/net").iterdir())!=["lo"] or Path("/var/run/docker.sock").exists():
        raise RuntimeError("Unexpected network or Docker mount in DSH")
    if real_image!=json.loads((ROOT/"freeze.json").read_text())["imageId"]:
        raise RuntimeError("DSH image differs from freeze")
    base=Path("/trace/pair")
    versions=m0.prepare_pair(base,m0.MODULES,m0.TEMPLATE,"off")
    prompt=Path("/cfg/instruction.md").read_bytes()
    local=base/"user"; local.mkdir()
    spec=importlib.util.spec_from_file_location("m3_profile",ROOT/"m3-plugin/prepare.py")
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with solver_relay("/model-ipc/model.sock") as relay:
        route=f"http://127.0.0.1:{relay.server_port}/anthropic"
        if arm=="B":
            config["criticUrl"]=route+"/v1/messages"
        module.activate(base,Path("/work"),config,arm)
        home=base/("baseline" if arm=="A" else "experimental")
        with (home/"profiles/headless/cordis.patch.yml").open("a") as f:
            f.write("\n- id: subagent\n  config:\n    maxActiveSubagents: 2\n")
        env={"PYTHONDONTWRITEBYTECODE":"1","HOME":str(local),"DSH_HOME":str(home),"PATH":os.environ["PATH"],"LANG":"C.UTF-8","LC_ALL":"C.UTF-8",
             "CI":"1","NO_COLOR":"1","DSH_MODEL":"deepseek-v4-pro","DEEPSEEK_BASE_URL":route,
             "DEEPSEEK_API_KEY":"local-relay-placeholder","SEMSERVE_CRITIC_TOKEN":"local-relay-placeholder"}
        with Path("/trace/cli.jsonl").open("wb") as out,Path("/trace/cli-stderr.log").open("wb") as err:
            p=subprocess.Popen(["node",*(["--import","/src/m3-plugin/native-admission.mjs"] if arm=="B" else []),str(m0.CLI),"--profile","headless","--json","-"],cwd="/work",env=env,
                               stdin=subprocess.PIPE,stdout=out,stderr=err,start_new_session=True)
            timed_out=False
            try:
                p.communicate(prompt,timeout=deadline)
            except subprocess.TimeoutExpired:
                timed_out=True
                os.killpg(p.pid,signal.SIGTERM)
                try: p.wait(12)
                except subprocess.TimeoutExpired:
                    os.killpg(p.pid,signal.SIGKILL)
                    p.wait()
    events=[]
    for line in Path("/trace/cli.jsonl").read_text(errors="replace").splitlines():
        try: events.append(json.loads(line))
        except ValueError: continue
    parent=next((e["sessionId"] for e in events if e.get("type")=="session"),None)
    data={"task":task,"arm":arm,"exit":p.returncode,"timed_out":timed_out,
          "actual_final":any(e.get("type")=="final" for e in events),"network":["lo"],
          "profile":versions,"active_child_limit":2,"native":summarize(home,parent)}
    Path("/trace/host.json").write_text(json.dumps(data,ensure_ascii=False,indent=2))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
