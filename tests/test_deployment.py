"""Exercise the installed CLI and both HTTP roles without a model service."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class DeploymentTest(unittest.TestCase):
    def test_projected_report_reaches_value_endpoint_and_resumes(self):
        self._run_deployment()

    def test_explicit_legacy_predictor_keeps_value_v2(self):
        self._run_deployment(legacy=True)

    def _run_deployment(self, legacy=False):
        requests = []
        predictor = "value-fixture" if legacy else "Qwen3-8B-R5"

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append(body)
                tools = {tool["function"]["name"] for tool in body.get("tools", [])}
                message = {"role": "assistant", "content": "Done"}
                def call(name, arguments):
                    message.update(content=None, tool_calls=[{"id": "call-" + str(len(requests)),
                        "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}])
                if body["model"] == predictor:
                    value = {"worth_parallel": False}
                    if legacy:
                        value["reason"] = "Two short writes."
                    message["content"] = json.dumps(value)
                elif tools == {"report_frontier_state"}:
                    claims = [{"work_unit_id": n, "kind": "implementation", "surface": n,
                        "goal": "Implement " + n, "needs": [], "read_set": ["README.md"],
                        "write_set": [n + ".py"], "focused_check": "test " + n,
                        "completion_contract": {"required_artifact_paths": [n + ".py"], "required_test_targets": []},
                        "workload_hint": "medium", "difficulty": "medium", "length": "medium"} for n in ("left","right")]
                    call("report_frontier_state", {"phase":"inspect", "ready_upsert":claims,
                        "ready_remove":[], "blocked_add":[], "active_add":[], "active_remove":[], "done_add":[]})
                elif not any(m["role"] == "tool" for m in body["messages"]):
                    call("read_file", {"path": "README.md"})
                resp = json.dumps({"model": body["model"], "choices": [{"message":message,
                    "finish_reason":"tool_calls" if "tool_calls" in message else "stop"}],
                    "usage": {"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}).encode()
                self.send_response(200)
                self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        with tempfile.TemporaryDirectory() as directory, ThreadingHTTPServer(("127.0.0.1",0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever,daemon=True)
            thread.start()
            try:
                workspace = Path(directory)
                (workspace/"README.md").write_text("Two independent outputs, left.py and right.py.")
                base = f"http://127.0.0.1:{server.server_port}/v1"
                trace = workspace/"events.jsonl"
                env = {k:v for k,v in os.environ.items() if not k.startswith(("SEMSERVE_","SEMPU_","MODEL_","AGENT_"))}
                result = subprocess.run([sys.executable,"-m","sempu","Implement the requirements in README.md",
                    "--workspace",directory,"--trace-path",str(trace),"--quiet-trace","--parallel-v2","active",
                    "--model","task-fixture","--base-url",base,
                    *(["--predictor-model", predictor] if legacy else []),
                    "--predictor-endpoint",base+"/chat/completions"],env=env,capture_output=True,text=True,timeout=30)
                self.assertEqual(result.returncode,0,result.stderr[-2500:])
                events=[json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
                projections=[e["projection"] for e in events if e["event"]=="handshake_projection"]
                self.assertTrue(any(p["h3_applied"] for p in projections), [e["event"] for e in events])
                predictions = [e["prediction"] for e in events
                               if e["event"] == "parallel_v2_evaluated" and e.get("prediction")]
                self.assertTrue(predictions, [e["event"] for e in events])
                self.assertTrue(all(p["action"] == "serial" for p in predictions))
                request = next(r for r in requests if r["model"] == predictor)
                packet = json.loads(request["messages"][1]["content"])
                if legacy:
                    self.assertIn("current_frontier", packet)
                    self.assertEqual(predictions[0]["reason"], "Two short writes.")
                else:
                    self.assertEqual(packet["schema"], "semserve.value8b.compact.v1")
                    self.assertEqual(packet["execution_backend"], {"model":"task-fixture", "thinking":"off"})
                    self.assertEqual(packet["frontier"]["safe_width"], 2)
                    self.assertEqual(request["max_tokens"], 32)
                    self.assertFalse(request["chat_template_kwargs"]["enable_thinking"])
                    self.assertEqual(predictions[0]["reason"], "")
                    self.assertEqual(predictions[0]["input_version"], packet["schema"])
                    self.assertFalse(any(e.get("reason") == "predictor_error" for e in events))
            finally:
                server.shutdown()
                thread.join()
