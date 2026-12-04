"""Hierarchical navigation over the current source snapshot (no citations).

Reuse existing summaries, build missing candidate-file trees on demand, and
score every descendant segment in each scoped file. Do not treat a file or
module summary as a request to read its first 40 lines.
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import closing
from pathlib import Path
import hashlib
import re
import sqlite3

from codebase import Repo
from repository_knowledge_tree import RepositoryKnowledgeTree
from source_versions import _decode
from context_inference import distinct_windows

STOP={"what","where","when","which","does","how","with","from","that","this",
      "code","source","file","function","method","return","the","and","for",
      "are","can","is","of","to","in","a","an","it","on"}


def _words(text):
    text=re.sub(r"([a-z0-9])([A-Z])",r"\1 \2",str(text))
    return set(re.findall(r"[^\W_]+",text.casefold()))-STOP


def _file_roots(tree, sid, paths):
    if not paths:
        return {}
    with closing(sqlite3.connect(tree.path)) as conn:
        conn.row_factory=sqlite3.Row
        rows=conn.execute(
            "SELECT * FROM knowledge_tree_nodes WHERE snapshot_id=? "
            "AND node_kind='file' AND path IN ("+
            ",".join("?" for _ in paths)+") "
            "ORDER BY CASE trust_tier WHEN 'T3' THEN 0 ELSE 1 END,node_id",
            [sid,*paths]).fetchall()
    roots={}
    for row in rows:
        roots.setdefault(row["path"],dict(row))
    return roots


def _descendants(tree, root):
    stack=[root];seen=set()
    while stack:
        node=stack.pop()
        if node["node_id"] in seen:
            continue
        seen.add(node["node_id"])
        yield node
        stack.extend(reversed(tree.children(node["node_id"])))


def _rank_file(tree, root, lines, terms):
    """Exhaustively inspect all descendant segment ranges, not only a top FTS hit."""
    nodes=list(_descendants(tree,root))
    segments=[n for n in nodes if n["node_kind"]=="segment"]
    # A manually imported node may not have children. Partition its range
    # instead of always selecting its first lines.
    if not segments:
        segments=[root]
    ranked=[]
    by_id={n['node_id']:n for n in nodes}
    for node in segments:
        lo,hi=node["start_line"],node["end_line"]
        if type(lo) is not int or type(hi) is not int:
            continue
        lo=max(1,lo);hi=min(len(lines),hi)
        summary_hits=len(terms & _words(node.get("summary","")))
        # Inherited function-group summaries are hints for descendant segments.
        parent=by_id.get(node.get('parent_id'))
        if parent and parent["node_kind"]!="file":
            summary_hits+=len(terms & _words(parent.get("summary","")))
        for start in range(lo,hi+1,36):
            end=min(hi,start+47)
            matched=[(len(terms & _words(lines[n-1])),n) for n in range(start,end+1)]
            raw_hits=len(terms & _words("\n".join(lines[start-1:end])))
            best=max((v for v,_ in matched),default=0)
            if not raw_hits and not summary_hits:
                continue
            ranked.append((4*raw_hits+2*best+summary_hits,
                           {"path":root["path"],"start_line":start,"end_line":end,
                            "origin":"hierarchical-segment",
                            "node_id":node["node_id"]}))
            if end==hi:
                break
    ranked.sort(key=lambda pair:(-pair[0],pair[1]["start_line"],pair[1]["end_line"]))
    return [x for _,x in ranked],len(segments)


def knowledge_navigation(repo: Repo, question: str, *,
                         snapshot_id: int | None = None,
                         version_db: str | Path | None = None,
                         max_hits: int = 8,
                         candidate_paths=None, per_file=3, candidate_queries=None) -> dict:
    tree=RepositoryKnowledgeTree(repo,version_db)
    sid=snapshot_id if snapshot_id is not None else tree.store.capture()
    diagnostics=[]
    terms=_words(question)
    candidate_queries=candidate_queries if isinstance(candidate_queries,dict) else {}
    matches=tree.search_nodes(sid,question,limit=max_hits)
    paths=list(dict.fromkeys(p for p in (candidate_paths or ()) if isinstance(p,str)))[:12]
    # Global high-level matches can discover additional file scopes; do not
    # displace the original candidate ranking or expand the whole project.
    extra=[]
    for node in matches:
        if node.get("path"):
            extra.append(node["path"])
        elif node["node_kind"] in ("project","module"):
            for child in _descendants(tree,node):
                if child["node_kind"]=="file" and terms & _words(child["summary"]):
                    extra.append(child["path"])
    # Keep the four potential global-tree leads that existed with the old
    # eight-file scope, even when four planner-derived files are also present.
    paths+= [p for p in dict.fromkeys(extra) if p not in paths][:4]
    # Reuse existing immutable revisions. For a new candidate file, build
    # full-line T1 structure now, without pretending a T1 node is AI summary.
    roots=_file_roots(tree,sid,paths)
    missing=[p for p in paths if p not in roots]
    if candidate_paths is not None and missing:
        eligible=[]
        for path in missing:
            try:
                tree.store.read_raw(sid,path)
                eligible.append(path)
            except (OSError,ValueError,KeyError) as exc:
                diagnostics.append({"path":path,"error":str(exc)[:160]})
        if eligible:
            # Link source partitions to the real symbol index when available.
            # Archive once per immutable snapshot; never fabricate a symbol.
            index=getattr(repo,"intelligence_db",None)
            if index is not None and Path(index).is_file():
                try:
                    with closing(sqlite3.connect(tree.path)) as con:
                        table=con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='archived_intelligence'").fetchone()
                        archived=table and con.execute("SELECT 1 FROM archived_intelligence WHERE snapshot_id=?",(sid,)).fetchone()
                    if not archived:
                        from versioned_intelligence import archive_intelligence
                        archived_result=archive_intelligence(repo,index,version_db=tree.store.db_path)
                        if archived_result["snapshot_id"]!=sid:
                            raise ValueError("Source snapshot changed during symbol archival")
                except (OSError,ValueError,RuntimeError,sqlite3.Error) as exc:
                    diagnostics.append({"stage":"symbol-index-archive","error":str(exc)[:160]})
            from hierarchical_knowledge import build_snapshot_tree
            revision="auto-t1-v2-"+hashlib.sha256("\n".join(sorted(eligible)).encode()).hexdigest()[:16]
            try:
                build_snapshot_tree(repo,sid,version_db=tree.store.db_path,
                                    revision=revision,paths=eligible)
            except (OSError,ValueError,RuntimeError,sqlite3.Error) as exc:
                diagnostics.append({"stage":"tree-build","error":str(exc)[:160]})
            roots=_file_roots(tree,sid,paths)
    # Also support explicitly imported segment nodes with no parent file.
    for node in matches:
        path=node.get("path")
        if path and path not in roots:
            roots[path]=node
    scored=[]
    scanned={}
    safe=[]
    for path in paths:
        root=roots.get(path)
        if root is None:
            continue
        try:
            recorded=tree.store.read_raw(sid,path)
            live=repo._safe(path).read_bytes()
            if hashlib.sha256(recorded).digest()!=hashlib.sha256(live).digest():
                raise ValueError("Snapshot/current source mismatch")
            lines=_decode(recorded).splitlines()
            # Planner search terms are supplemental navigation hints scoped to
            # the file they discovered; do not replace the original question.
            hint=candidate_queries.get(path)
            scoped_terms=terms | (_words(hint[:70]) if isinstance(hint,str) else set())
            ranked,count=_rank_file(tree,root,lines,scoped_terms)
            scoped=distinct_windows([],ranked,per_file=per_file,max_windows=per_file)
            scored.extend(scoped)
            scanned[path]={"lines":len(lines),"segments_scanned":count,
                           "root_tier":root["trust_tier"],"windows_selected":len(scoped),
                           "planner_query_used":bool(isinstance(hint,str) and hint.strip())}
            safe.append({k:root[k] for k in ("node_id","parent_id","node_kind","trust_tier",
                        "status","summary","path","start_line","end_line")})
        except (OSError,ValueError,KeyError,sqlite3.Error) as exc:
            diagnostics.append({"path":path,"error":str(exc)[:160]})
    windows=distinct_windows([],scored,per_file=per_file,max_windows=48)
    actions=[{"tool":"read_source","path":w["path"],
              "start_line":w["start_line"],"end_line":w["end_line"]} for w in windows]
    for node in safe:
        node.update(navigation_only=True,verified_semantic_claim=False,read_source_available=True)
    return {"snapshot_id":sid,"nodes":safe,"source_read_actions":actions,
            "windows":windows,"files_scanned":scanned,"diagnostics":diagnostics,
            "citations":[],"fallback_required":not bool(actions),
            "note":"Descendant summaries and raw lexical matches guide source selection; "
                   "only current source read by inference is evidence."}
