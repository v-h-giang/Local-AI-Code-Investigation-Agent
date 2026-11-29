"""Offline semantic citation review; no model and no network required."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from codebase import Repo
from semantic_citation_review import extract_claims, review_claims
from source_versions import SourceVersionStore


class FakeJudge:
    def __init__(self,verdict="supported",quote="return 2"):
        self.verdict=verdict
        self.quote=quote
        self.calls=0
    def call(self,messages,tools=False,num_predict=180):
        self.calls+=1
        return {"content":json.dumps({"verdict":self.verdict,
                                      "supporting_quote":self.quote})}


class CitationReviewTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root=Path(t.name)
        self.source=self.root/"calc.py"
        self.source.write_text("def fee():\n    return 2\n",encoding="utf-8")
        self.repo=Repo(self.root)
        self.db=self.root.parent/(self.root.name+"_history.sqlite")
        self.store=SourceVersionStore(self.repo,self.db)
        self.a=self.store.capture()

    def test_source_verification_precedes_model_judgment(self):
        judge=FakeJudge()
        result=review_claims(self.repo,self.a,
            claims=[{"statement":"The function returns two.",
                     "refs":["calc.py:2"]}],llm=judge,version_db=self.db)
        self.assertEqual("model_review_supported",result["results"][0]["status"])
        self.assertFalse(result["semantic_entailment_verified"])
        self.assertTrue(result["human_review_required"])
        self.assertEqual(1,judge.calls)

    def test_model_quote_must_appear_verbatim_in_observed_source(self):
        fake=FakeJudge(quote="return 42")
        result=review_claims(self.repo,self.a,
            claims=[{"statement":"It returns 42.", "refs":["calc.py:2"]}],
            llm=fake,version_db=self.db)
        self.assertEqual("invalid_judge_quote",result["results"][0]["status"])
        self.assertEqual(0,result["model_supported_count"])

    def test_exact_multiline_quote_accepts_original_source_indentation(self):
        self.source.write_text(
            "def fee():\\n    if not values:\\n        return []\\n",
            encoding="utf-8")
        # Refresh immutable source snapshot with actual test fixture bytes.
        snapshot=self.store.capture()
        judge=FakeJudge(quote="if not values:\\n        return []")
        result=review_claims(
            self.repo,snapshot,
            claims=[{"statement":"When empty, return an empty list.",
                     "refs":["calc.py:2-3"]}],
            llm=judge,version_db=self.db)
        self.assertEqual("model_review_supported",result["results"][0]["status"])
        self.assertEqual(1,judge.calls)

    def test_multiline_quote_cannot_combine_unrelated_reference_ranges(self):
        self.source.write_text(
            "def fee():\\n    if not values:\\n        return []\\n",
            encoding="utf-8")
        snapshot=self.store.capture()
        judge=FakeJudge(quote="if not values:\\n        return []")
        result=review_claims(
            self.repo,snapshot,
            claims=[{"statement":"When empty, return an empty list.",
                     "refs":["calc.py:2","calc.py:3"]}],
            llm=judge,version_db=self.db)
        self.assertEqual("invalid_judge_quote",result["results"][0]["status"])

    def test_version_changed_rejects_old_ref_without_model_call(self):
        self.source.write_text("def fee():\n    return 99\n",encoding="utf-8")
        self.store.capture()
        fake=FakeJudge()
        result=review_claims(self.repo,self.a,
            claims=[{"statement":"Returns two.", "refs":["calc.py:2"]}],
            llm=fake,version_db=self.db)
        self.assertEqual("invalid_citation",result["results"][0]["status"])
        self.assertEqual(0,fake.calls)

    def test_unsupported_citation_and_uncited_claim_fail_closed(self):
        data=review_claims(self.repo,self.a,
             answer="Invalid reference calc.py:999.\nNo citation anywhere.",
             llm=FakeJudge(),version_db=self.db)
        self.assertEqual(["invalid_citation","uncited_claim"],
                         [x["status"] for x in data["results"]])

    def test_ranges_supported_only_when_short_and_within_source(self):
        fake=FakeJudge("contradicted","return 2")
        yes=review_claims(self.repo,self.a,
            claims=[{"statement":"It returns 4.", "refs":["calc.py:1-2"]}],
            llm=fake,version_db=self.db)
        self.assertEqual("model_review_contradicted",yes["results"][0]["status"])
        no=review_claims(self.repo,self.a,
            claims=[{"statement":"A claim.", "refs":["calc.py:1-40"]}],
            llm=fake,version_db=self.db)
        self.assertEqual("invalid_citation",no["results"][0]["status"])
        self.assertEqual(1,fake.calls)

    def test_answer_parser_does_not_split_file_extension(self):
        parts=extract_claims("A function exists at calc.py:1; returns 2 at calc.py:2")
        self.assertEqual(2,len(parts))
        self.assertEqual("calc.py",parts[1]["refs"][0]["path"])


if __name__=="__main__":
    unittest.main()
