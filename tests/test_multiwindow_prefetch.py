"""Demonstrate two non-overlapping source windows from one real file."""
from __future__ import annotations
from pathlib import Path
import tempfile
import unittest

from codebase import Repo
from evidence_acquisition import acquire_evidence


class MultiWindowTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        rows=["# filler"]*65
        rows[3]="def save_checkpoint():"
        rows[4]="    return 'checkpoint state'"
        rows[54]="def load_checkpoint():"
        rows[55]="    return 'restored checkpoint'"
        (self.root/"state.py").write_text("\n".join(rows)+"\n",encoding="utf-8")
        self.repo=Repo(self.root)
        self.candidates=[
            {"path":"state.py","start_line":1,"end_line":12},
            {"path":"state.py","start_line":48,"end_line":60},
            {"path":"state.py","start_line":48,"end_line":60},
        ]

    def test_default_one_file_window_is_unchanged(self):
        rows=acquire_evidence(self.repo,self.candidates,"checkpoint",max_chars=3000)
        self.assertEqual(1,len(rows))
        self.assertTrue(all(x.startswith("state.py:") for x in rows[0]["source_refs"]))

    def test_opt_in_multiple_windows_actual_refs_and_budget(self):
        import json
        rows=acquire_evidence(self.repo,self.candidates,"checkpoint",max_chars=3000,
                              max_windows_per_file=2)
        self.assertEqual(2,len(rows))
        self.assertLessEqual(len(json.dumps(rows,ensure_ascii=False)),3000)
        refs=[r for item in rows for r in item["source_refs"]]
        self.assertTrue(any(r.startswith("state.py:4") for r in refs),refs)
        self.assertTrue(any(r.startswith("state.py:55") for r in refs),refs)
        self.assertEqual(len(refs),len(set(refs)))
        for ref in refs:
            path,number=ref.rsplit(":",1)
            self.assertIn(path,["state.py"])
            self.assertTrue(1<=int(number)<=65)

    def test_invalid_window_multiplier_fails_closed(self):
        with self.assertRaises(ValueError):
            acquire_evidence(self.repo,self.candidates,"checkpoint",
                             max_windows_per_file=5)


if __name__=="__main__":
    unittest.main()
