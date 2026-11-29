"""Incremental, version-scoped knowledge refresh with explicit review state.

Rebuilds only source files changed/added in target B, constructs new immutable
nodes, and advances queued old nodes to 'rebuilt_pending_review'. A reviewer
must still decide whether old T3 claims remain valid. Never rewrites A,
silently resolves conflicts or marks AI-generated assertions verified.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

from codebase import Repo
from hierarchical_knowledge import build_snapshot_tree
from historical_feedback import HistoricalFeedback
from model_context_budget import ModelContextBudget


def refresh_changed_knowledge(repo: Repo, source_snapshot: int, target_snapshot: int, *,
                              version_db: str | Path | None = None,
                              revision: str | None = None,
                              max_lines: int = 96,
                              summary_chars: int = 3000,
                              llm=None,
                              context_budget: ModelContextBudget | None = None,
                              max_llm_calls: int = 0) -> dict:
    history=HistoricalFeedback(repo,version_db)
    old,new=source_snapshot,target_snapshot
    if type(old) is not int or type(new) is not int or old==new:
        raise ValueError("Distinct source snapshots are required")
    changes=history.store.diff(old,new)
    # Queue T3-first outdated assertions and preserve investigation feedback.
    triage=history.compare(old,new)
    changed=set(changes["changed"]) | set(changes["added"])
    removed=set(changes["deleted"])
    with closing(sqlite3.connect(history.db)) as con:
        actual={path for (path,) in con.execute(
            "SELECT path FROM snapshot_files WHERE snapshot_id=?",(new,))}
    build_paths=sorted(changed & actual)
    if revision is None:
        revision="refresh-"+str(old)+"-"+str(new)
    result=None
    if build_paths:
        result=build_snapshot_tree(
            repo,new,version_db=history.db,revision=revision,
            paths=build_paths,max_lines=max_lines,summary_chars=summary_chars,
            llm=llm,context_budget=context_budget,max_llm_calls=max_llm_calls)
    with closing(sqlite3.connect(history.db)) as con:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("""CREATE TABLE IF NOT EXISTS knowledge_refresh_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target_snapshot INTEGER NOT NULL REFERENCES source_snapshots(id),
            old_node_id TEXT NOT NULL REFERENCES knowledge_tree_nodes(node_id),
            previous_status TEXT NOT NULL, new_status TEXT NOT NULL,
            revision TEXT NOT NULL, explanation TEXT NOT NULL, at TEXT NOT NULL)""")
        con.commit()
        queue=con.execute("""SELECT q.old_node_id,q.status,n.path
            FROM knowledge_rebuild_queue AS q JOIN knowledge_tree_nodes AS n
            ON q.old_node_id=n.node_id WHERE q.target_snapshot=?""",(new,)).fetchall()
        changed_statuses=0
        for node_id,status,path in queue:
            # Parent nodes have no file-scoped location. Rebuilding a child
            # is NOT enough if a deleted source was also a dependency.
            if path in removed:
                next_status="blocked_deleted_source"
            elif path is not None:
                next_status=("rebuilt_pending_review" if path in build_paths else status)
            elif build_paths and not removed:
                next_status="rebuilt_pending_review"
            else:
                next_status=status
            if next_status==status:
                continue
            with con:
                con.execute("""UPDATE knowledge_rebuild_queue SET status=?
                    WHERE target_snapshot=? AND old_node_id=?""",
                    (next_status,new,node_id))
                con.execute("""INSERT INTO knowledge_refresh_events
                    (target_snapshot,old_node_id,previous_status,new_status,
                     revision,explanation,at) VALUES (?,?,?,?,?,?,?)""",
                    (new,node_id,status,next_status,revision,
                     "Source rebuilt, semantic conflict still requires review"
                     if next_status=="rebuilt_pending_review"
                     else "Source removed in target version",
                     datetime.now(timezone.utc).isoformat()))
            changed_statuses+=1
    feedback=history.feedback(new)
    queue_status_counts={}
    for row in feedback["rebuild_queue"]:
        status=row["status"]
        queue_status_counts[status]=queue_status_counts.get(status,0)+1
    return {"source_snapshot":old,"target_snapshot":new,
            "changed_files":sorted(changed),"deleted_files":sorted(removed),
            "rebuilt_files":build_paths,
            "tree":result,
            "queue_status_changes":changed_statuses,
            "queue_status_counts":queue_status_counts,
            "unresolved_questions":len(feedback["unresolved_questions"]),
            "triage_created":triage["created"],
            "semantic_verification":False,
            "human_review_required":True,
            "note":"Rebuilt nodes are source-bound navigation, not verified semantic claims."}
