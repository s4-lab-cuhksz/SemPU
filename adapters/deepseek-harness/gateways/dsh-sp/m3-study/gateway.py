"""One opaque capability per active cell. Solver and Critic share one ledger."""
import collections
from decimal import Decimal
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
import json
from pathlib import Path
import secrets
import socket
import sys
import threading
import time
import urllib.request
import uuid

from register import ROOT, STUDY, now, read, sha, write

BASE = Path(__file__).resolve().parent
PINS = {"matrix_budget.py":"42e70c80e70706ffa5ba1036f3cfce354f9c2e5780b4dc2b3f8f99c275e91610",
        "study_gateway.py":"a846ca875c1c9623eaed4b1d844c802e51ced9df31739a4717bde4243ce1161d",
        "request_gate_008.py":"81fe89746a52ccded08f246deec637dc17cf2277b3d57536990dd275f3b470bc"}
if not all(sha(BASE / name) == digest for name,digest in PINS.items()):
    raise RuntimeError("Existing gateway source does not match registration")
sys.path.insert(0, str(BASE))
from matrix_budget import MatrixBudget, MatrixGateway, MatrixHandler
from study_gateway import Budget, Handler, validate_payload

class TrialBudget(MatrixBudget):
    def __init__(self, root, trials):
        self.allowed={row["trial_id"]:row for row in trials}
        self.tokens=collections.Counter()
        self.request_counts=collections.Counter()
        self.blocked_reasons={}
        self.costs=collections.defaultdict(Decimal)
        self.owners={}
        self.bounds={}
        self.context=threading.local()
        Budget.__init__(self, root, limit="72")
        self.changed=threading.Condition(self.lock)

    def reserve(self, trial, payload_bytes=None, output_limit=32768):
        if trial not in self.allowed or payload_bytes is None:
            raise RuntimeError("Unregistered reservation")
        upper_input = min(1048576, 2 * payload_bytes + 8192)
        bound=(upper_input*Decimal("1.32")+output_limit*Decimal("3.96"))/1000000
        with self.changed:
            while True:
                if self.stopped or trial in self.blocked_trials or (ROOT/"STOP").exists():
                    raise RuntimeError("Admission closed")
                held=sum(v for k,v in self.pending.items() if self.owners.get(k)==trial)
                if self.costs[trial]+held+bound <= 3:
                    break
                if not held:
                    self.block(trial,"uniform-cost-admission-cap")
                    raise RuntimeError("Cell reserve exhausted")
                self.changed.wait(timeout=3)
            if self.settled+sum(self.pending.values())+bound>self.limit:
                self.stop("batch-cap")
                raise RuntimeError("Batch reserve exhausted")
            ticket=uuid.uuid4().hex
            self.pending[ticket]=bound
            self.owners[ticket]=trial
            self.bounds[ticket]=dict(input_token_bound=upper_input,output_token_bound=output_limit)
            self.sent_count+=1
            self.request_counts[trial]+=1
            self.receipt(dict(type="reserved",request_id=ticket,trial_id=trial,reserved_peak_usd=float(bound),**self.bounds[ticket]))
            self.persist()
            return ticket

    def receipt(self,row):
        enriched = dict(row)
        role=getattr(self.context,"role",None)
        if role:
            enriched["local_role"]=role
            enriched["client_body_sha256"]=getattr(self.context,"input_digest",None)
        if row["type"]=="settled":
            end=time.time()
            start=end-row.get("elapsed_sec",0)
            def is_peak(timestamp):
                d=datetime.fromtimestamp(timestamp,timezone.utc)
                if d.date().isoformat() not in ("2026-11-25","2026-11-26","2026-11-27","2026-11-28","2026-11-29"):
                    return None
                return d.weekday()<5 and (1<=d.hour<4 or 6<=d.hour<10)
            window=is_peak(start)
            known=window is not None and window==is_peak(end)
            enriched["estimated_window_usd"]=row["estimated_peak_usd"]*(1.0 if window else .5) if known else None
            enriched["rate_window"]="peak" if known and window else "off-peak" if known else "unverified-window"
        return super().receipt(enriched)

