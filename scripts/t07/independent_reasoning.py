"""Frozen independent T10 paired probe. No change to the original five-case gate.

Preflight is offline. Real runs use the exact pinned local Nemotron model,
learn fresh isolated fixtures, and compare raw-only vs T3 with the same
selected source units. Gold is for the report only, never an LLM input.
"""
from __future__ import annotations
import argparse
import hashlib
import re
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from codebase import Repo
from context_inference import source_units
from knowledge_cli import learn_files
from knowledge_investigation import knowledge_navigation
from knowledge_semantics import model_identity
from language_registry import physical_lines
from local_workflow import atomic_json
from repository_knowledge_tree import RepositoryKnowledgeTree
from scripts.t07.accept import MODEL, DIGEST, TraceModel, db_records, write_sources
from scripts.t07.reasoning import run_pair
from version_citation_guard import audit_version_refs

SUITE = "t10-independent-v1"
SOURCE_COMMIT = "ff77bb492851a8f0f898275df420277c9d66bbe1"
REAL_PATH = "local_workflow.py"
REAL_SHA256 = "38482243e22fd67ead72855bab0707aa47bb13bbea1b4ee82eab50212149a130"
LIMITS = "inspection/limits.py"
REPORT = "inspection/report.py"
SOURCES_A = {
    LIMITS: '''def classify(vibration, temperature):
    if temperature >= 80:
        return "shutdown"
    if vibration >= 6:
        return "inspect"
    return "pass"
''',
    REPORT: '''from inspection.limits import classify

def review(samples):
    actions = []
    dropped = 0
    for sample in samples:
        if sample["sensor_ok"] is False:
            dropped += 1
            continue
        action = classify(sample["vibration"], sample["temperature"])
        actions.append({"id": sample["id"], "action": action})
    return {"actions": actions, "dropped": dropped}
''',
}
SOURCES_B = {**SOURCES_A, LIMITS: SOURCES_A[LIMITS].replace(
    "vibration >= 6:", "vibration >= 9:")}
SAMPLE_QUESTION = ("For a single healthy sample with id M2, vibration 7 and temperature 50, "
                   "what action and output does review return, and why?")
# Tuples: label, fixture version, question, rubric, expected source lines,
# initial candidate paths (not gold spans). Freeze before any real-model run.
CASES = (
    ("I1", "real", "How does atomic_json replace its target and handle leftover temporary files?",
     ["creates parent directory", "same-directory temporary filename uses process ID",
      "writes JSON then os.replace(temp, path)", "finally removes leftover temporary file if it exists"],
     {REAL_PATH: [24,25,26,28,29,30,31,32]}, [REAL_PATH]),
    ("I2", "real", "How does LocalCallBudget.call reuse a cached response, enforce its call limit, and deal with an incomplete response?",
     ["reuse only on resume and a valid cached message not stopped by length",
      "cache hits do not consume a fresh LLM call",
      "call limit checked before incrementing and invoking the model",
      "a response with done_reason length is not written to persistent cache"],
     {REAL_PATH: [88,90,91,92,93,94,97,98,99,104,107,108]}, [REAL_PATH]),
    ("I3", "A", "How does review handle invalid sensor samples and form the output for retained samples?",
     ["sensor_ok is False increments dropped and skips sample",
      "calls classify with vibration and temperature; temperature shutdown has priority",
      "appends id and action to actions", "returns actions and dropped count"],
     {REPORT: [4,5,7,8,9,10,11,12], LIMITS: [1,2,3,4,5,6]}, [REPORT]),
    ("I4", "A", SAMPLE_QUESTION,
     ["temperature 50 does not trigger shutdown", "vibration 7 meets threshold 6, action inspect",
      "actions contains id M2 and action inspect; dropped 0"],
     {REPORT: [5,7,10,11,12], LIMITS: [2,4,5]}, [REPORT]),
    ("I5", "B", SAMPLE_QUESTION,
     ["temperature 50 does not trigger shutdown", "vibration 7 is below threshold 9, action pass",
      "actions contains id M2 and action pass; dropped 0"],
     {REPORT: [5,7,10,11,12], LIMITS: [2,4,6]}, [REPORT]),
)
VERSIONS = ("real", "A", "B")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def pinned_source(path=None):
    data = (Path(path).read_bytes() if path is not None else
            subprocess.check_output(["git", "show", SOURCE_COMMIT + ":" + REAL_PATH], cwd=ROOT))
    if sha(data) != REAL_SHA256:
        raise ValueError("Pinned local_workflow.py source digest mismatch")
    return data.decode("utf-8")


