"""One versioned adapter. The observer launcher and quota accountant pin the same program."""
from pathlib import Path
import hashlib
import importlib.util
import shutil
import sys
import types

HERE=Path(__file__).resolve().parent
def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    mod=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

admitted=load("registered_output_host",HERE.parent/"output-witness-admission/run_cell.py")
parent=admitted.parent
replace=parent.replace
terminal=(parent.HERE/"terminal.py").read_text()
terminal=replace(terminal,"def validate(profile):",(HERE/"readline_tab.py").read_text()+"\n\ndef validate(profile):")
terminal=replace(terminal,'        if keys == ["C-d"]:', '''        if "Tab" in keys:
            data = admitted_tab(prompt, keys)
        elif keys == ["C-d"]:''')
terminal=replace(terminal,'            data = cmd.encode("ascii")', '''            if words[0]=="printf" and len(words)>1 and words[1].startswith("-"):
                raise ValueError("printf options are not supported")
            data = cmd.encode("ascii")''')

def with_observer(module, expression):
    file=Path(module.__file__)
    updated=replace(file.read_text(),expression,"FROZEN_OBSERVER")
    clone=types.ModuleType(module.__name__+"_tab")
    clone.__file__=str(file)
    clone.FROZEN_OBSERVER=terminal
    exec(compile(updated,str(file),"exec"),clone.__dict__)
    return clone

actor=with_observer(parent,'(HERE/"terminal.py").read_text()')
admission=with_observer(admitted,'(parent.HERE/"terminal.py").read_text()')
broker_class=actor.broker_class
shared_resources=admission.shared_resources

def stage(dest):
    files=admitted.stage(dest)
    d=dest/"m3-runner"
    (d/"output-witness-terminal.py").write_text(terminal)
    shutil.copyfile(__file__,d/"tab-host.py")
    for f in (d/"output-witness-terminal.py",d/"tab-host.py"):
        files[f.relative_to(dest).as_posix()]=hashlib.sha256(f.read_bytes()).hexdigest()
    return files

if __name__=="__main__":
    sys.path[:0]=[str(HERE.parent/"release59"),str(HERE.parent/"m3-eval")]
    from public_units import register
    import official
    register(official,sys.argv[sys.argv.index("--task")+1])
    host=parent.base.frontier.previous.base
    host.shared_resources=shared_resources
    host.safe_runtime=stage
    host.ContractProbeBroker=broker_class()
    raise SystemExit(parent.base.frontier.offer.fixed.r7.r6.r5.r4.r2.old.main())
