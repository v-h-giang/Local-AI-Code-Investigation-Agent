"""Conservative T3-first version comparison and persistent investigation feedback.

A source change is not proof a claim is false or a runtime regression exists.
Historical A citations may not be used to verify claims about B.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3

from codebase import Repo
from repository_knowledge_tree import RepositoryKnowledgeTree
from source_versions import _decode


def _now():
    return datetime.now(timezone.utc).isoformat()


class HistoricalFeedback:
    def __init__(self, repo: Repo, version_db: str | Path | None = None):
        self.tree = RepositoryKnowledgeTree(repo, version_db)
        self.store = self.tree.store
        self.db = self.store.db_path
        with closing(sqlite3.connect(self.db)) as con:
            con.execute("PRAGMA foreign_keys=ON")
            con.executescript("""
                CREATE TABLE IF NOT EXISTS investigation_conflicts (
                    conflict_id TEXT PRIMARY KEY,
                    source_snapshot INTEGER NOT NULL REFERENCES source_snapshots(id),
                    target_snapshot INTEGER NOT NULL REFERENCES source_snapshots(id),
                    subject_type TEXT NOT NULL,
                    subject_id TEXT NOT NULL,
                    issue TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open',
                    evidence_old TEXT NOT NULL,
                    evidence_new TEXT NOT NULL,
                    question TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(source_snapshot,target_snapshot,subject_type,subject_id));
                CREATE TABLE IF NOT EXISTS investigation_conflict_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conflict_id TEXT NOT NULL REFERENCES investigation_conflicts(conflict_id),
                    previous_status TEXT,
                    new_status TEXT NOT NULL,
                    rationale TEXT NOT NULL,
                    at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS knowledge_rebuild_queue (
                    target_snapshot INTEGER NOT NULL REFERENCES source_snapshots(id),
                    old_node_id TEXT NOT NULL REFERENCES knowledge_tree_nodes(node_id),
                    reason TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                    PRIMARY KEY(target_snapshot,old_node_id));
            """)
            con.commit()

    def _refs(self, con, kind: str, subject_id: str):
        table,column = (("claim_evidence","claim_id") if kind=="claim"
                        else ("knowledge_evidence","node_id"))
        return con.execute(f"SELECT path,start_line,end_line FROM {table} "
                           f"WHERE {column}=? ORDER BY path,start_line",
                           (subject_id,)).fetchall()

    def _classify(self, old: int, new: int, refs) -> tuple | None:
        if not refs:
            return "unlinked_knowledge","[]","[]"
        original, current = [], []
        changed = False
        for path,lo,hi in refs:
            try:
                lines=_decode(self.store.read_raw(old,path)).splitlines()
                snippet="\n".join(lines[lo-1:hi])
            except (KeyError,ValueError):
                changed=True
                original.append({"path":path,"error":"old_source_missing"})
                current.append({"path":path,"status":"unverifiable"})
                continue
            original.append({"path":path,"start_line":lo,"end_line":hi,
                             "sha256":hashlib.sha256(snippet.encode()).hexdigest()})
            try:
                target=_decode(self.store.read_raw(new,path)).splitlines()
            except (KeyError,ValueError):
                changed=True
                current.append({"path":path,"status":"file_missing"})
                continue
            segment=snippet.split("\n")
            exact=next((i for i in range(len(target)-len(segment)+1)
                        if target[i:i+len(segment)]==segment),None)
            if exact is None:
                changed=True
                current.append({"path":path,"status":"source_text_changed"})
            else:
                current.append({"path":path,"status":"exact_text_found",
                                "start_line":exact+1,
                                "end_line":exact+len(segment)})
        if not changed:
            return None
        return ("source_changed_or_missing",
                json.dumps(original,ensure_ascii=False),
                json.dumps(current,ensure_ascii=False))

    def compare(self, source_snapshot: int, target_snapshot: int) -> dict:
        if (type(source_snapshot) is not int or type(target_snapshot) is not int
                or source_snapshot==target_snapshot):
            raise ValueError("Distinct source versions required")
        self.store.diff(source_snapshot,target_snapshot)
        inserted=0
        unchanged=0
        with closing(sqlite3.connect(self.db)) as con:
            con.execute("PRAGMA foreign_keys=ON")
            subjects=[("claim",a,b) for a,b in con.execute("""
                SELECT c.claim_id,c.node_id FROM knowledge_claims AS c
                JOIN knowledge_tree_nodes AS n ON n.node_id=c.node_id
                WHERE n.snapshot_id=?""",(source_snapshot,))]
            subjects += [("node",a,a) for (a,) in con.execute("""
                SELECT node_id FROM knowledge_tree_nodes
                WHERE snapshot_id=? AND trust_tier='T3'""",(source_snapshot,))]
            for kind,subject,node_id in subjects:
                analysis=self._classify(source_snapshot,target_snapshot,
                                        self._refs(con,kind,subject))
                if analysis is None:
                    unchanged+=1
                    continue
                issue,old_evidence,new_evidence=analysis
                identity=(str(source_snapshot)+"\0"+str(target_snapshot)+
                          "\0"+kind+"\0"+subject)
                cid=hashlib.sha256(identity.encode()).hexdigest()[:30]
                question=("Review the historical "+kind+" against snapshot "+
                          str(target_snapshot)+
                          ". Source change alone does not prove a semantic contradiction.")
                with con:
                    inserted+=con.execute("""INSERT OR IGNORE INTO investigation_conflicts
                        (conflict_id,source_snapshot,target_snapshot,subject_type,subject_id,
                         issue,status,evidence_old,evidence_new,question,created_at)
                        VALUES (?,?,?,?,?,?,'open',?,?,?,?)""",
                        (cid,source_snapshot,target_snapshot,kind,subject,
                         issue,old_evidence,new_evidence,question,_now())).rowcount
                    cursor=node_id
                    while cursor:
                        con.execute("""INSERT OR IGNORE INTO knowledge_rebuild_queue
                            (target_snapshot,old_node_id,reason) VALUES (?,?,?)""",
                            (target_snapshot,cursor,issue))
                        parent=con.execute(
                            "SELECT parent_id FROM knowledge_tree_nodes WHERE node_id=?",
                            (cursor,)).fetchone()
                        cursor=parent[0] if parent else None
            pending=con.execute("""SELECT COUNT(*) FROM investigation_conflicts
                WHERE target_snapshot=? AND status IN ('open','acknowledged')""",
                (target_snapshot,)).fetchone()[0]
        return {"source_snapshot":source_snapshot,"target_snapshot":target_snapshot,
                "reviewed_t3_subjects":len(subjects),"created":inserted,
                "unchanged":unchanged,"unresolved":pending,
                "semantic_verification":False}

    def compare_latest(self, target_snapshot: int) -> dict:
        """Compare the latest earlier snapshot with published semantic knowledge."""
        with closing(sqlite3.connect(self.db)) as con:
            previous=con.execute("""SELECT MAX(snapshot_id) FROM knowledge_tree_nodes
                WHERE snapshot_id<? AND trust_tier='T3'""",(target_snapshot,)).fetchone()[0]
        if previous is None:
            return {"target_snapshot":target_snapshot,"source_snapshot":None,
                    "semantic_verification":False,"created":0,"reason":"no-earlier-published-T3"}
        return self.compare(previous,target_snapshot)

    def trace(self, conflict_id: str) -> dict:
        """T3 -> T2 -> T1 -> T0 diagnostic trail, without asserting semantics."""
        with closing(sqlite3.connect(self.db)) as con:
            row=con.execute("""SELECT source_snapshot,target_snapshot,subject_type,
                subject_id,issue,evidence_old,evidence_new,status
                FROM investigation_conflicts WHERE conflict_id=?""",
                (conflict_id,)).fetchone()
            if row is None:
                raise ValueError("Unknown conflict")
            old,new,kind,subject,issue,old_json,new_json,status=row
            if kind=="claim":
                claim=con.execute("""SELECT c.claim_text FROM knowledge_claims AS c
                    WHERE c.claim_id=?""",(subject,)).fetchone()
                assertion=claim[0] if claim else ""
            else:
                node=con.execute("""SELECT summary FROM knowledge_tree_nodes
                    WHERE node_id=?""",(subject,)).fetchone()
                assertion=node[0] if node else ""
            old_refs=json.loads(old_json)
            paths={r.get("path") for r in old_refs if isinstance(r,dict)
                   and isinstance(r.get("path"),str)}
            has_relations=bool(con.execute("""SELECT 1 FROM sqlite_master
                WHERE type='table' AND name='source_relation_entries'""").fetchone())
            checks=[]
            for path in sorted(paths):
                tier1={}
                tier2={}
                tier0={}
                for label,snapshot in (("historical_A",old),("current_B",new)):
                    tier1[label]=[dict(zip(
                        ("entry_id","name","kind","start_line","end_line"),row))
                        for row in con.execute("""SELECT entry_id,name,kind,start_line,end_line
                            FROM source_index_entries
                            WHERE snapshot_id=? AND path=? ORDER BY start_line LIMIT 100""",
                            (snapshot,path))]
                    if has_relations:
                        tier2[label]=[dict(zip(
                            ("src","dst","kind","line","confidence"),row))
                            for row in con.execute("""SELECT src,dst,kind,line,confidence
                                FROM source_relation_entries WHERE snapshot_id=?
                                AND path=? ORDER BY line LIMIT 100""",
                                (snapshot,path))]
                    else:
                        tier2[label]=None
                    try:
                        raw=self.store.read_raw(snapshot,path)
                    except (KeyError,ValueError):
                        tier0[label]={"status":"source_missing"}
                    else:
                        tier0[label]={"status":"source_preserved",
                                     "source_sha256":hashlib.sha256(raw).hexdigest(),
                                     "bytes":len(raw)}
                checks.append({"path":path,"T2_candidate_graph":tier2,
                               "T1_deterministic_index":tier1,
                               "T0_exact_source":tier0})
        return {"conflict_id":conflict_id,"status":status,"issue":issue,
                "T3_historical_assertion":assertion,"T3_origin_snapshot":old,
                "target_snapshot":new,"trace":checks,
                "semantic_entailment_verified":False,
                "note":"Graph T2 is heuristic. T1/T0 describe source, not runtime correctness."}

    def decide(self, conflict_id: str, status: str, rationale: str):
        if (status not in ("acknowledged","resolved","dismissed")
                or not isinstance(rationale,str) or not rationale.strip()):
            raise ValueError("Decision requires supported status and a rationale")
        with closing(sqlite3.connect(self.db)) as con:
            con.execute("PRAGMA foreign_keys=ON")
            row=con.execute("SELECT status FROM investigation_conflicts WHERE conflict_id=?",
                            (conflict_id,)).fetchone()
            if row is None or row[0] not in ("open","acknowledged"):
                raise ValueError("Conflict does not exist or was finalized")
            with con:
                con.execute("UPDATE investigation_conflicts SET status=? WHERE conflict_id=?",
                            (status,conflict_id))
                con.execute("""INSERT INTO investigation_conflict_events
                    (conflict_id,previous_status,new_status,rationale,at)
                    VALUES (?,?,?,?,?)""",
                    (conflict_id,row[0],status,rationale[:2000],_now()))

    def feedback(self, target_snapshot: int) -> dict:
        with closing(sqlite3.connect(self.db)) as con:
            con.row_factory=sqlite3.Row
            records=[dict(r) for r in con.execute("""
                SELECT conflict_id,source_snapshot,target_snapshot,subject_type,
                       subject_id,issue,status,evidence_old,evidence_new,question
                FROM investigation_conflicts WHERE target_snapshot=?
                ORDER BY status,conflict_id""",(target_snapshot,))]
            queued=[dict(r) for r in con.execute("""
                SELECT old_node_id,reason,status FROM knowledge_rebuild_queue
                WHERE target_snapshot=? ORDER BY old_node_id""",(target_snapshot,))]
        return {"target_snapshot":target_snapshot,"conflicts":records,
                "unresolved_questions":[x["question"] for x in records
                                        if x["status"] in ("open","acknowledged")],
                "rebuild_queue":queued,
                "source_version_caveat":"Historical A is not verified evidence for target B."}

    def feedback_markdown(self, target_snapshot: int) -> str:
        data=self.feedback(target_snapshot)
        lines=["## Investigation Feedback","",
               "Current source snapshot: "+str(target_snapshot),"",
               "Historical source is reference material, not verified evidence for this version.",""]
        if not data["conflicts"]:
            lines.append("No recorded cross-version discrepancies.")
        for row in data["conflicts"]:
            lines.append("- "+row["status"]+" "+row["subject_type"]+":"+
                         row["subject_id"]+" ("+row["issue"]+"): "+row["question"])
        lines.extend(["","Pending rebuild nodes: "+str(len(data["rebuild_queue"])),""])
        return "\n".join(lines)
