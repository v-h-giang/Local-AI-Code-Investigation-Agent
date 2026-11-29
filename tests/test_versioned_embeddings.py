"""Offline versioned embedding tests on a real Code Intelligence index.

No Ollama downloads, external services, or network access required.
"""
from __future__ import annotations
from array import array
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from codebase import Repo
from code_intelligence import build_intelligence
from semantic_retrieval import index_project
from source_versions import SourceVersionStore
from versioned_embeddings import archive_embeddings, indexed_embedding_chunks


class FakeEmbedder:
    model = 'fake-embedding-for-tests'
    dimensions = 4
    def embed(self, texts, *, query=False, keep_alive='5m'):
        return [array('f',[float('rollback' in text),1.0,0.0,0.0])
                for text in texts]


class VersionedEmbeddingsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        project = self.root/'project'
        project.mkdir()
        self.one = project/'engine.f90'
        self.two = project/'util.f90'
        self.one.write_text('module engine\ncontains\nsubroutine rollback()\n'
                            'print *, "old"\nend subroutine\nend module\n',encoding='utf-8')
        self.two.write_text('module util\nend module\n',encoding='utf-8')
        self.repo=Repo(project)
        self.store=SourceVersionStore(self.repo,self.root/'history.sqlite')
        self.semantics=self.root/'semantic.sqlite'
        self.out=self.root/'output'

    def _index(self, *, max_files=0):
        index=build_intelligence(self.repo,self.out,verbose=False)
        index_project(self.repo,index['index'],self.semantics,FakeEmbedder(),
                      max_files=max_files,chunk_lines=12,overlap=2)
        return self.store.capture()

    def _archive(self, sid):
        return archive_embeddings(self.repo,self.semantics,sid,
                                  version_db=self.store.db_path)

    def test_two_real_versions_keep_old_vectors(self):
        old=self._index()
        a=self._archive(old)
        self.assertEqual('complete',a['coverage'])
        self.assertEqual(2,a['files'])
        self.assertGreaterEqual(a['chunks'],2)
        self.assertEqual('reused',self._archive(old)['status'])
        before=indexed_embedding_chunks(self.store.db_path,a['archive_id'],
                                        'engine.f90',include_vectors=True)
        self.one.write_text('module engine\ncontains\nsubroutine rollback()\n'
                            'print *, "new"\nend subroutine\nend module\n',encoding='utf-8')
        new=self._index()
        b=self._archive(new)
        self.assertNotEqual(a['archive_id'],b['archive_id'])
        self.assertEqual(old,self.store.baseline_id())
        self.assertEqual(['engine.f90'],self.store.diff(old,new)['changed'])
        self.assertEqual(before,indexed_embedding_chunks(
            self.store.db_path,a['archive_id'],'engine.f90',include_vectors=True))
        self.assertEqual(2,len(indexed_embedding_chunks(
            self.store.db_path,b['archive_id'])))
        with closing(sqlite3.connect(self.store.db_path)) as conn:
            distinct=conn.execute('SELECT COUNT(*) FROM archived_embedding_vectors').fetchone()[0]
            total=conn.execute('SELECT COUNT(*) FROM archived_embedding_chunks').fetchone()[0]
        self.assertLess(distinct,total)

    def test_changed_source_cannot_be_mislabeled_as_old_snapshot(self):
        old=self._index()
        self.one.write_text('module tampered\nend module\n',encoding='utf-8')
        self._index()
        with self.assertRaisesRegex(ValueError,'digest differs'):
            self._archive(old)

    def test_incomplete_index_is_rejected(self):
        sid=self._index()
        with closing(sqlite3.connect(self.semantics)) as conn,conn:
            conn.execute("UPDATE indexed_files SET complete=0 WHERE path='engine.f90'")
        with self.assertRaisesRegex(ValueError,'Incomplete'):
            self._archive(sid)

    def test_corrupt_line_and_vector_rejected(self):
        sid=self._index()
        with closing(sqlite3.connect(self.semantics)) as conn,conn:
            conn.execute("UPDATE chunks SET end_line=999 WHERE path='engine.f90'")
        with self.assertRaisesRegex(ValueError,'source range'):
            self._archive(sid)
        self._index()  # unchanged index will not correct a manipulated chunk
        with closing(sqlite3.connect(self.semantics)) as conn,conn:
            conn.execute("UPDATE chunks SET end_line=6, embedding=? WHERE path='engine.f90'",
                         (b'broken',))
        with self.assertRaisesRegex(ValueError,'vector shape'):
            self._archive(sid)

    def test_conflicting_embeddings_for_same_snapshot_refused(self):
        sid=self._index()
        a=self._archive(sid)
        with closing(sqlite3.connect(self.semantics)) as conn,conn:
            conn.execute("UPDATE chunks SET preview='changed without source change'")
        with self.assertRaisesRegex(ValueError,'immutable'):
            self._archive(sid)
        rows=indexed_embedding_chunks(self.store.db_path,a['archive_id'])
        self.assertNotIn('changed without source change',
                         [row['preview'] for row in rows])

    def test_partial_index_is_explicitly_partial(self):
        sid=self._index(max_files=1)
        result=self._archive(sid)
        self.assertEqual('partial',result['coverage'])
        self.assertEqual(1,result['files'])
        with closing(sqlite3.connect(self.store.db_path)) as conn:
            count=conn.execute('SELECT source_count,indexed_count '
                               'FROM archived_embedding_sets WHERE id=?',
                               (result['archive_id'],)).fetchone()
        self.assertEqual((2,1),count)


if __name__=='__main__':
    unittest.main()
