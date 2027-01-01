"""T10 paired real-model probe: navigation, source-backed reasoning and reuse.

The raw-only arm and T3-assisted arm receive identical selected source units.
This isolates added T3 context, NOT full-pipeline dense/hybrid retrieval.
Gold facts and expected coordinates are written to artifacts, never prompts.
"""
from __future__ import annotations
import json
import time

from codebase import Repo
from context_inference import source_units,synthesize
from knowledge_investigation import knowledge_navigation
from local_workflow import LocalCallBudget,atomic_json
from scripts.t07.accept import MULTI_SOURCE,WORKER,write_sources,learn_case,db_records
from semantic_citation_review import extract_references
from version_citation_guard import audit_version_refs

INSTRUCTIONS="Answer using actual code, explaining the specific behavior asked about. Use exact source path and line citations."
NUMBER="What number does run_specialists return for a request of length 4? Explain how the number is computed."
CASES=[
 ("A1","A","How are both specialists dispatched and their results collected?",
  ["two workers, shared request","both tasks submitted before collecting results","passes results to combine"],
  {"workflow.py":[7,8,9,10,11]}),
 ("A2","A",NUMBER,["physicist 7","chemist 8","sum 15"],
  {"specialists/worker.py":[2,6],"aggregation/combine.py":[2],"workflow.py":[8,9,10,11]}),
 ("B1","B",NUMBER,["physicist 7","chemist 8","max 8, not sum 15"],
  {"specialists/worker.py":[2,6],"aggregation/combine.py":[2],"workflow.py":[8,9,10,11]}),
 ("W1","worker","How does the worker choose its credentials and keep its process alive?",
  ["None for endpoint localhost:8080, otherwise AzureCliCredential","start followed by while True and sleep(1)","KeyboardInterrupt is logged; no explicit stop call"],
  {WORKER:[155,211,214,215,216,217]}),
 ("W2","worker","How does orchestration create separate sessions, invoke both agents, and map result text into the dictionary?",
  ["separate sessions","same prompt to two run calls","yield when_all","index 0/1 mapped respectively to physicist/chemist .text"],
  {WORKER:[104,105,112,113,119,124,125,128,129,133]})]

def expanded_refs(answer):
    refs=set()
    for r in extract_references(answer):
        lo,hi=r["start_line"],r["end_line"]
        if 1<=lo<=hi and hi-lo<100:
            refs.update(f"{r['path']}:{n}" for n in range(lo,hi+1))
        else:
            refs.add(r["ref"])
    return refs

