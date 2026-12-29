"""No AWS calls. Validate launch settings, terminal cleanup and artifacts."""
from io import BytesIO,StringIO
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
import json
import importlib.util
import os
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch,Mock
from zipfile import ZipFile
import run_spot as s

class FakeEC2:
    def __init__(self):self.opts=[];self.terminated=[];self.deleted=[]
    def describe_images(self,**k):return {"Images":[{"Architecture":"x86_64","RootDeviceType":"ebs","RootDeviceName":"/dev/xvda"}]}
    def create_security_group(self,**k):return {"GroupId":"sg-example"}
    def run_instances(self,**k):self.opts.append(k);return {"Instances":[{"InstanceId":"i-example"}]}
    def terminate_instances(self,**k):self.terminated.extend(k["InstanceIds"])
    def get_waiter(self,name):assert name=="instance_terminated";return SimpleNamespace(wait=lambda **k:None)
    def describe_security_groups(self,**k):return {"SecurityGroups":[]}
    def delete_security_group(self,**k):self.deleted.append(k["GroupId"])
class FakeS3:
    def put_object(self,**k):pass
    def generate_presigned_url(self,*a,**k):return "https://example.invalid/test"
    def get_object(self,**k):return {"Body":BytesIO(b"probe")}
    def delete_object(self,**k):pass
def write_archive(root,cloud=None,summary=None,manifest=None):
    with ZipFile(root/"final.zip","w") as z:
        z.writestr("checkpoint_manifest.json",json.dumps(manifest if manifest is not None else {"final":True,"copy_errors":[]}))
        z.writestr("cloud-status.json",json.dumps(cloud if cloud is not None else {"stage":"finished","status":"awaiting_semantic_review","test_exit_code":0}))
        if summary is not False:
            z.writestr("acceptance/summary.json",json.dumps(summary if summary is not None else {"status":"awaiting_semantic_review","requested":["multi","sql","worker"],"cases":{"A":True,"B":True,"sql":True,"worker":True},"structural_pass":True}))

