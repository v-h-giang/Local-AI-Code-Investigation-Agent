"""Whole-file T3 construction: input coverage, version reuse and runtime retrieval."""
from contextlib import closing
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from codebase import Repo
from hierarchical_knowledge import build_snapshot_tree
from knowledge_investigation import knowledge_navigation
from knowledge_semantics import summarize_unit
from model_context_budget import ModelContextBudget
from source_versions import SourceVersionStore


class RecordingModel:
    num_ctx=2048
    model="test-model"

    def __init__(self):
        self.calls=[]
        self.numbered=set()

    def call(self,messages,**kwargs):
        user=messages[-1]["content"]
        self.calls.append(user)
        lines=re.findall(r"(?m)^(\d+) \| ",user)
        self.numbered.update(map(int,lines))
        # These are fake semantic interpretations, not semantic truth.
        return {"content":"Checkpoint recovery behavior." if "late_marker" in user
                else "Ordinary code behavior."}


class WholeFileKnowledgeTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root=Path(temp.name)/"src";root.mkdir()
        self.file=root/"logic.f90"
        self.file.write_text("".join(f"value_{i} = {i}\n" for i in range(24)),
                             encoding="utf-8")
        self.repo=Repo(root)
        self.db=Path(temp.name)/"version.sqlite"
        self.store=SourceVersionStore(self.repo,self.db)
        self.sid=self.store.capture()
        self.model=RecordingModel()
        self.budget=ModelContextBudget(num_ctx=2048,num_predict=128,
                                      safety_tokens=64,token_counter=lambda s:len(s)//3)

    def build(self,sid,*,calls,identity="model@digest-A",revision="strict-file"):
        return build_snapshot_tree(
            self.repo,sid,version_db=self.db,revision=revision,
            paths=["logic.f90"],max_lines=8,llm=self.model,
            context_budget=self.budget,max_llm_calls=calls,
            model_identity=identity,require_complete=True)

    def test_complete_source_input_with_real_overflow_bisection(self):
        model=RecordingModel()
        original=model.call
        def call(messages,**kwargs):
            rows=re.findall(r"(?m)^(\d+) \| ",messages[-1]["content"])
            if len(rows)>3:
                raise RuntimeError("Ollama returned HTTP 400: the prompt is longer than the context length currently available to the model")
            return original(messages,**kwargs)
        with patch.object(model,"call",side_effect=call):
            answer=summarize_unit(model,self.budget,
                                  [f"{i} | a = {i}" for i in range(1,25)],
                                  context="logic.f90:1-24",limit=3000,source_lines=True)
        self.assertTrue(answer)
        self.assertEqual(model.numbered,set(range(1,25)))

    def test_oversized_line_never_sent_as_partial_semantic_input(self):
        budget=ModelContextBudget(num_ctx=512,num_predict=80,safety_tokens=40)
        with self.assertRaises(ValueError):
            summarize_unit(self.model,budget,["1 | "+"x"*2000],
                           context="logic.f90:1",limit=3000,source_lines=True)
        self.assertEqual(self.model.calls,[])

    def test_incomplete_children_do_not_publish_and_next_run_resumes(self):
        first=self.build(self.sid,calls=2)
        self.assertFalse(first["semantic_complete"])
        self.assertEqual(first["source_lines_semantic"],16)
        self.assertEqual(first["nodes_created"],0)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(0,conn.execute("SELECT count(*) FROM knowledge_tree_nodes").fetchone()[0])
        second=self.build(self.sid,calls=10)
        self.assertTrue(second["semantic_complete"],second)
        self.assertEqual(second["source_lines_semantic"],24)
        self.assertGreaterEqual(second["semantic_cache_hits"],2)
        self.assertEqual(self.model.numbered,set(range(1,25)))
        warm=self.build(self.sid,calls=1)
        self.assertTrue(warm["semantic_complete"])
        self.assertEqual(warm["llm_calls"],0)
        self.assertEqual(warm["source_lines_semantic"],24)

    def test_changed_source_reuses_only_identical_leaf_inputs(self):
        self.assertTrue(self.build(self.sid,calls=20)["semantic_complete"])
        lines=self.file.read_text(encoding="utf-8").splitlines()
        lines[11]="late_marker = 99"
        self.file.write_text("\n".join(lines)+"\n",encoding="utf-8")
        next_sid=self.store.capture()
        self.model.numbered.clear()
        updated=self.build(next_sid,calls=20)
        self.assertTrue(updated["semantic_complete"],updated)
        self.assertEqual(updated["source_lines_semantic"],24)
        self.assertEqual(self.model.numbered,set(range(9,17)))
        self.assertGreaterEqual(updated["semantic_cache_hits"],2)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual({self.sid,next_sid},
                {row[0] for row in conn.execute("SELECT DISTINCT snapshot_id FROM knowledge_tree_nodes")})
        self.model.numbered.clear()
        changed_model=self.build(next_sid,calls=20,identity="model@digest-B",
                                 revision="strict-other-model")
        self.assertTrue(changed_model["semantic_complete"])
        self.assertEqual(self.model.numbered,set(range(1,25)))
        self.assertEqual(changed_model["semantic_cache_hits"],0)

    def test_runtime_uses_completed_t3_to_find_source_with_no_raw_query_terms(self):
        lines=["ordinary = 0"]*110
        lines[100]="late_marker = 7"
        self.file.write_text("\n".join(lines)+"\n",encoding="utf-8")
        sid=self.store.capture()
        with patch("knowledge_semantics.model_identity",return_value="model@digest-A"):
            cold=knowledge_navigation(self.repo,"checkpoint recovery",
                snapshot_id=sid,version_db=self.db,candidate_paths=["logic.f90"],
                semantic_llm=self.model,semantic_max_calls=20)
            self.assertFalse(cold["diagnostics"],cold)
            self.assertTrue(cold["semantic_construction"]["files"]["logic.f90"]["semantic_complete"],cold)
            self.assertEqual(cold["files_scanned"]["logic.f90"]["root_tier"],"T3")
            self.assertEqual(self.model.numbered,set(range(1,111)))
            self.assertTrue(any(w["start_line"]<=101<=w["end_line"]
                                for w in cold["windows"]),cold)
            self.assertEqual(cold["citations"],[])
            count=len(self.model.calls)
            warm=knowledge_navigation(self.repo,"recovery checkpoint",
                snapshot_id=sid,version_db=self.db,candidate_paths=["logic.f90"],
                semantic_llm=self.model,semantic_max_calls=1)
            self.assertEqual(len(self.model.calls),count)
            self.assertEqual(warm["semantic_construction"]["complete_files"],1)
            self.assertEqual(warm["semantic_construction"]["llm_calls"],0)
            self.assertEqual(warm["citations"],[])


if __name__=="__main__":
    unittest.main()
