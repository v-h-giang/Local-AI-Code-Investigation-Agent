"""Opt-in CLI for version-scoped repository knowledge and investigation feedback.

Requires only the existing codebase and source history; Ollama is optional.
Usage: python knowledge_cli.py --project PATH --history-db DB tree-build --snapshot-id 1
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from agent_core import DEFAULT_OLLAMA_MODEL
from system_memory import RamMonitor, print_ram_status
from codebase import Repo
from hierarchical_knowledge import build_snapshot_tree
from historical_feedback import HistoricalFeedback
from knowledge_investigation import knowledge_navigation, enrich_candidate_knowledge
from repository_knowledge_tree import RepositoryKnowledgeTree
from model_context_budget import ModelContextBudget
from source_versions import SourceVersionStore


def learn_files(tree, sid, paths, model, *, rounds=1, call_limit=16):
    """Precompute the same strict revisions used by normal investigations."""
    if not 1 <= rounds <= 5 or not 1 <= call_limit <= 16:
        raise ValueError("Expected 1..5 rounds and 1..16 calls per round")
    paths = list(dict.fromkeys(paths))
    if not paths:
        raise ValueError("Select at least one source file")
    report = {"snapshot_id":sid, "paths":paths, "rounds":[], "llm_calls":0,
              "complete":False, "warm_reuse":False}
    for _ in range(rounds):
        roots, info = enrich_candidate_knowledge(tree, sid, paths, model, call_limit)
        report["rounds"].append(info)
        report["llm_calls"] += info["llm_calls"]
        completed = (len(roots) == len(paths) and
                     (len(paths) == 1 or info["aggregation"].get("project_completed")))
        if completed:
            warm, check = enrich_candidate_knowledge(tree, sid, paths, model, 0)
            report["warm_reuse"] = (
                check["llm_calls"] == 0 and check.get("model_identity") == info["model_identity"]
                and warm == roots and (len(paths) == 1 or
                (check["aggregation"].get("project") or {}).get("node_id") ==
                info["aggregation"]["project"]["node_id"]))
            report["complete"] = report["warm_reuse"]
            report["file_summaries"] = {path:node["summary"] for path,node in roots.items()}
            break
        hard_errors = [f.get("reason") for f in info["files"].values()
                       if f.get("reason") not in (None,"semantic-sub-budget")]
        if not info["llm_calls"] or hard_errors:
            break
    return report


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--project",required=True)
    p.add_argument("--history-db",default=None)
    sub=p.add_subparsers(dest="command",required=True)
    capture=sub.add_parser("capture")
    capture.add_argument("--include-large",action="store_true",
                         help="Opt-in source files >1 MB (bounded to 32 MB each)")
    learn=sub.add_parser("learn",help="Build/resume strict whole-file T3 and audit warm reuse")
    learn.add_argument("--path",action="append",dest="paths",required=True,
                       help="Relative path in the project; repeat to integrate files")
    source=learn.add_mutually_exclusive_group()
    source.add_argument("--snapshot-id",type=int)
    source.add_argument("--include-large",action="store_true",help="Opt into large source capture")
    learn.add_argument("--host",default="http://127.0.0.1:11434")
    learn.add_argument("--model",default=DEFAULT_OLLAMA_MODEL)
    learn.add_argument("--num-ctx",type=int,default=2048)
    learn.add_argument("--timeout",type=int,default=600)
    learn.add_argument("--rounds",type=int,choices=range(1,6),default=1)
    learn.add_argument("--max-llm-calls",type=int,choices=range(1,17),default=16,
                       help="Calls per standalone construction round (default 16)")
    build=sub.add_parser("tree-build")
    build.add_argument("--snapshot-id",type=int,required=True)
    build.add_argument("--revision",default="deterministic-v1")
    build.add_argument("--path",action="append",dest="paths",default=None,
                       help="Optional relative source path; repeat for selected files")
    build.add_argument("--max-lines",type=int,default=96)
    build.add_argument("--summary-chars",type=int,default=3000)
    build.add_argument("--max-nodes",type=int,default=100000)
    build.add_argument("--llm-model",nargs="?",const=DEFAULT_OLLAMA_MODEL,default=None)
    build.add_argument("--host",default="http://127.0.0.1:11434")
    build.add_argument("--num-ctx",type=int,default=2048)
    build.add_argument("--num-predict",type=int,default=256)
    build.add_argument("--max-llm-calls",type=int,default=0)
    search=sub.add_parser("tree-search")
    search.add_argument("--snapshot-id",type=int,required=True)
    search.add_argument("query")
    compare=sub.add_parser("compare")
    compare.add_argument("--old",type=int,required=True)
    compare.add_argument("--new",type=int,required=True)
    feedback=sub.add_parser("feedback")
    feedback.add_argument("--snapshot-id",type=int,required=True)
    feedback.add_argument("--markdown",action="store_true")
    trace=sub.add_parser("trace")
    trace.add_argument("--conflict-id",required=True)
    refresh=sub.add_parser("refresh")
    refresh.add_argument("--old",type=int,required=True)
    refresh.add_argument("--new",type=int,required=True)
    refresh.add_argument("--revision",default=None)
    refresh.add_argument("--max-lines",type=int,default=24)
    refresh.add_argument("--llm-model",nargs="?",const=DEFAULT_OLLAMA_MODEL,default=None)
    refresh.add_argument("--num-ctx",type=int,default=2048)
    refresh.add_argument("--num-predict",type=int,default=180)
    refresh.add_argument("--max-llm-calls",type=int,default=0)
    review=sub.add_parser("citation-review")
    review.add_argument("--snapshot-id",type=int,required=True)
    review.add_argument("--answer-file",type=Path,required=True)
    review.add_argument("--llm-model",nargs="?",const=DEFAULT_OLLAMA_MODEL,default=None)
    review.add_argument("--num-ctx",type=int,default=2048)
    review.add_argument("--max-claims",type=int,default=8)
    decide=sub.add_parser("decision")
    decide.add_argument("--conflict-id",required=True)
    decide.add_argument("--status",required=True,choices=("acknowledged","resolved","dismissed"))
    decide.add_argument("--reason",required=True)

    reference=sub.add_parser("reference-choose",help="Record explicit human-approved reference, not a verified claim")
    reference.add_argument("--subject",required=True)
    reference.add_argument("--node-id",required=True)
    reference.add_argument("--reason",required=True)
    sub.add_parser("references",help="List active human-approved references")

    a=p.parse_args(argv)
    repo=Repo(a.project)
    if a.command=="learn" and not a.history_db:
        a.history_db=os.getenv("LOCAL_CODE_AGENT_VERSION_DB") or None
    store=SourceVersionStore(repo,a.history_db)
    if a.command=="capture":
        sid=store.capture(include_large=a.include_large)
        result={"snapshot_id":sid,"baseline_id":store.baseline_id(),
                "snapshots":store.snapshots()}
    elif a.command=="learn":
        from agent_core import Ollama
        llm=Ollama(a.host,a.model,timeout=a.timeout,num_ctx=a.num_ctx)
        sid = a.snapshot_id if a.snapshot_id is not None else store.capture(include_large=a.include_large)
        result=learn_files(RepositoryKnowledgeTree(repo,store.db_path),sid,a.paths,llm,
                           rounds=a.rounds,call_limit=a.max_llm_calls)
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0 if result["complete"] else 2
    elif a.command=="tree-build":
        llm=None
        budget=None
        if a.llm_model:
            if a.max_llm_calls<1:
                p.error("LLM summary requires --max-llm-calls > 0")
            from agent_core import Ollama
            llm=Ollama(a.host,a.llm_model,num_ctx=a.num_ctx)
            budget=ModelContextBudget(num_ctx=a.num_ctx,num_predict=a.num_predict,
                                      safety_tokens=160)
        if llm:
            print_ram_status(model=llm.model)
        with RamMonitor(model=llm.model if llm else None):
            result=build_snapshot_tree(repo,a.snapshot_id,version_db=a.history_db,
                   revision=a.revision,max_lines=a.max_lines,max_nodes=a.max_nodes,
                   summary_chars=a.summary_chars,llm=llm,context_budget=budget,
                   max_llm_calls=a.max_llm_calls,paths=a.paths)
    elif a.command=="tree-search":
        result=knowledge_navigation(repo,a.query,snapshot_id=a.snapshot_id,
                                    version_db=a.history_db)
    elif a.command=="compare":
        result=HistoricalFeedback(repo,a.history_db).compare(a.old,a.new)
    elif a.command=="feedback":
        tool=HistoricalFeedback(repo,a.history_db)
        if a.markdown:
            print(tool.feedback_markdown(a.snapshot_id))
            return 0
        result=tool.feedback(a.snapshot_id)
    elif a.command=="trace":
        result=HistoricalFeedback(repo,a.history_db).trace(a.conflict_id)
    elif a.command=="refresh":
        from incremental_knowledge_refresh import refresh_changed_knowledge
        llm=None
        budget=None
        if a.llm_model:
            if a.max_llm_calls<1:
                p.error("LLM refresh requires --max-llm-calls >0")
            from agent_core import Ollama
            llm=Ollama(model=a.llm_model,num_ctx=a.num_ctx)
            budget=ModelContextBudget(num_ctx=a.num_ctx,num_predict=a.num_predict,
                                      safety_tokens=160)
        if llm:
            print_ram_status(model=llm.model)
        with RamMonitor(model=llm.model if llm else None):
            result=refresh_changed_knowledge(
                repo,a.old,a.new,version_db=a.history_db,
                revision=a.revision,max_lines=a.max_lines,
                llm=llm,context_budget=budget,max_llm_calls=a.max_llm_calls)
    elif a.command=="citation-review":
        from semantic_citation_review import review_claims
        source=a.answer_file.read_text(encoding="utf-8")
        llm=None
        if a.llm_model:
            from agent_core import Ollama
            llm=Ollama(model=a.llm_model,num_ctx=a.num_ctx)
        if llm:
            print_ram_status(model=llm.model)
        with RamMonitor(model=llm.model if llm else None):
            result=review_claims(
                repo,a.snapshot_id,version_db=a.history_db,
                answer=source,llm=llm,num_ctx=a.num_ctx,max_claims=a.max_claims)
    elif a.command=="reference-choose":
        result=HistoricalFeedback(repo,a.history_db).approve_reference(a.subject,a.node_id,a.reason)
    elif a.command=="references":
        result=HistoricalFeedback(repo,a.history_db).references()
    elif a.command=="decision":
        tool=HistoricalFeedback(repo,a.history_db)
        tool.decide(a.conflict_id,a.status,a.reason)
        result={"conflict_id":a.conflict_id,"status":a.status}
    else:
        raise AssertionError(a.command)
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
