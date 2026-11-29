"""Safe knowledge navigation for an exact source version, never citations.

Historical summaries may guide which *current source* to inspect, but do not
authorize evidence or transfer citations from old code to a new checkout.
"""
from __future__ import annotations

from pathlib import Path
import hashlib

from codebase import Repo
from repository_knowledge_tree import RepositoryKnowledgeTree


def knowledge_navigation(repo: Repo, question: str, *,
                         snapshot_id: int | None = None,
                         version_db: str | Path | None = None,
                         max_hits: int = 8) -> dict:
    tree=RepositoryKnowledgeTree(repo,version_db)
    sid=snapshot_id if snapshot_id is not None else tree.store.capture()
    matches=tree.search_nodes(sid,question,limit=max_hits)
    safe=[]
    actions=[]
    for node in matches:
        nav={k:node[k] for k in ("node_id","parent_id","node_kind",
                                  "trust_tier","status","summary","path",
                                  "start_line","end_line")}
        nav["navigation_only"]=True
        nav["verified_semantic_claim"]=False
        path,lo,hi=node["path"],node["start_line"],node["end_line"]
        if path is not None and type(lo) is int and type(hi) is int:
            try:
                recorded=tree.store.read_raw(sid,path)
                live=repo._safe(path).read_bytes()
            except (KeyError,OSError,ValueError):
                nav["read_source_available"]=False
            else:
                nav["read_source_available"]=hashlib.sha256(recorded).digest()==hashlib.sha256(live).digest()
                if nav["read_source_available"]:
                    actions.append({"tool":"read_source","path":path,
                                    "start_line":lo,"end_line":min(hi,lo+39)})
        safe.append(nav)
    # Do not expose same-file repetitive source reads as separate tool actions.
    unique=list({(a["path"],a["start_line"]):a for a in actions}.values())
    return {"snapshot_id":sid,"nodes":safe,"source_read_actions":unique,
            "citations":[],"fallback_required":not bool(unique),
            "note":"Summary and FTS hits are navigation only. Read exact current source."}
