"""Provider profiles, tool binding and accounting with a deterministic reply only."""

from decimal import Decimal
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))

from chat_meter import ChatMeter


class MeterTests(unittest.TestCase):
    def setUp(self):
        self.calls = [{"role": "assistant", "tool_calls": [{"id": "call-fixture", "type": "function",
            "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call-fixture", "content": "fixture"}]

    def meter(self, name, mode, output_field="max_tokens", **overrides):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        folder = Path(root.name, "cell")
        folder.mkdir()
        return ChatMeter(folder, None, {
            "model": name, "endpoint": "https://example.invalid/v1/chat/completions", "mode_fields": mode,
            "max_output_field": output_field, "context_window_tokens": 32768, "max_output_tokens": 4096,
            "rates_usd_per_million": {"cache": 0.1,"input": 0.2,"output": 1.2}, **overrides,
        }, offline=True)

    def test_provider_mode_and_history_are_forwarded(self):
        profiles = (("model-a", {"reasoning_effort": "medium"}, "max_completion_tokens"),
                    ("model-b", {"enable_thinking": False}, "max_tokens"))
        for name, mode, bound in profiles:
            with self.subTest(name=name), patch("chat_meter.http.client.HTTPSConnection", side_effect=AssertionError("offline")):
                omit_sampling = bound == "max_completion_tokens"
                meter = self.meter(name, mode, bound, omit_sampling_fields=omit_sampling)
                wire = meter.wire_body({"model": name,"max_tokens": 32768,"thinking":{"type":"disabled"},
                                        "messages": self.calls,"temperature":0}, "parent")
                self.assertEqual(wire["messages"], self.calls)
                self.assertEqual(wire[bound], 4096)
                self.assertNotIn("thinking", wire)
                self.assertEqual("temperature" not in wire, omit_sampling)
                self.assertEqual({k:wire[k] for k in mode}, mode)
                status, _ = meter.request({"model":name,"max_tokens":4096,"messages":self.calls}, "parent")
                self.assertEqual(status, 200)
                ledger = json.loads((meter.folder/"ledger.json").read_bytes())
                self.assertEqual((ledger["sent"],ledger["settled"],ledger["unknown"]),(1,1,0))

    def test_named_control_and_model_pin(self):
        meter = self.meter("model-a", {})
        tool = {"type":"function","function":{"name":"sp_report_frontier"}}
        body = {"model":"model-a","messages":self.calls,"max_tokens":4096,"tools":[tool],"tool_choice":tool}
        self.assertEqual(meter.wire_body(body,"bound-report")["max_tokens"],1536)
        self.assertEqual(meter.request(dict(body,mode="changed",model="wrong"),"bound-report")[0],400)
        self.assertEqual(meter.request(dict(body,tool_choice="auto"),"bound-report")[0],400)

    def test_missing_usage_keeps_unknown_and_prevents_resend(self):
        meter = self.meter("model-a", {})
        body = {"model":"model-a","messages":self.calls,"max_tokens":4096}
        with patch.object(meter,"offline_reply",return_value={"model":"model-a","choices":[]}):
            self.assertEqual(meter.request(body,"parent")[0],400)
            self.assertEqual(meter.request(body,"parent")[0],400)
        self.assertEqual((meter.counts["sent"],meter.counts["unknown"]),(1,1))


if __name__ == "__main__":
    unittest.main()
