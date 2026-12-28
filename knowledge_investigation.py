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

from language_registry import physical_lines, SOURCE_EXTENSIONS
from codebase import Repo
from repository_knowledge_tree import RepositoryKnowledgeTree
from source_versions import _decode
from knowledge_semantics import search_staged_paths
from context_inference import distinct_windows

STOP={"what","where","when","which","does","how","with","from","that","this",
      "code","source","file","function","method","return","the","and","for",
      "are","can","is","of","to","in","a","an","it","on"}


def _words(text):
    text=re.sub(r"([a-z0-9])([A-Z])",r"\1 \2",str(text))
    terms=set(re.findall(r"[^\W_]+",text.casefold()))-STOP
    # Keep exact identifiers and add conservative plural variants for common
    # code vocabulary (not a general stemmer).
    terms.update(t[:-1] for t in tuple(terms) if t in
                 {"credentials","agents","tasks","sessions","responses","results","workers","loops"})
    return terms


def _summary_words(text):
    # Paths and coordinates are provenance, not natural-language facts.
    # Otherwise a question mentioning "worker" can rank a blank segment
    # solely because its summary repeats the long worker.py path.
    text=re.sub(r"[\w./\\-]+\.[A-Za-z0-9]+(?::\d+(?:-\d+)?)?",
                lambda m: " " if ":" in m.group(0) or
                Path(m.group(0)).suffix.lower() in SOURCE_EXTENSIONS else m.group(0), str(text))
    return _words(text)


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


def _rank_file(tree, root, lines, terms, semantic_segments=()):
    """Exhaustively inspect all descendant segment ranges, not only a top FTS hit."""
    nodes=list(_descendants(tree,root))
    segments=[n for n in nodes if n["node_kind"]=="segment"]
    segments.extend(semantic_segments)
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
        summary_hits=len(terms & _summary_words(node.get("summary","")))
        # Inherited function-group summaries are hints for descendant segments.
        parent=by_id.get(node.get('parent_id'))
        if parent and parent["node_kind"]!="file":
            summary_hits+=len(terms & _summary_words(parent.get("summary","")))
        starts=set(range(lo,hi+1,36))
        # A short non-overlapping tail avoids losing final return/dict lines
        # when the ordinary overlapping window is suppressed by P1.5.
        starts.update(range(lo+48,hi+1,48))
        for start in sorted(starts):
            end=min(hi,start+47)
            if not any(line.strip() for line in lines[start-1:end]):
                continue
            matched=[(len(terms & _words(lines[n-1])),n) for n in range(start,end+1)]
            raw_hits=len(terms & _words("\n".join(lines[start-1:end])))
            best=max((v for v,_ in matched),default=0)
            if not raw_hits and not summary_hits:
                continue
            ranked.append((4*raw_hits+2*best+summary_hits,
                           {"path":root["path"],"start_line":start,"end_line":end,
                            "origin":"hierarchical-segment",
                            "node_id":node["node_id"]}))
    ranked.sort(key=lambda pair:(-pair[0],pair[1]["start_line"],pair[1]["end_line"]))
    return [x for _,x in ranked],len(segments)


def semantic_anchor_windows(path, lines, nodes, terms):
    """Trace relevant T3 statements back to bounded current-source regions.

    Summary coordinates are navigation hints only, not evidence. A coordinate
    outside the node's source range is discarded. Missing coordinates do not
    suppress the original hierarchy and raw-source retrieval.
    """
    ranked=[]
    best={}
    exact=re.compile(r"(?<![\w./\\-])"+re.escape(path)+r":(\d+)(?!\d)")
    local=re.compile(r"(?i)\b(?:line|lines|L)\s*(\d+)\b")
    for node in nodes:
        lo,hi=node.get("start_line"),node.get("end_line")
        if type(lo) is not int or type(hi) is not int or not 1<=lo<=hi<=len(lines):
            continue
        if node.get("path")!=path:
            continue
        for statement in re.split(r"[\n;]+|(?<=[.!?])\s+",str(node.get("summary") or "")):
            overlap=len(terms & _summary_words(statement))
            if not overlap:
                continue
            numbers=[int(m.group(1)) for m in exact.finditer(statement)]
            # Bare line references are accepted only inside the node's own
            # range, and never in a statement that mentions another file.
            if not re.search(r"[\w./\\-]+\.[A-Za-z0-9]+:\d+",statement):
                numbers.extend(int(m.group(1)) for m in local.finditer(statement))
            for number in numbers:
                if not lo<=number<=hi:
                    continue
                start=max(lo,number-16)
                end=min(hi,start+47)
                if not any(line.strip() for line in lines[start-1:end]):
                    continue
                score=(-overlap,hi-lo,start,end)
                if (start,end) not in best or score<best[(start,end)]:
                    best[(start,end)]=score
    ranked=sorted(best.values())
    return [{"path":path,"start_line":start,"end_line":end,
             "origin":"hierarchical-semantic-anchor"}
            for _,_,start,end in ranked]


