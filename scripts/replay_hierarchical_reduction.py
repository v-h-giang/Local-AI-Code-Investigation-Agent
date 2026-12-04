#!/usr/bin/env python3
"""Replay only the reduction stage of a saved investigation.

Original machine JSON, source checkout and benchmark scores remain unchanged.
This diagnostic uses the recorded model/context and the remaining call budget.
It is not a replacement for a fresh end-to-end benchmark.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

from agent_core import Ollama
from context_inference import reduce_findings, REF
from local_workflow import LocalCallBudget, atomic_json


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id",required=True)
    parser.add_argument("--case-id",default="repo_context_bench_agent_framework_practical_0001")
    args=parser.parse_args()
    if not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}",x)
               for x in (args.run_id,args.case_id)):
        parser.error("Invalid run or case ID")
    run=ROOT/"benchmark"/"results"/args.run_id
    case=run/args.case_id
    config=load_json(run/"run_config.json")
    records=list((case/"middle-files"/"investigations").glob("*.json"))
    if len(records)!=1:
        parser.error("Expected exactly one original machine-readable investigation JSON")
    machine=load_json(records[0])
    inv=machine.get("investigation") or {}
    ctx=inv.get("context_inference") or {}
    findings=ctx.get("batch_findings") or []
    question=inv.get("question") or machine.get("question")
    if not isinstance(question,str) or not question.strip() or not findings:
        parser.error("Original report does not contain a question and saved batch findings")
    if ctx.get("omitted_refs") or ctx.get("source_read_failures"):
        parser.error("Original source analysis was incomplete; reduction-only replay is not sufficient")
    if not all(isinstance(row,dict) and isinstance(row.get("text"),str)
               and row["text"].strip() for row in findings):
        parser.error("Original findings contain empty or invalid data")
    audit=case/"middle-files"/"workflow"/"call_audit.jsonl"
    if not audit.is_file():
        parser.error("Original call audit is missing; cannot establish remaining budget")
    used=sum(bool(line.strip()) for line in audit.read_text(encoding="utf-8").splitlines())
    remaining=int(config["max_llm_calls"])-used
    if remaining<1:
        parser.error("Original run exhausted its configured call budget")
    stamp=datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    out=run/"reduction_replay"/args.case_id/stamp
    out.mkdir(parents=True,exist_ok=False)
    print(f"Replaying {len(findings)} saved findings; original calls={used}; remaining budget={remaining}",flush=True)
    llm=LocalCallBudget(Ollama(config["host"],config["model"],
                               timeout=int(config["llm_timeout"]),
                               num_ctx=int(config["num_ctx"])),
                        out,max_calls=remaining)
    result=reduce_findings(llm,question,findings)
    visible=set(inv.get("model_visible_refs") or ctx.get("visible_refs") or [])
    refs=list(dict.fromkeys(REF.findall(result["answer"])))
    result["validated_against_original_visible_refs"]=[r for r in refs if r in visible]
    result["unsupported_refs"]=[r for r in refs if r not in visible]
    result["original_run_id"]=args.run_id
    result["original_case_id"]=args.case_id
    result["original_machine_json"]=str(records[0])
    result["original_run_config"]=config
    result["original_calls"]=used
    result["replay_usage"]=llm.usage()
    result["diagnostic_only"]=True
    result["note"]="Structural batch coverage is not semantic answer correctness. No original benchmark score was changed."
    path=out/"reduction_result.json"
    atomic_json(path,result)
    summary={k:result[k] for k in ("reduction_complete","reduction_input_batches",
             "represented_batch_ids","reduction_calls","reduction_rounds",
             "reduction_reasons","overflow_retries","budget_exhausted","unsupported_refs")}
    summary["replay_usage"]=result["replay_usage"]
    summary["output_file"]=str(path)
    print(json.dumps(summary,indent=2,ensure_ascii=True),flush=True)
    return 0 if result["reduction_complete"] else 2


if __name__=="__main__":
    raise SystemExit(main())
