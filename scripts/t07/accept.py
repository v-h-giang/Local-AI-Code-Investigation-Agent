"""Real Nemotron T07 acceptance, separate from T14 and full20."""
from __future__ import annotations
import argparse
from contextlib import closing
import hashlib
import io
import json
from pathlib import Path
import platform
import re
import sqlite3
import subprocess
import sys
import time
import traceback
from urllib import request
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from agent_core import Ollama
from codebase import Repo
from knowledge_cli import learn_files
from knowledge_investigation import knowledge_navigation
from knowledge_semantics import model_identity
from language_registry import physical_lines
from local_workflow import atomic_json
from repository_knowledge_tree import RepositoryKnowledgeTree
from scripts.semantic_knowledge_probe import MULTI_SOURCE

MODEL="nemotron-3.5-bolt:e4b"
DIGEST="69f2be39b309ade35ef04ee02507915f4cd839f6631e14425146cb6c9df3bd39"
MS_SHA="47fa59f8e9d7b91e382834b42ecff45e22e2d890"
WORKER="python/samples/04-hosting/durabletask/05_multi_agent_orchestration_concurrency/worker.py"
WORKER_HASH="ea962b98d0ab611f5b4d46fa33fef26541a72e506dbf9ecdc0bad77ecfbce696"
RUBRIC={
 "A":["physicist len(request)+3; chemist len(request)*2",
      "same request, two workers submit before collecting task.result()",
      "integrated project summary explains concurrent dispatch and sum"],
 "B":["only combine changes to max; old A stays immutable",
      "integrated project summary explains maximum, unchanged specialist formulas and dispatch"],
 "sql":["SUM(amount) from orders; status IN specified list; active=1; no invented conditions",
        "all physical source characters represented by bounded column fragments"],
 "worker":["both agents created with FoundryChatClient and registered",
           "separate sessions and same prompt to both agents; yield when_all waits for both",
           "positional responses mapped to physicist and chemist text",
           "get_worker configures taskhub, endpoint and credential; setup registers orchestration",
           "main starts worker and keeps alive until KeyboardInterrupt"]
}
QUESTIONS={
 "A":["How are both specialists dispatched?","How are results aggregated?"],
 "B":["How are results aggregated?","How do both specialists receive work?"],
 "sql":["Which amounts are aggregated?","How are orders filtered?"],
 "worker":["How do agents run concurrently?","How are workers configured and registered?"]
}

def sha(b): return hashlib.sha256(b).hexdigest()
def emit(path,d):
    with path.open("a",encoding="utf-8") as f:
        f.write(json.dumps(d,ensure_ascii=False,default=str)+"\n"); f.flush()

class TraceModel(Ollama):
    def __init__(self,out,batch,low_memory):
        super().__init__(model=MODEL,num_ctx=2048,timeout=600)
        self.out=out;self.batch=batch;self.low_memory=low_memory
        self.calls_used=0;self.case=""
    def call(self,messages,**kwargs):
        self.calls_used+=1
        seq=self.calls_used
        start=time.monotonic()
        emit(self.out/"calls.jsonl",{"event":"start","case":self.case,"call":seq,"messages":messages,"options":kwargs,
            "batch":self.batch,"low_memory":self.low_memory})
        print(time.strftime("%H:%M:%S"),self.case,seq,messages[-1]["content"].splitlines()[0][:135],flush=True)
        original=request.urlopen
        metrics={}
        def open_req(req,*a,**k):
            if isinstance(req,request.Request) and req.full_url==self.host+"/api/chat":
                data=json.loads(req.data)
                data["options"]["num_batch"]=self.batch
                if self.low_memory:
                    data["options"].update(use_mmap=True,draft_num_predict=0)
                req.data=json.dumps(data,ensure_ascii=False).encode()
                with original(req,*a,**k) as response:
                    raw=response.read()
                obj=json.loads(raw)
                for key in ("prompt_eval_count","eval_count","total_duration","load_duration",
                            "prompt_eval_duration","eval_duration"):
                    if type(obj.get(key)) is int:
                        metrics[key]=obj[key]
                return io.BytesIO(raw)
            return original(req,*a,**k)
        try:
            with patch("agent_core.request.urlopen",side_effect=open_req):
                resp=super().call(messages,**kwargs)
            emit(self.out/"calls.jsonl",{"event":"result","case":self.case,"call":seq,"seconds":time.monotonic()-start,"response":resp,"ollama_metrics":metrics})
            return resp
        except Exception as e:
            emit(self.out/"calls.jsonl",{"event":"error","case":self.case,"call":seq,"seconds":time.monotonic()-start,"error":str(e)})
            raise

def write_sources(root,sources):
    for rel,txt in sources.items():
        f=root/rel;f.parent.mkdir(parents=True,exist_ok=True);f.write_bytes(txt.encode())

