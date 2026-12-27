"""Immutable version-bound archive for static and heuristic source relations.

T2 graph edges are *candidates*, not validated runtime calls. They inherit
a source snapshot ID, an observed line and an evidence string from the
deterministic Code Intelligence index. The original T1 symbol archive remains
unchanged and no AI-generated relation is promoted to ground truth.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

from language_registry import physical_lines
from codebase import Repo
from source_versions import SourceVersionStore, _decode
from versioned_intelligence import _fingerprint


def archive_relations(repo: Repo, intelligence_db: str | Path,
                      snapshot_id: int, *,
                      version_db: str | Path | None = None) -> dict:
    """Archive graph edges only when T1 index matches the exact snapshot.

    Requires successful archive_intelligence() first. Both the manifest and
    its rows are committed in one transaction. Re-runs are idempotent.
    """
    store = SourceVersionStore(repo, version_db)
    with closing(sqlite3.connect(store.db_path)) as history, closing(
            sqlite3.connect(intelligence_db)) as current:
        history.execute('PRAGMA foreign_keys=ON')
        history.executescript("""
            CREATE TABLE IF NOT EXISTS source_relation_entries (
                snapshot_id INTEGER NOT NULL,
                src TEXT NOT NULL, dst TEXT NOT NULL, kind TEXT NOT NULL,
                path TEXT NOT NULL, line INTEGER NOT NULL,
                confidence TEXT NOT NULL, evidence TEXT NOT NULL,
                trust_tier TEXT NOT NULL DEFAULT 'T2',
                PRIMARY KEY(snapshot_id,src,dst,kind,path,line),
                FOREIGN KEY(snapshot_id,path) REFERENCES snapshot_files(snapshot_id,path));
            CREATE INDEX IF NOT EXISTS source_relation_path_idx
                ON source_relation_entries(snapshot_id,path,line);
            CREATE TABLE IF NOT EXISTS archived_relation_manifest (
                snapshot_id INTEGER PRIMARY KEY REFERENCES source_snapshots(id),
                relation_fingerprint TEXT NOT NULL,
                indexed_relations INTEGER NOT NULL,
                archived_at TEXT NOT NULL);
        """)
        current.execute('BEGIN')  # consistent read of the live index
        source_files = current.execute(
            'SELECT path,signature FROM files ORDER BY path').fetchall()
        symbols = current.execute(
            'SELECT id,path,line,end_line,name,kind FROM symbols ORDER BY path,id').fetchall()
        old_t1 = history.execute(
            'SELECT source_index_fingerprint FROM archived_intelligence WHERE snapshot_id=?',
            (snapshot_id,)).fetchone()
        if not old_t1 or old_t1[0] != _fingerprint(source_files + symbols):
            raise ValueError('T1 source index differs from archived source version')
        expected_files = {path for path,_ in source_files}
        from_snapshot = {
            path for (path,) in history.execute(
                'SELECT path FROM snapshot_files WHERE snapshot_id=?',(snapshot_id,))}
        if expected_files != from_snapshot:
            raise ValueError('Source file membership changed after T1 archive')
        line_counts = {
            path: len(physical_lines(_decode(store.read_raw(snapshot_id,path))))
            for path in expected_files
        }
        relations = current.execute("""SELECT src,dst,kind,path,line,confidence,evidence
            FROM relations ORDER BY src,dst,kind,path,line""").fetchall()
        payload = []
        for src,dst,kind,path,line,confidence,evidence in relations:
            if (not isinstance(src,str) or not src or not isinstance(dst,str) or not dst
                    or not isinstance(kind,str) or not kind or path not in line_counts
                    or type(line) is not int or not 1 <= line <= line_counts[path]):
                raise ValueError('Invalid T2 relation source location: ' + str((path,line)))
            payload.append((snapshot_id,src,dst,kind,path,line,
                            str(confidence or ''),str(evidence or ''),'T2'))

        # Derive a stable digest from every field, including confidence/evidence.
        fingerprint = _fingerprint(relations)
        previous = history.execute(
            'SELECT relation_fingerprint,indexed_relations '
            'FROM archived_relation_manifest WHERE snapshot_id=?',
            (snapshot_id,)).fetchone()
        if previous:
            if previous != (fingerprint,len(payload)):
                raise ValueError('T2 relation archive is immutable for this snapshot')
            return {'status':'reused','snapshot_id':snapshot_id,
                    'relations':len(payload),'database':str(store.db_path)}
        with history:
            history.executemany("""INSERT INTO source_relation_entries
                (snapshot_id,src,dst,kind,path,line,confidence,evidence,trust_tier)
                VALUES (?,?,?,?,?,?,?,?,?)""",payload)
            history.execute("""INSERT INTO archived_relation_manifest
                (snapshot_id,relation_fingerprint,indexed_relations,archived_at)
                VALUES (?,?,?,?)""",
                (snapshot_id,fingerprint,len(payload),datetime.now(timezone.utc).isoformat()))
        return {'status':'archived','snapshot_id':snapshot_id,
                'relations':len(payload),'database':str(store.db_path)}


def indexed_relations(version_db: str | Path, snapshot_id: int, *,
                      path: str | None = None) -> list[dict]:
    """Read a frozen T2 graph; never read current checkout for history."""
    sql = """SELECT src,dst,kind,path,line,confidence,evidence,trust_tier
        FROM source_relation_entries WHERE snapshot_id=?"""
    params = [snapshot_id]
    if path is not None:
        sql += ' AND path=?'
        params.append(path)
    sql += ' ORDER BY path,line,src,dst,kind'
    with closing(sqlite3.connect(version_db)) as con:
        con.row_factory = sqlite3.Row
        return [dict(row) for row in con.execute(sql,params)]
