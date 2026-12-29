"""Regression for navigation of learned dependencies and bounded reasoning."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from codebase import Repo
from context_inference import synthesize
from knowledge_investigation import semantic_anchor_windows,knowledge_navigation
from knowledge_cli import learn_files
from repository_knowledge_tree import RepositoryKnowledgeTree

class Model:
    model="fixture"
    num_ctx=2048
    calls_used=0
    def call(self,messages,**kwargs):
        self.calls_used+=1
        text=messages[-1]["content"]
        if "workflow.py" in text and "Child" in text:
            content="run_specialists computes a total by calling specialists and combine."
        elif "combine.py" in text:
            content="combine returns sum(results)."
        elif "specialists.py" in text:
            content="specialists returns len(request) + 3."
        else:
            content="run_specialists calls specialists and combine."
        return {"content":content,"_done_reason":"stop"}

class T10NavigationTests(unittest.TestCase):
    def test_path_mentions_do_not_turn_blank_lines_into_anchors(self):
        path="long/worker.py"
        lines=["credential = None","","","while True:","    pause()"]
        nodes=[{"path":path,"start_line":2,"end_line":3,"summary":f"No code present at {path}:2-3"},
               {"path":path,"start_line":1,"end_line":1,"summary":f"{path}:1 credential is selected"},
               {"path":path,"start_line":4,"end_line":5,"summary":f"{path}:4 while True keeps process alive"}]
        hits=semantic_anchor_windows(path,lines,nodes,{"worker","credential","process"})
        self.assertEqual({(w["start_line"],w["end_line"]) for w in hits},{(1,1),(4,5)})

    def test_short_integrated_dependency_retrieved_without_literal_query_terms(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"src";root.mkdir()
            (root/"workflow.py").write_text("def run_specialists(request):\n    return combine(specialists(request))\n")
            (root/"specialists.py").write_text("def specialists(request):\n    return len(request)+3\n")
            (root/"combine.py").write_text("def combine(results):\n    return sum(results)\n")
            model=Model();tree=RepositoryKnowledgeTree(Repo(root),root.parent/"db.sqlite");sid=tree.store.capture()
            with patch("knowledge_semantics.model_identity",return_value="fixture@digest"):
                report=learn_files(tree,sid,["workflow.py","specialists.py","combine.py"],model)
                self.assertTrue(report["complete"],report)
                # Force a genuine integrated project hit; test bounded child
                # traversal independently of FTS ranking variations.
                node=report["rounds"][-1]["aggregation"]["project"]
                with patch.object(RepositoryKnowledgeTree,"search_nodes",return_value=[node]),patch("knowledge_investigation.search_staged_paths",return_value=[]):
                    before=model.calls_used
                    nav=knowledge_navigation(Repo(root),"run_specialists total",snapshot_id=sid,version_db=tree.path,
                        candidate_paths=["workflow.py"],semantic_llm=model,semantic_max_calls=0)
            self.assertEqual(model.calls_used,before)
            self.assertEqual(set(w["path"] for w in nav["windows"]),{"workflow.py","specialists.py","combine.py"})
            self.assertTrue(any(w["origin"]=="integrated-dependency" for w in nav["windows"]))
            self.assertLessEqual(len(nav["windows"]),9)

    def test_small_aggregate_survives_top_fts_miss(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"src";root.mkdir()
            (root/"workflow.py").write_text("def run_specialists(request):\n    return combine(specialists(request))\n")
            (root/"specialists.py").write_text("def specialists(request):\n    return len(request)+3\n")
            (root/"combine.py").write_text("def combine(results):\n    return sum(results)\n")
            model=Model();tree=RepositoryKnowledgeTree(Repo(root),root.parent/"db.sqlite");sid=tree.store.capture()
            with patch("knowledge_semantics.model_identity",return_value="fixture@digest"):
                report=learn_files(tree,sid,["workflow.py","specialists.py","combine.py"],model)
                self.assertTrue(report["complete"])
                # The project and combine file are absent from top FTS hits.
                with patch.object(RepositoryKnowledgeTree,"search_nodes",return_value=[]),patch("knowledge_investigation.search_staged_paths",return_value=[]):
                    before=model.calls_used
                    nav=knowledge_navigation(Repo(root),"run_specialists total",snapshot_id=sid,version_db=tree.path,
                        candidate_paths=["workflow.py"],semantic_llm=model,semantic_max_calls=0)
            self.assertEqual(model.calls_used,before)
            self.assertEqual({w["path"] for w in nav["windows"]},{"workflow.py","specialists.py","combine.py"})

    def test_long_path_citations_round_trip_without_changing_source(self):
        path="python/samples/04-hosting/durabletask/05_multi_agent_orchestration_concurrency/worker.py"
        model=Model()
        units=[(path,104," 104 | session = agent.create_session()")]
        hints=[{"path":path,"start_line":104,"end_line":104,"node_id":"hint","summary":path+":104 session"}]
        with patch.object(model,"call",return_value={"content":"Creates session T10Src1.src:104.","_done_reason":"stop"}) as call:
            r=synthesize(model,"what happens?","Use code",units,semantic_hints=hints)
        prompt=call.call_args.args[0][-1]["content"]
        self.assertIn("FILE: T10Src1.src",prompt)
        self.assertNotIn(path,prompt)
        self.assertIn(units[0][2],prompt)
        self.assertIn(path+":104",r["answer"])
        self.assertEqual(r["source_citations"],[path+":104"])
        self.assertEqual(r["visible_refs"],[path+":104"])
        self.assertEqual(r["observed_sources"],[{"path":path,"content":units[0][2]}])
        self.assertEqual(r["citation_path_aliases"],{"T10Src1.src":path})

    def test_unknown_alias_not_certified(self):
        path="python/samples/04-hosting/durabletask/05_multi_agent_orchestration_concurrency/worker.py"
        with patch.object(Model,"call",return_value={"content":"T10Src99.src:104 T10Src1.src:999","_done_reason":"stop"}):
            r=synthesize(Model(),"what happens?","Use code",[(path,104,"104 | session=create()")])
        self.assertEqual(r["source_citations"],[])
        self.assertIn("T10Src99.src:104",r["answer"])
        self.assertIn(path+":999",r["answer"])

    def test_repeated_cut_recovers_by_bounded_line_split(self):
        model=Model()
        units=[("a.py",i,f"{i} | x={i}") for i in range(1,9)]
        def call(messages,**kw):
            prompt=messages[-1]["content"]
            if "1 | x=1" in prompt and "8 | x=8" in prompt:
                return {"content":"cut","_done_reason":"length"}
            return {"content":"Relevant code a.py:1" if "1 | x=1" in prompt else "Relevant code a.py:8","_done_reason":"stop"}
        with patch.object(model,"call",side_effect=call):
            r=synthesize(model,"what happens?","Use code",units)
        self.assertFalse(r["partial"],r)
        self.assertEqual(r["source_lines_analyzed"],8)
        self.assertEqual(r["output_length_splits"],1)

    def test_numeric_derivation_calculated_not_guessed(self):
        model=Model()
        units=[("a.py",1,"1 | return x + 3"),("b.py",2,"2 | return x * 2"),("c.py",3,"3 | return sum(results)")]
        with patch.object(model,"call",return_value={"content":"CALC: sum([4+3,4*2])\nEVIDENCE: a.py:1, b.py:2, c.py:3","_done_reason":"stop"}) as call:
            r=synthesize(model,"What number is returned for input 4?","Use code",units)
        self.assertFalse(r["partial"],r)
        self.assertEqual(r["numeric_calculation"]["value"],"15")
        self.assertTrue(r["numeric_calculation"]["arithmetic_verified"])
        self.assertFalse(r["numeric_calculation"]["source_entailment_verified"])
        self.assertIn("Calculated result: 15.",r["answer"])
        self.assertEqual(call.call_count,1)

    def test_numeric_repair_changes_instruction_and_maps_ids(self):
        model=Model()
        units=[("a.py",1,"1 | return x + 3"),("b.py",2,"2 | return x * 2"),("c.py",3,"3 | return sum(results)")]
        out=[{"content":"CALC: len(4)+3+len(4)*2\nEVIDENCE: 5:2, 6:6, 1:2","_done_reason":"stop"},
             {"content":"CALC: sum([4+3,4*2])\nEVIDENCE: E1, E2, E3","_done_reason":"stop"}]
        with patch.object(model,"call",side_effect=out) as call:
            r=synthesize(model,"What number is returned for length 4?","Use code",units)
        self.assertFalse(r["partial"],r)
        self.assertEqual(r["numeric_calculation"]["value"],"15")
        self.assertEqual(r["numeric_calculation"]["refs"],["a.py:1","b.py:2","c.py:3"])
        self.assertIn("[E1] 1 | return x + 3",call.call_args_list[0].args[0][-1]["content"])
        self.assertIn("Previous response rejected",call.call_args_list[1].args[0][0]["content"])

    def test_numeric_unknown_evidence_id_is_rejected(self):
        from numeric_reasoning import validate_calculation
        with self.assertRaises(ValueError):
            validate_calculation("CALC: 4+3\nEVIDENCE: E9",{"a.py:1"},{"E1":"a.py:1"})

    def test_hint_fragment_can_fit_without_unseen_citations(self):
        model=Model()
        hints=[{"path":"a.py","start_line":1,"end_line":10,"summary":"a.py:1 contains checkpoint. a.py:10 is unrelated.","node_id":"fragment"}]
        with patch.object(model,"call",return_value={"content":"a.py:1 checkpoint","_done_reason":"stop"}) as call:
            r=synthesize(model,"what checkpoint?","Use code",[("a.py",1,"1 | checkpoint=1")],semantic_hints=hints)
        self.assertIn("a.py:1 contains checkpoint",call.call_args.args[0][-1]["content"])
        self.assertNotIn("a.py:10",call.call_args.args[0][-1]["content"])
        self.assertEqual(r["semantic_hint_nodes_used"],["fragment"])

    def test_numeric_invalid_and_unseen_fail_closed(self):
        from numeric_reasoning import evaluate
        for expr in ("14","__import__('os')","2**1000","sum([1]*1000)","1/0"):
            with self.assertRaises((ValueError,ZeroDivisionError)):
                evaluate(expr)
        model=Model()
        with patch.object(model,"call",return_value={"content":"CALC: 4+3\nEVIDENCE: a.py:99","_done_reason":"stop"}) as call:
            r=synthesize(model,"What number is returned for input 4?","Use code",[("a.py",1,"1 | return x+3")])
        self.assertTrue(r["partial"])
        self.assertFalse(r["numeric_calculation"]["arithmetic_verified"])
        self.assertEqual(r["visible_refs"],[])
        self.assertEqual(call.call_count,2)

    def test_t3_explicit_unseen_coordinate_not_sent(self):
        model=Model()
        hints=[{"path":"a.py","start_line":1,"end_line":10,"summary":"a.py:1 and a.py:10 contain values","node_id":"outside"},
               {"path":"a.py","start_line":1,"end_line":1,"summary":"a.py:1 contains value","node_id":"inside"}]
        with patch.object(model,"call",return_value={"content":"a.py:1 value","_done_reason":"stop"}) as call:
            r=synthesize(model,"what happens?","Use code",[("a.py",1,"1 | x=1")],semantic_hints=hints)
        self.assertNotIn("a.py:10",call.call_args.args[0][-1]["content"])
        self.assertEqual(r["semantic_hint_nodes_used"],["inside"])

    def test_truncated_source_answer_not_marked_complete(self):
        model=Model()
        with patch.object(model,"call",return_value={"content":"partial a.py:1","_done_reason":"length"}) as call:
            r=synthesize(model,"what happens?","Use code", [("a.py",1,"1 | x=1")])
        self.assertTrue(r["partial"])
        self.assertEqual(r["visible_refs"],[])
        self.assertEqual(call.call_count,2)

    def test_concise_retry_keeps_same_raw_source(self):
        model=Model()
        with patch.object(model,"call",side_effect=[{"content":"cut","_done_reason":"length"},{"content":"Assigns x a.py:1.","_done_reason":"stop"}]) as call:
            r=synthesize(model,"what happens?","Use code", [("a.py",1,"1 | x=1")])
        self.assertFalse(r["partial"])
        self.assertEqual(r["visible_refs"],["a.py:1"])
        self.assertEqual(call.call_args_list[0].args[0][-1],call.call_args_list[1].args[0][-1])
        self.assertEqual(call.call_args_list[0].kwargs["num_predict"],call.call_args_list[1].kwargs["num_predict"])

class T10HarnessTests(unittest.TestCase):
    def test_range_citations_expanded_and_invalid_kept(self):
        from scripts.t07.reasoning import expanded_refs
        self.assertEqual(expanded_refs("See a.py:2-4 and b.py:9-1."),
                         {"a.py:2","a.py:3","a.py:4","b.py:9-1"})

    def test_real_api_metrics_retained_and_missing_not_estimated(self):
        import json,io
        from scripts.t07.accept import TraceModel,emit
        from scripts.t07.reasoning import trace_usage
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp);model=TraceModel(p,64,True);model.case="A1:raw"
            payload={"message":{"role":"assistant","content":"a.py:1"},"done_reason":"stop",
                     "prompt_eval_count":123,"eval_count":9}
            with patch("agent_core.request.urlopen",return_value=io.BytesIO(json.dumps(payload).encode())):
                self.assertEqual(model.call([{"role":"user","content":"question"}],tools=False)["content"],"a.py:1")
            self.assertEqual(trace_usage(p/"calls.jsonl",model.case)["prompt_eval_count"],123)
            self.assertEqual(trace_usage(p/"calls.jsonl",model.case)["eval_count"],9)
            emit(p/"calls.jsonl",{"event":"start","case":model.case,"call":2})
            self.assertIsNone(trace_usage(p/"calls.jsonl",model.case)["prompt_eval_count"])

if __name__=="__main__":unittest.main()
