"""Opt-in integration of tree navigation, source-version guard and reports."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from codebase import Repo
from code_intelligence import build_intelligence
from historical_feedback import HistoricalFeedback
from investigation_loop import investigate_iteratively
from investigation_report import write_investigation
from knowledge_investigation import knowledge_navigation
from repository_knowledge_tree import RepositoryKnowledgeTree
from source_versions import SourceVersionStore
from version_citation_guard import audit_version_refs


class LocalModel:
    def call(self,messages,*,tools=False,num_predict=None,**kwargs):
        if num_predict==180:
            return {"content":json.dumps({"action":"finish"})}
        return {"content":"Source evidence: state.py:1; static only."}


class KnowledgeInvestigationIntegrationTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.folder=Path(t.name)
        src=self.folder/"source"
        src.mkdir()
        self.file=src/"state.py"
        self.file.write_text("def checkpoint():\n    return 'old'\n",encoding="utf-8")
        self.repo=Repo(src)
        self.out=self.folder/"out"
        build_intelligence(self.repo,self.out,verbose=False)
        self.db=self.folder/"history.sqlite"
        self.store=SourceVersionStore(self.repo,self.db)
        self.a=self.store.capture()
        tree=RepositoryKnowledgeTree(self.repo,self.db)
        tree.add_node(node_id="root",snapshot_id=self.a,node_kind="project",
                      trust_tier="T1",summary="project")
        tree.add_node(node_id="file",snapshot_id=self.a,node_kind="file",
                      trust_tier="T3",status="source_bound",
                      summary="checkpoint restores state",parent_id="root",
                      path="state.py",start_line=1,end_line=2,
                      evidence=[{"path":"state.py","start_line":1,"end_line":2}])

    def test_tree_navigation_scoped_and_never_citation(self):
        nav=knowledge_navigation(self.repo,"checkpoint",snapshot_id=self.a,
                                 version_db=self.db)
        self.assertEqual(["file"],[x["node_id"] for x in nav["nodes"]])
        self.assertFalse(nav["nodes"][0]["verified_semantic_claim"])
        self.assertEqual([],nav["citations"])
        self.assertTrue(nav["source_read_actions"])
        self.file.write_text("def checkpoint():\n    return 'new'\n",encoding="utf-8")
        nav_old=knowledge_navigation(self.repo,"checkpoint",snapshot_id=self.a,
                                     version_db=self.db)
        self.assertFalse(nav_old["source_read_actions"])
        self.assertTrue(nav_old["fallback_required"])
        b=self.store.capture()
        self.assertEqual([],knowledge_navigation(
            self.repo,"checkpoint",snapshot_id=b,version_db=self.db)["nodes"])

    def test_old_citation_not_accepted_for_new_checkout(self):
        refs=["state.py:1","state.py:2","state.py:9000","../bad.py:1"]
        old=audit_version_refs(self.repo,self.a,refs,version_db=self.db)
        self.assertEqual(["state.py:1","state.py:2"],old["valid_source_refs"])
        self.assertFalse(old["semantic_entailment_verified"])
        self.file.write_text("def checkpoint():\n    return 'new'\n",encoding="utf-8")
        rejected=audit_version_refs(self.repo,self.a,refs,version_db=self.db)
        self.assertEqual([],rejected["valid_source_refs"])
        self.assertEqual("checkout_does_not_match_source_version",
                         rejected["rejected_source_refs"][0]["reason"])

    def test_opt_in_iterative_investigation_reads_actual_current_source(self):
        env={"LOCAL_CODE_AGENT_VERSION_DB":str(self.db),
             "LOCAL_CODE_AGENT_TREE_RETRIEVAL":"1",
             "LOCAL_CODE_AGENT_VERSION_GUARD":"1"}
        with patch.dict(os.environ,env):
            result=investigate_iteratively(
                self.repo,"checkpoint",LocalModel(),
                {"intent":"locate","queries":["checkpoint"],"symbols":[]},
                max_steps=2,review_rounds=0,budget=1200)
        self.assertIsNotNone(result["knowledge_tree_navigation"])
        self.assertTrue(result["knowledge_tree_navigation"]["nodes"])
        self.assertEqual("read_source",result["steps"][0]["tool"])
        self.assertTrue(result["source_version_guard"]["all_version_bound"])
        self.assertFalse(result["source_version_guard"]["semantic_entailment_verified"])
        self.assertIn("state.py:1",result["source_citations"])

    def test_report_includes_unresolved_feedback_and_no_stale_evidence(self):
        self.file.write_text("def checkpoint():\n    return 'new'\n",encoding="utf-8")
        b=self.store.capture()
        reviewer=HistoricalFeedback(self.repo,self.db)
        reviewer.compare(self.a,b)
        feedback=reviewer.feedback(b)
        result={"question":"What changed?","source_excerpts":[],
                "investigation_feedback":feedback}
        output=write_investigation(
            self.repo,self.out,result,question="What changed?",
            markdown=True,diagram=False,update_drawio=False)
        text=Path(output["markdown"]).read_text(encoding="utf-8")
        self.assertIn("Investigation Feedback",text)
        self.assertIn("Các câu hỏi chưa giải quyết",text)
        self.assertEqual("insufficient-evidence",output["status"])


if __name__=="__main__":
    unittest.main()