def db_records(db,sid):
    with closing(sqlite3.connect(db)) as con:
        con.row_factory=sqlite3.Row
        return {
         "nodes":[dict(x) for x in con.execute("select * from knowledge_tree_nodes where snapshot_id=? order by node_id",(sid,))],
         "evidence":[dict(x) for x in con.execute("select e.* from knowledge_evidence e join knowledge_tree_nodes n on n.node_id=e.node_id where n.snapshot_id=? order by e.node_id,e.path,e.start_line,e.end_line",(sid,))],
         "links":[dict(x) for x in con.execute("select e.* from knowledge_aggregate_children e join knowledge_tree_nodes n on n.node_id=e.parent_id where n.snapshot_id=? order by e.parent_id,e.child_id",(sid,))]}

def learn_case(out,name,root,db,paths,llm,rounds):
    tree=RepositoryKnowledgeTree(Repo(root),db); sid=tree.store.capture()
    source={p:tree.store.read_raw(sid,p).decode() for p in paths}
    rep={"id":name,"snapshot_id":sid,"source":source,"source_hashes":{p:sha(v.encode()) for p,v in source.items()},
         "rounds":[],"checks":{},"manual_rubric":RUBRIC[name],"semantic_grade":None,"questions":[]}
    llm.case=name;before=llm.calls_used;t=time.monotonic()
    for _ in range(rounds):
        result=learn_files(tree,sid,paths,llm,rounds=1,call_limit=16)
        rep["rounds"].append(result);rep["calls"]=llm.calls_used-before
        rep["seconds"]=round(time.monotonic()-t,3)
        atomic_json(out/(name+".json"),rep)
        if result["complete"] or not result["llm_calls"]: break
    info=result["rounds"][-1];checks=rep["checks"]
    checks["complete"]=result["complete"];checks["warm_reuse"]=result["warm_reuse"]
    rep["file_summaries"]=result.get("file_summaries",{})
    rep["aggregation"]=agg=info.get("aggregation",{})
    rep["tree"]=db_records(db,sid)
    for p in paths:
        row=info.get("files",{}).get(p,{})
        n=len(physical_lines(source[p]))
        checks["coverage:"+p]=row.get("source_lines_total")==row.get("source_lines_semantic")==n and row.get("tree_audit",{}).get("evidence_complete") is True
    if len(paths)>1:
        project=agg.get("project") or {};scope=project.get("scope",{})
        checks["project"]=bool(agg.get("project_completed") and scope.get("paths")==sorted(paths)
             and scope.get("learned_files")==scope.get("snapshot_files")==len(paths)
             and set(x["path"] for x in tree.source_refs(project["node_id"]))==set(paths))
    if result["complete"]:
        for q in QUESTIONS[name]:
            b=llm.calls_used
            nav=knowledge_navigation(tree.store.repo,q,snapshot_id=sid,version_db=db,candidate_paths=paths,semantic_llm=llm,semantic_max_calls=16)
            rep["questions"].append({"question":q,"new_calls":llm.calls_used-b,"reported_calls":nav["semantic_construction"]["llm_calls"],
                "hints":len(nav["semantic_hints"]),"aggregate_hints":len(nav["aggregate_hints"]),"diagnostics":nav["diagnostics"],"windows":nav["windows"]})
    checks["two_warm_questions"]=len(rep["questions"])==2 and all(q["new_calls"]==q["reported_calls"]==0 and q["hints"]>0 and not q["diagnostics"] and (len(paths)==1 or q["aggregate_hints"]>0) for q in rep["questions"])
    if name=="sql":
        events=[json.loads(x) for x in (out/"calls.jsonl").read_text().splitlines()]
        good={x["call"] for x in events if x.get("case")==name and x["event"]=="result" and x["response"].get("_done_reason")!="length" and x["response"].get("content")}
        parts=set();line=physical_lines(source[paths[0]])[0]
        for x in events:
            if x.get("case")!=name or x["event"]!="start" or x["call"] not in good: continue
            head,_,body=x["messages"][-1]["content"].partition("\n")
            m=re.search(r"line 1 columns (\d+)-(\d+)/(\d+)",head)
            if m:
                a,b,n=map(int,m.groups())
                if n==len(line) and line[a-1:b]==body:parts.add((a,b))
        cursor=1
        for a,b in sorted(parts):
            if a<=cursor<=b:cursor=b+1
        checks["exact_column_coverage"]=len(parts)>1 and cursor==len(line)+1
        rep["fragments"]=sorted(parts)
    rep["structural_pass"]=all(checks.values())
    rep["seconds"]=round(time.monotonic()-t,3);rep["calls"]=llm.calls_used-before
    atomic_json(out/(name+".json"),rep)
    print("RESULT",name,rep["structural_pass"],rep["calls"],rep["seconds"],flush=True)
    return rep,tree

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out",required=True,type=Path);p.add_argument("--worker-source",required=True,type=Path)
    p.add_argument("--batch",type=int,choices=[64,128,256,512],default=64)
    p.add_argument("--low-memory",action="store_true",help="Enable mmap and disable draft acceleration; same digest")
    p.add_argument("--rounds",type=int,choices=range(1,6),default=5)
    p.add_argument("--cases",nargs="+",choices=["multi","sql","worker","reasoning"],default=["multi","sql","worker"])
    p.add_argument("--agent-commit",default=None);a=p.parse_args()
    if "reasoning" in a.cases and a.cases!=["reasoning"]:
        p.error("T10 reasoning must run separately from T07 cases")
    out=a.out.resolve();out.mkdir(parents=True,exist_ok=True)
    if (out/"summary.json").exists():p.error("Use a new output dir")
    llm=TraceModel(out,a.batch,a.low_memory)
    commit=a.agent_commit or subprocess.check_output(["git","rev-parse","HEAD"],cwd=ROOT,text=True).strip()
    summary={"status":"running","agent_commit":commit,"platform":platform.platform(),"model":MODEL,"digest_expected":DIGEST,"ctx":2048,
             "batch":a.batch,"low_memory":a.low_memory,"per_round_calls":16,"rounds_max":a.rounds,"requested":a.cases,"cases":{},"semantic_grade":None}
    start=time.monotonic()
    def save():
        summary.update(calls=llm.calls_used,seconds=round(time.monotonic()-start,3));atomic_json(out/"summary.json",summary)
    save()
    try:
        identity=model_identity(llm);summary["model_identity"]=identity;save()
        if identity!=MODEL+"@"+DIGEST:raise RuntimeError("Wrong installed model digest: "+str(identity))
        for api in ("tags","version"):
            with request.urlopen(llm.host+"/api/"+api,timeout=10) as f:atomic_json(out/("ollama-"+api+".json"),json.load(f))
        raw=a.worker_source.read_bytes()
        if sha(raw)!=WORKER_HASH:raise RuntimeError("Pinned Microsoft source hash mismatch")
        if "reasoning" in a.cases:
            from scripts.t07.reasoning import run_reasoning
            report=run_reasoning(out,llm,raw,a.rounds)
            summary["cases"]["reasoning"]=report["structural_pass"];save()
        if "multi" in a.cases:
            root=out/"fixtures"/"multi";db=out/"multi.sqlite";paths=sorted(MULTI_SOURCE);write_sources(root,MULTI_SOURCE)
            A,tree=learn_case(out,"A",root,db,paths,llm,a.rounds)
            summary["cases"]["A"]=A["structural_pass"];save()
            if A["structural_pass"]:
                old=db_records(db,A["snapshot_id"])
                write_sources(root,{"aggregation/combine.py":MULTI_SOURCE["aggregation/combine.py"].replace("sum(results)","max(results)")})
                B,tree=learn_case(out,"B",root,db,paths,llm,a.rounds)
                B["checks"]["different_snapshot"]=B["snapshot_id"]!=A["snapshot_id"]
                B["checks"]["history_A_unchanged"]=db_records(db,A["snapshot_id"])==old and all(tree.store.read_raw(A["snapshot_id"],p).decode()==A["source"][p] for p in paths)
                B["checks"]["only_combine_changed"]=[p for p in paths if B["source_hashes"][p]!=A["source_hashes"][p]]==["aggregation/combine.py"]
                B["checks"]["cached_inputs_reused"]=sum(r["rounds"][-1].get("cache_hits",0) for r in B["rounds"])>0
                B["structural_pass"]=all(B["checks"].values());atomic_json(out/"B.json",B)
                summary["cases"]["B"]=B["structural_pass"]
            else:summary["cases"]["B"]=False
            save()
        if "sql" in a.cases:
            root=out/"fixtures"/"sql"
            query="SELECT SUM(amount) FROM orders WHERE status IN ("+", ".join(f"'status_{i:03d}'" for i in range(240))+") AND active = 1;\n"
            write_sources(root,{"long.sql":query});row,_=learn_case(out,"sql",root,out/"sql.sqlite",["long.sql"],llm,a.rounds)
            summary["cases"]["sql"]=row["structural_pass"];save()
        if "worker" in a.cases:
            root=out/"fixtures"/"microsoft";write_sources(root,{WORKER:raw.decode()})
            row,_=learn_case(out,"worker",root,out/"worker.sqlite",[WORKER],llm,a.rounds)
            summary["cases"]["worker"]=row["structural_pass"];save()
        expected=({"A","B"} if "multi" in a.cases else set())|({x for x in a.cases if x!="multi"})
        summary["structural_pass"]=set(summary["cases"])==expected and all(summary["cases"].values())
        summary["status"]="awaiting_semantic_review" if summary["structural_pass"] else "incomplete_or_failed"
        return 0 if summary["structural_pass"] else 2
    except BaseException as e:
        summary["status"]="error";summary["error"]=str(e);traceback.print_exc();return 3
    finally:save()

if __name__=="__main__":sys.exit(main())
