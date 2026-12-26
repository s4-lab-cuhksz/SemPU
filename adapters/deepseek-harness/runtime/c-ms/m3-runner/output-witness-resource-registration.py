"""Register the no-mount PTY observer with the normal per-trial resource accountant."""
from contextlib import contextmanager
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import sys

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("frozen_output_witness", HERE.parent/"output-witness/run_cell.py")
parent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(parent)
host = parent.base.frontier.previous.base
original_resources = host.shared_resources


@contextmanager
def shared_resources(cell, journal):
    with original_resources(cell, journal) as cpus:
        launcher = Path(shutil.which("docker"))
        settings = json.loads((launcher.parent/"settings.json").read_bytes())
        assert settings["cell"] == cell and settings["audit"] == str(journal)
        ordinary = (HERE.parent/"m3-runner/docker_limits.py").read_text()
        assert launcher.read_text() == ordinary
        terminal = (parent.HERE/"terminal.py").read_text()
        image = json.loads((HERE.parent/"freeze.json").read_bytes())["imageId"]
        args = ["run","--pull=never","--rm","-i","--init","--network=none","--read-only","--cap-drop=ALL",
                "--security-opt=no-new-privileges","--ipc=private","--pids-limit=48","--cpus=1","--memory=128m",
                "--log-driver=none","--user","65532:65532","--tmpfs","/tmp:rw,noexec,nosuid,nodev,mode=1777,size=16m",
                "--entrypoint","python3",image,"-I","-B","-c",terminal]
        # Match the complete frozen argv. Other unnamed workers cannot use the observer's slot.
        needle = '    args[1:1]=["--cpuset-cpus"'
        guard = ("    observer = args == "+repr(args)+"\n"
                 "    if observer:\n"
                 "        import uuid\n"
                 "        args[1:1] = ['--name','dsh-output-witness-'+uuid.uuid4().hex]\n")
        updated = parent.replace(ordinary, needle, guard + needle)
        updated = parent.replace(updated, '    if memory!="384m" or not re.fullmatch',
                                 '    if not observer and (memory!="384m" or not re.fullmatch')
        updated = parent.replace(updated, '{32}",target):', '{32}",target)):')
        compile(updated, str(launcher), "exec")
        launcher.write_text(updated)
        yield cpus


def stage(dest):
    frozen = parent.stage(dest)
    path = dest/"m3-runner/output-witness-resource-registration.py"
    shutil.copyfile(__file__, path)
    frozen[path.relative_to(dest).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return frozen


if __name__ == "__main__":
    sys.path[:0] = [str(HERE.parent/"release59"),str(HERE.parent/"m3-eval")]
    from public_units import register
    import official
    register(official, sys.argv[sys.argv.index("--task")+1])
    host.shared_resources = shared_resources
    host.safe_runtime = stage
    host.ContractProbeBroker = parent.broker_class()
    raise SystemExit(parent.base.frontier.offer.fixed.r7.r6.r5.r4.r2.old.main())
