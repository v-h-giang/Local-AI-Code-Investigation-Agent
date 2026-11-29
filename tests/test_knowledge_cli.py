"""End-to-end local knowledge CLI tests without Ollama or network."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from codebase import Repo
from repository_knowledge_tree import RepositoryKnowledgeTree
from source_versions import SourceVersionStore


ROOT=Path(__file__).resolve().parents[1]


class KnowledgeCLITests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base=Path(t.name)
        self.src=self.base/"repo"
        self.src.mkdir()
        self.file=self.src/"engine.f90"
        self.file.write_text("module engine\ncontains\nsubroutine run\nend subroutine\nend module\n",
                             encoding="utf-8")
        self.db=self.base/"history.sqlite"

    def cli(self,*args):
        p=subprocess.run(
            [sys.executable,str(ROOT/"knowledge_cli.py"),
             "--project",str(self.src),"--history-db",str(self.db),*args],
            capture_output=True,text=True,cwd=ROOT,timeout=90)
        if p.returncode:
            raise AssertionError(p.stdout+"\n"+p.stderr)
        return p.stdout

    def test_capture_index_and_search_with_source_provenance(self):
        captured=json.loads(self.cli("capture"))
        self.assertEqual(1,captured["snapshot_id"])
        tree=json.loads(self.cli("tree-build","--snapshot-id","1",
                                 "--max-lines","8","--revision","real-cli"))
        self.assertGreater(tree["nodes_created"],0)
        self.assertEqual("full-within-snapshot",tree["source_coverage"])
        search=json.loads(self.cli("tree-search","--snapshot-id","1","run"))
        self.assertTrue(search["nodes"])
        self.assertFalse(search["citations"])
        self.assertFalse(search["fallback_required"])
        self.assertEqual(0,json.loads(
            self.cli("tree-build","--snapshot-id","1","--max-lines","8",
                     "--revision","real-cli"))["nodes_created"])

    def test_compare_and_feedback_flow_for_historical_T3(self):
        old=json.loads(self.cli("capture"))["snapshot_id"]
        tree=RepositoryKnowledgeTree(Repo(self.src),self.db)
        tree.add_node(node_id="old:ai",snapshot_id=old,
                      node_kind="segment",trust_tier="T3",
                      status="source_bound",summary="May return old",
                      path="engine.f90",start_line=1,end_line=5,
                      evidence=[{"path":"engine.f90","start_line":3,"end_line":4}])
        self.file.write_text("module engine\ncontains\nsubroutine newer\nend subroutine\nend module\n",
                             encoding="utf-8")
        new=json.loads(self.cli("capture"))["snapshot_id"]
        compare=json.loads(self.cli("compare","--old",str(old),"--new",str(new)))
        self.assertEqual(1,compare["created"])
        report=json.loads(self.cli("feedback","--snapshot-id",str(new)))
        self.assertEqual(1,len(report["unresolved_questions"]))
        cid=report["conflicts"][0]["conflict_id"]
        trace=json.loads(self.cli("trace","--conflict-id",cid))
        self.assertIn("T1_deterministic_index",trace["trace"][0])
        self.cli("decision","--conflict-id",cid,"--status","resolved",
                 "--reason","Reviewed code change")
        final=json.loads(self.cli("feedback","--snapshot-id",str(new)))
        self.assertEqual([],final["unresolved_questions"])


if __name__=="__main__":
    unittest.main()
