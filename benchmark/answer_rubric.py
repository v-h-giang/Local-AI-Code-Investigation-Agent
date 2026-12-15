"""Independent claim-level review for saved benchmark answers (no model calls).

The gold claims are used only AFTER inference. An absent or ungraded answer is
not silently converted into correctness=0. Reviewer evidence and rationale are
kept separate from retrieval metrics and the agent's own semantic judge.
"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
import math

GRADES={"supported":1.0,"partial":0.5,"missing":0.0,"contradicted":0.0}
DATASET=Path(__file__).resolve().parent/"datasets"/"benchmark_30.jsonl"


def prepare(run_dir,dataset=DATASET):
    run_dir=Path(run_dir)
    cases={row["id"]:row for row in
           (json.loads(line) for line in Path(dataset).read_text(encoding="utf-8").splitlines()
            if line.strip())}
    records={r["id"]:r for r in json.loads((run_dir/"results.json").read_text(encoding="utf-8"))}
    template=run_dir/"review_template.csv"
    if template.is_file():
        with template.open(newline="",encoding="utf-8-sig") as file:
            selected=[r["id"] for r in csv.DictReader(file)]
    else:
        selected=list(records)
    config=json.loads((run_dir/"run_config.json").read_text(encoding="utf-8"))
    output={"schema":"independent-answer-rubric-v1","run":run_dir.name,"run_config":config,
            "note":"Grade the saved answer against source and the dataset claims; not the agent's retrieval score.",
            "selection_known":template.is_file(),"cases":[]}
    for case_id in selected:
        case=cases[case_id]
        record=records.get(case_id,{})
        # The runner stores a bounded answer_text excerpt (up to 12k chars).
        answer=record.get("answer_text") or ""
        output["cases"].append({
            "id":case["id"],"question":case["question"],"expected_behavior":case.get("expected_behavior"),
            "answerability":case.get("answerability"),"answer":answer,
            "gold_answer":case.get("gold_answer"),
            "machine_result_available":bool(record.get("machine_result_available")),
            "gold_spans":case.get("gold_spans",[]),
            "claims":[{**claim,"grade":None,"rationale":""} for claim in case.get("gold_claims",[])],
            "grounded":None,"reviewer_notes":""})
    return output


def score(packet):
    if packet.get("schema")!="independent-answer-rubric-v1":
        raise ValueError("Unknown rubric schema")
    cases=packet.get("cases")
    if not isinstance(cases,list) or not cases:
        raise ValueError("Empty rubric")
    weighted=total=0.0
    graded_weight=0.0
    reviewed=0
    critical_missing=[]
    out=[]
    ids=set()
    for case in cases:
        case_id=case["id"]
        if case_id in ids:
            raise ValueError("Duplicate case")
        ids.add(case_id)
        case_total=case_scored=earned=0.0
        claim_ids=set()
        for claim in case["claims"]:
            if claim["id"] in claim_ids:
                raise ValueError("Duplicate claim")
            claim_ids.add(claim["id"])
            weight=float(claim.get("weight",1))
            if not math.isfinite(weight) or weight<=0:
                raise ValueError("Invalid claim weight")
            total+=weight;case_total+=weight
            grade=claim.get("grade")
            if grade is None:
                continue
            if grade not in GRADES or not str(claim.get("rationale") or "").strip():
                raise ValueError("Each grade requires supported/partial/missing/contradicted and rationale")
            if not case.get("machine_result_available"):
                raise ValueError("Missing machine answer cannot be assigned an observed-answer grade")
            value=weight*GRADES[grade]
            weighted+=value;earned+=value;graded_weight+=weight;case_scored+=weight
            if claim.get("importance")=="critical" and grade!="supported":
                critical_missing.append({"case":case_id,"claim":claim["id"],"grade":grade})
        complete=bool(case_total and case_scored==case_total)
        reviewed+=int(complete)
        out.append({"id":case_id,"weighted_correctness":round(earned/case_total,4) if complete else None,
                    "graded_weight":case_scored,"total_weight":case_total,"grounded":case.get("grounded")})
    return {"cases":len(cases),"fully_graded_cases":reviewed,
            "graded_claim_weight":graded_weight,"total_claim_weight":total,
            "review_coverage":round(graded_weight/total,4) if total else None,
            "weighted_correctness_on_graded_claims":round(weighted/graded_weight,4) if graded_weight else None,
            "weighted_correctness_all":round(weighted/total,4) if total and reviewed==len(cases) and packet.get("selection_known") else None,
            "cases_without_gold_claims":sum(not case["claims"] for case in cases),
            "critical_claims_not_supported":critical_missing,
            "cases_detail":out,"independent_semantic_review_required":True}


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest="action",required=True)
    prepare_cmd=sub.add_parser("prepare")
    prepare_cmd.add_argument("run_dir",type=Path)
    prepare_cmd.add_argument("--dataset",type=Path,default=DATASET)
    score_cmd=sub.add_parser("score")
    score_cmd.add_argument("packet",type=Path)
    a=p.parse_args(argv)
    if a.action=="prepare":
        path=a.run_dir/"answer_rubric.json"
        if path.exists():
            raise FileExistsError("Review packet exists; preserve existing reviewer grades")
        output=prepare(a.run_dir,a.dataset)
        path.write_text(json.dumps(output,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")
        print(path)
    else:
        print(json.dumps(score(json.loads(a.packet.read_text(encoding="utf-8"))),
                         indent=2,ensure_ascii=False))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
