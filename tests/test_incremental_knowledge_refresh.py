"""Offline incremental refresh tests: no historical mutation, no auto-approval."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from codebase import Repo
from historical_feedback import HistoricalFeedback
from incremental_knowledge_refresh import refresh_changed_knowledge
from repository_knowledge_tree import RepositoryKnowledgeTree
from source_versions import SourceVersionStore


class IncrementalRefreshTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root=Path(t.name)/"project"
        self.root.mkdir()
        self.code=self.root/"worker.py"
        self.code.write_text("def process():\n    return 'old'\n",encoding="utf-8")
        self.other=self.root/"stable.py"
        self.other.write_text("def no_change():\n    return 1\n",encoding="utf-8")
        self.repo=Repo(self.root)
        self.db=Path(t.name)/"versions.sqlite"
        self.store=SourceVersionStore(self.repo,self.db)
        self.a=self.store.capture()
        self.tree=RepositoryKnowledgeTree(self.repo,self.db)
        self.tree.add_node(node_id="A:project",snapshot_id=self.a,node_kind="project",
                           trust_tier="T1",summary="project")
        self.tree.add_node(node_id="A:worker",snapshot_id=self.a,
                           parent_id="A:project",node_kind="file",trust_tier="T3",
                           status="source_bound",summary="Returns old",
                           path="worker.py",start_line=1,end_line=2,
                           evidence=[{"path":"worker.py","start_line":1,"end_line":2}])

    def test_refresh_only_changed_paths_retains_a_and_requires_review(self):
        self.code.write_text("def process():\n    return 'new'\n",encoding="utf-8")
        b=self.store.capture()
        outcome=refresh_changed_knowledge(self.repo,self.a,b,
             version_db=self.db,max_lines=8,revision="refresh-A-B")
        self.assertEqual(["worker.py"],outcome["rebuilt_files"])
        self.assertEqual("partial-selected-files",outcome["tree"]["source_coverage"])
        self.assertGreater(outcome["queue_status_changes"],0)
        self.assertGreater(outcome["unresolved_questions"],0)
        self.assertTrue(outcome["human_review_required"])
        self.assertIn("rebuilt_pending_review",outcome["queue_status_counts"])
        with closing(sqlite3.connect(self.db)) as con:
            old=con.execute("SELECT summary FROM knowledge_tree_nodes "
                            "WHERE node_id='A:worker'").fetchone()[0]
            versions={x[0] for x in con.execute(
                "SELECT DISTINCT snapshot_id FROM knowledge_tree_nodes")}
        self.assertEqual("Returns old",old)
        self.assertEqual({self.a,b},versions)
        rerun=refresh_changed_knowledge(self.repo,self.a,b,
                  version_db=self.db,max_lines=8,revision="refresh-A-B")
        self.assertEqual(0,rerun["queue_status_changes"])
        self.assertEqual(0,rerun["tree"]["nodes_created"])
        self.assertEqual(outcome["unresolved_questions"],rerun["unresolved_questions"])

    def test_deleted_file_is_blocked_not_fake_rebuilt(self):
        self.code.unlink()
        b=self.store.capture()
        result=refresh_changed_knowledge(self.repo,self.a,b,version_db=self.db,
                                          revision="delete-A-B")
        self.assertEqual([],result["rebuilt_files"])
        self.assertIn("worker.py",result["deleted_files"])
        self.assertIn("blocked_deleted_source",result["queue_status_counts"])
        self.assertTrue(HistoricalFeedback(self.repo,self.db).feedback(b)["conflicts"])


if __name__=="__main__":
    unittest.main()
