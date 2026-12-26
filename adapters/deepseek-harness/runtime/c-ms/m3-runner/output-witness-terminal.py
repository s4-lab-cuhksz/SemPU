"""Measure a bounded, public interactive command sequence in a fresh, isolated PTY."""
import errno
import json
import os
from pathlib import Path
import pty
import re
import select
import shlex
import signal
import sys
import tempfile
import time


"""Admit a bounded Tab gesture by examining Bash's edited line before submitting it."""
import subprocess


def admitted_tab(prompt, keys):
    if keys[-1:] != ["Enter"] or keys.count("Tab") != 1 or not 2 <= len(keys) <= 10:
        raise ValueError("unsupported Tab gesture")
    parts = keys[:-1]
    bare = [p for p in parts if p != "Tab"]
    if not all(isinstance(p,str) and re.fullmatch(r"[A-Za-z0-9 '.:_-]{1,96}",p)
               and p not in ("Enter","Backspace","C-u","C-c","C-d") for p in bare):
        raise ValueError("only literal fragments are admitted with Tab")
    allowed = ("echo","printf","true","exit")
    prefix = "".join(parts[:parts.index("Tab")])
    first = re.match(r"^([A-Za-z]+)( |$)",prefix)
    if not first or not any(cmd.startswith(first[1]) for cmd in allowed):
        raise ValueError("unsupported command prefix")
    stroke = b"".join(b"\t" if part=="Tab" else part.encode("ascii") for part in parts)
    if len(stroke)>180:
        raise ValueError("oversized Tab gesture")
    with tempfile.TemporaryDirectory() as home:
        capture = Path(home)/".edited"
        rc = Path(home)/"rc"
        rc.write_text("PS1='"+prompt+"'\nHISTFILE=/dev/null\n"
                      "__observe_buffer() { printf '%s' \"$READLINE_LINE\" > \"$HOME/.edited\"; }\n"
                      "bind -x '\"\\C-x\\C-]\":__observe_buffer'\n")
        env=dict(TERM="dumb",LC_ALL="C",HOME=home,HISTFILE="/dev/null",PATH="/usr/bin:/bin")
        pid,fd=pty.fork()
        if pid==0:
            try:
                os.chdir(home)
                os.execve("/bin/bash",["bash","--noprofile","--rcfile",str(rc),"-i"],env)
            finally:
                os._exit(125)
        try:
            deadline=time.monotonic()+2.5
            buf=b""
            while prompt.encode() not in buf:
                if time.monotonic()>=deadline or len(buf)>8192:
                    raise ValueError("readline did not become ready")
                if select.select([fd],[],[],0.05)[0]:
                    block=os.read(fd,4096)
                    if not block: raise ValueError("readline closed before capture")
                    buf+=block
            # Inspect without Return; only allow a subsequent real execution once validated.
            os.write(fd,stroke+b"\x18\x1d")
            while not capture.exists() or not capture.stat().st_size:
                if time.monotonic()>=deadline: raise ValueError("readline buffer was unavailable")
                time.sleep(0.005)
            edited=capture.read_text("ascii").strip()
        finally:
            os.close(fd)
            try: os.kill(pid,signal.SIGKILL)
            except ProcessLookupError: pass
            os.waitpid(pid,0)
        if not re.fullmatch(r"(?:[A-Za-z0-9_.:-]+|'[A-Za-z0-9 _.:-]*')(?: +(?:[A-Za-z0-9_.:-]+|'[A-Za-z0-9 _.:-]*'))*",edited):
            raise ValueError("expanded line is outside the literal grammar")
        words=shlex.split(edited)
        if words[0] not in allowed:
            # An ambiguous prefix may still be a literal, unresolved command. Confirm it
            # resolves to nothing in the same clean Bash environment before replaying.
            found=subprocess.run(["/bin/bash","--noprofile","--norc","-c",'type -t -- "$1"',"probe",words[0]],
                                 cwd=home,env=env,capture_output=True,timeout=2)
            if words[0]!=first[1] or found.returncode!=1 or found.stdout:
                raise ValueError("completed command is outside the approved set")
        if words[0]=="printf" and len(words)>1 and words[1].startswith("-"):
            raise ValueError("printf options are not supported")
    return stroke+b"\r"


