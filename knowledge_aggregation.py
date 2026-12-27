"""Compose already learned file trees into immutable module/project knowledge.

No new source analysis or separate database. A directory is the conservative
module boundary. Scope and source references are explicit; summaries remain
unverified T3. The caller shares its existing semantic call sub-budget.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from pathlib import PurePosixPath
import sqlite3

from knowledge_semantics import SemanticCalls, summarize_unit
from local_workflow import digest
from source_versions import _decode
from source_control_anchors import python_control_anchors, ambiguous_control_targets, add_source_controls

AGGREGATE_SCHEMA = "integrated-knowledge-v7"


def compose_knowledge(tree, snapshot_id, files, llm, budget, identity, max_calls):
    result={"files_learned":len(files),"modules":{},"project":None,
            "llm_calls":0,"cache_hits":0}
    if len(files)<2 or not identity:
        return result
    with closing(sqlite3.connect(tree.path)) as con:
        inventory=dict(con.execute("SELECT path,sha256 FROM snapshot_files WHERE snapshot_id=?",
                                   (snapshot_id,)))
    groups=defaultdict(list)
    for path,node in sorted(files.items()):
        if (path not in inventory or node.get("snapshot_id")!=snapshot_id
                or node.get("path")!=path or node.get("node_kind")!="file"
                or node.get("trust_tier")!="T3" or node.get("status")!="source_bound"):
            raise ValueError("Only published current-snapshot T3 file knowledge is eligible")
        groups[str(PurePosixPath(path).parent)].append(node)
    controls={p:python_control_anchors(p,_decode(tree.store.read_raw(snapshot_id,p))) for p in files}
    totals=defaultdict(int)
    for path in inventory:
        totals[str(PurePosixPath(path).parent)]+=1
    calls=SemanticCalls(llm,tree.path,max_calls=max_calls,identity=identity,
                        num_ctx=budget.num_ctx)

    def compose(kind,name,children,paths,total):
        paths=sorted(paths)
        child_ids=[n["node_id"] for n in children]
        scope={"kind":kind,"name":name,"learned_files":len(paths),
               "snapshot_files":total,"paths":paths}
        prefix=f"Scope: {len(paths)}/{total} source files in {name}. "
        items=[f"Child {n.get('path') or n['name']}: {n['summary']}" for n in children]
        # New snapshots get new nodes. Model output for unchanged source and
        # unchanged child summaries can be reused without mixing citations.
        input_key=digest({"schema":AGGREGATE_SCHEMA,"model":identity,
                          "context":budget.num_ctx,"output":budget.num_predict,
                          "count":budget.kind,"safety":budget.safety_tokens,
                          "scope":scope,"hashes":[(p,inventory[p]) for p in paths],
                          "items":items})
        node_id="aggregate:"+str(snapshot_id)+":"+digest([input_key,child_ids])[:40]
        with closing(sqlite3.connect(tree.path)) as con:
            con.row_factory=sqlite3.Row
            existing=con.execute("SELECT * FROM knowledge_tree_nodes WHERE node_id=?",
                                 (node_id,)).fetchone()
        if existing:
            links = {child["node_id"] for child in tree.children(node_id)}
            expected = {(path,1,files[path]["end_line"],"") for path in paths}
            actual = {(r["path"],r["start_line"],r["end_line"],r["index_entry_id"])
                      for r in tree.source_refs(node_id)}
            if (existing["snapshot_id"] != snapshot_id or existing["node_kind"] != kind
                    or existing["trust_tier"] != "T3" or existing["status"] != "source_bound"
                    or not existing["summary"].strip()
                    or links != set(child_ids) or actual != expected):
                return {"scope":scope,"complete":False,"reason":"invalid-aggregate-evidence"}
            return {**dict(existing),"name":name,"scope":scope,"reused":True}
        try:
            calls.scope=input_key
            if len(children)==1:
                # Identical source scope does not require another AI pass.
                summary=children[0]["summary"]
            else:
                anchors=tuple(a for p in paths for a in controls[p])
                context=(f"{kind} {name}, {len(paths)} of {total} source files. "
                    "Integrate cross-child calls, data/control flow and responsibilities in a short paragraph. "
                    "Do not repeat the child-by-child summaries or invent file names/line ranges. "
                    "Distinguish unknown relationships; do not imply unlearned files were examined")
                summary=summarize_unit(calls,budget,items,context=context,limit=3000-len(prefix))
                flagged=ambiguous_control_targets(summary,anchors)
                if flagged:
                    facts=[a.syntax for a in anchors if set(a.targets)&set(flagged)][:2]
                    summary=summarize_unit(calls,budget,items,
                        context=context+". Previous response replaced an explicit branch with vague uncertainty. "
                        "Retain source conditional assignment(s): "+"; ".join(facts),
                        limit=3000-len(prefix))
                    if ambiguous_control_targets(summary,anchors):
                        raise ValueError("Aggregate has unsupported control uncertainty")
                summary=add_source_controls(summary,anchors,3000-len(prefix))
            summary=prefix+summary
            if len(summary)>3000:
                raise ValueError("Aggregate exceeds summary storage limit")
            refs={}
            for child in children:
                for ev in tree.source_refs(child["node_id"]):
                    refs[(ev["path"],ev["start_line"],ev["end_line"],ev["index_entry_id"])]=ev
            tree.add_node(node_id=node_id,snapshot_id=snapshot_id,node_kind=kind,
                trust_tier="T3",status="source_bound",summary=summary,
                evidence=list(refs.values()),linked_child_ids=child_ids)
            return {"node_id":node_id,"snapshot_id":snapshot_id,"node_kind":kind,
                    "trust_tier":"T3","status":"source_bound","name":name,"path":None,
                    "summary":summary,"scope":scope,"reused":False}
        except (ValueError,TypeError,RuntimeError) as exc:
            return {"scope":scope,"complete":False,"reason":str(exc)[:200]}

    for name,children in sorted(groups.items()):
        result["modules"][name]=compose("module",name,children,
                                        [n["path"] for n in children],totals[name])
    modules=list(result["modules"].values())
    if all(n.get("node_id") for n in modules):
        result["project"]=compose("project","repository",modules,list(files),len(inventory))
    else:
        result["project"]={"complete":False,"reason":"incomplete-module-aggregation",
                           "learned_files":len(files),"snapshot_files":len(inventory)}
    result.update(llm_calls=calls.calls,cache_hits=calls.cache_hits,
                  modules_completed=sum(bool(n.get("node_id")) for n in modules),
                  project_completed=bool(result["project"].get("node_id")))
    return result
