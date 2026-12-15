"""Final architecture integration tests. All models here are deterministic fakes."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from codebase import Repo
from context_inference import synthesize
from historical_feedback import HistoricalFeedback, map_source_range
from knowledge_investigation import knowledge_navigation
from repository_knowledge_tree import RepositoryKnowledgeTree
from semantic_citation_review import review_claims
from source_versions import SourceVersionStore


class FakeModel:
    model="fake"
    num_ctx=2048
    def __init__(self,answer="The code returns a value."):
        self.prompts=[]
        self.answer=answer
    def call(self,messages,**kwargs):
        self.prompts.append(messages[-1]["content"])
        return {"content":self.answer}


class KnowledgeAcceptanceTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        root=Path(t.name)/"project";root.mkdir()
        self.file=root/"logic.py"
        self.file.write_text("def run():\n    return 'old'\n",encoding="utf-8")
        (root/"other.py").write_text("x=1\n",encoding="utf-8")
        self.repo=Repo(root)
        self.db=Path(t.name)/"history.sqlite"
        self.store=SourceVersionStore(self.repo,self.db)
        self.a=self.store.capture()
        self.tree=RepositoryKnowledgeTree(self.repo,self.db)
        self.tree.add_node(node_id="A:leaf",snapshot_id=self.a,node_kind="segment",
            trust_tier="T3",status="source_bound",summary="Checkpoint recovery returns old.",
            path="logic.py",start_line=2,end_line=2,
            evidence=[{"path":"logic.py","start_line":2,"end_line":2}])

    def change(self):
        self.file.write_text("# moved\n"+"def run():\n    return 'new'\n",encoding="utf-8")
        return self.store.capture()

    def test_aggregate_reasoning_requires_all_linked_files_observed(self):
        llm=FakeModel("a.py:1 and b.py:1 are observed.")
        hints=[{"node_id":"module","paths":["a.py","b.py"],"summary":"Dispatch calls aggregation."},
               {"node_id":"outside","paths":["a.py","unseen.py"],"summary":"Unseen functionality."}]
        result=synthesize(llm,"Explain dispatch and aggregation","Use raw source only.",
            [("a.py",1,"1 | dispatch()"),("b.py",1,"1 | aggregate()")],aggregate_hints=hints)
        self.assertEqual(result["aggregate_hint_nodes_used"],["module"])
        self.assertEqual(set(result["visible_refs"]),{"a.py:1","b.py:1"})
        self.assertIn("Cross-file T3 hypotheses",llm.prompts[0])
        self.assertNotIn("Unseen functionality",llm.prompts[0])

    def test_cross_file_aggregate_is_used_in_final_reduction(self):
        llm=FakeModel("Observed implementation is at a.py:1 and b.py:1.")
        hints=[{"node_id":"project","paths":["a.py","b.py"],"summary":"Dispatch and aggregation connect."}]
        result=synthesize(llm,"Explain both files","Use raw source.",
            [("a.py",1,"1 | "+"a"*2200),("b.py",1,"1 | "+"b"*2200)],aggregate_hints=hints)
        self.assertEqual(result["source_batches"],2)
        self.assertTrue(result["reduction_complete"])
        self.assertEqual(result["aggregate_hint_nodes_used"],["project"])
        self.assertNotIn("Cross-file T3 hypotheses",llm.prompts[0])
        self.assertIn("Cross-file T3 hypotheses",llm.prompts[-1])

    def test_historical_lead_maps_shifted_source_not_old_citations(self):
        b=self.change()
        self.assertEqual(map_source_range(["def run():","    return 'old'"],
                                          ["# moved","def run():","    return 'new'"],2,2),(3,3))
        with patch("knowledge_semantics.model_identity",return_value="fake@digest"):
            nav=knowledge_navigation(self.repo,"checkpoint recovery",snapshot_id=b,version_db=self.db,
                candidate_paths=["other.py"],semantic_llm=FakeModel(),semantic_max_calls=0)
        self.assertIn("logic.py",nav["historical_knowledge_leads"]["paths"],nav)
        self.assertEqual(nav["historical_knowledge_leads"]["origins"]["logic.py"],self.a)
        self.assertTrue(any(w["path"]=="logic.py" and w["start_line"]<=3<=w["end_line"]
                             for w in nav["windows"]),nav)
        self.assertFalse(nav["semantic_hints"])
        self.assertEqual(nav["citations"],[])

    def test_reference_choice_is_explicit_and_not_latest_snapshot(self):
        history=HistoricalFeedback(self.repo,self.db)
        history.approve_reference("checkpoint","A:leaf","Reviewed version A behavior.")
        b=self.change()
        self.tree.add_node(node_id="B:leaf",snapshot_id=b,node_kind="segment",
            trust_tier="T3",status="source_bound",summary="Returns new.",
            path="logic.py",start_line=3,end_line=3,
            evidence=[{"path":"logic.py","start_line":3,"end_line":3}])
        self.file.write_text("def run():\n    return 'third'\n",encoding="utf-8")
        c=self.store.capture()
        report=history.compare_latest(c)
        self.assertEqual(report["source_snapshot"],b)
        self.assertEqual(report["reference_comparisons"][0]["source_snapshot"],self.a)
        self.assertEqual(history.references()[0]["node_id"],"A:leaf")
        self.assertEqual({x["source_snapshot"] for x in history.feedback(c)["conflicts"]},{self.a,b})
        self.assertFalse(report["semantic_verification"])

    def test_paired_model_review_requires_quotes_and_preserves_conflict(self):
        b=self.change()
        history=HistoricalFeedback(self.repo,self.db)
        history.compare(self.a,b)
        wrong=FakeModel(json.dumps({"verdict":"changed","quote_a":"return 'old'","quote_b":"invented"}))
        rejected=history.review_pending(b,wrong,paths=["logic.py"],model_identity="fake@digest",max_calls=1)
        self.assertEqual(rejected["reviews"][0]["status"],"unreviewed")
        model=FakeModel(json.dumps({"verdict":"changed","quote_a":"return 'old'","quote_b":"return 'new'"}))
        result=history.review_pending(b,model,paths=["logic.py"],model_identity="fake@digest",max_calls=1)
        self.assertEqual(result["reviews"][0]["verdict"],"changed")
        self.assertEqual(result["reviews"][0]["range_b"],[3,3])
        self.assertFalse(result["reviews"][0]["verified"])
        self.assertEqual(history.feedback(b)["conflicts"][0]["status"],"open")
        again=history.review_pending(b,model,paths=["logic.py"],model_identity="fake@digest",max_calls=1)
        self.assertEqual(again["llm_calls"],0)
        self.assertTrue(again["reviews"][0]["reused"])
        self.assertEqual(len(model.prompts),1)

    def test_rebuild_queue_only_advances_after_current_tree_published(self):
        b=self.change()
        history=HistoricalFeedback(self.repo,self.db)
        history.compare(self.a,b)
        absent=history.reconcile_current(b,{"files":{"logic.py":{"semantic_complete":False}}})
        self.assertEqual(absent["queue_status_changes"],0)
        from knowledge_investigation import enrich_candidate_knowledge
        with patch("knowledge_semantics.model_identity",return_value="fake@digest"):
            _,construction=enrich_candidate_knowledge(self.tree,b,["logic.py"],FakeModel(),16)
        self.assertEqual(construction["complete_files"],1,construction)
        actual=history.reconcile_current(b,construction)
        self.assertGreater(actual["queue_status_changes"],0)
        self.assertEqual(history.feedback(b)["rebuild_queue"][0]["status"],"rebuilt_pending_review")
        self.assertEqual(history.feedback(b)["conflicts"][0]["status"],"open")

    def test_citation_review_rejects_unseen_valid_lines_and_reports_unreviewed(self):
        llm=FakeModel(json.dumps({"verdict":"supported","supporting_quote":"return 'old'"}))
        review=review_claims(self.repo,self.a,answer="Returns old logic.py:2\nAnother claim logic.py:1",
            llm=llm,version_db=self.db,allowed_refs=["logic.py:1"],max_claims=1)
        self.assertEqual(review["results"][0]["citation_error"],"citation_not_model_visible")
        self.assertEqual(review["claims_not_reviewed"],1)
        self.assertEqual(llm.prompts,[])
        self.assertFalse(review["semantic_entailment_verified"])


if __name__=="__main__":
    unittest.main()
