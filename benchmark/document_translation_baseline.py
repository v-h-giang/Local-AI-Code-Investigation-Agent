"""Reproducible offline baseline for Local-Document-Translation-Agent.

Runs the current source index and retrieval exactly as-is on one immutable,
clean Git checkout. Gold anchors are evaluated ONLY after the retrieval calls.
This is not an LLM answer-quality benchmark: no model is loaded or called.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from codebase import Repo
from code_intelligence import (
    build_intelligence, retrieval_plan, search_file_candidates,
    search_intelligence,
)

DEFAULT_CASES = Path(__file__).resolve().parent / "datasets" / "document_translation_baseline.json"
DEFAULT_BUDGET = 2400
DEFAULT_LIMIT = 20
DEFAULT_CANDIDATES = 8


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=30, check=False)
    if result.returncode:
        raise ValueError("Git command failed: " + " ".join(args) + " " + result.stderr[-120:])
    return result.stdout.strip()


def _read_cases(source: Path) -> dict:
    data = json.loads(source.read_text(encoding="utf-8"))
    if (data.get("schema_version") != 1 or
            data.get("repository") != "v-h-giang/Local-Document-Translation-Agent"):
        raise ValueError("Invalid/unsupported benchmark dataset")
    if not isinstance(data.get("commits"), list) or len(data["commits"]) != 2:
        raise ValueError("Benchmark requires two pinned commits")
    if not isinstance(data.get("cases"), list) or not data["cases"]:
        raise ValueError("Benchmark cases required")
    case_ids = set()
    for case in data["cases"]:
        if not isinstance(case.get("id"), str) or not isinstance(case.get("question"), str):
            raise ValueError("Invalid benchmark case")
        if not case["id"] or not case["question"].strip() or case["id"] in case_ids:
            raise ValueError("Empty/duplicate benchmark case")
        case_ids.add(case["id"])
        if not isinstance(case.get("gold"), list) or not case["gold"]:
            raise ValueError("Missing evaluation-only source anchors")
        for gold in case["gold"]:
            if not isinstance(gold.get("path"), str) or not isinstance(gold.get("anchor"), str):
                raise ValueError("Malformed gold anchor")
    return data


def _locked_checkout(project: Path, dataset: dict) -> str:
    if not project.is_dir():
        raise ValueError("Project folder missing")
    root = Path(_git(project, "rev-parse", "--show-toplevel")).resolve()
    if root != project.resolve():
        raise ValueError("Benchmark must run at the checked-out repository root")
    commit = _git(project, "rev-parse", "HEAD")
    if commit not in dataset["commits"]:
        raise ValueError("Source checkout HEAD is not a pinned benchmark commit: " + commit)
    if _git(project, "status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("Benchmark requires a clean source checkout")
    return commit


def _gold_spans(repo: Repo, cases: list) -> dict:
    """Validate manually curated anchors before evaluating search results."""
    gold = {}
    for case in cases:
        gold[case["id"]] = []
        for item in case["gold"]:
            path, anchor = item["path"], item["anchor"]
            lines = repo._read(repo._safe(path)).splitlines()
            matches = [i for i, line in enumerate(lines, 1) if line.startswith(anchor)]
            if len(matches) != 1:
                raise ValueError("Gold source anchor missing or ambiguous: " + path + " " + anchor)
            lo = matches[0]
            gold[case["id"]].append((path, lo, min(lo + 6, len(lines))))
    return gold


def _valid_source_coordinate(repo: Repo, path: str, line: int) -> bool:
    if type(line) is not int or line < 1 or not isinstance(path, str):
        return False
    try:
        lines = repo._read(repo._safe(path)).splitlines()
        return line <= len(lines)
    except (ValueError, OSError, UnicodeError):
        return False


def _parse_packed(text: str):
    match = re.match(r"^(.+):([0-9]+): ", text)
    if match is None:
        return None
    return match.group(1), int(match.group(2))


def _hits(coordinates: set, spans: list[tuple]) -> int:
    return sum(any(path == name and lo <= line <= hi
                   for path, line in coordinates)
               for name, lo, hi in spans)


def _safe_ratio(a: int, b: int) -> float | None:
    return round(a/b, 4) if b else None


def baseline(project: Path, cases_path: Path, out: Path, *,
             budget: int = DEFAULT_BUDGET,
             line_limit: int = DEFAULT_LIMIT,
             candidate_limit: int = DEFAULT_CANDIDATES) -> dict:
    data = _read_cases(cases_path)
    commit = _locked_checkout(project, data)
    if not 300 <= budget <= 12000 or not 1 <= line_limit <= 100 or not 1 <= candidate_limit <= 50:
        raise ValueError("Invalid retrieval budget/limits")
    repo = Repo(project)
    gold = _gold_spans(repo, data["cases"])
    started = time.perf_counter()
    index = build_intelligence(repo, out, verbose=False)
    build_seconds = time.perf_counter() - started
    if index.get("read_errors"):
        raise ValueError("Index read errors prevent a reliable baseline")
    summary_rows = []
    for case in data["cases"]:
        question = case["question"]
        target_spans = gold[case["id"]]
        started_case = time.perf_counter()
        # Evaluation labels remain in target_spans and are NOT passed here.
        candidates = search_file_candidates(repo, question,
                                            limit=candidate_limit, strategy="v59")
        indexed = search_intelligence(repo, question, limit=line_limit)
        packed = retrieval_plan(repo, question, budget=budget, limit=line_limit)
        elapsed_ms = round((time.perf_counter() - started_case)*1000, 2)

        candidate_paths = {
            c["path"] for c in candidates if isinstance(c, dict) and
            isinstance(c.get("path"), str)
        }
        indexed_coords = {(r["path"], r["line"]) for r in indexed}
        packed_coords = set(filter(None, (_parse_packed(t)
                                         for t in packed["source_excerpts"])))
        valid_indexed = sum(_valid_source_coordinate(repo, path, line)
                            for path, line in indexed_coords)
        valid_packed = sum(_valid_source_coordinate(repo, path, line)
                           for path, line in packed_coords)
        gold_files = {path for path, _, _ in target_spans}
        summary_rows.append({
            "id": case["id"], "question": question,
            # Preserve ranked candidates and actual selected source evidence.
            # Gold annotations stay separate and are applied only for scoring.
            "candidate_paths_ranked": [c["path"] for c in candidates],
            "fts_evidence_ranked": [
                {"path": r["path"], "line": r["line"], "excerpt": r["excerpt"]}
                for r in indexed],
            "packed_source_excerpts": list(packed["source_excerpts"]),
            "gold": [{"path":p,"start_line":lo,"end_line":hi} for p,lo,hi in target_spans],
            "candidate_files": len(candidate_paths),
            "candidate_file_hits": len(gold_files & candidate_paths),
            "candidate_file_recall": _safe_ratio(len(gold_files & candidate_paths),len(gold_files)),
            "index_coordinates": len(indexed_coords),
            "index_valid_coordinates": valid_indexed,
            "index_gold_span_hits": _hits(indexed_coords,target_spans),
            "packed_coordinates": len(packed_coords),
            "packed_valid_coordinates": valid_packed,
            "packed_gold_span_hits": _hits(packed_coords,target_spans),
            "packed_estimated_tokens": packed["estimated_tokens"],
            "elapsed_ms": elapsed_ms,
        })

    total_gold = sum(len(row["gold"]) for row in summary_rows)
    total_gold_files = sum(len({g["path"] for g in row["gold"]}) for row in summary_rows)
    total_coords = sum(r["index_coordinates"] for r in summary_rows)
    total_packed = sum(r["packed_coordinates"] for r in summary_rows)
    aggregate = {
        "questions": len(summary_rows), "gold_spans": total_gold,
        "candidate_file_hits": sum(r["candidate_file_hits"] for r in summary_rows),
        "candidate_file_recall": _safe_ratio(
            sum(r["candidate_file_hits"] for r in summary_rows), total_gold_files),
        "fts_gold_span_hits": sum(r["index_gold_span_hits"] for r in summary_rows),
        "fts_gold_span_recall": _safe_ratio(
            sum(r["index_gold_span_hits"] for r in summary_rows),total_gold),
        "packed_gold_span_hits": sum(r["packed_gold_span_hits"] for r in summary_rows),
        "packed_gold_span_recall": _safe_ratio(
            sum(r["packed_gold_span_hits"] for r in summary_rows), total_gold),
        "fts_coordinate_validity": _safe_ratio(
            sum(r["index_valid_coordinates"] for r in summary_rows),total_coords),
        "packed_coordinate_validity": _safe_ratio(
            sum(r["packed_valid_coordinates"] for r in summary_rows),total_packed),
    }
    for k in ("fts_coordinate_validity","packed_coordinate_validity"):
        if aggregate[k] != 1.0:
            raise ValueError("Index produced invalid source coordinates: " + k)
    report = {
        "schema_version": 1,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "source": {"repository": data["repository"], "commit": commit,
                   "root": str(project.resolve()),"clean": True},
        "agent": {"commit": _git(ROOT,"rev-parse","HEAD"),
                  "runtime": "code_intelligence.py lexical v59 + FTS5",
                  "llm": None, "model_calls": 0, "num_ctx": None,
                  "answer_correctness": None, "answer_citation_validity": None,
                  "note": "This is source discovery/evidence packing, NOT LLM answer quality."},
        "settings": {"budget": budget, "fts_line_limit": line_limit,
                     "candidate_file_limit": candidate_limit},
        "index": {"build_seconds": round(build_seconds, 3),
                  "files": index["files"],"symbols": index["symbols"],
                  "relations": index["relations"],
                  "db_bytes": Path(index["index"]).stat().st_size},
        "aggregate": aggregate,
        "cases": summary_rows,
    }
    out.mkdir(parents=True,exist_ok=True)
    result_path = out / ("document_translation_baseline_"+commit[:12]+".json")
    result_path.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",
                           encoding="utf-8")
    print(json.dumps({"report":str(result_path),"source_commit":commit,
                      "agent_commit":report["agent"]["commit"],
                      "aggregate":aggregate},indent=2))
    return report


def main(argv=None) -> int:
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--project",required=True,type=Path)
    p.add_argument("--out",required=True,type=Path)
    p.add_argument("--cases",type=Path,default=DEFAULT_CASES)
    p.add_argument("--budget",type=int,default=DEFAULT_BUDGET)
    p.add_argument("--line-limit",type=int,default=DEFAULT_LIMIT)
    p.add_argument("--candidate-limit",type=int,default=DEFAULT_CANDIDATES)
    args=p.parse_args(argv)
    baseline(args.project.resolve(),args.cases.resolve(),args.out.resolve(),
             budget=args.budget,line_limit=args.line_limit,
             candidate_limit=args.candidate_limit)
    return 0


if __name__=="__main__":
    raise SystemExit(main())
