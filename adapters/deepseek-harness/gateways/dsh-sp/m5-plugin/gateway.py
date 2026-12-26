"""Host-only M5 Critic transport. No actor/parent provider credentials are imported."""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


def compact(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def number(value):
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        raise ValueError("invalid USD amount")
    try:
        d = Decimal(str(value))
    except InvalidOperation as err:
        raise ValueError("invalid USD amount") from err
    if not d.is_finite() or d < 0:
        raise ValueError("invalid USD amount")
    return d


def count(value):
    if type(value) is not int or not 0 <= value <= 100_000_000:
        raise ValueError("invalid token count")
    return value


def parse_json(raw):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate keys")
        return obj
    return json.loads(raw, object_pairs_hook=unique)


class NoFollow(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Route:
    def __init__(self, config, *, test_loopback=False):
        self.model = config["model"]
        if not isinstance(self.model,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./_:-]{0,127}",self.model):
            raise ValueError("model id")
        self.protocol = config["protocol"]
        suffix = {"anthropic-messages":"v1/messages", "openai-chat":"chat/completions"}[self.protocol]
        u = urlsplit(config["baseUrl"])
        if not u.hostname or u.username or u.password or u.query or u.fragment:
            raise ValueError("invalid provider base")
        if u.scheme != "https" and not (test_loopback and u.scheme=="http" and u.hostname in ("127.0.0.1","::1")):
            raise ValueError("untrusted provider scheme")
        if config["credentialOrigin"] != u.scheme + "://" + u.netloc:
            raise ValueError("credential origin differs from endpoint")
        path = u.path.rstrip("/")
        if "%" in path or any(segment in (".","..") for segment in path.split("/")) or "\\" in path:
            raise ValueError("invalid provider base path")
        if self.protocol == "anthropic-messages" and path.endswith("/v1"):
            suffix = "messages"
        self.url = config["baseUrl"].rstrip("/") + "/" + suffix
        self.env = config["credentialEnv"]
        if not re.fullmatch(r"M5_CRITIC_[A-Z0-9_]{1,75}", self.env):
            raise ValueError("supply dedicated Critic credential environment name")
        self.mode = config["mode"]
        if self.mode not in ("deepseek-disabled","provider-default"):
            raise ValueError("invalid provider reasoning mode")
        self.max_field = config.get("openaiOutputLimitField","max_tokens")
        if self.max_field not in ("max_tokens","max_completion_tokens"):
            raise ValueError("unrecognized output limit field")
        self.context = count(config["contextWindowTokens"])
        if self.context < 512:
            raise ValueError("invalid registered model context window")
        self.rates = {k:number(config["ratesUsdPerMillion"][k]) for k in ("hit","miss","write","out")}
        models = config.get("acceptedResponseModels",[self.model])
        if not isinstance(models,list) or not models or any(not isinstance(x,str) or not x for x in models):
            raise ValueError("response-model allowlist")
        self.response_models = set(models)
        self.public = {k:config[k] for k in ("protocol","model","mode","baseUrl","credentialOrigin","contextWindowTokens","ratesUsdPerMillion")}
        self.public.update(acceptedResponseModels=sorted(self.response_models), openaiOutputLimitField=self.max_field)
        self.identity = digest(compact(self.public))

    def request(self, canonical):
        if self.protocol=="anthropic-messages":
            payload={k:canonical[k] for k in ("model","system","messages","stream","max_tokens")}
        else:
            msgs=[{"role":"system","content":canonical["system"]}, *canonical["messages"]]
            payload={"model":self.model, self.max_field:512, "stream":False, "messages":msgs}
        if self.mode=="deepseek-disabled":
            payload["thinking"]={"type":"disabled"}
        key=os.environ.get(self.env)
        if not key:
            raise ValueError("missing host provider credential")
        headers = {"Content-Type":"application/json"}
        if self.protocol=="anthropic-messages":
            headers.update({"x-api-key":key, "anthropic-version":"2023-06-01"})
        else:
            headers["Authorization"]="Bearer "+key
        return Request(self.url,data=compact(payload),headers=headers,method="POST")

    def reservation(self):
        return (self.context*max(self.rates[k] for k in ("miss","hit","write"))+512*self.rates["out"])/1_000_000

    def meter(self, obj):
        u=obj.get("usage")
        if not isinstance(u,dict) or any(u.get("server_tool_use",{}).values()):
            raise ValueError("unknown or additional billed usage")
        if self.protocol=="anthropic-messages":
            miss=count(u["input_tokens"]); hit=count(u.get("cache_read_input_tokens",0))
            write=count(u.get("cache_creation_input_tokens",0)); out=count(u["output_tokens"])
        else:
            total=count(u["prompt_tokens"]); out=count(u["completion_tokens"]); write=0
            counts=u.get("prompt_tokens_details") or {}
            hit=u.get("prompt_cache_hit_tokens",counts.get("cached_tokens"))
            miss=u.get("prompt_cache_miss_tokens")
            if hit is None and miss is None:
                if self.rates["hit"]!=self.rates["miss"]:
                    raise ValueError("unknown cache tier")
                # Cost calculable under equal rates; cache counters remain explicitly unknown.
                return {"input_tokens_total":total,"cache_hit_tokens":None,"output_tokens":out}, (total*self.rates["miss"]+out*self.rates["out"])/1_000_000
            hit=count(total-count(miss) if hit is None else hit)
            miss=count(total-hit if miss is None else miss)
            if hit+miss!=total or ("cached_tokens" in counts and count(counts["cached_tokens"])!=hit):
                raise ValueError("inconsistent cache counters")
        values={"hit":hit,"miss":miss,"write":write,"out":out}
        return values, sum(self.rates[k]*v for k,v in values.items())/1_000_000

    def response(self, obj):
        if obj.get("model") not in self.response_models:
            raise ValueError("unregistered returned model")
        if self.protocol=="anthropic-messages":
            if obj.get("stop_reason") not in ("end_turn","stop_sequence"):
                raise ValueError("incomplete messages response")
            blocks=obj["content"]
            if not isinstance(blocks,list) or not blocks or any(b.get("type")!="text" or not isinstance(b.get("text"),str) for b in blocks):
                raise ValueError("no completed text verdict")
            text="".join(b["text"] for b in blocks)
        else:
            choices=obj["choices"]
            if not isinstance(choices,list) or len(choices)!=1 or choices[0].get("finish_reason")!="stop":
                raise ValueError("incomplete chat response")
            msg=choices[0]["message"]
            if not isinstance(msg.get("content"),str) or msg.get("tool_calls") or msg.get("refusal"):
                raise ValueError("no completed text verdict")
            text=msg["content"]
        verdict=parse_json(text)
        if not isinstance(verdict,dict) or set(verdict)!={"worth_parallel","reason"} or type(verdict["worth_parallel"]) is not bool or not isinstance(verdict["reason"],str) or not verdict["reason"].strip() or len(verdict["reason"].encode("utf-16-le"))//2>500:
            raise ValueError("invalid verdict")
        return {"id":obj.get("id"), "model":obj["model"], "content":[{"type":"text","text":text}]}


class Ledger:
    """The host preallocates Critic limits separately from the unchanged solver budget."""
    def __init__(self, cfg):
        self.path=Path(cfg["ledgerPath"])
        if not self.path.is_absolute():
            raise ValueError("absolute shared host ledger path required")
        self.trial=number(cfg["criticTrialUsd"]); self.batch=number(cfg["criticAllocatedUsd"])
        self.parent_trial=number(cfg["parentTrialUsd"]); self.parent_batch=number(cfg["parentReservedUsd"])
        if not 0<self.trial<=self.batch or self.trial+number(cfg["parentTrialUsd"])>number(cfg["trialUsd"]) or self.batch+number(cfg["parentReservedUsd"])>number(cfg["batchUsd"]):
            raise ValueError("Critic allowance exceeds declared combined budget")
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS budget(id INTEGER PRIMARY KEY CHECK(id=1), binding TEXT)")
            policy=digest(compact({k:str(number(v)) for k,v in sorted(cfg.items()) if k!="ledgerPath"}))
            db.execute("INSERT OR IGNORE INTO budget VALUES (1,?)",(policy,))
            if db.execute("SELECT binding FROM budget").fetchone()[0]!=policy:
                raise ValueError("existing shared budget has different policy")
            db.execute("CREATE TABLE IF NOT EXISTS identity(id INTEGER PRIMARY KEY CHECK(id=1), nonce TEXT)")
            db.execute("INSERT OR IGNORE INTO identity VALUES(1,?)",(secrets.token_hex(32),))
            self.binding=digest((policy+db.execute("SELECT nonce FROM identity").fetchone()[0]).encode())
            db.execute("""CREATE TABLE IF NOT EXISTS calls(trial TEXT, ordinal INTEGER, decision TEXT,
                       body TEXT, route TEXT, state TEXT, held TEXT, cost TEXT, usage TEXT, diagnostic TEXT,
                       http INTEGER, provider_body TEXT, outbound_body TEXT, returned_model TEXT,
                       PRIMARY KEY(trial,ordinal), UNIQUE(trial,decision))""")
            db.execute("CREATE TABLE IF NOT EXISTS registered(trial TEXT PRIMARY KEY, route TEXT, rubric TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS parent_registered(trial TEXT PRIMARY KEY)")
            db.execute("""CREATE TABLE IF NOT EXISTS parent_calls(ticket TEXT PRIMARY KEY, trial TEXT, state TEXT,
                       held TEXT, cost TEXT, diagnostic TEXT)""")

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path,timeout=8)) as db, db:
            yield db

    def claim_trial(self, trial, route, rubric):
        with self.connect() as db:
            db.execute("INSERT INTO registered VALUES(?,?,?)",(trial,route.identity,rubric))

    def reserve(self, trial, ordinal, key, body, route, outbound):
        held=route.reservation()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM parent_calls WHERE state='unknown' LIMIT 1").fetchone():
                raise ValueError("parent unknown usage blocks admission")
            rows=db.execute("SELECT trial,state,held,cost FROM calls").fetchall()
            if any(r[1]=="unknown" or r[1]=="rate-bound-exceeded" for r in rows):
                raise ValueError("unknown usage or bound breach blocks admission")
            if db.execute("SELECT 1 FROM calls WHERE http IN (401,402,403) LIMIT 1").fetchone():
                raise ValueError("upstream authentication or account blocked")
            if ordinal==2 and not db.execute("SELECT 1 FROM calls WHERE trial=? AND ordinal=1 AND state='settled'",(trial,)).fetchone():
                raise ValueError("out-of-order decision")
            for cap,selected in ((self.batch,rows),(self.trial,[r for r in rows if r[0]==trial])):
                reserved=sum((Decimal(r[3] if r[1]=="settled" else r[2]) for r in selected),Decimal(0))
                if reserved+held>cap:
                    raise ValueError("Critic budget exhausted before send")
            db.execute("INSERT INTO calls (trial,ordinal,decision,body,route,state,held,outbound_body) VALUES (?,?,?,?,?,'reserved',?,?)",
                       (trial,ordinal,key,body,route.identity,str(held),outbound))

    def finish(self, trial, ordinal, status, meter, diagnostic, http, wire, returned_model):
        usage,cost=meter if meter is not None else (None,None)
        with self.connect() as db:
            held=Decimal(db.execute("SELECT held FROM calls WHERE trial=? AND ordinal=?",(trial,ordinal)).fetchone()[0])
            if cost is not None and cost>held:
                status,diagnostic="rate-bound-exceeded","usage exceeded configured reservation"
            db.execute("UPDATE calls SET state=?,cost=?,usage=?,diagnostic=?,http=?,provider_body=?,returned_model=? WHERE trial=? AND ordinal=?",
                       (status,str(cost) if cost is not None else None,json.dumps(usage),diagnostic,http,wire,returned_model,trial,ordinal))
            return status

    def claim_parent(self, trial):
        with self.connect() as db:
            db.execute("INSERT INTO parent_registered VALUES(?)",(trial,))

    def parent_reserve(self, trial, ticket, held):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM calls WHERE state IN ('unknown','rate-bound-exceeded') OR http IN(401,402,403) LIMIT 1").fetchone():
                raise RuntimeError("Critic account or usage closed admission")
            rows=db.execute("SELECT trial,state,held,cost FROM parent_calls").fetchall()
            if any(r[1]=="unknown" for r in rows):
                raise RuntimeError("parent unknown usage closed admission")
            for cap,selected in ((self.parent_batch,rows),(self.parent_trial,[r for r in rows if r[0]==trial])):
                exposure=sum((Decimal(r[3] if r[1]=="settled" else r[2]) for r in selected),Decimal(0))
                if exposure+held>cap:
                    raise RuntimeError("parent allocation exhausted before send")
            db.execute("INSERT INTO parent_calls VALUES (?,?,'reserved',?,NULL,NULL)",(ticket,trial,str(held)))

    def parent_finish(self, ticket, cost=None, diagnostic=None):
        with self.connect() as db:
            state="settled" if cost is not None else "unknown"
            db.execute("UPDATE parent_calls SET state=?,cost=?,diagnostic=? WHERE ticket=? AND state='reserved'",
                       (state,str(cost) if cost is not None else None,diagnostic,ticket))