def validate(profile):
    prompt, frames = profile["prompt"], profile["frames"]
    if not re.fullmatch(r"[a-zA-Z0-9 _:>.-]{2,36}", prompt) or not 1 <= len(frames) <= 6:
        raise ValueError("unsupported prompt or frame count")
    operations = []
    for frame in frames:
        keys, until = frame["keys"], frame["until"]
        if until not in (None, prompt) or not isinstance(keys, list):
            raise ValueError("unsupported read boundary")
        if (len(keys)==2 and keys[1]=="Enter" and isinstance(keys[0],str) and
            re.fullmatch(r"sleep 0[.]025; printf '%s%s\\n' '[0-9a-f]{10}' '[0-9a-f]{10}'",keys[0])):
            data=keys[0].encode("ascii")+b"\r"
        elif keys.count("Enter")>1:
            if len(keys)!=4 or keys[1::2]!=["Enter","Enter"] or "Tab" in keys:
                raise ValueError("unsupported command grouping")
            data=b"".join(validate({"prompt":prompt,"frames":[{"keys":keys[i:i+2],"until":until}]})[1][0][0] for i in (0,2))
        elif "Tab" in keys:
            data = admitted_tab(prompt, keys)
        elif keys == ["C-d"]:
            data = b"\x04"
        elif len(keys) == 2 and keys[1] == "Enter" and isinstance(keys[0], str):
            cmd = keys[0]
            if not re.fullmatch(r"[a-zA-Z0-9 '%\\_:.>-]{1,180}", cmd) or ">" in cmd.replace("'","") and "'" not in cmd:
                raise ValueError("unsupported literal command")
            words = shlex.split(cmd)
            # Reconstruct safe literal arguments before admitting the original keystrokes.
            # In particular no shell redirections outside single quotes are accepted.
            if not words or words[0] not in ("echo","printf","true","exit") or not re.fullmatch(
                    r"(?:[a-zA-Z0-9_%:.-]+|'[a-zA-Z0-9 %\\_:>.-]*')(?: +(?:[a-zA-Z0-9_%:.-]+|'[a-zA-Z0-9 %\\_:>.-]*'))*", cmd):
                raise ValueError("unsupported shell operation")
            if words[0]=="printf" and len(words)>1 and words[1].startswith("-"):
                raise ValueError("printf options are not supported")
            data = cmd.encode("ascii") + b"\r"
        else:
            raise ValueError("unsupported action")
        operations.append((data, until))
    return prompt, operations


def observe(prompt, operations):
    with tempfile.TemporaryDirectory() as home:
        rc = Path(home)/"rc"
        rc.write_text("PS1='"+prompt+"'\nHISTFILE=/dev/null\n")
        (Path(home)/".hushlogin").touch()
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(home)
            os.execve("/bin/bash", ["bash","--noprofile","--rcfile",str(rc),"-i"],
                      dict(TERM="dumb",LC_ALL="C",HOME=home,HISTFILE="/dev/null",PATH="/usr/bin:/bin"))
        try:
            chunks=[]
            raw=[]
            closed=False
            for data, until in [(b"",prompt), *operations]:
                if data:
                    os.write(fd,data)
                buf=bytearray()
                deadline=time.monotonic()+1.5
                while len(buf)<16384:
                    seen=until is not None and until.encode() in buf
                    remaining=deadline-time.monotonic()
                    if remaining<=0:
                        raise ValueError("terminal observation timed out")
                    if not select.select([fd],[],[],min(0.12,remaining) if seen else remaining)[0]:
                        if seen:
                            break
                        raise ValueError("unobserved termination")
                    try:
                        block=os.read(fd,4096)
                    except OSError as error:
                        if error.errno!=errno.EIO:
                            raise
                        block=b""
                    if not block:
                        closed=True
                        if until is not None and not seen:
                            raise ValueError("unexpected EOF")
                        break
                    buf.extend(block)
                else:
                    raise ValueError("oversize terminal transcript")
                raw.append(buf.hex())
                chunks.append(bytes(buf).decode("ascii").replace("\r\n","\n").replace("\r",""))
            return dict(chunks=chunks,rawHex=raw,closed=closed)
        finally:
            os.close(fd)
            try:
                os.kill(pid,signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(pid,0)


def main():
    try:
        prompt,ops=validate(json.load(sys.stdin))
        a,b=observe(prompt,ops),observe(prompt,ops)
        result=dict(status="observed",**a,repetitions=2) if a==b else dict(status="inconclusive",reason="reference outputs differ")
    except (ValueError,TypeError,KeyError) as e:
        result=dict(status="inconclusive",reason=str(e))
    print(json.dumps(result))


if __name__=="__main__":
    main()
