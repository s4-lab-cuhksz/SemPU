"""Offline GLM stream and accounting checks for the Nanobot runtime."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from glm_gateway import GlmAdmission, GlmLowMeter


def response(status=200, *, error_code=None, truncated=False):
    conn = Mock()
    reply = MagicMock(status=status)
    reply.read.return_value = json.dumps({"error": {"code": error_code}}).encode()
    call = {"index": 0, "id": "tool_native_1", "type": "function",
            "function": {"name": "read_file", "arguments": '{"path":"public.txt"}'}}
    frames = [
        {"id": "fixture", "model": "glm-5.3", "choices": [{"index": 0, "delta": {"reasoning_content": "fixture trace"}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]},
        {"usage": {"prompt_tokens": 100, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 70},
                   "completion_tokens_details": {"reasoning_tokens": 8}}},
    ]
    reply.__iter__.return_value = iter([b"data: " + json.dumps(f).encode() + b"\n" for f in frames]
                                      + ([] if truncated else [b"data: [DONE]\n"]))
    conn.getresponse.return_value = reply
    return conn


class GlmTransportTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "cell"
        self.folder.mkdir()
        self.admission = GlmAdmission(self.root)
        self.meter = GlmLowMeter(self.folder, "fixture", False, False, admission=self.admission,
                               isolate_child_failures=True)
        self.body = {"model": "glm-5.3", "max_tokens": 8192, "thinking": {"type": "disabled"},
                     "messages": [{"role": "user", "content": "fixture"}]}

    def test_low_mode_tool_history_and_accounting(self):
        conn = response()
        with patch("glm_gateway.http.client.HTTPSConnection", return_value=conn):
            status, body = self.meter.request(self.body, "parent")
        self.assertEqual(status, 200)
        wire = json.loads(conn.request.call_args.args[2])
        self.assertEqual((wire["model"], wire["thinking"], wire["reasoning_effort"]),
                         ("glm-5.3", {"type": "enabled"}, "low"))
        assistant = body["choices"][0]["message"]
        self.assertEqual(assistant["tool_calls"][0]["id"], "tool_native_1")
        sent = {**self.body, "messages": [*self.body["messages"], {k:v for k,v in assistant.items()
               if k != "reasoning_content"}, {"role":"tool", "tool_call_id":"tool_native_1", "content":"fixture"}]}
        self.assertEqual(self.meter.wire_body(sent, "parent")["messages"][1]["reasoning_content"], "fixture trace")
        self.assertEqual((self.meter.counts["sent"], self.meter.counts["settled"], self.meter.counts["unknown"]), (1,1,0))
        self.assertEqual(str(self.meter.cost), "0.00094")

    def test_429_with_insufficient_balance_holds_batch(self):
        denied = response(429, error_code="1113")
        with patch("glm_gateway.http.client.HTTPSConnection", return_value=denied) as provider:
            self.assertEqual(self.meter.request(self.body, "parent")[0], 400)
            self.assertEqual(self.meter.request(self.body, "child-peer")[0], 400)
            provider.assert_called_once()
        self.assertEqual(json.loads(self.admission.stop_file.read_text())["reason"], "provider-insufficient-balance")
        self.assertEqual(self.meter.counts["unknown"], 1)

    def test_incomplete_child_stream_isolated_with_known_http_status(self):
        with patch("glm_gateway.http.client.HTTPSConnection", side_effect=[response(truncated=True),response()]):
            self.assertEqual(self.meter.request(self.body, "child-1")[0], 400)
            self.assertEqual(self.meter.request(self.body, "parent")[0], 200)
        events = [json.loads(l) for l in (self.folder / "requests.jsonl").read_text().splitlines()]
        unknown, = [e for e in events if e["state"] == "unknown"]
        self.assertEqual((unknown["status"], unknown["scope"]), (200, "child"))
        self.assertFalse(self.admission.stop_file.exists())