def check_intent(raw, trial_root, system_sha, route):
    body=parse_json(raw)
    expected={"model","system","max_tokens","stream","messages"}
    if route.mode=="deepseek-disabled":
        expected.add("thinking")
        if body.get("thinking")!={"type":"disabled"}:
            raise ValueError("mode mismatch")
    if set(body)!=expected or body["model"]!=route.model or body["stream"] is not False or type(body["max_tokens"]) is not int or body["max_tokens"]!=512:
        raise ValueError("unregistered local Critic body")
    if digest(body["system"].encode())!=system_sha:
        raise ValueError("unregistered rubric")
    msgs=body["messages"]
    if not isinstance(msgs,list) or len(msgs)!=1 or set(msgs[0])!={"role","content"} or msgs[0]["role"]!="user":
        raise ValueError("unregistered messages")
    content=msgs[0]["content"]; prefix='{"snapshot":'
    if not content.startswith(prefix) or len(content.encode())>256*1024:
        raise ValueError("unregistered envelope")
    env=parse_json(content); snapshot,end=json.JSONDecoder().raw_decode(content,len(prefix))
    ordinal=env["ordinal"]; key=env["decisionKey"]
    if set(env)!={"snapshot","schema","decisionKey","ordinal","targets"} or env["schema"]!="m5-offer-value/1" or type(ordinal) is not int or ordinal not in (1,2) or digest(content[len(prefix):end].encode())!=key:
        raise ValueError("unregistered decision")
    candidates=sorted(c["id"] for c in snapshot["candidates"])
    if len(candidates)!=2 or len(set(candidates))!=len(candidates) or sorted(env["targets"])!=candidates:
        raise ValueError("unregistered targets")
    paths=list(trial_root.glob(f"journal-*/m3-merge/*/critic-evaluations/{ordinal}/critic-intent.json"))
    if len(paths)!=1 or trial_root.resolve() not in paths[0].resolve().parents:
        raise ValueError("missing protected intent")
    intent=parse_json(paths[0].read_bytes())
    identity={"actor":"critic","model":route.model,"ordinal":ordinal,"decisionKey":key,"snapshotSha256":key,
              "requestSha256":digest(raw),"promptSha256":system_sha,"mode":route.mode}
    if any(intent.get(k)!=v for k,v in identity.items()):
        raise ValueError("intent mismatch")
    return body,key,ordinal


