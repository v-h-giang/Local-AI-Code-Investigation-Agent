"""Run actual local Ollama summaries, A/B refresh, investigation and citation QA.

The target is the user's real Local-Document-Translation-Agent repository;
the runner refuses an unexpected Git revision and does not modify source.
Measure model tokens/durations from Ollama, and sampled /proc RSS on Debian.
Never report model-judged citations as independently verified facts.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

from agent_core import DEFAULT_OLLAMA_MODEL, validate_reasoning_model
from codebase import Repo
from code_intelligence import build_intelligence, investigate
from hierarchical_knowledge import build_snapshot_tree
from historical_feedback import HistoricalFeedback
from incremental_knowledge_refresh import refresh_changed_knowledge
from investigation_report import write_investigation
from model_context_budget import ModelContextBudget
from ollama_observability import MeasuredOllama, MemorySampler
from semantic_citation_review import review_claims
from source_versions import SourceVersionStore
from system_memory import RamMonitor, print_ram_status
from benchmark.document_translation_baseline import DEFAULT_CASES, _read_cases, _gold_spans

PINNED_B="fd69c593f0e3c626917e85119379c9cb9ec53b68"
DEFAULT_SEMANTIC_CASES=ROOT/"benchmark"/"datasets"/"document_translation_semantic_claims.json"


def _head(path: Path) -> str:
    result=subprocess.run(["git","-C",str(path),"rev-parse","HEAD"],
                          capture_output=True,text=True,timeout=30,check=False)
    if result.returncode:
        raise ValueError("Expected a Git source checkout: "+result.stderr[-150:])
    return result.stdout.strip()


def _phase(model, action):
    started=time.perf_counter()
    before=len(model.calls)
    output=action()
    calls=model.calls[before:]
    return {"elapsed_seconds":round(time.perf_counter()-started,3),
            "model_calls":len(calls),
            "prompt_eval_tokens":sum(c.get("prompt_eval_count") or 0 for c in calls),
            "generated_tokens":sum(c.get("eval_count") or 0 for c in calls),
            "result":output}


def _gold_hits(result, spans):
    coords=set()
    for ref in result.get("source_citations",[]):
        try:
            path,number=ref.rsplit(":",1)
            line=int(number)
        except (ValueError,AttributeError):
            continue
        coords.add((path,line))
    return sum(any(p==path and lo<=line<=hi for p,line in coords)
               for path,lo,hi in spans)


def _answer_source_refs(answer, observed_refs):
    """Collect observed source lines explicitly cited in the final answer.

    An answer citation with a line range includes every observed line inside
    that range. Reject malformed or oversized ranges; never infer citations
    for lines absent from the tool observations.
    """
    observed=set(observed_refs)
    cited=set()
    pattern=r'(?<![\w/])([A-Za-z0-9_./-]+\.[A-Za-z0-9]+):([0-9]+)(?:-([0-9]+))?(?![0-9-])'
    for match in re.finditer(pattern,answer or ''):
        path=match.group(1)
        lo=int(match.group(2))
        hi=int(match.group(3)) if match.group(3) else lo
        if not 1 <= lo <= hi or hi-lo >= 100:
            continue
        for line in range(lo,hi+1):
            ref=f'{path}:{line}'
            if ref in observed:
                cited.add(ref)
    return sorted(cited)


def _declaration_claims(repo, spans, *, limit=2):
    """Small manually interpretable semantic judge controls on real source."""
    rows=[]
    for path,line,_ in spans[:limit]:
        lines=repo._read(repo._safe(path)).splitlines()
        if not 1<=line<=len(lines):
            continue
        source_line=lines[line-1].strip()
        match=re.match(r"(?:async\s+)?def\s+([A-Za-z_]\w*)",source_line)
        if not match:
            continue
        name=match.group(1)
        cite=path+":"+str(line)
        rows.append({"gold_label":"supported",
                     "statement":"The referenced line declares a function named "+name+".",
                     "refs":[cite]})
        rows.append({"gold_label":"contradicted",
                     "statement":"The referenced line declares a function named __missing_function_for_test__.",
                     "refs":[cite]})
    return rows


def run_benchmark(project: Path, history_db: Path, output: Path,
                  *, model_name=DEFAULT_OLLAMA_MODEL, host="http://127.0.0.1:11434",
                  num_ctx=2048,max_calls=36, summary_calls=6,refresh_calls=4,
                  questions_limit=2, max_steps=2, summary_path="excel_optimized.py",
                  expected_commit=PINNED_B, revision=None,
                  ollama=None, cases_path: Path = DEFAULT_CASES,
                  semantic_cases_path: Path = DEFAULT_SEMANTIC_CASES,
                  semantic_cases_limit: int = 8) -> dict:
    model_name = validate_reasoning_model(model_name)
    if not 1<=questions_limit<=8 or not 1<=max_steps<=5 or not 0<=semantic_cases_limit<=16:
        raise ValueError("Invalid question/tool limits")
    if not 1<=summary_calls<=20 or not 0<=refresh_calls<=20:
        raise ValueError("Invalid summary call limit")
    project=project.expanduser().resolve(strict=True)
    output=output.expanduser().resolve()
    if output==project or project in output.parents:
        raise ValueError("Benchmark output must be outside the investigated source")
    if history_db.expanduser().resolve()==project or project in history_db.expanduser().resolve().parents:
        raise ValueError("History DB must be outside the investigated source")
    output.mkdir(parents=True,exist_ok=True)
    head=_head(project)
    original_status=subprocess.run(
        ["git","-C",str(project),"status","--porcelain","--untracked-files=normal"],
        capture_output=True,text=True,timeout=30,check=True).stdout
    if original_status.strip():
        raise ValueError("Benchmark requires a clean source checkout")
    if expected_commit and head!=expected_commit:
        raise ValueError("Wrong codebase commit: expected "+expected_commit+
                         " but found "+head)
    model=ollama or MeasuredOllama(host=host,model=model_name,num_ctx=num_ctx,
                                   max_calls=max_calls,timeout=300)
    budget=ModelContextBudget(num_ctx=num_ctx,num_predict=200,safety_tokens=160)
    repo=Repo(project)
    store=SourceVersionStore(repo,history_db)
    current=store.capture()
    old=store.baseline_id()
    if summary_path not in {
            path for (path,) in _snapshot_file_rows(store,current)}:
        raise ValueError("Summary source is absent from current snapshot: "+summary_path)
    if revision is None:
        revision="e2e-"+datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}",revision):
        raise ValueError("Revision must be a short stable identifier")
    report={"kind":"actual-debian-ollama-e2e",
            "started_at_utc":datetime.now(timezone.utc).isoformat(),
            "status":"in_progress",
            "project":str(project),"source_commit":head,
            "source_snapshot":current,"baseline_snapshot":old,
            "model":getattr(model,"model",model_name),
            "num_ctx":num_ctx,"source_modified":False,
            "summary_path":summary_path,"revision":revision,
            "phases":{},"answer_correctness":None,
            "semantic_entailment_verified":False}
    report_path=output/("ollama_e2e_"+revision+".json")
    started=time.perf_counter()
    monitor=MemorySampler()
    print_ram_status(model=model_name, host=host)
    try:
        with monitor, RamMonitor(model=model_name):
            if ollama is None:
                report["phases"]["preflight"]=_phase(model,lambda: model.probe())
            # Historical summary A is generated from immutable A, not B.
            summary_snapshot=old if old is not None else current
            report["phases"]["historical_summary"]=_phase(model,lambda:
                build_snapshot_tree(
                    repo,summary_snapshot,version_db=store.db_path,
                    revision=revision+"-A",paths=[summary_path],
                    max_lines=12,summary_chars=1800,llm=model,
                    context_budget=budget,max_llm_calls=summary_calls))
            if old is not None and old!=current:
                report["phases"]["incremental_refresh"]=_phase(model,lambda:
                    refresh_changed_knowledge(
                        repo,old,current,version_db=store.db_path,
                        revision=revision+"-B",max_lines=20,summary_chars=1800,
                        llm=model,context_budget=budget,
                        max_llm_calls=refresh_calls))
            else:
                report["phases"]["incremental_refresh"]={
                    "status":"skipped_no_distinct_history",
                    "note":"Capture source version A first for A/B refresh."}
            # Explicit, bounded, real Code Intelligence index on current B.
            repo.intelligence_db=output/"middle-files"/"code_intelligence.sqlite"
            report["phases"]["index"]=_phase(model,lambda:
                build_intelligence(repo,output,verbose=False))
            dataset=_read_cases(cases_path)
            cases=dataset["cases"][:questions_limit]
            gold=_gold_spans(repo,cases)
            report["phases"]["investigations"]=[]
            for i,case in enumerate(cases):
                question=case["question"]
                one=_phase(model,lambda:
                    investigate(repo,question,model,budget=1400,max_steps=max_steps,
                                review_rounds=0))
                raw=one.pop("result")
                # Retain source citations and ground truth retrieval counts.
                final_refs=_answer_source_refs(
                    raw.get("answer"),raw.get("source_citations",[]))
                one.update(case_id=case["id"],question=question,
                           answer=raw.get("answer"),
                           answer_status=raw.get("answer_status"),
                           answer_completion_status=raw.get("answer_completion_status"),
                           implementation_read_planned=raw.get("implementation_read_planned",False),
                           implementation_read_observed=any(
                               row.get("tool")=="read_source"
                               for row in raw.get("steps",[])),
                           source_citations=raw.get("source_citations",[]),
                           gold_spans=len(gold[case["id"]]),
                           cited_gold_spans=_gold_hits(raw,gold[case["id"]]),
                           answer_source_citations=final_refs,
                           answer_cited_gold_spans=_gold_hits(
                               {"source_citations":final_refs},gold[case["id"]]))
                one["citation_review"]=_phase(model,lambda:
                    review_claims(repo,current,answer=raw.get("answer") or "",
                                  llm=model,version_db=store.db_path,
                                  num_ctx=num_ctx,max_claims=4))
                raw["semantic_citation_review"]=one["citation_review"]["result"]
                if old and old!=current:
                    raw["investigation_feedback"]=HistoricalFeedback(
                        repo,store.db_path).feedback(current)
                artifact=write_investigation(repo,output,raw,question=question,
                                             diagram=False,update_drawio=False)
                one["investigation_report"]=artifact.get("markdown")
                report["phases"]["investigations"].append(one)
            # On the pinned real checkout use source-reviewed behavior
            # controls, not mere function-name checks. On synthetic test
            # fixtures retain declaration-based smoke controls.
            if cases_path.resolve()==DEFAULT_CASES.resolve() and semantic_cases_limit:
                controls_data=json.loads(semantic_cases_path.read_text(encoding="utf-8"))
                if (controls_data.get("schema_version")!=1 or
                    controls_data.get("repository")!=dataset["repository"] or
                    controls_data.get("source_commit")!=head):
                    raise ValueError("Semantic controls must match the pinned real source")
                controls=[{"gold_label":item["expected"],
                           "statement":item["statement"],"refs":item["refs"]}
                          for item in controls_data["cases"][:semantic_cases_limit]]
            elif semantic_cases_limit:
                controls=_declaration_claims(repo,
                                             [span for case in cases
                                              for span in gold[case["id"]]],limit=2)
            else:
                controls=[]
            report["phases"]["semantic_controls"]=_phase(model,lambda:
                review_claims(
                    repo,current,
                    claims=[{"statement":c["statement"],"refs":c["refs"]}
                            for c in controls],
                    llm=model,version_db=store.db_path,
                    num_ctx=num_ctx,max_claims=8))
            predicted=report["phases"]["semantic_controls"]["result"]["results"]
            report["phases"]["semantic_controls"]["gold_controls"]=[
                {"gold":src["gold_label"],"predicted":out["status"]}
                for src,out in zip(controls,predicted)]
            report["phases"]["semantic_controls"]["agreement_rate"]=(
                sum(out["status"]=="model_review_"+src["gold_label"]
                    for src,out in zip(controls,predicted))/len(controls)
                if controls else None)
        report["status"]="completed"
    except Exception as exc:
        report["status"]="failed"
        report["error_type"]=type(exc).__name__
        report["error_message"]=str(exc)[:450]
        raise
    finally:
        report["total_wall_seconds"]=round(time.perf_counter()-started,3)
        try:
            current_status=subprocess.run(
                ["git","-C",str(project),"status","--porcelain",
                 "--untracked-files=normal"],capture_output=True,text=True,
                 timeout=30,check=True).stdout
            report["source_modified"]=_head(project)!=head or current_status!=original_status
        except (OSError,subprocess.SubprocessError,ValueError):
            report["source_modified"]=None
        report["usage"]=model.usage() if callable(getattr(model,"usage",None)) else None
        report["memory"]=monitor.report()
        report["finished_at_utc"]=datetime.now(timezone.utc).isoformat()
        report_path.write_text(json.dumps(report,ensure_ascii=False,indent=2,
                                          default=str)+"\n",encoding="utf-8")
        print(json.dumps({"report":str(report_path),
                          "status":report["status"],
                          "usage":{k:v for k,v in (report["usage"] or {}).items()
                                   if k!="calls_detail"},
                          "memory":report["memory"]},ensure_ascii=False,indent=2))
    return report


def _snapshot_file_rows(store, snapshot_id):
    from contextlib import closing
    import sqlite3
    with closing(sqlite3.connect(store.db_path)) as con:
        return con.execute("SELECT path FROM snapshot_files WHERE snapshot_id=?",
                           (snapshot_id,)).fetchall()


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--project",required=True,type=Path)
    p.add_argument("--history-db",required=True,type=Path)
    p.add_argument("--out",required=True,type=Path)
    p.add_argument("--model",default=DEFAULT_OLLAMA_MODEL)
    p.add_argument("--host",default="http://127.0.0.1:11434")
    p.add_argument("--num-ctx",type=int,default=2048)
    p.add_argument("--max-calls",type=int,default=36)
    p.add_argument("--summary-calls",type=int,default=6)
    p.add_argument("--refresh-calls",type=int,default=4)
    p.add_argument("--questions-limit",type=int,default=2)
    p.add_argument("--max-steps",type=int,default=2)
    p.add_argument("--summary-path",default="excel_optimized.py")
    p.add_argument("--expected-commit",default=PINNED_B)
    p.add_argument("--revision",default=None)
    p.add_argument("--cases",type=Path,default=DEFAULT_CASES)
    p.add_argument("--semantic-cases",type=Path,default=DEFAULT_SEMANTIC_CASES)
    p.add_argument("--semantic-cases-limit",type=int,default=8)
    args=p.parse_args(argv)
    run_benchmark(args.project,args.history_db,args.out,
                  model_name=args.model,host=args.host,num_ctx=args.num_ctx,
                  max_calls=args.max_calls,summary_calls=args.summary_calls,
                  refresh_calls=args.refresh_calls,
                  questions_limit=args.questions_limit,max_steps=args.max_steps,
                  summary_path=args.summary_path,
                  expected_commit=args.expected_commit,revision=args.revision,
                  cases_path=args.cases,
                  semantic_cases_path=args.semantic_cases,
                  semantic_cases_limit=args.semantic_cases_limit)
    return 0


if __name__=="__main__":
    raise SystemExit(main())
