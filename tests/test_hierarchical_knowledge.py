"""M2 offline source coverage, T1 navigation and bounded T3 smoke tests."""
from __future__ import annotations
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from codebase import Repo
from hierarchical_knowledge import build_snapshot_tree
from model_context_budget import ModelContextBudget
from repository_knowledge_tree import RepositoryKnowledgeTree
from source_partitions import partition_source_text, partition_snapshot
from source_versions import SourceVersionStore


class FakeLLM:
    def __init__(self):
        self.calls=0
    def call(self,messages,*,tools,num_predict):
        self.calls+=1
        self.last=messages
        return {"content":"This is a provisional source-bound interpretation."}


class HierarchyTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)/"project"
        self.root.mkdir()
        self.file=self.root/"logic.f90"
        self.file.write_text(
            "module logic\ncontains\nsubroutine run()\n"+
            "".join(f"print *, {i}\n" for i in range(24))+
            "end subroutine\nend module\n",encoding="utf-8")
        self.repo=Repo(self.root)
        self.db=Path(temp.name)/"history.sqlite"
        self.store=SourceVersionStore(self.repo,self.db)
        self.version=self.store.capture()
        self.store.record_index(self.version,"logic.f90",[
            {"entry_id":"subrun","name":"run","kind":"subroutine",
             "start_line":3,"end_line":28}])

    def test_full_line_coverage_bounded_windows_and_hints(self):
        pieces=partition_snapshot(self.store,self.version,"logic.f90",max_lines=8)
        text=self.file.read_text(encoding="utf-8")
        self.assertEqual(text.splitlines(),
                         [line for p in pieces for line in p.source_text.splitlines()])
        self.assertTrue(all(1<=p.end_line-p.start_line+1<=8 for p in pieces))
        self.assertEqual(1,pieces[0].start_line)
        self.assertEqual(29,pieces[-1].end_line)
        self.assertTrue(any("run" in p.symbol_hints for p in pieces))

    def test_10000_lines_fallback_covered_once(self):
        text="\n".join(f"line_{i}" for i in range(10000))
        parts=partition_source_text("large.f90",1,text,max_lines=96)
        self.assertEqual(10000,sum(p.end_line-p.start_line+1 for p in parts))
        self.assertEqual("line_9999",parts[-1].source_text.splitlines()[-1])
        self.assertEqual(105,len(parts))

    def test_builds_version_bound_tree_with_source_evidence(self):
        result=build_snapshot_tree(self.repo,self.version,version_db=self.db,max_lines=8)
        self.assertEqual("deterministic-T1",result["summary_mode"])
        self.assertGreater(result["source_segments"],1)
        self.assertEqual(result["nodes_total"],result["nodes_created"])
        self.assertEqual(0,result["llm_calls"])
        tree=RepositoryKnowledgeTree(self.repo,self.db)
        with closing(sqlite3.connect(self.db)) as con:
            rows=con.execute("""SELECT node_id,trust_tier,status,start_line,end_line
                FROM knowledge_tree_nodes WHERE snapshot_id=? AND node_kind='segment'
                ORDER BY start_line""",(self.version,)).fetchall()
        self.assertTrue(rows)
        self.assertEqual([(1,2),(3,10),(11,18),(19,26),(27,28),(29,29)],
                         [(x[3],x[4]) for x in rows])
        for node_id,tier,status,lo,hi in rows:
            self.assertEqual(("T1","source_bound"),(tier,status))
            self.assertEqual(lo,tree.source_refs(node_id)[0]["start_line"])
        again=build_snapshot_tree(self.repo,self.version,version_db=self.db,max_lines=8)
        self.assertEqual(0,again["nodes_created"])
        self.assertEqual(result["nodes_total"],again["nodes_reused"])

    def test_function_group_contains_source_segments(self):
        build_snapshot_tree(self.repo,self.version,version_db=self.db,max_lines=8)
        with closing(sqlite3.connect(self.db)) as con:
            group=con.execute("""SELECT node_id FROM knowledge_tree_nodes
                WHERE snapshot_id=? AND node_kind='subroutine'""",
                (self.version,)).fetchone()
            self.assertIsNotNone(group)
            children=con.execute("""SELECT start_line,end_line FROM knowledge_tree_nodes
                WHERE parent_id=? ORDER BY start_line""",(group[0],)).fetchall()
        self.assertEqual([(3,10),(11,18),(19,26),(27,28)],children)

    def test_llm_can_summarize_up_to_project_level_without_verification(self):
        fake=FakeLLM()
        budget=ModelContextBudget(num_ctx=2048,num_predict=128,safety_tokens=64,
                                  token_counter=lambda t:len(t)//3)
        result=build_snapshot_tree(self.repo,self.version,version_db=self.db,
                                   revision="complete-bottom-up",max_lines=8,
                                   llm=fake,context_budget=budget,max_llm_calls=12)
        self.assertGreaterEqual(result["llm_summaries"],8)
        self.assertLessEqual(result["llm_calls"],12)
        with closing(sqlite3.connect(self.db)) as con:
            rows=con.execute("""SELECT node_kind,trust_tier,status
                FROM knowledge_tree_nodes WHERE snapshot_id=?
                  AND node_kind IN ('project','module','file','subroutine')""",
                (self.version,)).fetchall()
        self.assertTrue(all(tier=="T3" and status=="source_bound"
                            for _,tier,status in rows),rows)
        self.assertEqual(0,build_snapshot_tree(
            self.repo,self.version,version_db=self.db,revision="complete-bottom-up",
            max_lines=8,llm=fake,context_budget=budget,
            max_llm_calls=12)["llm_calls"])

    def test_new_source_version_preserves_old_tree(self):
        first=build_snapshot_tree(self.repo,self.version,version_db=self.db,max_lines=8)
        self.file.write_text("module changed\nend module\n",encoding="utf-8")
        second_version=self.store.capture()
        other=build_snapshot_tree(self.repo,second_version,version_db=self.db,max_lines=8)
        self.assertEqual(2,second_version)
        self.assertEqual(1,other["source_segments"])
        with closing(sqlite3.connect(self.db)) as con:
            versions={x[0] for x in con.execute(
                "SELECT DISTINCT snapshot_id FROM knowledge_tree_nodes")}
        self.assertEqual({self.version,second_version},versions)
        self.assertEqual(self.version,self.store.baseline_id())

    def test_optional_llm_is_not_marked_verified(self):
        fake=FakeLLM()
        budget=ModelContextBudget(num_ctx=2048,num_predict=128,safety_tokens=64,
                                  token_counter=lambda text:len(text)//3)
        result=build_snapshot_tree(self.repo,self.version,version_db=self.db,
                                   revision="llm-r1",max_lines=8,
                                   llm=fake,context_budget=budget,max_llm_calls=2)
        self.assertEqual(2,result["llm_calls"])
        self.assertEqual(2,fake.calls)
        with closing(sqlite3.connect(self.db)) as con:
            rows=con.execute("SELECT trust_tier,status FROM knowledge_tree_nodes "
                             "WHERE snapshot_id=? AND trust_tier='T3'",
                             (self.version,)).fetchall()
        self.assertEqual([("T3","source_bound")]*2,rows)

    def test_budget_refuses_overrun_and_never_overwrites_source(self):
        budget=ModelContextBudget(num_ctx=512,num_predict=120,safety_tokens=80,
                                  token_counter=lambda x:len(x))
        source="first line\n"+("long line\n"*100)
        result=budget.fit(source,instruction="sys",history="past")
        self.assertTrue(result.truncated)
        self.assertIn("first line",result.text)
        self.assertEqual(source,"first line\n"+("long line\n"*100))
        self.assertLessEqual(result.token_count,result.max_input_tokens)
        with self.assertRaisesRegex(ValueError,"overhead"):
            budget.fit("code",instruction="x"*400)

    def test_incremental_selected_paths_do_not_masquerade_as_full_tree(self):
        (self.root/"other.f90").write_text(
            "module other\nend module other\n",encoding="utf-8")
        new=self.store.capture()
        chosen=build_snapshot_tree(
            self.repo,new,version_db=self.db,revision="selected-file-r1",
            max_lines=8,paths=["logic.f90"])
        self.assertEqual("partial-selected-files",chosen["source_coverage"])
        self.assertEqual(1,chosen["source_files"])
        self.assertEqual(2,chosen["total_snapshot_files"])
        with self.assertRaisesRegex(ValueError,"Same revision"):
            build_snapshot_tree(self.repo,new,version_db=self.db,
                                revision="selected-file-r1",max_lines=8,
                                paths=["other.f90"])
        with self.assertRaisesRegex(ValueError,"Same revision"):
            build_snapshot_tree(self.repo,new,version_db=self.db,
                                revision="selected-file-r1",max_lines=16,
                                paths=["logic.f90"])
        self.assertEqual(0,build_snapshot_tree(
            self.repo,new,version_db=self.db,revision="selected-file-r1",
            max_lines=8,paths=["logic.f90"])["nodes_created"])

    def test_tight_node_limit_rejects_before_writes(self):
        with self.assertRaisesRegex(ValueError,"max_nodes"):
            build_snapshot_tree(self.repo,self.version,version_db=self.db,
                                max_lines=8,max_nodes=2)
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(0,con.execute(
                "SELECT count(*) FROM knowledge_tree_nodes").fetchone()[0])


if __name__=="__main__":
    unittest.main()
