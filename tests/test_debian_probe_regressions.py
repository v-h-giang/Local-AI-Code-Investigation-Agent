"""Regressions for failures observed on real Nemotron Debian probes."""
from contextlib import closing
from io import BytesIO
from pathlib import Path
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from agent_core import Ollama
from codebase import Repo
from context_inference import synthesize, fits, render_units
from historical_feedback import HistoricalFeedback
from knowledge_investigation import enrich_candidate_knowledge
from knowledge_semantics import SemanticCalls
from local_workflow import LocalCallBudget, CallBudgetExceeded
from repository_knowledge_tree import RepositoryKnowledgeTree
from semantic_citation_review import extract_claims, extract_references
from source_versions import SourceVersionStore


class Model:
    model="fake"
    num_ctx=2048
    def __init__(self,answers=()):
        self.answers=list(answers)
        self.prompts=[]
    def call(self,messages,**kwargs):
        self.prompts.append(messages[-1]["content"])
        return self.answers.pop(0) if self.answers else {"content":"Dispatch and aggregation connect.","_done_reason":"stop"}


class DebianProbeRegression(unittest.TestCase):
    def test_ollama_preserves_length_stop_without_sending_metadata_back(self):
        raw={"message":{"role":"assistant","content":"Incomplete"},"done_reason":"length"}
        with patch("agent_core.request.urlopen",return_value=BytesIO(json.dumps(raw).encode())) as send:
            response=Ollama().call([{"role":"assistant","content":"Previous","_done_reason":"stop"}],tools=False)
        self.assertEqual(response["_done_reason"],"length")
        payload=json.loads(send.call_args.args[0].data)
        self.assertNotIn("_done_reason",payload["messages"][0])

    def test_truncated_t3_is_not_cached_and_retry_is_bounded(self):
        with tempfile.TemporaryDirectory() as d:
            db=Path(d)/"version.sqlite"
            model=Model([{"content":"unfinished","_done_reason":"length"},
                         {"content":"complete fact","_done_reason":"stop"}])
            budget=LocalCallBudget(model,d,max_calls=4)
            calls=SemanticCalls(budget,db,max_calls=2,identity="fake@digest",num_ctx=2048)
            messages=[{"role":"system","content":"Summarize."},{"role":"user","content":"def run(): return 1"}]
            self.assertEqual(calls.call(messages)["content"],"complete fact")
            self.assertEqual(calls.calls,2)
            self.assertEqual(len(list(budget.cache.glob("*.json"))),1)
            self.assertEqual(calls.call(messages)["content"],"complete fact")
            self.assertEqual(calls.cache_hits,1)
            self.assertEqual(len(model.prompts),2)
            bad=Model([{"content":"still cut","_done_reason":"length"}]*2)
            limit=SemanticCalls(bad,db,max_calls=2,identity="other@digest",num_ctx=2048)
            with self.assertRaisesRegex(ValueError,"truncated"):
                limit.call(messages)
            with closing(sqlite3.connect(db)) as con:
                self.assertEqual(con.execute("SELECT count(*) FROM knowledge_semantic_inputs").fetchone()[0],1)
            with self.assertRaises(sqlite3.ProgrammingError):
                con.execute("SELECT 1")
            self.assertEqual(limit.calls,2)

    def test_truncated_t3_cannot_publish_even_with_a_one_call_budget(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/"project";root.mkdir()
            (root/"logic.py").write_text("def f():\n    return 1\n",encoding="utf-8")
            repo=Repo(root);db=Path(d)/"history.sqlite"
            sid=SourceVersionStore(repo,db).capture()
            tree=RepositoryKnowledgeTree(repo,db)
            with patch("knowledge_semantics.model_identity",return_value="fake@digest"):
                preferred,report=enrich_candidate_knowledge(tree,sid,["logic.py"],
                    Model([{"content":"cut","_done_reason":"length"}]),1)
            self.assertEqual(preferred,{})
            self.assertEqual(report["complete_files"],0)
            self.assertEqual(report["llm_calls"],1)

    def test_overview_precedes_detail_without_dropping_raw_source(self):
        llm=Model()
        units=[("a.py",1,"1 | dispatch()"),("b.py",1,"1 | aggregate()")]
        aggregate=[{"node_id":"project","paths":["a.py","b.py"],
                    "summary":"Dispatch connects to aggregation. "*12}]
        details=[{"node_id":"detail","path":"a.py","start_line":1,"end_line":1,
                  "summary":"Dispatch detail. "*115}]
        result=synthesize(llm,"Explain dispatch","Use source.",units,
                          semantic_hints=details,aggregate_hints=aggregate)
        self.assertEqual(result["aggregate_hint_nodes_used"],["project"])
        self.assertEqual(set(result["visible_refs"]),{"a.py:1","b.py:1"})
        self.assertIn("Cross-file T3 hypotheses",llm.prompts[0])
        self.assertEqual(len(llm.prompts),1)

    def test_single_batch_overview_can_use_final_findings_if_raw_does_not_fit(self):
        llm=Model()
        units=[("a.py",1,"1 | "+"a"*1300),("b.py",1,"1 | "+"b"*1100)]
        aggregate=[{"node_id":"project","paths":["a.py","b.py"],
                    "summary":"Dispatch connects to aggregation. "*25}]
        result=synthesize(llm,"Explain dispatch","Use source.",units,aggregate_hints=aggregate)
        self.assertEqual(result["source_batches"],1)
        self.assertNotIn("Cross-file T3 hypotheses",llm.prompts[0])
        self.assertIn("Cross-file T3 hypotheses",llm.prompts[-1])
        self.assertEqual(result["aggregate_hint_nodes_used"],["project"])
        self.assertEqual(result["source_lines_analyzed"],2)
        self.assertEqual(len(llm.prompts),2)

    def test_code_listings_are_not_prose_claims_but_refs_are_still_audited(self):
        answer=("\x60\x60\x60python\nFILE: calc.py:999\n1 | def fee():\n"
                "2 |     return 2\n\x60\x60\x60\n\n**Dispatch:**\n"
                "Returns two (FILE: calc.py:2).\n"
                "No citation here.\n**FILE: calc.py**\n2 | return 2")
        claims=extract_claims(answer,limit=None)
        self.assertEqual(len(claims),2,claims)
        self.assertIn("Returns two",claims[0]["statement"])
        self.assertEqual(claims[1]["refs"],[])
        self.assertEqual({r["ref"] for r in extract_references(answer)},{"calc.py:2","calc.py:999"})

    def test_single_file_rebuild_reconciles_scoped_parents(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/"project";root.mkdir()
            source=root/"logic.py"
            source.write_text("def f():\n    return 1\n",encoding="utf-8")
            repo=Repo(root);db=Path(d)/"history.sqlite"
            store=SourceVersionStore(repo,db);a=store.capture()
            tree=RepositoryKnowledgeTree(repo,db)
            with patch("knowledge_semantics.model_identity",return_value="fake@digest"):
                _,first=enrich_candidate_knowledge(tree,a,["logic.py"],Model(),16)
                self.assertEqual(first["complete_files"],1)
                source.write_text("def f():\n    return 2\n",encoding="utf-8")
                b=store.capture()
                _,second=enrich_candidate_knowledge(tree,b,["logic.py"],Model(),16)
                self.assertEqual(second["complete_files"],1)
            feedback=HistoricalFeedback(repo,db)
            feedback.compare(a,b)
            result=feedback.reconcile_current(b,second)
            queue=feedback.feedback(b)["rebuild_queue"]
            self.assertGreater(result["queue_status_changes"],0)
            self.assertTrue(queue)
            self.assertTrue(all(q["status"]=="rebuilt_pending_review" for q in queue),queue)


if __name__=="__main__":
    unittest.main()
