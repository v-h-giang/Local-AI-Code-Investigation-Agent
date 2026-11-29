"""Regression checks for source-version / deterministic-index integration."""
from __future__ import annotations
import sqlite3
from contextlib import closing
from pathlib import Path
import tempfile
import unittest

from codebase import Repo
from versioned_intelligence import archive_intelligence, indexed_symbols
from source_versions import SourceVersionStore


class VersionedIntelligenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'sample'
        self.root.mkdir()
        self.source = self.root / 'math.f90'
        self.source.write_text('module math\ncontains\nsubroutine go\nend subroutine go\nend module math\n', encoding='utf-8')
        self.repo = Repo(self.root)
        self.intelligence_db = Path(self.temp.name) / 'intelligence.sqlite'
        self.version_db = Path(self.temp.name) / 'versions.sqlite'
        with closing(sqlite3.connect(self.intelligence_db)) as conn, conn:
            conn.execute('CREATE TABLE files(path TEXT PRIMARY KEY,signature TEXT)')
            conn.execute('CREATE TABLE symbols(id TEXT PRIMARY KEY,path TEXT,line INTEGER,end_line INTEGER,name TEXT,kind TEXT)')
        self.reindex('module math')

    def reindex(self, name):
        with closing(sqlite3.connect(self.intelligence_db)) as conn, conn:
            stat = self.source.stat()
            conn.execute('DELETE FROM files')
            conn.execute('DELETE FROM symbols')
            conn.execute('INSERT INTO files VALUES (?,?)', ('math.f90', f'{stat.st_size}:{stat.st_mtime_ns}'))
            conn.execute('INSERT INTO symbols VALUES (?,?,?,?,?,?)', ('sym1','math.f90',1,1,name,'module'))

    def archive(self):
        return archive_intelligence(self.repo,self.intelligence_db,version_db=self.version_db)

    def test_archive_and_reuse(self):
        a = self.archive()
        self.assertEqual('archived', a['status'])
        self.assertEqual(1, a['symbols'])
        self.assertEqual('reused', self.archive()['status'])
        self.assertEqual('module math', indexed_symbols(self.version_db,a['snapshot_id'],'math.f90')[0]['name'])

    def test_old_version_is_immutable(self):
        a = self.archive()
        self.source.write_text('module newer\ncontains\nsubroutine go\nend subroutine go\nend module newer\n', encoding='utf-8')
        self.reindex('module newer')
        b = self.archive()
        self.assertNotEqual(a['snapshot_id'],b['snapshot_id'])
        self.assertEqual('module math', indexed_symbols(self.version_db,a['snapshot_id'],'math.f90')[0]['name'])
        self.assertEqual('module newer', indexed_symbols(self.version_db,b['snapshot_id'],'math.f90')[0]['name'])
        self.assertEqual(['math.f90'], SourceVersionStore(self.repo,self.version_db).diff(a['snapshot_id'],b['snapshot_id'])['changed'])

    def test_stale_index_fails_without_completion_record(self):
        self.source.write_text('module changed\nend module changed\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            self.archive()
        with closing(sqlite3.connect(self.version_db)) as conn, conn:
            self.assertEqual(0, conn.execute('SELECT COUNT(*) FROM archived_intelligence').fetchone()[0])

    def test_bad_range_fails_atomically(self):
        with closing(sqlite3.connect(self.intelligence_db)) as conn, conn:
            conn.execute('UPDATE symbols SET line=99,end_line=99')
        with self.assertRaises(ValueError):
            self.archive()
        with closing(sqlite3.connect(self.version_db)) as conn, conn:
            self.assertEqual(0, conn.execute('SELECT COUNT(*) FROM source_index_entries').fetchone()[0])
            self.assertEqual(0, conn.execute('SELECT COUNT(*) FROM archived_intelligence').fetchone()[0])

    def test_conflicting_reindex_of_same_snapshot_rejected(self):
        a = self.archive()
        with closing(sqlite3.connect(self.intelligence_db)) as conn, conn:
            conn.execute('UPDATE symbols SET name=?', ('arbitrary',))
        with self.assertRaises(ValueError):
            self.archive()
        self.assertEqual('module math', indexed_symbols(self.version_db,a['snapshot_id'],'math.f90')[0]['name'])

    def test_missing_indexed_file_rejected(self):
        with closing(sqlite3.connect(self.intelligence_db)) as conn, conn:
            conn.execute('DELETE FROM files')
        with self.assertRaises(ValueError):
            self.archive()


if __name__ == '__main__':
    unittest.main()
