"""Exercise the GLM wire and ledger with an injected provider. No network calls."""

from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request
import unittest

from parent_gateway import GlmUpstream, MODEL, OUTPUT_LIMIT, PROVIDER, boundary, frozen, packed


class Reply(BytesIO):
    def __init__(self, content, status=200):
        super().__init__(content)
        self.status = status
        self.headers = {"Content-Type": "text/event-stream"}


def provider_reply(tool=None, raw_args='{"items":[]}', *, complete=True, finish=None):
    delta = {"content": 'A public patch candidate.', "reasoning_content": "fixture reason"}
    if tool:
        delta = {"reasoning_content": "fixture reason", "tool_calls": [
            {"index": 0, "id": "provider-call-01", "function": {"name": tool, "arguments": raw_args}}]}
    start = {"id": "glm-mock-id", "model": MODEL, "choices": [{"index": 0, "delta": delta}]}
    end = {"choices": [{"index": 0, "delta": {}, "finish_reason": finish or ("tool_calls" if tool else "stop")}],
           "usage": {"prompt_tokens": 31, "completion_tokens": 7,
                     "prompt_tokens_details": {"cached_tokens": 11},
                     "completion_tokens_details": {"reasoning_tokens": 3}}}
    body = b"".join(b"data: " + packed(part) + b"\n\n" for part in (start, end))
    return Reply(body + (b"data: [DONE]\n\n" if complete else b""))


def messages(tool=None, *, content=None, stream=True):
    result = {"model": frozen.MODEL, "thinking": {"type": "disabled"}, "max_tokens": 65536,
              "stream": stream, "messages": content or [{"role": "user", "content": "Public evidence"}]}
    if tool:
        result["tools"] = [{"name": tool, "input_schema": {"type": "object"}}]
        result["tool_choice"] = {"type": "tool", "name": tool}
    return result


class TransportTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        cell = self.root / "mock-cell"
        cell.mkdir()
        self.requests = []
        self.responses = []
        self.stop = self.root / "PROVIDER-STOP"
        self.transport = GlmUpstream(cell / "parent-gateway", cell.name, "fixture-only", self.stop,
                                     None, self.open_provider)

    def open_provider(self, request, timeout):
        self.assertEqual((request.full_url, request.get_method(), timeout), (PROVIDER["url"], "POST", 600))
        self.requests.append(json.loads(request.data))
        return self.responses.pop(0)

    def run_wire(self, body, ticket):
        token = boundary.CURRENT.set(SimpleNamespace(request_id=ticket))
        try:
            return self.transport(Request(boundary.native.URL, packed(body), method="POST")).read()
        finally:
            boundary.CURRENT.reset(token)

    def ledger(self):
        return json.loads((self.transport.folder / "ledger.json").read_bytes())

    def events(self):
        return [json.loads(line) for line in (self.transport.folder / "requests.jsonl").read_bytes().splitlines()]

    def test_forced_controls_history_and_eu_share_one_provider_transport(self):
        report, decide = "sp_report_frontier", "sp_decide_offer"
        self.responses.extend([provider_reply(report), provider_reply(decide, "{broken"), provider_reply()])
        first = self.run_wire(messages(report), "m1")
        self.assertIn(b'"id":"provider-call-01"', first)
        self.assertIn(b'"name":"sp_report_frontier"', first)
        content = [{"role": "assistant", "content": [
            {"type": "tool_use", "id": "provider-call-01", "name": report, "input": {"items": []}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "provider-call-01", "content": "ok"}]}]
        second = self.run_wire(messages(decide, content=content), "m2")
        self.assertIn(b'"partial_json":"{broken"', second)
        self.assertIn(b'"id":"provider-call-01"', second)
        eu = self.run_wire(messages(), "eu")
        self.assertIn(b'A public patch candidate.', eu)
        self.assertNotIn(b'thinking', first)
        self.assertNotIn(b'thinking', eu)
        self.assertNotIn(b'fixture reason', eu)
        self.assertEqual([x.get("tool_choice") for x in self.requests], [
            {"type": "function", "function": {"name": report}},
            {"type": "function", "function": {"name": decide}}, None])
        for request in self.requests:
            self.assertEqual((request["model"], request["thinking"], request["reasoning_effort"],
                              request["max_tokens"]), (MODEL, {"type": "enabled"}, "low", OUTPUT_LIMIT))
        history = self.requests[1]["messages"]
        self.assertEqual(history[0]["reasoning_content"], "fixture reason")
        self.assertEqual(history[1]["tool_call_id"], "provider-call-01")
        self.assertEqual(history[1]["content"], "ok")
        ledger = self.ledger()
        self.assertEqual((ledger["sent"], ledger["settled"], ledger["unknown"], ledger["inflight"]), (3, 3, 0, 0))
        self.assertEqual(ledger["estimated_cost_cny_upper_bound"], "0.001134")
        self.assertEqual([e["tools"] for e in self.events() if e["type"] == "sent"], [[report], [decide], []])

    def test_error_status_survives_translation_without_mangling_success_json(self):
        self.responses.append(provider_reply())
        history = [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": ident, "name": "read", "input": {}}
                for ident in ("success", "failed")]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "success", "content": '{"success":true}'},
                {"type": "tool_result", "tool_use_id": "failed", "content": 'Malformed input', "is_error": True}]},
        ]
        self.run_wire(messages(content=history), "m1")
        actual = [(message["tool_call_id"], message["content"])
                  for message in self.requests[0]["messages"] if message["role"] == "tool"]
        self.assertEqual(actual, [("success", '{"success":true}'), ("failed", "[DSH tool result: error]\nMalformed input")])

    def test_stream_without_done_is_unknown_and_cell_stops(self):
        self.responses.append(provider_reply(complete=False))
        with self.assertRaises(HTTPError):
            self.run_wire(messages(), "m1")
        with self.assertRaises(HTTPError):
            self.run_wire(messages(), "m2")
        ledger = self.ledger()
        self.assertEqual((ledger["sent"], ledger["unknown"], ledger["blocked_before_send"]), (1, 1, 1))
        self.assertEqual(len(self.requests), 1)
        self.assertTrue((self.transport.folder / "m1.sse.gz").exists())
        self.assertFalse(self.stop.exists())

    def test_provider_balance_stops_shared_admission(self):
        self.responses.append(Reply(b'{"error":{"code":"1113"}}', status=429))
        with self.assertRaises(HTTPError) as error:
            self.run_wire(messages(), "m1")
        self.assertEqual(error.exception.code, 402)
        self.assertEqual(self.stop.read_text().strip(), "provider-insufficient-balance")
        with self.assertRaises(HTTPError):
            self.run_wire(messages(), "m2")
        self.assertEqual(len(self.requests), 1)

    def test_non_success_terminal_preserves_settled_usage(self):
        self.responses.append(provider_reply(finish="sensitive"))
        with self.assertRaises(HTTPError):
            self.run_wire(messages(), "m1")
        ledger = self.ledger()
        self.assertEqual((ledger["sent"], ledger["settled"], ledger["unknown"]), (1, 1, 0))
        self.assertEqual(ledger["local_stop_reason"], "provider-non-success-finish")

    def test_six_identical_completed_turns_stop_before_provider(self):
        history = [{"role": "user", "content": "Public evidence"}]
        for index in range(6):
            ident = f"call-{index}"
            history.extend([
                {"role": "assistant", "content": [{"type": "tool_use", "id": ident, "name": "read", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": ident, "content": "same"}]},
            ])
        with self.assertRaises(HTTPError):
            self.run_wire(messages(content=history), "m1")
        self.assertEqual(self.requests, [])
        self.assertEqual(self.ledger()["local_stop_reason"], "six-consecutive-identical-turns")


if __name__ == "__main__":
    unittest.main()
