"""EC2-side worker with periodic off-instance backup and bounded execution."""
from __future__ import annotations
from contextlib import closing
import json
import hashlib
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from urllib import request
from zipfile import ZipFile,ZIP_DEFLATED

BASE=Path("/opt/t07-run")
OUT=BASE/"results"
CONF=json.loads((BASE/"config.json").read_text())
STOP=threading.Event()
LOCK=threading.Lock()
DEADLINE=time.monotonic()+max(1,CONF["minutes"]*60-180)
STATUS={"stage":"start","status":"running"}
RUNTIME=BASE/"runtime"
VERSION="0.40.26"
MODEL="nemotron-3.5-bolt:e4b"

def runtime_environment(runtime):
    # cloud-init/user-data may have no HOME. Ollama needs a writable home
    # for its local key/config even when OLLAMA_MODELS is explicitly set.
    home=(runtime/"home").resolve();home.mkdir(mode=0o700,parents=True,exist_ok=True)
    return dict(os.environ,HOME=str(home),OLLAMA_NO_CLOUD="1",OLLAMA_HOST="127.0.0.1:11434",
                OLLAMA_MODELS=str(runtime/"models"),OLLAMA_NUM_PARALLEL="1",OLLAMA_MAX_LOADED_MODELS="1",
                OLLAMA_KEEP_ALIVE="20m",LLAMA_ARG_CACHE_RAM="128",LLAMA_ARG_CACHE_REUSE="0")

def stage(name):
    STATUS["stage"]=name
    tmp=OUT/"cloud-status.tmp";tmp.write_text(json.dumps(STATUS,indent=2));tmp.replace(OUT/"cloud-status.json")
    print("stage",name,flush=True)

def upload(final=False):
    with LOCK:
        archive=BASE/("final.zip" if final else "checkpoint.zip"); errors=[]
        with ZipFile(archive,"w",ZIP_DEFLATED,compresslevel=4) as z:
            for p in sorted(OUT.rglob("*")):
                if not p.is_file() or p.name.endswith((".tmp","-journal","-wal","-shm")):continue
                rel=p.relative_to(OUT).as_posix()
                try:
                    if p.suffix==".sqlite":
                        temp=BASE/"backup.sqlite";temp.unlink(missing_ok=True)
                        with closing(sqlite3.connect(f"file:{p}?mode=ro",uri=True,timeout=3)) as src, closing(sqlite3.connect(temp)) as dst:
                            src.backup(dst,pages=256)
                        z.write(temp,rel);temp.unlink()
                    else:z.write(p,rel)
                except (OSError,sqlite3.Error) as e:errors.append([rel,type(e).__name__])
            z.writestr("checkpoint_manifest.json",json.dumps({"final":final,"copy_errors":errors,"unix_time":time.time()}))
        try:
            req=request.Request(CONF["final_put" if final else "checkpoint_put"],data=archive.read_bytes(),method="PUT",headers={"Content-Type":"application/zip"})
            with request.urlopen(req,timeout=45) as r:return r.status in (200,201,204)
        except OSError:
            print("S3 upload failed",final,flush=True);return False

def notice():
    try:
        base="http://169.254.169.254/latest/"
        with request.urlopen(request.Request(base+"api/token",method="PUT",headers={"X-aws-ec2-metadata-token-ttl-seconds":"60"}),timeout=2) as f:token=f.read().decode()
        with request.urlopen(request.Request(base+"meta-data/spot/instance-action",headers={"X-aws-ec2-metadata-token":token}),timeout=2) as f:return json.load(f)
    except (OSError,ValueError):return None

def heartbeat():
    last=0
    while not STOP.is_set():
        n=notice()
        if n:STATUS["spot_interruption"]=n;STOP.set();return
        if time.monotonic()-last>=45:
            try:upload()
            except Exception as e:print("checkpoint error",type(e).__name__,flush=True)
            last=time.monotonic()
        STOP.wait(5)

def kill(p):
    if p is not None and p.poll() is None:
        try:os.killpg(p.pid,signal.SIGTERM);p.wait(timeout=8)
        except subprocess.TimeoutExpired:os.killpg(p.pid,signal.SIGKILL);p.wait()
        except ProcessLookupError:pass

