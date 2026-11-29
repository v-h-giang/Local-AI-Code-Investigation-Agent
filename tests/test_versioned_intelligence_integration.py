"""Integration checks using the REAL Code Intelligence and source context pipeline.

No Ollama or network required. The opt-in archive must not change the default
investigation path, and archived T1 refs must remain bound to their source.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
from contextlib import closing
import tempfile
import unittest
from unittest.mock import patch

from codebase import Repo
from code_intelligence import build_intelligence
from source_context import prepare_source_context
from source_versions import SourceVersionStore
from versioned_intelligence import archive_intelligence, indexed_symbols


class VersionedIntelligenceIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / 'project'
        self.project.mkdir()
        self.file = self.project / 'solver.f90'
        self.file.write_text(
            'module solver\ncontains\nsubroutine advance(dt)\n'
            'real :: dt\nend subroutine advance\nend module solver\n',
            encoding='utf-8')
        self.repo = Repo(self.project)
        self.out = self.root / 'out'
        self.versions = self.root / 'versions.sqlite'

    def _prepare(self, enabled=True):
        environment = {
            'LOCAL_CODE_AGENT_VERSIONED_INTELLIGENCE': '1' if enabled else '0',
            'LOCAL_CODE_AGENT_VERSION_DB': str(self.versions),
        }
        with patch.dict(os.environ, environment):
            with patch('source_context.build_knowledge',
                       return_value={'database': 'test-global-kb', 'concepts': 0,
                                     'updated_packs': 0, 'unchanged_packs': 0}):
                return prepare_source_context(self.repo, self.out, verbose=False)

    def test_default_remains_disabled(self):
        summary, index = self._prepare(enabled=False)
        self.assertNotIn('version_history', summary)
        self.assertFalse(self.versions.exists())
        self.assertEqual(1, index['files'])

    def test_real_index_archive_and_reuse(self):
        summary, index = self._prepare()
        archived = summary['version_history']
        self.assertEqual('archived', archived['status'])
        self.assertEqual(1, archived['files'])
        self.assertGreater(archived['symbols'], 0)
        rows = indexed_symbols(self.versions, archived['snapshot_id'], 'solver.f90')
        self.assertTrue(any(row['name'].casefold() == 'advance' for row in rows), rows)
        store = SourceVersionStore(self.repo, self.versions)
        self.assertEqual(archived['snapshot_id'], store.baseline_id())
        self.assertIn('subroutine advance', store.read_lines(
            archived['snapshot_id'], 'solver.f90', 3, 3))
        summary2, index2 = self._prepare()
        self.assertEqual('reused', summary2['version_history']['status'])
        self.assertEqual(0, index2['changed_files'])
        self.assertEqual(1, len(store.snapshots()))
        saved = json.loads((self.out / 'middle-files' / 'source_context.json').read_text('utf-8'))
        self.assertEqual(archived['snapshot_id'], saved['version_history']['snapshot_id'])

    def test_new_version_does_not_overwrite_old(self):
        before, _ = self._prepare()
        self.file.write_text(
            'module solver\ncontains\nsubroutine new_advance(dt)\n'
            'real :: dt\nend subroutine new_advance\nend module solver\n',
            encoding='utf-8')
        after, _ = self._prepare()
        old_id = before['version_history']['snapshot_id']
        new_id = after['version_history']['snapshot_id']
        self.assertNotEqual(old_id, new_id)
        store = SourceVersionStore(self.repo, self.versions)
        self.assertEqual(['solver.f90'], store.diff(old_id, new_id)['changed'])
        self.assertIn('subroutine advance', store.read_lines(old_id, 'solver.f90', 3, 3))
        self.assertIn('subroutine new_advance', store.read_lines(new_id, 'solver.f90', 3, 3))
        self.assertEqual(old_id, store.baseline_id())
        older = indexed_symbols(self.versions, old_id, 'solver.f90')
        newer = indexed_symbols(self.versions, new_id, 'solver.f90')
        self.assertTrue(any(x['name'] == 'advance' for x in older), older)
        self.assertTrue(any(x['name'] == 'new_advance' for x in newer), newer)

    def test_stale_live_index_detected(self):
        index = build_intelligence(self.repo, self.out, verbose=False)
        self.file.write_text('module changed\nend module changed\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            archive_intelligence(self.repo, index['index'], version_db=self.versions)
        with closing(sqlite3.connect(self.versions)) as conn, conn:
            self.assertEqual(0, conn.execute(
                'SELECT COUNT(*) FROM archived_intelligence').fetchone()[0])


if __name__ == '__main__':
    unittest.main()
