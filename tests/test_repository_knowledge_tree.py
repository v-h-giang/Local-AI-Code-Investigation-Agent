"""Repository knowledge tree: version isolation and evidence requirements."""
from __future__ import annotations

from pathlib import Path
from contextlib import closing
import sqlite3
import tempfile
import unittest

from codebase import Repo
from source_versions import SourceVersionStore
from repository_knowledge_tree import RepositoryKnowledgeTree


class RepositoryKnowledgeTreeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / 'project'
        root.mkdir()
        self.file = root / 'logic.f90'
        self.file.write_text('module logic\ncontains\nsubroutine check()\n'
                             'print *, "checked"\nend subroutine check\n'
                             'end module logic\n', encoding='utf-8')
        self.repo = Repo(root)
        self.database = Path(tmp.name) / 'versions.sqlite'
        self.store = SourceVersionStore(self.repo, self.database)
        self.first = self.store.capture()
        self.store.record_index(self.first, 'logic.f90', [{
            'entry_id': 'symbol-check', 'kind': 'subroutine',
            'name': 'check', 'start_line': 3, 'end_line': 5}])
        self.tree = RepositoryKnowledgeTree(self.repo, self.database)

    def test_tree_and_claim_have_original_source_links(self):
        self.tree.add_node(node_id='s1:root',snapshot_id=self.first,node_kind='file',
                           trust_tier='T1',summary='Fortran source',path='logic.f90',
                           start_line=1,end_line=6)
        evidence = [{'path':'logic.f90','start_line':3,'end_line':5,
                     'index_entry_id':'symbol-check'}]
        self.tree.add_node(node_id='s1:check',snapshot_id=self.first,
                           parent_id='s1:root',node_kind='function',
                           trust_tier='T3',status='source_bound',
                           summary='Checks a condition',path='logic.f90',
                           start_line=3,end_line=5,evidence=evidence)
        children = self.tree.children('s1:root')
        self.assertEqual(['s1:check'],[c['node_id'] for c in children])
        self.assertEqual(evidence,self.tree.source_refs('s1:check'))
        self.tree.add_claim(claim_id='claim1',node_id='s1:check',
                            claim_text='The function prints checked',
                            verification_status='source_bound',evidence=evidence)
        self.assertEqual(evidence,self.tree.claim_refs('claim1'))
        self.assertIn('print *, "checked"',self.store.read_lines(self.first,'logic.f90',4,4))

    def test_unsupported_verified_ai_summary_is_rejected(self):
        with self.assertRaises(ValueError):
            self.tree.add_node(node_id='unsupported',snapshot_id=self.first,
                               node_kind='function',trust_tier='T3',
                               status='verified',summary='Unsupported',path='logic.f90',
                               start_line=3,end_line=5)

    def test_bad_range_and_bad_index_are_rejected(self):
        with self.assertRaises(ValueError):
            self.tree.add_node(node_id='wrong',snapshot_id=self.first,
                               node_kind='function',trust_tier='T3',
                               summary='wrong',path='logic.f90',start_line=3,end_line=99)
        with self.assertRaises(ValueError):
            self.tree.add_node(node_id='wrong-index',snapshot_id=self.first,
                               node_kind='function',trust_tier='T3',status='verified',
                               summary='wrong',path='logic.f90',start_line=1,end_line=6,
                               evidence=[{'path':'logic.f90','start_line':1,'end_line':6,
                                          'index_entry_id':'symbol-check'}])

    def test_cross_version_parent_is_rejected(self):
        self.tree.add_node(node_id='v1:root',snapshot_id=self.first,node_kind='file',
                           trust_tier='T1',summary='Old',path='logic.f90',
                           start_line=1,end_line=6)
        self.file.write_text('module latest\nend module latest\n',encoding='utf-8')
        newer = self.store.capture()
        with self.assertRaises(ValueError):
            self.tree.add_node(node_id='v2:child',snapshot_id=newer,node_kind='function',
                               parent_id='v1:root',trust_tier='T3',
                               summary='New',path='logic.f90',start_line=1,end_line=2)
        self.assertEqual(self.first,self.store.baseline_id())

    def test_claim_evidence_and_immutable_node(self):
        self.tree.add_node(node_id='n',snapshot_id=self.first,node_kind='file',
                           trust_tier='T3',status='pending',
                           summary='Tentative',path='logic.f90',start_line=1,end_line=6)
        with self.assertRaises(ValueError):
            self.tree.add_claim(claim_id='unsupported',node_id='n',
                                claim_text='Guaranteed correct',
                                verification_status='verified')
        with self.assertRaises(ValueError):
            self.tree.add_node(node_id='n',snapshot_id=self.first,node_kind='file',
                               trust_tier='T3',summary='Overwrite',
                               path='logic.f90',start_line=1,end_line=6)

    def test_summary_bound_is_configurable(self):
        with self.assertRaises(ValueError):
            self.tree.add_node(node_id='big',snapshot_id=self.first,node_kind='file',
                               trust_tier='T3',summary='z'*3001,path='logic.f90',
                               start_line=1,end_line=6)
        self.tree.add_node(node_id='big',snapshot_id=self.first,node_kind='file',
                           trust_tier='T3',summary='z'*3001,path='logic.f90',
                           start_line=1,end_line=6,max_summary_chars=4096)
        self.assertEqual(0,len(self.tree.children('big')))


    def test_search_is_bound_to_source_version(self):
        self.tree.add_node(node_id='old:order',snapshot_id=self.first,node_kind='file',
                           trust_tier='T3',summary='Order validation for READY status',
                           path='logic.f90',start_line=1,end_line=6)
        self.assertEqual(['old:order'],[n['node_id'] for n in
                         self.tree.search_nodes(self.first,'validation')])
        self.assertEqual('T3',self.tree.search_nodes(self.first,'READY')[0]['trust_tier'])
        self.assertEqual([],self.tree.search_nodes(self.first,'nonexistent'))
        self.assertEqual([],self.tree.search_nodes(self.first,''))
        self.file.write_text('module changed\nend module changed\n',encoding='utf-8')
        current=self.store.capture()
        self.assertEqual([],self.tree.search_nodes(current,'validation'))
        self.tree.add_node(node_id='new:order',snapshot_id=current,node_kind='file',
                           trust_tier='T3',summary='Payment validation changed',
                           path='logic.f90',start_line=1,end_line=2)
        self.assertEqual(['new:order'],[n['node_id'] for n in
                         self.tree.search_nodes(current,'validation')])
        self.assertEqual(['old:order'],[n['node_id'] for n in
                         self.tree.search_nodes(self.first,'validation')])

    def test_search_rebuilds_missing_rows_and_treats_queries_as_text(self):
        self.tree.add_node(node_id='search:root',snapshot_id=self.first,
                           node_kind='module',trust_tier='T1',
                           summary='Calculate a price for checkout')
        with closing(sqlite3.connect(self.database)) as conn,conn:
            conn.execute('DELETE FROM knowledge_tree_search')
        restored=RepositoryKnowledgeTree(self.repo,self.database)
        self.assertEqual(['search:root'],[x['node_id'] for x in
                         restored.search_nodes(self.first,'checkout')])
        # Source-search terms, not arbitrary FTS5 expressions.
        self.assertIsInstance(restored.search_nodes(self.first,'" OR * ['),
                              list)
        self.assertEqual([],restored.search_nodes(self.first,'_*!'))



if __name__ == '__main__':
    unittest.main()
