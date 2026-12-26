"""Split kernel-backed reads at byte boundaries and count queued tails at the target delimiter."""
import array
import fcntl
import json
import os
from pathlib import Path
import runpy
import stat
import sys
import termios

marker=bytes.fromhex(sys.argv[1])
parent=os.getpid()
original=os.read
rolling={}
events=[]
reads=0


def observed(fd,count):
    global reads
    if os.getpid()!=parent or fd<3 or count<=0:
        return original(fd,count)
    mode=os.fstat(fd).st_mode
    if not (os.isatty(fd) or stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)):
        return original(fd,count)
    data=original(fd,1)
    reads+=1
    key=(fd,os.fstat(fd).st_ino)
    if not data:
        rolling.pop(key,None)
        return data
    rolling[key]=(rolling.get(key,b"")+data)[-len(marker):]
    if rolling[key]==marker and len(events)<32:
        queued=array.array("i",[0])
        try:
            fcntl.ioctl(fd,termios.FIONREAD,queued,True)
            events.append(queued[0])
        except OSError:
            pass
    return data


os.read=observed
sys.argv=sys.argv[2:]
sys.path[0]=os.getcwd()
try:
    runpy.run_path(sys.argv[0],run_name="__main__")
finally:
    if os.getpid()==parent:
        Path("/tmp/probe/marker-reads.json").write_text(json.dumps(dict(reads=reads,queuedAtMarker=events)))
