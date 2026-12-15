"""Focused regression for T06/T07/T10 and A/B semantic reasoning."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from codebase import Repo
from code_intelligence import build_intelligence
from context_inference import synthesize
from hierarchical_knowledge import build_snapshot_tree
from historical_feedback import HistoricalFeedback
from knowledge_investigation import knowledge_navigation, semantic_anchor_windows
from knowledge_semantics import staged_segments, search_staged_paths, stage_segment
from model_context_budget import ModelContextBudget
from repository_knowledge_tree import RepositoryKnowledgeTree
from source_partitions import semantic_snapshot_structure
from source_versions import SourceVersionStore


class Model:
    model="fake"
    num_ctx=2048
    def __init__(self):
        self.prompts=[]
    def call(self,messages,**kwargs):
        prompt=messages[-1]["content"]
        self.prompts.append(prompt)
        if "Prior T3 knowledge" in prompt:
            return {"content":"Verified current implementation: logic.py:2. Unknown logic.py:999."}
        return {"content":"This code implements checkpoint recovery and aggregation."}


class SemanticReasoningTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)/"src"
        root.mkdir()
        self.file=root/"logic.py"
        self.file.write_text("class Worker:\n    def run(self):\n        x = 1\n        return x\n\nasync def aggregate(values):\n    return sum(values)\n",encoding="utf-8")
        self.repo=Repo(root)
        self.db=Path(tmp.name)/"history.sqlite"
        self.out=Path(tmp.name)/"out"
        self.store=SourceVersionStore(self.repo,self.db)
        self.sid=self.store.capture()
        self.model=Model()
        self.budget=ModelContextBudget(num_ctx=2048,num_predict=128,
                                      safety_tokens=64,token_counter=lambda s:len(s)//3)

    def test_ast_index_has_complete_class_and_function_ranges(self):
        result=build_intelligence(self.repo,self.out,verbose=False)
        with closing(sqlite3.connect(result["index"])) as con:
            spans=set(con.execute("SELECT name,line,end_line FROM symbols WHERE path='logic.py'"))
        self.assertTrue({("Worker",1,4),("run",2,4),("aggregate",6,7)}<=spans,spans)

    def test_frozen_old_declaration_index_is_not_rewritten(self):
        self.store.record_index(self.sid,"logic.py",[
            {"entry_id":"legacy","name":"aggregate","kind":"function","start_line":6,"end_line":6}])
        parts,groups=semantic_snapshot_structure(self.store,self.sid,"logic.py",budget=self.budget)
        self.assertEqual([n for p in parts for n in range(p.start_line,p.end_line+1)],list(range(1,8)))
        self.assertIn(("aggregate",6,7),[(g["name"],g["start_line"],g["end_line"]) for g in groups])
        group=next(g for g in groups if g["name"]=="aggregate")
        self.assertEqual(group["index_entry_id"],"")
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT start_line,end_line FROM source_index_entries WHERE entry_id='legacy'").fetchone(),(6,6))

    def test_single_scope_parents_reuse_semantics_without_calls(self):
        root=self.file.parent
        self.file.write_text("def aggregate(values):\n    return sum(values)\n",encoding="utf-8")
        sid=SourceVersionStore(Repo(root),self.db).capture()
        report=build_snapshot_tree(Repo(root),sid,version_db=self.db,revision="single",
                paths=["logic.py"],llm=self.model,context_budget=self.budget,max_llm_calls=1,
                require_complete=True,model_identity="fake@digest")
        self.assertTrue(report["semantic_complete"],report)
        self.assertEqual(report["llm_calls"],1)
        self.assertEqual(report["source_lines_semantic"],2)

    def test_staged_leaf_is_available_before_whole_file_complete(self):
        with patch("knowledge_semantics.model_identity",return_value="fake@digest"):
            nav=knowledge_navigation(self.repo,"checkpoint recovery",snapshot_id=self.sid,
                version_db=self.db,candidate_paths=["logic.py"],semantic_llm=self.model,
                semantic_max_calls=1)
        self.assertEqual(nav["semantic_construction"]["complete_files"],0)
        self.assertGreater(len(nav["semantic_hints"]),0)
        self.assertEqual(nav["citations"],[])
        self.assertTrue(all(n["path"]=="logic.py" for n in nav["semantic_hints"]))
        revision=nav["semantic_construction"]["files"]["logic.py"]["revision"]
        self.assertTrue(staged_segments(self.db,self.sid,revision,"logic.py"))

    def test_reasoning_uses_semantic_hint_but_only_raw_citations(self):
        hints=[{"node_id":"current","path":"logic.py","start_line":1,"end_line":4,
                "summary":"Checkpoint recovery from current snapshot."},
               {"node_id":"unrelated","path":"elsewhere.py","start_line":1,"end_line":1,
                "summary":"Do not use this."}]
        result=synthesize(self.model,"Explain checkpoint recovery","Use raw evidence.",
            [("logic.py",2,"2 |     def run(self):")],semantic_hints=hints)
        self.assertEqual(result["semantic_hint_nodes_used"],["current"])
        self.assertEqual(result["semantic_hint_batches"],1)
        self.assertEqual(result["visible_refs"],["logic.py:2"])
        self.assertEqual(result["source_citations"],["logic.py:2"])
        self.assertNotIn("Do not use this",self.model.prompts[0])

    def test_hint_overflow_retries_raw_without_dropping_source(self):
        original=self.model.call
        def call(messages,**kwargs):
            if "Prior T3 knowledge" in messages[-1]["content"]:
                raise RuntimeError("Ollama returned HTTP 400: the prompt is longer than the context length currently available to the model")
            return original(messages,**kwargs)
        with patch.object(self.model,"call",side_effect=call):
            result=synthesize(self.model,"Explain","Use raw evidence.",
               [("logic.py",2,"2 |     def run(self):")],semantic_hints=[
                {"node_id":"current","path":"logic.py","start_line":1,"end_line":4,
                 "summary":"Prior knowledge."}])
        self.assertEqual(result["source_lines_analyzed"],1)
        self.assertEqual(result["semantic_hint_batches"],0)
        self.assertEqual(result["overflow_retries"],1)
        self.assertFalse(result["partial"])

    def test_latest_historical_t3_is_compared_without_promoting_old_evidence(self):
        a=build_snapshot_tree(self.repo,self.sid,version_db=self.db,revision="version-A",
                paths=["logic.py"],llm=self.model,context_budget=self.budget,max_llm_calls=20,
                require_complete=True,model_identity="fake@digest")
        self.assertTrue(a["semantic_complete"],a)
        self.file.write_text(self.file.read_text().replace("sum(values)","max(values)"),encoding="utf-8")
        current=SourceVersionStore(Repo(self.file.parent),self.db).capture()
        h=HistoricalFeedback(Repo(self.file.parent),self.db)
        comparison=h.compare_latest(current)
        self.assertEqual(comparison["source_snapshot"],self.sid)
        self.assertGreater(comparison["created"],0)
        self.assertFalse(comparison["semantic_verification"])
        self.assertTrue(h.feedback(current)["rebuild_queue"])
        b=build_snapshot_tree(Repo(self.file.parent),current,version_db=self.db,revision="version-B",
                paths=["logic.py"],llm=self.model,context_budget=self.budget,max_llm_calls=20,
                require_complete=True,model_identity="fake@digest")
        self.assertTrue(b["semantic_complete"],b)
        self.assertGreater(b["semantic_cache_hits"],0)
        self.assertIn("sum(values)",self.store.read_raw(self.sid,"logic.py").decode())
        self.assertIn("max(values)",self.store.read_raw(current,"logic.py").decode())


    def test_staged_search_migrates_old_rows_and_is_snapshot_specific(self):
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("""CREATE TABLE knowledge_semantic_segments(
                snapshot_id INTEGER, revision TEXT, path TEXT, start_line INTEGER,
                end_line INTEGER, summary TEXT,
                PRIMARY KEY(snapshot_id,revision,path,start_line,end_line))""")
            con.execute("INSERT INTO knowledge_semantic_segments VALUES (?,?,?,?,?,?)",
                (self.sid,"old","logic.py",1,4,"Specialist checkpoint recovery."))
        self.assertEqual(search_staged_paths(self.db,self.sid,{"checkpoint"}),["logic.py"])
        self.assertEqual(search_staged_paths(self.db,self.sid,{"checkpoint"},exclude=["logic.py"]),[])
        self.assertEqual(search_staged_paths(self.db,self.sid+1,{"checkpoint"}),[])
        stage_segment(self.db,self.sid,"old","logic.py",5,7,"Result aggregation.")
        stage_segment(self.db,self.sid,"old","logic.py",5,7,"Result aggregation.")
        self.assertEqual(search_staged_paths(self.db,self.sid,{"aggregation"}),["logic.py"])
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM knowledge_semantic_segment_search").fetchone()[0],2)

    def test_second_question_discovers_partial_knowledge_outside_initial_candidates(self):
        (self.file.parent/"unrelated.py").write_text("x = 1\n",encoding="utf-8")
        sid=self.store.capture()
        with patch("knowledge_semantics.model_identity",return_value="fake@digest"):
            first=knowledge_navigation(self.repo,"checkpoint recovery",snapshot_id=sid,
                version_db=self.db,candidate_paths=["logic.py"],semantic_llm=self.model,
                semantic_max_calls=1)
            self.assertEqual(first["semantic_construction"]["complete_files"],0)
            self.assertTrue(first["semantic_hints"])
            before=len(self.model.prompts)
            second=knowledge_navigation(self.repo,"How is the checkpoint handled?",snapshot_id=sid,
                version_db=self.db,candidate_paths=["unrelated.py"],semantic_llm=self.model,
                semantic_max_calls=0)
            self.assertIn("logic.py",second["staged_knowledge_leads"])
            self.assertIn("logic.py",second["files_scanned"])
            self.assertTrue(any(n["path"]=="logic.py" for n in second["semantic_hints"]))
            self.assertEqual(second["citations"],[])
            self.assertEqual(len(self.model.prompts),before)
            self.file.write_text(self.file.read_text()+"\n# changed\n",encoding="utf-8")
            new_sid=self.store.capture()
            third=knowledge_navigation(self.repo,"How is the checkpoint handled?",snapshot_id=new_sid,
                version_db=self.db,candidate_paths=["unrelated.py"],semantic_llm=self.model,
                semantic_max_calls=0)
            self.assertNotIn("logic.py",third["staged_knowledge_leads"])

    def test_semantic_anchors_trace_only_relevant_in_range_coordinates(self):
        lines=["pass"]*100
        nodes=[{"path":"logic.py","start_line":1,"end_line":100,
            "summary":"Aggregation uses a reducer at logic.py:80. Other behavior at logic.py:3.\n"
                      "Aggregation at logic.py:999.\nAggregation at other.py:10."}]
        anchors=semantic_anchor_windows("logic.py",lines,nodes,{"aggregation"})
        self.assertEqual(len(anchors),1,anchors)
        self.assertLessEqual(anchors[0]["start_line"],80)
        self.assertGreaterEqual(anchors[0]["end_line"],80)
        self.assertEqual(anchors[0]["origin"],"hierarchical-semantic-anchor")

    def test_identical_parent_and_leaf_hints_do_not_repeat_prompt(self):
        hints=[{"node_id":"file","path":"logic.py","start_line":1,"end_line":7,
                "summary":"Checkpoint recovery from current snapshot."},
               {"node_id":"leaf","path":"logic.py","start_line":1,"end_line":4,
                "summary":"Checkpoint recovery from current snapshot."}]
        result=synthesize(self.model,"Explain checkpoint recovery","Use raw evidence.",
            [("logic.py",2,"2 |     def run(self):")],semantic_hints=hints)
        self.assertEqual(result["semantic_hint_nodes_used"],["leaf"])
        self.assertEqual(self.model.prompts[0].count("Checkpoint recovery from current snapshot."),1)


    def test_integrated_module_project_reuses_files_learned_in_distinct_questions(self):
        from knowledge_investigation import enrich_candidate_knowledge
        root=self.file.parent
        (root/"a.py").write_text("def dispatch():\n    return 1\n",encoding="utf-8")
        (root/"b.py").write_text("def aggregate():\n    return 2\n",encoding="utf-8")
        repo=Repo(root)
        sid=SourceVersionStore(repo,self.db).capture()
        tree=RepositoryKnowledgeTree(repo,self.db)
        with patch("knowledge_semantics.model_identity",return_value="fake@digest"):
            first,one=enrich_candidate_knowledge(tree,sid,["a.py"],self.model,16)
            self.assertEqual(one["complete_files"],1,one)
            self.assertIsNone(one["aggregation"]["project"])
            second,two=enrich_candidate_knowledge(tree,sid,["b.py"],self.model,16)
            self.assertEqual(set(second),{"b.py"})
            self.assertEqual(two["complete_files"],1,two)
            combined=two["aggregation"]
            self.assertTrue(combined["project_completed"],combined)
            self.assertEqual(combined["files_learned"],2)
            self.assertEqual(combined["llm_calls"],1)
            module=combined["modules"]["."]
            project=combined["project"]
            self.assertEqual(module["scope"]["paths"],["a.py","b.py"])
            self.assertEqual(module["scope"]["snapshot_files"],3)
            self.assertIn("2/3",project["summary"])
            self.assertEqual({n["node_id"] for n in tree.children(module["node_id"])},
                             {first["a.py"]["node_id"],second["b.py"]["node_id"]})
            self.assertEqual([n["node_id"] for n in tree.children(project["node_id"])],
                             [module["node_id"]])
            self.assertEqual({ev["path"] for ev in tree.source_refs(project["node_id"])},
                             {"a.py","b.py"})
            before=len(self.model.prompts)
            _,warm=enrich_candidate_knowledge(tree,sid,["b.py"],self.model,0)
            self.assertEqual(warm["llm_calls"],0)
            self.assertEqual(len(self.model.prompts),before)
            self.assertEqual(warm["aggregation"]["project"]["node_id"],project["node_id"])
            self.assertTrue(warm["aggregation"]["project"]["reused"])
            # A change creates a new snapshot; no old aggregate can be reused
            # as a node in B, although unchanged semantic input can be reused.
            (root/"b.py").write_text("def aggregate():\n    return 3\n",encoding="utf-8")
            new_repo=Repo(root)
            new_sid=SourceVersionStore(new_repo,self.db).capture()
            new_tree=RepositoryKnowledgeTree(new_repo,self.db)
            _,fresh=enrich_candidate_knowledge(new_tree,new_sid,["a.py","b.py"],self.model,16)
            self.assertTrue(fresh["aggregation"]["project_completed"],fresh)
            self.assertNotEqual(fresh["aggregation"]["project"]["node_id"],project["node_id"])
            self.assertTrue(all(n["snapshot_id"]==new_sid for n in
                new_tree.children(fresh["aggregation"]["project"]["node_id"])))
            self.assertGreater(fresh["cache_hits"],0)

    def test_integrated_knowledge_does_not_publish_project_on_budget_exhaustion(self):
        from knowledge_investigation import enrich_candidate_knowledge
        root=self.file.parent
        (root/"a.py").write_text("def dispatch():\n    return 1\n",encoding="utf-8")
        (root/"b.py").write_text("def aggregate():\n    return 2\n",encoding="utf-8")
        repo=Repo(root)
        sid=SourceVersionStore(repo,self.db).capture()
        tree=RepositoryKnowledgeTree(repo,self.db)
        with patch("knowledge_semantics.model_identity",return_value="fake@digest"):
            _,report=enrich_candidate_knowledge(tree,sid,["a.py","b.py"],self.model,2)
            self.assertEqual(report["complete_files"],2,report)
            self.assertEqual(report["llm_calls"],2)
            self.assertFalse(report["aggregation"]["project_completed"])
            self.assertIn("reason",report["aggregation"]["modules"]["."])
            _,retry=enrich_candidate_knowledge(tree,sid,["b.py"],self.model,1)
            self.assertTrue(retry["aggregation"]["project_completed"],retry)
            self.assertEqual(retry["llm_calls"],1)


    def test_project_composes_distinct_directory_modules(self):
        from knowledge_investigation import enrich_candidate_knowledge
        root=self.file.parent
        for folder,name in (("dispatch","send"),("aggregate","collect")):
            (root/folder).mkdir()
            (root/folder/"logic.py").write_text(
                f"def {name}():\n    return 1\n",encoding="utf-8")
        repo=Repo(root)
        sid=SourceVersionStore(repo,self.db).capture()
        tree=RepositoryKnowledgeTree(repo,self.db)
        paths=["dispatch/logic.py","aggregate/logic.py"]
        with patch("knowledge_semantics.model_identity",return_value="fake@digest"):
            _,report=enrich_candidate_knowledge(tree,sid,paths,self.model,16)
            result=report["aggregation"]
            self.assertTrue(result["project_completed"],result)
            self.assertEqual(result["modules_completed"],2)
            self.assertEqual(result["llm_calls"],1)
            project=result["project"]
            self.assertEqual(project["scope"]["paths"],sorted(paths))
            children=tree.children(project["node_id"])
            self.assertEqual(len(children),2)
            self.assertEqual({n["node_kind"] for n in children},{"module"})
            self.assertEqual({f["path"] for n in children for f in tree.children(n["node_id"])},set(paths))
            self.assertEqual({r["path"] for r in tree.source_refs(project["node_id"])},set(paths))


if __name__=="__main__":
    unittest.main()
