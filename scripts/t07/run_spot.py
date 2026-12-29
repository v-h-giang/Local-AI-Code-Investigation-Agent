"""One-time AWS Spot acceptance from the user's computer. Default: price preview."""
from __future__ import annotations
import argparse
import base64
from datetime import datetime,timedelta,timezone
import hashlib
import io
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
import tempfile
import uuid
from urllib import request
from zipfile import ZipFile,ZIP_DEFLATED,BadZipFile

ROOT=Path(__file__).resolve().parents[2]
BASE="ae2401bc343f6ff56a99c0c9399e4ca295886dff"
MS="47fa59f8e9d7b91e382834b42ecff45e22e2d890"
WORKER="python/samples/04-hosting/durabletask/05_multi_agent_orchestration_concurrency/worker.py"
WORKER_HASH="ea962b98d0ab611f5b4d46fa33fef26541a72e506dbf9ecdc0bad77ecfbce696"
TYPES="c7a.2xlarge,c7i.2xlarge,c6a.2xlarge,c6i.2xlarge,m7i.2xlarge,m6i.2xlarge,m7i.xlarge,m6a.xlarge,m6i.xlarge"
CAPACITY={"InsufficientInstanceCapacity","InsufficientFreeAddressesInSubnet","Unsupported",
          "MaxSpotInstanceCountExceeded","SpotMaxPriceTooLow","VcpuLimitExceeded","InstanceLimitExceeded"}
ACTIVE={"pending","running","stopping","stopped","shutting-down"}

def err(e):return getattr(e,"response",{}).get("Error",{}).get("Code",type(e).__name__)
TRANSIENT={"EndpointConnectionError","ConnectTimeoutError","ReadTimeoutError","ConnectionClosedError",
           "HTTPClientError","ProxyConnectionError","ConnectionError","TimeoutError",
           "RequestTimeout","RequestTimeoutException","Throttling","ThrottlingException",
           "RequestLimitExceeded","ServiceUnavailable","InternalError","InternalFailure","SlowDown","500","503"}

def retry_io(fn,label,attempts=3):
    for i in range(attempts):
        try:return fn()
        except Exception as e:
            if err(e) not in TRANSIENT or i+1==attempts:raise
            delay=5*2**i
            print(label,err(e),"retry in",delay,"s",flush=True)
            time.sleep(delay)

def local_error(e):
    # Print actionable file/OS details without dumping signed AWS URLs.
    if isinstance(e,OSError):
        return f"{type(e).__name__}: {e.strerror or str(e)}"+(
            f" | path={e.filename}" if e.filename else "")+(
            f" | target={e.filename2}" if getattr(e,"filename2",None) else "")
    return f"{type(e).__name__}: {e}"
def state_write(p,d):
    t=p.with_suffix(".tmp");t.write_text(json.dumps(d,indent=2,default=str),encoding="utf-8");t.replace(p)
def clients(profile,region):
    import boto3
    from botocore.config import Config
    session=boto3.Session(profile_name=profile,region_name=region)
    c=Config(connect_timeout=10,read_timeout=45,retries={"mode":"standard","max_attempts":3})
    s=session.client("s3",config=Config(signature_version="s3v4",connect_timeout=10,read_timeout=60,
          retries={"mode":"standard","max_attempts":3},s3={"addressing_style":"virtual"}))
    return session.client("ec2",config=c),session.client("ssm",config=c),s,session.client("sts",config=c).get_caller_identity()["Account"]