class CriticRouter(ThreadingHTTPServer):
    def __init__(self, config, trial, root, intent_root, *, test_loopback=False):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}",trial):
            raise ValueError("invalid trial identity")
        self.route=Route(config["route"],test_loopback=test_loopback)
        self.rubric=config["systemSha256"]
        if not re.fullmatch("[0-9a-f]{64}",self.rubric):
            raise ValueError("a frozen system hash is required")
        self.trial=trial;self.intent_root=Path(intent_root)
        self.ledger=Ledger(config["budget"])
        self.root=Path(root)
        self.root.mkdir(mode=0o700,parents=True,exist_ok=False)
        self.ledger.claim_trial(trial,self.route,self.rubric)
        (self.root/"critic-route.json").write_bytes(compact({"route":self.route.public,"routeSha256":self.route.identity,"trial":trial,
                                                            "systemSha256":self.rubric,"budget":config["budget"]}))
        self.capability=secrets.token_urlsafe(32)
        self.opener=build_opener(ProxyHandler({}),NoFollow())
        super().__init__(("127.0.0.1",0),CriticHandler)
        self.url=f"http://127.0.0.1:{self.server_port}/{self.capability}/anthropic/v1/messages"


class CriticHandler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def answer(self,status,obj):
        body=compact(obj)
        self.send_response(status)
        self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def do_POST(self):
        server=self.server; route=server.route
        if not hmac.compare_digest(self.path,f"/{server.capability}/anthropic/v1/messages") or self.headers.get("x-semserve-role")!="critic":
            self.answer(403,{"error":"inactive-critic"});return
        try:
            n=int(self.headers["Content-Length"])
            if not 0<n<1024*1024:
                raise ValueError("body-size")
            raw=self.rfile.read(n)
            if len(raw)!=n:
                raise ValueError("short-body")
            canonical,key,ordinal=check_intent(raw,server.intent_root,server.rubric,route)
            request=route.request(canonical)
            server.ledger.reserve(server.trial,ordinal,key,digest(raw),route,digest(request.data))
        except (RuntimeError, ValueError, KeyError, TypeError, AttributeError, OSError, sqlite3.Error):
            self.answer(409,{"error":"rejected-before-send"});return
        meter=None;http=None;answer=None; wire=None; returned=None; diagnostic="transport-error"
        try:
            try:
                response=server.opener.open(request,timeout=60)
            except HTTPError as e:
                response=e
            with response:
                http=response.code
                raw=response.read(1024*1024+1)
            if len(raw)>1024*1024:
                raise ValueError("reply too large")
            wire=digest(raw); obj=parse_json(raw)
            reported=obj.get("model")
            returned=reported if isinstance(reported,str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./_:-]{0,127}",reported) else None
            if http==200 and returned not in route.response_models:
                diagnostic="unregistered-returned-model"
                raise ValueError("unknown response model or pricing")
            diagnostic="usage-unknown"
            meter=route.meter(obj)
            diagnostic="provider-http-error" if http!=200 else "response-contract"
            if http==200:
                answer=route.response(obj)
                diagnostic="completed"
        except (TimeoutError,OSError,ValueError,KeyError,IndexError,TypeError,AttributeError):
            pass
        state=server.ledger.finish(server.trial,ordinal,"settled" if meter else "unknown",meter,diagnostic,http,wire,returned)
        if answer is None or state!="settled":
            self.answer(http if http in (401,402,403,429) else 502,{"error":diagnostic});return
        answer["usage"]=obj["usage"]
        self.answer(200,answer)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for k in ("config","trial","task","root","intent-root","receipt"):
        p.add_argument("--"+k,required=True)
    p.add_argument("--arm",choices=("B",),required=True)
    a=p.parse_args()
    with CriticRouter(parse_json(Path(a.config).read_bytes()),a.trial,a.root,a.intent_root) as server:
        fd=os.open(a.receipt,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,"wb") as ready:
            ready.write(compact({"trial":server.trial,"task":a.task,"arm":a.arm,"url":server.url,"model":server.route.model,"protocol":server.route.protocol,
                                 "routeSha256":server.route.identity,"systemSha256":server.rubric,
                                 "mode":server.route.mode,"budgetBinding":server.ledger.binding}))
            ready.flush();os.fsync(ready.fileno())
        server.serve_forever()


if __name__=="__main__":
    main()