class TrialHandler(MatrixHandler):
    def answer(self,code,value):
        trial=self.server.identity[0] if self.server.identity else None
        if code in (429,503) and self.server.budget.blocked_reasons.get(trial)=="uniform-cost-admission-cap":
            code=400
            value={"error":"Local trial budget exhausted before send."}
        return Handler.answer(self,code,value)

    def do_GET(self):
        self.answer(404,{"error":"unregistered-path"})

    def do_POST(self):
        server=self.server
        parts=self.path.strip("/").split("/")
        if len(parts)!=4 or parts[1:]!=["anthropic","v1","messages"]:
            self.answer(404,{"error":"unregistered-path"})
            return
        with server.budget.lock:
            ident=server.identity
            if not ident or not hmac.compare_digest(parts[0],ident[1]) or not server.request_permitted(ident[0]):
                self.answer(403,{"error":"inactive-trial"})
                return
            trial=ident[0]
        self.path="/anthropic/v1/messages"
        role="critic" if self.headers.get("X-Semserve-Role")=="critic" else "dsh"
        server.budget.context.role=role
        try:
            size=int(self.headers.get("Content-Length","0"))
            if not 0 < size < 16*1024*1024:
                raise ValueError("body-size")
            raw=self.rfile.read(size)
            server.budget.context.input_digest=hashlib.sha256(raw).hexdigest()
            body=json.loads(raw)
            if not isinstance(body,dict) or body.get("model")!="deepseek-v4-pro":
                raise ValueError("model")
            if body.get("thinking") not in (None,{"type":"disabled"}):
                raise ValueError("thinking-mode")
            if role=="critic" and (server.budget.allowed[trial]["arm"]!="B" or body.get("tools")):
                raise ValueError("critic-scope")
            cap=512 if role=="critic" else 32768
            limit=body.get("max_tokens",cap)
            if type(limit) is not int or limit < 1:
                raise ValueError("output-window")
            body=validate_payload(self.path,body,"normal",min(cap,limit))
        except (ValueError,TypeError,AttributeError):
            with server.budget.lock:
                server.budget.receipt(dict(type="rejected-local",trial_id=trial,reason="request-contract"))
            self.answer(400,{"error":"local-request-contract"})
            return
        with server.budget.lock:
            if role=="critic":
                if trial in server.critics:
                    self.answer(409,{"error":"critic-already-consumed"})
                    return
                server.critics.add(trial)
        from request_gate_008 import RequestGateClosed
        try:
            slot=server.request_gate.acquire(trial)
        except RequestGateClosed:
            self.answer(403,{"error":"closed-before-send"})
            return
        try:
            self.forward_with_slot(trial,body,slot)
        finally:
            slot.release()

class TrialGateway(MatrixGateway):
    def __init__(self, root, manifest, key, upstream="https://api.deepseek.com"):
        budget=TrialBudget(root, manifest["trials"])
        super().__init__(("127.0.0.1",0),budget,key,secrets.token_hex(32),upstream=upstream)
        self.RequestHandlerClass=TrialHandler
        self.critics=set()
        self.identity=None
        self.scope_guard=lambda: not (ROOT/"STOP").exists()

    def open_cell(self,trial):
        if self.identity is not None or self.budget.request_counts[trial] or trial not in self.budget.allowed:
            raise RuntimeError("Duplicate or unregistered identity")
        self.activate(trial)
        token=secrets.token_hex(32)
        self.identity=(trial,token)
        return f"http://127.0.0.1:{self.server_port}/{token}/anthropic"

    def close_cell(self,trial):
        self.deactivate(trial)
        self.identity=None
        deadline=time.monotonic()+620
        while self.inflight_for(trial)>0 and time.monotonic()<deadline:
            time.sleep(.5)
        if self.inflight_for(trial):
            raise RuntimeError("Gateway not drained")

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args):
        return None

def select_transport(use_relay):
    handlers=[urllib.request.ProxyHandler({}),NoRedirect()]
    if use_relay:
        class ThroughRelay(http.client.HTTPSConnection):
            def connect(self):
                if self.host!="api.deepseek.com":
                    raise ValueError("Unregistered endpoint")
                self.sock=socket.create_connection(("127.0.0.1",19320),timeout=self.timeout)
                self._tunnel_host=self.host
                self._tunnel_port=443
                self._tunnel()
                self.sock=self._context.wrap_socket(self.sock,server_hostname=self.host)
        class RelayHandler(urllib.request.HTTPSHandler):
            def https_open(self,request):
                return self.do_open(ThroughRelay, request, context=self._context)
        handlers.append(RelayHandler())
    urllib.request.install_opener(urllib.request.build_opener(*handlers))

def credential():
    p=Path.home()/".config"/"sempu"/"deepseek.env"
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        k,sep,v=line.partition("=")
        if sep and k.strip()=="HARNESS_API_KEY" and v.strip():
            return v.strip().strip(chr(34)+chr(39))
    raise RuntimeError("Provider credential missing")

def balance(key):
    errors=[]
    for relay in [False,True]:
        select_transport(relay)
        req=urllib.request.Request("https://api.deepseek.com/user/balance",headers={"Authorization":"Bearer "+key})
        try:
            with urllib.request.urlopen(req, timeout=12) as response:
                payload=json.load(response)
            return dict(time=now(),available=payload["is_available"] is True, balances=payload["balance_infos"],
                        transport="verified-tls-via-relay" if relay else "direct-tls", model_requests=0)
        except (OSError,KeyError,ValueError) as error:
            errors.append(type(error).__name__)
    return dict(time=now(),available=None,errors=errors,model_requests=0)

if __name__=="__main__":
    result=balance(credential())
    write(ROOT/"balance-readonly.json",result)
    print(json.dumps(result,ensure_ascii=False))
