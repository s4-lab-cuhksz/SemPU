"""WSL M5 solver gateway. Reuses the pinned DSH Messages/SSE forwarder and swaps only budget admission."""
import argparse
from decimal import Decimal
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time
from urllib.parse import urlsplit
import uuid

from gateway import Ledger, Route, compact, parse_json

HERE=Path(__file__).resolve().parent
OLD=HERE.parent/"m3-study"
sys.path.append(str(OLD))
spec=importlib.util.spec_from_file_location("m5_parent_pinned_host",OLD/"gateway.py")
old=importlib.util.module_from_spec(spec)
spec.loader.exec_module(old)


class ParentBudget(old.TrialBudget):
    def __init__(self,root,trial,shared):
        self.shared=shared
        super().__init__(root,[{"trial_id":trial,"arm":"B"}])
        self.limit=shared.parent_batch
        self.persist()

    def snapshot(self):
        row=super().snapshot()
        row.update(per_trial_admission_ceiling_usd=float(self.shared.parent_trial),
                   budgetBinding=self.shared.binding,
                   reservation_basis="Provider context ceiling 1048576 all-miss tokens and actual max output, fixed peak; parent and children share the same allocation")
        return row

    def reserve(self,trial,payload_bytes=None,output_limit=32768):
        if trial not in self.allowed or payload_bytes is None or type(output_limit) is not int or not 0<output_limit<=32768:
            raise RuntimeError("unregistered parent request")
        upper_input=1048576
        held=(Decimal(upper_input)*Decimal("1.32")+Decimal(output_limit)*Decimal("3.96"))/1_000_000
        with self.changed:
            while True:
                if self.stopped or trial in self.blocked_trials or (self.root/"STOP").exists():
                    raise RuntimeError("closed parent admission")
                ticket=uuid.uuid4().hex
                try:
                    self.shared.parent_reserve(trial,ticket,held)
                except RuntimeError as error:
                    # If an in-process ticket can free capacity, drain first; another
                    # trial process cannot cause us to overrun the shared SQLite pool.
                    if not self.pending or self.unknown_count or str(error)!="parent allocation exhausted before send":
                        self.block(trial,"uniform-cost-admission-cap" if "exhausted" in str(error) else "shared-admission-closed")
                        raise
                    self.changed.wait(timeout=1)
                    continue
                break
            self.pending[ticket]=held
            self.owners[ticket]=trial
            self.bounds[ticket]={"input_token_bound":upper_input,"output_token_bound":output_limit}
            self.sent_count+=1
            self.request_counts[trial]+=1
            self.receipt({"type":"reserved","request_id":ticket,"trial_id":trial,
                          "reserved_peak_usd":float(held),**self.bounds[ticket]})
            self.persist()
            return ticket

    def settle(self,ticket,trial,usage,metadata):
        with self.lock:
            if metadata.get("returned_model")!="deepseek-v4-pro":
                return self.unknown(ticket,trial,"missing-or-drifted-returned-model")
            before=self.complete_count;price_before=self.settled
            super().settle(ticket,trial,usage,metadata)
            if self.complete_count!=before:
                self.shared.parent_finish(ticket,self.settled-price_before)

    def unknown(self,ticket,trial,reason):
        with self.lock:
            self.shared.parent_finish(ticket,diagnostic=reason)
            return super().unknown(ticket,trial,reason)


class ParentHandler(old.TrialHandler):
    def do_POST(self):
        if self.headers.get("X-Semserve-Role")=="critic":
            self.answer(403,{"error":"critic-uses-dedicated-gateway"});return
        # All solver calls share this pool, including children and no-tool turns.
        return super().do_POST()


class ParentGateway(old.TrialGateway):
    def __init__(self, config, trial, root, credential, *, test_upstream=None):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}",trial) or not credential:
            raise ValueError("invalid solver identity or missing host credential")
        upstream="https://api.deepseek.com"
        if test_upstream is not None:
            u=urlsplit(test_upstream)
            if u.hostname!="127.0.0.1" or u.scheme!="http" or u.path or u.username or u.password or u.query or u.fragment:
                raise ValueError("offline test requires a loopback origin")
            upstream=test_upstream
        self.shared=Ledger(config["budget"])
        self.root=Path(root);self.root.mkdir(mode=0o700,parents=True,exist_ok=False)
        self.shared.claim_parent(trial)
        budget=ParentBudget(self.root,trial,self.shared)
        old.MatrixGateway.__init__(self,("127.0.0.1",0),budget,credential,secrets.token_hex(32),upstream=upstream)
        self.RequestHandlerClass=ParentHandler
        self.critics=set();self.identity=None
        self.scope_guard=lambda:not (self.root/"STOP").exists()
        self.trial=trial;self.url=self.open_cell(trial)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for flag in ("config","trial","task","root","receipt"):
        p.add_argument("--"+flag,required=True)
    p.add_argument("--arm",choices=("A","B"),required=True)
    args=p.parse_args()
    old.select_transport(False)  # Same verified TLS endpoint, no redirects or proxies.
    key=os.environ.get("M5_PARENT_DEEPSEEK_KEY")
    config=parse_json(Path(args.config).read_bytes())
    critic_identity=None
    if args.arm=="B":
        route=Route(config["route"])
        critic_identity={"model":route.model,"mode":route.mode,"protocol":route.protocol,
                        "routeSha256":route.identity,"systemSha256":config["systemSha256"]}
    with ParentGateway(config,args.trial,args.root,key) as server:
        fd=os.open(args.receipt,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,"wb") as f:
            f.write(compact({"url":server.url,"trial":args.trial,"task":args.task,"arm":args.arm,"criticIdentity":critic_identity,
                             "model":"deepseek-v4-pro","mode":"deepseek-disabled",
                             "budgetBinding":server.shared.binding,"protocol":"anthropic-messages"}));f.flush();os.fsync(f.fileno())
        try:
            server.serve_forever()
        finally:
            server.close_cell(args.trial)


if __name__=="__main__":
    main()
