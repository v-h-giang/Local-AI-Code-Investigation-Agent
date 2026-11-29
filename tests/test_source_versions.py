"""Offline regression tests for immutable source snapshots."""
from __future__ import annotations
from pathlib import Path
import sqlite3
from contextlib import closing
import subprocess
import tempfile
import unittest

from codebase import Repo
from source_versions import SourceVersionStore


class SourceVersionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'project'
        self.root.mkdir()
        self.file = self.root / 'sample.f90'
        self.file.write_text('module sample\ncontains\nend module sample\n', encoding='utf-8')
        self.store = SourceVersionStore(Repo(self.root), Path(self.temp.name) / 'history.sqlite')

    def test_directory_baseline_and_changed_source(self):
        first = self.store.capture()
        self.assertEqual(first, self.store.baseline_id())
        self.assertEqual(first, self.store.capture())
        self.assertIn('module sample', self.store.read_lines(first, 'sample.f90', 1, 1))
        self.file.write_text('module changed\ncontains\nend module changed\n', encoding='utf-8')
        second = self.store.capture()
        self.assertNotEqual(first, second)
        self.assertEqual({'added': [], 'deleted': [], 'changed': ['sample.f90'], 'unchanged': []},
                         self.store.diff(first, second))
        self.assertIn('module sample', self.store.read_lines(first, 'sample.f90', 1, 1))
        self.assertIn('module changed', self.store.read_lines(second, 'sample.f90', 1, 1))
        self.assertEqual(first, self.store.baseline_id())

    def test_added_removed_file_and_index_bounds(self):
        a = self.store.capture()
        self.store.record_index(a, 'sample.f90', [
            {'entry_id': 's1', 'kind': 'module', 'name': 'sample',
             'start_line': 1, 'end_line': 3}])
        with self.assertRaises(ValueError):
            self.store.record_index(a, 'sample.f90', [
                {'entry_id': 'bad', 'kind': 'module', 'name': 'wrong',
                 'start_line': 10, 'end_line': 12}])
        (self.root / 'new.f90').write_text('program new\nend program\n')
        b = self.store.capture()
        self.assertEqual(['new.f90'], self.store.diff(a, b)['added'])
        self.file.unlink()
        c = self.store.capture()
        self.assertEqual(['sample.f90'], self.store.diff(b, c)['deleted'])
        self.assertIn('module sample', self.store.read_lines(a, 'sample.f90', 1, 1))

    def test_direct_t1_writes_cannot_overwrite_historical_index(self):
        sid = self.store.capture()
        exact = {'entry_id':'module-1','kind':'module','name':'sample',
                 'start_line':1,'end_line':3}
        self.store.record_index(sid,'sample.f90',[exact])
        self.store.record_index(sid,'sample.f90',[exact])
        with self.assertRaisesRegex(ValueError,'immutable'):
            self.store.record_index(sid,'sample.f90',[
                dict(exact,name='different')])
        with closing(sqlite3.connect(self.store.db_path)) as conn:
            current=conn.execute("""SELECT kind,name,start_line,end_line
                FROM source_index_entries
                WHERE snapshot_id=? AND path=? AND entry_id=?""",
                (sid,'sample.f90','module-1')).fetchone()
        self.assertEqual(('module','sample',1,3),current)

    def test_wrong_repo_and_tampered_blob(self):
        sid = self.store.capture()
        other = Path(self.temp.name) / 'other'
        other.mkdir()
        with self.assertRaises(ValueError):
            SourceVersionStore(Repo(other), self.store.db_path)
        with closing(sqlite3.connect(self.store.db_path)) as conn, conn:
            conn.execute('UPDATE source_blobs SET data=?', (b'bad',))
        with self.assertRaises(ValueError):
            self.store.read_raw(sid, 'sample.f90')
        with self.assertRaises(ValueError):
            self.store.read_raw(sid, '../secret')

    def test_git_branch_and_uncommitted_worktree(self):
        def git(*args):
            return subprocess.run(['git', '-C', str(self.root), *args],
                                  capture_output=True, text=True, check=True).stdout.strip()
        try:
            git('init', '-q')
        except (FileNotFoundError, subprocess.CalledProcessError):
            self.skipTest('Local Git unavailable')
        git('config', 'user.name', 'Test')
        git('config', 'user.email', 'test@example.invalid')
        git('add', 'sample.f90')
        git('commit', '-qm', 'first')
        first = self.store.capture()
        self.assertEqual('git', self.store.snapshots()[0]['kind'])
        self.assertEqual(git('rev-parse', 'HEAD'), self.store.snapshots()[0]['git_commit'])
        self.file.write_text('module dirty\nend module dirty\n', encoding='utf-8')
        second = self.store.capture()
        self.assertEqual(1, self.store.snapshots()[1]['dirty'])
        self.assertEqual(['sample.f90'], self.store.diff(first, second)['changed'])
        self.assertIn('module sample', self.store.read_lines(first, 'sample.f90', 1, 1))


if __name__ == '__main__':
    unittest.main()
