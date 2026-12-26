"""Current H3 evidence is visible before the authoritative report commits."""
import copy
import json
from types import SimpleNamespace
import unittest

from sempu.frontend.classifier_state_memory import RuntimeClassifierState
from sempu.backend.parallel_runtime_v2 import ParallelRuntimeV2Mixin


def tool_messages(evidence_id, name, arguments, result):
    return [
        {"role": "assistant", "tool_calls": [
            {"id": evidence_id, "function": {
                "name": name, "arguments": json.dumps(arguments),
            }},
        ]},
        {"role": "tool", "name": name, "tool_call_id": evidence_id,
         "content": json.dumps(result)},
    ]


class H3HandshakeProjectionTests(unittest.TestCase):
    def test_projects_latest_tool_facts_without_committing_a_report(self):
        runtime = ParallelRuntimeV2Mixin()
        memory = RuntimeClassifierState()
        memory.merge_observations([{
            "evidence_id": "existing-read", "tool": "read_file",
            "arguments": {"path": "README.md"},
            "result": {"ok": True, "content": "Verified task evidence."},
        }], step=4)
        runtime._v2_classifier_state_memory = memory
        original = copy.deepcopy(memory)
        messages = [
            *tool_messages("existing-read", "read_file", {"path": "README.md"},
                           {"ok": True, "content": "Verified task evidence."}),
            *tool_messages("write", "write_file", {"path": "run_all.py"},
                           {"ok": True, "path": "run_all.py"}),
            *tool_messages("blocked-write", "write_file", {"path": "check.py"},
                           {"ok": False, "not_executed": True}),
            *tool_messages("check", "shell", {"command": "cd /workspace && python3 check.py"},
                           {"returncode": 0, "output": "LOCAL_CHECKS_PASSED"}),
            *tool_messages("report", "report_frontier_state", {}, {
                "ok": True, "delta": {"phase": "done", "done_add": ["uncommitted report"]},
            }),
        ]
        state = SimpleNamespace(task="Implement and verify the integration.", step=8, messages=messages)
        saved_messages = copy.deepcopy(messages)

        snapshot = runtime._v2_snapshot_for_h3_report(state)
        tool_state = snapshot["verified_tool_state"]
        self.assertEqual([item["path"] for item in tool_state["written_artifacts"]], ["run_all.py"])
        self.assertEqual([item["command"] for item in tool_state["successful_validation_checks"]],
                         ["cd /workspace && python3 check.py"])
        self.assertEqual(tool_state["unique_evidence_count"], 4)
        self.assertEqual(snapshot["llm_reported_state"]["phase"], "inspect")
        self.assertEqual(snapshot["llm_reported_state"]["done_claims"], [])
        self.assertEqual(runtime._v2_snapshot_for_h3_report(state), snapshot)
        self.assertEqual(runtime._v2_classifier_state_memory, original)
        self.assertEqual(state.messages, saved_messages)


if __name__ == "__main__":
    unittest.main()