def fixtures(real_source):
    return {"real": {REAL_PATH: real_source}, "A": SOURCES_A, "B": SOURCES_B}


def validate_suite(sources):
    if sha(sources["real"][REAL_PATH].encode()) != REAL_SHA256:
        raise ValueError("Real fixture is not the pinned source")
    if set(sources["A"]) != set(sources["B"]) or [
        p for p in sources["A"] if sources["A"][p] != sources["B"][p]
    ] != [LIMITS]:
        raise ValueError("Expected only the limits file to change")
    if sources["B"][LIMITS] != sources["A"][LIMITS].replace("vibration >= 6:", "vibration >= 9:"):
        raise ValueError("Unexpected B fixture change")
    if len({c[0] for c in CASES}) != len(CASES):
        raise ValueError("Duplicate case identifier")
    for label, version, question, gold, lines, seed in CASES:
        if not question or not gold or not lines or not seed or not set(seed) <= set(sources[version]):
            raise ValueError("Invalid case: " + label)
        for path, nums in lines.items():
            body = physical_lines(sources[version][path])
            if not nums or any(type(n) is not int or not 1 <= n <= len(body) for n in nums):
                raise ValueError("Invalid reference in " + label)
            if any(not body[n-1].strip() for n in nums):
                raise ValueError("Expected reference points at a blank line: " + label)


def source_hashes(sources):
    return {path: sha(text.encode()) for path, text in sources.items()}


def expected_refs(lines):
    return sorted(f"{path}:{n}" for path, nums in lines.items() for n in nums)


def preflight_question(tree, sid, label, question, gold, lines, seed):
    repo = tree.store.repo
    nav = knowledge_navigation(repo, question, snapshot_id=sid, version_db=tree.path,
                               candidate_paths=seed, semantic_max_calls=0)
    units, errors = source_units(repo, nav["windows"])
    selected = {f"{p}:{n}" for p,n,_ in units}
    expected = expected_refs(lines)
    guard = audit_version_refs(repo, sid, expected, version_db=tree.path)
    # T1 navigation is diagnostic only; T3 has not been learned in preflight.
    return {"id":label, "snapshot_id":sid, "question":question,
            "expected_facts":gold, "expected_source_refs":expected,
            "selected_refs":sorted(selected), "missed_source_refs":sorted(set(expected)-selected),
            "initial_candidates":seed, "diagnostics":nav["diagnostics"],
            "source_read_errors":errors, "fixture_refs_version_bound":guard["all_version_bound"],
            "semantic_grade":None}


