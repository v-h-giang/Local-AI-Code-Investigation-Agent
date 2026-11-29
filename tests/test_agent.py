import tempfile
import unittest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from codebase import Repo
from agent_core import Investigator
from exporter import export_static, toc, export_design

SAMPLE = Path(__file__).resolve().parents[1] / 'sample_project'

class FakeLLM:
    def __init__(self): self.n = 0
    def call(self,messages,tools=True,**kwargs):
        self.n += 1
        if tools and self.n == 1:
            return {'role':'assistant','content':'','tool_calls':[{'type':'function','function':{'name':'search_code','arguments':{'query':'order_header'}}}]}
        return {'role':'assistant','content':'Trong backend/OrderMapper.xml:4 có truy vấn bảng order_header.'}

class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Repo(SAMPLE, Path(self.tmp.name)/'index.sqlite')

    def test_read_search_cross_language(self):
        self.assertIn('OrderService.java:5',self.repo.search_code('selectOrders'))
        self.assertIn('OrderScreen.mxml:5',self.repo.search_code('loadOrders'))
        self.assertIn('db/schema.sql:1',self.repo.sql_usage('order_header'))
        self.assertIn('selectOrders',self.repo.outline_file('backend/OrderMapper.xml'))
        self.assertIn('  5 |',self.repo.read_file('backend/OrderService.java',5,5))

    def test_restrict_external_files(self):
        with self.assertRaises(ValueError): self.repo.read_file('../agent.py')
        with self.assertRaises(ValueError): self.repo.read_file('C:/Windows/win.ini')
        with self.assertRaises(ValueError): self.repo.read_file('/etc/passwd')

    def test_index_persists_and_retrieves(self):
        details=self.repo.index()
        self.assertGreater(details['chunks'],0)
        self.assertTrue(Path(details['database']).is_file())
        self.assertIn('OrderMapper.xml',self.repo.semantic_search('selectOrders'))
        self.assertIn('OrderMapper.xml',Repo(SAMPLE,self.repo.db_path).semantic_search('selectOrders'))

    def test_investigator_tool_loop(self):
        inv = Investigator(self.repo,FakeLLM(),verbose=False)
        result=inv.ask('order_header?')
        self.assertIn('OrderMapper.xml:4',result)
        self.assertEqual(inv.calls_log[0]['tool'],'search_code')
        self.assertIn('order_header',inv.calls_log[0]['output'])
        self.assertEqual(inv.execute_tool('run_shell',{}),'Tool not allowed.')

    def test_output_valid_drawio_and_toc(self):
        import xml.etree.ElementTree as ET
        output=Path(self.tmp.name)/'out'
        meta=export_static(self.repo, 'Order', output)
        root=ET.parse(output/'source_references.drawio').getroot()
        self.assertEqual(root.tag, 'mxfile')
        self.assertGreater(meta['reference_edges'],0)
        self.assertTrue(any(e.get('value')=='order_header' for e in root.iter('mxCell')))
        readme=(output/'source_inventory.md').read_text('utf-8')
        self.assertIn('](#',readme)
        self.assertIn('Báo cáo phân tích source code',readme)

    def test_design_with_mock_model(self):
        output=Path(self.tmp.name)/'out'
        data=export_design(self.repo, FakeLLM(),'Order',output,verbose=False)
        self.assertTrue(Path(data['design']).exists())
        self.assertIn('## Mục lục',(output/'design.md').read_text('utf-8'))
        self.assertEqual(data['tool_calls'],1)

if __name__ == '__main__': unittest.main()

class OverviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Repo(SAMPLE, Path(self.tmp.name)/'index.sqlite')

    def test_full_topic_free_static_overview(self):
        import json
        import csv
        import xml.etree.ElementTree as ET
        from overview import export_overview
        destination=Path(self.tmp.name)/'overview'
        meta=export_overview(self.repo,destination)
        self.assertEqual(meta['files_scanned'],5)
        self.assertEqual(meta['modules'],3)
        self.assertEqual(meta['discovered_topics'],4)
        data=json.loads((destination/'repository_overview.json').read_text('utf-8'))
        self.assertEqual({m['name'] for m in data['modules']},{'frontend','backend','db'})
        self.assertTrue(any(x['name']=='loadOrders' for x in data['discovered_topics']))
        self.assertEqual(len(data['files']),5)
        self.assertTrue(any(x['source']=='frontend/OrderScreen.mxml:13' for x in data['signals']))
        self.assertEqual(ET.parse(destination/'system_overview.drawio').getroot().tag,'mxfile')
        self.assertIn('## Mục lục',(destination/'system_overview.md').read_text('utf-8'))
        with (destination/'repository_files.csv').open('r',encoding='utf-8-sig') as file:
            self.assertEqual(len(list(csv.DictReader(file))),5)

    def test_topic_free_design_with_mock_ollama(self):
        from overview import export_overview
        destination=Path(self.tmp.name)/'overview'
        meta=export_overview(self.repo,destination,llm=FakeLLM(),verbose=False)
        self.assertTrue(Path(meta['ai_design']).is_file())
        self.assertIn('backend/OrderMapper.xml',Path(meta['ai_design']).read_text('utf-8'))
        self.assertTrue(any('OrderMapper.xml:4' in f.read_text('utf-8') for f in (destination/'analysis_files').glob('*.md')))
        self.assertEqual(meta['ai_files_analyzed'], 5)
        self.assertTrue((destination/'analysis_manifest.json').exists())

    def test_cli_no_topic_static(self):
        import subprocess
        result=subprocess.run([sys.executable, str(SAMPLE.parent/'agent.py'), '--project', str(SAMPLE),
                               'overview', '--out', str(Path(self.tmp.name)/'generated')],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('files_scanned',result.stdout)

class OllamaDiagnosticsTests(unittest.TestCase):
    def test_timeout_shows_real_failure(self):
        from unittest.mock import patch
        from agent_core import Ollama, OllamaError
        with patch('agent_core.request.urlopen', side_effect=TimeoutError('timed out')):
            with self.assertRaisesRegex(OllamaError, 'Timed out'):
                Ollama(model='qwen3:4b').probe()

    def test_refused_connection_shows_reason(self):
        from unittest.mock import patch
        from urllib.error import URLError
        from agent_core import Ollama, OllamaError
        with patch('agent_core.request.urlopen', side_effect=URLError(ConnectionRefusedError('Connection refused'))):
            with self.assertRaisesRegex(OllamaError, 'Connection refused'):
                Ollama(model='qwen3:4b').probe()

    def test_default_context_is_4096_and_probe_1024(self):
        import json
        from unittest.mock import patch
        from agent_core import Ollama
        observed = []
        class Dummy:
            def __enter__(self): return self
            def __exit__(self,*args): return False
            def read(self, *args):
                return json.dumps({'message':{'role':'assistant','content':'OK'}}).encode('utf-8')
        def fake_urlopen(req,timeout):
            observed.append(json.loads(req.data.decode('utf-8')))
            return Dummy()
        with patch('agent_core.request.urlopen', side_effect=fake_urlopen):
            llm = Ollama(model='qwen3:4b')
            llm.call([{'role':'user','content':'Hi'}], tools=False)
            self.assertIn('OK',llm.probe())
        self.assertEqual(observed[0]['options']['num_ctx'],4096)
        self.assertEqual(observed[1]['options']['num_ctx'],1024)

class StagedDesignTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo=Repo(SAMPLE, Path(self.tmp.name)/'index.sqlite')

    def test_checkpoint_resume_skips_completed_ollama_calls(self):
        from overview import export_overview
        import json
        class CountingLLM:
            model='qwen3:8b'; num_ctx=2048
            def __init__(self): self.calls=0
            def call(self, messages, tools=False, **kwargs):
                self.calls+=1
                return {'content':'Có dẫn chứng backend/OrderService.java:3'}
        llm=CountingLLM()
        out=Path(self.tmp.name)/'out'
        first=export_overview(self.repo,out,llm=llm,verbose=False)
        count=llm.calls
        manifest=json.loads((out/'analysis_manifest.json').read_text('utf-8'))
        self.assertEqual(manifest['status'],'complete')
        self.assertEqual(manifest['files_completed'],5)
        self.assertGreaterEqual(manifest['chunks_completed'],5)
        second=export_overview(self.repo,out,llm=llm,verbose=False)
        self.assertEqual(llm.calls,count)
        self.assertEqual(second['ai_cached_chunks'],manifest['chunks_completed'])
        self.assertIn('## Mục lục',(out/'architecture_design.md').read_text('utf-8'))
        self.assertEqual(len(list((out/'analysis_files').glob('*.md'))),5)

    def test_resumes_after_failure_and_file_change(self):
        from overview import export_overview
        import json
        from agent_core import OllamaError
        class UnstableLLM:
            model='qwen3:8b'; num_ctx=2048
            def __init__(self): self.calls=0
            def call(self, messages, tools=False, **kwargs):
                self.calls+=1
                if self.calls==2: raise OllamaError('memory exceeded')
                return {'content':'Có bằng chứng backend/OrderService.java:3'}
        out=Path(self.tmp.name)/'out'
        llm=UnstableLLM()
        first=export_overview(self.repo,out,llm=llm,verbose=False)
        manifest=json.loads((out/'analysis_manifest.json').read_text('utf-8'))
        self.assertEqual(manifest['status'],'incomplete')
        self.assertEqual(first['ai_failures'],1)
        self.assertEqual(manifest['chunks_completed'],1)
        restarted=export_overview(self.repo,out,llm=llm,verbose=False)
        manifest2=json.loads((out/'analysis_manifest.json').read_text('utf-8'))
        self.assertEqual(manifest2['status'],'complete')
        self.assertGreaterEqual(restarted['ai_cached_chunks'],1)
        self.assertEqual(manifest2['files_completed'],5)

    def test_changed_file_reanalyzed(self):
        from overview import export_overview
        import shutil
        class CountingLLM:
            model='qwen3:8b';num_ctx=2048
            def __init__(self):self.calls=0
            def call(self, messages, tools=False, **kwargs):
                self.calls+=1
                return {'content':'Phân tích file có dẫn chứng'}
        with tempfile.TemporaryDirectory() as root:
            local=Path(root)/'src'
            shutil.copytree(SAMPLE,local)
            repo=Repo(local,Path(root)/'index.sqlite')
            llm=CountingLLM()
            out=Path(root)/'out'
            export_overview(repo,out,llm=llm,verbose=False)
            previous=llm.calls
            changed=local/'backend'/'OrderService.java'
            changed.write_text(changed.read_text('utf-8')+'\n// changed contents\n',encoding='utf-8')
            export_overview(repo,out,llm=llm,verbose=False)
            self.assertGreater(llm.calls,previous)

    def test_cli_design_defaults_to_nemotron_2048(self):
        import subprocess
        output=subprocess.run([sys.executable,str(SAMPLE.parent/'agent.py'),'--help'],capture_output=True,text=True)
        self.assertEqual(output.returncode,0)
        self.assertIn('default 2048', output.stdout)
        self.assertIn('nemotron-3.5-bolt:e4b',output.stdout)