def offers(ec2,types,limit,subnet=None,min_vcpus=8):
    subs=ec2.describe_subnets(SubnetIds=[subnet])["Subnets"] if subnet else ec2.describe_subnets(Filters=[
        {"Name":"default-for-az","Values":["true"]},{"Name":"state","Values":["available"]}])["Subnets"]
    zones={s["AvailabilityZone"]:s for s in subs if s["State"]=="available" and s.get("AvailableIpAddressCount",0)>0}
    if not zones:raise RuntimeError("No available public default subnet; use --subnet-id with internet access")
    info={}
    for r in ec2.describe_instance_types(InstanceTypes=types)["InstanceTypes"]:
        if r["MemoryInfo"]["SizeInMiB"]>=16384 and r["VCpuInfo"]["DefaultVCpus"]>=min_vcpus and "x86_64" in r["ProcessorInfo"]["SupportedArchitectures"] and "spot" in r["SupportedUsageClasses"] and not r.get("BurstablePerformanceSupported"):
            info[r["InstanceType"]]=r
    if not info:return []
    offered=set()
    for pg in ec2.get_paginator("describe_instance_type_offerings").paginate(LocationType="availability-zone",Filters=[
        {"Name":"instance-type","Values":list(info)},{"Name":"location","Values":list(zones)}]):
        offered.update((x["Location"],x["InstanceType"]) for x in pg["InstanceTypeOfferings"])
    latest={}
    for pg in ec2.get_paginator("describe_spot_price_history").paginate(InstanceTypes=list(info),ProductDescriptions=["Linux/UNIX"],StartTime=datetime.now(timezone.utc)-timedelta(hours=3)):
        for r in pg["SpotPriceHistory"]:
            k=(r["AvailabilityZone"],r["InstanceType"])
            if k in offered and (k not in latest or latest[k]["Timestamp"]<r["Timestamp"]):latest[k]=r
    result=[]
    for (az,typ),r in latest.items():
        if float(r["SpotPrice"])<=limit:
            s=zones[az];result.append(dict(az=az,type=typ,price=float(r["SpotPrice"]),
                memory=info[typ]["MemoryInfo"]["SizeInMiB"]/1024,vcpu=info[typ]["VCpuInfo"]["DefaultVCpus"],
                timestamp=r["Timestamp"].isoformat(),subnet=s["SubnetId"],vpc=s["VpcId"]))
    return sorted(result,key=lambda x:(x["price"],-x["memory"],x["type"],x["az"]))

def load_warm_archive(path):
    """Validate archive and restore fixture copies locally before any spend."""
    sys.path.insert(0,str(ROOT))
    from scripts.t07.replay_reasoning import prepare_archive,restore_case
    if path.stat().st_size>50_000_000:
        raise ValueError("Warm archive exceeds 50 MB")
    raw=path.read_bytes()
    with ZipFile(io.BytesIO(raw)) as z:
        if sum(x.file_size for x in z.infolist())>100_000_000 or z.testzip() is not None:
            raise ValueError("Warm archive oversized or corrupt")
        prior,reports=prepare_archive(z)
        with tempfile.TemporaryDirectory(prefix="t10-warm-preflight-") as tmp:
            for v,row in reports.items():
                restore_case(z,Path(tmp),v,row)
        return raw,reports["worker"]["source"][WORKER].encode(),prior["agent_commit"]

