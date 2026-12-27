"""No AWS calls. Validate launch settings, terminal cleanup and artifacts."""
from io import BytesIO,StringIO
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
import json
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
class Tests(unittest.TestCase):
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
    def run_fake(self,pulls):
        with tempfile.TemporaryDirectory() as tmp:
            a=SimpleNamespace(out=Path(tmp),max_price=.25,max_minutes=120,subnet_id=None,instance_types=s.TYPES,min_vcpus=8,launch=True,repo=Path(tmp),worker_source=None,
                  region="ap-northeast-1",profile="GjngLaton",batch=128,cases=["multi","sql","worker"])
            e=FakeEC2();ssm=SimpleNamespace(get_parameter=lambda **k:{"Parameter":{"Value":"ami-test"}})
            def bucket(s3,state,path,region):state["bucket_created"]=True
            def cleanup(s3,state):state["bucket_deleted"]=True
            rows=[{"az":"a","type":"c7i.2xlarge","price":.12,"vpc":"vpc-a","subnet":"subnet-a","memory":16}]
            with patch.object(s,"offers",return_value=rows),patch.object(s,"build_bundle",return_value=("a"*40,b"x",{})),patch.object(s,"configure_bucket",side_effect=bucket),patch.object(s,"clean_s3",side_effect=cleanup),patch.object(s,"pull",side_effect=pulls),patch.object(s,"instances",return_value=[]),patch.object(s.request,"urlopen",return_value=Mock(__enter__=Mock(return_value=None),__exit__=Mock(return_value=False))),redirect_stdout(StringIO()):
                code=s.launch(a,e,ssm,FakeS3(),"acct")
            state=json.loads(next(Path(tmp).rglob("aws-state.json")).read_text())
            self.assertEqual(e.terminated,["i-example"]);self.assertEqual(e.deleted,["sg-example"])
            self.assertTrue(state["termination_confirmed"])
            return code,state
    def test_success_cleanup(self):
        code,state=self.run_fake([True,True]);self.assertEqual(code,0);self.assertTrue(state["bucket_deleted"])
    def test_ctrl_c_cleanup_preserves_checkpoint(self):
        code,state=self.run_fake([KeyboardInterrupt(),False]);self.assertEqual(code,2);self.assertFalse(state["bucket_deleted"])
    def test_preview_no_resources(self):
        a=SimpleNamespace(max_price=.25,max_minutes=120,subnet_id=None,instance_types=s.TYPES,min_vcpus=8,launch=False)
        with patch.object(s,"offers",return_value=[{"price":.10}]),redirect_stdout(StringIO()):
            self.assertEqual(s.launch(a,None,None,None,"acct"),0)
if __name__=="__main__":unittest.main()
