"""Independent correctness rubric cannot turn missing answers into scores."""
import json
from pathlib import Path
import tempfile
import unittest

from benchmark.answer_rubric import prepare, score


class AnswerRubricTests(unittest.TestCase):
    def test_missing_case_is_not_an_observed_answer_grade(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            dataset=root/"cases.jsonl"
            cases=[{"id":key,"question":"What does code do?","gold_claims":[
                {"id":"F1","text":"A fact","weight":2,"importance":"critical"}]}
                for key in ("A","B")]
            dataset.write_text("\n".join(json.dumps(c) for c in cases),encoding="utf-8")
            (root/"results.json").write_text(json.dumps([
                {"id":"A","answer_text":"A fact","machine_result_available":True}]),encoding="utf-8")
            (root/"run_config.json").write_text("{}",encoding="utf-8")
            (root/"review_template.csv").write_text("id,suite\nA,test\nB,test\n",encoding="utf-8")
            packet=prepare(root,dataset)
            self.assertEqual(len(packet["cases"]),2)
            self.assertFalse(packet["cases"][1]["machine_result_available"])
            packet["cases"][0]["claims"][0].update(grade="supported",rationale="Matches source")
            report=score(packet)
            self.assertEqual(report["review_coverage"],0.5)
            self.assertEqual(report["weighted_correctness_on_graded_claims"],1)
            self.assertIsNone(report["weighted_correctness_all"])
            packet["cases"][1]["claims"][0].update(grade="missing",rationale="No output")
            with self.assertRaises(ValueError):
                score(packet)

    def test_weighted_grade_preserves_critical_failure(self):
        packet={"schema":"independent-answer-rubric-v1","selection_known":True,
                "cases":[{"id":"A","machine_result_available":True,"claims":[
                    {"id":"F1","weight":2,"importance":"critical","grade":"partial","rationale":"Fan-out only"},
                    {"id":"F2","weight":1,"grade":"supported","rationale":"Correct response"}]}]}
        result=score(packet)
        self.assertEqual(result["fully_graded_cases"],1)
        self.assertEqual(result["weighted_correctness_all"],0.6667)
        self.assertEqual(result["critical_claims_not_supported"][0]["claim"],"F1")
        packet["cases"][0]["claims"][0]["rationale"]=""
        with self.assertRaises(ValueError):
            score(packet)


if __name__=="__main__":
    unittest.main()
