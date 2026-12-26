"""Local-only HTTP/UDS forwarding. The solver never sees the budget gateway URL or its secrets."""
from contextlib import contextmanager
import gzip
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import socket
import socketserver
import threading
import time
from urllib.parse import urlsplit
import uuid


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=3700)
        self.path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = False
    block_on_close = True


def endpoint(url):
    value = urlsplit(url)
    if (value.scheme != "http" or value.username or value.password or value.query or value.fragment or
            not value.hostname or not ipaddress.ip_address(value.hostname).is_loopback or not value.port):
        raise ValueError("The metering endpoint must be an explicitly ported loopback HTTP base")
    return value


def canon(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,
                                    separators=(",",":")).encode()).hexdigest()


from control_wire import project_control
from control_stream import stream as relay_control


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *_):
        pass

    def do_POST(self):
        if self.path != "/anthropic/v1/messages":
            self.send_error(404)
            return
        try:
            size = int(self.headers.get("Content-Length",""))
            if size < 1 or size > 64 * 1024**2:
                raise ValueError("invalid request length")
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError("short request")
            body = json.loads(raw)
            raw = project_control(raw, body)
        except (ValueError, OSError):
            self.send_error(400)
            return
        s = self.server
        headers = {"Content-Type":"application/json","anthropic-version":self.headers.get("anthropic-version","2023-06-01")}
        for k in ("anthropic-beta","x-m3-role","x-m3-origin","x-m3-request-kind","x-semserve-role"):
            if self.headers.get(k):
                headers[k] = self.headers[k]
        row = {"id":uuid.uuid4().hex,"start_ns":time.monotonic_ns(),"body_sha256":hashlib.sha256(raw).hexdigest(),
               "model":body.get("model"),"thinking":body.get("thinking"),"stream":body.get("stream",False),
               "max_tokens":body.get("max_tokens"),"messages_sha256":canon(body.get("messages")),
               "tools_sha256":canon(body.get("tools",[])),"system_sha256":canon(body.get("system")),
               "role_header":headers.get("x-m3-role",headers.get("x-semserve-role"))}
        if s.logs:
            # Only the controlled host sees these files; request headers are never persisted.
            with gzip.open(s.logs / (row["id"]+".json.gz"),"wb",compresslevel=2) as f:
                f.write(raw)
        conn = None
        responding = False
        try:
            conn, path = s.connector()
            conn.request("POST",path,body=raw,headers=headers)
            result = conn.getresponse()
            row["status"] = result.status
            repair = (result.status==200 and s.logs and body.get("stream") is True
                      and any(t.get("name")=="sp_decide_offer" for t in body.get("tools",[]))
                      and result.getheader("Content-Type","").lower().startswith("text/event-stream")
                      and (result.getheader("Content-Encoding") or "identity").lower()=="identity")
            self.send_response(result.status)
            for k in ("Content-Type","Content-Length","Content-Encoding","x-request-id","request-id","retry-after"):
                if result.getheader(k) is not None and not (repair and k=="Content-Length"):
                    self.send_header(k,result.getheader(k))
            self.send_header("Connection","close")
            self.end_headers()
            responding = True
            if repair:
                relay_control(result,self.wfile,s.logs,row["id"])
                row["transport_complete"] = True
                return
            while True:
                block = result.read1(65536)
                if not block:
                    break
                self.wfile.write(block)
                self.wfile.flush()
            row["transport_complete"] = True
        except (OSError,http.client.HTTPException) as e:
            row["transport_complete"] = False
            row["error_type"] = type(e).__name__
            if not responding:
                try:
                    self.send_error(502,"Local metering relay unavailable")
                except OSError:
                    pass
        finally:
            if conn:
                conn.close()
            row["end_ns"] = time.monotonic_ns()
            if s.logs:
                with s.log_lock,(s.logs / "requests.jsonl").open("a",encoding="utf8") as f:
                    f.write(json.dumps(row,ensure_ascii=False)+"\n")


@contextmanager
def serve(server, connector, logs=None):
    server.connector = connector
    server.logs = Path(logs) if logs else None
    if server.logs:
        server.logs.mkdir(mode=0o700)
    server.log_lock = threading.Lock()
    thread = threading.Thread(target=server.serve_forever,daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def host_relay(socket_path, gateway, evidence):
    dest = endpoint(gateway)
    server = UnixServer(str(socket_path),Handler)
    os.chmod(socket_path,0o600)
    return serve(server,lambda:(http.client.HTTPConnection(dest.hostname,dest.port,timeout=3700),
                                dest.path.rstrip("/")+"/v1/messages"),evidence)


def solver_relay(socket_path):
    server = ThreadingHTTPServer(("127.0.0.1",0),Handler)
    return serve(server,lambda:(UnixHTTP(socket_path),"/anthropic/v1/messages"))
