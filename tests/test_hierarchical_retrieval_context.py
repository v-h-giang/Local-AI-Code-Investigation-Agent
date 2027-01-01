"""Regression for same-file multi-window, hierarchy and context overflow."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codebase import Repo
from context_inference import (distinct_windows, source_units, synthesize, request, reduce_findings,
                               observed_citation_refs, single_file_verification_leads, fits, _aggregate_context)
from knowledge_investigation import knowledge_navigation
from repository_knowledge_tree import RepositoryKnowledgeTree
from source_versions import SourceVersionStore
from local_workflow import CallBudgetExceeded


class FakeOllama:
    num_ctx=2048

    def __init__(self, max_lines=2, max_calls=100):
        self.max_lines=max_lines
        self.max_calls=max_calls
        self.calls=0
        self.overflow=0

    def call(self,messages,**kwargs):
        self.calls+=1
        if self.calls>self.max_calls:
            raise CallBudgetExceeded("fake call budget")
        prompt=messages[-1]["content"]
        import re
        lines=re.findall(r"(?m)^\s*(\d+) \| ",prompt)
        if len(lines)>self.max_lines:
            self.overflow+=1
            raise RuntimeError('Ollama returned HTTP 400: {"error":"the prompt is longer than the context length currently available to the model"}')
        if lines:
            return {"content":"Observed behavior in a.py:"+lines[-1]+"."}
        refs=re.findall(r"a\.py:\d+",prompt)
        return {"content":"Combined "+", ".join(dict.fromkeys(refs))+"."}


class MultiWindowContextTests(unittest.TestCase):
    def test_reduction_compacts_singleton_groups_and_covers_18_batches(self):
        llm=FakeOllama()
        # Long UTF-8 findings model the conservative estimator failing to
        # fit pairs at 2048 context even though each finding fits alone.
        findings=[{"text":"a.py:"+str(i)+" "+("điều kiện xử lý "*90)}
                  for i in range(1,19)]
        before=[dict(row) for row in findings]
        def call(messages,**kwargs):
            import re
            refs=list(dict.fromkeys(re.findall(r"a\.py:\d+",messages[-1]["content"])))
            return {"content":"Tổng hợp "+", ".join(refs)+"."}
        with patch.object(llm,"call",side_effect=call):
            result=reduce_findings(llm,"Explain workflow.",findings)
        self.assertTrue(result["reduction_complete"],result)
        self.assertEqual(result["represented_batch_ids"],list(range(1,19)))
        self.assertEqual(findings,before)
        self.assertTrue(any(x["stage"]=="compact" and x["status"]=="completed"
                            for x in result["reduction_trace"]))
        self.assertEqual(len(result["remaining_findings"]),1)
        for i in range(1,19):
            self.assertIn("a.py:"+str(i),result["answer"])

    def test_reduction_retries_real_overflow_with_smaller_groups(self):
        llm=FakeOllama()
        findings=[{"text":"a.py:"+str(i)+" observed fact."} for i in range(1,7)]
        def call(messages,**kwargs):
            import re
            groups=messages[-1]["content"].split("\n\n")
            if len(groups)>2:
                raise RuntimeError("Ollama returned HTTP 400: the prompt is longer than the context length currently available to the model")
            refs=list(dict.fromkeys(re.findall(r"a\.py:\d+",messages[-1]["content"])))
            return {"content":"Combined "+", ".join(refs)+"."}
        with patch.object(llm,"call",side_effect=call):
            result=reduce_findings(llm,"Explain workflow.",findings)
        self.assertTrue(result["reduction_complete"],result)
        self.assertGreater(result["overflow_retries"],0)
        self.assertEqual(result["represented_batch_ids"],list(range(1,7)))

    def test_final_reduction_rechecks_observed_control_flow_and_indices(self):
        llm=FakeOllama()
        findings=[{"text":"a.py:1 loop started","refs":["a.py:1"]},
                  {"text":"a.py:4 wrong summary, sleep inside handler","refs":["a.py:4","a.py:999"]}]
        units=[("a.py",1,"1 | while True:"),("a.py",2,"2 |     await sleep(1)"),
               ("a.py",3,"3 | except KeyboardInterrupt:"),("a.py",4,"4 |     log('shutdown')")]
        def call(messages,**kw):
            prompt=messages[-1]["content"]
            self.assertIn("Observed raw code for verification",prompt)
            self.assertIn("citations alone do not explain behavior",prompt)
            self.assertIn("indices and attributes",prompt)
            self.assertIn("exceptions, logging and cleanup",prompt)
            self.assertIn("2 |     await sleep(1)",prompt)
            self.assertIn("3 | except KeyboardInterrupt:",prompt)
            self.assertNotIn("999 |",prompt)
            return {"content":"a.py:2 waits in loop; a.py:4 logs shutdown."}
        with patch.object(llm,"call",side_effect=call):
            result=reduce_findings(llm,"Explain lifecycle",findings,observed_units=units)
        self.assertTrue(result["reduction_complete"])
        self.assertEqual(result["reduction_calls"],1)
        self.assertEqual(result["reduction_trace"][0]["raw_verification_refs"],
                         ["a.py:1","a.py:2","a.py:3","a.py:4"])

    def test_citation_ranges_require_complete_visible_span(self):
        allowed={"a.py:1","a.py:2","a.py:3","a.py:5","other.py:1"}
        self.assertEqual(observed_citation_refs("a.py:1-3 then a.py:2",allowed),
                         ["a.py:1","a.py:2","a.py:3"])
        self.assertEqual(observed_citation_refs(
            "a.py:3-1; a.py:3-5; a.py:1-101; a.py:1-999999999999; "
            "wrong/a.py:1; other.py:1",allowed),["other.py:1"])
        self.assertEqual(observed_citation_refs("a.py:0; a.py:1-; a.py:9",allowed),[])

    def test_single_file_shorthand_is_only_a_bounded_verification_lead(self):
        refs={"a.py:1","a.py:2","a.py:3","a.py:5"}
        text="FILE:1-3, FILE:3-5, FILE:3-1, FILE:1-101, FILE:9"
        self.assertEqual(single_file_verification_leads(text,refs),
                         ["a.py:1","a.py:2","a.py:3"])
        self.assertEqual(observed_citation_refs(text,refs),[])
        self.assertEqual(single_file_verification_leads(text,refs|{"b.py:1"}),[])
        self.assertEqual(single_file_verification_leads("FILE:1-",refs),[])

    def test_final_reduction_rechecks_shorthand_without_certifying_it(self):
        llm=FakeOllama()
        units=[("a.py",n,f"{n} | value_{n}=1") for n in (1,2,3,10,11,12)]
        findings=[{"text":"a.py:1 first assignment", "refs":["a.py:1"]},
                  {"text":"FILE:10-11 second assignment", "refs":[],
                   "verification_leads":["a.py:10","a.py:11","a.py:999"]}]
        def call(messages,**kw):
            prompt=messages[-1]["content"]
            self.assertIn("10 | value_10=1",prompt)
            self.assertIn("11 | value_11=1",prompt)
            self.assertNotIn("999 |",prompt)
            self.assertTrue(fits(llm,messages[0]["content"],prompt,kw["num_predict"]))
            return {"content":"Confirmed assignments at a.py:1 and a.py:10."}
        with patch.object(llm,"call",side_effect=call):
            result=reduce_findings(llm,"Explain assignments",findings,observed_units=units)
        trace=result["reduction_trace"][0]
        self.assertEqual(trace["raw_verification_anchor_refs"],["a.py:1"])
        self.assertEqual(trace["raw_verification_lead_refs"],["a.py:10","a.py:11"])
        self.assertEqual(trace["raw_verification_omitted_lead_refs"],[])
        self.assertEqual(findings[1]["refs"],[])

    def test_tight_single_file_t3_splits_once_without_losing_source(self):
        # All source fits alone but cannot carry the relevant full hint.
        units=[("a.py",n,f"{n} | field_{n} = '"+"x"*245+"'") for n in range(1,9)]
        hints=[{"path":"a.py","start_line":1,"end_line":4,"node_id":"learned",
                "summary":"Relevant description of fields: "+"observed field assignment. "*22}]
        def run(use_hints):
            llm=FakeOllama(max_lines=1000)
            def call(messages,**kw):
                self.assertTrue(fits(llm,messages[0]["content"],messages[-1]["content"],kw["num_predict"]))
                return {"content":"Observed assignment a.py:1."}
            with patch.object(llm,"call",side_effect=call):
                return synthesize(llm,"Explain fields","Read code.",units,
                                  semantic_hints=hints if use_hints else ())
        raw=run(False); t3=run(True)
        expected=[f"a.py:{n}" for n in range(1,9)]
        self.assertFalse(raw["t3_context_split"])
        self.assertTrue(t3["t3_context_split"])
        self.assertEqual(raw["source_batches"],1)
        self.assertEqual(t3["source_batches"],2)
        self.assertEqual(t3["semantic_hint_nodes_used"],["learned"])
        self.assertEqual(t3["visible_refs"],raw["visible_refs"])
        self.assertEqual(t3["visible_refs"],expected)
        self.assertFalse(t3["partial"])

    def test_aggregate_scope_prefix_does_not_duplicate_identical_body(self):
        llm=FakeOllama()
        body="Both files connect worker and handler.\nSource anchors: a.py:1; b.py:1."
        hints=[{"node_id":"repo","paths":["a.py","b.py"],
                "summary":"Scope: 2/2 source files in repository. Scope: 2/2 source files in module. "+body},
               {"node_id":"module","paths":["a.py","b.py"],
                "summary":"Scope: 2/2 source files in module. "+body},
               {"node_id":"partial","paths":["a.py","b.py"],
                "summary":"Scope: 2/3 source files in larger. "+body}]
        prompt,used=_aggregate_context("Explain handler",hints,{"a.py","b.py"},llm,
                                       "Read code","Source.",180)
        self.assertEqual(len(used),2)
        self.assertIn("partial",used)
        self.assertEqual(len(set(used)&{"repo","module"}),1)
        self.assertEqual(prompt.count(body),2) # distinct coverage is not deduped

    def test_final_reduction_retains_contiguous_context_around_span(self):
        llm=FakeOllama()
        lines={1:"try:",2:"    initialize()",3:"",4:"    # repeated operation",
               5:"    while condition:",6:"        process()",7:"except Stop:",
               8:"    record_error()",9:"",10:"finalize()",12:"not_in_same_region()"}
        units=[("control.py",n,f"{n} | {raw}") for n,raw in lines.items()]
        findings=[{"text":"Repeated operation at control.py:5-6.",
                   "refs":observed_citation_refs("control.py:5-6",
                          {f"control.py:{n}" for n in lines})},
                  {"text":"No relevant details in another batch.","refs":[]}]
        before=[dict(row) for row in findings]
        def call(messages,**kw):
            prompt=messages[-1]["content"]
            self.assertIn("2 |     initialize()",prompt)
            self.assertIn("8 |     record_error()",prompt)
            self.assertIn("10 | finalize()",prompt)
            self.assertNotIn("12 |",prompt)
            self.assertTrue(fits(llm,messages[0]["content"],prompt,kw["num_predict"]))
            return {"content":"Observed operation in control.py:5-6."}
        with patch.object(llm,"call",side_effect=call):
            result=reduce_findings(llm,"Explain lifecycle",findings,observed_units=units)
        self.assertEqual(result["reduction_calls"],1)
        self.assertEqual(result["represented_batch_ids"],[1,2])
        self.assertEqual(findings,before)
        trace=result["reduction_trace"][0]
        self.assertEqual(trace["raw_verification_anchor_refs"],["control.py:5","control.py:6"])
        self.assertEqual(trace["raw_verification_omitted_anchor_refs"],[])
        self.assertNotIn("control.py:12",trace["raw_verification_refs"])

    def test_final_verification_records_anchors_dropped_for_budget(self):
        llm=FakeOllama()
        # One valid but enormous raw line can't fit. Do not silently claim
        # that it was checked, or add model calls to compensate.
        units=[("a.py",1,"1 | "+"x"*5000),("a.py",2,"2 | value=1")]
        findings=[{"text":"a.py:1 operation","refs":["a.py:1"]},
                  {"text":"a.py:2 assignment","refs":["a.py:2"]}]
        with patch.object(llm,"call",return_value={"content":"a.py:2 assignment"}):
            result=reduce_findings(llm,"Explain",findings,observed_units=units)
        self.assertEqual(result["reduction_calls"],1)
        trace=result["reduction_trace"][0]
        self.assertEqual(trace["raw_verification_anchor_refs"],["a.py:1","a.py:2"])
        self.assertEqual(trace["raw_verification_refs"],["a.py:2"])
        self.assertEqual(trace["raw_verification_omitted_anchor_refs"],["a.py:1"])

    def test_synthesis_propagates_full_map_and_answer_ranges(self):
        llm=FakeOllama()
        with patch.object(llm,"call",return_value={"content":"Operation a.py:1-3."}):
            result=synthesize(llm,"Explain operation","Read source.",
                              [("a.py",n,f"{n} | value_{n}=1") for n in range(1,4)])
        expected=["a.py:1","a.py:2","a.py:3"]
        self.assertEqual(result["batch_findings"][0]["refs"],expected)
        self.assertEqual(result["source_citations"],expected)

    def test_reduction_empty_response_is_explicit_and_preserves_findings(self):
        llm=FakeOllama()
        findings=[{"text":"a.py:1 fact A."},{"text":"a.py:2 fact B."}]
        with patch.object(llm,"call",return_value={"content":""}):
            result=reduce_findings(llm,"Explain workflow.",findings)
        self.assertFalse(result["reduction_complete"])
        self.assertIn("unmerged-findings",result["reduction_reasons"])
        self.assertEqual(result["represented_batch_ids"],[1,2])
        self.assertEqual(len(result["remaining_findings"]),2)
        self.assertIn("fact A",result["answer"])
        self.assertIn("fact B",result["answer"])

    def test_reduction_call_limit_keeps_unmerged_findings(self):
        llm=FakeOllama(max_calls=0)
        findings=[{"text":"a.py:1 fact A."},{"text":"a.py:2 fact B."}]
        result=reduce_findings(llm,"Explain workflow.",findings)
        self.assertFalse(result["reduction_complete"])
        self.assertTrue(result["budget_exhausted"])
        self.assertIn("call-budget-exhausted",result["reduction_reasons"])
        self.assertEqual(result["represented_batch_ids"],[1,2])

    def test_distinct_same_file_windows_keep_primary_order(self):
        primary=[{"path":"a.py","start_line":1,"end_line":48},
                 {"path":"b.py","start_line":1,"end_line":48}]
        alt=[{"path":"a.py","start_line":2,"end_line":49},
             {"path":"a.py","start_line":101,"end_line":148},
             {"path":"a.py","start_line":201,"end_line":248}]
        out=distinct_windows(primary,alt)
        self.assertEqual([(x["path"],x["start_line"]) for x in out],
                         [("a.py",1),("b.py",1),("a.py",101),("a.py",201)])

    def test_2048_overflow_bisects_and_keeps_all_lines(self):
        units=[("a.py",i,f"{i} | value_{i} = {i}") for i in range(1,10)]
        llm=FakeOllama()
        result=synthesize(llm,"What is assigned?","Explain exact source.",units)
        self.assertGreater(llm.overflow,0)
        self.assertGreater(result["overflow_retries"],0)
        self.assertEqual(result["source_lines_analyzed"],9)
        self.assertEqual(len(result["visible_refs"]),9)
        self.assertFalse(result["omitted_refs"])
        self.assertFalse(result["partial"])
        self.assertTrue(set(result["source_citations"])<=set(result["visible_refs"]))

    def test_single_oversized_line_is_not_cited(self):
        llm=FakeOllama(max_lines=0)
        result=synthesize(llm,"What is assigned?","Explain source.",
                          [("a.py",1,"1 | value=1")])
        self.assertTrue(result["partial"])
        self.assertEqual(result["omitted_refs"],["a.py:1"])
        self.assertFalse(result["visible_refs"])
        self.assertFalse(result["source_citations"])

    def test_call_budget_exhaustion_is_explicit_partial(self):
        llm=FakeOllama(max_calls=1)
        units=[("a.py",i,f"{i} | value_{i}=1") for i in range(1,10)]
        result=synthesize(llm,"What is assigned?","Explain source.",units)
        self.assertTrue(result["budget_exhausted"])
        self.assertTrue(result["partial"])
        self.assertEqual(len(result["omitted_refs"])+len(result["visible_refs"]),9)

    def test_unrelated_http_error_not_retried(self):
        llm=FakeOllama()
        with patch.object(llm,"call",side_effect=RuntimeError("Ollama returned HTTP 500: internal error")) as call:
            with self.assertRaisesRegex(RuntimeError,"HTTP 500"):
                synthesize(llm,"Question","Explain",[("a.py",1,"1 | x=1")])
            self.assertEqual(call.call_count,1)

    def test_planner_retries_only_optional_sections(self):
        llm=FakeOllama()
        seen=[]
        def call(messages,**kwargs):
            prompt=messages[-1]["content"]
            seen.append(prompt)
            if "second hint" in prompt:
                raise RuntimeError("Ollama returned HTTP 400: the prompt is longer than the context length currently available to the model")
            return {"content":"{}"}
        with patch.object(llm,"call",side_effect=call):
            self.assertEqual(request(llm,"Planner","Required question",["first hint","second hint"])["content"],"{}")
        self.assertEqual(len(seen),2)
        self.assertIn("Required question",seen[-1])
        self.assertIn("first hint",seen[-1])

    def test_real_source_windows_deduplicate_without_truncating(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"src";root.mkdir()
            (root/"a.py").write_text("one = 1\ntwo = 2\nthree = 3\n",encoding="utf-8")
            repo=Repo(root)
            units,errors=source_units(repo,[{"path":"a.py","start_line":1,"end_line":2},
                                            {"path":"a.py","start_line":2,"end_line":3}])
            self.assertFalse(errors)
            self.assertEqual([line for _,line,_ in units],[1,2,3])
            self.assertTrue(units[-1][2].endswith("three = 3"))

    def test_lazy_tree_scans_late_regions_and_reuses_source_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"src";root.mkdir()
            lines=["ordinary = 0"]*220
            lines[74]="retry_backoff = 3"
            lines[179]="retry_backoff = 9"
            (root/"a.py").write_text("\n".join(lines)+"\n",encoding="utf-8")
            repo=Repo(root);db=Path(tmp)/"history.sqlite"
            store=SourceVersionStore(repo,db)
            sid=store.capture()
            result=knowledge_navigation(repo,"retry backoff",snapshot_id=sid,
                                        version_db=db,candidate_paths=["a.py"])
            self.assertFalse(result["diagnostics"])
            self.assertEqual(result["files_scanned"]["a.py"]["lines"],220)
            for line in (75,180):
                self.assertTrue(any(x["start_line"]<=line<=x["end_line"]
                                    for x in result["windows"]),result)
            self.assertEqual(result["citations"],[])
            again=knowledge_navigation(repo,"retry backoff",snapshot_id=sid,
                                       version_db=db,candidate_paths=["a.py"])
            self.assertEqual(result["windows"],again["windows"])

    def test_planner_terms_locate_source_with_different_vocabulary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"src";root.mkdir()
            lines=["ordinary = 0"]*180
            lines[159]="checkpoint_restore = True"
            (root/"a.py").write_text("\n".join(lines)+"\n",encoding="utf-8")
            repo=Repo(root);db=Path(tmp)/"history.sqlite"
            store=SourceVersionStore(repo,db)
            sid=store.capture()
            result=knowledge_navigation(
                repo,"Continue after interruption",snapshot_id=sid,version_db=db,
                candidate_paths=["a.py"],candidate_queries={"a.py":"checkpoint restore"})
            self.assertFalse(result["diagnostics"],result)
            self.assertTrue(result["files_scanned"]["a.py"]["planner_query_used"])
            self.assertTrue(any(w["start_line"]<=160<=w["end_line"]
                                for w in result["windows"]))

    def test_global_tree_leads_survive_full_primary_and_planner_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"src";root.mkdir()
            paths=[f"file_{i}.py" for i in range(12)]
            extra="global_match.py"
            for name in paths+[extra]:
                (root/name).write_text("checkpoint = 1\n",encoding="utf-8")
            repo=Repo(root);db=Path(tmp)/"history.sqlite"
            tree=RepositoryKnowledgeTree(repo,db);sid=tree.store.capture()
            tree.add_node(node_id="global",snapshot_id=sid,node_kind="file",trust_tier="T1",
                          summary="checkpoint recovery",path=extra,start_line=1,end_line=1,
                          status="source_bound",evidence=[{"path":extra,"start_line":1,"end_line":1}])
            result=knowledge_navigation(repo,"checkpoint",snapshot_id=sid,version_db=db,
                                        candidate_paths=paths)
            self.assertFalse(result["diagnostics"],result)
            self.assertEqual(set(result["files_scanned"]),set(paths+[extra]))
            self.assertTrue(any(w["path"]==extra for w in result["windows"]))

    def test_file_summary_descends_to_children_not_file_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"src";root.mkdir()
            lines=["ordinary = 0"]*220
            lines[99]="checkpoint_restore = True"
            lines[189]="checkpoint_restore = False"
            (root/"a.py").write_text("\n".join(lines)+"\n",encoding="utf-8")
            repo=Repo(root);db=Path(tmp)/"history.sqlite"
            tree=RepositoryKnowledgeTree(repo,db);sid=tree.store.capture()
            tree.add_node(node_id="file",snapshot_id=sid,node_kind="file",trust_tier="T3",
                          summary="checkpoint restore",path="a.py",start_line=1,end_line=220,
                          status="source_bound",evidence=[{"path":"a.py","start_line":1,"end_line":220}])
            for name,lo,hi in [("early",1,70),("middle",71,140),("late",141,220)]:
                tree.add_node(node_id=name,parent_id="file",snapshot_id=sid,node_kind="segment",
                              trust_tier="T3",summary="checkpoint restore" if lo>1 else "ordinary",
                              path="a.py",start_line=lo,end_line=hi,status="source_bound",
                              evidence=[{"path":"a.py","start_line":lo,"end_line":hi}])
            result=knowledge_navigation(repo,"checkpoint restore",snapshot_id=sid,
                                        version_db=db,candidate_paths=["a.py"])
            self.assertEqual(result["files_scanned"]["a.py"]["root_tier"],"T3")
            self.assertEqual(result["files_scanned"]["a.py"]["segments_scanned"],3)
            for line in (100,190):
                self.assertTrue(any(x["start_line"]<=line<=x["end_line"]
                                    for x in result["windows"]),result)
            self.assertFalse(any(x["start_line"]==1 for x in result["windows"]))


if __name__=="__main__":
    unittest.main()
