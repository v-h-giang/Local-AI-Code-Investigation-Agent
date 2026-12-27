"""Bottom-up, source-bound knowledge tree generation (off by default).

Build one immutable tree revision for a recorded source snapshot. Layer order is
segment -> group/function -> file -> directory module -> project. Actual source ranges are stored
with every source-scoped node. An optional local LLM creates T3 suggestions,
never verified claims. Without a model, deterministic T1 navigation summaries
are generated without pretending they are semantic explanations.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import re
from pathlib import Path
import sqlite3

from language_registry import physical_lines
from codebase import Repo
from model_context_budget import ModelContextBudget
from repository_knowledge_tree import RepositoryKnowledgeTree
from source_partitions import partition_snapshot, semantic_snapshot_structure, documentation_only_identifiers
from source_versions import _decode
from knowledge_semantics import SemanticCalls, summarize_unit, stage_segment, SCHEMA
from local_workflow import digest
from semantic_hierarchy import summarize_file
from source_control_anchors import python_control_anchors, within, ambiguous_control_targets, add_source_controls


def _safe_id(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]


def _excerpt(text: str, limit: int) -> str:
    # Preserve complete lines; never slice off citations or a source token.
    kept=[]
    for row in text.splitlines():
        test="\n".join(kept+[row])
        if len(test)>limit:
            break
        kept.append(row)
    return "\n".join(kept)


def build_snapshot_tree(repo: Repo, snapshot_id: int, *,
                        version_db: str | Path | None = None,
                        revision: str = "deterministic-v1",
                        max_lines: int = 96,
                        max_nodes: int = 100000,
                        summary_chars: int = 3000,
                        llm=None,
                        context_budget: ModelContextBudget | None = None,
                        max_llm_calls: int = 0,
                        paths: list[str] | None = None,
                        model_identity: str | None = None,
                        require_complete: bool = False) -> dict:
    if (not isinstance(revision,str) or not revision.strip()
            or len(revision)>80 or not revision.replace("_","").replace("-","").isalnum()):
        raise ValueError("Invalid summary revision")
    if not 100 <= summary_chars <= 10000 or max_nodes < 1 or max_llm_calls < 0:
        raise ValueError("Invalid summary limits")
    if llm is not None and (context_budget is None or max_llm_calls < 1):
        raise ValueError("Local LLM requires explicit model budget and max calls")
    if require_complete and llm is None:
        raise ValueError('Complete semantic construction requires a model')
    tree=RepositoryKnowledgeTree(repo,version_db)
    store=tree.store
    with closing(sqlite3.connect(store.db_path)) as con:
        snapshot_rows=con.execute(
            "SELECT path FROM snapshot_files WHERE snapshot_id=? ORDER BY path",
            (snapshot_id,)).fetchall()
        if not con.execute(
                "SELECT 1 FROM source_snapshots WHERE id=?",(snapshot_id,)).fetchone():
            raise ValueError("Unknown source snapshot")
    all_files=[row[0] for row in snapshot_rows]
    if paths is not None:
        if (not isinstance(paths,list) or not paths
                or any(not isinstance(path,str) for path in paths)
                or not set(paths).issubset(all_files)):
            raise ValueError("Selected paths must exist in the source snapshot")
        files=sorted(set(paths))
    else:
        files=all_files
    partial=bool(paths is not None and len(files)!=len(all_files))
    # Validate max_nodes before writing to avoid partially populated tree.
    partitioned={}
    grouped={}
    with closing(sqlite3.connect(store.db_path)) as symbols_db:
        for path in files:
            if require_complete:
                partitioned[path],grouped[path]=semantic_snapshot_structure(
                    store,snapshot_id,path,max_lines=max_lines,budget=context_budget)
                continue
            partitioned[path]=partition_snapshot(store,snapshot_id,path,max_lines=max_lines)
            grouped[path]=[
                {"entry_id":entry,"kind":kind,"name":name,
                 "start_line":lo,"end_line":hi}
                for entry,kind,name,lo,hi in symbols_db.execute(
                    """SELECT entry_id,kind,name,start_line,end_line
                    FROM source_index_entries
                    WHERE snapshot_id=? AND path=? ORDER BY start_line,end_line""",
                    (snapshot_id,path))
                if kind in ("function","method","subroutine","class","program","interface")
                and partitioned[path]]
    modules=sorted({str(Path(path).parent).replace("\\","/") for path in files})
    total_nodes=(1+len(modules)+len(files)
                 +sum(len(x) for x in partitioned.values())
                 +sum(len(x) for x in grouped.values()))
    if total_nodes>max_nodes:
        raise ValueError("Tree exceeds max_nodes; nothing was written")
    revision_key=_safe_id(revision)
    prefix=f"k:{snapshot_id}:{revision_key}:"
    expected=(1+len(modules)+sum(bool(x) for x in partitioned.values())
              +sum(len(x) for x in partitioned.values())
              +sum(len(x) for x in grouped.values()))
    manifest_configuration={
        "source_files":files,"max_lines":max_lines,"summary_chars":summary_chars,
        "llm_enabled":llm is not None,"max_llm_calls":max_llm_calls,
        "model":str(getattr(llm,"model",type(llm).__name__)) if llm is not None else None,
        "num_ctx":context_budget.num_ctx if context_budget else None,
        "num_predict":context_budget.num_predict if context_budget else None,
    }
    # Keep the legacy deterministic T1 signature unchanged. Semantic revisions
    # explicitly identify the new no-prefix-loss algorithm and model digest.
    if llm is not None:
        manifest_configuration.update(semantic_schema=SCHEMA,model_identity=model_identity,
                                      require_complete=require_complete)
    if require_complete:
        # A completed immutable semantic revision is independent of how
        # many calls a later invocation is allowed to spend constructing it.
        manifest_configuration.pop("max_llm_calls")
        manifest_configuration["safety_tokens"]=context_budget.safety_tokens
        manifest_configuration["count_kind"]=context_budget.kind
        manifest_configuration["partitions"]=[
            (path,[(p.start_line,p.end_line,p.symbol_hints) for p in partitioned[path]],grouped[path])
            for path in files]
    signature=hashlib.sha256(json.dumps(
        manifest_configuration,sort_keys=True,ensure_ascii=False
        ).encode("utf-8")).hexdigest()
    with closing(sqlite3.connect(store.db_path)) as existing_db:
        existing_db.execute("""CREATE TABLE IF NOT EXISTS knowledge_tree_revisions (
            snapshot_id INTEGER NOT NULL REFERENCES source_snapshots(id),
            revision_key TEXT NOT NULL, signature TEXT NOT NULL,
            expected_nodes INTEGER NOT NULL, complete INTEGER NOT NULL,
            PRIMARY KEY(snapshot_id,revision_key))""")
        existing_db.commit()
        manifest=existing_db.execute("""SELECT signature,expected_nodes,complete
            FROM knowledge_tree_revisions WHERE snapshot_id=? AND revision_key=?""",
            (snapshot_id,revision_key)).fetchone()
        existing_nodes=existing_db.execute(
            "SELECT count(*) FROM knowledge_tree_nodes WHERE node_id GLOB ?",
            (prefix+"*",)).fetchone()[0]
    # Extra context-driven groups are known only after the model has returned
    # its child summaries. They are counted in the immutable published manifest.
    if manifest and require_complete and manifest[1] >= expected:
        expected = manifest[1]
        if expected > max_nodes:
            raise ValueError("Tree exceeds max_nodes; nothing was written")
    if manifest and (manifest[0]!=signature or manifest[1]!=expected):
        raise ValueError("Same revision cannot change scope, model or configuration")
    if manifest or existing_nodes:
        if (existing_nodes!=expected or not manifest or manifest[2]!=1):
            raise ValueError("A partial or uncommitted tree revision exists; use a new revision")
        return {"snapshot_id":snapshot_id,"revision":revision,
                "source_files":len(files),"source_segments":sum(len(x) for x in partitioned.values()),
                "nodes_total":expected,"source_coverage":"partial-selected-files" if partial else "full-within-snapshot",
                "total_snapshot_files":len(all_files),
                "summary_mode":"reused-existing-revision",
                "nodes_created":0,"nodes_reused":existing_nodes,"llm_calls":0,
                "llm_summaries":0,"semantic_cache_hits":0,
                "semantic_complete":bool(require_complete),
                "semantic_segments":sum(len(x) for x in partitioned.values()) if require_complete else None,
                "source_lines_total":sum(p.end_line-p.start_line+1 for parts in partitioned.values() for p in parts),
                "source_lines_semantic":sum(p.end_line-p.start_line+1 for parts in partitioned.values() for p in parts) if require_complete else None}
    counter={"nodes_created":0,"nodes_reused":0,"llm_calls":0,"llm_summaries":0,
             "semantic_cache_hits":0}
    semantic=SemanticCalls(llm,store.db_path,max_calls=max_llm_calls,
                           identity=model_identity,num_ctx=context_budget.num_ctx) if llm is not None else None
    incomplete=[]
    file_hashes={path:hashlib.sha256(store.read_raw(snapshot_id,path)).hexdigest() for path in files}

    controls_by_file={path:python_control_anchors(path,_decode(store.read_raw(snapshot_id,path)))
                      for path in files} if require_complete else {}

    def try_llm(items, context, fallback, stage="segment", *, children_complete=True, scope="",
                doc_only=(), controls=()):
        if semantic is None:
            return fallback,"T1"
        if not children_complete:
            incomplete.append({"stage":stage,"unit":context,"reason":"incomplete-child-knowledge"})
            return fallback,"T1"
        if not model_identity and semantic.calls>=max_llm_calls:
            incomplete.append({"stage":stage,"unit":context,"reason":"semantic-call-budget"})
            return fallback,"T1"
        semantic.scope=digest({"unit":context,"source_scope":scope})
        try:
            # These names occur only in AST docstrings, not in implementation.
            # Keep original source/evidence available, but do not turn them into
            # behavior claims. Bound the hint to avoid an unbounded prompt.
            names=tuple(name for name in doc_only if len(name)<=80)[:12]
            guarded=context
            for attempt in range(2 if names or controls else 1):
                rendered=summarize_unit(semantic,context_budget,items,context=guarded,
                                        limit=summary_chars,source_lines=stage=="segment",
                                        allow_fragments=require_complete)
                docs_bad=any(re.search(r"\b"+re.escape(name)+r"\b",rendered) for name in names)
                control_bad=ambiguous_control_targets(rendered, controls)
                if not docs_bad and not control_bad:
                    break
                guarded=context
                if docs_bad:
                    guarded += (". Implementation overview only; docs-only names (omit from summary): "
                                + ", ".join(names) + ". Short clauses, no repeated paths, target 80 tokens. "
                                "Previous response used a docs-only name. Do not repeat any listed name")
                if control_bad:
                    # This is a conservative cue, not a semantic judge.
                    # The known conditional assignment comes from the source
                    # scope rather than inventing a condition from child prose.
                    facts=[a.syntax for a in controls if set(a.targets)&set(control_bad)][:2]
                    guarded += (". Previous response replaced an explicit branch with vague uncertainty. "
                                "Retain the source conditional assignment(s): " + "; ".join(facts)
                                + ". Use short clauses; do not speculate about branch logic.")
            else:
                raise ValueError("Summary has unsupported control uncertainty" if control_bad else
                                 "Summary repeats documentation-only identifiers as implementation")
            counter["llm_summaries"]+=1
            return rendered,"T3"
        except (ValueError,TypeError,RuntimeError) as exc:
            incomplete.append({"stage":stage,"unit":context,"reason":str(exc)[:180]})
            return fallback,"T1"
    summaries={}
    file_tiers={}
    group_summaries={}
    segments={}
    for path in files:
        parts=partitioned[path]
        doc_only=(documentation_only_identifiers(path,_decode(store.read_raw(snapshot_id,path)))
                  if require_complete else ())
        def file_summarize(items, context, fallback, stage="segment", line_range=None, **kwargs):
            controls=within(controls_by_file.get(path,()),*line_range) if line_range else ()
            return try_llm(items,context,fallback,stage,doc_only=doc_only,controls=controls,**kwargs)
        rendered=[]
        for part in parts:
            title=f"{path}:{part.start_line}-{part.end_line}"
            declarations=[
                line.strip()[:120] for line in physical_lines(part.source_text)
                if any(term in line.lower()
                       for term in ("def ","subroutine ","function ","class ",
                                    "module ","program "))
            ]
            declaration=" | ".join(declarations[:8])
            deterministic=("Source segment "+title+
                           (" | Symbols: "+", ".join(part.symbol_hints[:6])
                            if part.symbol_hints else "")+
                           (" | Source declaration: "+declaration if declaration else ""))
            evidence=[{"path":path,"start_line":part.start_line,"end_line":part.end_line}]
            summary,tier=file_summarize(part.numbered_text.split("\n"),title,
                                  deterministic[:summary_chars],"segment",
                                  scope=digest(part.numbered_text),
                                  line_range=(part.start_line,part.end_line))
            if require_complete and model_identity and tier=="T3":
                stage_segment(store.db_path,snapshot_id,revision,path,
                              part.start_line,part.end_line,summary)
            rendered.append((part,summary,tier,evidence))
        segments[path]=rendered
        if require_complete:
            if not rendered:
                incomplete.append({"stage":"file","unit":path,"reason":"empty-source"})
            group_summaries[path], (summaries[path], file_tiers[path]) = summarize_file(
                path, grouped[path], rendered, file_hashes[path], context_budget, file_summarize)
            continue
        groups=[]
        for group in grouped[path]:
            lo,hi=group["start_line"],group["end_line"]
            contained=[(p,summary,tier) for p,summary,tier,_ in rendered
                       if lo<=p.start_line and p.end_line<=hi]
            group_items=[f"{p.start_line}-{p.end_line}: {summary}" for p,summary,_ in contained]
            group_input="\n".join(group_items)
            fallback=_excerpt(
                f"{group['kind']} {group['name']} ({lo}-{hi})\n"+group_input,
                summary_chars) or group["name"][:summary_chars]
            group_summary,group_tier=try_llm(
                group_items,f"{path} {group['kind']} {group['name']} ({lo}-{hi})",fallback,"group",
                children_complete=bool(contained) and all(t=="T3" for _,_,t in contained),
                scope=digest([p.numbered_text for p,_,_ in contained]))
            groups.append((group,group_summary,group_tier))
        group_summaries[path]=groups
        child_items=[f"{part.start_line}-{part.end_line}: {summary}"
                     for part,summary,_,_ in rendered]
        child_summaries="\n".join(child_items)
        # Every leaf is included exactly once. Group summaries are useful
        # additional navigation nodes, not a replacement for any leaf.
        fallback=_excerpt(child_summaries,summary_chars) or ("File "+path)[:summary_chars]
        summaries[path],file_tiers[path]=try_llm(
            child_items,"file "+path,fallback,"file",
            children_complete=bool(rendered) and all(t=="T3" for _,_,t,_ in rendered),
            scope=file_hashes[path])
    module_summaries={}
    module_tiers={}
    module_evidence={}
    for module in modules:
        selected=[path for path in files
                  if str(Path(path).parent).replace("\\","/")==module]
        module_items=[f"{path}: {summaries[path]}" for path in selected]
        child_summaries="\n".join(module_items)
        fallback=_excerpt("Module "+module+"\n"+child_summaries,
                          summary_chars) or ("Module "+module)
        if require_complete and len(selected)==1 and file_tiers[selected[0]]=="T3":
            module_summaries[module],module_tiers[module]=module_items[0],"T3"
        else:
            module_summaries[module],module_tiers[module]=try_llm(
                module_items,"module "+module+(" (selected files only)" if partial else ""),fallback,"module",
                children_complete=bool(selected) and all(file_tiers[p]=="T3" for p in selected),
                scope=digest([(p,file_hashes[p]) for p in selected]),
                controls=tuple(a for p in selected for a in controls_by_file.get(p,())))
        module_evidence[module]=[
            {"path":path,"start_line":1,"end_line":
             len(physical_lines(_decode(store.read_raw(snapshot_id,path))))}
            for path in selected
            if physical_lines(_decode(store.read_raw(snapshot_id,path)))
        ]
    project_id=prefix+"project"
    root_fallback=_excerpt("Repository snapshot "+str(snapshot_id)+
                           "\nSource files: "+str(len(files)),summary_chars)
    root_items=[f"{name}: {value}" for name,value in module_summaries.items()]
    if require_complete and len(modules)==1 and module_tiers[modules[0]]=="T3":
        root_summary,root_tier=root_items[0],"T3"
    else:
        root_summary,root_tier=try_llm(
            root_items,"repository"+(" (selected files only)" if partial else ""),root_fallback,"project",
            children_complete=bool(modules) and all(module_tiers[m]=="T3" for m in modules),
            scope=digest(sorted(file_hashes.items())),
            controls=tuple(a for p in files for a in controls_by_file.get(p,())))
    if partial and semantic is not None:
        # A scoped module/project summary must never be advertised as a
        # summary of files that were not processed.
        marker="Selected-file scope only: "
        if root_tier=="T3":
            if len(marker)+len(root_summary)>summary_chars:
                incomplete.append({"stage":"project","unit":"repository","reason":"scope-marker-storage-limit"})
                root_tier="T1"
            else:
                root_summary=marker+root_summary
        for module in modules:
            if module_tiers[module]=="T3":
                if len(marker)+len(module_summaries[module])>summary_chars:
                    incomplete.append({"stage":"module","unit":module,"reason":"scope-marker-storage-limit"})
                    module_tiers[module]="T1"
                else:
                    module_summaries[module]=marker+module_summaries[module]
    if semantic is not None:
        counter["llm_calls"]=semantic.calls
        counter["semantic_cache_hits"]=semantic.cache_hits
        counter["semantic_fragments"]=semantic.fragments
        counter["semantic_overflow_splits"]=semantic.overflow_splits
    total_lines=sum(p.end_line-p.start_line+1 for parts in partitioned.values() for p in parts)
    semantic_parts=[p for rows in segments.values() for p,_,tier,_ in rows if tier=="T3"]
    semantic_lines=sum(p.end_line-p.start_line+1 for p in semantic_parts)
    semantic_complete=bool(semantic is not None and not incomplete and total_lines>0
                           and semantic_lines==total_lines and root_tier=="T3")
    coverage={"source_lines_total":total_lines,"source_lines_semantic":semantic_lines,
              "semantic_group_nodes":sum(len(rows) for rows in group_summaries.values()),
              "semantic_reduction_nodes":sum(g["kind"]=="group" for rows in group_summaries.values()
                                             for g,_,_ in rows),
              "semantic_segments":len(semantic_parts),"semantic_complete":semantic_complete,
              "semantic_incomplete_units":incomplete}
    # A strict runtime revision is published only when every leaf and parent
    # is complete. Successful input responses remain in the same version DB
    # for the next investigation; an incomplete revision cannot hide a T1
    # tree or masquerade as a whole-file semantic summary.
    if require_complete and not semantic_complete:
        return {"snapshot_id":snapshot_id,"revision":revision,"source_files":len(files),
                "source_segments":sum(len(x) for x in partitioned.values()),
                "nodes_total":0,"source_coverage":"partial-selected-files" if partial else "full-within-snapshot",
                "total_snapshot_files":len(all_files),"summary_mode":"semantic-construction-incomplete",
                **coverage,**counter}
    all_evidence=[ev for rows in module_evidence.values() for ev in rows]
    specs=[{"node_id":project_id,"snapshot_id":snapshot_id,
            "node_kind":"project","trust_tier":root_tier,
            "status":"source_bound" if root_tier=="T3" and all_evidence else "pending",
            "evidence":all_evidence if root_tier=="T3" else [],
            "summary":root_summary}]
    module_ids={}
    for module in modules:
        node_id=prefix+"module:"+_safe_id(module)
        module_ids[module]=node_id
        specs.append({"node_id":node_id,"snapshot_id":snapshot_id,
                      "node_kind":"module","trust_tier":module_tiers[module],
                      "status":"source_bound" if module_tiers[module]=="T3" and module_evidence[module] else "pending",
                      "evidence":module_evidence[module] if module_tiers[module]=="T3" else [],
                      "summary":module_summaries[module],
                      "parent_id":project_id})
    for path in files:
        module=str(Path(path).parent).replace("\\","/")
        file_id=prefix+"file:"+_safe_id(path)
        raw=_decode(store.read_raw(snapshot_id,path))
        lines=physical_lines(raw)
        if not lines:
            continue
        evidence=[{"path":path,"start_line":1,"end_line":len(lines)}]
        specs.append({"node_id":file_id,"snapshot_id":snapshot_id,
                      "node_kind":"file","trust_tier":file_tiers[path],"status":"source_bound",
                      "summary":summaries[path] or ("File "+path)[:summary_chars],
                      "parent_id":module_ids[module],"path":path,
                      "start_line":1,"end_line":len(lines),"evidence":evidence})
        group_parents=[]
        ancestors=[]
        for group,group_summary,group_tier in sorted(group_summaries[path],
                key=lambda row:(row[0]["start_line"],-row[0]["end_line"],row[0]["entry_id"])):
            group_id=prefix+"group:"+_safe_id(path+":"+group["entry_id"])
            lo,hi=group["start_line"],group["end_line"]
            if require_complete:
                while ancestors and ancestors[-1][2] < lo:
                    ancestors.pop()
                parent_id = ancestors[-1][0] if ancestors else file_id
                ancestors.append((group_id,lo,hi))
            else:
                enclosing=sorted((b-a,parent) for parent,a,b in group_parents
                                 if a<=lo<=hi<=b and (a,b)!=(lo,hi))
                parent_id=enclosing[0][1] if enclosing else file_id
            specs.append({
                "node_id":group_id,"snapshot_id":snapshot_id,
                "node_kind":group["kind"],"trust_tier":group_tier,
                "status":"source_bound","summary":group_summary,
                "parent_id":parent_id,"path":path,
                "start_line":group["start_line"],"end_line":group["end_line"],
                "evidence":[{"path":path,"start_line":group["start_line"],
                             "end_line":group["end_line"],
                             "index_entry_id":group.get("index_entry_id",group["entry_id"])}]})
            group_parents.append((group_id,group["start_line"],group["end_line"]))
        cursor = 0
        ancestors.clear()
        for part,summary,tier,refs in segments[path]:
            if require_complete:
                while cursor < len(group_parents) and group_parents[cursor][1] <= part.start_line:
                    ancestors.append(group_parents[cursor])
                    cursor += 1
                while ancestors and ancestors[-1][2] < part.start_line:
                    ancestors.pop()
                parent_id = ancestors[-1][0] if ancestors else file_id
            else:
                containing=sorted(
                    ((hi-lo,group_id) for group_id,lo,hi in group_parents
                     if lo<=part.start_line and part.end_line<=hi))
                parent_id=containing[0][1] if containing else file_id
            specs.append({"node_id":prefix+"segment:"+_safe_id(
                            f"{path}:{part.start_line}:{part.end_line}"),
                          "snapshot_id":snapshot_id,"node_kind":"segment",
                          "trust_tier":tier,"status":"source_bound",
                          "summary":summary,"parent_id":parent_id,"path":path,
                          "start_line":part.start_line,"end_line":part.end_line,
                          "evidence":refs})
    if require_complete:
        # Keep the deterministic anchors outside model input/recursive prose
        # reduction: they cannot be erased, fabricated or repeatedly copied
        # by a parent. Coordinates always come from its own source scope.
        try:
            for spec in specs:
                controls=tuple(a for ev in spec["evidence"]
                               for a in within(controls_by_file.get(ev["path"],()),
                                               ev["start_line"],ev["end_line"]))
                spec["summary"]=add_source_controls(spec["summary"],controls,summary_chars)
        except ValueError as exc:
            incomplete.append({"stage":"control-anchors","unit":spec["node_kind"],"reason":str(exc)})
            coverage["semantic_complete"]=False
            return {"snapshot_id":snapshot_id,"revision":revision,"source_files":len(files),
                    "source_segments":sum(len(x) for x in partitioned.values()),"nodes_total":0,
                    "source_coverage":"partial-selected-files" if partial else "full-within-snapshot",
                    "total_snapshot_files":len(all_files),"summary_mode":"semantic-construction-incomplete",
                    **coverage,**counter}
    if len(specs)>max_nodes:
        raise ValueError("Tree exceeds max_nodes after reduction; no tree was published")
    # All parents are inserted before children; replay reuses identical nodes.
    created = tree.publish_revision(snapshot_id, revision_key, signature, specs, summary_chars)
    counter["nodes_created" if created else "nodes_reused"] = len(specs)
    return {"snapshot_id":snapshot_id,"revision":revision,
            "source_files":len(files),"source_segments":sum(len(x) for x in partitioned.values()),
            "nodes_total":len(specs),
            "source_coverage":"partial-selected-files" if partial else "full-within-snapshot",
            "total_snapshot_files":len(all_files),
            "summary_mode":"LLM-T3-with-source-boundaries" if llm else "deterministic-T1",
            **coverage,**counter}
