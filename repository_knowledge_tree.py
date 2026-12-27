"""Version-bound repository knowledge tree and claim provenance (opt-in).

This module stores T0/T1/T2/T3 metadata without equating an LLM summary
with source truth. Every node is bound to exactly one immutable source snapshot;
verified AI claims require real source evidence recorded for the same snapshot.
No model calls, no writes to the global knowledge base, no default agent hooks.
"""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import re
from language_registry import physical_lines
from typing import Any

from codebase import Repo
from source_versions import SourceVersionStore, _decode


TIERS = frozenset(('T0', 'T1', 'T2', 'T3'))
STATES = frozenset(('pending', 'source_bound', 'verified', 'disputed', 'stale'))


class RepositoryKnowledgeTree:
    def __init__(self, repo: Repo, version_db: str | Path | None = None):
        self.store = SourceVersionStore(repo, version_db)
        self.path = self.store.db_path
        with closing(sqlite3.connect(self.path)) as con:
            con.execute('PRAGMA foreign_keys=ON')
            con.executescript('''
                CREATE TABLE IF NOT EXISTS knowledge_tree_nodes (
                    node_id TEXT PRIMARY KEY,
                    snapshot_id INTEGER NOT NULL REFERENCES source_snapshots(id),
                    parent_id TEXT REFERENCES knowledge_tree_nodes(node_id),
                    node_kind TEXT NOT NULL,
                    trust_tier TEXT NOT NULL,
                    status TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    path TEXT, start_line INTEGER, end_line INTEGER);
                CREATE INDEX IF NOT EXISTS knowledge_tree_parent_idx
                    ON knowledge_tree_nodes(snapshot_id,parent_id);
                -- An aggregate references already published immutable children.
                -- Do not move the child out of its original file revision.
                CREATE TABLE IF NOT EXISTS knowledge_aggregate_children (
                    parent_id TEXT NOT NULL REFERENCES knowledge_tree_nodes(node_id),
                    child_id TEXT NOT NULL REFERENCES knowledge_tree_nodes(node_id),
                    PRIMARY KEY(parent_id,child_id));
                CREATE TABLE IF NOT EXISTS knowledge_evidence (
                    node_id TEXT NOT NULL REFERENCES knowledge_tree_nodes(node_id),
                    path TEXT NOT NULL,
                    start_line INTEGER NOT NULL, end_line INTEGER NOT NULL,
                    index_entry_id TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(node_id,path,start_line,end_line,index_entry_id));
                CREATE TABLE IF NOT EXISTS knowledge_claims (
                    claim_id TEXT PRIMARY KEY,
                    node_id TEXT NOT NULL REFERENCES knowledge_tree_nodes(node_id),
                    claim_text TEXT NOT NULL,
                    verification_status TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS claim_evidence (
                    claim_id TEXT NOT NULL REFERENCES knowledge_claims(claim_id),
                    path TEXT NOT NULL, start_line INTEGER NOT NULL,
                    end_line INTEGER NOT NULL, index_entry_id TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(claim_id,path,start_line,end_line,index_entry_id));
                CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_tree_search
                    USING fts5(node_id UNINDEXED, snapshot_id UNINDEXED, content,
                               tokenize='unicode61');
            ''')
            # Repair/rebuild missing search rows after schema upgrade. Indexed
            # summaries are discovery hints, not evidence or citation approval.
            missing = con.execute("""SELECT n.rowid,n.node_id,n.snapshot_id,
                COALESCE(n.path,''),n.node_kind,n.summary
                FROM knowledge_tree_nodes AS n
                WHERE NOT EXISTS (
                    SELECT 1 FROM knowledge_tree_search AS f
                    WHERE f.rowid=n.rowid)""").fetchall()
            with con:
                con.executemany("""INSERT INTO knowledge_tree_search
                    (rowid,node_id,snapshot_id,content) VALUES (?,?,?,?)""",
                    [(rowid,node_id,str(snapshot),path+' '+kind+' '+summary)
                      for rowid,node_id,snapshot,path,kind,summary in missing])

    def _check_range(self, con, snapshot_id: int, ev: dict[str, Any], lengths=None) -> tuple:
        path = ev.get('path')
        start = ev.get('start_line')
        end = ev.get('end_line')
        entry = ev.get('index_entry_id', '')
        if (not isinstance(path, str) or not path or
                type(start) is not int or type(end) is not int or
                start < 1 or end < start or
                not isinstance(entry, str)):
            raise ValueError('Invalid evidence coordinates')
        if lengths is None:
            lengths = {}
        key = (snapshot_id, path)
        if key not in lengths:
            raw = self.store.read_raw(snapshot_id, path)
            lengths[key] = len(physical_lines(_decode(raw)))
        if end > lengths[key]:
            raise ValueError('Evidence range outside source version')
        if entry:
            row = con.execute('''SELECT start_line,end_line FROM source_index_entries
                WHERE snapshot_id=? AND path=? AND entry_id=?''',
                (snapshot_id, path, entry)).fetchone()
            if row is None or not row[0] <= start <= end <= row[1]:
                raise ValueError('Evidence does not belong to indexed source symbol')
        return path, start, end, entry

    def add_node(self, **spec) -> None:
        with closing(sqlite3.connect(self.path)) as con, con:
            con.execute("PRAGMA foreign_keys=ON")
            self._insert_node(con, {}, **spec)

    def publish_revision(self, snapshot_id, key, signature, specs, summary_chars):
        """One transaction covers nodes, evidence, FTS and the completion marker."""
        with closing(sqlite3.connect(self.path)) as con, con:
            con.execute("PRAGMA foreign_keys=ON")
            con.execute("BEGIN IMMEDIATE")
            # Concurrent builds can finish inference before either starts writing.
            row = con.execute("""SELECT signature,expected_nodes,complete
                FROM knowledge_tree_revisions WHERE snapshot_id=? AND revision_key=?""",
                (snapshot_id,key)).fetchone()
            if row:
                if row != (signature,len(specs),1):
                    raise ValueError("Immutable tree revision conflict")
                return False
            lengths = {}
            for spec in specs:
                self._insert_node(con, lengths, **spec, max_summary_chars=summary_chars)
            con.execute("""INSERT INTO knowledge_tree_revisions
                (snapshot_id,revision_key,signature,expected_nodes,complete)
                VALUES (?,?,?,?,1)""", (snapshot_id,key,signature,len(specs)))
            return True

    def _insert_node(self, con, lengths, *, node_id: str, snapshot_id: int, node_kind: str,
                 trust_tier: str, summary: str, parent_id: str | None = None,
                 path: str | None = None, start_line: int | None = None,
                 end_line: int | None = None, evidence: list[dict] | None = None,
                 status: str = 'pending', max_summary_chars: int = 3000,
                 linked_child_ids: list[str] | None = None) -> None:
        """Append a node; never silently replace an existing summary."""
        if (not isinstance(node_id, str) or not node_id.strip()
                or not isinstance(node_kind, str) or not node_kind.strip()
                or trust_tier not in TIERS or status not in STATES
                or not isinstance(summary, str) or not 0 <= len(summary) <= max_summary_chars
                or type(snapshot_id) is not int or snapshot_id < 1):
            raise ValueError('Invalid knowledge node')
        evidence = evidence or []
        if trust_tier == 'T3' and status == 'verified':
            raise ValueError('Semantic verification of AI summaries is not implemented')
        if status == 'source_bound' and not evidence:
            raise ValueError('Source-bound summary requires source evidence')
        if con.execute('SELECT 1 FROM knowledge_tree_nodes WHERE node_id=?',
                       (node_id,)).fetchone():
            raise ValueError('Knowledge nodes are immutable; node_id already exists')
        if not con.execute('SELECT 1 FROM source_snapshots WHERE id=?',
                           (snapshot_id,)).fetchone():
            raise ValueError('Unknown source version')
        if parent_id is not None:
            parent = con.execute('SELECT snapshot_id,path,start_line,end_line '
                                 'FROM knowledge_tree_nodes WHERE node_id=?',
                                 (parent_id,)).fetchone()
            if parent is None or parent[0] != snapshot_id:
                raise ValueError('Parent must exist in the same source version')
            if path is not None and parent[1] == path and parent[2] is not None:
                if start_line is None or end_line is None or not parent[2] <= start_line <= end_line <= parent[3]:
                    raise ValueError('Child is outside parent source range')
        if path is not None:
            self._check_range(con, snapshot_id, {'path': path, 'start_line': start_line,
                                                 'end_line': end_line}, lengths)
        elif start_line is not None or end_line is not None:
            raise ValueError('Module/project nodes cannot have unscoped line ranges')
        checked = [self._check_range(con, snapshot_id, ev, lengths) for ev in evidence]
        if path is not None and any(ev[0] != path or ev[1] < start_line or ev[2] > end_line for ev in checked):
            raise ValueError('Node evidence exceeds the node source range')
        links=list(dict.fromkeys(linked_child_ids or ()))
        if links:
            if node_kind not in ('module','project') or trust_tier!='T3' or status!='source_bound' or path is not None:
                raise ValueError('Linked children require a source-bound semantic aggregate')
            child_kind='file' if node_kind=='module' else 'module'
            linked_refs=set()
            for child in links:
                row=con.execute("SELECT snapshot_id,node_kind,trust_tier,status FROM knowledge_tree_nodes WHERE node_id=?",(child,)).fetchone()
                if row!=(snapshot_id,child_kind,'T3','source_bound'):
                    raise ValueError('Aggregate child must be source-bound T3 in the same snapshot')
                linked_refs.update(con.execute("SELECT path,start_line,end_line,index_entry_id FROM knowledge_evidence WHERE node_id=?",(child,)))
            if not linked_refs or linked_refs!=set(checked):
                raise ValueError('Aggregate evidence must equal linked child evidence')
        con.execute('''INSERT INTO knowledge_tree_nodes
            (node_id,snapshot_id,parent_id,node_kind,trust_tier,status,
            summary,path,start_line,end_line) VALUES (?,?,?,?,?,?,?,?,?,?)''',
            (node_id,snapshot_id,parent_id,node_kind,trust_tier,status,
             summary,path,start_line,end_line))
        con.executemany('''INSERT INTO knowledge_evidence
            (node_id,path,start_line,end_line,index_entry_id)
            VALUES (?,?,?,?,?)''', [(node_id,*ev) for ev in checked])
        con.executemany("INSERT INTO knowledge_aggregate_children VALUES (?,?)",
                        [(node_id,child) for child in links])
        node_rowid = con.execute(
            'SELECT rowid FROM knowledge_tree_nodes WHERE node_id=?',
            (node_id,)).fetchone()[0]
        con.execute("""INSERT INTO knowledge_tree_search
            (rowid,node_id,snapshot_id,content) VALUES (?,?,?,?)""",
            (node_rowid,node_id,str(snapshot_id),
             (path or '')+' '+node_kind+' '+summary))

    def add_claim(self, *, claim_id: str, node_id: str, claim_text: str,
                  verification_status: str = 'pending',
                  evidence: list[dict] | None = None) -> None:
        if (not isinstance(claim_id, str) or not claim_id.strip()
                or not isinstance(claim_text, str) or not claim_text.strip()
                or verification_status not in STATES):
            raise ValueError('Invalid claim')
        evidence = evidence or []
        if verification_status == 'verified':
            raise ValueError('Semantic verification of AI claims is not implemented')
        if verification_status == 'source_bound' and not evidence:
            raise ValueError('Source-bound claim requires source evidence')
        with closing(sqlite3.connect(self.path)) as con:
            con.execute('PRAGMA foreign_keys=ON')
            row = con.execute('SELECT snapshot_id FROM knowledge_tree_nodes WHERE node_id=?',
                              (node_id,)).fetchone()
            if row is None:
                raise ValueError('Claim node is missing')
            checked = [self._check_range(con, row[0], ev) for ev in evidence]
            with con:
                con.execute('INSERT INTO knowledge_claims VALUES (?,?,?,?)',
                            (claim_id,node_id,claim_text,verification_status))
                con.executemany('''INSERT INTO claim_evidence
                    (claim_id,path,start_line,end_line,index_entry_id)
                    VALUES (?,?,?,?,?)''', [(claim_id,*ev) for ev in checked])

    def search_nodes(self, snapshot_id: int, query: str,
                     limit: int = 12) -> list[dict]:
        """Find source-version-specific knowledge nodes; results are NOT proof.

        FTS5 query terms are quoted individually to avoid interpreting user
        text as FTS syntax. The current snapshot filter is mandatory.
        """
        if type(snapshot_id) is not int or snapshot_id < 1:
            raise ValueError('A valid source snapshot ID is required')
        if not isinstance(query,str):
            raise ValueError('Search query must be text')
        tokens = re.findall(r'[^\W_]+',query.casefold(),flags=re.UNICODE)[:12]
        if not tokens:
            return []
        expression = ' OR '.join('"' + t.replace('"','""') + '"' for t in tokens)
        limit = max(1,min(100,int(limit)))
        with closing(sqlite3.connect(self.path)) as con:
            con.row_factory = sqlite3.Row
            return [dict(row) for row in con.execute("""SELECT
                n.node_id,n.snapshot_id,n.parent_id,n.node_kind,n.trust_tier,
                n.status,n.summary,n.path,n.start_line,n.end_line
                FROM knowledge_tree_search
                JOIN knowledge_tree_nodes AS n
                  ON n.rowid=knowledge_tree_search.rowid
                WHERE knowledge_tree_search MATCH ? AND n.snapshot_id=?
                ORDER BY bm25(knowledge_tree_search),n.node_id LIMIT ?""",
                (expression,snapshot_id,limit))]

    def children(self, node_id: str) -> list[dict]:
        with closing(sqlite3.connect(self.path)) as con:
            con.row_factory = sqlite3.Row
            return [dict(row) for row in con.execute('''SELECT * FROM knowledge_tree_nodes
                WHERE parent_id=? OR node_id IN (SELECT child_id FROM knowledge_aggregate_children WHERE parent_id=?)
                ORDER BY path,start_line,node_id''', (node_id,node_id))]

    def source_refs(self, node_id: str) -> list[dict]:
        with closing(sqlite3.connect(self.path)) as con:
            con.row_factory = sqlite3.Row
            return [dict(row) for row in con.execute('''SELECT path,start_line,end_line,index_entry_id
                FROM knowledge_evidence WHERE node_id=? ORDER BY path,start_line''',
                (node_id,))]

    def claim_refs(self, claim_id: str) -> list[dict]:
        with closing(sqlite3.connect(self.path)) as con:
            con.row_factory = sqlite3.Row
            return [dict(row) for row in con.execute('''SELECT path,start_line,end_line,index_entry_id
                FROM claim_evidence WHERE claim_id=? ORDER BY path,start_line''',
                (claim_id,))]
