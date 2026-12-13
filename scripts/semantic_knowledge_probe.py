"""Small real-Ollama T3 acceptance probe, independent of the 20-case benchmark.

Creates a disposable fixture under benchmark/results, asks two distinct
questions on version A, then changes one function and asks a question on B.
The expected facts are stored for human review and never sent to the model.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

from agent_core import Ollama, DEFAULT_OLLAMA_MODEL
from codebase import Repo
from code_intelligence import build_intelligence
from context_inference import source_units, synthesize
from historical_feedback import HistoricalFeedback
from knowledge_investigation import knowledge_navigation
from local_workflow import LocalCallBudget, atomic_json
from source_versions import SourceVersionStore
from version_citation_guard import audit_version_refs


SOURCE="""from concurrent.futures import ThreadPoolExecutor


def physicist(request):
    return len(request) + 3


def chemist(request):
    return len(request) * 2


def combine(results):
    return sum(results)


def run_specialists(request):
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(physicist, request),
                 pool.submit(chemist, request)]
        results = [task.result() for task in tasks]
    return combine(results)
"""

QUESTIONS=[
    ("A1", "How are both specialists dispatched and their results collected?",
     ["ThreadPoolExecutor with two workers", "both receive the same request",
      "submit both tasks before collecting task.result()", "return combine(results)"]),
    ("A2", "How does combine aggregate the specialist results?",
     ["combine calls sum(results)", "run_specialists passes both collected results"]),
    ("B1", "How does combine aggregate the specialist results in the current code?",
     ["combine calls max(results), not sum(results)",
      "run_specialists still passes both collected results"]),
]


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--host",default="http://127.0.0.1:11434")
    p.add_argument("--model",default=DEFAULT_OLLAMA_MODEL)
    p.add_argument("--num-ctx",type=int,default=2048)
    p.add_argument("--timeout",type=int,default=240)
    args=p.parse_args(argv)
    folder=ROOT/"benchmark"/"results"/("semantic_knowledge_probe_"+datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
    project=folder/"fixture"
    project.mkdir(parents=True)
    source=project/"workflow.py"
    source.write_text(SOURCE,encoding="utf-8")
    db=folder/"knowledge.sqlite"
    ollama=Ollama(args.host,args.model,args.timeout,args.num_ctx)
    report={"probe":"whole-file-T3-A1-A2-B1","model":args.model,"num_ctx":args.num_ctx,
            "notes":"Human review required. Gold facts are not given to the model. Not a full E2E repository benchmark.",
            "cases":[]}
    old_sid=None
    print("Probe directory:",folder,flush=True)
    for label,question,expected in QUESTIONS:
        if label=="B1":
            source.write_text(SOURCE.replace("return sum(results)","return max(results)"),encoding="utf-8")
        repo=Repo(project)
        build_intelligence(repo,folder/"index",verbose=False)
        store=SourceVersionStore(repo,db)
        sid=store.capture()
        if old_sid is None:
            old_sid=sid
        llm=LocalCallBudget(ollama,folder/label,max_calls=80)
        started=time.monotonic()
        print("Running",label,"snapshot",sid,flush=True)
        row={"id":label,"question":question,"snapshot_id":sid,
             "expected_facts_for_human_review":expected,"correctness_0_to_4":None}
        try:
            nav=knowledge_navigation(repo,question,snapshot_id=sid,version_db=db,
                      candidate_paths=["workflow.py"],semantic_llm=llm,semantic_max_calls=16)
            units,errors=source_units(repo,nav["windows"])
            result=synthesize(llm,question,
                "Answer the question using actual code. Explain dispatch, collection, and aggregation where relevant. Cite exact FILE:line locations.",
                units,semantic_hints=nav.get("semantic_hints",[]))
            guard=audit_version_refs(repo,sid,result["visible_refs"],version_db=db)
            row.update(semantic_construction=nav["semantic_construction"],
                       semantic_hint_batches=result["semantic_hint_batches"],
                       semantic_hint_nodes_used=result["semantic_hint_nodes_used"],
                       source_lines_analyzed=result["source_lines_analyzed"],
                       answer=result["answer"],source_citations=result["source_citations"],
                       version_guard=guard,partial=bool(result["partial"] or errors or nav["diagnostics"]
                                        or guard["rejected_source_refs"]),
                       diagnostics=nav["diagnostics"],source_read_errors=errors)
            if label=="B1":
                history=HistoricalFeedback(repo,db)
                row["comparison"]=history.compare_latest(sid)
                row["feedback"]=history.feedback(sid)
        except (RuntimeError,ValueError,OSError) as exc:
            row.update(error=str(exc),partial=True)
        row.update(workflow_usage=llm.usage(),elapsed_seconds=round(time.monotonic()-started,3))
        report["cases"].append(row)
        atomic_json(folder/"probe.json",report)
        print(json.dumps(row,ensure_ascii=False,indent=2),flush=True)
    a1,a2,b1=report["cases"]
    def sem(row):
        return row.get("semantic_construction") or {}
    checks={
        "A1_complete_file":sem(a1).get("complete_files")==1,
        "A2_reuses_same_snapshot":a1["snapshot_id"]==a2["snapshot_id"],
        "A2_no_new_knowledge_calls":sem(a2).get("llm_calls")==0 and sem(a2).get("complete_files")==1,
        "A2_uses_knowledge_in_reasoning":a2.get("semantic_hint_batches",0)>0,
        "B1_new_snapshot":b1["snapshot_id"]!=old_sid,
        "B1_reuses_unchanged_inputs":sem(b1).get("cache_hits",0)>0,
        "B1_complete_file":sem(b1).get("complete_files")==1,
        "B1_detects_old_knowledge_change":(b1.get("comparison") or {}).get("created",0)>0,
        "all_raw_verification_complete":all(not r.get("partial",True) and r.get("source_lines_analyzed",0)>0
                                             for r in report["cases"])
    }
    report["structural_checks"]=checks
    report["structural_pass"]=all(checks.values())
    atomic_json(folder/"probe.json",report)
    print("\nStructural checks (not semantic answer grade):")
    print(json.dumps(checks,indent=2))
    print("Review actual answers against expected facts:",folder/"probe.json")
    return 0 if report["structural_pass"] else 2


if __name__=="__main__":
    raise SystemExit(main())