class Tests(unittest.TestCase):
    def test_cloud_home_missing_or_empty(self):
        spec=importlib.util.spec_from_file_location("t07_cloud",Path(s.__file__).with_name("cloud.py"))
        cloud=importlib.util.module_from_spec(spec)
        with patch.object(Path,"read_text",return_value='{"minutes":120}'):
            spec.loader.exec_module(cloud)
        for inherited in (None,"","/not-the-worker-home"):
            with self.subTest(inherited=inherited),tempfile.TemporaryDirectory() as tmp:
                runtime=Path(tmp)/"runtime"
                env_base=dict(os.environ);env_base.pop("HOME",None)
                if inherited is not None:env_base["HOME"]=inherited
                with patch.dict(os.environ,env_base,clear=True):
                    env=cloud.runtime_environment(runtime)
                self.assertEqual(Path(env["HOME"]),runtime.resolve()/"home")
                self.assertEqual(env["OLLAMA_MODELS"],str(runtime/"models"))
                self.assertEqual(env["OLLAMA_HOST"],"127.0.0.1:11434")
                subprocess.run([sys.executable,"-c","import os,pathlib; (pathlib.Path(os.environ['HOME'])/'probe').write_text('ok')"],env=env,check=True)
                self.assertEqual((runtime/"home"/"probe").read_text(),"ok")

    def test_bad_archive_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/"final.zip").write_bytes(b"bad zip")
            self.assertFalse(s.inspect_final(root)["structural_pass"])

    def test_incomplete_evidence_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);write_archive(root,summary=False)
            self.assertFalse(s.inspect_final(root)["structural_pass"])
            write_archive(root,manifest={"final":True,"copy_errors":[["db.sqlite","Error"]]})
            self.assertFalse(s.inspect_final(root)["structural_pass"])
            write_archive(root,summary={"status":"awaiting_semantic_review","structural_pass":True,"requested":["multi","sql","worker"],"cases":{"A":True}})
            self.assertFalse(s.inspect_final(root)["structural_pass"])
            write_archive(root)
            self.assertFalse(s.inspect_final(root,["worker"])["structural_pass"])

    def test_worker_only_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);write_archive(root,summary={"status":"awaiting_semantic_review","structural_pass":True,"requested":["worker"],"cases":{"worker":True}})
            result=s.inspect_final(root,["worker"])
            self.assertTrue(result["structural_pass"]);self.assertEqual(result["semantic_review"],"pending")

    def test_reasoning_archive_requires_five_case_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            write_archive(root,summary={"status":"awaiting_semantic_review","structural_pass":True,"requested":["reasoning"],"cases":{"reasoning":True}})
            self.assertFalse(s.inspect_final(root,["reasoning"])["structural_pass"])
            with ZipFile(root/"final.zip","a") as z:
                z.writestr("acceptance/reasoning.json",json.dumps({
                    "structural_pass":True,"checks":{"all":True},
                    "questions":[{"id":q,"structural_pass":True} for q in ("A1","A2","B1","W1","W2")]}))
            self.assertTrue(s.inspect_final(root,["reasoning"])["structural_pass"])
            self.assertFalse(s.inspect_final(root,["worker"])["structural_pass"])

    def test_warm_archive_requires_matching_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);digest="a"*64;commit="b"*40;prior="c"*40
            meta={"mode":"warm_replay","archive_sha256":digest,"agent_commit":commit,"archive_commit":prior}
            write_archive(root,summary={**meta,"status":"awaiting_semantic_review","structural_pass":True,"requested":["reasoning"],"cases":{"reasoning":True}})
            with ZipFile(root/"final.zip","a") as z:
                z.writestr("acceptance/reasoning.json",json.dumps({**meta,"structural_pass":True,"checks":{"all":True},
                    "questions":[{"id":q,"structural_pass":True,"navigation_calls":0} for q in ("A1","A2","B1","W1","W2")]}))
                z.writestr("input-provenance.json",json.dumps({**meta,"commit":commit}))
            self.assertTrue(s.inspect_final(root,["reasoning"],digest)["structural_pass"])
            self.assertFalse(s.inspect_final(root,["reasoning"],"f"*64)["structural_pass"])
            self.assertFalse(s.inspect_final(root,["reasoning"])["structural_pass"])

    def test_warm_bundle_includes_seed_and_committed_replay(self):
        tracked=BytesIO()
        with ZipFile(tracked,"w") as z:
            for name in ("accept.py","cloud.py","reasoning.py","replay_reasoning.py"):
                z.writestr("app/scripts/t07/"+name,name.encode())
            z.writestr("app/agent_core.py",b"app")
        worker=b"fixture";seed=b"archive"
        import hashlib
        with patch.object(s.subprocess,"check_output",side_effect=[s.BASE,tracked.getvalue()]),patch.object(s,"WORKER_HASH",hashlib.sha256(worker).hexdigest()),patch.object(s,"load_warm_archive",return_value=(seed,worker,"c"*40)):
            _,bundle,prov=s.build_bundle(Path("."),None,Path("seed.zip"))
        with ZipFile(BytesIO(bundle)) as z:
            self.assertEqual(z.read("warm-seed.zip"),seed)
            self.assertEqual(z.read("app/scripts/t07/replay_reasoning.py"),b"replay_reasoning.py")
        self.assertEqual(prov["archive_sha256"],hashlib.sha256(seed).hexdigest())

    def test_restore_case_closes_sqlite_before_return(self):
        sys.path.insert(0,str(s.ROOT))
        from scripts.t07 import replay_reasoning as rr
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source=root/"original.sqlite"
            con=sqlite3.connect(source)
            con.execute("CREATE TABLE repository_meta(key TEXT,value TEXT)")
            con.execute("INSERT INTO repository_meta VALUES('root','old')")
            con.commit();con.close()
            data=BytesIO()
            with ZipFile(data,"w") as z:z.write(source,"acceptance/multi.sqlite")
            real_connect=sqlite3.connect;opened=[]
            def capture(*a,**k):
                c=real_connect(*a,**k);opened.append(c);return c
            report={"source":{"example.py":"x=1\n"},"snapshot_id":1}
            # Keep strong refs to connections so GC cannot mask a handle leak.
            tree=Mock();tree.store.read_raw.return_value=b"x=1\n"
            with ZipFile(data) as z,patch.object(rr.sqlite3,"connect",side_effect=capture),patch.object(rr,"RepositoryKnowledgeTree",return_value=tree):
                rr.restore_case(z,root,"A",report)
            self.assertEqual(len(opened),1)
            with self.assertRaises(sqlite3.ProgrammingError):opened[0].execute("SELECT 1")
            (root/"A.sqlite").unlink()

    def test_preflight_only_never_calls_aws(self):
        with patch.object(sys,"argv",["run_spot","--preflight-only","--cases","reasoning","--warm-archive","seed.zip"]),patch.object(s,"build_bundle",return_value=("a"*40,b"bundle",{"mode":"warm_replay"})),patch.object(s,"clients",side_effect=AssertionError("AWS must not be called")),redirect_stdout(StringIO()) as out:
            self.assertEqual(s.main(),0)
        self.assertIn("Local preflight PASS",out.getvalue())

    def test_cloud_warm_command_never_calls_cold_acceptance(self):
        spec=importlib.util.spec_from_file_location("t07_cloud",Path(s.__file__).with_name("cloud.py"))
        cloud=importlib.util.module_from_spec(spec)
        with patch.object(Path,"read_text",return_value='{"minutes":120}'):
            spec.loader.exec_module(cloud)
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp);seed=base/"warm-seed.zip";seed.write_bytes(b"archive")
            import hashlib
            cfg={"commit":"a"*40,"batch":128,"cases":["reasoning"],"warm_sha256":hashlib.sha256(seed.read_bytes()).hexdigest()}
            cmd=cloud.acceptance_command(cfg,base,base/"results")
            self.assertTrue(cmd[1].endswith("replay_reasoning.py"))
            self.assertIn("--agent-commit",cmd)
            self.assertNotIn("--rounds",cmd)
            self.assertTrue(cloud.acceptance_command({**cfg,"warm_sha256":None},base,base/"results")[1].endswith("accept.py"))
            with self.assertRaises(ValueError):
                cloud.acceptance_command({**cfg,"warm_sha256":"f"*64},base,base/"results")

    def test_user_data(self):
        u=s.user_data({"minutes":120,"input_sha256":"a"*64},"https://example.invalid?a=b&c=d","https://example.invalid/log")
        self.assertIn("shutdown -P +120",u);self.assertIn("systemctl poweroff",u);self.assertIn("trap finish EXIT",u)
        subprocess.run(["bash","-n"],input=u,text=True,check=True)
    def test_settings(self):
        opts=s.options({"type":"c7i.2xlarge","subnet":"subnet-example"},"ami-example","/dev/xvda","sg-example",[],"token",.25,"test")
        self.assertEqual(opts["InstanceMarketOptions"]["MarketType"],"spot")
        self.assertEqual(opts["InstanceMarketOptions"]["SpotOptions"]["SpotInstanceType"],"one-time")
        self.assertEqual(opts["InstanceInitiatedShutdownBehavior"],"terminate")
        self.assertTrue(opts["BlockDeviceMappings"][0]["Ebs"]["DeleteOnTermination"])
        self.assertEqual(opts["MetadataOptions"]["HttpTokens"],"required")
        self.assertEqual((opts["MinCount"],opts["MaxCount"]),(1,1));self.assertNotIn("IamInstanceProfile",opts)
    def run_fake(self,pulls,cloud=None):
        with tempfile.TemporaryDirectory() as tmp:
            a=SimpleNamespace(out=Path(tmp),max_price=.25,max_minutes=120,subnet_id=None,instance_types=s.TYPES,min_vcpus=8,launch=True,repo=Path(tmp),worker_source=None,
                  region="ap-northeast-1",profile="GjngLaton",batch=128,cases=["multi","sql","worker"])
            e=FakeEC2();ssm=SimpleNamespace(get_parameter=lambda **k:{"Parameter":{"Value":"ami-test"}})
            def bucket(s3,state,path,region):state["bucket_created"]=True
            def cleanup(s3,state):state["bucket_deleted"]=True
            pending=iter(pulls)
            def fake_pull(_s3,state,root):
                entry=next(pending)
                if isinstance(entry,BaseException):raise entry
                if entry:write_archive(root,cloud=cloud,summary=False if cloud else None)
                return entry
            rows=[{"az":"a","type":"c7i.2xlarge","price":.12,"vpc":"vpc-a","subnet":"subnet-a","memory":16}]
            with patch.object(s,"offers",return_value=rows),patch.object(s,"build_bundle",return_value=("a"*40,b"x",{})),patch.object(s,"configure_bucket",side_effect=bucket),patch.object(s,"clean_s3",side_effect=cleanup),patch.object(s,"pull",side_effect=fake_pull),patch.object(s,"instances",return_value=[]),patch.object(s.request,"urlopen",return_value=Mock(__enter__=Mock(return_value=None),__exit__=Mock(return_value=False))),redirect_stdout(StringIO()):
                code=s.launch(a,e,ssm,FakeS3(),"acct")
            state=json.loads(next(Path(tmp).rglob("aws-state.json")).read_text())
            self.assertEqual(e.terminated,["i-example"]);self.assertEqual(e.deleted,["sg-example"])
            self.assertTrue(state["termination_confirmed"])
            return code,state
    def test_success_cleanup(self):
        code,state=self.run_fake([True,True]);self.assertEqual(code,0);self.assertTrue(state["bucket_deleted"])
        self.assertTrue(state["test_result"]["structural_pass"]);self.assertEqual(state["test_result"]["semantic_review"],"pending")
    def test_failed_archive_still_terminates(self):
        code,state=self.run_fake([True,True],cloud={"stage":"finished","status":"error_or_interrupted","error":"Ollama did not start","error_type":"RuntimeError","test_exit_code":3})
        self.assertEqual(code,2);self.assertTrue(state["bucket_deleted"])
        self.assertTrue(state["test_result"]["archive_downloaded"]);self.assertFalse(state["test_result"]["structural_pass"])
        self.assertEqual(state["test_result"]["status"],"test_failed_or_interrupted")
        self.assertEqual(state["test_result"]["error"],"Ollama did not start")
    def test_recover_failed_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);path=root/"aws-state.json"
            write_archive(root,cloud={"stage":"finished","status":"error_or_interrupted","test_exit_code":3},summary=False)
            s.state_write(path,{"profile":"GjngLaton","region":"ap-northeast-1","account":"acct","bucket_deleted":True,"termination_confirmed":True,"groups":[],"run":"test"})
            with patch.object(s,"clients",return_value=(FakeEC2(),None,FakeS3(),"acct")),patch.object(s,"clean_s3"),redirect_stdout(StringIO()):
                self.assertEqual(s.recover(SimpleNamespace(recover=path,abort=False)),2)
            self.assertFalse(json.loads(path.read_text())["test_result"]["structural_pass"])
    def test_ctrl_c_cleanup_preserves_checkpoint(self):
        code,state=self.run_fake([KeyboardInterrupt(),False]);self.assertEqual(code,2);self.assertFalse(state["bucket_deleted"])
    def test_monitor_retries_network_without_terminating(self):
        class EndpointConnectionError(Exception):pass
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);path=root/"aws-state.json";state={}
            with patch.object(s,"pull",side_effect=[EndpointConnectionError(),EndpointConnectionError(),True]),patch.object(s.time,"sleep") as sleep,patch.object(s,"terminate") as term,redirect_stdout(StringIO()):
                self.assertTrue(s.monitor(None,None,state,root,path,s.time.monotonic()+60))
            term.assert_not_called()
            self.assertEqual([c.args[0] for c in sleep.call_args_list],[5,10])
            self.assertEqual(json.loads(path.read_text())["monitor_network_errors"],2)

    def test_monitor_nontransient_error_not_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(s,"pull",side_effect=PermissionError()) as pull,patch.object(s.time,"sleep") as sleep:
                with self.assertRaises(PermissionError):
                    s.monitor(None,None,{},root,root/"aws-state.json",s.time.monotonic()+60)
            self.assertEqual(pull.call_count,1);sleep.assert_not_called()

    def test_monitor_respects_deadline(self):
        class EndpointConnectionError(Exception):pass
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(s,"pull",side_effect=EndpointConnectionError()),patch.object(s.time,"monotonic",side_effect=[0,1,3]),patch.object(s.time,"sleep") as sleep,redirect_stdout(StringIO()):
                self.assertFalse(s.monitor(None,None,{},root,root/"aws-state.json",3))
            sleep.assert_called_once_with(2)

    def test_recovery_persists_artifact_on_missing_instance(self):
        class Missing(Exception):
            response={"Error":{"Code":"InvalidInstanceID.NotFound"}}
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);path=root/"aws-state.json";write_archive(root)
            s.state_write(path,{"profile":"GjngLaton","region":"ap-northeast-1","account":"acct","bucket_deleted":False,"termination_confirmed":False,"groups":[],"ids":["i-example"],"run":"test"})
            e=FakeEC2()
            with patch.object(e,"terminate_instances",side_effect=Missing()),patch.object(s,"instances",return_value=[]),patch.object(s,"clients",return_value=(e,None,FakeS3(),"acct")),patch.object(s,"pull",return_value=True),patch.object(s,"clean_s3") as clean,redirect_stdout(StringIO()):
                self.assertEqual(s.recover(SimpleNamespace(recover=path,abort=False)),2)
            state=json.loads(path.read_text())
            self.assertTrue(state["test_result"]["structural_pass"])
            self.assertFalse(state["termination_confirmed"])
            self.assertIn("InvalidInstanceID.NotFound",state["termination_error"])
            clean.assert_not_called()

    def test_already_terminated_does_not_terminate_again(self):
        e=FakeEC2()
        with patch.object(s,"instances",return_value=[{"InstanceId":"i-example","State":{"Name":"terminated"}}]):
            self.assertTrue(s.terminate(e,{"ids":["i-example"]}))
        self.assertEqual(e.terminated,[])

    def test_preview_no_resources(self):
        a=SimpleNamespace(max_price=.25,max_minutes=120,subnet_id=None,instance_types=s.TYPES,min_vcpus=8,launch=False)
        with patch.object(s,"offers",return_value=[{"price":.10}]),redirect_stdout(StringIO()):
            self.assertEqual(s.launch(a,None,None,None,"acct"),0)
if __name__=="__main__":unittest.main()
