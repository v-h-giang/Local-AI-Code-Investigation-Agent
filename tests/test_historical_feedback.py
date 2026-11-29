"""Historical A/B triage tests: no old source is promoted as current proof."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from codebase import Repo
from historical_feedback import HistoricalFeedback
from repository_knowledge_tree import RepositoryKnowledgeTree
from source_versions import SourceVersionStore


class HistoricalFeedbackTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir=Path(temp.name)
        self.project=self.dir/"project"
        self.project.mkdir()
        self.file=self.project/"workflow.py"
        self.file.write_text(
            "def translate():\n    return 'old'\n",encoding="utf-8")
        self.repo=Repo(self.project)
        self.db=self.dir/"history.sqlite"
        self.store=SourceVersionStore(self.repo,self.db)
        self.old=self.store.capture()
        self.tree=RepositoryKnowledgeTree(self.repo,self.db)
        self.tree.add_node(node_id="A:root",snapshot_id=self.old,
                           node_kind="project",trust_tier="T1",summary="project")
        self.tree.add_node(node_id="A:file",snapshot_id=self.old,
                           parent_id="A:root",node_kind="file",
                           trust_tier="T1",summary="file",
                           path="workflow.py",start_line=1,end_line=2)
        refs=[{"path":"workflow.py","start_line":2,"end_line":2}]
        self.tree.add_node(node_id="A:ai",snapshot_id=self.old,
                           parent_id="A:file",node_kind="segment",
                           trust_tier="T3",status="source_bound",
                           summary="Model guesses old translation behavior.",
                           path="workflow.py",start_line=2,end_line=2,evidence=refs)
        self.tree.add_claim(claim_id="A:claim",node_id="A:ai",
                            claim_text="Returns old",evidence=refs,
                            verification_status="source_bound")

    def test_changed_source_registers_unresolved_claim_and_summary(self):
        self.file.write_text("def translate():\n    return 'new'\n",encoding="utf-8")
        new=self.store.capture()
        h=HistoricalFeedback(self.repo,self.db)
        outcome=h.compare(self.old,new)
        self.assertEqual(2,outcome["created"])
        self.assertFalse(outcome["semantic_verification"])
        report=h.feedback(new)
        self.assertEqual(2,len(report["unresolved_questions"]))
        self.assertGreaterEqual(len(report["rebuild_queue"]),3)
        self.assertIn("Investigation Feedback",h.feedback_markdown(new))
        self.assertEqual("open",report["conflicts"][0]["status"])
        trace=h.trace(report["conflicts"][0]["conflict_id"])
        self.assertFalse(trace["semantic_entailment_verified"])
        self.assertTrue(trace["T3_historical_assertion"])
        self.assertEqual(self.old,trace["T3_origin_snapshot"])
        source=trace["trace"][0]["T0_exact_source"]
        self.assertNotEqual(source["historical_A"]["source_sha256"],
                            source["current_B"]["source_sha256"])
        self.assertIn("historical_A",trace["trace"][0]["T1_deterministic_index"])
        self.assertIn("return 'old'",self.store.read_lines(self.old,"workflow.py",2,2))
        self.assertIn("return 'new'",self.store.read_lines(new,"workflow.py",2,2))
        self.assertEqual(0,h.compare(self.old,new)["created"])
        self.assertEqual(2,len(h.feedback(new)["conflicts"]))

    def test_manual_resolution_is_audited_and_does_not_rewrite_old_claim(self):
        self.file.write_text("def translate():\n    return 'new'\n",encoding="utf-8")
        new=self.store.capture()
        history=HistoricalFeedback(self.repo,self.db)
        history.compare(self.old,new)
        conflict=history.feedback(new)["conflicts"][0]["conflict_id"]
        history.decide(conflict,"acknowledged","Needs a reviewer")
        history.decide(conflict,"resolved","Reviewed the source and approved design change")
        with self.assertRaises(ValueError):
            history.decide(conflict,"dismissed","Cannot reclassify silently")
        with closing(sqlite3.connect(self.db)) as con:
            events=con.execute("""SELECT previous_status,new_status FROM
                investigation_conflict_events WHERE conflict_id=?
                ORDER BY id""",(conflict,)).fetchall()
            original=con.execute(
                "SELECT summary FROM knowledge_tree_nodes WHERE node_id='A:ai'").fetchone()
        self.assertEqual([("open","acknowledged"),("acknowledged","resolved")],events)
        self.assertEqual("Model guesses old translation behavior.",original[0])

    def test_unrelated_file_change_does_not_invalidate_matching_source(self):
        (self.project/"other.py").write_text("x = 1\n",encoding="utf-8")
        new=self.store.capture()
        history=HistoricalFeedback(self.repo,self.db)
        self.assertEqual(0,history.compare(self.old,new)["created"])
        self.assertEqual([],history.feedback(new)["conflicts"])

    def test_deleted_source_creates_question_not_regression_verdict(self):
        self.file.unlink()
        (self.project/"other.py").write_text("def noop(): pass\n",encoding="utf-8")
        new=self.store.capture()
        result=HistoricalFeedback(self.repo,self.db).compare(self.old,new)
        self.assertEqual(2,result["created"])
        self.assertFalse(result["semantic_verification"])


if __name__=="__main__":
    unittest.main()
