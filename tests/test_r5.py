"""Exercise R5 wire compatibility and runtime admission without a model server."""

import copy
import io
import json
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from sempu.middleend import r5
from sempu.middleend.parallel_control_v2 import ConfigV2, ControllerV2, DecisionContextV2
from sempu.middleend.qwen_frontier_predictor import QwenFrontierPredictor, canonical


def context():
    ready = [{"id": "llm:" + key, "goal": key, "write_set": [key + ".py"],
              "evidence_ids": ["private receipt"]} for key in ("a", "conflict", "b", "c")]
    ledger = {
        "dynamic_frontier": {
            "schema_version": "semserve.dynamic-frontier.v2",
            "ready_candidates": ready, "safe_width": 3,
            "safe_candidate_ids": ["llm:a", "llm:b", "llm:c"],
        },
        "llm_reported_state": {"ready_claims": [
            {"work_unit_id": "a", "difficulty": "high", "length": "long"},
            {"work_unit_id": "conflict", "difficulty": "low", "length": "short"},
        ]},
    }
    return DecisionContextV2(
        run_id="r", task_id="t", scope_id="root", node_id="n", step=7,
        task="Build a small library", event="tool_results", observations=(),
        dag_nodes=({"kind": "join", "status": "succeeded"}, {"kind": "join", "status": "failed"}),
        tool_names=(), expansions=2, remaining_expansions=2, maximum_width=2,
        frontier_memory={"verified_classifier_state": ledger},
    )


class R5Test(unittest.TestCase):
    def test_matches_frozen_training_packet(self):
        data = Path(__file__).resolve().parents[1] / "training/value-r5/data/train.messages.jsonl"
        with data.open(encoding="utf-8") as stream:
            messages = json.loads(next(stream))["messages"]
        self.assertEqual(r5.SYSTEM, messages[0]["content"])
        expected = json.loads(messages[1]["content"])
        ctx = context()
        ledger = ctx.frontier_memory["verified_classifier_state"]
        rows = expected["frontier"]["candidates"]
        ledger["dynamic_frontier"].update(ready_candidates=rows, safe_width=len(rows),
                                          safe_candidate_ids=[c["id"] for c in rows])
        ledger["llm_reported_state"]["ready_claims"] = [
            dict(work_unit_id=k, **v) for k, v in expected["branch_profiles"].items()
        ]
        ctx = replace(ctx, task=expected["original_task"], maximum_width=len(rows),
                      dag_nodes=({"kind":"join", "status":"succeeded"},)
                      * expected["runtime"]["completed_prior_waves"])
        predictor = QwenFrontierPredictor(task_model=expected["execution_backend"]["model"],
                                           include_branch_profiles=True)
        self.assertEqual(canonical(predictor.build_input(ctx)), messages[1]["content"])

    def test_only_issuable_items_and_no_extra_evidence(self):
        ctx = context()
        initial = copy.deepcopy(ctx)
        predictor = QwenFrontierPredictor(include_branch_profiles=True)
        packet = predictor.build_input(ctx)
        self.assertEqual([c["id"] for c in packet["frontier"]["candidates"]], ["llm:a", "llm:b"])
        self.assertEqual(packet["frontier"]["safe_width"], 2)
        self.assertEqual(packet["branch_profiles"], {
            "llm:a": {"difficulty":"high", "length":"long"},
            "llm:b": {"difficulty":None, "length":None},
        })
        self.assertEqual(packet["runtime"]["completed_prior_waves"], 1)
        self.assertNotIn("private receipt", canonical(packet))
        self.assertEqual(ctx, initial)

    def test_positive_offer_is_capped_and_runtime_conflict_wins(self):
        for conflict in (False, True):
            with self.subTest(conflict=conflict), patch("urllib.request.urlopen") as send:
                ctx = context()
                ctx.frontier_memory["has_write_conflict"] = conflict
                send.return_value = io.BytesIO(json.dumps({"choices":[{"message":{
                    "content":'{"worth_parallel":true}'}}]}).encode())
                controller = ControllerV2(ConfigV2(mode="active"), QwenFrontierPredictor())
                offer, event = controller.evaluate(ctx)
                self.assertEqual(send.call_count, 1)
                self.assertTrue(event["prediction"]["model_version"].startswith("Qwen3-8B-R5"))
                if conflict:
                    self.assertIsNone(offer)
                    self.assertEqual(event["reason"], "serial")
                else:
                    self.assertEqual(offer.maximum_width, 2)
                    self.assertEqual([x["id"] for x in offer.frontier_candidates], ["llm:a","llm:b"])
                    self.assertTrue(offer.prediction.value_only)

    def test_invalid_model_replies_fail_closed(self):
        for raw in ('{"worth_parallel":1}', '{"worth_parallel":"true"}', 'true', 'null', '[]',
                    '{"worth_parallel":true,"reason":"unexpected"}',
                    '{"worth_parallel":false,"worth_parallel":true}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                r5.parse_decision(raw)

    def test_invalid_frontier_never_calls_predictor(self):
        ctx = context()
        ctx.frontier_memory["verified_classifier_state"]["dynamic_frontier"]["safe_candidate_ids"] = []
        with patch("urllib.request.urlopen") as send:
            offer, event = ControllerV2(ConfigV2(mode="active"), QwenFrontierPredictor()).evaluate(ctx)
            send.assert_not_called()
            self.assertIsNone(offer)
            self.assertEqual(event["reason"], "predictor_error")

    def test_incomplete_or_wrong_model_response_cannot_issue(self):
        for model, stop in (("Qwen3-32B", "stop"), (r5.MODEL, "length")):
            with self.subTest(model=model, stop=stop), patch("urllib.request.urlopen") as send:
                send.return_value = io.BytesIO(json.dumps({"model": model, "choices": [{
                    "message": {"content": '{"worth_parallel":true}'}, "finish_reason": stop,
                }]}).encode())
                controller = ControllerV2(ConfigV2(mode="active"), QwenFrontierPredictor())
                offer, event = controller.evaluate(context())
                self.assertIsNone(offer)
                self.assertEqual(event["reason"], "predictor_error")
                self.assertEqual(send.call_count, 1)