def trace_usage(log, label):
    rows=[json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    rows=[r for r in rows if r.get("case")==label]
    calls=[r for r in rows if r["event"]=="start"]
    done=[r for r in rows if r["event"]=="result"]
    metrics={}
    for key in ("prompt_eval_count","eval_count"):
        vals=[r.get("ollama_metrics",{}).get(key) for r in done]
        metrics[key]=sum(vals) if vals and len(done)==len(calls) and all(type(v) is int for v in vals) else None
    return {"actual_calls":len(calls),"completed_calls":len(done),
            "length_responses":sum(r["response"].get("_done_reason")=="length" for r in done),
            **metrics}

def run_pair(out, llm, tree, sid, label, question, gold, gold_lines, *, raw_first=True,
             candidate_paths=None, max_calls=80):
    repo=tree.store.repo; db=tree.path
    seed=([WORKER] if label.startswith("W") else ["workflow.py"]) if candidate_paths is None else list(candidate_paths)
    if not seed:
        raise ValueError("At least one initial candidate path is required")
    llm.case=label+":navigation"; start=llm.calls_used
    nav=knowledge_navigation(repo,question,snapshot_id=sid,version_db=db,
            candidate_paths=seed,semantic_llm=llm,semantic_max_calls=0)
    units,errors=source_units(repo,nav["windows"])
    selected={f"{p}:{n}" for p,n,_ in units}
    expected={f"{p}:{n}" for p,nums in gold_lines.items() for n in nums}
    guard=audit_version_refs(repo,sid,sorted(selected),version_db=db)
    row={"id":label,"snapshot_id":sid,"question":question,"expected_facts":gold,
         "expected_source_refs":sorted(expected),"selected_refs":sorted(selected),
         "missed_source_refs":sorted(expected-selected),"initial_candidates":seed,
         "source_units":units,"nav":nav,"navigation_calls":llm.calls_used-start,
         "source_read_errors":errors,"source_guard":guard,"arms":{},"semantic_grade":None}
    for arm in (("raw","t3") if raw_first else ("t3","raw")):
        llm.case=label+":"+arm
        budget=LocalCallBudget(llm,out/"reasoning-calls"/label/arm,max_calls=max_calls,resume=False)
        t=time.monotonic()
        result=synthesize(budget,question,INSTRUCTIONS,units,
            semantic_hints=nav["semantic_hints"] if arm=="t3" else (),
            aggregate_hints=nav["aggregate_hints"] if arm=="t3" else ())
        visible=set(result["visible_refs"])
        answer_refs=expanded_refs(result["answer"])
        usage=trace_usage(llm.out/"calls.jsonl",llm.case)
        result.update(answer_refs=sorted(answer_refs),
                      unsupported_answer_refs=sorted(answer_refs-visible),
                      all_source_version_bound=visible<=set(guard["valid_source_refs"]),
                      usage=usage,workflow_usage=budget.usage(),
                      seconds=round(time.monotonic()-t,3))
        result["structural_pass"]=bool(result["answer"] and not result["partial"] and visible==selected
                and answer_refs and not result["unsupported_answer_refs"]
                and result["all_source_version_bound"] and usage["actual_calls"]==budget.calls_used
                and usage["actual_calls"]>0)
        row["arms"][arm]=result
    warm=row["arms"]["t3"]; raw=row["arms"]["raw"]
    row["checks"]={
        "warm_navigation_zero_calls":row["navigation_calls"]==0 and nav["semantic_construction"]["llm_calls"]==0,
        "source_refs_retrieved":bool(selected) and not row["missed_source_refs"] and not errors and not nav["diagnostics"] and guard["all_version_bound"],
        "warm_answer_source_bound":warm["structural_pass"],
        "warm_uses_t3":bool(warm["semantic_hint_nodes_used"] or warm["aggregate_hint_nodes_used"]),
        "raw_no_t3":not raw["semantic_hint_nodes_used"] and not raw["aggregate_hint_nodes_used"],
        "same_source_scope":set(raw["visible_refs"])==set(warm["visible_refs"])==selected,
        "all_source_version_bound":guard["all_version_bound"]
    }
    # Both arms have the same units; raw may generate a poorer or uncited
    # answer, which is evidence rather than invalidating an assisted answer.
    row["structural_pass"]=all(row["checks"].values())
    return row

def run_reasoning(out,llm,worker_raw,rounds):
    report={"status":"running","questions":[],"checks":{},"semantic_grade":None,
            "design":"same selected source units, raw-only vs T3-assisted; no gold in prompts; counterbalanced order"}
    dest=out/"reasoning.json"
    def save():atomic_json(dest,report)
    save()
    root=out/"fixtures"/"multi";db=out/"multi.sqlite"
    write_sources(root,MULTI_SOURCE)
    A,tree=learn_case(out,"A",root,db,sorted(MULTI_SOURCE),llm,rounds)
    report["checks"]["A_learned"]=A["structural_pass"];save()
    for label,version,q,gold,lines in CASES[:2]:
        if not A["structural_pass"]:break
        report["questions"].append(run_pair(out,llm,tree,A["snapshot_id"],label,q,gold,lines,raw_first=label=="A1"));save()
    if A["structural_pass"]:
        old=db_records(db,A["snapshot_id"])
        write_sources(root,{"aggregation/combine.py":MULTI_SOURCE["aggregation/combine.py"].replace("sum(results)","max(results)")})
        B,tree=learn_case(out,"B",root,db,sorted(MULTI_SOURCE),llm,rounds)
        report["checks"]["B_learned"]=B["structural_pass"]
        report["checks"]["B_isolated_A_unchanged"]=B["snapshot_id"]!=A["snapshot_id"] and db_records(db,A["snapshot_id"])==old and all(tree.store.read_raw(A["snapshot_id"],p).decode()==A["source"][p] for p in A["source"])
        if B["structural_pass"]:
            label,_,q,gold,lines=CASES[2]
            report["questions"].append(run_pair(out,llm,tree,B["snapshot_id"],label,q,gold,lines));save()
    root=out/"fixtures"/"microsoft";db=out/"worker.sqlite"
    write_sources(root,{WORKER:worker_raw.decode()})
    W,tree=learn_case(out,"worker",root,db,[WORKER],llm,rounds)
    report["checks"]["worker_learned"]=W["structural_pass"];save()
    if W["structural_pass"]:
        for label,_,q,gold,lines in CASES[3:]:
            report["questions"].append(run_pair(out,llm,tree,W["snapshot_id"],label,q,gold,lines,raw_first=label=="W2"));save()
    rows=report["questions"]
    report["checks"]["five_questions"]=len(rows)==len(CASES)
    report["checks"]["all_question_checks"]=all(r["structural_pass"] for r in rows)
    report["checks"]["cross_file_aggregate_used"]=any(r["arms"]["t3"]["aggregate_hint_nodes_used"] for r in rows if r["id"] in ("A1","A2","B1"))
    report["structural_pass"]=all(report["checks"].values())
    report["status"]="awaiting_semantic_review" if report["structural_pass"] else "incomplete_or_failed"
    save()
    return report