def build_bundle(repo,worker_path,warm_archive=None):
    commit=subprocess.check_output(["git","rev-parse","HEAD"],cwd=repo,text=True).strip()
    if not re.fullmatch("[0-9a-f]{40}",commit):raise RuntimeError("Cannot resolve app commit")
    if commit!=BASE and subprocess.run(["git","merge-base","--is-ancestor",BASE,commit],cwd=repo,capture_output=True).returncode:
        raise RuntimeError("Repository does not contain T07 base ae2401b; git fetch/pull first")
    tracked=subprocess.check_output(["git","archive","--format=zip","--prefix=app/",commit],cwd=repo)
    seed=None;seed_commit=None
    if warm_archive:
        seed,worker,seed_commit=load_warm_archive(warm_archive)
    elif worker_path:worker=Path(worker_path).read_bytes()
    else:
        with request.urlopen(f"https://raw.githubusercontent.com/microsoft/agent-framework/{MS}/{WORKER}",timeout=45) as f:worker=f.read(500000)
    if hashlib.sha256(worker).hexdigest()!=WORKER_HASH:raise RuntimeError("Pinned Microsoft fixture hash mismatch")
    out=io.BytesIO()
    harness=("accept.py","cloud.py","reasoning.py")+(("replay_reasoning.py",) if seed is not None else ())
    # Package scripts from the committed revision as well as app modules.
    # Avoid silently testing a mixed revision after a local edit.
    with ZipFile(io.BytesIO(tracked)) as source:
        scripts={n:source.read("app/scripts/t07/"+n) for n in harness}
    prov=dict(commit=commit,ms_commit=MS,worker_sha256=WORKER_HASH,
              harness={n:hashlib.sha256(b).hexdigest() for n,b in scripts.items()})
    if seed is not None:
        prov.update(mode="warm_replay",archive_sha256=hashlib.sha256(seed).hexdigest(),archive_commit=seed_commit)
    with ZipFile(io.BytesIO(tracked)) as src,ZipFile(out,"w",ZIP_DEFLATED) as z:
        for x in src.infolist():
            path=Path(x.filename)
            if x.is_dir() or (x.external_attr>>16)&0o170000==0o120000:continue
            if (len(path.parts)==2 and path.suffix in (".py",".json") and not path.name.startswith(".")) or x.filename=="app/scripts/semantic_knowledge_probe.py":
                z.writestr(x.filename,src.read(x))
        for name,data in scripts.items():z.writestr("app/scripts/t07/"+name,data)
        z.writestr("worker.py",worker)
        if seed is not None:z.writestr("warm-seed.zip",seed)
        z.writestr("input-provenance.json",json.dumps(prov,indent=2))
    return commit,out.getvalue(),prov

def user_data(cfg,in_url,log_url):
    enc=lambda v:shlex.quote(base64.b64encode(v.encode()).decode())
    script=f"""#!/bin/bash
set -eu
umask 077
BASE=/opt/t07-run
mkdir -p "$BASE/results"
exec >>"$BASE/results/bootstrap.log" 2>&1
shutdown -P +{cfg['minutes']} "T07 time limit"
finish() {{
  rc=$?
  trap - EXIT
  set +e
  echo "bootstrap exit=$rc"
  url=$(printf %s {enc(log_url)} | base64 -d)
  curl -fsS --connect-timeout 5 --max-time 20 -X PUT -T "$BASE/results/bootstrap.log" "$url" >/dev/null 2>&1
  sync
  systemctl poweroff
}}
trap finish EXIT
printf %s {enc(json.dumps(cfg,separators=(',',':')))} | base64 -d >"$BASE/config.json"
url=$(printf %s {enc(in_url)} | base64 -d)
curl -fsSL --retry 2 --connect-timeout 15 --max-time 120 -o "$BASE/input.zip" "$url"
unset url
echo {shlex.quote(cfg['input_sha256']+'  /opt/t07-run/input.zip')} | sha256sum -c -
python3 -m zipfile -e "$BASE/input.zip" "$BASE"
python3 -u "$BASE/app/scripts/t07/cloud.py"
"""
    if len(script.encode())>16000:raise RuntimeError("EC2 user data too large")
    return script

def instances(ec2,s):
    return [x for pg in ec2.get_paginator("describe_instances").paginate(Filters=[{"Name":"tag:T07RunId","Values":[s["run"]]}])
            for r in pg["Reservations"] for x in r["Instances"]]
def terminate(ec2,s):
    ids=set(s["ids"]);confirmed=set()
    for _ in range(6 if s.get("uncertain") and not ids else 1):
        try:
            for x in instances(ec2,s):
                if x["State"]["Name"]=="terminated":confirmed.add(x["InstanceId"])
                elif x["State"]["Name"] in ACTIVE:ids.add(x["InstanceId"])
        except Exception as e:
            print("Instance lookup",err(e),flush=True)
            if not ids:raise
        if ids or confirmed:break
        if s.get("uncertain"):time.sleep(3)
    if not ids:return bool(confirmed) or not s.get("uncertain",False)
    for iid in sorted(ids-confirmed):
        print("Terminating",iid,flush=True)
        try:
            ec2.terminate_instances(InstanceIds=[iid])
            ec2.get_waiter("instance_terminated").wait(InstanceIds=[iid],WaiterConfig={"Delay":10,"MaxAttempts":30})
        except Exception as e:
            if err(e)!="InvalidInstanceID.NotFound":raise
            # A missing ID alone is not proof of termination (EC2 eventual consistency).
            listed=instances(ec2,s)
            if not any(x["InstanceId"]==iid and x["State"]["Name"]=="terminated" for x in listed):
                s["termination_error"]="InvalidInstanceID.NotFound: no explicit terminal state for "+iid
                print("TERMINATION UNCONFIRMED",s["termination_error"],flush=True)
                return False
    s.pop("termination_error",None)
    return True

