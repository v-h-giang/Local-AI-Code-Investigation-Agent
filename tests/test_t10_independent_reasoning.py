"""Offline guardrails for the separate T10 holdout runner."""
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from codebase import Repo
from repository_knowledge_tree import RepositoryKnowledgeTree
from scripts.t07 import independent_reasoning as probe, reasoning
from scripts.t07.accept import emit, write_sources


def dummy_real():
    # Only used for offline plumbing (not a real-source or semantic grade).
    return "\n".join(f"v{i} = {i}  # atomic_json temporary file target LocalCallBudget call cache response" for i in range(1, 139)) + "\n"


class IndependentReasoningTests(unittest.TestCase):
    def test_pinned_source_rejects_changed_bytes(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "source.py"
            p.write_bytes(b"x = 1\n")
            with patch.object(probe, "REAL_SHA256", probe.sha(p.read_bytes())):
                self.assertEqual(probe.pinned_source(p), "x = 1\n")
                p.write_bytes(b"x = 2\n")
                with self.assertRaisesRegex(ValueError, "digest mismatch"):
                    probe.pinned_source(p)

    def test_version_fixtures_match_frozen_output(self):
        healthy = dict(id="M2", sensor_ok=True, vibration=7, temperature=50)
        invalid = dict(id="bad", sensor_ok=False)
        hot = dict(id="hot", sensor_ok=True, vibration=20, temperature=80)
        for sources, expected in ((probe.SOURCES_A, "inspect"), (probe.SOURCES_B, "pass")):
            with self.subTest(expected=expected):
                limits = types.ModuleType("inspection.limits")
                exec(sources[probe.LIMITS], limits.__dict__)
                report = {}
                with patch.dict("sys.modules", {"inspection": types.ModuleType("inspection"),
                                                "inspection.limits": limits}):
                    exec(sources[probe.REPORT], report)
                self.assertEqual(report["review"]([healthy]), {
                    "actions": [{"id": "M2", "action": expected}], "dropped": 0})
                self.assertEqual(report["review"]([invalid, healthy, hot]), {
                    "actions": [{"id": "M2", "action": expected},
                                {"id": "hot", "action": "shutdown"}], "dropped": 1})

    def test_offline_preflight_is_version_bound_and_not_model_pass(self):
        real = dummy_real()
        with tempfile.TemporaryDirectory() as d, patch.object(probe, "REAL_SHA256", probe.sha(real.encode())):
            out = Path(d) / "probe"
            with patch.object(probe, "learn_files", side_effect=AssertionError("model learning called")), \
                 patch.object(probe, "run_pair", side_effect=AssertionError("model pair called")):
                self.assertEqual(probe.run(out, probe.fixtures(real)), 0)
            report = json.loads((out / "independent.json").read_text(encoding="utf8"))
            self.assertEqual(report["mode"], "preflight")
            self.assertTrue(report["preflight_pass"])
            self.assertTrue(report["checks"]["A_B_isolated"])
            self.assertTrue(all(report["checks"].values()))
            self.assertEqual([q["id"] for q in report["questions"]], ["I1","I2","I3","I4","I5"])
            self.assertEqual(report["calls"], 0)
            self.assertIsNone(report["semantic_grade"])
            self.assertNotIn("structural_pass", report)
            self.assertFalse((out / "calls.jsonl").exists())
            with self.assertRaises(FileExistsError):
                probe.run(out, probe.fixtures(real))

    def test_incomplete_learning_cannot_pass_real_gate(self):
        real = dummy_real()
        llm = types.SimpleNamespace(calls_used=0)
        with tempfile.TemporaryDirectory() as d, patch.object(probe, "REAL_SHA256", probe.sha(real.encode())):
            out = Path(d) / "probe"
            with patch.object(probe, "learn_files", return_value={"complete":False,"warm_reuse":False}), \
                 patch.object(probe, "run_pair", side_effect=AssertionError("incomplete learning must not be compared")):
                self.assertEqual(probe.run(out, probe.fixtures(real), llm=llm), 2)
            report = json.loads((out / "independent.json").read_text(encoding="utf8"))
            self.assertFalse(report["structural_pass"])
            self.assertEqual(report["questions"], [])
            self.assertIsNone(report["semantic_grade"])

    def test_pair_uses_explicit_seed_budget_and_does_not_prompt_gold(self):
        class Fake:
            model = "offline-test"
            num_ctx = 2048
            calls_used = 0
            def call(self, messages, **kwargs):
                self.calls_used += 1
                emit(self.out/"calls.jsonl", {"event":"start","case":self.case,"messages":messages})
                response = {"content":"The value is assigned in test.py:1.", "_done_reason":"stop"}
                emit(self.out/"calls.jsonl", {"event":"result","case":self.case,"response":response})
                return response

        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            root = out/"src"
            write_sources(root, {"test.py":"value = 1\n"})
            tree = RepositoryKnowledgeTree(Repo(root), out/"version.sqlite")
            sid = tree.store.capture()
            model = Fake()
            model.out = out
            nav = {"windows":[{"path":"test.py","start_line":1,"end_line":1}],
                   "semantic_hints":[{"path":"test.py","start_line":1,"end_line":1,
                                      "summary":"Assignment in test.py:1.", "node_id":"hint"}],
                   "aggregate_hints":[], "diagnostics":[], "semantic_construction":{"llm_calls":0}}
            with patch.object(reasoning, "knowledge_navigation", return_value=nav) as navigate:
                result = reasoning.run_pair(out, model, tree, sid, "new", "How is value assigned?",
                    ["NEVER_SEND_THIS_RUBRIC"], {"test.py":[1]}, candidate_paths=["test.py"],
                    max_calls=1, raw_first=False)
            self.assertEqual(navigate.call_args.kwargs["candidate_paths"], ["test.py"])
            self.assertEqual(navigate.call_args.kwargs["semantic_max_calls"], 0)
            self.assertEqual(list(result["arms"]), ["t3","raw"])
            self.assertTrue(result["structural_pass"])
            for arm in result["arms"].values():
                self.assertEqual(arm["visible_refs"], ["test.py:1"])
                self.assertEqual(arm["usage"]["actual_calls"], 1)
            self.assertNotIn("NEVER_SEND_THIS_RUBRIC", (out/"calls.jsonl").read_text(encoding="utf8"))


if __name__ == "__main__":
    unittest.main()