def run(cmd,filename,env=None,check=True):
    with (OUT/filename).open("ab") as fp:
        p=subprocess.Popen(cmd,stdout=fp,stderr=subprocess.STDOUT,env=env,start_new_session=True)
        try:
            while p.poll() is None:
                if STOP.is_set() or time.monotonic()>=DEADLINE:raise TimeoutError("Spot interruption or deadline")
                time.sleep(1)
            if check and p.returncode:raise RuntimeError(f"{cmd[0]} exited {p.returncode}")
            return p.returncode
        finally:kill(p)

def acceptance_command(conf,base,out):
    if conf.get("warm_sha256"):
        seed=base/"warm-seed.zip"
        if hashlib.sha256(seed.read_bytes()).hexdigest()!=conf["warm_sha256"]:
            raise ValueError("Warm archive SHA256 mismatch")
        cmd=["python3.11",str(base/"app/scripts/t07/replay_reasoning.py"),str(seed),
             "--out",str(out/"acceptance"),"--agent-commit",conf["commit"],
             "--batch",str(conf["batch"]),"--cases","A1","A2","B1","W1","W2"]
    else:
        cmd=["python3.11",str(base/"app/scripts/t07/accept.py"),"--out",str(out/"acceptance"),
             "--worker-source",str(base/"worker.py"),"--agent-commit",conf["commit"],
             "--batch",str(conf["batch"]),"--low-memory","--rounds","5","--cases",*conf["cases"]]
    return cmd

def main():
    OUT.mkdir(exist_ok=True,parents=True);RUNTIME.mkdir(exist_ok=True)
    shutil.copyfile(BASE/"input-provenance.json",OUT/"input-provenance.json")
    thread=threading.Thread(target=heartbeat,daemon=True);thread.start();server=None;rc=3
    ollama=RUNTIME/"bin/ollama"
    try:
        stage("system")
        env=runtime_environment(RUNTIME)
        for cmd,file in [(["uname","-a"],"uname.log"),(["lscpu"],"cpu.log"),(["free","-h"],"memory.log"),(["df","-h"],"disk.log")]:run(cmd,file)
        packages=[x for x in ("zstd","python3.11") if not shutil.which(x)]
        if packages:run(["dnf","-y","install",*packages],"install.log")
        stage("download-runtime")
        release=RUNTIME/"ollama.tar.zst"
        run(["curl","-fLSs","--retry","3","--connect-timeout","30","-o",str(release),
             f"https://github.com/ollama/ollama/releases/download/v{VERSION}/ollama-linux-amd64.tar.zst"],"install.log")
        run(["tar","--zstd","-xf",str(release),"-C",str(RUNTIME),"--wildcards","--no-wildcards-match-slash","bin/ollama","lib/ollama/*"],"install.log")
        release.unlink()
        stage("start-ollama")
        with (OUT/"ollama.log").open("ab") as fp:
            server=subprocess.Popen([str(ollama),"serve"],env=env,stdout=fp,stderr=subprocess.STDOUT,start_new_session=True)
        for _ in range(60):
            if STOP.is_set():raise TimeoutError("Spot interruption while starting Ollama")
            code=server.poll()
            if code is not None:raise RuntimeError(f"Ollama exited with code {code}; see ollama.log")
            try:
                with request.urlopen("http://127.0.0.1:11434/api/version",timeout=2) as f:(OUT/"version.json").write_bytes(f.read())
                break
            except OSError:time.sleep(1)
        else:raise RuntimeError("Ollama startup timed out")
        stage("pull-model")
        run([str(ollama),"pull",MODEL],"pull.log",env)
        stage("test")
        cmd=acceptance_command(CONF,BASE,OUT)
        rc=run(cmd,"acceptance.log",env,check=False)
        STATUS["status"]="awaiting_semantic_review" if rc==0 else "incomplete"
    except BaseException as e:
        STATUS.update(status="error_or_interrupted",failed_stage=STATUS["stage"],error_type=type(e).__name__,error=str(e)[:180])
    finally:
        STOP.set();kill(server);STATUS["test_exit_code"]=rc;stage("finished")
        thread.join(timeout=50)
        for _ in range(2):
            if upload(final=True):print("Final uploaded",flush=True);break
            time.sleep(1)
        else:rc=4
    return rc
if __name__=="__main__":sys.exit(main())
