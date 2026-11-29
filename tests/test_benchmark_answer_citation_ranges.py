"""Regression tests for final-answer citation coverage metrics."""
import unittest

from benchmark.ollama_e2e import _answer_source_refs, _gold_hits


class AnswerCitationCoverageTests(unittest.TestCase):
    def test_single_line_and_range_only_include_observed_source(self):
        observed=["src/alpha.py:12","src/alpha.py:13","src/alpha.py:15",
                  "src/beta.py:7"]
        answer="See src/alpha.py:12-15 and src/beta.py:7."
        self.assertEqual(_answer_source_refs(answer,observed),
                         ["src/alpha.py:12","src/alpha.py:13",
                          "src/alpha.py:15","src/beta.py:7"])

    def test_bad_ranges_are_rejected(self):
        observed=["a.py:1","a.py:12","a.py:13","a.py:999"]
        for answer in ("a.py:13-12","a.py:0-12","a.py:1-999",
                       "a.py:12-","a.py:12-extra"):
            with self.subTest(answer=answer):
                self.assertEqual(_answer_source_refs(answer,observed),[])

    def test_no_credit_for_unobserved_citation(self):
        self.assertEqual(_answer_source_refs("a.py:10-12",["a.py:9"]),[])

    def test_gold_hit_counts_only_observed_lines_in_answer(self):
        observed=["impl.py:40","impl.py:41","impl.py:42"]
        cited=_answer_source_refs("impl.py:41-42",observed)
        self.assertEqual(_gold_hits({"source_citations":cited},
                                    [("impl.py",40,40),("impl.py",42,42)]),1)


if __name__=="__main__":
    unittest.main()
