"""Observe master reads in one isolated process, preserving ordinary reads unless fault injection is requested."""
import errno
import json
import os
from pathlib import Path
import runpy
import sys

mode, script = sys.argv[1:3]
parent = os.getpid()
original = os.read
events = []
counts = {}
def record(kind, **fields):
    counts[kind] = counts.get(kind, 0) + 1
    if len(events) < 64:
        events.append(dict(kind=kind, **fields))

def watched(fd, n):
    if os.getpid() != parent or n < 1 or not os.isatty(fd):
        return original(fd, n)
    try:
        data = original(fd, n)
    except OSError as exc:
        if exc.errno != errno.EIO:
            record('read-error',errno=exc.errno)
            raise
        record('pty-end-eio')
        if mode == 'fault':
            record('injected-read-error',errno=errno.EBADF)
            raise OSError(errno.EBADF, os.strerror(errno.EBADF)) from None
        raise
    if data:
        record('data',length=len(data))
    else:
        record('empty-read')
        if mode == 'fault':
            record('injected-read-error',errno=errno.EBADF)
            raise OSError(errno.EBADF, os.strerror(errno.EBADF))
    return data

os.read = watched
sys.argv = sys.argv[2:]
sys.path[0] = os.getcwd()
try:
    runpy.run_path(script, run_name='__main__')
finally:
    if os.getpid() == parent:
        Path('/tmp/probe/io-observed.json').write_text(json.dumps(dict(events=events,counts=counts)))
