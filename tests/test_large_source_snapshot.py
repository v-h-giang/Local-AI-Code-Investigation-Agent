"""Opt-in >1 MB source capture, preservation and complete partition coverage."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from codebase import Repo
from source_partitions import partition_snapshot
from source_versions import SourceVersionStore


class LargeSourceSnapshotTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.file=self.root/"giant.f90"
        self.lines=[f"print *, {i:07d}, 'line_{i:07d}'" for i in range(40000)]
        self.file.write_text("\n".join(self.lines)+"\n",encoding="utf-8")
        self.assertGreater(self.file.stat().st_size,1_000_000)
        self.repo=Repo(self.root)
        self.store=SourceVersionStore(self.repo,self.root.parent/(
            self.root.name+"_history.sqlite"))

    def test_opt_in_captures_source_excluded_from_legacy_repo_reader(self):
        default=self.store.capture()
        with self.assertRaises(ValueError):
            self.repo._safe("giant.f90")
        explicit=self.store.capture(include_large=True)
        self.assertNotEqual(default,explicit)
        with self.assertRaises(KeyError):
            self.store.read_raw(default,"giant.f90")
        chunks=partition_snapshot(self.store,explicit,"giant.f90",max_lines=96)
        self.assertEqual(40000,sum(p.end_line-p.start_line+1 for p in chunks))
        self.assertEqual(self.lines[0],chunks[0].source_text.splitlines()[0])
        self.assertEqual(self.lines[-1],chunks[-1].source_text.splitlines()[-1])
        self.assertEqual(explicit,self.store.capture(include_large=True))
        self.assertEqual(default,self.store.baseline_id())

    def test_explicit_size_limits_fail_before_committing_snapshot(self):
        with self.assertRaisesRegex(ValueError,"configured limit"):
            self.store.capture(include_large=True,max_file_bytes=1_000_000)
        self.assertEqual([],self.store.snapshots())


if __name__=="__main__":
    unittest.main()