def delete_groups(ec2,s):
    groups=set(s["groups"])
    try:groups.update(x["GroupId"] for x in ec2.describe_security_groups(Filters=[{"Name":"tag:T07RunId","Values":[s["run"]]}])["SecurityGroups"])
    except Exception:pass
    for g in groups:
        for _ in range(6):
            try:ec2.delete_security_group(GroupId=g);break
            except Exception as e:
                if err(e)=="InvalidGroup.NotFound":break
                if err(e)!="DependencyViolation":print("SG cleanup",g,err(e));break
                time.sleep(5)

def pull(s3,s,root):
    for key in ("checkpoint.zip","final.zip","bootstrap.log"):
        try:h=s3.head_object(Bucket=s["bucket"],Key=key)
        except Exception as e:
            if err(e) in ("404","NoSuchKey","NotFound"):continue
            raise
        p=root/key
        if s["downloaded"].get(key)==h["ETag"] and p.exists():continue
        tmp=root/(key+".part");s3.download_file(s["bucket"],key,str(tmp))
        if tmp.stat().st_size!=h["ContentLength"]:continue
        if key.endswith(".zip"):
            with ZipFile(tmp) as z:
                if z.testzip() is not None or "checkpoint_manifest.json" not in z.namelist():raise RuntimeError("Invalid artifact archive")
        tmp.replace(p);s["downloaded"][key]=h["ETag"];print("Saved",p,h["ContentLength"],flush=True)
    return (root/"final.zip").is_file()

def monitor(ec2,s3,s,root,path,deadline):
    delay=5
    while time.monotonic()<deadline:
        try:
            if pull(s3,s,root):
                state_write(path,s);return True
            listed=instances(ec2,s)
            if listed and all(x["State"]["Name"] in ("terminated","shutting-down") for x in listed):
                time.sleep(min(3,max(0,deadline-time.monotonic())))
                final=pull(s3,s,root);state_write(path,s);return final
            delay=5;pause=15
        except Exception as e:
            if err(e) not in TRANSIENT:raise
            s["monitor_network_errors"]=s.get("monitor_network_errors",0)+1
            s["last_monitor_error"]=err(e)
            print("Monitor connection lost:",err(e),"retry in",delay,"s; EC2 left running until original deadline",flush=True)
            pause=delay;delay=min(delay*2,60)
        state_write(path,s)
        if (root/"final.zip").is_file():return True
        time.sleep(min(pause,max(0,deadline-time.monotonic())))
    return (root/"final.zip").is_file()

