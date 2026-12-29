"""Warm T10 probe using a previous locally saved AWS final.zip.

No learning calls, no modification to the archived database. Runs on local
Ollama or on the isolated AWS Spot worker.
A new result directory holds copied databases and real-model call traces.
"""
from __future__ import annotations
import argparse
from contextlib import closing
import hashlib
import json
import re
from pathlib import Path
import sqlite3
import subprocess
import sys
from zipfile import ZipFile

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from codebase import Repo
from knowledge_semantics import model_identity
from local_workflow import atomic_json
from repository_knowledge_tree import RepositoryKnowledgeTree
from scripts.t07.accept import (MODEL,DIGEST,WORKER,WORKER_HASH,MULTI_SOURCE,
                                TraceModel,write_sources,sha)
from scripts.t07.reasoning import CASES,run_pair

def prepare_archive(archive):
    """Read only named artifacts, validate provenance and pinned fixture bytes."""
    manifest=json.loads(archive.read("checkpoint_manifest.json"))
    summary=json.loads(archive.read("acceptance/summary.json"))
    provenance=json.loads(archive.read("input-provenance.json"))
    if (manifest.get("final") is not True or manifest.get("copy_errors")!=[]
        or summary.get("model_identity")!=MODEL+"@"+DIGEST
        or provenance.get("commit")!=summary.get("agent_commit")
        or provenance.get("worker_sha256")!=WORKER_HASH):
        raise ValueError("Archive is not a valid final snapshot of the expected model/fixtures")
    reports={k:json.loads(archive.read("acceptance/"+k+".json")) for k in ("A","B","worker")}
    b=dict(MULTI_SOURCE);b["aggregation/combine.py"]=b["aggregation/combine.py"].replace("sum(results)","max(results)")
    if reports["A"]["source"]!=MULTI_SOURCE or reports["B"]["source"]!=b:
        raise ValueError("Multi fixture mismatch")
    if set(reports["worker"]["source"])!={WORKER} or sha(reports["worker"]["source"][WORKER].encode())!=WORKER_HASH:
        raise ValueError("Worker fixture mismatch")
    for row in reports.values():
        if row.get("structural_pass") is not True or row["source_hashes"]!={p:sha(v.encode()) for p,v in row["source"].items()}:
            raise ValueError("Incomplete or mismatched learned fixture")
    return summary,reports

def restore_case(archive,out,version,report):
    root=(out/"fixtures"/version).resolve()
    root.mkdir(parents=True,exist_ok=False)
    write_sources(root,report["source"])
    db=out/(version+".sqlite")
    entry="acceptance/"+("worker.sqlite" if version=="worker" else "multi.sqlite")
    # Read only the expected named SQLite payload; never extract arbitrary paths.
    if archive.getinfo(entry).file_size>50_000_000:
        raise ValueError("Unexpectedly large SQLite fixture")
    db.write_bytes(archive.read(entry))
    with closing(sqlite3.connect(db)) as con, con:
        if con.execute("PRAGMA quick_check").fetchone()!=("ok",):
            raise ValueError("Invalid SQLite archive")
        if con.execute("UPDATE repository_meta SET value=? WHERE key='root'",(str(root),)).rowcount!=1:
            raise ValueError("Missing repository root metadata")
    tree=RepositoryKnowledgeTree(Repo(root),db)
    sid=report["snapshot_id"]
    for path,source in report["source"].items():
        if tree.store.read_raw(sid,path)!=source.encode():
            raise ValueError("Snapshot source mismatch")
    return tree,sid

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive",type=Path)
    parser.add_argument("--out",type=Path,required=True)
    parser.add_argument("--cases",nargs="+",choices=[r[0] for r in CASES],default=["A1","A2","B1","W1","W2"])
    parser.add_argument("--batch",type=int,choices=[64,128],default=128)
    parser.add_argument("--agent-commit",help="Exact commit supplied by the AWS git archive")
    args=parser.parse_args()
    if len(set(args.cases))!=len(args.cases):
        parser.error("Duplicate case IDs")
    out=args.out.resolve()
    llm=TraceModel(out,args.batch,True)
    identity=model_identity(llm)
    if identity!=MODEL+"@"+DIGEST:
        raise RuntimeError("Wrong or unavailable local Ollama model digest: "+str(identity))
    with ZipFile(args.archive) as z:
        if z.testzip() is not None:raise ValueError("Archive CRC check failed")
        prior,reports=prepare_archive(z)
        commit=args.agent_commit or subprocess.check_output(["git","rev-parse","HEAD"],cwd=ROOT,text=True).strip()
        if not re.fullmatch(r"[0-9a-f]{40}",commit):
            raise ValueError("Invalid agent commit")
        out.mkdir(parents=True,exist_ok=False)
        result={"status":"running","mode":"warm_replay","agent_commit":commit,
                "archive_sha256":hashlib.sha256(args.archive.read_bytes()).hexdigest(),
                "archive_commit":prior["agent_commit"],"model_identity":identity,
                "ctx":2048,"requested":args.cases,"questions":[],"semantic_grade":None}
        atomic_json(out/"reasoning.json",result)
        restored={}
        for label,version,q,gold,lines in CASES:
            if label not in args.cases:continue
            if version not in restored:restored[version]=restore_case(z,out,version,reports[version])
            tree,sid=restored[version]
            row=run_pair(out,llm,tree,sid,label,q,gold,lines,raw_first=label in ("A1","B1","W2"))
            result["questions"].append(row)
            atomic_json(out/"reasoning.json",result)
        rows=result["questions"]
        full=args.cases==[r[0] for r in CASES]
        checks={"archive_validated":True,"all_requested_questions":len(rows)==len(args.cases),
                "all_question_checks":all(r["structural_pass"] for r in rows),
                "zero_navigation_calls":all(r["navigation_calls"]==0 for r in rows)}
        if full:
            checks["cross_file_aggregate_used"]=any(r["arms"]["t3"]["aggregate_hint_nodes_used"]
                                                     for r in rows if r["id"] in ("A1","A2","B1"))
        result["checks"]=checks
        result["structural_pass"]=all(checks.values())
        result["calls"]=llm.calls_used
        result["status"]="awaiting_semantic_review" if result["structural_pass"] else "incomplete_or_failed"
        atomic_json(out/"reasoning.json",result)
        # A selected subset can be useful locally, but is never a full T10
        # acceptance archive. Only the complete five-case replay is eligible.
        if full:
            atomic_json(out/"summary.json",{"status":result["status"],"requested":["reasoning"],
                "cases":{"reasoning":result["structural_pass"]},"structural_pass":result["structural_pass"],
                "mode":"warm_replay","agent_commit":commit,"archive_sha256":result["archive_sha256"],
                "archive_commit":result["archive_commit"],"model_identity":identity,
                "ctx":2048,"batch":args.batch,"calls":llm.calls_used,"semantic_grade":None})
        print("Warm replay:",result["status"],"calls",llm.calls_used,"out",out,flush=True)
        return 0 if result["structural_pass"] else 2

if __name__=="__main__":
    sys.exit(main())