def run(out, sources, *, llm=None, rounds=3, arm_calls=12, agent_commit=None):
    validate_suite(sources)
    out = Path(out).resolve()
    out.mkdir(parents=True, exist_ok=False)
    real = llm is not None
    if real:
        llm.out = out
    dest = out/"independent.json"
    started = time.monotonic()
    row = {"suite":SUITE, "mode":"real_model" if real else "preflight",
           "status":"running", "agent_commit":agent_commit,
           "fixture_source_commit":SOURCE_COMMIT, "fixture_source_sha256":REAL_SHA256,
           "source_hashes":{v:source_hashes(s) for v,s in sources.items()},
           "questions":[], "checks":{}, "learning":{}, "semantic_grade":None,
           "ctx":2048, "model":MODEL, "model_digest":DIGEST,
           "per_round_calls":16, "rounds":rounds, "per_arm_calls":arm_calls,
           "design":"same selected source scope, raw vs T3, counterbalanced order; no gold in prompts"}
    def save():
        row["seconds"] = round(time.monotonic()-started, 3)
        row["calls"] = llm.calls_used if real else 0
        atomic_json(dest, row)
    save()
    old_sid = None
    old_records = None
    try:
        for version in VERSIONS:
            root = out/"fixtures"/("real" if version == "real" else "inspection")
            db = out/("real.sqlite" if version == "real" else "inspection.sqlite")
            write_sources(root, sources[version])
            tree = RepositoryKnowledgeTree(Repo(root), db)
            sid = tree.store.capture()
            paths = sorted(sources[version])
            row["checks"][version+":snapshot_source_exact"] = all(
                tree.store.read_raw(sid,p) == sources[version][p].encode() for p in paths)
            if real:
                llm.case = "independent:learn:" + version
                learned = learn_files(tree,sid,paths,llm,rounds=rounds,call_limit=16)
                row["learning"][version] = learned
                row["checks"][version+":learned"] = bool(learned["complete"] and learned["warm_reuse"])
                save()
                # Do not present incomplete T3 as a comparison.
                if not row["checks"][version+":learned"]:
                    continue
            for i,(label,ver,q,gold,lines,seed) in enumerate(CASES):
                if ver != version:
                    continue
                result = (run_pair(out,llm,tree,sid,label,q,gold,lines,raw_first=i%2==0,
                                   candidate_paths=seed,max_calls=arm_calls) if real else
                          preflight_question(tree,sid,label,q,gold,lines,seed))
                row["questions"].append(result)
                save()
                print(label, "structural", result.get("structural_pass"),
                      "missing target refs", len(result["missed_source_refs"]),flush=True)
            if version == "A":
                old_sid = sid
                old_records = db_records(db,sid)
            if version == "B":
                stale = audit_version_refs(tree.store.repo,old_sid,[LIMITS+":4"],version_db=db) if old_sid else {}
                row["checks"]["A_B_isolated"] = bool(
                    old_sid and old_sid != sid and old_records == db_records(db,old_sid)
                    and all(tree.store.read_raw(old_sid,p) == sources["A"][p].encode() for p in paths)
                    and not stale.get("all_version_bound",True))
        got = row["questions"]
        row["checks"]["five_questions"] = [q["id"] for q in got] == [c[0] for c in CASES]
        if real:
            row["checks"]["all_structural"] = all(q["structural_pass"] for q in got)
            row["structural_pass"] = all(row["checks"].values())
            row["status"] = "awaiting_semantic_review" if row["structural_pass"] else "incomplete_or_failed"
            return 0 if row["structural_pass"] else 2
        row["checks"]["fixture_refs_version_bound"] = all(q["fixture_refs_version_bound"] for q in got)
        row["checks"]["navigation_readable"] = all(q["selected_refs"] and not q["source_read_errors"]
                                                    and not q["diagnostics"] for q in got)
        row["preflight_pass"] = all(row["checks"].values())
        row["status"] = "preflight_pass" if row["preflight_pass"] else "preflight_failed"
        return 0 if row["preflight_pass"] else 2
    except Exception as exc:
        row["status"] = "error"
        row["error"] = str(exc)
        raise
    finally:
        save()


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--preflight-only",action="store_true")
    p.add_argument("--source-file",type=Path,help="Optional exact pinned source file (verified by SHA256)")
    p.add_argument("--agent-commit",help="Exact bundled agent commit when running without a git checkout")
    p.add_argument("--batch",type=int,choices=[64,128],default=128)
    p.add_argument("--rounds",type=int,choices=range(1,6),default=3)
    p.add_argument("--arm-calls",type=int,choices=range(1,81),default=12)
    a = p.parse_args(argv)
    sources = fixtures(pinned_source(a.source_file))
    if a.preflight_only:
        return run(a.out,sources,rounds=a.rounds,arm_calls=a.arm_calls)
    commit = a.agent_commit or subprocess.check_output(["git","rev-parse","HEAD"],cwd=ROOT,text=True).strip()
    if not re.fullmatch(r"[0-9a-f]{40}",commit):
        p.error("Invalid agent commit")
    llm = TraceModel(a.out,a.batch,True)
    if model_identity(llm) != MODEL+"@"+DIGEST:
        raise RuntimeError("Wrong or unavailable local Ollama model digest")
    return run(a.out,sources,llm=llm,rounds=a.rounds,arm_calls=a.arm_calls,agent_commit=commit)


if __name__ == "__main__":
    sys.exit(main())
