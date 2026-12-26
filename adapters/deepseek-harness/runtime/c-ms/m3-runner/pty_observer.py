"""Observe one literal interactive Bash line through EOF in two fresh PTYs."""
import errno
import json
import os
import pty
import re
import secrets
import select
import signal
import sys
import tempfile
import time
from pathlib import Path


def observe(line, terminator):
    marker = ("ready-" + secrets.token_hex(12) + "> ").encode()
    with tempfile.TemporaryDirectory() as folder:
        rc = Path(folder) / "rc"
        rc.write_text("PS1='" + marker.decode() + "'\nHISTFILE=/dev/null\n")
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(folder)
            os.execve("/bin/bash", ["bash", "--noprofile", "--rcfile", str(rc), "-i"],
                      dict(HOME=folder, TERM="dumb", LC_ALL="C", HISTFILE="/dev/null", PATH="/usr/bin:/bin"))
        try:
            buf = bytearray()
            sent = False
            end = time.monotonic() + 2.0
            while time.monotonic() < end and len(buf) <= 16384:
                if not select.select([fd], [], [], max(0, end - time.monotonic()))[0]:
                    break
                try:
                    chunk = os.read(fd, 1024)
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    chunk = b""
                if not chunk:
                    if sent:
                        return bytes(buf)
                    break
                buf.extend(chunk)
                if not sent and buf.endswith(marker):
                    buf.clear()
                    os.write(fd, line.encode("ascii") + terminator)
                    sent = True
            return None
        finally:
            os.close(fd)
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(pid, 0)


def main():
    line = json.load(sys.stdin)["line"]
    if not isinstance(line, str) or not re.fullmatch(r"[a-zA-Z]{1,32}(?: [0-9]{1,3})?", line):
        raise ValueError("Only one literal shell word with an optional numeric argument is supported")
    a, b = observe(line, b"\r"), observe(line, b"\r")
    if a is None or a != b:
        result = dict(status="inconclusive", reason="No reproducible EOF transcript in the two independent sessions")
    elif b"\r" in a.replace(b"\r\n", b"") or any(c < 32 and c not in (10, 13) for c in a):
        result = dict(status="inconclusive", reason="An additional terminal normalization rule is needed")
    else:
        control = observe(line, b"")
        result = dict(status="observed", result=a.replace(b"\r\n", b"\n").decode("ascii"),
                      rawHex=a.hex(), repetitions=2, omittedReachedEof=control is not None)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
