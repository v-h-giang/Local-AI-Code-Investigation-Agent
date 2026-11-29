"""Unit tests for the pinned repository benchmark (no GitHub or Ollama)."""
from __future__ import annotations
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from codebase import Repo
from benchmark.document_translation_baseline import (
    _gold_spans, _hits, _locked_checkout, _parse_packed,
    _valid_source_coordinate, baseline,
)


class DocumentBaselineTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder=Path(tmp.name)
        self.project=self.folder/'project'
        self.project.mkdir()
        (self.project/'solver.f90').write_text(
            'module solver\ncontains\nsubroutine advance(dt)\n'
            'real :: dt\nend subroutine advance\nend module\n',encoding='utf-8')
        def git(*args):
            return subprocess.run(['git','-C',str(self.project),*args],
                                  check=True,capture_output=True,text=True).stdout.strip()
        git('init','-q')
        git('config','user.name','Benchmark Test')
        git('config','user.email','test@example.invalid')
        git('add','solver.f90')
        git('commit','-qm','lock')
        self.commit=git('rev-parse','HEAD')
        self.data={'schema_version':1,'repository':'v-h-giang/Local-Document-Translation-Agent',
                   'commits':[self.commit,'0'*40],'cases':[
                       {'id':'f90','question':'Where is the advance subroutine defined?',
                        'gold':[{'path':'solver.f90','anchor':'subroutine advance(dt)'}]}]}
        self.cases=self.folder/'cases.json'
        self.cases.write_text(json.dumps(self.data),encoding='utf-8')

    def test_offline_source_baseline_is_machine_readable(self):
        result=baseline(self.project,self.cases,self.folder/'out')
        self.assertEqual(self.commit,result['source']['commit'])
        self.assertEqual(1,result['aggregate']['questions'])
        self.assertEqual(1,result['aggregate']['gold_spans'])
        self.assertEqual(0,result['agent']['model_calls'])
        self.assertIsNone(result['agent']['answer_correctness'])
        self.assertTrue((self.folder/'out'/(
            'document_translation_baseline_'+self.commit[:12]+'.json')).is_file())

    def test_checkout_cannot_be_wrong_or_dirty(self):
        dataset=dict(self.data,commits=['a'*40,'b'*40])
        with self.assertRaisesRegex(ValueError,'not a pinned'):
            _locked_checkout(self.project,dataset)
        (self.project/'solver.f90').write_text('module changed\nend module\n')
        with self.assertRaisesRegex(ValueError,'clean'):
            _locked_checkout(self.project,self.data)

    def test_gold_anchors_are_unique_and_scoped_to_source(self):
        repo=Repo(self.project)
        self.assertEqual(3,_gold_spans(repo,self.data['cases'])['f90'][0][1])
        self.assertTrue(_valid_source_coordinate(repo,'solver.f90',3))
        self.assertFalse(_valid_source_coordinate(repo,'solver.f90',100))
        bad=[{'id':'x','gold':[{'path':'solver.f90','anchor':'not present'}]}]
        with self.assertRaisesRegex(ValueError,'missing or ambiguous'):
            _gold_spans(repo,bad)

    def test_coordinate_packing_and_span_math(self):
        self.assertEqual(('solver.f90',3),_parse_packed('solver.f90:3: subroutine'))
        self.assertIsNone(_parse_packed('not a coordinate'))
        self.assertEqual(1,_hits({('solver.f90',3)},[('solver.f90',3,5)]))
        self.assertEqual(0,_hits({('solver.f90',6)},[('solver.f90',3,5)]))


if __name__=='__main__':
    unittest.main()
