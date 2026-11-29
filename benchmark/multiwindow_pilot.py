"""Offline, gold-isolated evidence ablation: one vs two same-file windows.

This is an indexed FTS window pilot, NOT a replay of P1.5 Dense embeddings.
It measures actually retained file:line evidence, not how many candidate spans
could theoretically be retrieved. No Ollama/model or answer quality claims.
"""
from __future__ import annotations

import argparse
from datetime import datetime,timezone
import json
from pathlib import Path
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

from codebase import Repo
from code_intelligence import build_intelligence,search_intelligence
from evidence_acquisition import acquire_evidence
from benchmark.document_translation_baseline import (
    DEFAULT_CASES,_read_cases,_locked_checkout,_gold_spans,
    _valid_source_coordinate,_hits,_safe_ratio,_git)


def measure(project: Path, out: Path, *, cases: Path = DEFAULT_CASES,
            max_chars: int = 3000, limit: int = 6):
    data=_read_cases(cases)
    commit=_locked_checkout(project,data)
    if type(max_chars) is not int or max_chars < 1000 or type(limit) is not int or not 1<=limit<=12:
        raise ValueError("Invalid evidence budget or limit")
    repo=Repo(project)
    targets=_gold_spans(repo,data["cases"])
    out.mkdir(parents=True,exist_ok=True)
    indexed=build_intelligence(repo,out,verbose=False)
    experiments=[]
    for case in data["cases"]:
        q=case["question"]
        # All windows come from current indexed FTS lines, never gold spans.
        hits=search_intelligence(repo,q,limit=24)
        windows=[{"path":x["path"],"start_line":max(1,x["line"]-6),
                  "end_line":x["line"]+6} for x in hits]
        options={}
        for per_file in (1,2):
            started=time.perf_counter()
            extracts=acquire_evidence(repo,windows,q,max_chars=max_chars,
                                      limit=limit,max_windows_per_file=per_file)
            elapsed_ms=(time.perf_counter()-started)*1000
            refs={r for x in extracts for r in x.get("source_refs",[])}
            coordinates=set()
            for ref in refs:
                try:
                    path,line=ref.rsplit(":",1)
                    line=int(line)
                except (ValueError,AttributeError):
                    continue
                if _valid_source_coordinate(repo,path,line):
                    coordinates.add((path,line))
            options[str(per_file)]={
                "gold_span_hits":_hits(coordinates,targets[case["id"]]),
                "valid_source_refs":len(coordinates),
                "reported_source_refs":len(refs),
                "kept_excerpts":len(extracts),
                "serialized_chars":len(json.dumps(extracts,ensure_ascii=False)),
                "elapsed_ms":round(elapsed_ms,3),
                "retained_ref_coordinates":sorted(
                    [{"path":p,"line":ln} for p,ln in coordinates],
                    key=lambda x:(x["path"],x["line"])),
            }
        experiments.append({"case_id":case["id"],"question":q,
                            "candidate_windows":len(windows),
                            "gold_spans":len(targets[case["id"]]),"modes":options})
    total_gold=sum(x["gold_spans"] for x in experiments)
    totals={}
    for per_file in (1,2):
        key=str(per_file)
        found=sum(x["modes"][key]["gold_span_hits"] for x in experiments)
        valid=sum(x["modes"][key]["valid_source_refs"] for x in experiments)
        exposed=sum(x["modes"][key]["reported_source_refs"] for x in experiments)
        totals[key]={"gold_span_hits":found,"gold_span_total":total_gold,
                     "actual_evidence_recall":_safe_ratio(found,total_gold),
                     "source_ref_validity":_safe_ratio(valid,exposed),
                     "reported_source_refs":exposed}
    report={"schema_version":1,"kind":"FTS-evidence-multiwindow-pilot-not-Dense-P1.5",
            "timestamp_utc":datetime.now(timezone.utc).isoformat(),
            "repo":data["repository"],"source_commit":commit,
            "agent_commit":_git(ROOT,"rev-parse","HEAD"),
            "llm_calls":0,"model":None,
            "settings":{"max_chars":max_chars,"max_excerpts":limit},
            "aggregates":totals,"cases":experiments}
    destination=out/("multiwindow_pilot_"+commit[:12]+".json")
    destination.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",
                           encoding="utf-8")
    print(json.dumps({"report":str(destination),"source_commit":commit,
                      "aggregates":totals},indent=2))
    return report


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--project",required=True,type=Path)
    p.add_argument("--out",required=True,type=Path)
    p.add_argument("--cases",type=Path,default=DEFAULT_CASES)
    p.add_argument("--max-chars",type=int,default=3000)
    args=p.parse_args(argv)
    measure(args.project.resolve(),args.out.resolve(),
            cases=args.cases.resolve(),max_chars=args.max_chars)
    return 0


if __name__=="__main__":
    raise SystemExit(main())
