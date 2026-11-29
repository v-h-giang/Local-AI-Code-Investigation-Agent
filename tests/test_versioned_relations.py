"""Historical T2 graph tests with the real Code Intelligence parser."""
from __future__ import annotations

from contextlib import closing
import sqlite3
import tempfile
from pathlib import Path
import unittest

from codebase import Repo
from code_intelligence import build_intelligence
from source_versions import SourceVersionStore
from versioned_intelligence import archive_intelligence
from versioned_relations import archive_relations, indexed_relations


class RelationArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = self.root / 'project'
        self.project.mkdir()
        self.source = self.project / 'logic.py'
        self.source.write_text(
            'def first():\n    second()\n\n'
            'def second():\n    return 1\n',encoding='utf-8')
        self.repo = Repo(self.project)
        self.out = self.root / 'reports'
        self.version_db = self.root / 'versions.sqlite'

    def _index_and_archive(self):
        indexed=build_intelligence(self.repo,self.out,verbose=False)
        t1=archive_intelligence(self.repo,indexed['index'],
                                version_db=self.version_db)
        t2=archive_relations(self.repo,indexed['index'],
                             t1['snapshot_id'],version_db=self.version_db)
        return indexed,t1,t2

    def test_relation_evidence_is_version_bound_and_t2(self):
        _,t1,t2 = self._index_and_archive()
        self.assertGreaterEqual(t2['relations'],1)
        edges=indexed_relations(self.version_db,t1['snapshot_id'])
        self.assertTrue(any(e['kind']=='calls-candidate' and e['line']==2
                            and e['path']=='logic.py' for e in edges),edges)
        self.assertTrue(all(e['trust_tier']=='T2' for e in edges))
        self.assertEqual('reused',self._index_and_archive()[2]['status'])

    def test_old_graph_survives_a_changed_codebase(self):
        _,old,_=self._index_and_archive()
        self.source.write_text(
            'def first():\n    return 0\n\n'
            'def second():\n    return 1\n',encoding='utf-8')
        _,new,_=self._index_and_archive()
        self.assertNotEqual(old['snapshot_id'],new['snapshot_id'])
        self.assertEqual(['logic.py'],SourceVersionStore(
            self.repo,self.version_db).diff(old['snapshot_id'],new['snapshot_id'])['changed'])
        self.assertTrue(any(e['kind']=='calls-candidate'
                            for e in indexed_relations(self.version_db,old['snapshot_id'])))
        self.assertFalse(any(e['kind']=='calls-candidate'
                             for e in indexed_relations(self.version_db,new['snapshot_id'])))

    def test_reject_modified_relation_for_existing_snapshot(self):
        indexed,t1,_=self._index_and_archive()
        with closing(sqlite3.connect(indexed['index'])) as conn,conn:
            conn.execute("UPDATE relations SET confidence='changed-manually' "
                         "WHERE kind='calls-candidate'")
        with self.assertRaisesRegex(ValueError,'immutable'):
            archive_relations(self.repo,indexed['index'],t1['snapshot_id'],
                              version_db=self.version_db)
        original=indexed_relations(self.version_db,t1['snapshot_id'])
        self.assertNotIn('changed-manually',[e['confidence'] for e in original])

    def test_reject_relation_with_bad_source_line(self):
        indexed=build_intelligence(self.repo,self.out,verbose=False)
        t1=archive_intelligence(self.repo,indexed['index'],version_db=self.version_db)
        with closing(sqlite3.connect(indexed['index'])) as conn,conn:
            conn.execute("UPDATE relations SET line=9000 WHERE kind='calls-candidate'")
        with self.assertRaisesRegex(ValueError,'Invalid T2'):
            archive_relations(self.repo,indexed['index'],t1['snapshot_id'],
                              version_db=self.version_db)
        with closing(sqlite3.connect(self.version_db)) as conn:
            self.assertEqual(0,conn.execute('SELECT count(*) '
                             'FROM archived_relation_manifest').fetchone()[0])

    def test_reject_t1_index_from_wrong_snapshot(self):
        indexed,t1,_=self._index_and_archive()
        self.source.write_text(
            'def first():\n    return 9\n',encoding='utf-8')
        other=SourceVersionStore(self.repo,self.version_db).capture()
        with self.assertRaisesRegex(ValueError,'T1 source index'):
            archive_relations(self.repo,indexed['index'],other,
                              version_db=self.version_db)


if __name__=='__main__':
    unittest.main()
