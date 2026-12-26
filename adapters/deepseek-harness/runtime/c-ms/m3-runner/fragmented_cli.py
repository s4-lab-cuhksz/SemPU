"""Bounded short reads at the public Python CLI boundary, only in a disposable test worker."""
import array
import fcntl
import json
import os
from pathlib import Path
import runpy
import stat
import sys
import termios

parent_pid = os.getpid()
read_raw = os.read
counts = {"reads": 0, "forcedSplits": 0}


def read_fragment(fd, count):
    if fd < 3 or count <= 0 or os.getpid() != parent_pid:
        return read_raw(fd, count)
    kind = os.fstat(fd).st_mode
    if not (stat.S_ISFIFO(kind) or stat.S_ISSOCK(kind) or os.isatty(fd)):
        return read_raw(fd, count)
    width = min(count, (3, 7)[counts["reads"] % 2])
    pending = array.array("i", [0])
    try:
        fcntl.ioctl(fd, termios.FIONREAD, pending, True)
    except OSError:
        pending[0] = 0
    data = read_raw(fd, width)
    counts["reads"] += 1
    if len(data) == width < min(count, pending[0]):
        counts["forcedSplits"] += 1
    return data


os.read = read_fragment
sys.argv = sys.argv[1:]
sys.path[0] = os.getcwd()
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
finally:
    if os.getpid() == parent_pid:
        Path("/tmp/probe/fragment-observations.json").write_text(json.dumps(counts))