def inspect_final(root,requested=None,warm_sha=None):
    """Downloading a final archive is not evidence of a successful test."""
    result={"archive_downloaded":(root/"final.zip").is_file(),"structural_pass":False,
            "semantic_review":"not_run","status":"no_final_archive"}
    if not result["archive_downloaded"]:return result
    result["status"]="invalid_or_incomplete_final"
    try:
        with ZipFile(root/"final.zip") as z:
            if z.testzip() is not None:raise ValueError("ZIP CRC check failed")
            manifest=json.loads(z.read("checkpoint_manifest.json"))
            if manifest.get("final") is not True or manifest.get("copy_errors")!=[]:
                raise ValueError("Final manifest is incomplete")
            cloud=json.loads(z.read("cloud-status.json"))
            result.update(cloud_status=cloud.get("status"),test_exit_code=cloud.get("test_exit_code"),
                          failed_stage=cloud.get("failed_stage"),error=cloud.get("error"))
            if cloud.get("stage")!="finished" or cloud.get("status")!="awaiting_semantic_review" or type(cloud.get("test_exit_code")) is not int or cloud["test_exit_code"]!=0:
                result["status"]="test_failed_or_interrupted";return result
            summary=json.loads(z.read("acceptance/summary.json"))
            names=summary.get("requested")
            if not isinstance(names,list) or not names or any(n not in ("multi","sql","worker","reasoning") for n in names):
                raise ValueError("Invalid requested cases")
            if requested is not None and set(names)!=set(requested):raise ValueError("Requested cases do not match launch")
            expected=({"A","B"} if "multi" in names else set())|({n for n in names if n!="multi"})
            cases=summary.get("cases")
            if summary.get("status")!="awaiting_semantic_review" or summary.get("structural_pass") is not True or not isinstance(cases,dict) or set(cases)!=expected or any(v is not True for v in cases.values()):
                raise ValueError("Acceptance summary does not prove all requested structural checks passed")
            if "reasoning" in names:
                if names!=["reasoning"]:raise ValueError("T10 must run separately")
                probe=json.loads(z.read("acceptance/reasoning.json"))
                rows=probe.get("questions",[])
                if (probe.get("structural_pass") is not True or
                        [r.get("id") for r in rows]!=["A1","A2","B1","W1","W2"] or
                        any(r.get("structural_pass") is not True for r in rows) or
                        not probe.get("checks") or any(v is not True for v in probe["checks"].values())):
                    raise ValueError("T10 reasoning evidence missing or incomplete")
            if warm_sha is not None:
                prov=json.loads(z.read("input-provenance.json"))
                if (names!=["reasoning"] or summary.get("mode")!="warm_replay" or
                    probe.get("mode")!="warm_replay" or prov.get("mode")!="warm_replay" or
                    any(x.get("archive_sha256")!=warm_sha for x in (summary,probe,prov)) or
                    summary.get("agent_commit")!=prov.get("commit") or
                    probe.get("agent_commit")!=prov.get("commit") or
                    summary.get("archive_commit")!=prov.get("archive_commit") or
                    probe.get("archive_commit")!=prov.get("archive_commit") or
                    any(r.get("navigation_calls")!=0 for r in rows)):
                    raise ValueError("Warm replay provenance or navigation evidence mismatch")
                result.update(mode="warm_replay",archive_sha256=warm_sha)
            elif summary.get("mode")=="warm_replay":
                raise ValueError("Warm archive cannot prove cold acceptance")
            result.update(structural_pass=True,semantic_review="pending",status="awaiting_semantic_review",cases=cases)
    except (OSError,ValueError,KeyError,TypeError,AttributeError,BadZipFile) as e:
        result["error"]=str(e)[:180]
    return result

def record_final(root,s):
    result=inspect_final(root,s.get("cases"),s.get("warm_sha256"));s["test_result"]=result
    print("Artifact",result["archive_downloaded"],"test_status",result["status"],
          "structural_pass",result["structural_pass"],"semantic_review",result["semantic_review"],flush=True)
    if result.get("error"):print("Test error",result["error"],flush=True)
    return result["structural_pass"]

def clean_s3(s3,s):
    if not s["bucket_created"] or s.get("bucket_deleted"):return
    for pg in s3.get_paginator("list_objects_v2").paginate(Bucket=s["bucket"]):
        objs=[{"Key":v["Key"]} for v in pg.get("Contents",[])]
        if objs:s3.delete_objects(Bucket=s["bucket"],Delete={"Objects":objs,"Quiet":True})
    s3.delete_bucket(Bucket=s["bucket"]);s["bucket_deleted"]=True