def enrich_candidate_knowledge(tree, sid, paths, llm, max_calls):
    """Progressively construct whole-file T3 in the existing version database.

    Never consume more than the caller's reserved sub-budget. Incomplete
    semantic construction leaves the ordinary source retrieval path available.
    A file's strict revision is preferred only after its manifest is complete.
    """
    from hierarchical_knowledge import build_snapshot_tree, _safe_id
    from knowledge_semantics import model_identity, SCHEMA
    from semantic_hierarchy import audit_file
    from model_context_budget import ModelContextBudget
    from context_inference import estimate
    from semantic_retrieval import source_file_role
    from local_workflow import digest
    result={"enabled":llm is not None,"max_calls":max_calls,"llm_calls":0,
            "cache_hits":0,"files":{},"complete_files":0}
    preferred={}
    if llm is None:
        return preferred,result
    identity=model_identity(llm)
    if not identity:
        result["reason"]="installed-model-digest-unavailable"
        return preferred,result
    result["model_identity"]=identity
    ctx=getattr(llm,"num_ctx",2048)
    output=min(180,max(64,ctx//5))
    class SemanticBudget(ModelContextBudget):
        @property
        def kind(self):
            return "heuristic-utf8-bytes-div2-with-overflow-bisection"
    budget=SemanticBudget(num_ctx=ctx,num_predict=output,
                          safety_tokens=min(192,ctx//8),token_counter=estimate)
    max_lines=96
    # Learn implementation before supporting examples at equal scope. This
    # is only construction order, not a change to the P1.5 source ranking.
    paths=sorted(dict.fromkeys(paths),key=lambda p:source_file_role(p)!="implementation")
    requested=set(paths)
    aggregate_roots={}
    with closing(sqlite3.connect(tree.path)) as conn:
        # Previously learned files are eligible for aggregation even if a
        # different question no longer retrieves them. Never learn additional
        # files here: only resolve their exact active published revision.
        known=[p for (p,) in conn.execute("""SELECT DISTINCT path FROM knowledge_tree_nodes
            WHERE snapshot_id=? AND node_kind='file' AND trust_tier='T3'
            ORDER BY path""",(sid,)) if p and p not in requested]
        for path in paths+known:
            raw_row=conn.execute("SELECT sha256 FROM snapshot_files WHERE snapshot_id=? AND path=?",
                                 (sid,path)).fetchone()
            if raw_row is None:
                if path in requested:
                    result["files"][path]={"semantic_complete":False,"reason":"outside-snapshot"}
                continue
            entries=conn.execute("""SELECT entry_id,kind,name,start_line,end_line FROM source_index_entries
                                  WHERE snapshot_id=? AND path=? ORDER BY entry_id""",(sid,path)).fetchall()
            revision="auto-t3-"+digest({"schema":SCHEMA,"path":path,"model":identity,
                        "context":ctx,"output":output,"safety":budget.safety_tokens,
                        "max_lines":max_lines,"count_kind":budget.kind,"entries":entries})[:32]
            key=_safe_id(revision)
            node_id=f"k:{sid}:{key}:file:"+_safe_id(path)
            manifest_table=conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_tree_revisions'").fetchone()
            published=manifest_table and conn.execute(
                "SELECT complete FROM knowledge_tree_revisions WHERE snapshot_id=? AND revision_key=?",
                (sid,key)).fetchone()
            # Refresh queries in autocommit after builder writes.
            if published and published[0]==1:
                try:
                    recorded = tree.store.read_matching(sid,path)
                    audit = audit_file(conn,sid,key,path,len(physical_lines(_decode(recorded))))
                except (ValueError,OSError,KeyError,sqlite3.Error) as exc:
                    result.setdefault("invalid_revisions",{})[path] = str(exc)[:240]
                    if path in requested:
                        result["files"][path]={"semantic_complete":False,"reason":str(exc)[:240]}
                    continue
                conn.row_factory=sqlite3.Row
                row=conn.execute("SELECT * FROM knowledge_tree_nodes WHERE node_id=? AND trust_tier='T3'",(node_id,)).fetchone()
                conn.row_factory=None
                if row:
                    aggregate_roots[path]=dict(row)
                    if path not in requested:
                        continue
                    preferred[path]=dict(row)
                    result["files"][path]={"semantic_complete":True,"revision":revision,
                        "source_lines_total":row["end_line"],"source_lines_semantic":row["end_line"],
                        "llm_calls":0,"semantic_cache_hits":0,"reused_tree":True,"tree_audit":audit}
                    result["complete_files"]+=1
                    continue
            if path not in requested:
                continue
            remaining=max_calls-result["llm_calls"]
            if remaining<=0:
                result["files"][path]={"semantic_complete":False,"revision":revision,"reason":"semantic-sub-budget"}
                continue
            before=getattr(llm,"calls_used",0)
            try:
                recorded=tree.store.read_matching(sid,path)
                if not physical_lines(_decode(recorded)):
                    result["files"][path]={"semantic_complete":False,"reason":"empty-source"}
                    continue
                built=build_snapshot_tree(tree.store.repo,sid,version_db=tree.path,
                     revision=revision,max_lines=max_lines,paths=[path],llm=llm,
                     context_budget=budget,max_llm_calls=remaining,model_identity=identity,
                     require_complete=True)
                result["llm_calls"]+=built["llm_calls"]
                result["cache_hits"]+=built.get("semantic_cache_hits",0)
                result["files"][path]={k:built.get(k) for k in (
                    "semantic_complete","revision","source_lines_total","source_lines_semantic",
                    "semantic_segments","semantic_incomplete_units","llm_calls","semantic_cache_hits",
                    "semantic_group_nodes","semantic_reduction_nodes","semantic_fragments",
                    "semantic_overflow_splits")}
                if built["semantic_complete"]:
                    current=tree.store.read_matching(sid,path)
                    result["files"][path]["tree_audit"]=audit_file(
                        conn,sid,key,path,len(physical_lines(_decode(current))))
                    conn.row_factory=sqlite3.Row
                    row=conn.execute("SELECT * FROM knowledge_tree_nodes WHERE node_id=? AND trust_tier='T3'",(node_id,)).fetchone()
                    conn.row_factory=None
                    if row:
                        preferred[path]=dict(row)
                        aggregate_roots[path]=dict(row)
                        result["complete_files"]+=1
            except (ValueError,TypeError,RuntimeError,OSError,KeyError,sqlite3.Error) as exc:
                # This is knowledge enrichment, not the source-evidence
                # investigation itself. Report incomplete construction separately.
                actual=max(0,getattr(llm,"calls_used",before)-before)
                result["llm_calls"]+=max(0,actual-result["files"].get(path,{}).get("llm_calls",0))
                result["files"][path]={"semantic_complete":False,"revision":revision,"reason":str(exc)[:240]}
    from knowledge_aggregation import compose_knowledge
    before=getattr(llm,"calls_used",0)
    result["file_llm_calls"]=result["llm_calls"]
    try:
        aggregate=compose_knowledge(tree,sid,aggregate_roots,llm,budget,identity,
                                    max(0,max_calls-result["llm_calls"]))
        result["aggregation"]=aggregate
        result["llm_calls"]+=aggregate["llm_calls"]
        result["cache_hits"]+=aggregate["cache_hits"]
    except (ValueError,TypeError,RuntimeError,OSError,sqlite3.Error) as exc:
        result["llm_calls"]+=max(0,getattr(llm,"calls_used",before)-before)
        result["aggregation"]={"error":str(exc)[:200],"project_completed":False}
    return preferred,result


def knowledge_navigation(repo: Repo, question: str, *,
                         snapshot_id: int | None = None,
                         version_db: str | Path | None = None,
                         max_hits: int = 8,
                         candidate_paths=None, per_file=3, candidate_queries=None,
                         semantic_llm=None, semantic_max_calls=0) -> dict:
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
    integrated_dependencies=[]
    for node in matches:
        if node.get("path"):
            extra.append(node["path"])
        elif node["node_kind"] in ("project","module"):
            children=[child for child in _descendants(tree,node)
                      if child["node_kind"]=="file" and child.get("path")]
            for child in children:
                if terms & _summary_words(child["summary"]):
                    extra.append(child["path"])
            # A small, published integrated scope may connect facts across
            # files with different vocabulary (e.g. combine -> sum/max).
            # Keep direct lexical leads first; use only the existing four
            # global slots; never expand a large aggregate wholesale.
            scope={child["path"] for child in children
                   if child["snapshot_id"]==sid and child["trust_tier"]=="T3"
                   and child["status"]=="source_bound"}
            if (node["node_id"].startswith("aggregate:") and node["trust_tier"]=="T3"
                    and node["status"]=="source_bound" and terms & _summary_words(node["summary"])
                    and 2<=len(scope)<=4):
                integrated_dependencies.extend(sorted(scope))
    # FTS ranks individual segments, so a relevant published aggregate can
    # fall out of the top eight even when a seed file belongs to its scope.
    # Find small current-snapshot aggregates through their evidence edges,
    # independent of FTS ranking. Do not scan descendants of large scopes.
    if paths:
        with closing(sqlite3.connect(tree.path)) as con:
            con.row_factory=sqlite3.Row
            seed_slots=",".join("?" for _ in paths)
            aggregates=con.execute("""SELECT n.* FROM knowledge_tree_nodes n
                WHERE n.snapshot_id=? AND n.node_kind IN ('project','module')
                  AND n.trust_tier='T3' AND n.status='source_bound'
                  AND n.node_id LIKE 'aggregate:%'
                  AND EXISTS (SELECT 1 FROM knowledge_evidence e WHERE e.node_id=n.node_id
                              AND e.path IN ("""+seed_slots+"""))
                  AND (SELECT COUNT(DISTINCT e.path) FROM knowledge_evidence e
                       WHERE e.node_id=n.node_id) BETWEEN 2 AND 4
                ORDER BY n.rowid DESC LIMIT 32""", [sid,*paths]).fetchall()
        for aggregate in aggregates:
            if not (terms & _summary_words(aggregate["summary"])):
                continue
            scope={ev["path"] for ev in tree.source_refs(aggregate["node_id"])}
            children={child["path"] for child in _descendants(tree,dict(aggregate))
                      if child["node_kind"]=="file" and child.get("path")
                      and child["snapshot_id"]==sid and child["trust_tier"]=="T3"
                      and child["status"]=="source_bound"}
            if scope==children and 2<=len(scope)<=4:
                integrated_dependencies.extend(sorted(scope))
    # Keep the four potential global-tree leads that existed with the old
    # eight-file scope, even when four planner-derived files are also present.
    # Existing T1/T3 tree matches and completed leaves of unfinished files
    # share the existing four global lead slots. No larger investigation cap.
    ordinary=[p for p in dict.fromkeys(extra) if p not in paths]
    staged_leads=search_staged_paths(tree.path,sid,terms,limit=4,exclude=paths)
    combined=[]
    for i in range(max(len(ordinary),len(staged_leads))):
        if i<len(staged_leads):
            combined.append(staged_leads[i])
        if i<len(ordinary):
            combined.append(ordinary[i])
    # Historical A knowledge is a discovery hint for B, never B evidence.
    # Reserve no additional source windows. Interleave with current-tree
    # global leads only; the 12 source/planner candidates remain unchanged.
    historical=[]
    previous=None
    history_origins={}
    history_nodes={}
    if semantic_llm is not None:
        with closing(sqlite3.connect(tree.path)) as con:
            previous=con.execute("""SELECT MAX(snapshot_id) FROM knowledge_tree_nodes
                WHERE snapshot_id<? AND trust_tier='T3' AND status='source_bound'""",(sid,)).fetchone()[0]
            inventory={p for (p,) in con.execute("SELECT path FROM snapshot_files WHERE snapshot_id=?",(sid,))}
        # Explicit human reference choices can refer to a different (not
        # necessarily earlier) snapshot. They are still only discovery hints.
        reference_nodes=[]
        with closing(sqlite3.connect(tree.path)) as con:
            has_refs=con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_reference_events'").fetchone()
            if has_refs:
                con.row_factory=sqlite3.Row
                reference_nodes=[dict(row) for row in con.execute("""SELECT n.* FROM knowledge_reference_events e
                    JOIN knowledge_tree_nodes n ON n.node_id=e.node_id
                    WHERE e.id=(SELECT MAX(p.id) FROM knowledge_reference_events p WHERE p.subject_key=e.subject_key)
                      AND n.snapshot_id<>?""",(sid,))
                    if terms & _words((row["path"] or "")+" "+row["summary"])]
        old_matches=reference_nodes
        if previous is not None:
            old_matches+=tree.search_nodes(previous," ".join(sorted(terms)),limit=max_hits)
        if old_matches:
            for old in old_matches:
                if old.get("trust_tier")!="T3" or old.get("status")!="source_bound":
                    continue
                if old.get("path"):
                    leads=[old]
                else:
                    leads=[child for child in _descendants(tree,old)
                           if child["node_kind"]=="file" and child.get("path")
                           and terms & _words(child.get("summary",""))]
                for lead in leads:
                    path=lead["path"]
                    if path in inventory:
                        history_nodes.setdefault(path,[]).append(lead)
                        if path not in paths and path not in historical:
                            historical.append(path)
                            history_origins[path]=lead["snapshot_id"]
    interleaved=[]
    for i in range(max(len(combined),len(historical))):
        if i<len(combined):
            interleaved.append(combined[i])
        if i<len(historical):
            interleaved.append(historical[i])
    global_leads=list(dict.fromkeys(interleaved+
                 [p for p in integrated_dependencies if p not in paths]))[:4]
    paths+=global_leads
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
    preferred,semantic_construction=enrich_candidate_knowledge(
        tree,sid,paths,semantic_llm,semantic_max_calls)
    roots.update(preferred)
    # Also support explicitly imported segment nodes with no parent file.
    for node in matches:
        path=node.get("path")
        if path and path not in roots:
            roots[path]=node
    scored=[]
    scanned={}
    safe=[]
    semantic_hints=[]
    from knowledge_semantics import staged_segments
    for path in paths:
        root=roots.get(path)
        if root is None:
            continue
        try:
            recorded=tree.store.read_matching(sid,path)
            lines=physical_lines(_decode(recorded))
            # Planner search terms are supplemental navigation hints scoped to
            # the file they discovered; do not replace the original question.
            hint=candidate_queries.get(path)
            scoped_terms=terms | (_words(hint[:70]) if isinstance(hint,str) else set())
            construction=semantic_construction["files"].get(path,{})
            revision=construction.get("revision")
            staged=staged_segments(tree.path,sid,revision,path) if revision and path not in preferred else []
            ranked,count=_rank_file(tree,root,lines,scoped_terms,staged)
            # A completed file and its descendants, or completed staged
            # segments of an unfinished file, are available for reasoning.
            # Only current snapshot and current semantic revision qualify.
            learned=([n for n in _descendants(tree,preferred[path])
                      if n["trust_tier"]=="T3"] if path in preferred else staged)
            for n in learned:
                if not n.get("summary") or not n.get("path"):
                    continue
                semantic_hints.append({k:n.get(k) for k in
                    ("node_id","path","start_line","end_line","summary","node_kind")})
            if staged:
                construction["staged_segments"]=len(staged)
                construction["source_lines_semantic"]=sum(n["end_line"]-n["start_line"]+1 for n in staged)
            anchors=semantic_anchor_windows(path,lines,learned,scoped_terms)
            # Historical summary matches may have no literal term in B.
            # Map only their actual old source ranges to new candidate ranges;
            # never pass A source or A citations to current inference.
            history_windows=[]
            from historical_feedback import map_source_range
            for old in history_nodes.get(path,[]):
                if len(history_windows)>=per_file:
                    break
                a_lines=physical_lines(_decode(tree.store.read_raw(old["snapshot_id"],path)))
                lo,hi=old.get("start_line"),old.get("end_line")
                if type(lo) is not int or type(hi) is not int:
                    continue
                if hi-lo+1<=48:
                    old_windows=[{"start_line":lo,"end_line":hi}]
                else:
                    old_windows=semantic_anchor_windows(path,a_lines,[old],scoped_terms)
                    if not old_windows:
                        old_windows,_=_rank_file(tree,old,a_lines,scoped_terms)
                for w in old_windows[:per_file]:
                    mapped=map_source_range(a_lines,lines,w["start_line"],w["end_line"])
                    if mapped:
                        start,end=mapped
                        for n in range(start,end+1,48):
                            history_windows.append({"path":path,"start_line":n,"end_line":min(end,n+47),
                                                    "origin":"historical-range-mapped-to-current"})
                            if len(history_windows)>=per_file:
                                break
                    if len(history_windows)>=per_file:
                        break
            # When a short dependency was reached via an integrated scope,
            # its implementation may have no literal question terms. Read it
            # in one existing window rather than dropping the dependency.
            if not anchors and not ranked and (path in integrated_dependencies or path in preferred) and 0<len(lines)<=48 and any(l.strip() for l in lines):
                ranked=[{"path":path,"start_line":1,"end_line":len(lines),
                         "origin":"integrated-dependency" if path in integrated_dependencies else "learned-short-source"}]
            scoped=distinct_windows(anchors,history_windows+ranked,per_file=per_file,max_windows=per_file)
            scored.extend(scoped)
            scanned[path]={"lines":len(lines),"segments_scanned":count,
                           "root_tier":root["trust_tier"],"windows_selected":len(scoped),
                           "planner_query_used":bool(isinstance(hint,str) and hint.strip()),
                           "semantic_hint_nodes":len(learned),
                           "semantic_anchor_windows":sum(w.get("origin")=="hierarchical-semantic-anchor" for w in scoped),
                           "historical_mapped_windows":sum(w.get("origin")=="historical-range-mapped-to-current" for w in scoped)}
            safe.append({k:root[k] for k in ("node_id","parent_id","node_kind","trust_tier",
                        "status","summary","path","start_line","end_line")})
        except (OSError,ValueError,KeyError,sqlite3.Error) as exc:
            diagnostics.append({"path":path,"error":str(exc)[:160]})
    # The integrated hierarchy provides cross-file hypotheses, not citations.
    # Carry only current, published aggregate nodes. Actual source visibility
    # is checked again by the map/reduce inference stage before using a hint.
    aggregation=semantic_construction.get("aggregation") or {}
    aggregate_hints=[]
    for node in [*(aggregation.get("modules") or {}).values(),aggregation.get("project")]:
        if not isinstance(node,dict) or node.get("snapshot_id")!=sid:
            continue
        if node.get("trust_tier")!="T3" or node.get("status")!="source_bound":
            continue
        linked_paths=sorted({ev["path"] for ev in tree.source_refs(node["node_id"])})
        if len(linked_paths)<2:
            continue
        if set(linked_paths)!=set((node.get("scope") or {}).get("paths") or []):
            continue
        aggregate_hints.append({"node_id":node["node_id"],"node_kind":node["node_kind"],
            "summary":node["summary"],"paths":linked_paths,"snapshot_id":sid,
            "scope":node["scope"],"navigation_only":True})
    windows=distinct_windows([],scored,per_file=per_file,max_windows=48)
    actions=[{"tool":"read_source","path":w["path"],
              "start_line":w["start_line"],"end_line":w["end_line"]} for w in windows]
    for node in safe:
        node.update(navigation_only=True,verified_semantic_claim=False,read_source_available=True)
    return {"snapshot_id":sid,"nodes":safe,"source_read_actions":actions,
            "windows":windows,"files_scanned":scanned,"diagnostics":diagnostics,
            "semantic_construction":semantic_construction,
            "semantic_hints":semantic_hints,
            "aggregate_hints":aggregate_hints,
            "staged_knowledge_leads":[p for p in global_leads if p in staged_leads],
            "historical_knowledge_leads":{"source_snapshot":previous,"paths":[p for p in global_leads if p in historical],
                                          "origins":{p:history_origins[p] for p in global_leads if p in history_origins},
                                          "navigation_only":True},
            "citations":[],"fallback_required":not bool(actions),
            "note":"Descendant summaries and raw lexical matches guide source selection; "
                   "only current source read by inference is evidence."}
