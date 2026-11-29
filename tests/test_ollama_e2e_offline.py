"""End-to-end runner tests with fake Ollama; no service or model is used."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from benchmark.ollama_e2e import run_benchmark, _answer_source_refs
from codebase import Repo
from source_versions import SourceVersionStore


class FakeMeasuredModel:
    model="fake-model"
    def __init__(self):
        self.calls=[]
    def call(self,messages,tools=False,num_predict=256,**kwargs):
        system=messages[0].get("content","")
        self.calls.append({"status":"ok","prompt_eval_count":16,"eval_count":8,
                           "wall_seconds":0.001,"total_duration_seconds":0.001})
        if "skeptical code evidence reviewer" in system:
            return {"content":json.dumps({"verdict":"insufficient",
                                           "supporting_quote":""})}
        if num_predict==220:
            return {"content":json.dumps({
                "intent":"locate","queries":["translate_excel_file"],
                "symbols":["translate_excel_file"],"graph_depth":1})}
        if num_predict==180:
            return {"content":json.dumps({"action":"finish"})}
        if "summarize one source-code unit" in system:
            return {"content":"A provisional code summary."}
        return {"content":"The function is defined at excel_optimized.py:1."}
    def usage(self):
        return {"model":self.model,"calls":len(self.calls),
                "prompt_eval_tokens":sum(c["prompt_eval_count"] for c in self.calls),
                "generated_tokens":sum(c["eval_count"] for c in self.calls),
                "calls_detail":self.calls}


class RealRunnerOfflineTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root=Path(t.name)
        self.project=self.root/"translation"
        self.project.mkdir()
        self.file=self.project/"excel_optimized.py"
        self.file.write_text(
            "def translate_excel_file():\n    return 1\n",encoding="utf-8")
        def git(*args):
            subprocess.run(["git","-C",str(self.project),*args],
                           check=True,capture_output=True)
        git("init","-q")
        git("config","user.name","Offline Test")
        git("config","user.email","test@example.invalid")
        git("add","excel_optimized.py")
        git("commit","-qm","Version A")
        self.db=self.root/"history.sqlite"
        self.repo=Repo(self.project)
        self.store=SourceVersionStore(self.repo,self.db)
        self.old=self.store.capture()
        self.file.write_text(
            "def translate_excel_file():\n    return 2\n",encoding="utf-8")
        git("add","excel_optimized.py")
        git("commit","-qm","Version B")
        self.cases=self.root/"cases.json"
        self.cases.write_text(json.dumps({
            "schema_version":1,"repository":"v-h-giang/Local-Document-Translation-Agent",
            "commits":["a"*40,"b"*40],
            "cases":[{"id":"excel","question":"Where is translate_excel_file?",
                      "gold":[{"path":"excel_optimized.py",
                               "anchor":"def translate_excel_file("}]}]}))

    def test_final_answer_gold_citations_are_not_all_observed_citations(self):
        observed=['source.py:8','source.py:20','other.py:2']
        answer='Only source.py:20 and fabricated.py:99 were discussed.'
        self.assertEqual(['source.py:20'],
                         _answer_source_refs(answer,observed))

    def test_fake_model_exercises_full_pipeline_and_telemetry_contract(self):
        fake=FakeMeasuredModel()
        report=run_benchmark(
            self.project,self.db,self.root/"out",
            expected_commit=None,revision="offline-test-r1",ollama=fake,
            summary_calls=3,refresh_calls=2,questions_limit=1,
            cases_path=self.cases,summary_path="excel_optimized.py")
        self.assertEqual("completed",report["status"])
        self.assertEqual(self.old,report["baseline_snapshot"])
        self.assertNotEqual(self.old,report["source_snapshot"])
        self.assertGreater(report["phases"]["historical_summary"]["model_calls"],0)
        refresh=report["phases"]["incremental_refresh"]["result"]
        self.assertEqual(["excel_optimized.py"],refresh["rebuilt_files"])
        self.assertTrue(refresh["human_review_required"])
        investigations=report["phases"]["investigations"]
        self.assertEqual(1,len(investigations))
        self.assertIn("citation_review",investigations[0])
        self.assertIn("answer_completion_status",investigations[0])
        self.assertIn("implementation_read_observed",investigations[0])
        self.assertIn("answer_source_citations",investigations[0])
        self.assertIn("answer_cited_gold_spans",investigations[0])
        self.assertFalse(
            investigations[0]["citation_review"]["result"]["semantic_entailment_verified"])
        self.assertEqual(len(fake.calls)*16,report["usage"]["prompt_eval_tokens"])
        self.assertTrue((self.root/"out"/"ollama_e2e_offline-test-r1.json").is_file())


if __name__=="__main__":
    unittest.main()