def configure_bucket(s3,s,path,region):
    kw={"Bucket":s["bucket"]}
    if region!="us-east-1":kw["CreateBucketConfiguration"]={"LocationConstraint":region}
    s3.create_bucket(**kw);s["bucket_created"]=True;state_write(path,s)
    s3.put_public_access_block(Bucket=s["bucket"],PublicAccessBlockConfiguration={"BlockPublicAcls":True,"IgnorePublicAcls":True,"BlockPublicPolicy":True,"RestrictPublicBuckets":True})
    s3.put_bucket_encryption(Bucket=s["bucket"],ServerSideEncryptionConfiguration={"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]})
    s3.put_bucket_lifecycle_configuration(Bucket=s["bucket"],LifecycleConfiguration={"Rules":[{"ID":"expire-test-data","Status":"Enabled","Filter":{"Prefix":""},"Expiration":{"Days":7},"AbortIncompleteMultipartUpload":{"DaysAfterInitiation":1}}]})

def options(offer,ami,rootdev,sg,tags,token,price,ud):
    return {"ImageId":ami,"InstanceType":offer["type"],"MinCount":1,"MaxCount":1,"ClientToken":token,
        "NetworkInterfaces":[{"DeviceIndex":0,"SubnetId":offer["subnet"],"Groups":[sg],"AssociatePublicIpAddress":True,"DeleteOnTermination":True}],
        "InstanceMarketOptions":{"MarketType":"spot","SpotOptions":{"MaxPrice":format(price,".6f"),"SpotInstanceType":"one-time","InstanceInterruptionBehavior":"terminate"}},
        "InstanceInitiatedShutdownBehavior":"terminate","BlockDeviceMappings":[{"DeviceName":rootdev,"Ebs":{"VolumeSize":40,"VolumeType":"gp3","Encrypted":True,"DeleteOnTermination":True}}],
        "MetadataOptions":{"HttpEndpoint":"enabled","HttpTokens":"required","HttpPutResponseHopLimit":1},
        "TagSpecifications":[{"ResourceType":x,"Tags":tags} for x in ("instance","volume")],"UserData":ud}

def launch(a,ec2,ssm,s3,account):
    rows=offers(ec2,a.instance_types.split(","),a.max_price,a.subnet_id,a.min_vcpus)
    if not rows:raise RuntimeError("No eligible Spot quote within cap. No EC2 created.")
    for r in rows[:8]:print(r)
    print(f"Configured compute cap estimate ${a.max_price*a.max_minutes/60:.2f}, plus EBS/IP/S3/transfer and teardown time.")
    if not a.launch:print("Preview only. Add --launch to create billable resources.");return 0
    warm=getattr(a,"warm_archive",None)
    print("Local preflight: preparing committed bundle"+(" and warm SQLite archive" if warm else ""),flush=True)
    try:
        commit,blob,prov=build_bundle(a.repo,a.worker_source,warm)
    except Exception as e:
        raise RuntimeError("Local bundle preflight failed: "+local_error(e)) from e
    print("Local preflight passed; preparing recovery state",flush=True)
    run=uuid.uuid4().hex;root=a.out.resolve()/("t07-"+run[:12]);root.mkdir(parents=True);path=root/"aws-state.json"
    s=dict(run=run,profile=a.profile,region=a.region,account=account,bucket="t07-accept-"+run,bucket_created=False,bucket_deleted=False,
          ids=[],groups=[],downloaded={},commit=commit,uncertain=False,minutes=a.max_minutes,max_price=a.max_price,cases=a.cases,warm_sha256=prov.get("archive_sha256"));state_write(path,s)
    print("Recovery file:",path,flush=True);final=False;terminated=False
    try:
        ami=ssm.get_parameter(Name="/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64")["Parameter"]["Value"]
        image=ec2.describe_images(ImageIds=[ami])["Images"][0]
        if image["Architecture"]!="x86_64" or image["RootDeviceType"]!="ebs":raise RuntimeError("Unexpected AMI")
        configure_bucket(s3,s,path,a.region)
        s3.put_object(Bucket=s["bucket"],Key="input.zip",Body=blob,ContentType="application/zip")
        sign=lambda method,key:s3.generate_presigned_url(method,Params={"Bucket":s["bucket"],"Key":key},ExpiresIn=a.max_minutes*60+3600)
        with request.urlopen(request.Request(sign("put_object","probe"),data=b"probe",method="PUT"),timeout=30):pass
        assert s3.get_object(Bucket=s["bucket"],Key="probe")["Body"].read()==b"probe"
        s3.delete_object(Bucket=s["bucket"],Key="probe")
        state_write(root/"input-provenance.json",prov)
        cfg=dict(minutes=a.max_minutes,commit=commit,input_sha256=hashlib.sha256(blob).hexdigest(),
                 batch=a.batch,cases=a.cases,warm_sha256=prov.get("archive_sha256"),checkpoint_put=sign("put_object","checkpoint.zip"),final_put=sign("put_object","final.zip"))
        ud=user_data(cfg,sign("get_object","input.zip"),sign("put_object","bootstrap.log"))
        tags=[{"Key":"Name","Value":"t07-"+run[:12]},{"Key":"T07RunId","Value":run}]
        vpcs={}
        for i,r in enumerate(rows[:4]):
            if r["vpc"] not in vpcs:
                g=ec2.create_security_group(GroupName="t07-"+run[:16],Description="Temporary T07, no inbound",VpcId=r["vpc"],TagSpecifications=[{"ResourceType":"security-group","Tags":tags}])["GroupId"]
                s["groups"].append(g);vpcs[r["vpc"]]=g;state_write(path,s)
            token=run+"-"+str(i);s.update(uncertain=True,offer=r,client_token=token);state_write(path,s)
            try:
                instance=ec2.run_instances(**options(r,ami,image["RootDeviceName"],vpcs[r["vpc"]],tags,token,a.max_price,ud))["Instances"][0]
            except Exception as e:
                if err(e) in CAPACITY:
                    s["uncertain"]=False;state_write(path,s);print("Spot unavailable",r["type"],r["az"],err(e),flush=True);continue
                raise
            s["ids"].append(instance["InstanceId"]);s["uncertain"]=False;state_write(path,s)
            print("EC2",instance["InstanceId"],r,flush=True);break
        if not s["ids"]:raise RuntimeError("No Spot capacity; no On-Demand fallback")
        deadline=time.monotonic()+a.max_minutes*60
        final=monitor(ec2,s3,s,root,path,deadline)
    except KeyboardInterrupt:print("Ctrl+C: retrieving checkpoint and terminating",flush=True)
    except Exception as e:
        print("Launch/run error",err(e),flush=True)
        if isinstance(e,RuntimeError):print(str(e),flush=True)
    finally:
        if s["bucket_created"]:
            try:final=retry_io(lambda:pull(s3,s,root),"Download")
            except Exception as e:print("Download error",err(e),flush=True)
        final=final or (root/"final.zip").is_file()
        state_write(path,s)
        try:terminated=retry_io(lambda:terminate(ec2,s),"Terminate")
        except Exception as e:
            s["termination_error"]=err(e);print("TERMINATION UNCONFIRMED",err(e),flush=True)
        s["termination_confirmed"]=terminated
        state_write(path,s)
        if terminated:
            delete_groups(ec2,s)
            if final or (not s["ids"] and not s["uncertain"]):
                try:clean_s3(s3,s)
                except Exception as e:print("S3 cleanup",err(e),flush=True)
        passed=record_final(root,s);state_write(path,s)
        print("State",path,"terminated",terminated,"final",final,flush=True)
        if not final and s["bucket_created"] and not s["bucket_deleted"]:print("Partial data kept in S3 for 7 days:",s["bucket"])
    return 0 if final and terminated and passed else 2

def recover(a):
    path=a.recover.resolve();s=json.loads(path.read_text())
    ec2,_,s3,account=retry_io(lambda:clients(s["profile"],s["region"]),"AWS connection")
    if s["account"]!=account:raise RuntimeError("Different AWS account")
    final=(path.parent/"final.zip").is_file()
    if not s.get("bucket_deleted"):
        try:
            final=retry_io(lambda:pull(s3,s,path.parent),"Artifact recovery")
            s.pop("recovery_download_error",None)
        except Exception as e:
            s["recovery_download_error"]=err(e)
            print("Artifact recovery error",err(e),flush=True)
    final=final or (path.parent/"final.zip").is_file()
    # Persist the artifact verdict before any potentially failing cleanup API.
    passed=record_final(path.parent,s);state_write(path,s)
    if a.abort or final:
        if not s.get("termination_confirmed"):
            try:s["termination_confirmed"]=retry_io(lambda:terminate(ec2,s),"Terminate")
            except Exception as e:
                s["termination_confirmed"]=False;s["termination_error"]=err(e)
                print("TERMINATION UNCONFIRMED",err(e),flush=True)
            state_write(path,s)
        if s["termination_confirmed"]:
            delete_groups(ec2,s)
            if final:
                try:retry_io(lambda:clean_s3(s3,s),"S3 cleanup")
                except Exception as e:print("S3 cleanup",err(e),flush=True)
    state_write(path,s)
    print("Recovery",path,"final",final,"terminated",s.get("termination_confirmed"));return 0 if final and s.get("termination_confirmed") and passed else 2

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--profile",default="GjngLaton");p.add_argument("--region",default="ap-northeast-1")
    p.add_argument("--repo",type=Path,default=ROOT);p.add_argument("--out",type=Path,default=Path("t07_aws_results"))
    p.add_argument("--worker-source",type=Path);p.add_argument("--subnet-id");p.add_argument("--instance-types",default=TYPES)
    p.add_argument("--max-price",type=float,default=.25);p.add_argument("--max-minutes",type=int,default=120)
    p.add_argument("--min-vcpus",type=int,choices=[4,8],default=8,help="4 allows cheaper 16 GiB m-family xlarge Spot when quota is limited")
    p.add_argument("--batch",choices=[64,128,256,512],type=int,default=128)
    p.add_argument("--cases",nargs="+",choices=["multi","sql","worker","reasoning"],default=["multi","sql","worker"])
    p.add_argument("--warm-archive",type=Path,help="Reuse a previous cold T10 final.zip on EC2; no semantic learning")
    p.add_argument("--preflight-only",action="store_true",help="Validate committed bundle locally, without AWS credentials or EC2")
    p.add_argument("--launch",action="store_true");p.add_argument("--recover",type=Path);p.add_argument("--abort",action="store_true");a=p.parse_args()
    if not 10<=a.max_minutes<=360 or not 0<a.max_price<=2:p.error("Use 10..360 min and price >0 <=2 USD/hour")
    if "reasoning" in a.cases and a.cases!=["reasoning"]:p.error("T10 reasoning must run separately")
    if a.warm_archive and (a.cases!=["reasoning"] or a.worker_source or a.batch not in (64,128) or a.recover):
        p.error("--warm-archive requires --cases reasoning, batch 64/128, no --worker-source or --recover")
    if a.preflight_only:
        if a.launch or a.recover or a.abort:p.error("--preflight-only cannot launch or recover")
        try:
            commit,blob,prov=build_bundle(a.repo,a.worker_source,a.warm_archive)
        except Exception as e:
            raise RuntimeError("Local bundle preflight failed: "+local_error(e)) from e
        print("Local preflight PASS",commit,"bundle bytes",len(blob),"mode",prov.get("mode","cold"))
        return 0
    if a.recover:return recover(a)
    if a.abort:p.error("--abort requires --recover")
    return launch(a,*clients(a.profile,a.region))

if __name__=="__main__":
    try:sys.exit(main())
    except Exception as e:
        print("ERROR",err(e),file=sys.stderr)
        if isinstance(e,RuntimeError):print(str(e),file=sys.stderr)
        elif isinstance(e,OSError):print(local_error(e),file=sys.stderr)
        sys.exit(2)
